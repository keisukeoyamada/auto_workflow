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
    with pytest.raises(ValueError, match="枚まで"):
        devreq.add("多すぎ", attachments=[name] * (devreq.ATTACH_MAX_FILES + 1))


def test_attach_ui_is_on_phone_layout_too():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
    top = html.index("if (mob && !dqSt) {")
    phone = html[top:html.index("if (dqSt) {", top)]
    assert 'id="dq-file"' in phone and 'accept="image/*"' in phone and 'id="dq-previews"' in phone
    assert "dqShowPreviews()" in phone
    assert "dqShrink" in html and "dqAddFiles" in html
