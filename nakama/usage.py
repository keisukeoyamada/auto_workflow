"""Tab usage history: which tab was opened when (owner only), for the self-improvement loop (improve.py).

Kept in the app's workspace (git-ignored), one month per file:
- workspace/usage/YYYY-MM.jsonl  {"at": "2026-12-05T10:03:12", "tab": "tasks", "space": "work"}  (machine-readable)
- workspace/usage/YYYY-MM.md     "- 2026-12-05 10:03 work / tasks"                                (readable in Obsidian etc.)

Only the tab id and the space are recorded: no content, no query strings.
"""
from __future__ import annotations

import json
import re
import threading
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from .config import WORKSPACE_DIR

DIR = WORKSPACE_DIR / "usage"
DEDUPE_SECONDS = 60          # re-opening the same tab within a minute is one visit
_ID = re.compile(r"^[\w-]{1,40}$")
_lock = threading.Lock()
_last: dict[str, Any] = {}


def record(tab: str, space: str = "", now: datetime | None = None) -> bool:
    """Append one visit. Returns False when skipped (bad id or a repeat within DEDUPE_SECONDS)."""
    tab, space = str(tab or "").strip(), str(space or "").strip()
    if not _ID.match(tab) or (space and not _ID.match(space)):
        return False
    now = now or datetime.now()
    with _lock:
        if _last.get("tab") == tab and _last.get("space") == space and (now - _last["at"]).total_seconds() < DEDUPE_SECONDS:
            return False
        _last.update(tab=tab, space=space, at=now)
        DIR.mkdir(parents=True, exist_ok=True)
        stem = now.strftime("%Y-%m")
        with (DIR / f"{stem}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now.isoformat(timespec="seconds"), "tab": tab, "space": space}, ensure_ascii=False) + "\n")
        md = DIR / f"{stem}.md"
        head = "" if md.exists() else f"# タブの利用履歴 {stem}\n\n"
        with md.open("a", encoding="utf-8") as f:
            f.write(f"{head}- {now:%Y-%m-%d %H:%M} {space or '-'} / {tab}\n")
    return True


def visits(since: datetime, until: datetime | None = None) -> list[dict[str, Any]]:
    """All visits in [since, until), oldest first."""
    until = until or datetime.now()
    out: list[dict[str, Any]] = []
    m = datetime(since.year, since.month, 1)
    while m <= until:
        try:
            lines = (DIR / f"{m:%Y-%m}.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                v = json.loads(line)
                at = datetime.fromisoformat(v["at"])
            except (ValueError, KeyError, TypeError):
                continue  # a torn line never breaks the stats
            if since <= at < until:
                out.append(v | {"_at": at})
        m = datetime(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


def first_at() -> datetime | None:
    """When the history starts (the oldest month file's first line), or None when there is none."""
    files = sorted(DIR.glob("*.jsonl")) if DIR.exists() else []
    for f in files:
        try:
            with f.open(encoding="utf-8") as fh:
                return datetime.fromisoformat(json.loads(fh.readline())["at"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def stats(days: int = 3, now: datetime | None = None) -> dict[str, Any]:
    """Counts for the last `days` days: per tab (with space), per hour of day, per weekday, and tab-to-tab moves."""
    now = now or datetime.now()
    rows = visits(now - timedelta(days=days), now)
    tabs = Counter(f"{v.get('space') or '-'}/{v['tab']}" for v in rows)
    hours = Counter(v["_at"].hour for v in rows)
    moves = Counter(f"{a['tab']}→{b['tab']}" for a, b in zip(rows, rows[1:])
                    if a["tab"] != b["tab"] and (b["_at"] - a["_at"]).total_seconds() < 600)
    return {"days": days, "total": len(rows), "from": (now - timedelta(days=days)).isoformat(timespec="minutes"),
            "tabs": tabs.most_common(), "hours": sorted(hours.items()), "moves": moves.most_common(15)}
