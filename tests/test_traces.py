"""思考の流れ: a run trace (one JSON line per SDK message) as readable events."""
import json

import pytest

from nakama import traces


def test_flow_from_a_trace(tmp_path, monkeypatch):
    monkeypatch.setattr(traces, "RUNS", tmp_path)
    d = tmp_path / "2026-12-04"
    d.mkdir()
    lines = [
        {"type": "SystemMessage", "subtype": "init", "data": {"model": "m", "tools": ["Read"]}},
        {"type": "UserMessage", "content": "プロンプト本文"},
        {"type": "AssistantMessage", "content": [{"thinking": "まずルールを読む", "signature": "x"}]},
        {"type": "AssistantMessage", "content": [{"id": "t1", "name": "Read", "input": {"file_path": "knowledge/rules.md"}}]},
        {"type": "UserMessage", "content": [{"tool_use_id": "t1", "content": "x" * 900, "is_error": None}]},
        {"type": "AssistantMessage", "content": [{"text": "終わりました"}]},
    ]
    f = d / "kintai-161840.jsonl"
    f.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + '\n{"type": "Assis', encoding="utf-8")  # half line
    r = traces.flow("2026-12-04/kintai-161840.jsonl")
    assert [e["kind"] for e in r["events"]] == ["start", "think", "tool", "result", "text"] and r["running"]
    assert r["events"][2]["text"] == "knowledge/rules.md" and r["events"][3]["tool"] == "Read" and "あと 300 文字" in r["events"][3]["text"]
    with f.open("a", encoding="utf-8") as fh:
        fh.write('\n{"type": "ResultMessage", "num_turns": 3, "total_cost_usd": 0.1, "subtype": "success", "is_error": false}\n')
    r = traces.flow("2026-12-04/kintai-161840.jsonl")
    assert r["events"][-1]["kind"] == "done" and not r["running"]
    assert traces.recent("kintai") == [{"file": "2026-12-04/kintai-161840.jsonl", "at": "2026-12-04 16:18"}]
    with pytest.raises(ValueError):
        traces.flow("../../etc/passwd")
