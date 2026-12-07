"""開催ごとの準備と後処理 (offline: temp folders, fixed dates)."""
from datetime import date

import pytest

from nakama.work import deckprep, meetsteps

TODAY = date(2026, 12, 7)   # a Monday: 12/4 was last Friday, 12/11 is the next


@pytest.fixture()
def env(tmp_path, monkeypatch):
    base = tmp_path / "decks"
    for d in ("20261127", "20261204", "20261211"):
        (base / d).mkdir(parents=True)
    spec = {"id": "weekly", "name": "定例", "dir": str(base), "meeting_weekday": 4, "prep_weekday": 1,
            "steps": [{"text": "資料を作成", "phase": "prep", "at": -3, "auto": "folder"},
                      {"text": "会議室を共有", "phase": "day", "at": 0},
                      {"text": "レビュー依頼", "phase": "post", "at": 0},
                      {"text": "OneNote に貼る", "phase": "post", "at": 4}]}
    monkeypatch.setattr(deckprep, "specs", lambda: [spec])
    monkeypatch.setattr(meetsteps, "STATE", tmp_path / "steps.json")
    return spec


def test_rows_per_date_with_counts_and_overdue(env):
    rows = {r["date"]: r for r in meetsteps.board(TODAY)["rows"]}
    assert list(rows) == ["2026-12-11", "2026-12-04", "2026-11-27"]
    r = rows["2026-12-04"]
    assert r["steps"][0]["done"]                                  # its folder exists: 資料を作成 is done by itself
    assert r["left"] == {"prep": 0, "day": 1, "post": 2} and r["remaining"] == 3
    assert [x["late"] for x in r["steps"]] == [False, True, True, False]   # OneNote is due 12/8: not late yet
    assert not rows["2026-12-11"]["past"] and rows["2026-12-11"]["late"] == 0


def test_ticks_off_and_followups(env):
    meetsteps.check("weekly", "2026-12-04", 1, True)
    meetsteps.check("weekly", "2026-12-04", 2, True)
    f = meetsteps.open_followups(TODAY)
    assert [(x["date"], x["remaining"], x["next"]) for x in f] == [("2026-12-04", 1, "OneNote に貼る"), ("2026-11-27", 3, "会議室を共有")]
    meetsteps.set_off("weekly", "2026-11-27", True)              # someone else's turn: grey, not counted
    r = next(x for x in meetsteps.board(TODAY)["rows"] if x["date"] == "2026-11-27")
    assert r["off"] and r["remaining"] == 0 and r["late"] == 0
    assert [x["date"] for x in meetsteps.open_followups(TODAY)] == ["2026-12-04"]
    with pytest.raises(ValueError):
        meetsteps.check("weekly", "2026-12-04", 9, True)
    with pytest.raises(ValueError):
        meetsteps.set_off("weekly", "12/4", True)


def test_old_checklist_becomes_prep_steps(env):
    env.pop("steps")
    env["checklist"] = ["WBS を貼る", "ToDo を直す"]
    r = meetsteps.board(TODAY)["rows"][0]
    assert [(x["text"], x["phase"]) for x in r["steps"]] == [("WBS を貼る", "prep"), ("ToDo を直す", "prep")]
