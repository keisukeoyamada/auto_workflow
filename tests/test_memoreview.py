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


def _docx(path, body_xml):
    import zipfile
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document {w}><w:body>{body_xml}</w:body></w:document>')


def test_read_docx_numbers_paragraphs_and_marks_highlights(tmp_path):
    from nakama.work import docx_tools
    f = tmp_path / "memo.docx"
    _docx(f, '<w:p><w:r><w:t>■ToDo</w:t></w:r></w:p>'
             '<w:p><w:pPr><w:numPr/></w:pPr><w:r><w:rPr><w:highlight w:val="yellow"/></w:rPr><w:t>確認する。</w:t></w:r>'
             '<w:r><w:t>（内野）</w:t></w:r></w:p>'
             '<w:p><w:r><w:txbxContent><w:p><w:r><w:t>text box</w:t></w:r></w:p></w:txbxContent></w:r></w:p>')
    lines = docx_tools.read_docx(str(f)).splitlines()
    assert lines[0] == "0001 ■ToDo" and lines[1] == "0002 • [[yellow:確認する。]]（内野）"
    assert len(lines) == 3 and "text box" not in lines[2]                       # text boxes are not main paragraphs


def test_docx_tools_are_allowed_and_check_their_own_paths(env):
    assert mr.check("mcp__docx__read_docx", "") is None
    assert mr.check("Write", str(env.tmp / "elsewhere" / "x.docx")) is not None   # edit_docx uses this rule


def _pptx(path):
    """Two slides listed in reverse file order (show order comes from presentation.xml), a table, notes, a hidden slide."""
    import zipfile
    ns = ('xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
          'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
    rel = 'http://schemas.openxmlformats.org/package/2006/relationships'
    sp = lambda t: f'<p:sp><p:txBody><a:p><a:r><a:t>{t}</a:t></a:r></a:p></p:txBody></p:sp>'
    tbl = ('<p:graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>企業</a:t></a:r></a:p></a:txBody></a:tc>'
           '<a:tc><a:txBody><a:p><a:r><a:t>回線</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("ppt/presentation.xml", f'<p:presentation {ns}><p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/></p:sldIdLst></p:presentation>')
        z.writestr("ppt/_rels/presentation.xml.rels", f'<Relationships xmlns="{rel}"><Relationship Id="rId1" Target="slides/slide1.xml"/><Relationship Id="rId2" Target="slides/slide2.xml"/></Relationships>')
        z.writestr("ppt/slides/slide2.xml", f'<p:sld {ns}><p:cSld><p:spTree>{sp("12月度 定例")}{tbl}</p:spTree></p:cSld></p:sld>')
        z.writestr("ppt/slides/slide1.xml", f'<p:sld {ns} show="0"><p:cSld><p:spTree>{sp("Appendix")}</p:spTree></p:cSld></p:sld>')
        z.writestr("ppt/slides/_rels/slide1.xml.rels", f'<Relationships xmlns="{rel}"><Relationship Id="rId9" Target="../notesSlides/notesSlide1.xml"/></Relationships>')
        z.writestr("ppt/notesSlides/notesSlide1.xml", f'<p:notes {ns}><p:cSld><p:spTree>{sp("補足のメモ")}{sp("2")}</p:spTree></p:cSld></p:notes>')


def test_read_pptx_in_show_order_with_tables_and_notes(tmp_path, env):
    from nakama.work import docx_tools
    f = tmp_path / "deck.pptx"
    _pptx(f)
    assert docx_tools.read_pptx(str(f)).splitlines() == [
        "=== スライド 1", "12月度 定例", "| 企業 | 回線 |",
        "=== スライド 2（非表示）", "Appendix", "（ノート）補足のメモ"]       # the slide number in the notes is dropped
    assert "mcp__docx__read_pptx" in mr.DOCX_TOOLS and "read_pptx" in mr._system()


def test_write_and_edit_keep_a_backup_of_the_original(env, monkeypatch):
    import asyncio
    monkeypatch.setattr(mr, "BACKUP_DIR", env.tmp / "bk")
    memo = env.deck / "20261217" / "memo.md"
    memo.parent.mkdir()
    memo.write_text("前の版", encoding="utf-8")
    guard = mr._hook("")
    assert asyncio.run(guard({"tool_name": "Edit", "tool_input": {"file_path": str(memo)}}, None, None)) == {}
    kept = list((env.tmp / "bk").glob("memo_退避_*.md"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "前の版"
    new = env.deck / "20261217" / "new.md"                                       # a new file: nothing to keep
    assert asyncio.run(guard({"tool_name": "Write", "tool_input": {"file_path": str(new)}}, None, None)) == {}
    assert len(list((env.tmp / "bk").iterdir())) == 1
    denied = asyncio.run(guard({"tool_name": "Write", "tool_input": {"file_path": str(env.tmp / "x.md")}}, None, None))
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny" and len(list((env.tmp / "bk").iterdir())) == 1
