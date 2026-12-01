"""定例資料の準備: last week's folder -> this week's date, minutes from the template, ToDo of last week, reminders."""
import zipfile
from datetime import date
from types import SimpleNamespace

import pytest

from nakama.work import deckprep as dp


def _docx(path, paras):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="w"><w:body>{body}</w:body></w:document>')


@pytest.fixture()
def meeting(tmp_path, monkeypatch):
    base = tmp_path / "meetings"
    (base / "20261120").mkdir(parents=True)
    (base / "20261127").mkdir()
    (base / "20261127" / "20261127_r1.0_deck.pptx").write_bytes(b"deck")
    _docx(base / "20261127" / "20261127_r1.0_minutes.docx", ["■日時", "x", "■ToDo（敬称略）", "Report A（Sample）", "Ticket B（Sample）", "■合意事項", "y"])
    _docx(base / "YYYYMMDD_minutes_template.docx", ["template"])
    cfg = {"id": "w", "name": "Weekly", "dir": str(base), "meeting_weekday": 4, "prep_weekday": 1,
           "fresh_from_template": {"minutes": "YYYYMMDD_minutes_template.docx"}, "teams_text": ["{name} {date_jp}", "{folder}"]}
    monkeypatch.setattr(dp, "load_fleet", lambda: SimpleNamespace(deck_prep=[cfg], timezone="Asia/Tokyo"))
    monkeypatch.setattr(dp, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(dp, "_today", lambda: date(2026, 12, 1))  # a Tuesday
    return base


def test_status_targets_this_friday_and_reads_last_todo(meeting):
    m = dp.status()["meetings"][0]
    assert (m["target"], m["source"], m["ready"], m["prep_day"]) == ("2026-12-04", "20261127", False, "火")
    assert m["todo"] == ["Report A（Sample）", "Ticket B（Sample）"]
    assert m["teams_text"] == "Weekly 12/4（金）\n20261204"
    assert dp.due_reminders() == [{"id": "w", "name": "Weekly", "target": "2026-12-04"}]
    assert dp.due_reminders(date(2026, 11, 30)) == []  # Monday: before the prep day


def test_prepare_copies_renames_and_refuses_twice(meeting):
    seen = []
    r = dp.prepare("w", edit=lambda path, old, new, s: seen.append((path.name, old, new)) or ["edited"])
    new = meeting / "20261204"
    assert sorted(p.name for p in new.iterdir()) == ["20261204_r1.0_deck.pptx", "20261204_r1.0_minutes.docx"]
    assert zipfile.ZipFile(new / "20261204_r1.0_minutes.docx").read("word/document.xml").count(b"template") == 1  # fresh
    assert seen == [("20261204_r1.0_deck.pptx", "20261127", "20261204")] and r["steps"][-1] == "edited"
    assert dp.status()["meetings"][0]["ready"] and dp.due_reminders() == []
    with pytest.raises(dp.DeckPrepError):
        dp.prepare("w", edit=lambda *a: [])
    dp.check("w", 1, True)
    assert [c["done"] for c in dp.status()["meetings"][0]["checklist"]][:2] == [False, True]


def test_target_date_wraps_to_next_week():
    s = {"meeting_weekday": 4}
    assert dp.target_date(s, date(2026, 12, 4)) == date(2026, 12, 4)   # the meeting day itself
    assert dp.target_date(s, date(2026, 12, 5)) == date(2026, 12, 11)  # Saturday -> next Friday
