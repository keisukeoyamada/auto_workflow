"""Agent screen: recent activity read from logs/nakama.log."""
from __future__ import annotations

from nakama import agentdesk

LOG = """2026-12-10 12:05:00,001 INFO nakama.runner: henji: start (model=x, effort=medium, auth=subscription)
2026-12-09 19:00:04,000 INFO nakama.runner: kihyo: start (model=x, effort=high, auth=subscription)
2026-12-09 19:03:00,000 INFO nakama.runner: kihyo: done in 19 turns, $1.258
2026-12-09 19:04:00,000 ERROR nakama.scheduler: kihyo: run exited with code 1 (see the lines above)
2026-12-10 12:00:00,035 WARNING nakama.scheduler: kihyo: skipped, free memory 863 MB < 2048 MB (limits.min_free_memory_mb)
"""


def test_history_newest_first_and_only_this_agent(tmp_path, monkeypatch):
    log = tmp_path / "nakama.log"
    log.write_text(LOG, encoding="utf-8")
    monkeypatch.setattr(agentdesk, "LOG_FILE", log)
    events = agentdesk.history("kihyo")
    assert [e["kind"] for e in events] == ["skip", "error", "done", "start"]
    assert events[0]["at"] == "2026-12-10 12:00"


def test_history_without_log(tmp_path, monkeypatch):
    monkeypatch.setattr(agentdesk, "LOG_FILE", tmp_path / "none.log")
    assert agentdesk.history("kihyo") == []
