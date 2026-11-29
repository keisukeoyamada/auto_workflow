"""devbox runs several jobs at once, capped, each in its own clone (fictional jobs)."""
import json
import threading
import time

from nakama import devbox


def test_limit_is_capped(monkeypatch):
    monkeypatch.delenv("DEVBOX_PARALLEL", raising=False)
    assert devbox.parallel_limit() == 1
    monkeypatch.setenv("DEVBOX_PARALLEL", "3")
    assert devbox.parallel_limit() == 3
    monkeypatch.setenv("DEVBOX_PARALLEL", "99")
    assert devbox.parallel_limit() == devbox.MAX_PARALLEL
    monkeypatch.setenv("DEVBOX_PARALLEL", "x")
    assert devbox.parallel_limit() == 1


def test_separate_clones_per_slot(monkeypatch, tmp_path):
    monkeypatch.setattr(devbox, "WORK", tmp_path)
    assert devbox.repo_dir(0) == tmp_path / "repo" and devbox.repo_dir(1) != devbox.repo_dir(0)


def test_runs_two_at_once_and_never_more_than_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(devbox, "QUEUE", tmp_path)
    monkeypatch.setattr(devbox, "POLL_SECONDS", 0.05)
    monkeypatch.setenv("DEVBOX_PARALLEL", "2")
    (tmp_path / "jobs").mkdir()
    for i in range(5):
        (tmp_path / "jobs" / f"q{i}.json").write_text(json.dumps({"id": f"q{i}"}))
    lock = threading.Lock()
    state = {"now": 0, "peak": 0, "slots": set()}

    async def fake(job, slot=0, **kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            state["slots"].add(slot)
        time.sleep(0.3)
        with lock:
            state["now"] -= 1
        return {"id": job["id"], "ok": True}

    monkeypatch.setattr(devbox, "process", fake)
    threading.Thread(target=devbox.serve_forever, daemon=True).start()
    deadline = time.time() + 20
    while time.time() < deadline and len(list((tmp_path / "results").glob("*.json"))) < 5:
        time.sleep(0.05)
    assert len(list((tmp_path / "results").glob("*.json"))) == 5
    assert state["peak"] == 2 and state["slots"] == {0, 1}
    assert not list((tmp_path / "running").glob("*.json"))
