"""Agent runs as a readable flow (思考の流れ), from the per-run trace logs/runs/<date>/<agent>-<HHMMSS>.jsonl.

The runner writes one JSON line per SDK message and flushes it, so a running agent can be followed live.
Blocks are told apart by their keys (the SDK classes are not in the dump):
  {"thinking"} 思考 / {"text"} 文章 / {"name","input"} 道具の呼び出し / {"tool_use_id","content"} 道具の結果.
Tool results and inputs are cut short: this is a preview, the full trace stays in the file.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .config import LOGS_DIR

RUNS = LOGS_DIR / "runs"
_NAME = re.compile(r"^[a-z0-9_-]{1,40}$")
_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}/[a-z0-9_-]{1,40}-\d{6}\.jsonl$")
MAX_EVENTS = 400


def recent(agent: str, limit: int = 10) -> list[dict[str, str]]:
    """The agent's latest runs, newest first: [{file: 'YYYY-MM-DD/name-HHMMSS.jsonl', at: 'YYYY-MM-DD HH:MM'}]."""
    if not _NAME.match(agent or ""):
        raise ValueError("不正なエージェント名です")
    files = sorted(RUNS.glob(f"*/{agent}-*.jsonl"), key=lambda p: (p.parent.name, p.name), reverse=True)[:limit]
    out = []
    for p in files:
        hms = p.stem.rsplit("-", 1)[-1]
        out.append({"file": f"{p.parent.name}/{p.name}", "at": f"{p.parent.name} {hms[:2]}:{hms[2:4]}"})
    return out


def _short(value: Any, n: int) -> str:
    s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    s = s.replace("\r", "")
    return s if len(s) <= n else s[:n] + f"…（あと {len(s) - n:,} 文字）"


def _tool_brief(name: str, args: dict[str, Any]) -> str:
    """The one thing worth seeing about a tool call (a path, a pattern, a command…)."""
    if name in ("Agent", "Task") and args.get("subagent_type"):  # a hand-off: who is asked, and what for
        return _short(f"{args['subagent_type']} に依頼: {args.get('description') or args.get('prompt') or ''}", 200)
    for k in ("file_path", "path", "pattern", "command", "query", "url", "prompt", "description"):
        if args.get(k):
            return _short(str(args[k]), 200)
    return _short(args, 200)


def flow(file: str) -> dict[str, Any]:
    """Events of one run: [{kind: think|text|tool|result|error|done, ...}] plus whether it is still running."""
    if not _FILE.match(file or ""):
        raise ValueError("不正なファイル名です")
    path = RUNS / file
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        raise FileNotFoundError(file) from None
    events: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    done = None
    for line in lines:
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue  # the last line may be half written while the agent runs
        typ = m.get("type")
        if typ == "SystemMessage" and m.get("subtype") == "init":
            d = m.get("data") or {}
            events.append({"kind": "start", "text": f"開始（{d.get('model', '')}・道具: {', '.join(d.get('tools') or [])}）"})
        elif typ in ("AssistantMessage", "UserMessage"):
            content = m.get("content")
            if isinstance(content, str):
                if typ == "UserMessage":
                    continue  # the prompt itself
                content = [{"text": content}]
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if "thinking" in b:
                    if b.get("thinking"):
                        events.append({"kind": "think", "text": _short(b["thinking"], 4000)})
                elif "name" in b and "input" in b:
                    names[str(b.get("id"))] = b["name"]
                    events.append({"kind": "tool", "tool": b["name"], "text": _tool_brief(b["name"], b.get("input") or {})})
                elif "tool_use_id" in b:
                    c = b.get("content")
                    if isinstance(c, list):
                        c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
                    events.append({"kind": "error" if b.get("is_error") else "result", "tool": names.get(str(b["tool_use_id"]), ""),
                                   "text": _short(c or "", 600)})
                elif "text" in b and typ == "AssistantMessage" and b.get("text"):
                    events.append({"kind": "text", "text": _short(b["text"], 4000)})
        elif typ == "ResultMessage":
            done = {"kind": "done", "text": f"完了: {m.get('num_turns', '?')} ターン・${m.get('total_cost_usd') or 0:.3f}・{m.get('subtype', '')}",
                    "error": bool(m.get("is_error"))}
    if done:
        events.append(done)
    more = max(0, len(events) - MAX_EVENTS)
    return {"file": file, "running": done is None, "events": events[-MAX_EVENTS:], "skipped": more}
