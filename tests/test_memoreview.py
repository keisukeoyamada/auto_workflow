"""Offline tests for q174 議事メモレビュー (a local skill): loading the skill, the tool guard, sessions."""
from types import SimpleNamespace

import pytest

from nakama.work import memoreview as mr


@pytest.fixture()
def env(tmp_path, monkeypatch):
    skill = tmp_path / "skills" / "memo-review"
    (skill / "examples").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: memo-review\ndescription: 議事メモの校閲\n---\n\n# 添削\nチェックする。\n", encoding="utf-8")
    (skill / "examples" / "guide.md").write_text("x", encoding="utf-8")
    deck = tmp_path / "decks"
    deck.mkdir()
    fleet = SimpleNamespace(memo_review={"skill": str(skill)}, deck_prep=[{"dir": str(deck)}], timezone="Asia/Tokyo")
    monkeypatch.setattr(mr, "load_fleet", lambda: fleet)
    monkeypatch.setattr(mr, "DIR", tmp_path / "sessions")
    monkeypatch.setattr(mr.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    seen = []
    monkeypatch.setattr(mr, "answer", lambda turns, extra="": (seen.append((turns[-1]["text"], extra)), ("## チェック結果\nOK", 0.0))[1])
    return SimpleNamespace(skill=skill, deck=deck, tmp=tmp_path, seen=seen)


def test_skill_is_read_from_the_pc(env):
    s = mr.skill()
    assert s["ok"] and s["name"] == "memo-review" and "チェックする" in s["body"] and "---" not in s["body"]
    assert s["files"] == ["examples/guide.md"]
    assert "examples/guide.md" in mr._system()


def test_guard_reads_and_writes(env, monkeypatch):
    monkeypatch.setattr("nakama.chat.check_read", lambda raw, tool: "読める範囲の外です")
    memo = env.tmp / "memos" / "m.md"
    assert mr.check("Read", str(env.skill / "examples" / "guide.md")) is None        # the skill's files
    assert mr.check("Write", str(env.deck / "20261204" / "memo.md")) is None          # the deck folders
    assert mr.check("Edit", str(memo)) is not None                                     # elsewhere: no
    assert mr.check("Edit", str(memo), extra_root=str(memo.parent)) is None           # the passed file's folder
    assert ".env" in mr.check("Read", str(env.deck / ".env"))
    assert mr.check("Bash", "ls") is not None
    assert mr.check("Read", str(env.tmp / "other.md")) == "読める範囲の外です"           # falls back to the chat rule


def test_review_then_follow_up(env):
    memo = env.tmp / "m.md"
    memo.write_text("議事メモ", encoding="utf-8")
    s = mr.ask("", file=str(memo))
    assert env.seen[-1][1] == str(memo.parent) and str(memo) in env.seen[-1][0]
    s = mr.get(s["id"])
    assert s["status"] == "done" and s["turns"][-1]["text"].startswith("## チェック結果")
    mr.ask("指摘1 をやわらかく", s["id"])
    assert len(mr.get(s["id"])["turns"]) == 4 and mr.listing()["sessions"][0]["turns"] == 4
    with pytest.raises(mr.ReviewError):
        mr.ask("", file=str(env.tmp / "none.md"))
    with pytest.raises(mr.ReviewError):
        mr.ask("")
