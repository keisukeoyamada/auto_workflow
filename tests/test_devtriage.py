"""Offline tests for the 要望 triage (no Claude)."""
import json
from types import SimpleNamespace

import pytest

from nakama import devreq, devtriage


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(devreq, "FILE", tmp_path / "requests.json")
    monkeypatch.setattr(devtriage, "STATE", tmp_path / "triage.json")
    fleet = SimpleNamespace(devreq={"triage": {"enabled": True, "max_per_run": 5}}, timezone="Asia/Tokyo", limits={})
    monkeypatch.setattr(devtriage, "load_fleet", lambda: fleet)
    monkeypatch.setattr("nakama.state.record_cost", lambda *a, **k: None)
    monkeypatch.setattr("nakama.state.spend_on", lambda *a, **k: {})
    return fleet


def _answer(questions=()):
    return json.dumps({"summary": "要望タブに〇〇を足す", "size": "s", "questions": list(questions),
                       "spec": "## 目的\nx\n## やること\n- y"}, ensure_ascii=False)


def test_triage_writes_spec_and_asks_back(env):
    a = devreq.add("献立タブがほしい", by="guest", by_name="yuka")
    b = devreq.add("仕事の要望")
    devreq.update(b["id"], status="done")  # finished ones are not read
    prompts = []

    async def ask(prompt):
        prompts.append(prompt)
        return "説明\n" + _answer(["毎日？週単位？"]), 0.01

    assert [r["id"] for r in devtriage.pending()] == [a["id"]]
    assert devtriage.run(ask=ask)["done"] == [a["id"]]
    assert "献立タブがほしい" in prompts[0] and "仕事の要望" not in prompts[0]  # one request per call, nothing else
    row = devreq.load()[0]
    assert row["status"] == "consult" and row["triage"]["size"] == "S" and row["triage"]["questions"]
    assert devtriage.pending() == [] and devtriage.run(ask=ask)["done"] == []  # unchanged: not read again

    devreq.update(a["id"], instruction="週単位で")  # the answer -> triaged again, back to オープン

    async def ask2(prompt):
        assert "週単位で" in prompt and "毎日？週単位？" in prompt
        return _answer(), 0.01

    devtriage.run(ask=ask2)
    row = devreq.load()[0]
    assert row["status"] == "ready" and row["triage"]["questions"] == []  # answered -> auto 実装OK
    assert devtriage.state()["at"] and devtriage.state()["pending"] == 0


def test_no_ask_policy_only_for_marked_requests(env):
    a = devreq.add("表示を変えたい。聞き返し不要で")
    b = devreq.add("別の要望")
    prompts = {}

    async def ask(prompt):
        prompts["a" if "表示を変えたい" in prompt else "b"] = prompt
        return _answer(), 0.01

    devtriage.run(ask=ask)
    assert "仮置き" in prompts["a"] and "進め方の方針" not in prompts["b"]
    rows = {r["id"]: r for r in devreq.load()}
    assert rows[a["id"]]["status"] == "ready" and rows[a["id"]]["triage"]["questions"] == []  # not 要相談
    devreq.update(b["id"], instruction="仮置きで進めて")
    assert devtriage.no_ask(devreq.load()[1])


def test_bad_answer_is_reported_and_nothing_saved(env):
    devreq.add("x")

    async def ask(prompt):
        return "すみません", 0.0

    assert "error" in devtriage.run(ask=ask)
    assert devtriage.state()["error"] and "triage" not in devreq.load()[0]


def test_disabled_and_guest_cannot_mark_ready(env):
    a = devreq.add("家族の要望", family=True)
    with pytest.raises(PermissionError):
        devreq.update(a["id"], status="ready", guest=True)
    assert devreq.update(a["id"], status="ready")["status"] == "ready"  # the owner can
    env.devreq = {}
    assert devtriage.run() == {"skipped": True}  # the schedule is off ...
    assert devtriage.state()["enabled"] is False  # ... but the button (manual run) stays usable


def test_app_map_lists_tabs_and_modules():
    m = devtriage.app_map()
    assert "credit「クレジット精算」" in m and "devreq.py" in m


def test_turns_append_and_old_rows_read_as_turn_1(env):
    row = devreq.add("献立タブがほしい")
    rows = devreq.load()  # an old row: questions + 指示, no `turns`
    rows[0]["triage"] = {"questions": ["毎日？"], "hash": "x", "at": "2026-01-01T00:00"}
    rows[0]["instruction"] = "週単位"
    devreq._save(rows)
    first = devreq.turns(devreq.load()[0])
    assert [t["n"] for t in first] == [1] and first[0]["answers"] == ["週単位"]
    assert "turns" not in devreq.load()[0]  # reading does not rewrite
    devreq.set_triage(row["id"], {"summary": "s", "spec": "p", "questions": ["何人分？"], "at": "t"})
    ts = devreq.load()[0]["turns"]
    assert [t["n"] for t in ts] == [1, 2] and ts[0]["questions"] == ["毎日？"] and ts[1]["questions"] == ["何人分？"]
    devreq.answer_turn(row["id"], 2, ["4人"])
    ts = devreq.load()[0]["turns"]
    assert ts[1]["answers"] == ["4人"] and ts[0]["answers"] == ["週単位"]  # past turns are kept
    with pytest.raises(ValueError):
        devreq.answer_turn(row["id"], 1, ["変更"])  # only the latest turn
    prompt = devtriage._prompt(devreq.load()[0], "")
    assert "ターン 1" in prompt and "ターン 2" in prompt and "4人" in prompt
    assert devreq.load()[0]["status"] == "ready"  # all answered -> auto 実装OK, so no further triage


def test_no_questions_no_turns(env):
    row = devreq.add("x")
    devreq.set_triage(row["id"], {"summary": "s", "spec": "p", "questions": []})
    assert "turns" not in devreq.load()[0]
    assert "turns" not in devreq.with_turns(devreq.load())[0]


def test_a_run_cut_by_a_restart_is_not_shown_as_running_forever(env):
    import os
    from datetime import datetime, timedelta
    now = datetime.now()
    # written by an earlier server process (no pid, as before this fix): stale
    devtriage.STATE.write_text(json.dumps({"running": True, "started": "2026-12-02T15:35:45"}), encoding="utf-8")
    s = devtriage.state()
    assert s["running"] is False and "中断" in s["error"]
    # this process wrote it but holds no lock (the thread died): stale
    devtriage.STATE.write_text(json.dumps({"running": True, "started": now.isoformat(), "pid": os.getpid()}), encoding="utf-8")
    assert devtriage.state()["running"] is False
    # another live process (CLI) started it a minute ago: still running
    devtriage.STATE.write_text(json.dumps({"running": True, "started": (now - timedelta(minutes=1)).isoformat(), "pid": -1}), encoding="utf-8")
    assert devtriage.state()["running"] is True
