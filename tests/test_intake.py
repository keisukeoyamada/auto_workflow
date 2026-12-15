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


def test_a_throw_cut_off_by_a_restart_is_recovered_or_marked(tmp_path, monkeypatch):
    from datetime import datetime
    from nakama.work import intake
    monkeypatch.setattr(intake, "FILE", tmp_path / "items.json")
    monkeypatch.setattr(intake, "root", lambda: tmp_path / "work")
    folder = tmp_path / "work" / "20261208_コスト削減"
    folder.mkdir(parents=True)
    (folder / "README.md").write_text("# コスト削減\n\n## 依頼原文\n\n```text\n不要なリソースを\n洗い出して削除したい\n```\n", encoding="utf-8")
    (folder / "コスト削減_WBS.xlsx").write_bytes(b"x")
    intake._save([{"id": "a", "at": "2026-12-08T13:02", "text": "不要なリソースを 洗い出して削除したい", "status": "running"},
                  {"id": "b", "at": "2026-12-08T13:05", "text": "別の依頼", "status": "running"},
                  {"id": "c", "at": "2026-12-08T13:20", "text": "いま作業中", "status": "running"}])
    assert intake.recover_stale(datetime(2026, 12, 8, 13, 25)) == ["a", "b"]   # c is younger than 10 minutes
    a, b, c = intake.load()
    assert (a["status"], a["wbs_file"].endswith("コスト削減_WBS.xlsx"), a["plan"]["name"]) == ("done", True, "コスト削減")
    assert (b["status"], b["stale"], c["status"]) == ("error", True, "running")


def test_images_go_to_claude_and_into_the_folder(env, tmp_path, monkeypatch):
    import base64
    monkeypatch.setattr(intake, "IMG_DIR", tmp_path / "img")
    seen = {}

    async def ask(prompt):
        seen["prompt"] = prompt
        return _plan(long=False), 0.01

    png = base64.b64encode(b"\x89PNG fake").decode()
    it = intake.throw("", ask=ask, background=False, today=TODAY, images=[{"data": png, "type": "image/png"}])
    assert it["status"] == "done" and it["text"] == "（画像のみ）"
    assert "画像が 1 枚" in seen["prompt"]
    folder = env.root / it["folder"].split("\\")[-1].split("/")[-1]
    assert (folder / "添付" / "画像1.png").read_bytes() == b"\x89PNG fake"
    assert "![](添付/画像1.png)" in (folder / "README.md").read_text(encoding="utf-8")
    assert not list((tmp_path / "img").iterdir())  # the kept copy is gone once it is in the folder


def test_bad_images_are_refused(env, tmp_path, monkeypatch):
    monkeypatch.setattr(intake, "IMG_DIR", tmp_path / "img")
    with pytest.raises(intake.IntakeError):
        intake.throw("x", background=False, images=[{"data": "aGk=", "type": "application/zip"}])
    with pytest.raises(intake.IntakeError):
        intake.throw("x", background=False, images=[{"data": "aGk=", "type": "image/png"}] * 5)
