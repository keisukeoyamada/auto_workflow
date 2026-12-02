"""Step-by-step procedure (playbook) and handover notes for a routine.

A routine can carry a playbook in config/fleet.yaml (local, not committed):

  playbooks:
    r001:                                   # routine id
      runbook: C:/path/to/runbook.md        # where the steps come from (shown as a link)
      steps:
        - {id: collect, title: ログを取得, kind: auto, script: my-collect}   # script = fleet.yaml scripts: id
        - {id: gate-a, title: 除外の可否を確認, kind: gate, hint: 根拠と件数を見て決める}
        - {id: report, title: 報告, kind: manual}

kind: auto (a registered script runs it) / gate (the owner decides; nothing runs) / manual (done by hand).
Per month the owner ticks each step: workspace/routine/playbook/<routine>/<YYYY-MM>.json.
Handover items (申し送り) live in workspace/routine/playbook/<routine>/handover.json and stay
visible every month until they are closed, so open questions are carried to the next run.
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import WORKSPACE_DIR, load_fleet

PLAYBOOK_DIR = WORKSPACE_DIR / "routine" / "playbook"
KINDS = ("auto", "gate", "manual")
STEP_STATUSES = ("", "done", "skip")
RID_RE = re.compile(r"[\w\-]{1,40}")
MONTH_RE = re.compile(r"\d{4}-\d{2}")


class PlaybookError(ValueError):
    pass


def _dir(rid: str) -> Path:
    if not RID_RE.fullmatch(rid or ""):
        raise PlaybookError("bad routine id")
    return PLAYBOOK_DIR / rid


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)  # never leave a half-written file behind


def spec(rid: str) -> dict[str, Any]:
    """The playbook of one routine from fleet.yaml, with malformed steps dropped ({} when there is none)."""
    raw = (getattr(load_fleet(), "playbooks", None) or {}).get(rid)
    if not isinstance(raw, dict):
        return {}
    steps = []
    for i, s in enumerate(raw.get("steps") or []):
        if not isinstance(s, dict) or not s.get("title"):
            continue
        kind = s.get("kind") if s.get("kind") in KINDS else "manual"
        steps.append({"id": str(s.get("id") or f"s{i + 1}"), "title": str(s["title"]), "kind": kind,
                      "script": str(s.get("script") or ""), "hint": str(s.get("hint") or ""),
                      "command": str(s.get("command") or "")})
    return {"runbook": str(raw.get("runbook") or ""), "steps": steps}


def _month(month: str) -> str:
    month = month or datetime.now().strftime("%Y-%m")
    if not MONTH_RE.fullmatch(month):
        raise PlaybookError("month は YYYY-MM で指定してください")
    return month


def view(rid: str, month: str = "") -> dict[str, Any]:
    """Steps with this month's state, the next step to do, and the handover items."""
    month = _month(month)
    sp = spec(rid)
    state = _read(_dir(rid) / f"{month}.json", {})
    steps = [{**s, **(state.get(s["id"]) or {})} for s in sp.get("steps", [])]
    nxt = next((s["id"] for s in steps if s.get("status") not in ("done", "skip")), "")
    items = _read(_dir(rid) / "handover.json", [])
    # open items always; closed ones only for the month they were closed (so the change is visible)
    shown = [h for h in items if h.get("open") or h.get("closed_month") == month]
    return {"id": rid, "month": month, "runbook": sp.get("runbook", ""), "steps": steps, "next": nxt,
            "done": sum(1 for s in steps if s.get("status") in ("done", "skip")), "total": len(steps),
            "handover": shown}


def set_step(rid: str, month: str, step_id: str, status: str | None, note: str | None = None) -> dict[str, Any]:
    """Tick a step (status None = keep it, e.g. when only the note changes)."""
    month = _month(month)
    if status is not None and status not in STEP_STATUSES:
        raise PlaybookError(f"status は {STEP_STATUSES} のどれか")
    if step_id not in {s["id"] for s in spec(rid).get("steps", [])}:
        raise PlaybookError("この手順はありません（fleet.yaml の playbooks）")
    path = _dir(rid) / f"{month}.json"
    data = _read(path, {})
    row = data.get(step_id) or {}
    if status is not None:
        row["status"] = status
    if note is not None:
        row["note"] = note.strip()[:2000]
    row["ts"] = datetime.now().isoformat(timespec="minutes")
    data[step_id] = row
    _write(path, data)
    return view(rid, month)


def add_handover(rid: str, month: str, text: str) -> dict[str, Any]:
    month, text = _month(month), (text or "").strip()
    if not text:
        raise PlaybookError("申し送りが空です")
    path = _dir(rid) / "handover.json"
    items = _read(path, [])
    items.append({"id": secrets.token_hex(4), "text": text[:2000], "month": month, "open": True,
                  "ts": datetime.now().isoformat(timespec="minutes")})
    _write(path, items)
    return view(rid, month)


def close_handover(rid: str, month: str, item_id: str, reopen: bool = False, result: str = "") -> dict[str, Any]:
    """Close (or reopen) a handover item; `result` records how it was settled."""
    month = _month(month)
    path = _dir(rid) / "handover.json"
    items = _read(path, [])
    hit = next((h for h in items if h.get("id") == item_id), None)
    if hit is None:
        raise PlaybookError("申し送りが見つかりません")
    hit["open"] = bool(reopen)
    if reopen:
        hit.pop("closed_month", None)
    else:
        hit["closed_month"] = month
        if result.strip():
            hit["result"] = result.strip()[:2000]
    _write(path, items)
    return view(rid, month)
