"""App icon: preset / uploaded PNGs are stored under a fixed name, served without login, owner-only to change."""
import base64
import http.client
import json
import re
import threading

import pytest

from nakama import ui


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "ICON_DIR", tmp_path / "ui")
    monkeypatch.setattr(ui, "SESSION_FILE", tmp_path / "ui-sessions.json")
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_PASSWORD", "guest-pw")
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _raw(srv, method, path, headers=None, data=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    conn.request(method, path, body=data, headers={"Host": "localhost", **(headers or {})})
    res = conn.getresponse()
    return res.status, dict(res.getheaders()), res.read()


def _session(srv, pw):
    _, headers, _ = _raw(srv, "POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"},
                         f"username=x&password={pw}".encode())
    cookie = headers["Set-Cookie"].split(";")[0]
    _, _, page = _raw(srv, "GET", "/", {"Cookie": cookie})
    token = re.search(r'"([0-9a-f]{20,})"', page.decode()).group(1) if re.search(r'"([0-9a-f]{20,})"', page.decode()) else ""
    return {"Cookie": cookie, "X-Nakama-Token": token or srv.RequestHandlerClass.token, "Content-Type": "application/json"}


def _png(size):
    import struct
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", size, size) + b"\x08\x02\x00\x00\x00"


def _body(**kw):
    return {"kind": "custom", "png180": base64.b64encode(_png(180)).decode(), "png32": base64.b64encode(_png(32)).decode(), **kw}


def test_default_and_save_and_reset():
    assert ui.icon_state()["custom"] is False
    assert ui.icon_bytes("180")[:8] == b"\x89PNG\r\n\x1a\n"
    st = ui.icon_save(_body(kind="preset", preset="Blue!"))
    assert st["custom"] and st["preset"] == "blue"
    assert ui.icon_bytes("32") == _png(32)
    head = ui.apply_icon_head('<link rel="icon" type="image/svg+xml" href="data:x">\n__NAKAMA_ICON_HEAD__')
    assert "data:x" not in head and "/icon-32.png?v=" in head and "apple-touch-icon" in head
    ui.icon_reset()
    assert ui.icon_state()["custom"] is False and "data:x" in ui.apply_icon_head('<link rel="icon" type="image/svg+xml" href="data:x">\n__NAKAMA_ICON_HEAD__')


def test_rejects_bad_images():
    with pytest.raises(ValueError):
        ui.icon_save(_body(png180=base64.b64encode(b"GIF89a").decode()))
    with pytest.raises(ValueError):
        ui.icon_save(_body(png32=base64.b64encode(_png(180)).decode()))  # wrong size
    with pytest.raises(ValueError):
        ui.icon_save(_body(png180="***"))
    with pytest.raises(ValueError):
        ui.icon_save(_body(kind="../x"))
    with pytest.raises(ValueError):
        ui.icon_save({})
    assert not ui.ICON_DIR.exists()


def test_title_is_sanitised():
    st = ui.icon_save({"title": '<b>"家"</b>' + "あ" * 30})
    assert "<" not in st["title"] and '"' not in st["title"] and len(st["title"]) <= 20
    assert 'content="&lt;' not in ui.apply_icon_head("__NAKAMA_ICON_HEAD__")


def test_served_without_login_but_api_needs_owner(server):
    for path, size in (("/apple-touch-icon.png", 180), ("/icon-32.png", 32), ("/favicon.ico", 32)):
        code, headers, raw = _raw(server, "GET", path)
        assert code == 200 and headers["Content-Type"] == "image/png" and raw[:8] == b"\x89PNG\r\n\x1a\n"
    assert _raw(server, "GET", "/api/icon")[0] == 401
    assert _raw(server, "POST", "/api/icon", {"Content-Type": "application/json"}, b"{}")[0] == 401
    code, _, _ = _raw(server, "GET", "/icon-32.png", {"Host": "evil.example"})
    assert code == 403


def test_guest_cannot_change(server):
    guest = _session(server, "guest-pw")
    assert _raw(server, "POST", "/api/icon", guest, json.dumps(_body()).encode())[0] == 403
    assert _raw(server, "POST", "/api/icon/reset", guest, b"{}")[0] == 403
    owner = _session(server, "owner-pw")
    code, _, raw = _raw(server, "POST", "/api/icon", owner, json.dumps(_body()).encode())
    assert code == 200 and json.loads(raw)["custom"] is True
