"""エージェント一覧 / 質問 / お店リスト / モデル選択 (offline)."""
import json
from pathlib import Path

import pytest

from nakama import agentdesk, askai, config, shops, ui

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def repo(monkeypatch, tmp_path):
    """Read this checkout's config / agents whatever NAKAMA_HOME says; reports and the like go to a temp dir."""
    cfg = tmp_path / "config"  # the committed example only: this machine's fleet.yaml may differ (gurume in Work, ...)
    cfg.mkdir()
    for f in (REPO / "config").glob("*.example.*"):
        (cfg / f.name).write_bytes(f.read_bytes())
    for mod, name, value in ((config, "CONFIG_DIR", cfg), (config, "AGENTS_DIR", REPO / "agents"),
                             (agentdesk, "AGENTS_DIR", REPO / "agents"), (agentdesk, "KNOWLEDGE_DIR", REPO / "knowledge"),
                             (agentdesk, "WORKSPACE_DIR", tmp_path / "ws")):
        monkeypatch.setattr(mod, name, value)
    monkeypatch.setattr(agentdesk, "last_success", lambda name: None)


@pytest.fixture()
def box(monkeypatch, tmp_path):
    monkeypatch.setattr(askai, "DIR", tmp_path / "askai")
    monkeypatch.setattr(shops, "DIR", tmp_path / "shops")
    seen = []

    def fake(space, turns, tid="", **kw):
        seen.append((space, kw))
        return "回答", 0.0

    monkeypatch.setattr(askai, "answer", fake)
    monkeypatch.setattr(askai.threading, "Thread", lambda target, args, daemon: type("N", (), {"start": lambda s: target(*args)})())
    return seen


def test_every_fleet_agent_is_listed_with_a_face_icon():
    from nakama.config import load_fleet
    rows = agentdesk.listing()["agents"]
    assert [r["name"] for r in rows] == list(load_fleet().agents)
    g = next(r for r in rows if r["name"] == "gurume")
    assert g["space"] == "personal" and g["role"] and g["icon"].startswith("<svg") and "<circle" in g["icon"]
    assert all(r["icon"].startswith("<svg") and "script" not in r["icon"] for r in rows)
    assert len({r["icon"] for r in rows}) == len(rows)          # each agent has its own face


def test_detail_shows_role_schedule_and_instructions_read_only():
    d = agentdesk.detail("furiwake")
    assert d["schedule_ja"] and "平日" in d["schedule_ja"][0] and d["instructions"].startswith("# Furiwake")
    assert agentdesk.detail("gurume")["shops"] is True
    with pytest.raises(agentdesk.AgentError):
        agentdesk.detail("nobody")


def test_question_to_an_agent_uses_its_context_and_keeps_the_default_model(box):
    t = askai.get(agentdesk.ask("gurume", "4 人で歓送迎会、渋谷周辺")["id"])
    assert t["agent"] == "gurume" and t["model"] == askai.MODEL and t["status"] == "done"
    assert box[-1] == ("personal", {"agent": "gurume"})           # default model: nothing extra is passed
    with pytest.raises(agentdesk.AgentError):
        agentdesk.ask("furiwake", "続き", t["id"])                 # another agent's thread
    with pytest.raises(agentdesk.AgentError):
        agentdesk.ask("nobody", "?")


def test_gurume_context_has_the_shop_list_and_no_tools(box, monkeypatch):
    shops.add({"name": "テスト亭（架空）", "area": "渋谷", "note": "個室"})
    system = agentdesk.system_for("gurume")
    assert "テスト亭（架空）" in system and "読み取り専用" in system
    assert "テスト亭" not in agentdesk.system_for("furiwake")      # only Gurume sees the list


def test_research_is_the_only_web_agent_and_only_allow_listed_agents_may_call_it():
    from nakama.config import load_fleet
    agents = load_fleet().agents
    assert [n for n, a in agents.items() if a.web] == ["research"]       # gurume holds no web tools itself
    ws = agents["research"]
    assert ws.schedule == [] and ws.writes == [] and ws.environment == "private" and ws.max_turns <= 6
    assert agentdesk.callable_agents("gurume") == ["research"]
    assert agentdesk.may_call("gurume", "research")
    callers = {n for n in agents if agentdesk.may_call(n, "research")}
    assert callers == {"gurume", "kabu", "kakei", "gakusha"}                          # all private; work agents never search
    assert all(agents[n].environment == "private" and agents[n].writes == [] for n in callers)
    assert agentdesk.callable_agents("research") == []


def test_research_is_listed_read_only_and_asked_alone(box):
    row = next(r for r in agentdesk.listing()["agents"] if r["name"] == "research")
    assert row["space"] == "personal" and row["icon"].startswith("<svg")
    d = agentdesk.detail("research")
    assert "出典" in d["instructions"] and d["shops"] is False and d["can_call"] == []
    t = askai.get(agentdesk.ask("research", "渋谷 イタリアン 個室")["id"])
    assert t["agent"] == "research" and box[-1] == ("personal", {"agent": "research"})
    assert "テスト亭" not in agentdesk.system_for("research")            # no shop list for the search agent


def test_research_cannot_write_files():
    from nakama import guard
    from nakama.config import load_fleet
    spec = load_fleet().agents["research"]
    assert guard.check_tool_call(spec, "Write", {"file_path": "workspace/x.md"})
    assert guard.check_tool_call(spec, "Edit", {"file_path": "knowledge/rulebook.md"})


def test_gurume_prompt_hands_searches_over_and_admits_failure():
    system = agentdesk.system_for("gurume")
    assert "research" in system and "検索できなかった" in system
    assert "Agent ツール" in system


def test_gurume_prompt_reinterprets_and_caps_searches():
    system = agentdesk.system_for("gurume")
    assert f"最大 {askai.MAX_HANDOFFS} 回" in system and "信頼できない" in system and "突き合わせ" in system


def test_handoff_guard_denies_after_the_limit():
    import asyncio
    guard = askai.handoff_guard(2, allowed=("research",))
    call = lambda tool, **kw: asyncio.run(guard({"tool_name": tool, "tool_input": {"subagent_type": "research"}, **kw}, None, None))  # noqa: E731
    assert call("Agent") == {} and call("Task") == {}
    assert call("WebSearch", agent_id="a1") == {}                    # the called agent searches; not counted
    denied = call("Agent")
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "検索できなかった" in denied["hookSpecificOutput"]["permissionDecisionReason"]


def test_trace_shows_who_is_asked():
    from nakama import traces
    assert traces._tool_brief("Agent", {"subagent_type": "research", "description": "渋谷 新店"}) == "research に依頼: 渋谷 新店"


def test_model_choice_is_saved_on_the_thread_and_followups_keep_it(box):
    other = "claude-sonnet-5-5"  # the non-default model (Opus is the default)
    t = askai.ask("personal", "比べて", model=other)
    assert askai.get(t["id"])["model"] == other and box[-1][1] == {"model": other}
    askai.ask("personal", "もっと", t["id"])                       # 深掘り: same model by default
    assert box[-1][1] == {"model": other} and askai.get(t["id"])["model"] == other
    assert askai.listing("personal")["recent"][0]["model"] == other
    d = askai.ask("personal", "既定")
    assert askai.get(d["id"])["model"] == askai.MODEL and box[-1][1] == {}
    with pytest.raises(askai.AskError):
        askai.ask("personal", "x", model="gpt-x")


def test_shops_edit_and_backup_before_each_change(box):
    a = shops.add({"name": "サンプル食堂（架空）", "area": "渋谷"})
    assert shops.backups() == []                                   # nothing to back up for the first write
    shops.update(a["id"], {"name": "サンプル食堂（架空）", "area": "新宿"})
    assert len(shops.backups()) == 1
    old = json.loads((shops.DIR / "backup" / shops.backups()[0]).read_text(encoding="utf-8"))
    assert old["shops"][0]["area"] == "渋谷"                       # the version before the edit
    assert shops.load()[0]["area"] == "新宿"                       # and it survives a reload
    shops.delete(a["id"])
    assert shops.load() == [] and len(shops.backups()) == 2
    with pytest.raises(shops.ShopError):
        shops.add({"name": " "})


def test_sample_file_is_fictional_and_loadable():
    data = json.loads((REPO / "samples" / "shops.sample.json").read_text(encoding="utf-8"))
    assert data["shops"] and all("架空" in s["name"] for s in data["shops"])


def test_no_guest_tab_reaches_agents_or_shops():
    """The guest login gets only the API prefixes of its tabs (server-side guard): none covers agents / shops."""
    paths = ("/api/agents", "/api/agents/detail", "/api/agents/ask", "/api/agents/enable", "/api/agents/note", "/api/shops", "/api/shops/add", "/api/shops/delete")
    for tab, prefixes in ui.GUEST_TAB_APIS.items():
        assert not any(p.startswith(x) for p in paths for x in prefixes), tab
    assert "agents" not in ui.GUEST_TAB_APIS and "shops" not in ui.GUEST_TAB_APIS


def test_page_has_the_agents_tab_and_model_select():
    html = (REPO / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id: "agents"' in html and "renderAgents" in html and "ASK_MODELS" in html and 'askModelSelect("ask-model")' in html


def test_research_methods_and_local_tuning_reach_the_called_agent(tmp_path, monkeypatch):
    base = tmp_path / "agents"
    (base / "_shared").mkdir(parents=True)
    (base / "research" / "methods").mkdir(parents=True)
    (base / "research" / "AGENT.md").write_text("# Research\n\n## 役割\n調べる")
    (base / "research" / "methods" / "README.md").write_text("how to write methods")
    (base / "research" / "methods" / "shops.md").write_text("公式サイトを先に見る")
    (base / "research" / "LOCAL.md").write_text("食べログより地図の口コミを優先")
    monkeypatch.setattr(agentdesk, "AGENTS_DIR", base)
    monkeypatch.setattr(agentdesk, "_spec", lambda name: None)
    prompt = agentdesk.subagent_prompt("research")
    assert "公式サイトを先に見る" in prompt and "地図の口コミを優先" in prompt   # git methods + per-machine tuning
    assert "how to write methods" not in prompt                                # the README is for people only


def test_old_websearch_name_in_fleet_yaml_still_loads(tmp_path):
    from nakama.config import load_fleet
    f = tmp_path / "fleet.yaml"
    f.write_text("agents:\n  gurume: {model: m, can_call: [websearch]}\n  websearch: {model: m, web: true}\n")
    agents = load_fleet(f).agents
    assert "research" in agents and "websearch" not in agents and agents["gurume"].can_call == ["research"]


# ---------- LOCAL.md from the app: casual notes appended, or handed to Coordinator ----------

@pytest.fixture()
def local_box(tmp_path, monkeypatch):
    from nakama import ui
    agents = tmp_path / "agents"
    for n in ("research", "coordinator"):
        (agents / n).mkdir(parents=True)
        (agents / n / "AGENT.md").write_text(f"# {n}")
    fleet = tmp_path / "fleet.yaml"
    fleet.write_text("agents:\n  research: {model: m, web: true}\n"
                     "  coordinator: {model: m, writes: [agents/research/LOCAL.md, workspace/requests]}\n")
    from nakama import config
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr(agentdesk, "AGENTS_DIR", agents)
    monkeypatch.setattr(ui, "AGENTS_DIR", agents)
    monkeypatch.setattr(ui, "ROOT", tmp_path)
    monkeypatch.setattr(ui, "WORKSPACE_DIR", tmp_path / "workspace")
    monkeypatch.setattr(ui, "SETTINGS_BACKUP_DIR", tmp_path / "backup")
    load = config.load_fleet
    for mod in (agentdesk, ui):
        monkeypatch.setattr(mod, "load_fleet", lambda path=None: load(path or fleet))
    import nakama.guard as guard
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    return ui, agents


def test_note_is_appended_under_its_section(local_box):
    ui, agents = local_box
    local = agents / "research" / "LOCAL.md"
    assert "agents/research/LOCAL.md" in {i["path"] for i in ui.settings_files()}   # listed before it exists
    ui.agent_note({"name": "research", "text": "公式サイトを優先", "via": "append"})
    local.write_text(local.read_text() + "\n## 別の見出し\nそのまま\n")
    ui.agent_note({"name": "research", "text": "  口コミは\n参考程度 ", "via": "append"})
    body = local.read_text()
    assert body.count("## ひとこと指示") == 1 and body.index("口コミは 参考程度") < body.index("## 別の見出し")
    assert body.splitlines()[1].startswith("- 公式サイトを優先（")
    assert list((ui.SETTINGS_BACKUP_DIR).glob("*.bak"))                             # the old version was kept


def test_note_via_coordinator_becomes_a_request(local_box):
    ui, _ = local_box
    r = ui.agent_note({"name": "research", "text": "比較表で返して", "via": "coordinator"})
    req = (ui.ROOT / r["path"]).read_text()
    assert "status: open" in req and "比較表で返して" in req and "agents/research/LOCAL.md" in req


@pytest.mark.parametrize("body", [{"name": "research", "text": "", "via": "append"},
                                  {"name": "research", "text": "x" * 1001, "via": "append"},
                                  {"name": "research", "text": "x", "via": "elsewhere"},
                                  {"name": "coordinator", "text": "x", "via": "coordinator"}])   # not in its writes
def test_note_is_refused(local_box, body):
    ui, _ = local_box
    with pytest.raises(ValueError):
        ui.agent_note(body)


def test_money_agents_keep_personal_numbers_out_of_searches():
    for name in ("kabu", "kakei"):
        system = agentdesk.system_for(name)
        assert "`research`" in system and "住所・予定・個人名は含めない" in system
        assert "個人の数字は入れない" in system or "資産・家族の情報は入れない" in system
        assert "LOCAL.md の変更案" in system                               # read-only: updates are proposals


def test_caller_never_searches_and_calls_only_allow_listed_agents():
    import asyncio
    guard = askai.handoff_guard(2, allowed=("research",))
    run = lambda d: asyncio.run(guard(d, None, None))  # noqa: E731
    deny = lambda r: r.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"  # noqa: E731
    assert deny(run({"tool_name": "WebSearch", "tool_input": {"query": "x"}}))          # the caller itself: no agent_id
    assert deny(run({"tool_name": "WebFetch", "tool_input": {"url": "https://x"}}))
    assert not deny(run({"tool_name": "WebFetch", "tool_input": {}, "agent_id": "a1", "agent_type": "research"}))
    assert deny(run({"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}}))  # no detour


def test_handoff_session_offers_web_tools_for_the_called_agent(monkeypatch):
    """Regression: a sub-agent only gets tools the session has ("would be spawned with zero tools")."""
    import sys
    import types
    seen = {}

    class Opts:
        def __init__(self, **kw):
            seen.update(kw)

    async def fake_query(prompt, options):
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock  # noqa: F401
        if False:
            yield None
    monkeypatch.setattr("claude_agent_sdk.ClaudeAgentOptions", Opts)
    monkeypatch.setattr("claude_agent_sdk.query", fake_query)
    monkeypatch.setattr(askai, "_open_trace", lambda agent: None)
    monkeypatch.setattr("nakama.runner.resolve_auth", lambda fleet: None)
    import pytest as _pt
    with _pt.raises(RuntimeError):   # the fake answers nothing
        askai._call_claude("personal", [{"role": "user", "text": "東京駅 忘年会"}], agent="gurume")
    from nakama.runner import WEB_TOOLS
    assert set(WEB_TOOLS) <= set(seen["tools"]) and "Agent" in seen["tools"]
    assert set(seen["agents"]) == {"research"} and seen["hooks"]


# ---------- greyed agents and turning them on from the screen ----------

FLEET = """space: [personal]   # NAS
agents:
  gurume:
    enabled: true          # shop advice
    model: m
    can_call: [research]
  research:
    enabled: false   # off for now
    model: m
    web: true

  # Optional per-agent keys:
  #   web: true
credit:
  enabled: true
"""
EXAMPLE = """agents:
    kabu:                # stock research
        model: claude-sonnet-5-5
        environment: private
        can_call: [research]
    tensaku:
        enabled: false
        model: m
"""


def test_enable_flips_only_that_line_and_keeps_comments():
    out = agentdesk.fleet_with_enabled(FLEET, "research", True)
    assert "    enabled: true   # off for now" in out and out.count("\n") == FLEET.count("\n")
    assert "# Optional per-agent keys:" in out and "credit:\n  enabled: true" in out
    off = agentdesk.fleet_with_enabled(FLEET, "gurume", False)
    assert "    enabled: false          # shop advice" in off and "research:\n    enabled: false" in off


def test_enable_copies_a_missing_agent_from_the_example_reindented():
    import yaml
    out = agentdesk.fleet_with_enabled(FLEET, "kabu", True, EXAMPLE)
    data = yaml.safe_load(out)
    assert data["agents"]["kabu"] == {"enabled": True, "model": "claude-sonnet-5-5", "environment": "private", "can_call": ["research"]}
    assert "  kabu:                # stock research" in out and data["credit"] == {"enabled": True}
    t = yaml.safe_load(agentdesk.fleet_with_enabled(FLEET, "tensaku", True, EXAMPLE))["agents"]["tensaku"]
    assert t["enabled"] is True                                         # the example's own enabled: false is flipped
    assert agentdesk.fleet_with_enabled(FLEET, "kabu", False, EXAMPLE) == FLEET   # not there = already off
    with pytest.raises(ValueError):
        agentdesk.fleet_with_enabled(FLEET, "nobody", True, EXAMPLE)
    with pytest.raises(ValueError):                                      # one-line style: edit by hand
        agentdesk.fleet_with_enabled("agents:\n  gurume: {model: m}\n", "gurume", False)


def test_listing_greys_agents_this_machine_does_not_run_and_shows_relations(tmp_path, monkeypatch):
    from nakama import config
    agents = tmp_path / "agents"
    for n in ("gurume", "research", "kabu", "coordinator"):
        (agents / n).mkdir(parents=True)
        (agents / n / "AGENT.md").write_text(f"# {n}\n\n## 役割\n{n} の係")
    fleet = tmp_path / "fleet.yaml"
    fleet.write_text("agents:\n  gurume: {model: m, environment: private, can_call: [research]}\n"
                     "  research: {model: m, environment: private, web: true}\n"
                     "  coordinator: {model: m, writes: [agents/gurume/LOCAL.md]}\n")
    ex = tmp_path / "fleet.example.yaml"
    ex.write_text("agents:\n  kabu: {model: m, environment: private, can_call: [research]}\n")
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr(agentdesk, "AGENTS_DIR", agents)
    monkeypatch.setattr(agentdesk, "EXAMPLE_FLEET", ex)
    load = config.load_fleet
    monkeypatch.setattr(agentdesk, "load_fleet", lambda path=None: load(path or fleet))
    import nakama.guard as guard
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    rows = {r["name"]: r for r in agentdesk.listing()["agents"]}
    assert rows["kabu"]["in_fleet"] is False and rows["kabu"]["enabled"] is False and rows["kabu"]["space"] == "personal"
    assert rows["gurume"]["in_fleet"] is True
    rel = agentdesk.listing()["relations"]
    assert {"from": "gurume", "to": "research", "kind": "call"} in rel
    assert {"from": "coordinator", "to": "gurume", "kind": "tune"} in rel
    d = agentdesk.detail("kabu")
    assert d["in_fleet"] is False and d["can_call"] == ["research"] and d["role"] == "kabu の係"
    assert agentdesk.detail("research")["called_by"] == ["gurume"]
    with pytest.raises(agentdesk.AgentError):
        agentdesk.ask("kabu", "x")                                        # not set up: no questions yet


def test_turning_on_an_agent_whose_space_is_not_served_moves_it_here():
    """asa (a Work agent) turned on from Personal on a Personal-only NAS: it must run as a Personal agent, without the
    Work brief schedule (regression: it stayed greyed and would have run the Work brief every weekday)."""
    import yaml
    text = "agents:\n  asa:\n    enabled: false\n    model: m\n    schedule: [\"30 8 * * mon-fri\"]   # work brief\n"
    out = agentdesk.fleet_with_enabled(text, "asa", True, move_to="private")
    a = yaml.safe_load(out)["agents"]["asa"]
    assert a == {"enabled": True, "model": "m", "schedule": [], "environment": "private"}
    assert "taken off" in out                                         # the reason is left as a comment
    same = agentdesk.fleet_with_enabled(text, "asa", True)               # its space is served: nothing moves
    assert yaml.safe_load(same)["agents"]["asa"]["schedule"] == ["30 8 * * mon-fri"]
