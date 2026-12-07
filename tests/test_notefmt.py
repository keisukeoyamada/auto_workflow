"""備考の整形 (offline: temp ticket folder, fake Claude)."""
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from nakama.work import notefmt

NOW = datetime(2026, 12, 7, 10, 0)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    base = tmp_path / "pipe"
    (base / "planner_state" / "planner_state_pm").mkdir(parents=True)
    (base / "planner_state" / "planner_details").mkdir(parents=True)
    (base / "make_tickets").mkdir()
    state = [{"id": "A1", "title": "検証エラー修正 🟠12/2夕会で起票", "percentComplete": 50},
             {"id": "B2", "title": "済んだ件", "percentComplete": 100},
             {"id": "C3", "title": "整形済みの件", "percentComplete": 0}]
    (base / "planner_state" / "planner_state_pm" / "planner_state_2026-12-06.json").write_text(
        "﻿" + json.dumps(state, ensure_ascii=False), encoding="utf-8")
    details = [{"id": "A1", "title": state[0]["title"], "description": "【2026/12/02 夕会で起票】数値列の指定でエラー"},
               {"id": "B2", "title": "済んだ件", "description": "x"},
               {"id": "C3", "title": "整形済みの件", "description": f"2026/11/01　済み　夕会\n\n{notefmt.SEPARATOR}\n元"}]
    (base / "planner_state" / "planner_details" / "planner_details_2026-12-07.json").write_text(
        json.dumps(details, ensure_ascii=False), encoding="utf-8")
    fleet = SimpleNamespace(ticketing={"base": str(base), "layout": {"tickets": "make_tickets"}})
    monkeypatch.setattr(notefmt, "load_fleet", lambda: fleet)
    monkeypatch.setattr(notefmt, "FILE", tmp_path / "notefmt.json")
    monkeypatch.setattr("nakama.state.record_cost", lambda *a, **k: None)
    return SimpleNamespace(base=base, fleet=fleet)


async def _ask(prompt):
    assert "A1" in prompt and "B2" not in prompt and "C3" not in prompt   # open + not yet formatted only
    return json.dumps({"cards": [{"id": "A1", "lines": ["2026/12/02　数値列の指定でエラー、修正して再検証　夕会"]}]},
                      ensure_ascii=False), 0.01


def test_propose_edit_and_send(env):
    s = notefmt.propose(ask=_ask, now=NOW)
    assert [c["id"] for c in s["cards"]] == ["A1"] and s["skipped"] == 1 and s["cards"][0]["ok"]
    with pytest.raises(notefmt.NoteFmtError, match="PA 側"):          # not until the PA flow knows rewrite_notes
        notefmt.send(NOW)
    env.fleet.ticketing["rewrite_notes"] = True
    c = notefmt.edit("A1", ["2026/12/02　数値列の指定でエラー　夕会", "2026/12/04　修正版で再検証　山田"], True)
    assert c["ok"] and c["pick"]
    r = notefmt.send(NOW)
    out = json.loads((env.base / "make_tickets" / r["file"]).read_text(encoding="utf-8"))
    assert out["tasks"] == [] and out["close_candidates"] == []
    desc = out["rewrite_notes"][0]["description"]
    assert desc.startswith("2026/12/02　数値列の指定でエラー　夕会\n2026/12/04　修正版で再検証　山田\n\n" + notefmt.SEPARATOR)
    assert desc.endswith("【2026/12/02 夕会で起票】数値列の指定でエラー")      # the original stays under the line
    with pytest.raises(notefmt.NoteFmtError, match="送信済み"):        # never twice
        notefmt.send(NOW)


def test_bad_format_is_refused(env):
    notefmt.propose(ask=_ask, now=NOW)
    env.fleet.ticketing["rewrite_notes"] = True
    c = notefmt.edit("A1", ["12/2 エラー 夕会"], True)
    assert not c["ok"]
    with pytest.raises(notefmt.NoteFmtError, match="書式"):
        notefmt.send(NOW)


def test_no_details_export_yet(env):
    for f in (env.base / "planner_state" / "planner_details").glob("*.json"):
        f.unlink()
    with pytest.raises(notefmt.NoteFmtError, match="planner_details"):
        notefmt.propose(ask=_ask, now=NOW)
    assert "planner_details" in notefmt.summary()["error"]
