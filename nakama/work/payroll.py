"""Payroll (給与計算): a monthly pay slip estimate from formulas kept in a local file.

The formulas and amounts live only in config/payroll.yaml (git-ignored, like every config/*.yaml);
config/payroll.example.yaml is a sample with dummy numbers. Nothing here knows a real salary.

File layout:
  inputs:   {name: number}                 # base values (salary, rates, hours ...)
  periods:  {"YYYY-MM": {name: number}}    # from this pay month on, these inputs change (raise, new rates)
  months:   {"YYYY-MM": {name: number}}    # only this pay month (one-off pay, a known overtime ...)
  work_lag: 1                              # overtime paid in month M was worked in month M - work_lag
  lines:       [{key, label, kind, formula}]   # the monthly slip, evaluated top to bottom
  bonus_lines: [{key, label, kind, formula}]   # a bonus slip, only when the month's `bonus` input > 0
kind: pay (支給) / deduct (控除) / total (合計, bold) / info (計算用・参考). tile: true also shows the line
as a tile at the top (total lines always are).

A formula is a small arithmetic expression over inputs and earlier lines' keys. Names the app provides:
  ot_hours / ot_hours_actual       overtime of the work month from 勤務表 (with forecast / sheet only)
  work_hours / work_hours_actual   working hours of the work month from 勤務表
  month_no                         the pay month (1-12)
  work_<input>                     an input as of the work month (overtime is paid at the old rate after a raise)
Functions: ceil floor round(x, digits; half up, -1 = tens) round50 (50 sen or less down) min max abs
piecewise(x, [[upper, mul, add], ...]) -> x * mul + add of the first row with x <= upper (inf for the last).
"""
from __future__ import annotations

import ast
import math
import operator
import threading
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from ..config import CONFIG_DIR

FILE = CONFIG_DIR / "payroll.yaml"
SAMPLE = CONFIG_DIR / "payroll.example.yaml"
KINDS = ("pay", "deduct", "total", "info")
EPS = 1e-9  # float noise: 2490 * 1.25 * 1.6 must ceil to 4980, not 4981
_lock = threading.Lock()


# ---------- safe formula evaluation (no eval: only arithmetic, comparisons and the functions below) ----------
def _round(x: float, digits: int = 0) -> float:
    """Half up (Python's round is half to even); digits -1 rounds to tens like a tax table."""
    f = 10.0 ** int(digits)
    return math.floor(x * f + 0.5 + EPS) / f


def _piecewise(x: float, rows: list) -> float:
    for row in rows:
        upper, mul, add = (list(row) + [0, 0])[:3]
        if x <= upper:
            return x * mul + add
    raise ValueError("piecewise: no row covers the value (end with inf)")


FUNCS = {
    "ceil": lambda x: math.ceil(x - EPS),
    "floor": lambda x: math.floor(x + EPS),
    "round": _round,
    "round50": lambda x: math.ceil(x - 0.5 - EPS),  # 50 sen or less rounds down (社会保険料の端数処理)
    "min": min, "max": max, "abs": abs,
    "piecewise": _piecewise,
}
CONSTS = {"inf": math.inf, "True": True, "False": False}
BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
CMP = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
       ast.Eq: operator.eq, ast.NotEq: operator.ne}


def evaluate(formula: str, names: dict[str, Any]) -> Any:
    """Evaluate one formula; raises ValueError with a readable message on anything not allowed."""
    try:
        tree = ast.parse(str(formula).strip(), mode="eval")
    except SyntaxError as e:
        raise ValueError(f"式が読めません: {e.msg}") from None

    def ev(n: ast.AST) -> Any:
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.Name):
            if n.id in names:
                return names[n.id]
            if n.id in CONSTS:
                return CONSTS[n.id]
            raise ValueError(f"未定義の名前: {n.id}")
        if isinstance(n, ast.BinOp) and type(n.op) in BIN:
            return BIN[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd, ast.Not)):
            v = ev(n.operand)
            return -v if isinstance(n.op, ast.USub) else (+v if isinstance(n.op, ast.UAdd) else not v)
        if isinstance(n, ast.Compare):
            left = ev(n.left)
            for op, right in zip(n.ops, n.comparators):
                if type(op) not in CMP:
                    raise ValueError("使えない比較です")
                r = ev(right)
                if not CMP[type(op)](left, r):
                    return False
                left = r
            return True
        if isinstance(n, ast.BoolOp):
            vals = [ev(v) for v in n.values]
            return all(vals) if isinstance(n.op, ast.And) else any(vals)
        if isinstance(n, ast.IfExp):
            return ev(n.body) if ev(n.test) else ev(n.orelse)
        if isinstance(n, (ast.List, ast.Tuple)):
            return [ev(e) for e in n.elts]
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in FUNCS and not n.keywords:
            return FUNCS[n.func.id](*[ev(a) for a in n.args])
        raise ValueError(f"使えない書き方です: {ast.dump(n)[:60]}")

    try:
        return ev(tree)
    except ZeroDivisionError:
        raise ValueError("0 で割っています") from None
    except (TypeError, OverflowError) as e:
        raise ValueError(f"計算できません: {e}") from None


# ---------- the local file ----------
def load(path: Path | None = None) -> dict[str, Any] | None:
    """The local formula file, or None when it does not exist yet."""
    path = path or FILE
    if not path.exists():
        return None
    try:
        with _lock:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"{path.name} が YAML として読めません: {e}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} の形が違います（先頭は inputs: / lines: などの辞書）")
    return data


def _num_map(d: Any) -> dict[str, float]:
    return {str(k): float(v) for k, v in (d or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def inputs_for(cfg: dict[str, Any], month: str, one_off: bool = True) -> dict[str, float]:
    """Inputs as of pay month `month`: base, then every period started on or before it, then that month only."""
    vals = _num_map(cfg.get("inputs"))
    periods = sorted(((str(k), v) for k, v in (cfg.get("periods") or {}).items()), key=lambda kv: kv[0])
    for start, values in periods:
        if start <= month:
            vals.update(_num_map(values))
    if one_off:
        vals.update(_month_only(cfg, month))
    return vals


def _month_only(cfg: dict[str, Any], month: str) -> dict[str, float]:
    return _num_map(next((v for k, v in (cfg.get("months") or {}).items() if str(k) == month), None))


def _shift(month: str, back: int) -> str:
    """`back` months before `month` (negative = ahead)."""
    y, m = divmod(int(month[:4]) * 12 + int(month[5:7]) - 1 - back, 12)
    return f"{y:04d}-{m + 1:02d}"


def _eval_lines(lines: Any, names: dict[str, Any]) -> tuple[list[dict], list[str]]:
    out, errors = [], []
    for i, ln in enumerate(lines or []):
        if not isinstance(ln, dict) or not ln.get("key") or not ln.get("formula"):
            errors.append(f"{i + 1} 行目: key と formula が要ります")
            continue
        key, kind = str(ln["key"]), str(ln.get("kind") or "info")
        row = {"key": key, "label": str(ln.get("label") or key), "kind": kind if kind in KINDS else "info",
               "formula": str(ln["formula"]), "note": str(ln.get("note") or ""), "tile": bool(ln.get("tile")), "value": None, "error": ""}
        try:
            v = evaluate(row["formula"], names)
            row["value"] = round(float(v), 4)
            names[key] = row["value"]
        except ValueError as e:
            row["error"] = str(e)
            errors.append(f"{row['label']}: {e}")
        out.append(row)
    return out, errors


def slip(cfg: dict[str, Any], month: str, hours: dict[str, float]) -> dict[str, Any]:
    """One pay month: the monthly slip and (when `bonus` > 0) the bonus slip, with every formula's value."""
    lag = int(cfg.get("work_lag", 1) or 0)
    work_month = _shift(month, lag)
    names: dict[str, Any] = dict(inputs_for(cfg, month))
    names.update({f"work_{k}": v for k, v in inputs_for(cfg, work_month, one_off=False).items()})
    names.update({k: float(v) for k, v in hours.items()})
    names["month_no"] = int(month[5:7])
    # a month can pin the hours too (e.g. the slip already came: months: {"2026-10": {ot_hours: 10}})
    names.update({k: v for k, v in _month_only(cfg, month).items() if k in hours})
    lines, errors = _eval_lines(cfg.get("lines"), names)
    bonus = None
    if float(names.get("bonus", 0) or 0) > 0 and cfg.get("bonus_lines"):
        blines, berr = _eval_lines(cfg.get("bonus_lines"), dict(names))
        bonus, errors = {"lines": blines}, errors + [f"賞与 {e}" for e in berr]
    return {"month": month, "work_month": work_month, "lines": lines, "bonus": bonus, "errors": errors,
            "hours": {k: names.get(k) for k in hours}}


def _totals(s: dict[str, Any]) -> dict[str, Any]:
    tot = [ln for ln in s["lines"] if ln["kind"] == "total"]
    btot = [ln for ln in (s["bonus"] or {}).get("lines", []) if ln["kind"] == "total"]
    return {"month": s["month"], "work_month": s["work_month"], "errors": len(s["errors"]),
            "totals": [{"label": ln["label"], "value": ln["value"]} for ln in tot],
            "bonus_totals": [{"label": ln["label"], "value": ln["value"]} for ln in btot]}


def _work_hours(months: list[str]) -> dict[str, dict[str, float]]:
    """Overtime / working hours per work month from 勤務表 (actual on the sheet, and with the forecast)."""
    from . import timesheet

    data, today, leave = timesheet.load(), timesheet._today(), timesheet.planned_leave()
    out = {}
    for wm in months:
        m = timesheet.month(int(wm[:4]), int(wm[5:7]), data, today, leave)
        out[wm] = {"ot_hours": m["total"]["overtime"], "ot_hours_actual": m["actual"]["overtime"],
                   "work_hours": m["total"]["working"], "work_hours_actual": m["actual"]["working"]}
    return out


def overview(selected: str = "", today: date | None = None, path: Path | None = None) -> dict[str, Any]:
    """Pay months around today (6 back, 2 ahead) with their totals, and the selected month in full."""
    path = path or FILE
    cfg = load(path)
    base = {"file": str(path), "sample": str(SAMPLE), "exists": cfg is not None}
    if cfg is None:
        return base
    today = today or date.today()
    this = f"{today.year:04d}-{today.month:02d}"
    pay_months = [_shift(this, k) for k in range(6, -3, -1)]
    lag = int(cfg.get("work_lag", 1) or 0)
    hours = _work_hours(sorted({_shift(m, lag) for m in pay_months}))
    slips = [slip(cfg, m, hours[_shift(m, lag)]) for m in pay_months]
    sel = next((s for s in slips if s["month"] == selected[:7]), None) or next(s for s in slips if s["month"] == this)
    return {**base, "today": today.isoformat(), "months": [_totals(s) for s in slips], "selected": sel}
