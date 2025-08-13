#!/usr/bin/env python3
"""
judge_ui.py — Quick Score UI
Paste code, click Evaluate, get a score. Problem & rubric optional.
"""

import json, os, sys, threading, traceback
from dataclasses import dataclass
from typing import List, Dict, Any, Optional

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# --- robust import of agent from Evaluator.py (your file) ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path: sys.path.insert(0, SCRIPT_DIR)

_AGENT_IMPORT_ERROR = None
CodeEvaluationAgent = None  # type: ignore
try:
    from Evaluator import CodeEvaluationAgent as _Agent  # type: ignore
    CodeEvaluationAgent = _Agent
except Exception as e_eval:
    _AGENT_IMPORT_ERROR = f"Could not import CodeEvaluationAgent from Evaluator.py\n\n{e_eval}\n\n{traceback.format_exc()}"

@dataclass
class UISnippet:
    id: str
    code: str

class JudgeApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Code Judge • Quick Score")
        self.geometry("1200x820"); self.minsize(1000, 700)

        if CodeEvaluationAgent is None:
            messagebox.showerror("Import error", _AGENT_IMPORT_ERROR or "No agent.")
            self.destroy(); return

        self.snippets: List[UISnippet] = []
        self.last_result: Optional[Dict[str, Any]] = None

        self.columnconfigure(0, weight=1); self.rowconfigure(1, weight=1)
        self._build_inputs(); self._build_outputs()

    # ---------- UI ----------
    def _build_inputs(self):
        frm = ttk.LabelFrame(self, text="Inputs")
        frm.grid(row=0, column=0, sticky="nwe", padx=10, pady=(10, 6))
        frm.columnconfigure(0, weight=2); frm.columnconfigure(1, weight=3); frm.columnconfigure(2, weight=1)

        # Problem (optional)
        pbx = ttk.Labelframe(frm, text="Problem Description (optional)")
        pbx.grid(row=0, column=0, columnspan=2, sticky="nwe", padx=8, pady=8)
        pbx.columnconfigure(0, weight=1)
        self.txt_problem = tk.Text(pbx, height=6, wrap="word", undo=True)
        self.txt_problem.grid(row=0, column=0, sticky="nwe", padx=4, pady=4)
        self._add_scrollbar(pbx, self.txt_problem)

        # Snippets
        sbox = ttk.Labelframe(frm, text="Snippets (paste code and Add)")
        sbox.grid(row=1, column=0, sticky="nwe", padx=8, pady=8); sbox.columnconfigure(1, weight=1)
        ttk.Label(sbox, text="Snippet ID (optional):").grid(row=0, column=0, sticky="w", padx=4, pady=4)
        self.var_snip_id = tk.StringVar()
        ttk.Entry(sbox, textvariable=self.var_snip_id).grid(row=0, column=1, sticky="we", padx=4, pady=4)
        ttk.Button(sbox, text="Add Snippet", command=self._add_snippet_from_fields).grid(row=0, column=2, sticky="we", padx=4, pady=4)
        self.txt_snip_code = tk.Text(sbox, height=10, wrap="none", undo=True)
        self.txt_snip_code.grid(row=1, column=0, columnspan=3, sticky="nwe", padx=4, pady=4)
        self._add_scrollbar(sbox, self.txt_snip_code, orient="vertical"); self._add_scrollbar(sbox, self.txt_snip_code, orient="horizontal")

        cols = ("id","preview")
        self.tree_snippets = ttk.Treeview(sbox, columns=cols, show="headings", height=6)
        self.tree_snippets.heading("id", text="ID"); self.tree_snippets.heading("preview", text="Code (first line)")
        self.tree_snippets.column("id", width=140, anchor="w"); self.tree_snippets.column("preview", width=600, anchor="w")
        self.tree_snippets.grid(row=2, column=0, columnspan=3, sticky="nwe", padx=4, pady=(4,0))

        snip_btns = ttk.Frame(sbox); snip_btns.grid(row=3, column=0, columnspan=3, sticky="we", padx=4, pady=4)
        ttk.Button(snip_btns, text="Load snippets.json", command=self._load_snippets_file).pack(side="left", padx=2)
        ttk.Button(snip_btns, text="Remove Selected", command=self._remove_selected_snippets).pack(side="left", padx=2)
        ttk.Button(snip_btns, text="Clear All", command=self._clear_snippets).pack(side="left", padx=2)

        # Rubric (optional)
        rbox = ttk.Labelframe(frm, text="Rubric JSON (optional; defaults used if empty)")
        rbox.grid(row=1, column=1, sticky="nwe", padx=8, pady=8); rbox.columnconfigure(0, weight=1)
        self.txt_rubric = tk.Text(rbox, height=12, wrap="none", undo=True)
        self.txt_rubric.grid(row=0, column=0, sticky="nwe", padx=4, pady=4)
        self._add_scrollbar(rbox, self.txt_rubric, orient="vertical"); self._add_scrollbar(rbox, self.txt_rubric, orient="horizontal")
        rbtn = ttk.Frame(rbox); rbtn.grid(row=1, column=0, sticky="we", padx=4, pady=4)
        ttk.Button(rbtn, text="Load rubric.json", command=self._load_rubric_file).pack(side="left", padx=2)
        ttk.Button(rbtn, text="Clear (use defaults)", command=lambda: self.txt_rubric.delete("1.0","end")).pack(side="left", padx=2)

        # Controls
        ctr = ttk.Labelframe(frm, text="Run Controls")
        ctr.grid(row=0, column=2, rowspan=2, sticky="nswe", padx=8, pady=8); ctr.columnconfigure(0, weight=1)
        ttk.Label(ctr, text="Per-test timeout (s):").grid(row=0, column=0, sticky="w", padx=6, pady=(6,2))
        self.var_timeout = tk.DoubleVar(value=1.0); ttk.Entry(ctr, textvariable=self.var_timeout).grid(row=1, column=0, sticky="we", padx=6, pady=2)
        self.var_quick = tk.BooleanVar(value=True)
        ttk.Checkbutton(ctr, text="Quick Score (no problem/rubric required)", variable=self.var_quick).grid(row=2, column=0, sticky="w", padx=6, pady=(8,4))
        self.btn_run = ttk.Button(ctr, text="Evaluate", command=self._on_run_clicked); self.btn_run.grid(row=3, column=0, sticky="we", padx=6, pady=(10,4))
        self.lbl_status = ttk.Label(ctr, text="Status: idle"); self.lbl_status.grid(row=4, column=0, sticky="w", padx=6, pady=(8,2))
        ttk.Separator(ctr, orient="horizontal").grid(row=5, column=0, sticky="we", padx=6, pady=8)
        ttk.Button(ctr, text="Export result.json", command=self._export_result).grid(row=6, column=0, sticky="we", padx=6, pady=4)

    def _build_outputs(self):
        out = ttk.LabelFrame(self, text="Results")
        out.grid(row=1, column=0, sticky="nsew", padx=10, pady=(6,10))
        out.rowconfigure(2, weight=1); out.columnconfigure(0, weight=1); out.columnconfigure(1, weight=1)

        top = ttk.Frame(out); top.grid(row=0, column=0, columnspan=2, sticky="we", padx=6, pady=6); top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Winner:").grid(row=0, column=0, sticky="w", padx=4)
        self.var_winner = tk.StringVar(value="-")
        ttk.Label(top, textvariable=self.var_winner, font=("Segoe UI", 10, "bold")).grid(row=0, column=1, sticky="w", padx=4)

        ttk.Label(out, text="Justification").grid(row=1, column=0, sticky="w", padx=6)
        self.txt_just = tk.Text(out, height=10, wrap="word", state="disabled")
        self.txt_just.grid(row=2, column=0, sticky="nsew", padx=6, pady=4)
        self._add_scrollbar(out, self.txt_just)

        ttk.Label(out, text="Scores").grid(row=1, column=1, sticky="w", padx=6)
        cols = ("id","total","correctness","readability","efficiency","pep8","security")
        self.tree_scores = ttk.Treeview(out, columns=cols, show="headings", height=10)
        for c in cols:
            self.tree_scores.heading(c, text=c.capitalize())
            self.tree_scores.column(c, width=120 if c=="id" else 90, anchor="center")
        self.tree_scores.grid(row=2, column=1, sticky="nsew", padx=6, pady=4)

        code_box = ttk.Labelframe(out, text="Winning Code")
        code_box.grid(row=3, column=0, columnspan=2, sticky="nsew", padx=6, pady=(4,6))
        code_box.columnconfigure(0, weight=1); code_box.rowconfigure(0, weight=1)
        self.txt_code = tk.Text(code_box, height=10, wrap="none", state="disabled")
        self.txt_code.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        self._add_scrollbar(code_box, self.txt_code, orient="vertical"); self._add_scrollbar(code_box, self.txt_code, orient="horizontal")

    # ---------- helpers ----------
    def _add_scrollbar(self, parent, widget, orient="vertical"):
        if orient == "vertical":
            sb = ttk.Scrollbar(parent, orient="vertical", command=widget.yview)
            widget.configure(yscrollcommand=sb.set)
            sb.grid(row=widget.grid_info()["row"], column=widget.grid_info()["column"] + 1, sticky="ns")
        else:
            sb = ttk.Scrollbar(parent, orient="horizontal", command=widget.xview)
            widget.configure(xscrollcommand=sb.set)
            sb.grid(row=widget.grid_info()["row"] + 1, column=widget.grid_info()["column"], sticky="we")

    def _add_snippet_from_fields(self):
        sid = self.var_snip_id.get().strip() or f"snippet-{len(self.snippets)+1}"
        code = self.txt_snip_code.get("1.0","end").strip()
        if not code:
            messagebox.showwarning("Missing code","Paste the snippet code before adding."); return
        self.snippets.append(UISnippet(id=sid, code=code)); self._refresh_snippets_table()
        self.var_snip_id.set(""); self.txt_snip_code.delete("1.0","end")

    def _refresh_snippets_table(self):
        for i in self.tree_snippets.get_children(): self.tree_snippets.delete(i)
        for sn in self.snippets:
            first = (sn.code.strip().splitlines() or [""])[0]
            self.tree_snippets.insert("", "end", values=(sn.id, first[:120]))

    def _remove_selected_snippets(self):
        sel = self.tree_snippets.selection()
        if not sel: return
        ids = {self.tree_snippets.item(i,"values")[0] for i in sel}
        self.snippets = [s for s in self.snippets if s.id not in ids]; self._refresh_snippets_table()

    def _clear_snippets(self):
        if messagebox.askyesno("Clear","Remove all snippets?"):
            self.snippets=[]; self._refresh_snippets_table()

    def _load_snippets_file(self):
        p = filedialog.askopenfilename(title="Select snippets.json", filetypes=[("JSON","*.json"),("All","*.*")])
        if not p: return
        try:
            with open(p,"r",encoding="utf-8") as f: arr=json.load(f)
            loaded=0
            for it in arr:
                sid = it.get("id") or f"snippet-{len(self.snippets)+1}"
                code = it.get("code","")
                if code: self.snippets.append(UISnippet(id=sid, code=code)); loaded+=1
            self._refresh_snippets_table()
            messagebox.showinfo("Loaded", f"Loaded {loaded} snippet(s).")
        except Exception as e:
            messagebox.showerror("Load error", f"{e}")

    def _load_rubric_file(self):
        p = filedialog.askopenfilename(title="Select rubric.json", filetypes=[("JSON","*.json"),("All","*.*")])
        if not p: return
        try:
            with open(p,"r",encoding="utf-8") as f: obj=json.load(f)
            self.txt_rubric.delete("1.0","end"); self.txt_rubric.insert("1.0", json.dumps(obj, indent=2))
        except Exception as e:
            messagebox.showerror("Load error", f"{e}")

    def _on_run_clicked(self):
        if not self.snippets:
            messagebox.showwarning("No snippets","Add at least one snippet."); return
        problem = None if self.var_quick.get() else self.txt_problem.get("1.0","end").strip() or None
        rubric = None
        if not self.var_quick.get():
            txt = self.txt_rubric.get("1.0","end").strip()
            if txt:
                try: rubric = json.loads(txt)
                except Exception as e:
                    messagebox.showerror("Rubric error", f"Rubric JSON invalid:\n{e}")
                    return

        timeout = float(self.var_timeout.get() or 1.0)
        self.btn_run.configure(state="disabled"); self.lbl_status.configure(text="Status: evaluating…")

        def work():
            try:
                agent = CodeEvaluationAgent(per_test_timeout_s=timeout)
                payload = [{"id": s.id, "code": s.code} for s in self.snippets]
                result = agent.evaluate(snippets=payload, problem_description=problem, rubric_json=rubric)
                self.last_result = result
                self._on_eval_done(True, result=result)
            except Exception as e:
                self._on_eval_done(False, error=f"{e}\n\n{traceback.format_exc()}")

        threading.Thread(target=work, daemon=True).start()

    def _on_eval_done(self, success: bool, result: Optional[Dict[str, Any]] = None, error: Optional[str] = None):
        self.after(0, self._finish_eval, success, result, error)

    def _finish_eval(self, success, result, error):
        self.btn_run.configure(state="normal")
        if not success:
            self.lbl_status.configure(text="Status: error"); messagebox.showerror("Evaluation error", error or "Unknown"); return
        self.lbl_status.configure(text="Status: done"); self._render_result(result or {})

    def _render_result(self, result: Dict[str, Any]):
        winner = result.get("winner",{}); self.var_winner.set(winner.get("id","-"))
        just = result.get("justification","").strip()
        self.txt_just.configure(state="normal"); self.txt_just.delete("1.0","end"); self.txt_just.insert("1.0", just or "(no justification)"); self.txt_just.configure(state="disabled")
        for i in self.tree_scores.get_children(): self.tree_scores.delete(i)
        for row in result.get("breakdown", []):
            sid=row.get("id",""); total=round(row.get("total_score",0),2); sc=row.get("scores",{})
            self.tree_scores.insert("", "end", values=(sid, f"{total:.2f}", sc.get("correctness",0), sc.get("readability",0), sc.get("efficiency",0), sc.get("pep8_compliance",0), sc.get("security",0)))
        code = winner.get("code","")
        self.txt_code.configure(state="normal"); self.txt_code.delete("1.0","end"); self.txt_code.insert("1.0", code or "(no code)"); self.txt_code.configure(state="disabled")

    def _export_result(self):
        if not self.last_result:
            messagebox.showwarning("No result","Run an evaluation first."); return
        p = filedialog.asksaveasfilename(title="Save result.json", defaultextension=".json", initialfile="result.json", filetypes=[("JSON","*.json"),("All","*.*")])
        if not p: return
        try:
            with open(p,"w",encoding="utf-8") as f: json.dump(self.last_result, f, indent=2)
            messagebox.showinfo("Saved", f"Result written to:\n{p}")
        except Exception as e:
            messagebox.showerror("Save error", f"{e}")

def main():
    app = JudgeApp()
    if CodeEvaluationAgent is not None:
        app.mainloop()

if __name__ == "__main__":
    main()
