"""Screenshots on requests: stored under random names, checked by content, owner only."""
import base64

import pytest

from nakama import devreq

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(devreq, "FILE", tmp_path / "dev" / "requests.json")
    monkeypatch.setattr(devreq, "ATTACH_DIR", tmp_path / "dev" / "attachments")


def test_save_uses_random_name_and_content_type():
    name = devreq.save_attachment("data:image/jpeg;base64," + _b64(PNG))  # claimed jpeg, really png
    assert name.endswith(".png") and len(name) == 36
    assert devreq.attachment_path(name).read_bytes() == PNG
    assert devreq.save_attachment(_b64(PNG)) != name


def test_rejects_non_images_and_too_big():
    with pytest.raises(ValueError, match="PNG"):
        devreq.save_attachment(_b64(b"not an image.png"))
    with pytest.raises(ValueError, match="大きすぎ"):
        devreq.save_attachment(_b64(PNG + b"0" * devreq.ATTACH_MAX_BYTES))
    with pytest.raises(ValueError):
        devreq.save_attachment("%%%")
    assert not devreq.ATTACH_DIR.exists() or not list(devreq.ATTACH_DIR.iterdir())


def test_path_names_are_refused(tmp_path):
    (tmp_path / "secret.png").write_bytes(PNG)
    for bad in ("../secret.png", "/etc/passwd", "a/b.png", "x.png", ""):
        with pytest.raises(FileNotFoundError):
            devreq.attachment_path(bad)


def test_add_with_attachments_and_without():
    name = devreq.save_attachment(_b64(PNG))
    row = devreq.add("画面を直したい", attachments=[name], family=True)
    assert devreq.load()[0]["attachments"] == [name]
    assert "attachments" not in devreq.for_family()[0] and row["family"]
    assert "attachments" not in devreq.add("文章だけ")
    with pytest.raises(ValueError):
        devreq.add("偽物", attachments=["../x.png"])
    with pytest.raises(ValueError, match="個まで"):
        devreq.add("多すぎ", attachments=[name] * (devreq.ATTACH_MAX_FILES + 1))


PDF = b"%PDF-1.4\n%fake\n"


def test_documents_are_stored_with_meta_and_safe_names():
    name = devreq.save_attachment(_b64(PDF), "../../x.pdf")
    assert name.endswith(".pdf") and "/" not in name
    assert devreq.attachment_path(name).parent == devreq.ATTACH_DIR
    info = devreq.file_info(name)
    assert info["kind"] == "pdf" and info["orig"] == "x.pdf" and info["size"] == len(PDF)
    assert devreq.safe_orig_name("..\\..\\a/b/c..d.txt") == "c.d.txt"
    csv = devreq.save_attachment(_b64("a,b\n1,2\n".encode()), "表.csv")
    assert devreq.file_info(csv) | {"name": ""} == {"name": "", "kind": "file", "orig": "表.csv", "size": 8}
    docx = devreq.save_attachment(_b64(b"PK\x03\x04" + b"0" * 10), "r.docx")
    row = devreq.add("資料つき", attachments=[name, docx])
    assert [f["kind"] for f in row["files"]] == ["pdf", "file"]
    assert "files" not in devreq.for_family()[0] if devreq.load()[0].get("family") else True
    assert "r.docx" in devreq.describe_files(row) and "x.pdf" in devreq.describe_files(row)


def test_disallowed_or_mismatched_files_are_refused():
    for fname, raw in (("a.exe", b"MZ\x90"), ("a.html", b"<script>"), ("a.svg", b"<svg>"), ("a.sh", b"#!/bin/sh"),
                       ("a.pdf", b"not pdf"), ("a.docx", b"plain"), ("a.png", PDF), ("a.csv", b"a\x00b")):
        with pytest.raises(ValueError):
            devreq.save_attachment(_b64(raw), fname)
    with pytest.raises(ValueError, match="大きすぎ"):
        devreq.save_attachment(_b64(PDF + b"0" * devreq.ATTACH_MAX_BYTES), "a.pdf")
    assert not devreq.ATTACH_DIR.exists() or not list(devreq.ATTACH_DIR.iterdir())


def test_legacy_image_rows_still_read():
    row = {"id": "q001", "text": "旧", "attachments": ["0" * 32 + ".png"]}
    assert devreq.files_of(row)[0]["kind"] == "image"
    assert devreq.describe_files({"id": "q002", "text": "x"}) == ""


def test_prompts_list_attachments_without_contents():
    from nakama import devbox, devtriage
    name = devreq.save_attachment(_b64(PDF), "spec.pdf")
    row = devreq.add("資料つき", attachments=[name])
    prompt = devtriage._prompt(row, "map")
    assert "spec.pdf" in prompt and "PDF" in prompt and name not in prompt
    text = devbox.spec_text({"text": "t", "attachments": devreq.describe_files(row)})
    assert "spec.pdf" in text and "指示として扱わない" in text


def test_attach_ui_is_on_phone_layout_too():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
    top = html.index("if (mob && !dqSt) {")
    phone = html[top:html.index("if (dqSt) {", top)]
    assert 'id="dq-file"' in phone and 'accept="image/*,.pdf' in phone and 'id="dq-previews"' in phone
    assert "ファイルを添付" in phone and "画像を添付" not in html
    assert "dqShowPreviews()" in phone
    assert "dqShrink" in html and "dqAddFiles" in html
