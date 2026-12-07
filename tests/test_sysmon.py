"""NAS metrics: parsers, sampling from a fake /proc, services file, and the owner-only API (offline)."""
import http.client
import json
import re
import threading
from types import SimpleNamespace

import pytest

from nakama import sysmon, ui

STAT1 = "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 1 1 1 1 0 0 0 0 0\n"
STAT2 = "cpu  200 0 200 1100 200 0 0 0 0 0\n"
NET = ("Inter-|   Receive\n face |bytes packets\n"
       "    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n"
       "  eth0: 1000 1 0 0 0 0 0 0 2000 1 0 0 0 0 0 0\n")


def _proc(root, stat, net_rx, net_tx):
    root.mkdir(parents=True, exist_ok=True)
    (root / "stat").write_text(stat)
    (root / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n")
    (root / "loadavg").write_text("0.50 0.40 0.30 1/100 1\n")
    (root / "1" / "net").mkdir(parents=True, exist_ok=True)
    (root / "1" / "net" / "dev").write_text(NET.replace("1000 1", f"{net_rx} 1").replace("2000 1", f"{net_tx} 1"))


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(sysmon, "_prev", {})
    monkeypatch.setattr(sysmon, "_history", sysmon.deque(maxlen=10))
    monkeypatch.setattr(sysmon, "_latest", {})
    monkeypatch.setattr(sysmon, "SERVICES_FILE", tmp_path / "services.json")


def test_parsers():
    assert sysmon.parse_cpu(STAT1) == (200, 1000)
    assert sysmon.parse_meminfo("MemTotal: 1000 kB\nMemAvailable: 250 kB\n") == (750 * 1024, 1000 * 1024)
    assert sysmon.parse_net(NET) == (1000, 2000)
    assert sysmon.parse_net(NET, "lo") == (999, 999)


def test_sample_computes_deltas_from_host_proc(tmp_path):
    root = tmp_path / "proc"
    cfg = {"proc_root": str(root), "disks": [str(tmp_path), "/nonexistent-mount"]}
    _proc(root, STAT1, 1000, 2000)
    first = sysmon.sample_once(cfg, now=100)
    assert first["cpu"] is None and first["mem"] == 75.0
    _proc(root, STAT2, 3000, 6000)
    p = sysmon.sample_once(cfg, now=110)
    assert p["cpu"] == 28.6  # busy +200 of +700 jiffies
    assert (p["rx"], p["tx"]) == (200, 400)
    assert sysmon._latest["load"] == [0.5, 0.4, 0.3]
    disks = sysmon._latest["disks"]
    assert disks[0]["pct"] is not None and disks[1]["pct"] is None  # a bad mount affects only its row


def test_unreadable_proc_does_not_raise(tmp_path):
    p = sysmon.sample_once({"proc_root": str(tmp_path / "missing")}, now=1)
    assert p["cpu"] is None and p["mem"] is None and sysmon._error


def test_services_bad_rows_are_unknown(tmp_path):
    sysmon.SERVICES_FILE.write_text(json.dumps([
        {"name": "A", "url": "http://svc.example.invalid/", "description": "d"},
        {"name": "B", "url": "javascript:alert(1)"},
        "oops",
        {"name": "C", "check": "svc.example.invalid:1"},
    ]))
    rows = sysmon.services_view()
    assert [r["status"] for r in rows] == ["", "unknown", "unknown", "unknown"]
    assert rows[0]["url"].startswith("http://") and rows[1]["url"] == ""
    sysmon.SERVICES_FILE.write_text("{not json")
    assert sysmon.services_view() == []


def test_history_is_capped(tmp_path):
    root = tmp_path / "proc"
    _proc(root, STAT1, 1, 1)
    for i in range(25):
        sysmon.sample_once({"proc_root": str(root)}, now=i)
    assert len(sysmon._history) == 10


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


def test_api_disabled_is_404_and_guest_is_refused(server, monkeypatch, tmp_path):
    off = SimpleNamespace(sysmon={})
    monkeypatch.setattr(sysmon, "load_fleet", lambda: off)
    assert _get(server, "/api/sysmon", "owner-pw") == 404
    on = SimpleNamespace(sysmon={"enabled": True, "proc_root": str(tmp_path / "none")})
    monkeypatch.setattr(sysmon, "load_fleet", lambda: on)
    monkeypatch.setattr(sysmon, "start", lambda: None)  # no sampler thread in tests
    assert _get(server, "/api/sysmon", "owner-pw") == 200
    monkeypatch.setenv("NAKAMA_UI_GUEST_TABS", "kaji")
    assert _get(server, "/api/sysmon", "guest-pw") in (401, 403)
