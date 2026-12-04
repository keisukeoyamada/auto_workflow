"""Offline tests for q170 「AI に聞く」/「調べ物」: threads, follow-ups, saving, Family sharing, guest view."""
import threading

import pytest

from nakama import askai

_REAL_THREAD = threading.Thread  # the fixture replaces it on the module


@pytest.fixture()
def box(monkeypatch, tmp_path):
    monkeypatch.setattr(askai, "DIR", tmp_path / "askai")
    seen = []

    def fake(space, turns, tid=""):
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
    monkeypatch.setattr(askai, "answer", lambda s, t, tid="": (_ for _ in ()).throw(RuntimeError("down")))
    t = askai.get(askai.ask("personal", "x")["id"])
    assert t["status"] == "error" and "down" in t["error"]
    askai.delete(t["id"])
    with pytest.raises(askai.AskError):
        askai.get(t["id"])


def test_no_follow_up_while_answering(box, monkeypatch):
    monkeypatch.setattr(askai.threading, "Thread", _REAL_THREAD)  # real thread: stays "thinking"
    gate = threading.Event()
    monkeypatch.setattr(askai, "answer", lambda s, t, tid="": (gate.wait(5), ("ok", 0.0))[1])
    t = askai.ask("personal", "長い質問")
    with pytest.raises(askai.AskError):
        askai.ask("personal", "続き", t["id"])
    gate.set()
    for _ in range(100):  # let the answer land inside tmp_path before the fixture is undone
        if askai.get(t["id"])["status"] == "done":
            break
        threading.Event().wait(0.05)
    assert askai.get(t["id"])["status"] == "done"


def test_files_made_by_the_tools_are_listed_and_served(box, tmp_path):
    from nakama import askai_out as out
    t = askai.ask("work", "比較を Excel に")
    folder = out.files_dir(askai.DIR, t["id"])
    x = out.write_xlsx(folder, "../比較 表.xlsx", [{"name": "比較", "rows": [["項目", "A"], ["価格", 1000]]}])
    askai._record_file(t["id"], x)
    c = out.write_chart(folder, "売上", "bar", "売上", ["4月", "5月"], [{"name": "A", "values": [1, 2]}])
    askai._record_file(t["id"], c)
    assert x.name == "比較_表.xlsx" and x.parent == folder                  # no folder escape
    assert [f["name"] for f in askai.get(t["id"])["files"]] == ["比較_表.xlsx", "売上.svg"]
    assert c.read_text(encoding="utf-8").startswith("<svg") and askai.file_path(t["id"], "売上.svg") == c
    with pytest.raises(FileNotFoundError):
        askai.file_path(t["id"], "other.svg")
    with pytest.raises(out.OutError):
        out.write_text(folder, "x.exe", "MZ")
    assert out.write_text(folder, "a.csv", "名前,値\n").read_bytes().startswith(b"\xef\xbb\xbf")  # BOM for Excel
    askai.delete(t["id"])
    assert not folder.exists()


def test_chart_kinds_render():
    from nakama import askai_out as out
    for kind in ("bar", "line", "pie"):
        svg = out.chart_svg(kind, "t<", ["a", "b"], [{"name": "s", "values": [3, 1]}], unit="円")
        assert svg.endswith("</svg>") and "t&lt;" in svg


def test_answer_style_goes_into_that_question_only(box):
    t = askai.ask("family", "週末の行き先候補", style="table")
    assert t["turns"][0]["style"] == "table"
    assert "回答の型: 比較表" in askai._prompt(askai.get(t["id"])["turns"][:1])
    askai.ask("family", "もう少し詳しく", t["id"])                       # no style: a plain follow-up
    turns = askai.get(t["id"])["turns"]
    assert "回答の型" not in askai._prompt(turns[:3]) and askai.listing("family")["styles"]["share"] == "共有用まとめ"
    with pytest.raises(askai.AskError):
        askai.ask("family", "x", style="poem")
