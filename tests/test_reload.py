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
