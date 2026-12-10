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
  years:       {YYYY: {gross, net, ...}}  # a whole year's actual (e.g. the withholding slip) when its months are not here
  projection:  {years, raise_month, growth: {input: rate}, bonus, bonus_months, hours: {...}, events: {"YYYY-MM": {input: x}}}
months may also hold the slip's actual amounts: actual_gross / actual_net / actual_bonus_gross / actual_bonus_net
(the annual totals use them before the formulas).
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


BASES = {"actual": "勤怠実績のみ", "forecast": "予測込み"}


def slip(cfg: dict[str, Any], month: str, hours: dict[str, float], basis: str = "forecast",
         over: dict[str, float] | None = None) -> dict[str, Any]:
    """One pay month: the monthly slip and (when `bonus` > 0) the bonus slip, with every formula's value.
    basis "actual": ot_hours / work_hours are only what is on 勤務表 so far; "forecast": with the forecast."""
    basis = basis if basis in BASES else "forecast"
    lag = int(cfg.get("work_lag", 1) or 0)
    work_month = _shift(month, lag)
    names: dict[str, Any] = dict(inputs_for(cfg, month))
    names.update({f"work_{k}": v for k, v in inputs_for(cfg, work_month, one_off=False).items()})
    names.update(over or {})  # the projection: grown inputs (annual_base, work_annual_base, bonus ...)
    names.update({k: float(v) for k, v in hours.items()})
    if basis == "actual":
        names.update({k: names[f"{k}_actual"] for k in ("ot_hours", "work_hours") if f"{k}_actual" in names})
    names["month_no"] = int(month[5:7])
    # a month can pin the hours too (e.g. the slip already came: months: {"2026-10": {ot_hours: 10}})
    names.update({k: v for k, v in _month_only(cfg, month).items() if k in hours})
    lines, errors = _eval_lines(cfg.get("lines"), names)
    bonus = None
    if float(names.get("bonus", 0) or 0) > 0 and cfg.get("bonus_lines"):
        blines, berr = _eval_lines(cfg.get("bonus_lines"), dict(names))
        bonus, errors = {"lines": blines}, errors + [f"賞与 {e}" for e in berr]
    return {"month": month, "work_month": work_month, "basis": basis, "lines": lines, "bonus": bonus,
            "errors": errors, "hours": {k: names.get(k) for k in hours}, "money": _money(cfg, lines, bonus)}


def _money(cfg: dict[str, Any], lines: list[dict], bonus: dict | None) -> dict[str, Any]:
    """額面 / 手取り of the month: the lines named gross_key / net_key (default gross / net), plus the bonus."""
    val = {ln["key"]: ln["value"] for ln in lines}
    gross, net = val.get(str(cfg.get("gross_key") or "gross")), val.get(str(cfg.get("net_key") or "net"))
    b_tot = [ln for ln in (bonus or {}).get("lines", []) if ln["kind"] == "total"]
    b_gross = next((ln["value"] for ln in (bonus or {}).get("lines", []) if ln["key"] == cfg.get("bonus_gross_key")), None)
    b_gross = b_gross if b_gross is not None else (b_tot[0]["value"] if b_tot else None)
    b_net = b_tot[-1]["value"] if b_tot else None  # the last total line of the bonus slip is its take-home
    add = lambda a, b: None if a is None else a + (b or 0)
    return {"gross": gross, "net": net, "bonus_gross": b_gross, "bonus_net": b_net,
            "total_gross": add(gross, b_gross), "total_net": add(net, b_net)}


def _work_hours(months: list[str]) -> dict[str, dict[str, Any]]:
    """Per work month from 勤務表: overtime / working hours (sheet only and with the forecast) and how much
    of the month is on the sheet."""
    from . import timesheet

    data, today, leave = timesheet.load(), timesheet._today(), timesheet.planned_leave()
    out = {}
    for wm in months:
        m = timesheet.month(int(wm[:4]), int(wm[5:7]), data, today, leave)
        ended = wm < today.isoformat()[:7]
        out[wm] = {"hours": {"ot_hours": m["total"]["overtime"], "ot_hours_actual": m["actual"]["overtime"],
                             "work_hours": m["total"]["working"], "work_hours_actual": m["actual"]["working"]},
                   "sheet": {"on_sheet": m["on_sheet"], "business_days": m["business_days"],
                             "forecast_days": m["basis"]["forecast_days"], "missing_past": m["missing_past"],
                             "ended": ended, "complete": ended and m["basis"]["forecast_days"] == 0}}
    return out


def _first_sheet_month() -> str:
    from . import timesheet

    days = timesheet.load()["days"]
    return min(days)[:7] if days else ""


def overview(selected: str = "", basis: str = "", today: date | None = None, path: Path | None = None) -> dict[str, Any]:
    """Pay months from the first 勤務表 month (at least 6 back, at most 24) to 2 ahead, each with 額面 / 手取り
    on both bases, and the selected month in full on the chosen basis (default: actual once the sheet is complete)."""
    path = path or FILE
    cfg = load(path)
    base = {"file": str(path), "sample": str(SAMPLE), "exists": cfg is not None, "bases": BASES}
    if cfg is None:
        return base
    today = today or date.today()
    this = f"{today.year:04d}-{today.month:02d}"
    lag = int(cfg.get("work_lag", 1) or 0)
    first = _first_sheet_month()
    back = 6
    if first:  # reach back to the first month on the sheet, within two years
        since = (int(this[:4]) * 12 + int(this[5:7])) - (int(first[:4]) * 12 + int(first[5:7]))
        back = min(24, max(back, since - lag))  # the first work month is paid `lag` months later
    pay_months = [_shift(this, k) for k in range(back, -3, -1)]
    work = _work_hours(sorted({_shift(m, lag) for m in pay_months}))
    months = []
    for m in pay_months:
        w = work[_shift(m, lag)]
        both = {b: slip(cfg, m, w["hours"], b) for b in BASES}
        months.append({"month": m, "work_month": both["actual"]["work_month"], "sheet": w["sheet"],
                       "default_basis": "actual" if w["sheet"]["complete"] else "forecast",
                       "errors": len(both["forecast"]["errors"]), "slip_actual": slip_actual(cfg, m),
                       **{b: both[b]["money"] for b in BASES}})
    row = next((r for r in months if r["month"] == selected[:7]), None) or next(r for r in months if r["month"] == this)
    chosen = basis if basis in BASES else row["default_basis"]
    sel = slip(cfg, row["month"], work[row["work_month"]]["hours"], chosen)
    sel["sheet"] = row["sheet"]
    return {**base, "today": today.isoformat(), "months": months, "selected": sel,
            "annual": annual(cfg, today, months, work)}


# ---------- the year: actual (slips) + estimate (勤怠 and the formulas) + projection (growth assumptions) ----------
ACTUAL = {"actual_gross": "gross", "actual_net": "net", "actual_bonus_gross": "bonus_gross", "actual_bonus_net": "bonus_net"}


def slip_actual(cfg: dict[str, Any], month: str) -> dict[str, float] | None:
    """The pay slip's own amounts for the month, when written in months: (else None)."""
    vals = _month_only(cfg, month)
    return {v: vals[k] for k, v in ACTUAL.items() if k in vals} or None


def _growth(p: dict[str, Any], month: str, this: str) -> dict[str, float]:
    """Multipliers for the inputs as of `month`: one growth step per raise month after this month, then events."""
    rm = int(p.get("raise_month") or 6)
    steps = sum(1 for y in range(int(this[:4]), int(month[:4]) + 1) if this < f"{y:04d}-{rm:02d}" <= month)
    mult = {str(k): (1 + float(g)) ** steps for k, g in (p.get("growth") or {}).items()}
    for start, ev in sorted(((str(k), v) for k, v in (p.get("events") or {}).items()), key=lambda kv: kv[0]):
        if start <= month:
            for k, x in _num_map(ev).items():
                mult[k] = mult.get(k, 1.0) * x
    return mult


def _projected(cfg: dict[str, Any], month: str, this: str, hours: dict[str, float]) -> dict[str, Any]:
    """A month beyond 勤務表's forecast: today's inputs grown by the assumptions, average hours."""
    p = cfg.get("projection") or {}
    lag = int(cfg.get("work_lag", 1) or 0)
    work_month = _shift(month, lag)
    pay_in, work_in = inputs_for(cfg, month), inputs_for(cfg, work_month, one_off=False)
    over = {k: pay_in[k] * x for k, x in _growth(p, month, this).items() if k in pay_in}
    over.update({f"work_{k}": work_in[k] * x for k, x in _growth(p, work_month, this).items() if k in work_in})
    bonus_months = [int(b) for b in (p.get("bonus_months") or [])]
    if int(month[5:7]) in bonus_months and "bonus" not in _month_only(cfg, month):
        over["bonus"] = float(p.get("bonus") or 0) * _growth(p, month, this).get("bonus", 1.0)
    return slip(cfg, month, hours, "forecast", over)["money"]


def _avg_hours(cfg: dict[str, Any], work: dict[str, dict[str, Any]]) -> dict[str, float]:
    """Hours for projected months: projection.hours, else the average of the last 12 complete months on 勤務表."""
    done = [w["hours"] for _, w in sorted(work.items()) if w["sheet"]["complete"]][-12:]
    avg = {k: round(sum(h[f"{k}_actual"] for h in done) / len(done), 1) if done else 0.0 for k in ("ot_hours", "work_hours")}
    hours = {"ot_hours": avg["ot_hours"], "ot_hours_actual": avg["ot_hours"],
             "work_hours": avg["work_hours"], "work_hours_actual": avg["work_hours"]}
    for k, v in _num_map((cfg.get("projection") or {}).get("hours")).items():
        hours[k] = v
        if f"{k}_actual" in hours:
            hours[f"{k}_actual"] = v
    return hours


def annual(cfg: dict[str, Any], today: date, rows: list[dict], work: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Per calendar year of pay dates: 額面 / 手取り of salary and bonus. Each month takes the slip's actual
    amounts if written, else the estimate (勤怠 + formulas, the month's default basis), else the projection."""
    p = cfg.get("projection") or {}
    this = f"{today.year:04d}-{today.month:02d}"
    by_month = {r["month"]: r for r in rows}
    last_row = max(by_month) if by_month else this
    hours = _avg_hours(cfg, work)
    known = {int(k): _num_map(v) for k, v in (cfg.get("years") or {}).items()}
    first = min([*known, int(rows[0]["month"][:4]) if rows else today.year])
    out = []
    for y in range(first, today.year + int(p.get("years", 3) or 0) + 1):
        if y in known:  # a whole year from e.g. the withholding slip
            k = known[y]
            out.append({"year": y, "source": "year", "gross": k.get("gross"), "net": k.get("net"),
                        "salary_gross": k.get("salary_gross"), "bonus_gross": k.get("bonus_gross"),
                        "salary_net": k.get("salary_net"), "bonus_net": k.get("bonus_net"), "counts": {"actual": 12}})
            continue
        tot = dict.fromkeys(("salary_gross", "salary_net", "bonus_gross", "bonus_net"), 0.0)
        counts = dict.fromkeys(("actual", "estimate", "projection", "missing"), 0)
        for mo in range(1, 13):
            m = f"{y:04d}-{mo:02d}"
            act = slip_actual(cfg, m) or {}
            if m in by_month:
                est, kind = by_month[m][by_month[m]["default_basis"]], "estimate"
            elif m > last_row:
                est, kind = _projected(cfg, m, this, hours), "projection"
            else:
                est, kind = None, "missing"
            if "gross" in act:
                kind = "actual"
            counts[kind] += 1
            for part, g, n in (("salary", "gross", "net"), ("bonus", "bonus_gross", "bonus_net")):
                src = act if g in act else (est or {})
                tot[f"{part}_gross"] += src.get(g) or 0
                tot[f"{part}_net"] += src.get(n) or 0
        out.append({"year": y, "source": "months", "counts": counts,
                    "gross": tot["salary_gross"] + tot["bonus_gross"], "net": tot["salary_net"] + tot["bonus_net"],
                    **{k: round(v) for k, v in tot.items()}})
    return {"years": out, "assumptions": {"growth": p.get("growth") or {}, "raise_month": int(p.get("raise_month") or 6),
                                          "bonus": p.get("bonus"), "bonus_months": p.get("bonus_months") or [],
                                          "events": p.get("events") or {}, "hours": {k: hours[k] for k in ("ot_hours", "work_hours")}}}
