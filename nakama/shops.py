"""お店リスト: the owner's own shop list, read by the Gurume agent and edited on screen (owner only).

- One JSON file, workspace/shops/shops.json (git-ignored). The repository only carries samples/shops.sample.json.
- Every change first copies the current file to workspace/shops/backup/ (same idea as versioning.py).
"""
from __future__ import annotations

import json
import secrets
import shutil
import threading
from datetime import datetime
from typing import Any

from .config import WORKSPACE_DIR

DIR = WORKSPACE_DIR / "shops"
FIELDS = ("name", "area", "genre", "scene", "budget", "note")
MAX_SHOPS = 500
MAX_FIELD = 300
KEEP_BACKUPS = 50

_lock = threading.Lock()


class ShopError(ValueError):
    pass


def _file():
    return DIR / "shops.json"


def load() -> list[dict[str, str]]:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("shops") if isinstance(data, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and r.get("id") and r.get("name")]


def _backup() -> None:
    src = _file()
    if not src.is_file():
        return
    bdir = DIR / "backup"
    bdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, bdir / f"shops-{datetime.now():%Y%m%d-%H%M%S-%f}.json")
    for old in sorted(bdir.glob("shops-*.json"))[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)


def backups() -> list[str]:
    bdir = DIR / "backup"
    return sorted((p.name for p in bdir.glob("shops-*.json")), reverse=True) if bdir.is_dir() else []


def _save(rows: list[dict[str, str]]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    _backup()
    tmp = _file().with_suffix(".tmp")
    tmp.write_text(json.dumps({"shops": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_file())


def _clean(values: dict[str, Any]) -> dict[str, str]:
    row = {k: str(values.get(k) or "").strip()[:MAX_FIELD] for k in FIELDS}
    if not row["name"]:
        raise ShopError("お店の名前を書いてください")
    return row


def listing() -> dict[str, Any]:
    return {"shops": load(), "backups": len(backups())}


def add(values: dict[str, Any]) -> dict[str, Any]:
    row = _clean(values)
    with _lock:
        rows = load()
        if len(rows) >= MAX_SHOPS:
            raise ShopError(f"お店は {MAX_SHOPS} 件までです")
        row = {"id": "s" + secrets.token_hex(4)} | row
        _save(rows + [row])
    return row


def update(sid: str, values: dict[str, Any]) -> dict[str, Any]:
    row = _clean(values)
    with _lock:
        rows = load()
        for i, r in enumerate(rows):
            if r["id"] == sid:
                rows[i] = {"id": sid} | row
                _save(rows)
                return rows[i]
    raise ShopError("見つかりません")


def delete(sid: str) -> dict[str, Any]:
    with _lock:
        rows = load()
        keep = [r for r in rows if r["id"] != sid]
        if len(keep) == len(rows):
            raise ShopError("見つかりません")
        _save(keep)
    return {"ok": True}


def as_text() -> str:
    """The list as the Gurume agent sees it (data only)."""
    rows = load()
    if not rows:
        return "（お店リストはまだ空です）"
    return "\n".join("- " + " / ".join(f"{label}: {r[k]}" for k, label in
                                      (("name", "店名"), ("area", "エリア"), ("genre", "ジャンル"), ("scene", "場面"),
                                       ("budget", "予算感"), ("note", "メモ")) if r.get(k)) for r in rows)
