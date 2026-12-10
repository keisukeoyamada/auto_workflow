"""給与計算: the formula engine and the local file (dummy numbers only)."""
from datetime import date

import pytest

from nakama.work import payroll

HOURS = {"ot_hours": 10.0, "ot_hours_actual": 6.0, "work_hours": 170.0, "work_hours_actual": 120.0}


def test_evaluate_arithmetic_and_rounding():
    assert payroll.evaluate("ceil(2490 * 1.25 * 1.6)", {}) == 4980  # float noise must not ceil to 4981
    assert payroll.evaluate("round(29247.7, -1)", {}) == 29250
    assert payroll.evaluate("round(2.5)", {}) == 3  # half up, not Python's half to even
    assert payroll.evaluate("round50(540.5)", {}) == 540 and payroll.evaluate("round50(540.51)", {}) == 541
    assert payroll.evaluate("x * 2 if x > 1 else 0", {"x": 3}) == 6


def test_piecewise_picks_first_row_at_or_above():
    rows = "[[100, 0, 10], [200, 0.5, 0], [inf, 1, -100]]"
    assert payroll.evaluate(f"piecewise(50, {rows})", {}) == 10
    assert payroll.evaluate(f"piecewise(150, {rows})", {}) == 75
    assert payroll.evaluate(f"piecewise(500, {rows})", {}) == 400


@pytest.mark.parametrize("bad", ["__import__('os')", "x.real", "open('f')", "[i for i in [1]]", "'a' * 3", "y + 1"])
def test_evaluate_rejects_anything_else(bad):
    with pytest.raises(ValueError):
        payroll.evaluate(bad, {"x": 1})


def _cfg():
    return {
        "work_lag": 1,
        "inputs": {"annual_base": 3600000, "monthly_hours": 160, "rate": 0.01, "bonus": 0},
        "periods": {"2026-07": {"annual_base": 4200000}, "2026-09": {"rate": 0.02}},
        "months": {"2026-12": {"bonus": 100000}, "2026-10": {"ot_hours": 2}},
        "lines": [
            {"key": "base", "label": "基本給", "kind": "pay", "formula": "ceil(annual_base / 12)"},
            {"key": "hourly", "label": "時給", "kind": "info", "tile": True, "formula": "round(ceil(work_annual_base / 12) / monthly_hours)"},
            {"key": "ot", "label": "時間外", "kind": "pay", "formula": "ceil(ot_hours * hourly * 1.25)"},
            {"key": "gross", "label": "支給合計", "kind": "total", "formula": "base + ot"},
            {"key": "cut", "label": "控除", "kind": "deduct", "formula": "floor(gross * rate)"},
            {"key": "net", "label": "差引", "kind": "total", "formula": "gross - cut"},
        ],
        "bonus_lines": [{"key": "b_net", "label": "賞与 差引", "kind": "total", "formula": "bonus * 0.8"}],
    }


def test_slip_uses_periods_and_the_work_month_rate():
    s = payroll.slip(_cfg(), "2026-07", HOURS)
    v = {ln["key"]: ln["value"] for ln in s["lines"]}
    assert s["work_month"] == "2026-06"
    assert v["base"] == 350000  # raised from this pay month
    assert v["hourly"] == 1875  # but the overtime worked in June is paid at the old base: 300000 / 160
    assert v["ot"] == 23438 and v["cut"] == 3734 and v["net"] == 369704
    assert s["bonus"] is None and s["errors"] == []


def test_slip_month_overrides_and_bonus():
    assert {ln["key"]: ln["value"] for ln in payroll.slip(_cfg(), "2026-10", HOURS)["lines"]}["ot"] == 5470  # 2 h pinned, at the September base (350000 / 160 = 2188)
    s = payroll.slip(_cfg(), "2026-12", HOURS)
    assert s["bonus"]["lines"][0]["value"] == 80000


def test_slip_reports_a_broken_line_and_keeps_going():
    cfg = _cfg()
    cfg["lines"].insert(0, {"key": "oops", "label": "壊れた行", "formula": "nope * 2"})
    s = payroll.slip(cfg, "2026-07", HOURS)
    assert s["lines"][0]["error"] and s["errors"][0].startswith("壊れた行")
    assert s["lines"][-1]["value"] == 369704


def test_overview_without_the_file(tmp_path):
    d = payroll.overview(path=tmp_path / "payroll.yaml")
    assert d["exists"] is False and d["sample"].endswith("payroll.example.yaml")


def test_overview_reads_the_file(tmp_path, monkeypatch):
    import yaml

    f = tmp_path / "payroll.yaml"
    f.write_text(yaml.safe_dump(_cfg(), allow_unicode=True), encoding="utf-8")
    sheet = lambda m: {"on_sheet": 20, "business_days": 20, "forecast_days": 0, "missing_past": 0,
                       "ended": m < "2026-08", "complete": m < "2026-08"}
    monkeypatch.setattr(payroll, "_work_hours", lambda months: {m: {"hours": HOURS, "sheet": sheet(m)} for m in months})
    monkeypatch.setattr(payroll, "_first_sheet_month", lambda: "2025-01")
    d = payroll.overview("2026-07", today=date(2026, 8, 15), path=f)
    sel = d["selected"]
    assert sel["month"] == "2026-07" and sel["basis"] == "actual"  # the work month (June) is complete on the sheet
    months = [m["month"] for m in d["months"]]
    assert months[0] == "2025-02" and months[-1] == "2026-10"  # the first sheet month (2025-01) is paid in 2025-02
    aug = next(m for m in d["months"] if m["month"] == "2026-08")
    assert aug["default_basis"] == "actual" and next(m for m in d["months"] if m["month"] == "2026-09")["default_basis"] == "forecast"
    # actual: 6 h on the sheet so far; forecast: 10 h with the forecast
    # (paid in August for July, at the raised base: 350000 / 160 = 2188)
    assert aug["actual"]["gross"] == 350000 + 16410 and aug["forecast"]["gross"] == 350000 + 27350
    assert payroll.overview("2026-09", "actual", today=date(2026, 8, 15), path=f)["selected"]["basis"] == "actual"


def test_money_includes_the_bonus():
    s = payroll.slip(_cfg(), "2026-12", HOURS)
    mo = s["money"]
    assert mo["bonus_net"] == 80000 and mo["bonus_gross"] == 80000  # the only bonus total line
    assert mo["total_net"] == mo["net"] + 80000


def test_actual_basis_uses_sheet_hours_only():
    v = lambda b: {ln["key"]: ln["value"] for ln in payroll.slip(_cfg(), "2026-07", HOURS, b)["lines"]}
    assert v("actual")["ot"] == 14063 and v("forecast")["ot"] == 23438  # 6 h vs 10 h at 1875 x 1.25


def test_sample_file_evaluates_cleanly():
    cfg = payroll.load(payroll.SAMPLE)
    for m in ("2026-06", "2026-07", "2026-12"):
        assert payroll.slip(cfg, m, HOURS)["errors"] == []


def test_shift_crosses_year_both_ways():
    assert payroll._shift("2026-01", 1) == "2025-12"
    assert payroll._shift("2026-12", -2) == "2027-02"
