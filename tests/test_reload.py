"""「🔄 最新を読み込む」: /api/reload forgets the in-memory reads so the next request reads the files again."""
from nakama import procdocs, ui
from nakama.work import workplan


def test_reload_clears_memory_caches(monkeypatch):
    ui._ttl_cache[("my_tasks",)] = (0.0, {"tasks": []})
    workplan._cache["x"] = {"at": 0, "data": {}}
    procdocs._sug_cache["n"] = (0.0, [])
    monkeypatch.setattr(ui, "changed_files", lambda *a, **k: [])
    r = ui.reload_tab("tasks")
    assert r["at"] and r["message"] == ""
    assert not ui._ttl_cache and not workplan._cache and not procdocs._sug_cache


def test_reload_attendance_starts_kintai_when_inputs_changed(monkeypatch):
    started = []
    monkeypatch.setattr(ui, "changed_files", lambda *a, **k: ["mine.md"])
    monkeypatch.setattr(ui, "_is_running", lambda a: False)
    monkeypatch.setattr(ui, "start_run", lambda a: started.append(a) or "started")
    r = ui.reload_tab("attendance")
    if "kintai" in ui.load_fleet().agents:
        assert started == ["kintai"] and "1 件" in r["message"]
    # other tabs never start an agent
    started.clear()
    ui.reload_tab("workplan")
    assert started == []


def test_inbox_counts_last_24h_and_alerts_apart():
    from datetime import datetime, timedelta, timezone
    from nakama.ui import _inbox_counts
    tz = timezone(timedelta(hours=9))
    now = datetime(2026, 12, 7, 23, 0, tzinfo=tz)
    mail = lambda status, hours_ago: {"meta": {"status": status, "date": (now - timedelta(hours=hours_ago)).isoformat()}}
    items = [mail("info", 1), mail("reply", 2), mail("alert", 3), mail("monitor", 4), mail("info", 30),
             mail("reply", 50), {"meta": {"status": "new"}}]
    assert _inbox_counts(items, now) == {"inbox_new": 2, "inbox_alerts": 2, "inbox_reply": 2, "inbox_check": 0, "inbox_waiting": 3}
