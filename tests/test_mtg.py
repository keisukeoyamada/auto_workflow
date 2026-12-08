"""MTG tab (Personal): config gate, URL check, owner-only API, and the tab wiring in the page (offline)."""
import http.client
import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from nakama import spaces, ui
from nakama.personal import mtg

HTML = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
URL = "https://nas.tail0000.ts.net:8443/"


def _fleet(monkeypatch, cfg):
    monkeypatch.setattr(mtg, "load_fleet", lambda: SimpleNamespace(mtg=cfg))
    monkeypatch.setattr(spaces, "has", lambda space: True)  # every space served, whatever the local fleet.yaml says


def test_off_by_default_is_404(monkeypatch):
    _fleet(monkeypatch, {})
    with pytest.raises(FileNotFoundError):
        mtg.view()


def test_on_returns_url(monkeypatch):
    _fleet(monkeypatch, {"enabled": True, "url": URL})
    assert mtg.view() == {"url": URL, "https": True}


@pytest.mark.parametrize("bad", ["", "javascript:alert(1)", "ftp://nas/", "https://", "nas:8088"])
def test_bad_url_is_refused(monkeypatch, bad):
    _fleet(monkeypatch, {"enabled": True, "url": bad})
    with pytest.raises(ValueError):
        mtg.view()


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_PASSWORD", "guest-pw")
    monkeypatch.delenv("NAKAMA_UI_GUEST_TABS", raising=False)
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _get(srv, path, pw):
    def call(method, p, headers, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        conn.request(method, p, body=data, headers={"Host": "localhost", **headers})
        return conn.getresponse()

    res = call("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"}, f"username=x&password={pw}".encode())
    cookie = res.getheader("Set-Cookie").split(";", 1)[0]
    res.read()
    page = call("GET", "/", {"Cookie": cookie}).read().decode("utf-8", "replace")
    token = re.search(r'const TOKEN = "([^"]+)"', page).group(1)
    return call("GET", path, {"Cookie": cookie, "X-Nakama-Token": token}).status


def test_api_is_owner_only(server, monkeypatch):
    _fleet(monkeypatch, {})
    assert _get(server, "/api/mtg", "owner-pw") == 404
    _fleet(monkeypatch, {"enabled": True, "url": URL})
    assert _get(server, "/api/mtg", "owner-pw") == 200
    monkeypatch.setenv("NAKAMA_UI_GUEST_TABS", "kaji,rongo")
    assert _get(server, "/api/mtg", "guest-pw") in (401, 403)  # a family login never gets the address


def test_tab_is_in_personal_home_and_rendered():
    assert '{ id: "mtg", label: "MTG", feature: "mtg",' in HTML
    assert 'tabs: ["personal", "askai", "agents", "rongo", "mtg"] }' in HTML
    assert 'else if (tab.id === "mtg") renderMtg();' in HTML
    assert 'referrerpolicy="no-referrer"' in HTML and 'rel="noopener"' in HTML
