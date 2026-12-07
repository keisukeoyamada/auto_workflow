"""定例ごとの準備と後処理: one row per meeting date with its prep / day / follow-up steps and what is left.

Steps come from fleet.yaml `deck_prep[].steps` (falls back to the old `checklist` as prep steps):

  steps:
    - {text: "資料を作成", phase: prep, at: -3, auto: folder}   # auto: folder = done when the date folder exists
    - {text: "WBS を貼り替える", phase: prep, at: -3}      # at = days from the meeting (for "overdue")
    - {text: "会議室を確認して共有", phase: day, at: 0}
    - {text: "議事メモをレビュー依頼", phase: post, at: 0}
    - {text: "議事メモを展開", phase: post, at: 3}

A meeting date is a YYYYMMDD folder in the meeting's `dir` (so irregular dates count) plus this week's target.
Per date the owner ticks steps, or marks the whole meeting 担当外 (someone else's turn): greyed out, not counted.
State: workspace/deckprep/steps.json  {meeting id: {YYYY-MM-DD: {"done": [i, ...], "off": bool}}}
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ..config import WORKSPACE_DIR
from . import deckprep

STATE = WORKSPACE_DIR / "deckprep" / "steps.json"
PHASES = {"prep": "準備", "day": "当日", "post": "後処理"}
PAST_DAYS = 35           # meetings shown back to this many days
NOTICE_DAYS = 14         # follow-ups still open on a meeting up to this many days ago go to the escalation feed
_lock = threading.Lock()


def steps(s: dict[str, Any]) -> list[dict[str, Any]]:
    """The meeting's steps (text, phase, at). Old configs: the checklist becomes the prep steps."""
    raw = s.get("steps")
    if not raw:
        return [{"text": str(t), "phase": "prep", "at": None, "auto": ""} for t in s.get("checklist") or deckprep.DEFAULT_CHECKLIST]
    out = []
    for x in raw:
        x = x if isinstance(x, dict) else {"text": str(x)}
        phase = str(x.get("phase") or "prep")
        at = x.get("at")
        out.append({"text": str(x.get("text") or ""), "phase": phase if phase in PHASES else "prep",
                    "auto": str(x.get("auto") or ""),   # "folder": done once that date's folder exists
                    "at": int(at) if isinstance(at, (int, float)) or str(at).lstrip("+-").isdigit() else None})
    return out


def _load() -> dict[str, Any]:
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _save(d: dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(10):  # Windows: a reader (the server, antivirus) can hold the file for a moment
        try:
            tmp.replace(STATE)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.2)


def meeting_dates(s: dict[str, Any], today: date) -> list[date]:
    """Dated folders from PAST_DAYS ago on, plus this cycle's target (newest first)."""
    found: set[date] = set()
    base = Path(os.path.expanduser(str(s.get("dir") or "")))
    try:
        for p in base.iterdir() if base.is_dir() else []:
            if p.is_dir() and deckprep.DATE_DIR.match(p.name):
                try:
                    d = date(int(p.name[:4]), int(p.name[4:6]), int(p.name[6:]))
                except ValueError:
                    continue
                if today - timedelta(days=PAST_DAYS) <= d <= today + timedelta(days=31):
                    found.add(d)
    except OSError:
        pass
    try:
        found.add(deckprep.target_date(s, today))
    except Exception:  # noqa: BLE001 - a monthly meeting without a rule still lists its folders
        pass
    return sorted(found, reverse=True)


def _row(s: dict[str, Any], d: date, today: date, st: dict[str, Any]) -> dict[str, Any]:
    sid = str(s.get("id") or "default")
    rec = (st.get(sid) or {}).get(d.isoformat()) or {}
    done, off = set(rec.get("done") or []), bool(rec.get("off"))
    folder = Path(os.path.expanduser(str(s.get("dir") or ""))) / d.strftime("%Y%m%d")
    items = []
    for i, x in enumerate(steps(s)):
        if x["auto"] == "folder" and folder.is_dir():
            done.add(i)
        due = (d + timedelta(days=x["at"])) if x["at"] is not None else None
        items.append({**x, "i": i, "done": i in done, "due": due.isoformat() if due else "",
                      "late": bool(due and due < today and i not in done and not off)})
    left = {p: sum(1 for x in items if x["phase"] == p and not x["done"]) for p in PHASES}
    total = {p: sum(1 for x in items if x["phase"] == p) for p in PHASES}
    return {"id": sid, "name": str(s.get("name") or "定例"), "date": d.isoformat(),
            "label": f"{d.month}/{d.day}（{deckprep.WD[d.weekday()]}）", "past": d < today, "today": d == today,
            "off": off, "steps": items, "left": left, "total": total,
            "remaining": 0 if off else sum(left.values()), "late": sum(1 for x in items if x["late"])}


def board(today: date | None = None) -> dict[str, Any]:
    today = today or deckprep._today()
    st = _load()
    rows = [_row(s, d, today, st) for s in deckprep.specs() for d in meeting_dates(s, today)]
    rows.sort(key=lambda r: r["date"], reverse=True)
    return {"today": today.isoformat(), "phases": PHASES, "rows": rows}


def _spec(sid: str) -> dict[str, Any]:
    return deckprep.spec(sid)


def _date(day: str) -> str:
    return date.fromisoformat(str(day)[:10]).isoformat()   # ValueError on a bad date (400)


def check(sid: str, day: str, index: int, done: bool) -> dict[str, Any]:
    s, day = _spec(sid), _date(day)
    if not 0 <= int(index) < len(steps(s)):
        raise ValueError("その手順はありません")
    with _lock:
        d = _load()
        rec = d.setdefault(sid, {}).setdefault(day, {})
        marks = set(rec.get("done") or [])
        (marks.add if done else marks.discard)(int(index))
        rec["done"] = sorted(marks)
        _save(d)
    return {"ok": True}


def set_off(sid: str, day: str, off: bool) -> dict[str, Any]:
    """担当外: this date is someone else's turn. Greyed out and left out of every count."""
    _spec(sid)
    day = _date(day)
    with _lock:
        d = _load()
        d.setdefault(sid, {}).setdefault(day, {})["off"] = bool(off)
        _save(d)
    return {"ok": True}


def open_followups(today: date | None = None) -> list[dict[str, Any]]:
    """Past meetings (up to NOTICE_DAYS ago, not 担当外) with steps still open: for the escalation feed."""
    today = today or deckprep._today()
    out = []
    for r in board(today)["rows"]:
        if r["off"] or not r["past"] or r["remaining"] == 0 or r["date"] < (today - timedelta(days=NOTICE_DAYS)).isoformat():
            continue
        out.append({"id": r["id"], "name": r["name"], "date": r["date"], "label": r["label"], "remaining": r["remaining"],
                    "late": r["late"], "next": next((x["text"] for x in r["steps"] if not x["done"]), "")})
    return out
