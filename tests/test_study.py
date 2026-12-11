"""勉強部屋: ics countdown, plan rows from markdown tables, links."""
from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

from nakama.work import study

ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART:20261225T223000Z
DTEND:20261226T011500Z
SUMMARY:【試験】Sample exam
DESCRIPTION:line one\\nline two
END:VEVENT
END:VCALENDAR
"""

PLAN = """# Plan
| WBS | タスク | 開始 | 終了 | 工数 | 完了条件 | 状態 |
|---|---|---|---|---|---|---|
| 1.1 | 診断 | 12/10 | 12/10 | 0.5h | メモ | ⬜ |
| 1.2 | 予約 | 12/09 | 12/09 | - | 済 | ✅ |
| 2.1 | 年明け | 1/3 | 1/5 | 2h | 模試 | ⬜ |

- Docs: https://example.com/docs
| 用途 | URL |
|---|---|
| 申し込み | https://example.com/apply |
"""


def test_parse_ics_in_local_time():
    ev = study.parse_ics(ICS, ZoneInfo("Asia/Tokyo"))[0]
    assert ev["start"] == "2026-12-26T07:30+09:00"
    assert ev["title"] == "【試験】Sample exam" and ev["detail"] == "line one\nline two"


def test_plan_rows_years_and_done():
    rows = study.plan_rows(PLAN, date(2026, 12, 10))
    assert [r["id"] for r in rows] == ["1.1", "1.2", "2.1"]
    assert rows[1]["done"] and not rows[0]["done"]
    assert rows[2]["start"] == "2027-01-03"  # no year: the nearest one (next January)


def test_links_from_lines_and_tables():
    got = {x["url"]: x["label"] for x in study.links(PLAN)}
    assert got["https://example.com/docs"] == "Docs"
    assert got["https://example.com/apply"] == "申し込み"


def test_rooms_and_the_old_single_folder_form(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    cfg = {"enabled": True, "rooms": [{"title": "A", "root": str(a)}, {"title": "B", "root": str(tmp_path / "none")}]}
    got = study.rooms(cfg)
    assert [(r["title"], r["exists"]) for r in got] == [("A", True), ("B", False)]
    assert study.rooms({"enabled": True, "title": "Old", "root": str(a)})[0]["title"] == "Old"
    assert study.rooms({"enabled": False, "rooms": cfg["rooms"]}) == []


def test_set_status_rewrites_only_that_cell(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_bytes(PLAN.replace("\n", "\r\n").encode("utf-8"))
    monkeypatch.setattr(study, "_config", lambda room: {"title": "t", "root": tmp_path})
    study.set_status(0, "plan.md", "1.1", "✅")
    text = plan.read_bytes().decode("utf-8")
    assert "| 1.1 | 診断 | 12/10 | 12/10 | 0.5h | メモ | ✅ |" in text
    assert "| 2.1 | 年明け | 1/3 | 1/5 | 2h | 模試 | ⬜ |" in text and "\r\n" in text  # other rows and line ends kept
    for bad in [("../x.md", "1.1", "✅"), ("plan.md", "9.9", "✅"), ("plan.md", "1.1", "done")]:
        try:
            study.set_status(0, *bad)
        except study.StudyError:
            continue
        raise AssertionError(bad)
