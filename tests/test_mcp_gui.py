"""MCP on/off from the dashboard: per-environment files, fixed catalog, no secret values (offline, temp dirs)."""
import json

import pytest

from nakama import guard, mcp_gui

from nakama.personal import private_mcp as pm
from nakama.config import AgentSpec

SECRET = "dummy-secret-value-123"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_gui, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(mcp_gui, "FILES", {"work": tmp_path / "mcp-work.json", "private": tmp_path / "mcp-private.json"})
    monkeypatch.setattr(mcp_gui, "BACKUP_DIR", tmp_path / "bak")
    return tmp_path


def test_toggle_touches_only_that_environment(env):
    mcp_gui.set_enabled("private", "gmail", True)
    assert (env / "mcp-private.json").exists() and not (env / "mcp-work.json").exists()
    mcp_gui.set_enabled("work", "calendar", True)
    assert mcp_gui.load("private")["enabled"] == {"gmail": True}
    before = (env / "mcp-work.json").read_bytes()
    mcp_gui.set_enabled("private", "gmail", False)
    assert (env / "mcp-work.json").read_bytes() == before
    assert list((env / "bak").glob("mcp-private.json.*.bak"))  # previous version kept


def test_rejects_unknown_ids_and_envs(env):
    for args in (("private", "evil", True), ("home", "gmail", True), ("work", "gmail", "yes")):
        with pytest.raises(ValueError):
            mcp_gui.set_enabled(*args)
    assert not list(env.glob("mcp-*.json"))


def test_unset_reference_and_no_secret_in_output(env, monkeypatch):
    mcp_gui.set_enabled("private", "gmail", True)
    assert mcp_gui.status("private")[0]["state"] == "unset"
    (env / "mcp.json").write_text(json.dumps({"mcpServers": {"gmail": {
        "command": "x", "env": {"GMAIL_OAUTH_TOKEN": "${GMAIL_OAUTH_TOKEN}"}}}}))
    assert mcp_gui.servers_for_env("private") == {}  # not handed to the agent
    monkeypatch.setenv("PRIV_GMAIL_VAR", SECRET)
    (env / "mcp-private.json").write_text(json.dumps(
        {"enabled": {"gmail": True}, "refs": {"gmail": {"GMAIL_OAUTH_TOKEN": "PRIV_GMAIL_VAR"}}}))
    assert mcp_gui.status("private")[0]["state"] == "on"
    assert SECRET not in json.dumps(mcp_gui.overview()) and "PRIV_GMAIL_VAR" not in json.dumps(mcp_gui.overview())
    assert mcp_gui.servers_for_env("private")["gmail"]["env"]["GMAIL_OAUTH_TOKEN"] == SECRET
    assert mcp_gui.servers_for_env("work") == {}  # the work side never reads the private file


def test_guard_blocks_private_file_for_work_agent(env):
    work = AgentSpec(name="w", model="m")
    priv = AgentSpec(name="p", model="m", environment="private")
    target = str(mcp_gui.FILES["private"])
    assert guard.check_tool_call(work, "Read", {"file_path": target})
    assert guard.check_tool_call(work, "Write", {"file_path": target})
    assert guard.check_tool_call(work, "Bash", {"command": f"cat {target}"})
    assert guard.check_tool_call(priv, "Read", {"file_path": str(mcp_gui.FILES["work"])})


def test_private_card_follows_gui(env, monkeypatch, tmp_path):
    cfg = {"enabled": True, "services": ["gmail", "calendar"]}
    monkeypatch.setattr(pm, "config", lambda: cfg)
    assert pm._services(cfg) == ["gmail", "calendar"]  # no file: unchanged
    mcp_gui.set_enabled("private", "gmail", True)
    assert pm._services(cfg) == ["gmail"]
