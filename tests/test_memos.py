"""Memo photos, 追記, AI 添削, アーカイブ, 削除."""
import base64
from types import SimpleNamespace

import pytest

from nakama import memos, ui

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 20).decode()


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr(memos, "MEMOS_DIR", tmp_path)
    monkeypatch.setattr(memos, "IMAGES_DIR", tmp_path / "images")
    monkeypatch.setattr(memos, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(memos, "load_fleet", lambda: SimpleNamespace(timezone="Asia/Tokyo"))
    (tmp_path / "20261209-100000.md").write_text("---\nstatus: new\n---\n最初のメモ\n", encoding="utf-8")
    return tmp_path


def test_photos_are_checked_and_linked(ws):
    line = memos.image_lines([PNG])
    name = memos.IMAGE_LINE_RE.findall(line)[0]
    assert memos.image_path(name).read_bytes().startswith(b"\x89PNG")
    with pytest.raises(ValueError):
        memos.image_lines(["data:image/png;base64," + base64.b64encode(b"not an image").decode()])
    with pytest.raises(FileNotFoundError):
        memos.image_path("../secret.png")


def test_append_proofread_replace_keep_photos(ws):
    memos.append("20261209-100000", "続きの話", [PNG])
    text = (ws / "20261209-100000.md").read_text(encoding="utf-8")
    assert "**追記" in text and "続きの話" in text and "status: new" in text
    name = memos.IMAGE_LINE_RE.findall(text)[0]
    # the model drops the photo line: it is put back, so a photo is never lost
    r = memos.proofread("最初のメモ\n![写真](images/" + name + ")", ask=lambda t, s: "最初のメモ（清書）")
    assert r["text"].startswith("最初のメモ（清書）") and name in r["text"]
    memos.replace_body("20261209-100000", "清書だけ")
    after = (ws / "20261209-100000.md").read_text(encoding="utf-8")
    assert after.startswith("---\nstatus: new\n---\n清書だけ") and name in after
    with pytest.raises(ValueError):
        memos.append("20261209-100000", "  ")


def test_archive_and_delete(ws):
    memos.archive("20261209-100000")
    assert "status: archived" in (ws / "20261209-100000.md").read_text(encoding="utf-8")
    memos.archive("20261209-100000", on=False)
    assert "status: new" in (ws / "20261209-100000.md").read_text(encoding="utf-8")
    memos.append("20261209-100000", "", [PNG])
    memos.delete("20261209-100000")
    assert not (ws / "20261209-100000.md").exists() and (ws / "trash" / "20261209-100000.md").exists()
    assert list((ws / "trash" / "images").iterdir()) and not list((ws / "images").iterdir())  # photos go along
    with pytest.raises(ValueError):
        memos.delete("../x")


def test_quick_memo_with_only_a_photo(ws, monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "WORKSPACE_DIR", tmp_path / "w")
    monkeypatch.setattr(ui, "ROOT", tmp_path)
    monkeypatch.setattr(ui, "load_fleet", lambda: SimpleNamespace(timezone="Asia/Tokyo"))
    rel = ui.save_memo("", [PNG])
    body = (tmp_path / rel).read_text(encoding="utf-8")
    assert "![写真](images/" in body and "status: new" in body
