"""Direct Claude Code use from its session logs: app runs left out, one count per message, money only with prices."""
import json
from types import SimpleNamespace

from nakama import ccusage


def line(entry, mid, model="claude-opus-5-5", ts="2026-12-07T15:00:00Z", inp=10, out=100, cw=1000, cr=5000):
    return json.dumps({"type": "assistant", "entrypoint": entry, "timestamp": ts,
                       "message": {"id": mid, "model": model, "usage": {"input_tokens": inp, "output_tokens": out,
                                                                         "cache_creation_input_tokens": cw,
                                                                         "cache_read_input_tokens": cr}}})


def test_counts_direct_use_once_per_message_and_prices(tmp_path, monkeypatch):
    proj = tmp_path / "projects" / "c--work"
    (proj / "s1" / "subagents").mkdir(parents=True)
    (proj / "s1.jsonl").write_text("\n".join([
        line("claude-vscode", "m1"), line("claude-vscode", "m1"),           # same message, two content blocks
        line("sdk-py", "m2"),                                               # an app run: already in costs.jsonl
        line("cli", "m3", model="claude-sonnet-5-5", ts="2026-12-08T01:00:00Z"),
        json.dumps({"type": "user", "message": {"content": "hi"}}), "not json"]), encoding="utf-8")
    (proj / "s1" / "subagents" / "a.jsonl").write_text(line("claude-desktop", "m4", ts="2026-11-30T23:00:00Z"), encoding="utf-8")
    fleet = SimpleNamespace(timezone="Asia/Tokyo", claude_code={
        "prices": {"claude-opus-5-5": {"input": 10, "output": 50, "cache_write": 12.5, "cache_read": 1}}})
    monkeypatch.setattr(ccusage, "load_fleet", lambda: fleet)
    monkeypatch.setattr(ccusage, "CACHE", tmp_path / "cache.json")
    cache = ccusage.refresh(tmp_path / "projects")
    dec = ccusage.month_summary("2026-12", cache)
    opus = next(m for m in dec["models"] if m["model"] == "claude-opus-5-5")
    assert (opus["messages"], opus["input"], opus["cache_read"]) == (2, 20, 10000)   # m1 once + the subagent's m4
    assert opus["usd"] == round(2 * (10 * 10 + 100 * 50 + 1000 * 12.5 + 5000 * 1) / 1e6, 2)
    sonnet = next(m for m in dec["models"] if m["model"] == "claude-sonnet-5-5")
    assert sonnet["usd"] is None and dec["usd"] is None                    # no price for sonnet: no total either
    assert "2026-12-01" in dec["days"]                                      # 11/30 23:00 UTC = 12/01 JST
    assert dec["days"]["2026-12-08"] == 2 * (10 + 100 + 1000 + 5000)            # m1 (15:00 UTC = 00:00 JST) + m3
    assert ccusage.month_summary("2026-11", cache)["models"] == []
    # unchanged files are not read again
    monkeypatch.setattr(ccusage, "scan_file", lambda p, tz: (_ for _ in ()).throw(AssertionError("rescanned")))
    ccusage.refresh(tmp_path / "projects")
