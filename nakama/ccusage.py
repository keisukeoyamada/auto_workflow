"""Claude Code used directly (VS Code / desktop / terminal), counted from its own session logs (q124).

Claude Code keeps every conversation in ~/.claude/projects/<project>/<session>.jsonl; each assistant
message carries its model and token usage. Runs that come from this app (the Agent SDK: entrypoint
sdk-py / sdk-ts) are left out: they are already in costs.jsonl. Tokens are exact; money is only shown
when unit prices are written in fleet.yaml (claude_code.prices), because the price list changes and
a guessed price would look like a real number.

The logs are large (hundreds of MB), so each file's per-day totals are cached by mtime and size in
workspace/usage/claude_code_usage.json and only changed files are read again (in a background thread).
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import WORKSPACE_DIR, load_fleet

PROJECTS = Path.home() / ".claude" / "projects"
CACHE = WORKSPACE_DIR / "usage" / "claude_code_usage.json"
DIRECT = ("claude-vscode", "claude-desktop", "cli")      # started by you, not by this app
FIELDS = ("input", "output", "cache_write", "cache_read", "messages")
REFRESH_EVERY = 300                                       # seconds between background rescans
_lock = threading.Lock()
_state: dict[str, Any] = {"running": False, "last": 0.0, "error": ""}


def settings() -> dict[str, Any]:
    raw = dict(getattr(load_fleet(), "claude_code", None) or {})
    prices = {}
    for model, p in (raw.get("prices") or {}).items():
        if isinstance(p, dict):
            prices[str(model)] = {k: float(p.get(k) or 0) for k in ("input", "output", "cache_write", "cache_read")}
    return {"enabled": raw.get("enabled", True) is not False, "prices": prices}


def scan_file(path: Path, tz: ZoneInfo) -> dict[str, dict[str, list[int]]]:
    """{day: {model: [input, output, cache_write, cache_read, messages]}} of the direct-use messages in one log.
    A message is logged once per content block with the same usage: count each message id once."""
    days: dict[str, dict[str, list[int]]] = {}
    seen: set[str] = set()
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"assistant"' not in line or '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") != "assistant" or d.get("entrypoint") not in DIRECT:
                continue
            msg = d.get("message") or {}
            mid, usage = msg.get("id") or d.get("uuid"), msg.get("usage") or {}
            if not usage or mid in seen or msg.get("model") == "<synthetic>":  # local notices, not model calls
                continue
            seen.add(mid)
            try:
                day = datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00")).astimezone(tz).date().isoformat()
            except ValueError:
                continue
            row = days.setdefault(day, {}).setdefault(str(msg.get("model") or "?"), [0, 0, 0, 0, 0])
            row[0] += int(usage.get("input_tokens") or 0)
            row[1] += int(usage.get("output_tokens") or 0)
            row[2] += int(usage.get("cache_creation_input_tokens") or 0)
            row[3] += int(usage.get("cache_read_input_tokens") or 0)
            row[4] += 1
    return days


def _load() -> dict[str, Any]:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"files": {}}


def refresh(projects: Path | None = None) -> dict[str, Any]:
    """Read the logs that changed since last time (all of them the first time: about a minute for 600 MB)."""
    tz = ZoneInfo(load_fleet().timezone)
    root = projects or PROJECTS
    with _lock:
        cache = _load()
        files = cache.setdefault("files", {})
        alive = set()
        for p in root.rglob("*.jsonl") if root.is_dir() else []:
            try:
                st = p.stat()
            except OSError:
                continue
            key = str(p)
            alive.add(key)
            hit = files.get(key)
            if hit and hit.get("mtime") == st.st_mtime_ns and hit.get("size") == st.st_size:
                continue
            try:
                files[key] = {"mtime": st.st_mtime_ns, "size": st.st_size, "days": scan_file(p, tz)}
            except OSError:
                continue
        for gone in set(files) - alive:  # a deleted log keeps its days: the usage did happen
            files[gone]["deleted"] = True
        cache["at"] = datetime.now(tz).isoformat(timespec="seconds")
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        tmp.replace(CACHE)
        return cache


def refresh_async() -> None:
    """Rescan in the background at most every REFRESH_EVERY seconds (the costs page never waits for it)."""
    if _state["running"] or time.time() - _state["last"] < REFRESH_EVERY or not settings()["enabled"]:
        return
    _state["running"] = True

    def run():
        try:
            refresh()
            _state["error"] = ""
        except Exception as exc:  # noqa: BLE001 - shown on the costs page
            _state["error"] = str(exc)
        finally:
            _state["running"], _state["last"] = False, time.time()

    threading.Thread(target=run, daemon=True, name="ccusage").start()


def month_summary(month: str, cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """Tokens per model for one month (YYYY-MM), per day totals, and money where a price is set."""
    s = settings()
    cache = cache if cache is not None else _load()
    by_model: dict[str, list[int]] = {}
    per_day: dict[str, int] = {}
    for f in (cache.get("files") or {}).values():
        for day, models in (f.get("days") or {}).items():
            if not day.startswith(month):
                continue
            for model, row in models.items():
                acc = by_model.setdefault(model, [0, 0, 0, 0, 0])
                for i, v in enumerate(row):
                    acc[i] += v
                per_day[day] = per_day.get(day, 0) + row[0] + row[1] + row[2] + row[3]
    models, total_usd, priced = [], 0.0, True
    for model, row in sorted(by_model.items(), key=lambda kv: -sum(kv[1][:4])):
        p = s["prices"].get(model)
        usd = None
        if p:  # prices are per million tokens
            usd = (row[0] * p["input"] + row[1] * p["output"] + row[2] * p["cache_write"] + row[3] * p["cache_read"]) / 1e6
            total_usd += usd
        else:
            priced = False
        models.append({"model": model, **dict(zip(FIELDS, row)), "usd": None if usd is None else round(usd, 2)})
    return {"enabled": s["enabled"], "at": cache.get("at", ""), "running": _state["running"], "error": _state["error"],
            "models": models, "days": dict(sorted(per_day.items())),
            "usd": round(total_usd, 2) if models and priced else None, "priced_models": sorted(s["prices"])}
