"""Offline tests for 仕事を投げる (no Claude, temp folders)."""
import json
from datetime import date
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from nakama import todo_note
from nakama.work import intake

TODAY = date(2026, 12, 7)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    note = tmp_path / "note.md"
    note.write_text("# ASAP\n□既存の作業\n\n# 後で\n", encoding="utf-8")
    fleet = SimpleNamespace(intake={"root": str(root)}, todo_note={"path": str(note), "add_section": "ASAP"})
    monkeypatch.setattr(intake, "load_fleet", lambda: fleet)
    monkeypatch.setattr(todo_note, "config", lambda: fleet.todo_note)
    monkeypatch.setattr(todo_note, "_backup", lambda p: None)
    monkeypatch.setattr(intake, "FILE", tmp_path / "items.json")
    monkeypatch.setattr("nakama.state.record_cost", lambda *a, **k: None)
    monkeypatch.setattr("nakama.work.wbs.discover", lambda **k: [])
    return SimpleNamespace(root=root, note=note)


def _plan(long=True):
    return json.dumps({
        "name": "月次レポート/改修", "summary": "月次レポートの集計を直す。", "due": "2026-12-18", "long": long,
        "tasks": [{"title": "現行の集計 SQL を確認", "due": "2026-12-09"}, {"title": "影響範囲を洗い出す", "due": ""}],
        "wbs": [{"no": "1", "title": "調査", "start": "2026-12-08", "end": "2026-12-10", "deliverable": "調査メモ"},
                {"no": "2", "title": "改修", "start": "2026-12-11", "end": "2026-12-16", "deliverable": "PR"}],
        "readme": "## ゴール\n集計が正しい\n## 進め方\n調査→改修\n## 確認したいこと\n締め日"}, ensure_ascii=False)


def test_long_work_gets_folder_readme_tasks_and_wbs(env):
    async def ask(prompt):
        assert "月次レポートが合わない" in prompt and "2026-12-07" in prompt
        return "段取りです\n" + _plan(), 0.03

    it = intake.throw("月次レポートが合わない件、18 日までに直してほしい", ask=ask, background=False, today=TODAY)
    assert it["status"] == "done", it.get("error")
    folder = env.root / "20261207_月次レポート_改修"          # date + work name, "/" made safe
    assert it["folder"] == str(folder) and folder.is_dir()
    readme = (folder / "README.md").read_text(encoding="utf-8")
    assert "## 依頼原文" in readme and "月次レポートが合わない件" in readme and "- [ ] 現行の集計 SQL を確認 📅 2026-12-09" in readme
    assert "README.md" in (folder / "CLAUDE.md").read_text(encoding="utf-8")
    ws = load_workbook(folder / "月次レポート_改修_WBS.xlsx")["WBS"]
    assert [c.value for c in ws[1]][:2] == ["WBS", "タスク"] and ws["B3"].value == "改修"
    note = env.note.read_text(encoding="utf-8")
    assert "□月次レポート_改修: 現行の集計 SQL を確認 📅 2026-12-09" in note
    assert "□月次レポート_改修: 影響範囲を洗い出す 📅 2026-12-18" in note      # no own due: the work's due
    assert note.index("影響範囲") < note.index("# 後で")                      # in the ASAP section

    out = intake.append(it["id"], "締め日は 15 日と確認")
    assert out["notes"][0]["text"] == "締め日は 15 日と確認"
    assert "締め日は 15 日と確認" in (folder / "README.md").read_text(encoding="utf-8").split("## 追記")[1]


def test_short_work_has_no_wbs_and_same_name_gets_a_suffix(env):
    async def ask(prompt):
        return _plan(long=False), 0.0

    a = intake.throw("短い依頼", ask=ask, background=False, today=TODAY)
    b = intake.throw("短い依頼", ask=ask, background=False, today=TODAY)
    assert not a["wbs_file"] and not list((env.root / "20261207_月次レポート_改修").glob("*.xlsx"))
    assert b["folder"].endswith("_2") and a["folder"] != b["folder"]


def test_errors_are_kept_on_the_item(env, monkeypatch):
    async def bad(prompt):
        return "できません", 0.0

    it = intake.throw("何か", ask=bad, background=False, today=TODAY)
    assert it["status"] == "error" and "JSON" in it["error"]
    with pytest.raises(intake.IntakeError):
        intake.throw("   ")
    monkeypatch.setattr(intake, "load_fleet", lambda: SimpleNamespace(intake={}))
    with pytest.raises(intake.IntakeError, match="intake.root"):
        intake.throw("x")


def test_open_only_inside_the_root(env, tmp_path):
    intake._save([{"id": "x", "folder": str(tmp_path), "status": "done", "at": "2026-12-07T10:00", "text": "t"}])
    with pytest.raises(PermissionError):
        intake.open_folder("x", "vscode")
