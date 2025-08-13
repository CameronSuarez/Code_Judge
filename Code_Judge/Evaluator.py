#!/usr/bin/env python3
"""
Evaluator.py

Code Evaluation Agent that can run with *only code* (Quick Score mode).
- Uses a default rubric if none provided
- Auto-derives tests from doctest and simple heuristics if no problem description is given
- Same sandboxing + static analysis as before
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
import uuid
import atexit
import shutil
import signal
import tempfile
import subprocess
import textwrap
import tracemalloc
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# -----------------------------
# Data structures
# -----------------------------

@dataclass
class CriterionConfig:
    weight: float
    max_score: int

@dataclass
class Rubric:
    criteria: Dict[str, CriterionConfig]

    @staticmethod
    def from_json(obj: Dict[str, Any]) -> "Rubric":
        crits: Dict[str, CriterionConfig] = {}
        for name, cfg in obj.get("criteria", {}).items():
            crits[name] = CriterionConfig(
                weight=float(cfg.get("weight", 0.0)),
                max_score=int(cfg.get("max_score", 10)),
            )
        if not crits:
            raise ValueError("Rubric must contain non-empty 'criteria'.")
        total_w = sum(c.weight for c in crits.values())
        if total_w <= 0:
            raise ValueError("Rubric weights must sum to > 0.")
        return Rubric(criteria=crits)

    def weighted_sum(self, scores: Dict[str, float]) -> float:
        total_w = sum(c.weight for c in self.criteria.values())
        accum = 0.0
        for k, v in scores.items():
            crit = self.criteria.get(k)
            if not crit:
                continue
            norm = max(0.0, min(float(v) / float(crit.max_score), 1.0))
            accum += norm * (crit.weight / total_w)
        return accum * 100.0

@dataclass
class TestCase:
    args: List[Any] = field(default_factory=list)
    kwargs: Dict[str, Any] = field(default_factory=dict)
    stdin: Optional[str] = None
    expected: Any = None

@dataclass
class ExecutionResult:
    passed: int
    failed: int
    errors: int
    details: List[Dict[str, Any]]
    total_runtime_ms: float
    peak_mem_kb: int
    stdout: Optional[str] = None
    stderr: Optional[str] = None

@dataclass
class SnippetReport:
    snippet_id: str
    scores: Dict[str, float]
    total_score: float
    notes: Dict[str, Any]
    winning: bool = False
    code: str = ""

# -----------------------------
# Defaults for Quick Score
# -----------------------------

DEFAULT_RUBRIC = {
    "criteria": {
        "correctness": {"weight": 0.4, "max_score": 10},
        "readability": {"weight": 0.2, "max_score": 10},
        "efficiency": {"weight": 0.2, "max_score": 10},
        "pep8_compliance": {"weight": 0.1, "max_score": 10},
        "security": {"weight": 0.1, "max_score": 10}
    }
}

# -----------------------------
# Simple test extractor (from description)
# -----------------------------

class TestExtractor:
    INPUT_OUTPUT_LINE = re.compile(
        r'(?i)^\s*(?:input|in)\s*[:\-]\s*(?P<input>.+?)\s*(?:;|,|\s+)\s*(?:output|out|expected)\s*[:\-]\s*(?P<output>.+?)\s*$'
    )
    JSON_BLOCK = re.compile(r"(?s)```(?:json)?\s*(?P<json>\[.*?\]|\{.*?\})\s*```")
    SIMPLE_PAIR = re.compile(r'(?i)^\s*input\s*[:\-]\s*(?P<input>.+?)\s*$')
    EXPECTED_LINE = re.compile(r'(?i)^\s*(?:output|expected)\s*[:\-]\s*(?P<output>.+?)\s*$')

    def parse(self, text: str) -> List[TestCase]:
        if not text or not text.strip():
            return []
        cases: List[TestCase] = []
        text = text.strip()
        # JSON blocks
        for m in self.JSON_BLOCK.finditer(text):
            blob = m.group("json")
            try:
                obj = json.loads(blob)
                cases.extend(self._parse_json_cases(obj))
            except Exception:
                pass
        # Inline pairs
        for line in text.splitlines():
            m = self.INPUT_OUTPUT_LINE.match(line.strip())
            if m:
                tc = self._parse_inline_case(m.group("input").strip(), m.group("output").strip())
                if tc:
                    cases.append(tc)
        # Two line pairs
        pending_input: Optional[str] = None
        for line in text.splitlines():
            s = line.strip()
            mi = self.SIMPLE_PAIR.match(s)
            mo = self.EXPECTED_LINE.match(s)
            if mi:
                pending_input = mi.group("input").strip()
            elif mo and pending_input is not None:
                tc = self._parse_inline_case(pending_input, mo.group("output").strip())
                if tc:
                    cases.append(tc)
                pending_input = None
        # Dedup
        uniq, seen = [], set()
        for c in cases:
            key = json.dumps({"a": c.args, "k": c.kwargs, "i": c.stdin, "e": c.expected}, sort_keys=True)
            if key not in seen:
                uniq.append(c); seen.add(key)
        return uniq

    def _parse_json_cases(self, obj: Any) -> List[TestCase]:
        out: List[TestCase] = []
        seq: List[Any]
        if isinstance(obj, dict) and "cases" in obj:
            seq = obj["cases"]
        elif isinstance(obj, list):
            seq = obj
        else:
            return out
        for item in seq:
            try:
                if isinstance(item, dict) and "input" in item:
                    inp = item["input"]
                    expected = item.get("output", item.get("expected"))
                    if isinstance(inp, dict) and ("args" in inp or "kwargs" in inp):
                        out.append(TestCase(args=list(inp.get("args", [])), kwargs=dict(inp.get("kwargs", {})), expected=expected))
                    elif isinstance(inp, list):
                        out.append(TestCase(args=list(inp), expected=expected))
                    elif isinstance(inp, (str, int, float, bool, type(None))):
                        out.append(TestCase(args=[inp], expected=expected))
                    else:
                        out.append(TestCase(stdin=json.dumps(inp), expected=str(expected)))
            except Exception:
                pass
        return out

    def _parse_inline_case(self, input_str: str, output_str: str) -> Optional[TestCase]:
        def try_json(s: str) -> Any:
            try: return json.loads(s)
            except Exception: return None
        in_json = try_json(input_str); out_json = try_json(output_str)
        if in_json is not None:
            if isinstance(in_json, dict) and ("args" in in_json or "kwargs" in in_json):
                return TestCase(args=list(in_json.get("args", [])), kwargs=dict(in_json.get("kwargs", {})), expected=out_json if out_json is not None else output_str)
            elif isinstance(in_json, list):
                return TestCase(args=in_json, expected=out_json if out_json is not None else output_str)
            else:
                return TestCase(args=[in_json], expected=out_json if out_json is not None else output_str)
        # CSV args fallback
        parts = [p.strip() for p in re.split(r"\s*,\s*", input_str)] if input_str else []
        casted = [self._auto_cast(p) for p in parts]
        expected = self._auto_cast(output_str) if out_json is None else out_json
        return TestCase(args=casted, expected=expected)

    @staticmethod
    def _auto_cast(s: str) -> Any:
        s = s.strip()
        if re.fullmatch(r"[+-]?\d+", s): return int(s)
        if re.fullmatch(r"[+-]?\d+\.\d*", s): return float(s)
        if s.lower() in ("true","false"): return s.lower()=="true"
        try: return json.loads(s)
        except Exception: return s

# -----------------------------
# Static analysis (shortened here)
# -----------------------------

class StaticAnalyzer:
    DANGEROUS_IMPORTS = {"os","subprocess","pickle","marshal","ctypes","socket","ftplib","paramiko","yaml"}

    def analyze_readability(self, code: str) -> Dict[str, Any]:
        """
        Heuristic readability score:
          - Comment/doc ratio
          - Identifier naming (snake_case for functions/variables)
          - Simple complexity proxy
        """
        try:
            tree = ast.parse(code)
        except Exception as e:
            return {"error": f"AST parse failed: {e}", "score": 0}

        lines = code.splitlines()
        total = max(1, len(lines))

        comment_lines = sum(1 for ln in lines if ln.strip().startswith("#"))
        docstrings = sum(
            1 for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module, ast.ClassDef))
            and ast.get_docstring(n)
        )
        functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

        # Identifier naming quality (snake_case for vars/functions; classes ignored here)
        snake = re.compile(r'^[a-z_][a-z0-9_]*$')
        name_good, name_bad = 0, 0
        for n in ast.walk(tree):
            if isinstance(n, ast.Name):
                if snake.match(n.id):
                    name_good += 1
                else:
                    name_bad += 1
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if snake.match(n.name):
                    name_good += 1
                else:
                    name_bad += 1

        comment_ratio = (comment_lines + docstrings) / total
        name_quality = name_good / max(1, name_good + name_bad)

        # Very rough complexity proxy
        complexity = sum(
            1 for n in ast.walk(tree)
            if isinstance(n, (ast.For, ast.While, ast.If, ast.Try, ast.With,
                              ast.BoolOp, ast.comprehension, ast.Match))
        )
        norm_complexity = max(0.0, 1.0 - min(1.0, complexity / 20.0))

        # Compose score (0–10)
        score = round(
            (0.35 * min(1.0, comment_ratio * 2.0)) +
            (0.35 * name_quality) +
            (0.30 * norm_complexity)
            * 10.0, 2
        )

        return {
            "score": score,
            "comment_lines": comment_lines,
            "docstrings": docstrings,
            "functions": len(functions),
            "complexity": complexity,
            "name_quality_ratio": round(name_quality, 3)
        }


    def analyze_pep8(self, code: str) -> Dict[str, Any]:
        rep = {"line_length_violations":0,"trailing_whitespace":0,"mixed_tabs_spaces":0,"flake8_errors":None,"score":0.0}
        for ln in code.splitlines():
            if len(ln) > 99: rep["line_length_violations"] += 1
            if ln.rstrip() != ln: rep["trailing_whitespace"] += 1
            if "\t" in ln and " " in ln[:ln.index("\t")]: rep["mixed_tabs_spaces"] += 1
        penalties = rep["line_length_violations"]*0.1 + rep["trailing_whitespace"]*0.05 + rep["mixed_tabs_spaces"]*0.5
        rep["score"] = round(max(0.0, 10.0 - penalties), 2)
        return rep

    def analyze_security(self, code: str) -> Dict[str, Any]:
        try:
            tree = ast.parse(code)
        except Exception as e:
            return {"error": f"AST parse failed: {e}", "score": 0}
        findings = []
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.name.split(".")[0] in self.DANGEROUS_IMPORTS:
                        findings.append(f"Import of {a.name}")
            if isinstance(n, ast.ImportFrom) and n.module and n.module.split(".")[0] in self.DANGEROUS_IMPORTS:
                findings.append(f"Import from {n.module}")
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in {"eval","exec","__import__","compile","open"}:
                findings.append(f"Use of {n.func.id}()")
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name):
                if (n.func.value.id, n.func.attr) in {("os","system"),("subprocess","run"),("subprocess","Popen"),("pickle","loads"),("pickle","load"),("yaml","load")}:
                    findings.append(f"Use of {n.func.value.id}.{n.func.attr}()")
        score = round(max(0.0, 10.0 - 1.5*len(findings)), 2)
        return {"findings": findings, "score": score}

    def estimate_efficiency(self, code: str) -> Dict[str, Any]:
        try:
            tree = ast.parse(code)
        except Exception as e:
            return {"error": f"AST parse failed: {e}", "score": 0}
        loops = sum(1 for n in ast.walk(tree) if isinstance(n,(ast.For,ast.While,ast.AsyncFor,ast.comprehension)))
        branches = sum(1 for n in ast.walk(tree) if isinstance(n,(ast.If,ast.IfExp,ast.Match)))
        penalty = loops*1.0 + branches*0.2
        score = round(max(0.0, 10.0 - min(9.0, penalty)), 2)
        return {"loops": loops, "branches": branches, "score": score}

# -----------------------------
# Sandbox harness (same as before, trimmed)
# -----------------------------

SANDBOX_HARNESS = r"""
import builtins, importlib, io, json, os, sys, time, tracemalloc, types, subprocess

def _blocked_open(*a, **k):
    mode = k.get("mode","r")
    if len(a)>=2: mode = a[1]
    if any(m in mode for m in ("w","a","+")): raise PermissionError("File write not allowed in sandbox")
    p = a[0]
    if os.path.isabs(p) or ".." in os.path.normpath(p).split(os.sep): raise PermissionError("Access outside sandbox")
    return _real_open(*a, **k)
_real_open = builtins.open
builtins.open = _blocked_open
builtins.eval = lambda *a, **k: (_ for _ in ()).throw(PermissionError("eval disabled"))
builtins.exec = lambda *a, **k: (_ for _ in ()).throw(PermissionError("exec disabled"))
builtins.input = lambda *a, **k: (_ for _ in ()).throw(PermissionError("input disabled"))
sys.modules['socket'] = types.ModuleType("socket_blocked")

BLOCKED = {"subprocess","pickle","marshal","ctypes","ftplib","paramiko","yaml"}
class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ImportError(f"Import of '{fullname}' blocked")
        return None
sys.meta_path.insert(0, Blocker())

def load_module_from_path(path):
    spec = importlib.util.spec_from_file_location("snippet_mod", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["snippet_mod"] = mod
    spec.loader.exec_module(mod)
    return mod

def run_function_tests(mod, fname, tests, per_test=1.0):
    res=[]; tracemalloc.start(); t0=time.perf_counter()
    for t in tests:
        s=time.perf_counter()
        try:
            rv = getattr(mod, fname)(*t.get("args",[]), **t.get("kwargs",{}))
            ok = (t.get("expected", None) is None) or (rv == t.get("expected"))
            res.append({"type":"function","args":t.get("args",[]),"kwargs":t.get("kwargs",{}),"expected":t.get("expected"),"returned":rv,"passed":ok,"runtime_ms":(time.perf_counter()-s)*1000})
        except Exception as e:
            res.append({"type":"function","error":repr(e),"passed":False})
        if (time.perf_counter()-s) > per_test:
            res[-1]["error"]="Timeout"
    cur,peak=tracemalloc.get_traced_memory(); tracemalloc.stop()
    return res, int(peak/1024), (time.perf_counter()-t0)*1000

def run_import_only(path):
    tracemalloc.start(); t0=time.perf_counter()
    try:
        mod=load_module_from_path(path)
        ok=True; err=None
    except Exception as e:
        ok=False; err=repr(e)
    cur,peak=tracemalloc.get_traced_memory(); tracemalloc.stop()
    return [{"type":"import","passed":ok,"error":err}], 1 if ok else 0, 0 if ok else 1, int(peak/1024), (time.perf_counter()-t0)*1000

def main():
    data=json.loads(sys.stdin.read())
    code_path=data["code_path"]; tests=data.get("tests",[]); fname=data.get("function_name")
    if fname:
        mod=load_module_from_path(code_path)
        res,peak,rt=run_function_tests(mod,fname,tests,data.get("per_test_timeout_s",1.0))
        out={"details":res,"passed":sum(1 for r in res if r.get("passed")), "failed":sum(1 for r in res if r.get("passed") is False and not r.get("error")), "errors":sum(1 for r in res if r.get("error")), "peak_mem_kb":peak, "total_runtime_ms":rt}
    else:
        det,passed,failed,peak,rt = run_import_only(code_path)
        out={"details":det,"passed":passed,"failed":failed,"errors":0 if passed else 1,"peak_mem_kb":peak,"total_runtime_ms":rt}
    sys.stdout.write(json.dumps(out))
if __name__=="__main__": main()
"""

def _write_harness(tmpdir: str) -> str:
    p = os.path.join(tmpdir, "harness.py")
    with open(p, "w", encoding="utf-8") as f: f.write(SANDBOX_HARNESS)
    return p

# -----------------------------
# Agent
# -----------------------------

class CodeEvaluationAgent:
    def __init__(self, default_function_name: str = "solve", per_test_timeout_s: float = 1.0, cpu_time_limit_s: int = 2, address_space_limit_mb: int = 256):
        self.default_function_name = default_function_name
        self.per_test_timeout_s = per_test_timeout_s
        self.cpu_time_limit_s = cpu_time_limit_s
        self.address_space_limit_mb = address_space_limit_mb
        self.extractor = TestExtractor()
        self.static = StaticAnalyzer()

    # Public API
    def evaluate(self, snippets: List[Dict[str, str]], problem_description: Optional[str] = None, rubric_json: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        rubric = Rubric.from_json(rubric_json or DEFAULT_RUBRIC)
        # Prefer tests from description; otherwise auto-derive from code per snippet
        desc_tests = self.extractor.parse(problem_description or "")
        reports: List[SnippetReport] = []
        for sn in snippets:
            sid = sn.get("id") or f"snippet-{uuid.uuid4().hex[:6]}"
            code = sn.get("code","")
            tests = desc_tests or self._auto_tests_from_code(code)
            rep = self._evaluate_single(sid, code, tests, rubric)
            reports.append(rep)

        best = max(reports, key=lambda r: r.total_score) if reports else None
        if best: best.winning = True

        return {
            "winner": {"id": best.snippet_id, "code": best.code} if best else {},
            "justification": self._build_justification(best, reports, rubric) if best else "No snippets provided.",
            "breakdown": [
                {"id": r.snippet_id, "total_score": round(r.total_score,2), "scores": r.scores, "notes": r.notes, "winning": r.winning}
                for r in sorted(reports, key=lambda x: x.total_score, reverse=True)
            ]
        }

    # Heuristic tests if no description is provided
    def _auto_tests_from_code(self, code: str) -> List[TestCase]:
        tests: List[TestCase] = []

        # 1) Use doctest examples if present
        doctest_cases = self._doctest_to_cases(code)
        if doctest_cases:
            return doctest_cases

        # 2) If there's a `solve(...)`, try to infer simple inputs from type hints
        fname, arg_samples = self._solve_signature_samples(code)
        if fname and arg_samples:
            for args in arg_samples:
                tests.append(TestCase(args=args, expected=None))  # no expected value -> only checks “no error”
            return tests

        # 3) Fallback: if there’s exactly one top-level function, call it with simple ints
        fname2 = self._single_top_level_function(code)
        if fname2:
            for x in [-1, 0, 1, 2, 3]:
                tests.append(TestCase(args=[x], expected=None))
            return tests

        # 4) Nothing to call: import-only test (handled by harness). This still gives a correctness signal.
        return []

    def _doctest_to_cases(self, code: str) -> List[TestCase]:
        """Extract simple '>>> func(…)\n…' patterns and turn into TestCases."""
        cases: List[TestCase] = []
        m = re.findall(r"^\s*>>>\s*([a-zA-Z_][a-zA-Z0-9_]*)\((.*?)\)\s*\n\s*(.+)$", code, flags=re.M)
        for func, arg_str, expected in m:
            # naive parse of comma-separated args; attempt json for common literals
            args = [s.strip() for s in re.split(r"\s*,\s*", arg_str)] if arg_str.strip() else []
            parsed = [self._auto_cast(a) for a in args]
            exp = self._auto_cast(expected.strip())
            if func == "solve":  # only auto-wire for solve; otherwise will still run if top-level only function
                cases.append(TestCase(args=parsed, expected=exp))
        return cases

        # helper
    def _auto_cast(self, s: str) -> Any:
        if re.fullmatch(r"[+-]?\d+", s): return int(s)
        if re.fullmatch(r"[+-]?\d+\.\d*", s): return float(s)
        if s in ("True","False"): return s=="True"
        try: return json.loads(s)
        except Exception: return s

    def _solve_signature_samples(self, code: str) -> Tuple[Optional[str], List[List[Any]]]:
        """If solve(...) exists, produce small argument grids from type hints."""
        try:
            tree = ast.parse(code)
        except Exception:
            return None, []
        for n in tree.body:
            if isinstance(n, ast.FunctionDef) and n.name == "solve":
                samples: List[List[Any]] = []
                hints = [arg.annotation for arg in n.args.args] if n.args.args else []
                if not hints:
                    # unknown types: try single-int samples
                    return "solve", [[-1],[0],[1],[2],[3]]
                def one_for(h) -> List[Any]:
                    # very small sampler from hint AST
                    if isinstance(h, ast.Name):
                        t = h.id
                        if t in ("int","float"): return [-1,0,1]
                        if t == "str": return ["", "a", "abc"]
                        if t == "bool": return [False, True]
                    if isinstance(h, ast.Subscript) and isinstance(h.value, ast.Name) and h.value.id in ("List","list"):
                        return [[], [1], [1,2]]
                    return [0,1]
                grids = [one_for(h) for h in hints]
                # build simple cartesian but cap at 6 combos
                combos: List[List[Any]] = []
                def backtrack(i, cur):
                    nonlocal combos
                    if len(combos) >= 6: return
                    if i == len(grids):
                        combos.append(cur[:]); return
                    for v in grids[i]:
                        cur.append(v); backtrack(i+1, cur); cur.pop()
                backtrack(0, [])
                return "solve", combos or [[0]]
        return None, []

    def _single_top_level_function(self, code: str) -> Optional[str]:
        try:
            tree = ast.parse(code)
        except Exception:
            return None
        fns = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        if len(fns) == 1:
            return fns[0].name
        return None

    def _evaluate_single(self, snippet_id: str, code: str, tests: List[TestCase], rubric: Rubric) -> SnippetReport:
        readability = self.static.analyze_readability(code)
        pep8 = self.static.analyze_pep8(code)
        security = self.static.analyze_security(code)
        eff_ast = self.static.estimate_efficiency(code)

        exe_result, mode_used = self._run_in_sandbox(code, tests)

        total_tests = exe_result.passed + exe_result.failed + exe_result.errors
        if total_tests == 0:
            # import-only success gets partial correctness (5/10); failure -> 0
            import_ok = any(d.get("type") == "import" and d.get("passed") for d in exe_result.details)
            correctness_score = 5.0 if import_ok else 0.0
        else:
            pass_ratio = exe_result.passed / total_tests
            error_penalty = exe_result.errors / total_tests
            correctness_score = max(0.0, 10.0 * (pass_ratio - 0.5 * error_penalty))

        runtime_ms = exe_result.total_runtime_ms
        mem_kb = exe_result.peak_mem_kb
        time_score = max(0.0, 1.0 - min(runtime_ms / 1000.0, 1.0))
        mem_score = max(0.0, 1.0 - min(mem_kb / 51200.0, 1.0))
        efficiency_score = round(10.0 * (0.65 * (eff_ast.get("score", 0)/10.0) + 0.20 * time_score + 0.15 * mem_score), 2)

        scores = {
            "correctness": round(min(correctness_score, 10.0), 2),
            "readability": round(min(readability.get("score", 0), 10.0), 2),
            "efficiency": round(min(efficiency_score, 10.0), 2),
            "pep8_compliance": round(min(pep8.get("score", 0), 10.0), 2),
            "security": round(min(security.get("score", 0), 10.0), 2),
        }
        total_score = round(rubric.weighted_sum(scores), 2)

        notes = {
            "execution": {
                "mode": mode_used,
                "passed": exe_result.passed,
                "failed": exe_result.failed,
                "errors": exe_result.errors,
                "total_runtime_ms": round(exe_result.total_runtime_ms,2),
                "peak_mem_kb": exe_result.peak_mem_kb,
                "details": exe_result.details[:20],
            },
            "readability": readability,
            "pep8": pep8,
            "security": security,
            "efficiency_ast": eff_ast,
        }

        return SnippetReport(snippet_id=snippet_id, scores=scores, total_score=total_score, notes=notes, code=code)

    def _choose_function_name(self, code: str) -> Optional[str]:
        try:
            tree = ast.parse(code)
        except Exception:
            return None
        names = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
        if "solve" in names: return "solve"
        top = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
        if len(top) == 1: return top[0].name
        return None

    def _run_in_sandbox(self, code: str, tests: List[TestCase]) -> Tuple[ExecutionResult, str]:
        tmpdir = tempfile.mkdtemp(prefix="judge_")
        atexit.register(lambda: shutil.rmtree(tmpdir, ignore_errors=True))
        code_path = os.path.join(tmpdir, "snippet.py")
        with open(code_path,"w",encoding="utf-8") as f: f.write(code)
        harness = _write_harness(tmpdir)
        fname = self._choose_function_name(code)

        tests_payload = [{"args":t.args,"kwargs":t.kwargs,"stdin":t.stdin,"expected":t.expected} for t in tests]
        payload = {"code_path": code_path, "tests": tests_payload, "function_name": fname, "per_test_timeout_s": self.per_test_timeout_s}
        cmd = [sys.executable, harness]

        preexec = None
        if hasattr(os, "setsid"):
            def _preexec():
                os.setsid()
                try:
                    import resource
                    resource.setrlimit(resource.RLIMIT_CPU, (self.cpu_time_limit_s, self.cpu_time_limit_s))
                    as_bytes = self.address_space_limit_mb * 1024 * 1024
                    resource.setrlimit(resource.RLIMIT_AS, (as_bytes, as_bytes))
                    resource.setrlimit(resource.RLIMIT_CORE, (0,0))
                except Exception:
                    pass
            preexec = _preexec

        try:
            proc = subprocess.run(cmd, input=json.dumps(payload), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=max(2.0, self.per_test_timeout_s * max(1, len(tests)) + 1.0), preexec_fn=preexec)  # type: ignore[arg-type]
            if proc.returncode != 0:
                return ExecutionResult(0,0,1,[{"error": f"harness_exit_{proc.returncode}", "stderr": proc.stderr}],0.0,0,proc.stdout,proc.stderr), ("function" if fname else "import")
            data = json.loads(proc.stdout.strip() or "{}")
            return ExecutionResult(int(data.get("passed",0)), int(data.get("failed",0)), int(data.get("errors",0)), list(data.get("details",[])), float(data.get("total_runtime_ms",0.0)), int(data.get("peak_mem_kb",0)), proc.stdout, proc.stderr), ("function" if fname else "import")
        except subprocess.TimeoutExpired:
            return ExecutionResult(0,0,1,[{"error":"sandbox_timeout"}],0.0,0), ("function" if fname else "import")

    def _build_justification(self, best: SnippetReport, all_reports: List[SnippetReport], rubric: Rubric) -> str:
        top = sorted(all_reports, key=lambda r: r.total_score, reverse=True)
        runner = top[1] if len(top)>1 else None
        parts = []
        parts.append(
            f"The selected solution is '{best.snippet_id}' with an overall score of {round(best.total_score,2)} / 100. "
            f"It led on correctness ({best.scores.get('correctness',0)}/{rubric.criteria['correctness'].max_score}) "
            f"and remained strong on efficiency and style."
        )
        if runner:
            parts.append(
                f"Runner-up '{runner.snippet_id}' scored {round(runner.total_score,2)}; it trailed mainly in "
                f"correctness/efficiency (correctness {runner.scores.get('correctness',0)} vs {best.scores.get('correctness',0)})."
            )
        sec = best.notes.get("security",{}).get("findings",[])
        parts.append(
            "Security review: " + ("no obvious dangerous APIs detected." if not sec else f"found: {', '.join(sec)}; refactor if using in production.")
        )
        pep = best.notes.get("pep8",{})
        parts.append(
            f"Style/readability: PEP8 score {pep.get('score',0)}/10; readability score {best.scores.get('readability',0)}/10."
        )
        if best.notes.get("execution",{}).get("mode") == "import":
            parts.append("Note: No callable target was detected; correctness reflects successful import without errors.")
        return "\n\n".join(parts)
