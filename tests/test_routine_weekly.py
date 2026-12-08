"""Weekly routines keep one status per week: a new Monday starts as 未着手, last week's state does not carry over (q200)."""
import json
from datetime import date, datetime

import pytest

from nakama import routines


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setattr(routines, "ROUTINES_FILE", tmp_path / "routines.json")
    monkeypatch.setattr(routines, "PROGRESS_DIR", tmp_path / "progress")
    monkeypatch.setattr(routines, "NOTES_DIR", tmp_path / "notes")
    rows = [{"id": "w1", "name": "週次確認", "schedule_text": "毎週月曜", "rule": {"type": "weekly", "weekday": 0, "every": 1},
             "mine": True, "active": True},
            {"id": "m1", "name": "月次", "schedule_text": "1-3営業日", "rule": {"type": "monthly", "windows": [[1, 3]]},
             "mine": True, "active": True}]
    (tmp_path / "routines.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def row(items, rid):
    return next(i for i in items if i["id"] == rid)


def test_each_week_has_its_own_status(rt, monkeypatch):
    tue = date(2026, 12, 8)                                     # 12/7 is Monday
    w = row(routines.items_for_month(2026, 12, tue), "w1")
    assert (w["start"], w["status"], w["occurrence"]) == ("2026-12-07", "todo", "2026-12-07")
    routines.set_progress("w1", "2026-12", "doing", "2026-12-07")
    assert row(routines.items_for_month(2026, 12, tue), "w1")["status"] == "doing"   # this week's stays until done
    routines.set_progress("w1", "2026-12", "done", "2026-12-07")
    nxt = row(routines.items_for_month(2026, 12, tue), "w1")
    assert (nxt["start"], nxt["status"]) == ("2026-12-14", "todo")                   # done -> next Monday, 未着手
    assert row(routines.items_for_month(2026, 12, date(2026, 12, 15)), "w1")["status"] == "todo"
    view = next(r for r in routines.month_view("2026-12")["rows"] if r["id"] == "w1")
    assert view["window_status"][:2] == ["done", "todo"]


def test_old_month_level_status_only_counts_for_its_week(rt):
    # written before weeks existed: 'review' on 12/1 (the 11/30 week has no December occurrence; 12/7 is next)
    (rt / "progress").mkdir()
    (rt / "progress" / "2026-12.json").write_text(json.dumps({"w1": {"status": "review", "updated": "2026-12-08T00:33"}}),
                                                  encoding="utf-8")
    assert row(routines.items_for_month(2026, 12, date(2026, 12, 8)), "w1")["status"] == "review"    # the 12/7 week
    assert row(routines.items_for_month(2026, 12, date(2026, 12, 15)), "w1")["status"] == "todo"     # not the 12/14 week


def test_skip_is_for_the_whole_month_and_monthly_is_unchanged(rt):
    routines.set_progress("w1", "2026-12", "skip")
    assert {s for s in next(r for r in routines.month_view("2026-12")["rows"] if r["id"] == "w1")["window_status"]} == {"skip"}
    routines.set_progress("w1", "2026-12", "todo", "2026-12-14")                     # back from 今月なし
    assert routines.progress("2026-12")["w1"].get("status") is None
    routines.set_progress("m1", "2026-12", "done")
    assert routines.progress("2026-12")["m1"]["status"] == "done" and "weeks" not in routines.progress("2026-12")["m1"]
    with pytest.raises(ValueError):
        routines.set_progress("w1", "2026-12", "done", "2027-01-04")


def test_an_unfinished_old_week_is_not_dragged_into_the_next(rt):
    # 12/7 left undone: on Tue 12/15 the row is the 12/14 week, not the old one
    assert row(routines.items_for_month(2026, 12, date(2026, 12, 15)), "w1")["start"] == "2026-12-14"
    routines.set_progress("w1", "2026-12", "review", "2026-12-07")
    routines.set_progress("w1", "2026-12", "done", "2026-12-14")       # the old month-level state never leaks
    assert routines.progress("2026-12")["w1"]["weeks"]["2026-12-07"]["status"] == "review"
    assert row(routines.items_for_month(2026, 12, date(2026, 12, 22)), "w1")["status"] == "todo"
