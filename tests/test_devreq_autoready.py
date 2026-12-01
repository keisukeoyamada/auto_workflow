import pytest

from nakama import devreq


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(devreq, "FILE", tmp_path / "requests.json")


def _row(by="owner"):
    return devreq.add("テスト要望", by=by)


def _triage(qs, at="t1"):
    return {"summary": "s", "size": "L", "questions": qs, "spec": "x", "at": at}


def test_no_questions_goes_ready_with_history():
    r = _row()
    row = devreq.set_triage(r["id"], _triage([]))
    assert row["status"] == "ready"
    assert row["history"][-1]["text"] == "要件定義完了により自動で実装OK"


def test_partial_answers_wait_until_last():
    r = _row("guest")
    devreq.set_triage(r["id"], _triage(["a", "b", "c"]))
    assert devreq.answer_turn(r["id"], 1, ["1", "2", ""])["status"] == "consult"
    assert devreq.answer_turn(r["id"], 1, ["1", "2", "3"])["status"] == "ready"


def test_old_turn_unanswered_blocks():
    r = _row()
    devreq.set_triage(r["id"], _triage(["a"]))
    devreq.set_triage(r["id"], _triage(["b"], "t2"))
    assert devreq.answer_turn(r["id"], 2, ["x"])["status"] == "consult"


def test_later_statuses_untouched_and_no_repromotion():
    r = _row()
    devreq.set_triage(r["id"], _triage(["a"]))
    assert devreq.answer_turn(r["id"], 1, ["x"])["status"] == "ready"
    devreq.update(r["id"], status="hold")
    assert devreq.answer_turn(r["id"], 1, ["x"])["status"] == "hold"
    devreq.update(r["id"], status="open")
    assert devreq.answer_turn(r["id"], 1, ["x"])["status"] == "open"  # same answered state
    assert devreq.answer_turn(r["id"], 1, ["y"])["status"] == "ready"  # new answer
    devreq.update(r["id"], status="working")
    devreq.set_triage(r["id"], _triage([], "t3"))
    assert devreq.load()[0]["status"] == "working"
