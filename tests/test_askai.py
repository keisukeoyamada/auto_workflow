"""Offline tests for q170 「AI に聞く」/「調べ物」: threads, follow-ups, saving, Family sharing, guest view."""
import threading

import pytest

from nakama import askai

_REAL_THREAD = threading.Thread  # the fixture replaces it on the module


@pytest.fixture()
def box(monkeypatch, tmp_path):
    monkeypatch.setattr(askai, "DIR", tmp_path / "askai")
    seen = []

    def fake(space, turns):
        seen.append((space, [m["text"] for m in turns]))
        return f"回答{len(seen)}", 0.0

    monkeypatch.setattr(askai, "answer", fake)
    # answer synchronously so the tests see the result right away
    monkeypatch.setattr(askai.threading, "Thread", lambda target, args, daemon: _Now(target, args))
    return seen


class _Now:
    def __init__(self, target, args):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def test_ask_then_follow_up_keeps_the_thread(box):
    t = askai.ask("personal", "AとBを比べて")
    t = askai.get(t["id"])
    assert t["status"] == "done" and [m["role"] for m in t["turns"]] == ["user", "assistant"]
    askai.ask("personal", "もっと詳しく", t["id"])
    assert box[-1] == ("personal", ["AとBを比べて", "回答1", "もっと詳しく"])    # earlier turns go to the model
    assert len(askai.get(t["id"])["turns"]) == 4


def test_saved_threads_leave_the_recent_list(box):
    a = askai.ask("work", "手順を箇条書きに")
    askai.ask("work", "別の質問")
    askai.update(a["id"], saved=True)
    l = askai.listing("work")
    assert [r["question"] for r in l["saved"]] == ["手順を箇条書きに"] and len(l["recent"]) == 1
    assert l["web"] is False and askai.listing("personal")["web"] is True
    assert askai.listing("family")["saved"] == []                               # spaces do not mix


def test_family_sharing_and_guest_view(box):
    t = askai.ask("family", "週末の天気")
    askai.update(t["id"], saved=True)
    assert askai.listing("family", guest=True)["saved"] == []
    with pytest.raises(PermissionError):
        askai.get(t["id"], guest=True)
    askai.update(t["id"], shared=True)
    assert [r["id"] for r in askai.listing("family", guest=True)["saved"]] == [t["id"]]
    w = askai.ask("work", "x")
    with pytest.raises(askai.AskError):
        askai.update(w["id"], shared=True)                                      # only Family can share


def test_errors_and_input_checks(box, monkeypatch):
    with pytest.raises(askai.AskError):
        askai.ask("personal", "  ")
    with pytest.raises(askai.AskError):
        askai.ask("nowhere", "x")
    with pytest.raises(askai.AskError):
        askai.get("../etc")
    monkeypatch.setattr(askai, "answer", lambda s, t: (_ for _ in ()).throw(RuntimeError("down")))
    t = askai.get(askai.ask("personal", "x")["id"])
    assert t["status"] == "error" and "down" in t["error"]
    askai.delete(t["id"])
    with pytest.raises(askai.AskError):
        askai.get(t["id"])


def test_no_follow_up_while_answering(box, monkeypatch):
    monkeypatch.setattr(askai.threading, "Thread", _REAL_THREAD)  # real thread: stays "thinking"
    gate = threading.Event()
    monkeypatch.setattr(askai, "answer", lambda s, t: (gate.wait(5), ("ok", 0.0))[1])
    t = askai.ask("personal", "長い質問")
    with pytest.raises(askai.AskError):
        askai.ask("personal", "続き", t["id"])
    gate.set()
    for _ in range(100):  # let the answer land inside tmp_path before the fixture is undone
        if askai.get(t["id"])["status"] == "done":
            break
        threading.Event().wait(0.05)
    assert askai.get(t["id"])["status"] == "done"
