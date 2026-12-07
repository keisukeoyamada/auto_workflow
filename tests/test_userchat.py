"""Family chat / notes: encrypted per-user store, limits, isolation, floating buttons."""
import http.client
import json
import threading
import time

import pytest

from nakama import guestchat, ui, userstore


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NAKAMA_USERDATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAKAMA_USERKEY_FILE", str(tmp_path / "key" / "userstore.key"))
    monkeypatch.setattr(ui, "SESSION_FILE", tmp_path / "ui-sessions.json")
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)
    monkeypatch.setattr(guestchat, "MIN_INTERVAL", 0)
    guestchat._last_send.clear()
    guestchat._ip_hits.clear()
    monkeypatch.setattr(guestchat, "ask", lambda past, text: "answer:" + text[:5])
    return tmp_path


def test_files_are_encrypted_and_named_from_id(store):
    guestchat.send("family", "secret-sentence")
    files = list((store / "data").glob("*.bin"))
    assert len(files) == 1 and "family" not in files[0].name
    assert b"secret-sentence" not in files[0].read_bytes()
    assert (store / "key" / "userstore.key").stat().st_mode & 0o777 == 0o600
    raw = bytearray(files[0].read_bytes())
    raw[30] ^= 1
    files[0].write_bytes(bytes(raw))
    assert guestchat.history("family")["messages"] == []  # a tampered file is rejected


def test_users_are_isolated_and_deletable():
    guestchat.send("a", "hello a")
    guestchat.save_note("a", "note a")
    assert guestchat.history("b")["messages"] == [] and guestchat.notes("b")["notes"] == []
    h = guestchat.history("a")
    assert [m["role"] for m in h["messages"]] == ["user", "assistant"]
    guestchat.delete_messages("a", h["messages"][0]["id"])
    assert len(guestchat.history("a")["messages"]) == 1
    nid = guestchat.notes("a")["notes"][0]["id"]
    guestchat.save_note("a", "edited", nid)
    assert guestchat.notes("a")["notes"][0]["text"] == "edited"
    guestchat.delete_note("a", nid)
    guestchat.delete_messages("a", everything=True)
    assert userstore.load("a")["chat"] == [] and userstore.load("a")["memo"] == []


def test_limits(monkeypatch):
    monkeypatch.setenv("NAKAMA_GUESTCHAT_DAILY", "2")
    guestchat.send("a", "1")
    guestchat.send("a", "2")
    with pytest.raises(ValueError, match="上限"):
        guestchat.send("a", "3")
    with pytest.raises(ValueError):
        guestchat.send("b", "x" * (guestchat.MAX_INPUT + 1))
    monkeypatch.setattr(guestchat, "_today", lambda: "2099-01-01")  # the next day: recovered
    assert guestchat.send("a", "4")
    monkeypatch.setenv("NAKAMA_GUESTCHAT_GLOBAL_DAILY", "1")
    with pytest.raises(ValueError, match="全体"):
        guestchat.send("c", "y")


def test_rate_limit(monkeypatch):
    monkeypatch.setattr(guestchat, "MIN_INTERVAL", 60)
    guestchat.send("a", "1")
    with pytest.raises(ValueError, match="早すぎ"):
        guestchat.send("a", "2")


def test_failure_does_not_leak_content(monkeypatch):
    def boom(past, text):
        raise RuntimeError("leak:" + text)

    monkeypatch.setattr(guestchat, "ask", boom)
    msgs = guestchat.send("a", "private words")["messages"]
    assert "leak" not in msgs[-1]["text"]


def test_purge_after_90_days():
    guestchat.send("a", "old")
    guestchat.save_note("a", "oldnote")
    assert userstore.purge_old() == 0
    assert userstore.purge_old(now=time.time() + 91 * 86400) == 3
    assert not list(userstore.data_dir().glob("*.bin"))


def test_no_tools_and_no_repo_access():
    import inspect

    assert "tools=[]" in inspect.getsource(guestchat._call_claude)
    assert "allowed_tools=[]" in inspect.getsource(guestchat._call_claude)
    src = inspect.getsource(guestchat)
    imports = [ln for ln in src.splitlines() if ln.lstrip().startswith(("import ", "from "))]
    assert not any(w in ln for ln in imports for w in ("chat import", "import chat", "projects", "vault", "scripts"))


# ----- through the HTTP server -----
@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_PASSWORD", "guest-pw")
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _call(srv, method, path, pw, body=None):
    def raw(m, p, headers, data=None):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        c.request(m, p, body=data, headers={"Host": "localhost", **headers})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode()

    _, h, _ = raw("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"}, f"username=x&password={pw}".encode())
    cookie = h["Set-Cookie"].split(";", 1)[0]
    _, _, page = raw("GET", "/", {"Cookie": cookie})
    token = page.split('const TOKEN = "', 1)[1].split('"', 1)[0]
    headers = {"Cookie": cookie, "X-Nakama-Token": token, "Content-Type": "application/json"}
    code, _, text = raw(method, path, headers, json.dumps(body).encode() if body is not None else None)
    return code, json.loads(text)


def test_api_uses_server_side_identity_only(server):
    code, d = _call(server, "POST", "/api/me/memo/save", "guest-pw", {"text": "family note", "uid": "owner", "user": "owner"})
    assert code == 200 and d["notes"][0]["text"] == "family note"
    assert _call(server, "GET", "/api/me/memo", "guest-pw")[1]["notes"][0]["text"] == "family note"  # another session, same family
    assert _call(server, "GET", "/api/me/memo", "owner-pw")[1]["notes"] == []  # the owner never sees it
    code, d = _call(server, "POST", "/api/me/chat/send", "guest-pw", {"text": "hi"})
    assert code == 200 and d["messages"][-1]["text"].startswith("answer:")
    assert _call(server, "GET", "/api/me/chat", "owner-pw")[1]["messages"] == []


def _raw(srv, method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    c.request(method, path, body=json.dumps(body).encode() if body is not None else None,
              headers={"Host": "localhost", "Content-Type": "application/json", **(headers or {})})
    r = c.getresponse()
    text = r.read().decode()
    return r.status, dict(r.getheaders()), text


def _visitor(srv, cookie=None):
    """Open /guest like a new device; returns (cookie header, token, device id)."""
    code, h, page = _raw(srv, "GET", "/guest", {"Cookie": cookie} if cookie else None)
    assert code == 200
    if cookie is None:
        sc = h["Set-Cookie"]
        assert "HttpOnly" in sc and "SameSite" in sc
        cookie = sc.split(";", 1)[0]
    gid = cookie.split("=", 1)[1]
    assert f'GUEST_ID = VISITOR ? "{gid}"' in page
    token = page.split('const TOKEN = "', 1)[1].split('"', 1)[0]
    return cookie, token, gid


def _v(srv, v, method, path, body=None):
    code, _, text = _raw(srv, method, path, {"Cookie": v[0], "X-Nakama-Token": v[1]}, body)
    return code, json.loads(text)


def test_guest_ids_are_per_device_and_unguessable(server):
    a, b = _visitor(server), _visitor(server)
    assert a[2] != b[2] and len(a[2]) >= 43
    assert _visitor(server, a[0])[2] == a[2]  # the same device keeps its id (no new cookie)


def test_guest_a_is_invisible_to_guest_b_family_and_owner(server):
    a, b = _visitor(server), _visitor(server)
    # a forged uid / id in the request is ignored: the server uses the cookie only
    code, d = _v(server, a, "POST", "/api/me/memo/save", {"text": "a-memo", "uid": "g-" + b[2], "user": "family"})
    assert code == 200 and d["notes"][0]["text"] == "a-memo"
    assert _v(server, a, "POST", "/api/me/chat/send", {"text": "hi from a", "uid": "family"})[0] == 200
    assert _v(server, a, "GET", "/api/me/memo?uid=" + "g-" + b[2])[1]["notes"][0]["text"] == "a-memo"
    assert _v(server, b, "GET", "/api/me/memo")[1]["notes"] == []
    assert _v(server, b, "GET", "/api/me/chat")[1]["messages"] == []
    assert _call(server, "GET", "/api/me/memo", "guest-pw")[1]["notes"] == []   # family
    assert _call(server, "GET", "/api/me/chat", "guest-pw")[1]["messages"] == []
    assert _call(server, "GET", "/api/me/memo", "owner-pw")[1]["notes"] == []   # owner
    # B cannot delete A's note either
    nid = _v(server, a, "GET", "/api/me/memo")[1]["notes"][0]["id"]
    _v(server, b, "POST", "/api/me/memo/delete", {"id": nid})
    assert len(_v(server, a, "GET", "/api/me/memo")[1]["notes"]) == 1


def test_family_is_shared_across_devices_and_apart_from_guests(server):
    _call(server, "POST", "/api/me/memo/save", "guest-pw", {"text": "family note"})
    assert _call(server, "GET", "/api/me/memo", "guest-pw")[1]["notes"][0]["text"] == "family note"  # another login/device
    v = _visitor(server)
    assert _v(server, v, "GET", "/api/me/memo")[1]["notes"] == []


def test_visitor_reaches_nothing_else(server):
    v = _visitor(server)
    for path in ("/api/overview", "/api/chats", "/api/credit/months", "/api/icon"):
        assert _v(server, v, "GET", path)[0] == 401
    bad = ("nakama_guest=short", "nakama_guest=" + "!" * 43)
    for cookie in bad:  # no cookie or a malformed one: no identity
        assert _raw(server, "GET", "/api/me/memo", {"Cookie": cookie, "X-Nakama-Token": v[1]})[0] == 401
    assert _raw(server, "GET", "/api/me/memo", {"X-Nakama-Token": v[1]})[0] == 401
    assert _raw(server, "GET", "/api/me/memo", {"Cookie": v[0], "X-Nakama-Token": "x"})[0] == 403
    assert _raw(server, "GET", "/")[0] == 303  # the dashboard itself still needs a login


def test_guest_restore_from_local_copy(server):
    a = _visitor(server)
    _v(server, a, "POST", "/api/me/memo/save", {"text": "kept"})
    other = _visitor(server)
    code, h, _ = _raw(server, "POST", "/api/guest/restore", {"Cookie": other[0], "X-Nakama-Token": other[1]}, {"id": a[2]})
    assert code == 200 and a[2] in h["Set-Cookie"] and "HttpOnly" in h["Set-Cookie"]
    code, _, _ = _raw(server, "POST", "/api/guest/restore", {"Cookie": other[0], "X-Nakama-Token": other[1]}, {"id": "x" * 43})
    assert code == 404  # an id nobody has used cannot be adopted


def test_ip_limits_apply_across_ids(monkeypatch):
    monkeypatch.setenv("NAKAMA_GUESTCHAT_IP_DAILY", "2")
    guestchat.send("g-1", "1", "10.0.0.1")
    guestchat.send("g-2", "2", "10.0.0.1")
    with pytest.raises(ValueError, match="接続元"):
        guestchat.send("g-3", "3", "10.0.0.1")  # a fresh id from the same address
    assert guestchat.send("g-4", "4", "10.0.0.2")  # another address is unaffected
    monkeypatch.setenv("NAKAMA_GUESTCHAT_IP_DAILY", "100")
    monkeypatch.setenv("NAKAMA_GUESTCHAT_IP_PER_MIN", "1")
    guestchat.send("g-5", "5", "10.0.0.3")
    with pytest.raises(ValueError, match="早すぎ"):
        guestchat.send("g-6", "6", "10.0.0.3")


def test_daily_limit_and_interval_are_per_id(monkeypatch):
    monkeypatch.setenv("NAKAMA_GUESTCHAT_DAILY", "1")
    monkeypatch.setattr(guestchat, "MIN_INTERVAL", 60)
    guestchat.send("g-a", "1")
    assert guestchat.send("g-b", "1")  # another id has its own allowance and its own interval


def test_family_still_cannot_reach_owner_apis(server):
    assert _call(server, "GET", "/api/chats", "guest-pw")[0] == 403


def test_floating_buttons_in_page():
    html = ui.INDEX_HTML.read_text(encoding="utf-8")
    for i in ("fl-reload", "fl-chat", "fl-memo"):
        assert f'id="{i}"' in html
    assert "setPointerCapture" in html and "requestAnimationFrame" in html and "prefers-reduced-motion" in html
    assert "localStorage" in html and "nkFab" in html
