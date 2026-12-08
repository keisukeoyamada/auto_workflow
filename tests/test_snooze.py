"""10日後に再通知 (snooze) for dated reminders and the month-end credit row (offline, temp dirs, dummy text)."""
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from nakama import bizdays, mobile, reminders
from nakama.family import credit

INDEX = Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(reminders, "FILE", tmp_path / "reminders.json")
    monkeypatch.setattr(mobile, "FILE", tmp_path / "ui" / "mobile.json")
    monkeypatch.setattr(credit, "DIR", tmp_path / "credit")
    monkeypatch.setattr(credit, "load_fleet", lambda: SimpleNamespace(credit={"enabled": True}))
    monkeypatch.setattr(bizdays, "holidays", lambda: {})
    return tmp_path


def test_snooze_hides_for_nine_days_and_returns_on_the_tenth(env):
    r = reminders.add("2026-12-20", "ダミー用件", lead_days=1)
    assert [x["id"] for x in reminders.due(date(2026, 12, 25))] == [r["id"]]
    row = reminders.snooze(r["id"], date(2026, 12, 25))
    assert row["snoozed_until"] == "2027-01-04"  # month and year boundary, calendar days
    assert json.loads(reminders.FILE.read_text(encoding="utf-8"))[0]["snoozed_until"] == "2027-01-04"  # persisted
    assert reminders.due(date(2026, 12, 25)) == []
    assert reminders.due(date(2027, 1, 3)) == []  # 9 days later: still hidden
    assert [x["id"] for x in reminders.due(date(2027, 1, 4))] == [r["id"]]  # 10 days later: back


def test_snooze_again_extends_from_that_day_and_done_still_works(env):
    r = reminders.add("2026-12-20", "ダミー用件")
    reminders.snooze(r["id"], date(2026, 12, 25))
    assert reminders.snooze(r["id"], date(2027, 1, 4))["snoozed_until"] == "2027-01-14"
    assert reminders.due(date(2027, 1, 13)) == []
    reminders.set_done(r["id"])
    assert reminders.due(date(2027, 1, 14)) == []


def test_rows_without_snoozed_until_behave_as_before(env):
    reminders.FILE.write_text(json.dumps([{"id": "r001", "date": "2026-12-20", "title": "ダミー", "notify_from": "2026-12-19", "done": False}]))
    assert len(reminders.due(date(2026, 12, 19))) == 1
    with pytest.raises(ValueError):
        reminders.snooze("nope", date(2026, 12, 19))


def test_credit_row_snooze(env):
    assert mobile.credit_row(date(2026, 10, 30))["show"] is True
    assert mobile.credit_snooze(date(2026, 10, 30))["show"] is False
    assert mobile.credit_row(date(2026, 11, 8))["show"] is False  # 9 days later
    assert mobile.credit_row(date(2026, 11, 9))["show"] is True  # 10 days later (carried month still open)
    mobile.credit_snooze(date(2026, 11, 9))
    assert mobile.credit_row(date(2026, 11, 18))["show"] is False


def test_front_end_has_buttons_only_for_dated_reminders():
    html = INDEX.read_text(encoding="utf-8")
    assert html.count("10日後に再通知") >= 3
    assert "/api/reminders/snooze" in html and "/api/mobile/credit_snooze" in html
    # the button sits in the dated-reminder branch (it.kind === "reminder"), not in the recurring overtime one
    i = html.index('data-remsnooze="${')
    assert 'it.kind === "reminder"' in html[i - 300 : i]
    assert "remsnooze" not in html[html.index('it.kind === "overtime"') : html.index('it.kind === "overtime"') + 120]


def test_remsnooze_is_in_click_delegation_selector():
    html = INDEX.read_text(encoding="utf-8")
    i = html.index('closest("[data-answer]')
    sel = html[i : html.index('")', i)]
    assert "[data-remsnooze]" in sel


# q196: 勤怠の提出物 = reminders with a category; link / date can be fixed later
def test_reminder_category_and_update(tmp_path, monkeypatch):
    monkeypatch.setattr(reminders, "FILE", tmp_path / "reminders.json")
    r = reminders.add("2026-12-11", "冬期休暇予定を記入", lead_days=3, category="勤怠")
    plain = reminders.add("2026-12-11", "ほかの用事")
    assert r["category"] == "勤怠" and "category" not in plain and r["notify_from"] == "2026-12-08"
    u = reminders.update(r["id"], link="https://example.com/sheet")
    assert u["link"] == "https://example.com/sheet" and u["title"] == "冬期休暇予定を記入"  # untouched fields stay
    u = reminders.update(r["id"], day="2026-12-18")
    assert (u["date"], u["notify_from"]) == ("2026-12-18", "2026-12-15")  # the notice window moves with the date
    assert reminders.update(r["id"], link="")["link"] == ""
    with pytest.raises(ValueError):
        reminders.update(r["id"], link="javascript:alert(1)")
    with pytest.raises(ValueError):
        reminders.update("r999", title="x")
