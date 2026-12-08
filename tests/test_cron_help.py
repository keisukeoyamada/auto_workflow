"""GET /api/cron/help answers (regression: a `from . import cronja` inside do_GET made the name local to the
whole method, so this branch raised NameError and the schedule help silently never showed)."""
import http.client
import json
import re
import threading

import pytest

from nakama import cronja, ui


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.delenv("NAKAMA_UI_GUEST_TABS", raising=False)
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _get(srv, path):
    def call(method, p, headers, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        conn.request(method, p, body=data, headers={"Host": "localhost", **headers})
        return conn.getresponse()

    res = call("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"}, b"username=x&password=owner-pw")
    cookie = res.getheader("Set-Cookie").split(";", 1)[0]
    res.read()
    page = call("GET", "/", {"Cookie": cookie}).read().decode("utf-8", "replace")
    token = re.search(r'const TOKEN = "([^"]+)"', page).group(1)
    return call("GET", path, {"Cookie": cookie, "X-Nakama-Token": token})


def test_cron_help_answers(server):
    res = _get(server, "/api/cron/help")
    assert res.status == 200
    assert json.loads(res.read()) == {"help": cronja.HELP}
