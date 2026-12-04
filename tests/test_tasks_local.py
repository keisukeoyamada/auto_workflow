"""Task list: in-charge set in this app (q148), Planner cards closed here (q149), costs of a past month (q151)."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from nakama import state, ui


@pytest.fixture()
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "ASSIGNEES_FILE", tmp_path / "assignees.json")
    monkeypatch.setattr(ui, "PLANNER_DONE_FILE", tmp_path / "planner_done.json")
    return tmp_path


def test_assign_and_reset(files):
    assert ui.assign_task({"key": "k1", "name": "  Sample Member "}) == {"key": "k1", "assignee": "Sample Member"}
    assert json.loads((files / "assignees.json").read_text(encoding="utf-8")) == {"k1": "Sample Member"}
    ui.assign_task({"key": "k1", "name": ""})  # back to me
    assert ui._load_json_map(files / "assignees.json") == {}
    with pytest.raises(ValueError):
        ui.assign_task({"name": "x"})


def test_close_planner_card_here(files):
    r = ui.complete_task({"source": "planner", "key": "card-1", "done": True})
    assert "Planner 側も" in r["note"] and "card-1" in ui._load_json_map(files / "planner_done.json")
    ui.complete_task({"source": "planner", "key": "card-1", "done": False})
    assert ui._load_json_map(files / "planner_done.json") == {}
    r = ui.complete_task({"source": "wbs", "key": "wbs-1", "done": True})       # q154: WBS rows too
    assert "WBS（Excel） 側も" in r["note"] and "wbs-1" in ui._load_json_map(files / "planner_done.json")
    with pytest.raises(ValueError):
        ui.complete_task({"source": "wbs"})                                     # no key


def test_hide_planner_and_wbs_rows_here(files, monkeypatch):
    monkeypatch.setattr(ui, "HIDDEN_TASKS_FILE", files / "hidden.json")
    ui.delete_task({"source": "planner", "key": "card-1", "title": "カード 1"})
    ui.delete_task({"source": "wbs", "key": "wbs-2", "title": "1.2 設計"})
    assert [(x["key"], x["source"], x["title"]) for x in ui.hidden_tasks()["items"]] == [
        ("card-1", "planner", "カード 1"), ("wbs-2", "wbs", "1.2 設計")]
    ui.unhide_task("card-1")
    assert [x["key"] for x in ui.hidden_tasks()["items"]] == ["wbs-2"]
    with pytest.raises(ValueError):
        ui.unhide_task("card-1")


def test_costs_of_a_past_month(tmp_path, monkeypatch):
    tz = ZoneInfo("Asia/Tokyo")
    now = datetime.now(tz)
    prev = (now.replace(day=1) - timedelta(days=1)).replace(day=3, hour=10)
    log = tmp_path / "costs.jsonl"
    log.write_text("\n".join(json.dumps({"ts": t.isoformat(), "agent": "a", "cost_usd": c, "turns": 1, "is_error": False})
                             for t, c in ((prev, 2.0), (prev, 1.5), (now, 0.5))), encoding="utf-8")
    monkeypatch.setattr(state, "COSTS_FILE", log)
    monkeypatch.setattr(ui, "load_fleet", lambda: SimpleNamespace(timezone="Asia/Tokyo", cost_plans=[]))
    p = ui.costs_summary(prev.strftime("%Y-%m"))
    assert p["past"] and p["month_total"] == 3.5 and p["month_forecast"] == 3.5 and p["months"][1] == prev.strftime("%Y-%m")
    assert len(p["days"]) >= 28 and p["by_agent"] == {"a": 3.5}
    c = ui.costs_summary("2999-01")  # future / bad -> this month
    assert not c["past"] and c["month_total"] == 0.5


def test_work_status_of_planner_wbs_note_rows(files, monkeypatch):
    monkeypatch.setattr(ui, "TASK_STATUS_FILE", files / "status.json")
    ui.set_task_status({"source": "planner", "key": "card-1", "status": "review"})
    ui.set_task_status({"source": "wbs", "key": "wbs-1", "status": "doing"})
    assert ui._load_json_map(files / "status.json") == {"card-1": "review", "wbs-1": "doing"}
    ui.set_task_status({"source": "planner", "key": "card-1", "status": "todo"})   # 未着手 = no override
    assert ui._load_json_map(files / "status.json") == {"wbs-1": "doing"}
    with pytest.raises(ValueError):
        ui.set_task_status({"source": "note", "key": "n1", "status": "done"})     # done is ✓, not a work status
    ui.set_task_status({"source": "note", "key": "n2", "status": "urgent"})       # 優先対応
    assert ui._load_json_map(files / "status.json")["n2"] == "urgent"
