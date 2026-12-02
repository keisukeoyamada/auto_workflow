"""手順書 (procedure docs) linked to routines, previews; the routine assignee (always / one month)."""
import json
import zipfile

import pytest

from nakama import procdocs, routines


@pytest.fixture()
def docs(tmp_path, monkeypatch):
    root = tmp_path / "notes"
    (root / "ops" / ".obsidian").mkdir(parents=True)
    (root / "ops" / "EC2スナップショット_削除方法.md").write_text("# 手順\n1. 一覧を見る", encoding="utf-8")
    (root / "export").mkdir()
    (root / "export" / "EC2スナップショット_削除方法.html").write_text("<p>x</p><script>alert(1)</script>", encoding="utf-8")
    (root / "ops" / "Sophosライセンス削除.txt").write_text("手順テキスト", encoding="utf-8")
    with zipfile.ZipFile(root / "ops" / "手順書.docx", "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="w"><w:body><w:p><w:r><w:t>段落1</w:t></w:r></w:p></w:body></w:document>')
    (root / "ops" / ".obsidian" / "skip.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(procdocs, "roots", lambda: [root.resolve()])
    monkeypatch.setattr(procdocs, "_cache", (0.0, (), []))
    monkeypatch.setattr(procdocs, "_sug_cache", {})
    return root


def test_index_suggest_and_preview(docs, tmp_path):
    names = sorted(p.name for p in procdocs.index())
    assert "skip.md" not in names and len(names) == 4
    s = procdocs.suggest("EC2スナップショットの削除")
    assert [d["name"] for d in s] == ["EC2スナップショット_削除方法.md"]  # the html export of the same note is folded
    assert procdocs.suggest("確認")  == []  # only common words: no guess
    md = procdocs.preview(str(docs / "ops" / "EC2スナップショット_削除方法.md"))
    assert md["kind"] == "markdown" and "一覧" in md["text"]
    assert procdocs.preview(str(docs / "ops" / "手順書.docx"))["text"] == "段落1"
    assert procdocs.preview(str(docs / "export" / "EC2スナップショット_削除方法.html"))["kind"] == "html"
    (tmp_path / "outside.md").write_text("x", encoding="utf-8")
    with pytest.raises(procdocs.DocError):
        procdocs.preview(str(tmp_path / "outside.md"))


@pytest.fixture()
def rt(tmp_path, monkeypatch):
    monkeypatch.setattr(routines, "ROUTINES_FILE", tmp_path / "routines.json")
    monkeypatch.setattr(routines, "PROGRESS_DIR", tmp_path / "progress")
    monkeypatch.setattr(routines, "my_names", lambda: {"Me"})
    (tmp_path / "routines.json").write_text(json.dumps([
        {"id": "r1", "name": "EC2スナップショットの削除", "schedule_text": "毎週月曜", "assignee": "Me", "mine": True},
        {"id": "r2", "name": "Other work", "schedule_text": "1営", "assignee": "Other", "mine": False}], ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_assignee_always_and_month_only(rt):
    routines.set_assignee("r2", "Me・Other")
    r2 = next(r for r in routines.load_routines() if r["id"] == "r2")
    assert r2["assignee"] == "Me・Other" and r2["mine"]
    routines.set_assignee("r1", "Other", month="2026-12")  # this month only
    view = routines.month_view("2026-12", mine_only=False)
    r1 = next(r for r in view["rows"] if r["id"] == "r1")
    assert (r1["assignee"], r1["assignee_base"], r1["assignee_month"]) == ("Other", "Me", True)
    assert "r1" not in [r["id"] for r in routines.month_view("2026-12")["rows"]]  # not mine this month
    assert "r1" in [r["id"] for r in routines.month_view("2027-01")["rows"]]
    routines.set_progress("r1", "2026-12", "done")
    assert routines.progress("2026-12")["r1"]["assignee"] == "Other"  # a status change keeps the month's assignee
    with pytest.raises(ValueError):
        routines.set_assignee("nope", "x")


def test_link_docs(rt, docs):
    p = str(docs / "ops" / "Sophosライセンス削除.txt")
    assert routines.set_docs("r1", p) == [str((docs / "ops" / "Sophosライセンス削除.txt").resolve())]
    assert routines.month_view("2026-12")["rows"][0]["docs"][0]["name"] == "Sophosライセンス削除.txt"
    assert routines.set_docs("r1", routines.load_routines()[0]["docs"][0], add=False) == []
    with pytest.raises(ValueError):
        routines.set_docs("r1", str(rt / "routines.json"))  # outside the document folders


def test_browse_stays_inside_the_roots(docs, tmp_path):
    top = procdocs.browse()
    assert {d["name"] for d in top["dirs"]} == {"ops", "export"} and top["parent"] == ""
    ops = procdocs.browse(top["dirs"][1]["path"] if top["dirs"][1]["name"] == "ops" else top["dirs"][0]["path"])
    assert ".obsidian" not in [d["name"] for d in ops["dirs"]] and {f["ext"] for f in ops["files"]} == {"md", "txt", "docx"}
    assert [c["name"] for c in ops["crumbs"]][-1] == "ops" and ops["parent"] == str(docs.resolve())
    with pytest.raises(procdocs.DocError):
        procdocs.browse(str(tmp_path))


def test_schedule_change(rt):
    assert routines.schedule_preview("末5-月末", "2026-12")["windows"][0][1] == "2026-12-31"
    r = routines.set_schedule("r2", "1-3営業日")
    assert r["schedule_text"] == "1-3営業日" and routines.month_view("2026-12", mine_only=False)["rows"]
    assert next(x for x in routines.load_routines() if x["id"] == "r2")["rule"] == {"type": "monthly", "windows": [[1, 3]]}
    with pytest.raises(ValueError):
        routines.set_schedule("r2", "そのうち")  # unreadable: refused, nothing saved
