"""Private Gmail/Calendar MCP: the gate fails closed, read-only scopes only, counts only (offline, temp dirs)."""
import json
import logging

import pytest

from nakama import guard

from nakama.personal import private_mcp as pm
from nakama.config import AgentSpec

RO = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/calendar.readonly"]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    cfg = {"enabled": True, "services": ["gmail", "calendar"], "token_path": str(tmp_path / "pm" / "token.json")}
    monkeypatch.setattr(pm, "config", lambda: cfg)
    monkeypatch.setattr(pm, "LOCAL_FILE", tmp_path / "private-mcp.yaml")
    pm._cache.update(at=0.0, data=None)
    return cfg, tmp_path


ACCOUNT = "owner@example.invalid"  # dummy


def _local(tmp_path, **over):
    d = {"private": True, "allowed_accounts": [ACCOUNT]}
    d.update(over)
    (tmp_path / "private-mcp.yaml").write_text(json.dumps(d))


def _token(tmp_path, scopes, account=ACCOUNT):
    p = tmp_path / "pm" / "token.json"
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps({"scopes": scopes, "refresh_token": "dummy", "account": account}))


def test_off_when_not_configured_or_disabled(env, monkeypatch):
    cfg, tmp = env
    _token(tmp, RO)
    _local(tmp)
    monkeypatch.setattr(pm, "config", lambda: {})
    assert pm.private_mcp_active() == (False, "not_configured")
    st = pm.status(fetch=pytest.fail)  # default: no connection, only the reason is shown
    assert st["show"] and st["active"] is False and st["reason"] == "not_configured" and st["message"]
    assert "cards" not in st
    monkeypatch.setattr(pm, "config", lambda: {**cfg, "enabled": False})
    assert pm.private_mcp_active() == (False, "disabled")
    st = pm.status(fetch=pytest.fail)  # no MCP call at all
    assert st["show"] and st["message"] and "cards" not in st


def test_each_missing_gate_gives_a_reason(env):
    cfg, tmp = env
    assert pm.private_mcp_active() == (False, "no_optin")  # no local file
    _local(tmp)
    assert pm.private_mcp_active() == (False, "no_token")
    _token(tmp, RO)
    assert pm.private_mcp_active() == (True, "ok")
    _local(tmp, private=False)  # not declared private
    assert pm.private_mcp_active() == (False, "no_optin")
    _local(tmp, allowed_accounts=[])  # allow-list empty
    assert pm.private_mcp_active() == (False, "no_account")
    _local(tmp, allowed_accounts=["other@example.invalid"])
    assert pm.private_mcp_active() == (False, "account_mismatch")
    _local(tmp)
    _token(tmp, RO, account="")
    assert pm.private_mcp_active() == (False, "account_unknown")
    _token(tmp, RO, account=ACCOUNT.upper())  # case-insensitive match
    assert pm.private_mcp_active() == (True, "ok")
    pm.LOCAL_FILE.write_text("private: [unclosed")  # broken local file
    assert pm.private_mcp_active() == (False, "bad_local")
    _local(tmp)
    (tmp / "pm" / "token.json").write_text("not json")
    assert pm.private_mcp_active() == (False, "bad_token")
    st = pm.status(fetch=pytest.fail)
    assert st["show"] and not st["active"] and st["message"]


def test_non_readonly_scope_is_refused(env):
    _, tmp = env
    _local(tmp)
    _token(tmp, RO + ["https://www.googleapis.com/auth/gmail.send"])
    assert pm.private_mcp_active() == (False, "bad_scope")
    _token(tmp, [])
    assert pm.private_mcp_active() == (False, "bad_scope")
    assert "cards" not in pm.status(fetch=pytest.fail)


def test_error_in_gate_turns_off(env, monkeypatch):
    _, tmp = env
    _local(tmp)  # earlier gates open, so the gate reaches token_path()

    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(pm, "token_path", lambda cfg=None: boom())
    assert pm.private_mcp_active() == (False, "error")
    st = pm.status(fetch=pytest.fail)  # shown as off with a reason; no fetch
    assert st["active"] is False and "cards" not in st


def _servers(tmp):
    _local(tmp, **{s: {"command": "x", "tool": "t"} for s in ("gmail", "calendar")})


def test_gate_open_without_server_settings_is_its_own_state(env):
    _, tmp = env
    _local(tmp)
    _token(tmp, RO)  # all gates open, but no gmail / calendar server is described
    st = pm.status(fetch=pytest.fail)  # no fetch attempted
    assert st["show"] and st["active"] is False and st["reason"] == "no_server" and st["message"]
    assert "cards" not in st


def test_mcp_child_gets_minimal_environment(env, monkeypatch):
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "dummy-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-key")
    monkeypatch.setenv("PATH", "/usr/bin")
    e = pm.child_env()
    assert set(e) <= set(pm.CHILD_ENV_KEYS) | {"NAKAMA_PRIVATE_MCP_TOKEN"}
    assert e["PATH"] == "/usr/bin" and e["NAKAMA_PRIVATE_MCP_TOKEN"].endswith("token.json")
    assert "dummy-secret" not in str(e) and "dummy-key" not in str(e)


def test_services_are_fetched_in_parallel(env):
    import threading
    _, tmp = env
    _token(tmp, RO)
    _servers(tmp)
    barrier = threading.Barrier(2, timeout=3)  # both must be in flight together, or this raises

    def fetch(svc):
        barrier.wait()
        return 1

    st = pm.status(fetch=fetch)
    assert st["cards"] == {"gmail": {"ok": True, "count": 1, "items": []}, "calendar": {"ok": True, "count": 1, "items": []}}


def test_no_agent_has_bash_and_bash_cannot_name_the_token(env):
    from nakama.runner import BASE_TOOLS
    _, tmp = env
    assert "Bash" not in BASE_TOOLS
    spec = AgentSpec(name="a", model="m", writes=[str(tmp)])
    assert guard.check_tool_call(spec, "Bash", {"command": f"cat {tmp / 'pm' / 'token.json'}"})
    assert guard.check_tool_call(spec, "Bash", {"command": "cat private-mcp/token.json"})
    assert guard.check_tool_call(spec, "Bash", {"command": "ls"}) is None


def test_counts_only_and_one_card_failing_alone(env, caplog):
    _, tmp = env
    _token(tmp, RO)
    _servers(tmp)

    def fetch(svc):
        if svc == "calendar":
            raise ConnectionError("secret subject line")
        return {"count": 3, "items": [{"title": "dummy subject", "sub": "dummy sender"}]}

    with caplog.at_level(logging.DEBUG):
        st = pm.status(fetch=fetch)
    assert st["active"] and st["cards"]["calendar"] == {"ok": False}
    assert st["cards"]["gmail"] == {"ok": True, "count": 3, "items": [{"title": "dummy subject", "sub": "dummy sender"}]}
    assert "secret subject" not in caplog.text and "dummy subject" not in caplog.text and "ConnectionError" in caplog.text


def test_extract_items_keeps_display_fields_only():
    raw = json.dumps([{"subject": "dummy subject", "from": "dummy sender", "body": "BODYTEXT"}] * 7)
    items = pm.extract_items(raw)
    assert len(items) == pm.MAX_ITEMS and items[0] == {"title": "dummy subject", "sub": "dummy sender"}
    assert "BODYTEXT" not in str(items)
    ev = pm.extract_items(json.dumps({"events": [{"summary": "dummy event", "start": {"dateTime": "2026-01-01T09:00"}}]}))
    assert ev == [{"title": "dummy event", "sub": "2026-01-01T09:00"}]
    assert pm.extract_items("plain text") == []


def test_work_agent_never_gets_private_mcp(env, monkeypatch):
    """The private path is the dashboard card only: a default work agent gets no gmail/calendar server or tool."""
    from pathlib import Path
    from nakama import mcp_gui
    from nakama.config import Fleet, mcp_servers_for
    _, tmp = env
    monkeypatch.setattr(mcp_gui, "FILES", {"work": tmp / "mcp-work.json", "private": tmp / "mcp-private.json"})
    fleet = Fleet(timezone="UTC", owner={}, limits={}, notify={}, connectors={}, agents={}, source=Path("."))
    spec = AgentSpec(name="a", model="m", environment="work")
    assert mcp_servers_for(spec, fleet) == {}
    from nakama.runner import BASE_TOOLS
    assert not any("gmail" in t.lower() or "calendar" in t.lower() for t in BASE_TOOLS)


def test_count_result_drops_contents():
    assert pm.count_result('[{"subject": "a"}, {"subject": "b"}]') == 2
    assert pm.count_result('{"resultSizeEstimate": 7}') == 7
    assert pm.count_result('{"events": [1, 2, 3]}') == 3
    assert pm.count_result("plain text") is None


def test_agent_sandbox_cannot_touch_token_or_settings(env):
    _, tmp = env
    spec = AgentSpec(name="a", model="m", writes=[str(tmp)])
    assert guard.check_tool_call(spec, "Read", {"file_path": str(tmp / "pm" / "token.json")})
    assert guard.check_tool_call(spec, "Write", {"file_path": str(tmp / "pm" / "token.json")})
    assert guard.check_tool_call(spec, "Read", {"file_path": str(pm.LOCAL_FILE)})
    assert guard.check_tool_call(spec, "Write", {"file_path": str(tmp / "other.txt")}) is None


def test_gitignore_and_example_stay_private():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    ignore = (root / ".gitignore").read_text()
    assert "private-mcp/" in ignore and "config/private-mcp.yaml" in ignore and "token.json" in ignore
    ex = (root / "config" / "fleet.example.yaml").read_text()
    assert "private_mcp:\n  enabled: false" in ex
