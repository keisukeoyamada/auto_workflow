"""勤務表: screenshot -> hours per day, monthly actual + forecast, overtime pay, Kintai leave gaps, Excel."""
import base64
import json
from datetime import date

import pytest

from nakama.work import timesheet as ts


@pytest.fixture()
def sheet(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, "FILE", tmp_path / "timesheet.json")
    monkeypatch.setattr(ts, "CALENDAR", tmp_path / "calendar.json")
    monkeypatch.setattr(ts, "XLSX", tmp_path / "勤務表.xlsx")
    monkeypatch.setattr(ts, "config", lambda: {"monthly_salary": 320000, "standard_hours": 160, "member": "Me"})
    monkeypatch.setattr("nakama.state.record_cost", lambda *a, **k: None)
    return tmp_path


def _reply(days, notes=""):
    async def ask(image, media, prompt):
        return "```json\n" + json.dumps({"days": days, "notes": notes}) + "\n```", 0.01
    return ask


IMG = base64.b64encode(b"\x89PNG fake").decode()


def test_import_keeps_hours_only_and_undo(sheet):
    days = [{"date": "2026-11-16", "working": 7, "schedule": 8, "overtime": 0, "leave": 1, "holiday": 0, "code": "Client X"},
            {"date": "2026-11-17", "working": 9.7, "schedule": 8, "overtime": 1.7, "leave": 0, "holiday": 0},
            {"date": "bad", "working": 3}]
    r = ts.import_image(IMG, ask=_reply(days, "11/18 がにじんでいた"))
    assert (r["from"], r["to"], len(r["days"])) == ("2026-11-16", "2026-11-17", 2)
    saved = json.loads((sheet / "timesheet.json").read_text(encoding="utf-8"))
    assert saved["days"]["2026-11-17"] == {"working": 9.7, "schedule": 8.0, "overtime": 1.7, "leave": 0.0, "holiday": 0.0}
    assert "Client X" not in json.dumps(saved, ensure_ascii=False)  # names never stored
    ts.import_image(IMG, ask=_reply([{"date": "2026-11-17", "working": 10, "schedule": 8, "overtime": 2}]))
    assert ts.load()["days"]["2026-11-17"]["overtime"] == 2.0  # a later screenshot wins
    ts.undo_last()
    assert ts.load()["days"]["2026-11-17"]["overtime"] == 1.7
    ts.undo_last()
    assert ts.load()["days"] == {}
    with pytest.raises(ValueError):
        ts.undo_last()


def test_unreadable_screenshot_is_refused(sheet):
    with pytest.raises(ValueError):
        ts.import_image(IMG, ask=_reply([]))
    with pytest.raises(ValueError):
        ts.import_image("not base64!!")


def test_month_forecast_uses_3_month_average_and_leave(sheet):
    # Aug-Oct: 1.0, 2.0 and 3.0 h overtime per worked day -> average 2.0; July (4 months back) is ignored
    rows = {"2026-07-01": 10.0, "2026-08-03": 1.0, "2026-09-01": 2.0, "2026-10-01": 3.0}
    ts._save({"days": {d: {"working": 8 + ot, "schedule": 8, "overtime": ot, "leave": 0, "holiday": 0} for d, ot in rows.items()},
              "imports": []})
    leave = {"2026-11-20": {"kind": "有休", "level": "off", "hours": "終日"}, "2026-11-19": {"kind": "午後休", "level": "partial", "hours": ""}}
    m = ts.month(2026, 11, today=date(2026, 11, 1), leave=leave)
    assert m["avg_overtime"] == 2.0
    by = {r["date"]: r for r in m["days"]}
    assert by["2026-11-20"]["forecast"]["schedule"] == 0 and by["2026-11-20"]["forecast"]["overtime"] == 0
    assert by["2026-11-19"]["forecast"]["schedule"] == 4
    assert by["2026-11-21"]["forecast"] is None  # Saturday
    biz = m["business_days"]
    assert m["forecast"]["schedule"] == pytest.approx((biz - 1) * 8 - 4)
    assert m["forecast"]["overtime"] == pytest.approx((biz - 1) * 2.0)
    assert m["pay"]["hourly"] == 2000


def test_pay_above_60_hours_uses_the_higher_rate(sheet):
    assert ts.pay(10) == {"hourly": 2000, "amount": 25000}          # 10 x 2000 x 1.25
    assert ts.pay(70)["amount"] == 60 * 2000 * 1.25 + 10 * 2000 * 1.5
    ts_config = ts.config
    try:
        ts.config = lambda: {}
        assert ts.pay(10) is None                                    # no salary: no amount
    finally:
        ts.config = ts_config


def test_leave_gaps_from_kintai(sheet):
    (sheet / "calendar.json").write_text(json.dumps({"entries": [
        {"date": "2026-11-24", "member": "Me", "kind": "有休", "level": "off"},
        {"date": "2026-11-25", "member": "Me", "kind": "有休", "level": "off"},
        {"date": "2026-11-26", "member": "Someone", "kind": "有休", "level": "off"},
        {"date": "2026-11-27", "member": "Me", "kind": "時間変更", "level": "partial"}]}, ensure_ascii=False), encoding="utf-8")
    ts._save({"days": {"2026-11-25": {"working": 0, "schedule": 8, "overtime": 0, "leave": 8, "holiday": 0}}, "imports": []})
    gaps = ts.leave_gaps(date(2026, 11, 30))
    assert [(g["date"], g["on_sheet"]) for g in gaps] == [("2026-11-24", False)]  # 25th entered, 26th not mine, 27th not leave


def test_export_xlsx(sheet, monkeypatch):
    from openpyxl import load_workbook

    monkeypatch.setattr(ts, "_today", lambda: date(2026, 11, 30))
    ts._save({"days": {"2026-11-16": {"working": 9.5, "schedule": 8, "overtime": 1.5, "leave": 0, "holiday": 0}}, "imports": []})
    r = ts.export_xlsx()
    wb = load_workbook(r["path"])
    assert wb.sheetnames[0] == "集計" and "2026-11" in wb.sheetnames
    nov = {row[0].value: row for row in wb["2026-11"].iter_rows(min_row=2)}
    assert nov["2026-11-16"][2].value == "実績" and nov["2026-11-16"][5].value == 1.5
    assert any(c.value == "2026-11" for c in wb["集計"]["A"])


def test_codes_actual_forecast_and_undo(sheet):
    days = [{"date": "2026-11-16", "working": 8, "schedule": 8, "overtime": 0}, {"date": "2026-11-17", "working": 10, "schedule": 8, "overtime": 2}]
    codes = [{"code": "P-1", "name": "Sample project", "kind": "work", "hours": {"2026-11-16": 6, "2026-11-17": 7.5}},
             {"code": "P-2", "name": "", "kind": "work", "hours": {"2026-11-16": 2, "2026-11-17": 2.5, "1999-01-01": 3}},
             {"code": "VAC", "kind": "leave", "hours": {}}, {"name": "no code", "hours": {"2026-11-16": 1}}]
    async def ask(image, media, prompt):
        return json.dumps({"days": days, "codes": codes}), 0.01
    r = ts.import_image(IMG, ask=ask)
    assert r["codes"] == 3
    assert ts.load()["codes"]["2026-11-17"] == {"P-1": 7.5, "P-2": 2.5}  # days outside the screenshot dropped
    nov = ts.month(2026, 11, today=date(2026, 11, 18), leave={})["codes"]
    assert [(c["code"], c["actual"]) for c in nov["rows"]] == [("P-1", 13.5), ("P-2", 4.5)]
    dec = ts.month(2026, 12, today=date(2026, 12, 1), leave={})["codes"]  # forecast split 13.5 : 4.5 = 75% : 25%
    p1, p2 = dec["rows"]
    assert p1["share"] == 0.75 and p1["forecast"] == pytest.approx(dec["forecast_hours"] * 0.75, abs=0.1)
    assert p2["forecast"] == pytest.approx(dec["forecast_hours"] * 0.25, abs=0.1)
    ts.undo_last()
    assert ts.load()["codes"] == {}


def test_halves_status_and_hourly_leave(sheet):
    full = {"working": 8, "schedule": 8, "overtime": 0, "leave": 0, "holiday": 0}
    ts._save({"days": {"2026-10-01": full, "2026-11-02": full}, "imports": []})
    o = ts.overview("2026-11")
    nov = {h["name"]: h["status"] for h in o["selected"]["halves"]}
    assert nov == {"15P": "partial", "30P": "open" if ts._today() <= date(2026, 11, 30) else "missing"}
    assert {(p["month"], p["name"]) for p in o["missing_periods"]} >= {("2026-10", "15P"), ("2026-10", "30P")}
    assert o["months"][0]["month"] == "2026-10"  # all months from the first on the sheet
    assert ts._leave_hours({"kind": "有休", "level": "partial", "hours": "16:00-19:00"}, 8) == 3
    assert ts._leave_hours({"kind": "有休", "level": "partial", "hours": "10:00-15:00"}, 8) == 4  # lunch hour not counted
    assert ts._leave_hours({"kind": "時間変更", "level": "partial", "hours": "10:00-15:00"}, 8) == 0
    m = ts.month(2026, 12, today=date(2026, 11, 30), leave={})
    assert m["report"].startswith("12月 実働見込み ") and m["basis"]["months"] == ["2026-10"]  # the running month is left out of a future month


# ---------- reading the timesheet site (timesheet.reader) ----------

class _Proc:
    def __init__(self, out, code=0):
        self.stdout, self.returncode = out.encode("utf-8"), code


def _reader(monkeypatch, today="2026-12-08"):
    cfg = {"reader": {"label": "サイトから読む", "command": ["reader-tool", "--x"]}}
    monkeypatch.setattr(ts, "config", lambda: cfg)
    monkeypatch.setattr(ts, "_today", lambda: date.fromisoformat(today))


def test_reader_periods_offer_this_and_previous_half():
    assert [p["end"] for p in ts.reader_periods(date(2026, 12, 8))] == ["2026-12-15", "2026-11-30"]
    assert [p["end"] for p in ts.reader_periods(date(2026, 12, 20))] == ["2026-12-31", "2026-12-15"]
    assert [p["end"] for p in ts.reader_periods(date(2027, 1, 3))] == ["2027-01-15", "2026-12-31"]
    assert ts.reader_periods(date(2026, 12, 20))[0] == {"end": "2026-12-31", "from": "2026-12-16", "name": "2026-12 30P"}


def test_reader_hidden_without_command(sheet, monkeypatch):
    monkeypatch.setattr(ts, "config", lambda: {"reader": {"label": "x"}})
    assert ts.reader_info() is None
    with pytest.raises(ValueError):
        ts.import_from_reader("2026-11-30")


def test_reader_merges_past_days_and_drops_the_future(sheet, monkeypatch):
    _reader(monkeypatch)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        days = [{"date": f"2026-12-{d:02d}", "working": 9 if d < 8 else 0, "schedule": 8, "overtime": 1 if d < 8 else 0,
                 "leave": 0, "holiday": 0} for d in range(1, 16)]
        codes = [{"code": "C1", "name": "Work", "kind": "work", "hours": {"2026-12-01": 9, "2026-12-10": 8}}]
        return _Proc("progress line\n" + json.dumps({"from": "2026-12-01", "to": "2026-12-15", "days": days, "codes": codes}))

    r = ts.import_from_reader("2026-12-15", run=run)
    assert seen["cmd"] == ["reader-tool", "--x", "--period", "2026-12-15"]
    # 12/8 (today, still empty) and the days after it stay forecast
    assert (r["from"], r["to"], len(r["days"])) == ("2026-12-01", "2026-12-07", 7)
    ts.undo_last()


def test_reader_leaves_unentered_workdays_to_the_forecast(sheet, monkeypatch):
    _reader(monkeypatch)

    def sheet_of(rows):
        days = [{"date": d, "working": w, "schedule": s, "overtime": 0, "leave": lv, "holiday": 0} for d, w, s, lv in rows]
        return lambda cmd, **kw: _Proc(json.dumps({"days": days, "notes": "状態: New"}))

    # nothing booked at all (a period not filled in yet): refused, nothing stored
    with pytest.raises(ValueError, match="まだ時間が入っていません"):
        ts.import_from_reader("2026-12-15", run=sheet_of([("2026-12-01", 0, 8, 0), ("2026-12-05", 0, 0, 0)]))
    assert ts.load()["days"] == {}
    # filled in up to 12/2: 12/3 (a workday, empty) stays forecast; the weekend and a leave day are kept
    r = ts.import_from_reader("2026-12-15", run=sheet_of([("2026-12-01", 9, 8, 0), ("2026-12-02", 0, 8, 8), ("2026-12-03", 0, 8, 0),
                                                         ("2026-12-05", 0, 0, 0)]))
    assert sorted(r["days"]) == ["2026-12-01", "2026-12-02", "2026-12-05"]
    data = ts.load()
    assert "2026-12-10" not in data["days"] and "2026-12-10" not in data["codes"]
    assert data["imports"][-1]["source"] == "reader"
    ts.undo_last()
    assert ts.load()["days"] == {}


def test_reader_errors_are_reported_and_period_checked(sheet, monkeypatch):
    _reader(monkeypatch)
    with pytest.raises(ValueError, match="サインイン"):
        ts.import_from_reader("2026-11-30", run=lambda cmd, **kw: _Proc(json.dumps({"error": "X", "message": "サインインが必要です"}), 1))
    with pytest.raises(ValueError, match="JSON"):
        ts.import_from_reader("2026-11-30", run=lambda cmd, **kw: _Proc("not json"))
    for bad in ("2026-11-20", "2026-12-31", "nope"):  # not a period end / a future period / not a date
        with pytest.raises(ValueError):
            ts.import_from_reader(bad, run=lambda cmd, **kw: _Proc("{}"))
    assert ts.load()["days"] == {}


def test_reader_refuses_a_second_run_while_busy(sheet, monkeypatch):
    _reader(monkeypatch)
    ts._reader_lock.acquire()
    try:
        assert ts.reader_info()["busy"] is True
        with pytest.raises(ValueError, match="読み取り中"):
            ts.import_from_reader("2026-11-30", run=lambda cmd, **kw: _Proc("{}"))
    finally:
        ts._reader_lock.release()
