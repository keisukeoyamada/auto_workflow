"""Offline tests for routine playbooks (steps per month) and handover items."""
from types import SimpleNamespace

import pytest

from nakama import playbooks as pb


@pytest.fixture()
def book(monkeypatch, tmp_path):
    fleet = SimpleNamespace(playbooks={"r001": {
        "runbook": "C:/docs/runbook.md",
        "steps": [
            {"id": "collect", "title": "取得", "kind": "auto", "script": "demo-collect"},
            {"id": "gate-a", "title": "除外の可否", "kind": "gate", "hint": "根拠を見て決める"},
            {"title": "報告"},                      # no id / kind -> s3 / manual
            {"id": "broken"},                       # no title -> dropped
        ]}})
    monkeypatch.setattr(pb, "load_fleet", lambda: fleet)
    monkeypatch.setattr(pb, "PLAYBOOK_DIR", tmp_path)
    return tmp_path


def test_steps_and_next(book):
    v = pb.view("r001", "2026-12")
    assert [s["id"] for s in v["steps"]] == ["collect", "gate-a", "s3"]
    assert v["steps"][2]["kind"] == "manual" and v["runbook"] == "C:/docs/runbook.md"
    assert v["next"] == "collect" and (v["done"], v["total"]) == (0, 3)

    v = pb.set_step("r001", "2026-12", "collect", "done")
    v = pb.set_step("r001", "2026-12", "gate-a", None, note="除外なし")  # note only: status untouched
    assert v["next"] == "gate-a" and v["steps"][1]["note"] == "除外なし" and not v["steps"][1].get("status")
    v = pb.set_step("r001", "2026-12", "gate-a", "skip")
    assert v["next"] == "s3" and v["done"] == 2 and v["steps"][1]["note"] == "除外なし"
    assert pb.view("r001", "2027-01")["next"] == "collect"   # every month starts fresh


def test_bad_input(book):
    with pytest.raises(pb.PlaybookError):
        pb.set_step("r001", "2026-12", "nope", "done")
    with pytest.raises(pb.PlaybookError):
        pb.set_step("r001", "2026-12", "collect", "finished")
    with pytest.raises(pb.PlaybookError):
        pb.view("../etc", "2026-12")
    with pytest.raises(pb.PlaybookError):
        pb.view("r001", "202612")
    assert pb.view("r999", "2026-12")["total"] == 0           # routine without a playbook


def test_handover_carried_until_closed(book):
    v = pb.add_handover("r001", "2026-11", "差分の原因を確認")
    hid = v["handover"][0]["id"]
    assert [h["text"] for h in pb.view("r001", "2027-02")["handover"]] == ["差分の原因を確認"]  # still open months later
    v = pb.close_handover("r001", "2027-02", hid, result="関連付け先が 2 つあった")
    assert v["handover"][0]["open"] is False and v["handover"][0]["result"] == "関連付け先が 2 つあった"
    assert pb.view("r001", "2027-03")["handover"] == []       # closed: shown only in the month it was closed
    pb.close_handover("r001", "2027-03", hid, reopen=True)
    assert pb.view("r001", "2027-04")["handover"][0]["open"] is True
    with pytest.raises(pb.PlaybookError):
        pb.add_handover("r001", "2027-04", "  ")
