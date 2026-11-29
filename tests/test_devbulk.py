"""Bulk hand-over of designed requests to the devbox (fictional data only)."""
import pytest

from nakama import devimpl, devreq


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(devreq, "FILE", tmp_path / "requests.json")
    monkeypatch.setattr(devimpl, "QUEUE", tmp_path / "q")
    monkeypatch.setattr(devimpl, "enabled", lambda: True)
    monkeypatch.setattr(devimpl, "config", lambda: {"bulk_max": 2})
    monkeypatch.setattr(devimpl, "_repo_slug", lambda: "x/y")

    def mk(text, spec="spec", questions=(), size="S", status="open"):
        r = devreq.add(text)
        devreq.set_triage(r["id"], {"summary": "s", "size": size, "questions": list(questions), "spec": spec})
        devreq.update(r["id"], status=status)
        return r["id"]
    return mk


def st(rid):
    return next(r["status"] for r in devreq.load() if r["id"] == rid)


def test_only_designed_and_cap(env):
    a, b, c = env("a"), env("b", size="M"), env("c")
    q, nospec, big, started = env("q", questions=["?"]), env("n", spec=""), env("l", size="L"), env("r", status="hold")
    res = devimpl.enqueue_bulk()
    assert res["queued"] == [a, b] and res["deferred"] == [c] and not res["failed"]
    assert [st(x) for x in (a, b)] == ["working"] * 2
    assert [st(x) for x in (c, q, nospec, big, started)] == ["open", "open", "open", "open", "hold"]
    assert devimpl.enqueue_bulk()["queued"] == [c]  # a, b are not handed over twice


def test_failure_keeps_going(env, monkeypatch):
    a, b = env("a"), env("b")
    real = devimpl.enqueue

    def fake(ids):
        if ids == [a]:
            raise OSError("x")
        return real(ids)
    monkeypatch.setattr(devimpl, "enqueue", fake)
    res = devimpl.enqueue_bulk()
    assert res["queued"] == [b] and [f["id"] for f in res["failed"]] == [a] and st(a) == "open"


def test_reject_concurrent_and_disabled(env, monkeypatch):
    env("a")
    assert devimpl._bulk_lock.acquire(blocking=False)
    try:
        with pytest.raises(ValueError):
            devimpl.enqueue_bulk()
    finally:
        devimpl._bulk_lock.release()
    monkeypatch.setattr(devimpl, "enabled", lambda: False)
    with pytest.raises(PermissionError):
        devimpl.enqueue_bulk()


def test_guest_refused_and_running_conflict_is_400(env, monkeypatch):
    import json
    import threading

    from nakama import ui
    from test_guest import _req, _token
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)
    monkeypatch.setattr(ui, "SESSION_FILE", devreq.FILE.parent / "s.json")
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_PASSWORD", "guest-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_TABS", "devreq")
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        a = env("a")
        gt = _token(_req(srv, "GET", "/", pw="guest-pw")[1])
        assert _req(srv, "POST", "/api/devreq/implement_bulk", pw="guest-pw", token=gt, body={})[0] == 403
        assert st(a) == "open"
        ot = _token(_req(srv, "GET", "/", pw="owner-pw")[1])
        assert devimpl._bulk_lock.acquire(blocking=False)
        try:
            code, text = _req(srv, "POST", "/api/devreq/implement_bulk", pw="owner-pw", token=ot, body={})
        finally:
            devimpl._bulk_lock.release()
        assert code == 400 and "実行中" in json.loads(text)["error"] and st(a) == "open"
        code, text = _req(srv, "POST", "/api/devreq/implement_bulk", pw="owner-pw", token=ot, body={})
        assert code == 200 and json.loads(text)["queued"] == [a]
    finally:
        srv.shutdown()


def test_page_refetches_targets_before_confirm():
    from pathlib import Path
    html = (Path(devimpl.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    seg = html[html.index('t.id === "dq-bulk"'):][:900]
    assert seg.index('api("/api/devreq")') < seg.index("confirm(")


def test_triage_button_label_is_design_now():
    from pathlib import Path
    html = (Path(devimpl.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    assert '"dq-triage", "① 設計"' in html
    assert "今すぐ設計</button>" not in html  # merged into the flow figure
    assert "プルリクマージ" in html and 'r.guest ? "" : dqFlow(r)' in html
