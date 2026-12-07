"""Bulk hand-over of designed requests to the devbox (fictional data only)."""
import pytest

from nakama import devimpl, devreq


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(devreq, "FILE", tmp_path / "requests.json")
    monkeypatch.setattr(devimpl, "QUEUE", tmp_path / "q")
    monkeypatch.setattr(devimpl, "enabled", lambda: True)
    monkeypatch.setattr(devimpl, "config", lambda: {})
    monkeypatch.setattr(devimpl, "_repo_slug", lambda: "x/y")

    def mk(text, spec="spec", questions=(), size="S", status="ready"):
        r = devreq.add(text)
        devreq.set_triage(r["id"], {"summary": "s", "size": size, "questions": list(questions), "spec": spec})
        devreq.update(r["id"], status=status)
        return r["id"]
    return mk


def st(rid):
    return next(r["status"] for r in devreq.load() if r["id"] == rid)


def test_only_ready_with_spec_all_of_them(env):
    a, b, c = env("a"), env("b", size="M"), env("c", size="L")
    nospec, design_only, working, done = env("n", spec="", status="open"), env("d", status="open"), env("w", status="working"), env("x", status="done")
    res = devimpl.enqueue_bulk()
    assert sorted(res["queued"]) == sorted([a, b, c]) and not res["failed"]
    assert [st(x) for x in (a, b, c)] == ["working"] * 3
    assert [st(x) for x in (nospec, design_only, working, done)] == ["open", "open", "working", "done"]
    assert devimpl.enqueue_bulk() == {"queued": [], "failed": []}  # pressing again hands nothing over twice


def test_failure_keeps_going(env, monkeypatch):
    a, b = env("a"), env("b")
    real = devimpl.enqueue

    def fake(ids):
        if ids == [a]:
            raise OSError("x")
        return real(ids)
    monkeypatch.setattr(devimpl, "enqueue", fake)
    res = devimpl.enqueue_bulk()
    assert res["queued"] == [b] and [f["id"] for f in res["failed"]] == [a] and st(a) == "ready"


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
        assert st(a) == "ready"
        ot =_token(_req(srv, "GET", "/", pw="owner-pw")[1])
        assert devimpl._bulk_lock.acquire(blocking=False)
        try:
            code, text = _req(srv, "POST", "/api/devreq/implement_bulk", pw="owner-pw", token=ot, body={})
        finally:
            devimpl._bulk_lock.release()
        assert code == 400 and "実行中" in json.loads(text)["error"] and st(a) == "ready"
        code, text = _req(srv, "POST", "/api/devreq/implement_bulk", pw="owner-pw", token=ot, body={})
        assert code == 200 and json.loads(text)["queued"] == [a]
    finally:
        srv.shutdown()


def test_page_button_is_wired_and_confirms():
    from pathlib import Path
    html = (Path(devimpl.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    delegated = next(l for l in html.splitlines() if 'ev.target.closest("[data-answer]' in l)
    assert "#dq-bulk" in delegated  # the click must reach the handler
    seg = html[html.index('t.id === "dq-bulk"'):][:700]
    assert "confirm(" in seg and "を実装に回します" in seg


def test_page_button_always_enabled_and_reports():
    from pathlib import Path
    html = (Path(devimpl.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="dq-bulk" style="padding:2px 10px" ${state.dqBulkBusy ? "disabled" : ""}' in html
    seg = html[html.index('t.id === "dq-bulk"'):][:1200]
    assert "受付中…" in seg and "件を実装に回しました" in seg and "対象なし" in seg and "toast(msg)" in seg


def test_triage_button_label_is_design_now():
    from pathlib import Path
    html = (Path(devimpl.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    assert '"dq-triage", "① 設計"' in html
    assert "今すぐ設計</button>" not in html  # merged into the flow figure
    assert "プルリクマージ" in html and 'r.guest ? "" : dqFlow(r)' in html


def test_phone_top_level_shows_flow_and_buttons_for_owner_only():
    from pathlib import Path
    html = (Path(devimpl.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    seg = html[html.index("if (mob && !dqSt) {"):][:700]
    assert 'r.guest ? "" : `<div class="dq-mflow">${dqFlow(r)}' in seg
    assert "dqBulkLine(r)" in seg and "dqImplLine(r)" in seg
