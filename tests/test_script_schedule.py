"""Ops scripts with `schedule`: run by the scheduler, then the message waits in the escalation feed."""
from __future__ import annotations

import sys
from types import SimpleNamespace

from nakama import scheduler, scripts


def test_scheduled_run_is_marked_auto_and_listed(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    spec = {"id": "weekly", "name": "週次", "command": [sys.executable, "-c", "print('報告メール貼り付け用'); print('・SIT $1')"],
            "cwd": str(work), "schedule": ["0 8 * * mon"], "extract_after": "報告メール貼り付け用",
            "template": "{last_week} の実績\n{output}"}
    monkeypatch.setattr(scripts, "registry", lambda: [spec])
    monkeypatch.setattr(scripts, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(scripts, "load_fleet", lambda: SimpleNamespace(owner={"name": "me"}))
    scripts.run_scheduled("weekly")
    runs = scripts.auto_runs()
    assert len(runs) == 1 and runs[0]["run"]["auto"] and not runs[0]["run"]["failed"]
    assert runs[0]["run"]["message"].endswith("の実績\n・SIT $1") and "〜" in runs[0]["run"]["message"]
    scripts.run("weekly")  # a manual run (background thread) is not an automatic one
    import time
    for _ in range(50):
        if "weekly" not in scripts._running:
            break
        time.sleep(0.1)
    assert scripts.auto_runs()[0]["run"]["run"] == runs[0]["run"]["run"]


def test_scheduler_adds_a_job_per_script_schedule(monkeypatch):
    spec = {"id": "weekly", "command": ["x"], "schedule": ["0 8 * * mon", "bad cron"]}
    monkeypatch.setattr(scripts, "registry", lambda: [spec])
    fleet = SimpleNamespace(limits={}, timezone="Asia/Tokyo", rongo={}, morning={}, devreq={}, agents={})
    monkeypatch.setattr(scheduler, "load_fleet", lambda: fleet)
    added = []

    class FakeScheduler:
        def add_job(self, fn, trigger=None, **kw):
            added.append(kw.get("id"))
    try:
        scheduler._add_agent_jobs(FakeScheduler())
    except Exception:  # noqa: BLE001 - later parts of the function need more of the real fleet
        pass
    assert "script:weekly#0" in added and "script:weekly#1" not in added


def test_runs_in_the_same_second_do_not_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(scripts, "RUNS_DIR", tmp_path)
    (tmp_path / "s").mkdir()
    first = scripts._new_run_id("s")
    (tmp_path / "s" / f"{first}.json").write_text("{}", encoding="utf-8")
    (tmp_path / "s" / "plans.json").write_text("{}", encoding="utf-8")
    second = scripts._new_run_id("s")
    assert second != first
    (tmp_path / "s" / f"{second}.json").write_text("{}", encoding="utf-8")
    assert [p.stem for p in scripts._runs("s")] == [second, first]  # newest first, no plans.json
