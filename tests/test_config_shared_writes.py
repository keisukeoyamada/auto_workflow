"""shared_writes: every agent may also write there, except the ones that read the web or can call one."""
from nakama.config import CONFIG_DIR, load_fleet


def test_shared_writes_reach_every_agent_but_web_ones():
    fleet = load_fleet(CONFIG_DIR / "fleet.example.yaml")
    for name, a in fleet.agents.items():
        if a.web or any(fleet.agents[c].web for c in a.can_call):
            assert "workspace/shared" not in a.writes, name        # a web page could carry instructions
        else:
            assert {"workspace/shared", "workspace/memos", "knowledge"} <= set(a.writes), name
    assert len(fleet.agents["kikitori"].writes) == len(set(fleet.agents["kikitori"].writes))  # no duplicates
