"""定例資料の準備: last week's folder -> this week's date, minutes from the template, ToDo of last week, reminders."""
import zipfile
from datetime import date
from types import SimpleNamespace

import pytest

from nakama.work import deckprep as dp


def _docx(path, paras):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="w"><w:body>{body}</w:body></w:document>')


@pytest.fixture()
def meeting(tmp_path, monkeypatch):
    base = tmp_path / "meetings"
    (base / "20261120").mkdir(parents=True)
    (base / "20261127").mkdir()
    (base / "20261127" / "20261127_r1.0_deck.pptx").write_bytes(b"deck")
    _docx(base / "20261127" / "20261127_r1.0_minutes.docx", ["■日時", "x", "■ToDo（敬称略）", "Report A（Sample）", "Ticket B（Sample）", "■合意事項", "y"])
    _docx(base / "YYYYMMDD_minutes_template.docx", ["template"])
    cfg = {"id": "w", "name": "Weekly", "dir": str(base), "meeting_weekday": 4, "prep_weekday": 1,
           "fresh_from_template": {"minutes": "YYYYMMDD_minutes_template.docx"}, "teams_text": ["{name} {date_jp}", "{folder}"]}
    monkeypatch.setattr(dp, "load_fleet", lambda: SimpleNamespace(deck_prep=[cfg], timezone="Asia/Tokyo"))
    monkeypatch.setattr(dp, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(dp, "_today", lambda: date(2026, 12, 1))  # a Tuesday
    return base


def test_status_targets_this_friday_and_reads_last_todo(meeting):
    m = dp.status()["meetings"][0]
    assert (m["target"], m["source"], m["ready"], m["prep_day"]) == ("2026-12-04", "20261127", False, "火")
    assert m["todo"] == ["Report A（Sample）", "Ticket B（Sample）"]
    assert m["teams_text"] == "Weekly 12/4（金）\n20261204"
    assert dp.due_reminders() == [{"id": "w", "name": "Weekly", "target": "2026-12-04"}]
    assert dp.due_reminders(date(2026, 11, 30)) == []  # Monday: before the prep day


def test_prepare_copies_renames_and_refuses_twice(meeting):
    seen = []
    r = dp.prepare("w", edit=lambda path, old, new, s, todo: seen.append((path.name, old, new)) or ["edited"])
    new = meeting / "20261204"
    assert sorted(p.name for p in new.iterdir()) == ["20261204_r1.0_deck.pptx", "20261204_r1.0_minutes.docx"]
    assert zipfile.ZipFile(new / "20261204_r1.0_minutes.docx").read("word/document.xml").count(b"template") == 1  # fresh
    assert seen == [("20261204_r1.0_deck.pptx", "20261127", "20261204")] and r["steps"][-1] == "edited"
    assert dp.status()["meetings"][0]["ready"] and dp.due_reminders() == []
    with pytest.raises(dp.DeckPrepError):
        dp.prepare("w", edit=lambda *a: [])
    dp.check("w", 1, True)
    assert [c["done"] for c in dp.status()["meetings"][0]["checklist"]][:2] == [False, True]


def test_target_date_wraps_to_next_week():
    s = {"meeting_weekday": 4}
    assert dp.target_date(s, date(2026, 12, 4)) == date(2026, 12, 4)   # the meeting day itself
    assert dp.target_date(s, date(2026, 12, 5)) == date(2026, 12, 11)  # Saturday -> next Friday


def test_plan_todo_asks_claude_with_last_rows_and_minutes(meeting, monkeypatch):
    table = {"slide_no": 4, "slide_id": 260, "head_top": 0, "cols": {},
             "rows": [{"top": 1, "cells": {"todo": {"id": 8, "text": "Task A"}, "due": {"id": 9, "text": "11/27(金)"},
                                            "owner": {"id": 10, "text": "Sample"}, "note": {"id": 11, "text": "進行中"}}}]}
    monkeypatch.setattr(dp, "read_todo_table", lambda *a: table)
    asked = {}

    async def ask(prompt, system):
        asked["prompt"] = prompt
        return '{"rows": [{"todo": "Task A", "due": "12/4(金)", "owner": "Sample", "note": "Close", "status": "close", "from": "carried"},'                ' {"todo": "Task B", "due": "12/11(金)", "owner": "Other", "note": "", "status": "open", "from": "new"}], "notes": ""}', 0.01
    monkeypatch.setattr("nakama.state.record_cost", lambda *a, **k: None)
    minutes = dp.minutes_text(meeting / "20261127")
    assert "Report A（Sample）" in minutes
    plan = dp.plan_todo(meeting / "20261127" / "20261127_r1.0_deck.pptx", "20261127", {}, minutes, ask)
    assert "Task A" in asked["prompt"] and "Report A" in asked["prompt"]  # last rows + the minutes go to Claude
    assert [r["todo"] for r in plan["rows"]] == ["Task A", "Task B"] and plan["rows"][0]["status"] == "close"
    monkeypatch.setattr(dp, "read_todo_table", lambda *a: None)
    assert "見つかりません" in dp.plan_todo(meeting / "x.pptx", "20261127", {}, minutes, ask)["error"]


@pytest.mark.parametrize("when, due", [
    ("毎月最終週", {"2026-11-27"}), ("毎月第2週", {"2026-12-11"}), ("毎月第2・4週", {"2026-11-27", "2026-12-11"}),
    ("奇数月\n第1週", set()), ("偶数月\n第2週", {"2026-12-11"}), ("偶数月第1週", {"2026-12-04"}),
    ("毎年3月", set()), ("適宜", set()), ("", set())])
def test_schedule_hit(when, due):
    days = ("2026-11-27", "2026-12-04", "2026-12-11")  # Fridays: Nov 4th (= last), Dec 1st, Dec 2nd
    assert {d for d in days if dp.schedule_hit(when, date.fromisoformat(d))} == due
    assert dp.schedule_hit("毎年3月", date(2027, 3, 5))


def test_monthly_target_asks_and_copies_only_the_newest_deck(tmp_path, monkeypatch):
    base = tmp_path / "monthly"
    (base / "20261119" / "old").mkdir(parents=True)
    (base / "20261119" / "20261015_r1.6_deck.pptx").write_bytes(b"old")
    (base / "20261119" / "20261119_r1.7_deck.pptx").write_bytes(b"new")
    (base / "20261119" / "20261119_r1.0_minutes.docx").write_bytes(b"m")
    cfg = {"id": "m", "name": "Monthly", "dir": str(base), "monthly": True, "meeting_nth": 3, "meeting_weekday": 3,
           "prep_days_before": 10, "copy": "latest_deck", "current_section": "本編", "teams_text": ["{date_slash}", "{deck}"]}
    monkeypatch.setattr(dp, "load_fleet", lambda: SimpleNamespace(deck_prep=[cfg], timezone="Asia/Tokyo"))
    monkeypatch.setattr(dp, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(dp, "_today", lambda: date(2026, 12, 1))
    assert dp.nth_weekday(2026, 12, 3, 3) == date(2026, 12, 17)
    assert dp.target_date(cfg, date(2026, 12, 18)) == date(2027, 1, 21)  # past this month's: next month
    m = dp.status()["meetings"][0]
    assert (m["target"], m["monthly"], m["rule"]) == ("2026-12-17", True, "毎月第3木曜")
    assert m["teams_text"] == "2026/12/17(木)\n20261217_r1.0_deck.pptx"
    assert dp.due_reminders(date(2026, 12, 6)) == [] and len(dp.due_reminders(date(2026, 12, 7))) == 1
    seen = []
    dp.prepare("m", edit=lambda path, old, new, s, todo: seen.append((path.name, old, new)) or [], on="2026-12-24")  # moved to the 4th week
    assert sorted(p.name for p in (base / "20261224").iterdir()) == ["20261224_r1.0_deck.pptx"]
    assert (base / "20261224" / "20261224_r1.0_deck.pptx").read_bytes() == b"new" and seen == [("20261224_r1.0_deck.pptx", "20261119", "20261224")]
    assert dp.target_date(cfg, date(2026, 12, 18)) == date(2026, 12, 24)  # the made folder wins over the rule
    with pytest.raises(dp.DeckPrepError):
        dp.prepare("m", on="2027-12-01")


def test_bump_month_text():
    pat = r"(\d{2})年(\d{1,2})月実績"
    assert dp.bump_month_text("26年9月実績集計結果のご共有", pat) == "26年10月実績集計結果のご共有"
    assert dp.bump_month_text("26年12月実績", pat) == "27年1月実績"
    assert dp.bump_month_text("9月分の報告", pat) == "9月分の報告"  # not the pattern: unchanged


def test_seasonal_agenda_reminder(monkeypatch):
    from datetime import date

    from nakama.work import deckprep as dp
    monkeypatch.setattr(dp, "specs", lambda: [{"id": "w", "name": "週次", "houpa_check": {
        "seasonal": [{"contains": "移管", "months": [3, 9], "note": "4月・10月から"}]}}])
    assert [x["topic"] for x in dp.seasonal_reminders(date(2027, 3, 1))] == ["移管"]
    assert dp.seasonal_reminders(date(2027, 4, 1)) == []
