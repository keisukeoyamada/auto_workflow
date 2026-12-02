"""エージェント一覧 / 質問 / お店リスト / モデル選択 (offline)."""
import json
from pathlib import Path

import pytest

from nakama import agentdesk, askai, config, shops, ui

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def repo(monkeypatch, tmp_path):
    """Read this checkout's config / agents whatever NAKAMA_HOME says; reports and the like go to a temp dir."""
    for mod, name, value in ((config, "CONFIG_DIR", REPO / "config"), (config, "AGENTS_DIR", REPO / "agents"),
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


def test_model_choice_is_saved_on_the_thread_and_followups_keep_it(box):
    opus = "claude-opus-5-5"
    t = askai.ask("personal", "比べて", model=opus)
    assert askai.get(t["id"])["model"] == opus and box[-1][1] == {"model": opus}
    askai.ask("personal", "もっと", t["id"])                       # 深掘り: same model by default
    assert box[-1][1] == {"model": opus} and askai.get(t["id"])["model"] == opus
    assert askai.listing("personal")["recent"][0]["model"] == opus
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
    paths = ("/api/agents", "/api/agents/detail", "/api/agents/ask", "/api/shops", "/api/shops/add", "/api/shops/delete")
    for tab, prefixes in ui.GUEST_TAB_APIS.items():
        assert not any(p.startswith(x) for p in paths for x in prefixes), tab
    assert "agents" not in ui.GUEST_TAB_APIS and "shops" not in ui.GUEST_TAB_APIS


def test_page_has_the_agents_tab_and_model_select():
    html = (REPO / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id: "agents"' in html and "renderAgents" in html and "ASK_MODELS" in html and 'askModelSelect("ask-model")' in html
