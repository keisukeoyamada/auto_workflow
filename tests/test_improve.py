"""Offline tests for the tab usage history and the self-improvement loop (no Claude)."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from nakama import devreq, improve, usage


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "DIR", tmp_path / "usage")
    monkeypatch.setattr(usage, "_last", {})
    monkeypatch.setattr(improve, "FILE", tmp_path / "improve" / "cycles.json")
    monkeypatch.setattr(devreq, "FILE", tmp_path / "requests.json")
    fleet = SimpleNamespace(improve={}, timezone="Asia/Tokyo", limits={})
    monkeypatch.setattr(improve, "load_fleet", lambda: fleet)
    monkeypatch.setattr("nakama.state.record_cost", lambda *a, **k: None)
    return tmp_path


def _answer(n=3, days=None):
    return json.dumps({"proposals": [{"title": f"案{i}", "why": "tasks が 12 回", "idea": "ボタンを上に", "size": "S"}
                                     for i in range(n)], "loop": {"note": "移動も見る", "interval_days": days}},
                      ensure_ascii=False)


def test_usage_is_kept_as_json_and_markdown_and_deduped(env):
    t0 = datetime(2026, 12, 5, 10, 0)
    assert usage.record("tasks", "work", t0)
    assert not usage.record("tasks", "work", t0 + timedelta(seconds=30))   # same tab within a minute
    assert usage.record("workplan", "work", t0 + timedelta(minutes=2))
    assert not usage.record("../etc", "work", t0)                           # ids only
    lines = (env / "usage" / "2026-12.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["tab"] for x in lines] == ["tasks", "workplan"]
    md = (env / "usage" / "2026-12.md").read_text(encoding="utf-8")
    assert md.startswith("# タブの利用履歴 2026-12") and "- 2026-12-05 10:02 work / workplan" in md
    st = usage.stats(3, t0 + timedelta(hours=1))
    assert st["total"] == 2 and dict(st["tabs"]) == {"work/tasks": 1, "work/workplan": 1}
    assert st["moves"] == [("tasks→workplan", 1)]


def test_cycle_asks_for_rating_and_feedback_shapes_the_next(env):
    usage.record("tasks", "work")
    prompts = []

    async def ask(prompt):
        prompts.append(prompt)
        return "前置き\n" + _answer(days=5), 0.02

    assert not improve.due()                          # the first cycle waits for 3 days of history
    assert improve.due(datetime.now() + timedelta(days=3, minutes=1))
    c = improve.run(ask=ask, manual=True)
    assert c["status"] == "awaiting" and len(c["proposals"]) == 3 and improve.awaiting()["id"] == c["id"]
    assert "work/tasks" in prompts[0]
    assert not improve.due()   # the next one waits for interval_days

    out = improve.feedback(c["id"], {"0": {"rating": "5", "decision": "adopt", "comment": "ぜひ"},
                                     "1": {"rating": "1", "decision": "skip"}}, {"rating": "4", "comment": "小さめの案で"})
    assert out["status"] == "rated" and improve.awaiting() is None
    reqs = devreq.load()
    assert len(reqs) == 1 and "案0" in reqs[0]["text"] and out["filed"] == {"0": reqs[0]["id"]}
    assert improve.load()["interval_days"] == 5          # blank interval: follow Claude's suggestion
    improve.feedback(c["id"], {"0": {"rating": "5", "decision": "adopt", "comment": "ぜひ"}},
                     {"rating": "4", "interval_days": "7"})
    assert len(devreq.load()) == 1                       # never filed twice
    assert improve.load()["interval_days"] == 7          # the owner's choice wins

    improve.run(ask=ask, manual=True)
    assert "評価 5・採用・コメント: ぜひ" in prompts[1] and "ループ自体への評価" in prompts[1]


def test_new_cycle_expires_the_unrated_one_and_bad_output_fails(env):
    async def ask(prompt):
        return _answer(), 0.0

    a = improve.run(ask=ask, manual=True)
    b = improve.run(ask=ask, manual=True)
    cycles = improve.load()["cycles"]
    assert [x["status"] for x in cycles] == ["expired", "awaiting"]
    assert improve.awaiting()["id"] == b["id"] != a["id"]

    async def bad(prompt):
        return "すみません", 0.0

    with pytest.raises(RuntimeError):
        improve.run(ask=bad, manual=True)


def test_schedule_skips_when_off_or_not_due(env):
    env_fleet = improve.load_fleet()
    env_fleet.improve = {"enabled": False}
    assert improve.run(ask=None) == {"skipped": True}
