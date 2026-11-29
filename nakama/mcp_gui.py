"""MCP on/off from the dashboard (設定 tab), kept apart per environment (work / private).

- The catalog is a fixed list in code: no command / URL / args can be entered from the screen or the API.
- Each environment has its own git-ignored file (config/mcp-work.json, config/mcp-private.json):
    {"enabled": {"<id>": true}, "refs": {"<id>": {"<NEED>": "<ENV_VAR_NAME>"}}}
  Only *names* of environment variables are stored. Values are never stored, returned, shown or logged.
- A work agent reads only the work file; the private file is closed to it (see guard.py).
- The launch definition of a server (command / url) still comes from config/mcp.json, which is edited by hand.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import CONFIG_DIR, LOGS_DIR, ROOT

ENVIRONMENTS = ("work", "private")
FILES = {"work": CONFIG_DIR / "mcp-work.json", "private": CONFIG_DIR / "mcp-private.json"}
BACKUP_DIR = LOGS_DIR / "settings-backup"
# id -> display data and the *names* of the references it needs (no values, no commands).
CATALOG: dict[str, dict[str, Any]] = {
    "gmail": {"label": "Gmail", "icon": "✉️", "needs": ["GMAIL_OAUTH_TOKEN"]},
    "calendar": {"label": "Google カレンダー", "icon": "📅", "needs": ["GCAL_OAUTH_TOKEN"]},
}
NOTICE = "変更は次回のエージェント実行時から反映されます（実行中のエージェントは再起動が必要。概要タブのカードは最大 1 分後）"
_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_VAR = re.compile(r"\$\{([A-Z0-9_]+)\}")


def protected_files(env: str) -> list[Path]:
    """Files an agent of `env` must not touch: the other environment's file."""
    return [FILES[e].resolve() for e in ENVIRONMENTS if e != env]


def _check_env(env: Any) -> str:
    if env not in ENVIRONMENTS:
        raise ValueError("環境が不正です")
    return env


def _check_id(sid: Any) -> str:
    if sid not in CATALOG:
        raise ValueError("カタログにないサーバーです")
    return sid


def load(env: str) -> dict[str, Any]:
    """Only this environment's file. Missing / broken file means nothing enabled."""
    empty: dict[str, Any] = {"enabled": {}, "refs": {}}
    try:
        data = json.loads(FILES[_check_env(env)].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    en = data.get("enabled") if isinstance(data.get("enabled"), dict) else {}
    refs = data.get("refs") if isinstance(data.get("refs"), dict) else {}
    return {"enabled": {k: v is True for k, v in en.items() if k in CATALOG},
            "refs": {k: v for k, v in refs.items() if k in CATALOG and isinstance(v, dict)}}


def _ref_names(env: str, sid: str) -> dict[str, str] | None:
    """need -> env var name, only if every need has a valid name that is set in the environment."""
    refs = load(env)["refs"].get(sid, {})
    out = {}
    for need in CATALOG[sid]["needs"]:
        name = refs.get(need)
        if not isinstance(name, str) or not _NAME.match(name) or not os.environ.get(name):
            return None
        out[need] = name
    return out


def status(env: str) -> list[dict[str, Any]]:
    """[{id,label,icon,state}] with state on | off | unset. No reference names or values."""
    cur = load(_check_env(env))
    out = []
    for sid, c in CATALOG.items():
        on = cur["enabled"].get(sid, False)
        state = "off" if not on else ("on" if _ref_names(env, sid) else "unset")
        out.append({"id": sid, "label": c["label"], "icon": c["icon"], "state": state})
    return out


def overview() -> dict[str, Any]:
    return {"environments": [{"id": e, "label": "仕事" if e == "work" else "プライベート", "servers": status(e)}
                             for e in ENVIRONMENTS], "notice": NOTICE}


def set_enabled(env: Any, sid: Any, enabled: Any) -> dict[str, Any]:
    _check_env(env)
    _check_id(sid)
    if not isinstance(enabled, bool):
        raise ValueError("enabled は true / false にしてください")
    path = FILES[env]
    data = load(env)
    data["enabled"][sid] = enabled
    if path.exists():  # keep the previous version (logs/ is git-ignored)
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (BACKUP_DIR / f"{path.name}.{stamp}.bak").write_bytes(path.read_bytes())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return {**overview(), "message": "保存しました。" + NOTICE}


def enabled_ids(env: str) -> list[str]:
    """Ids switched on for this environment (regardless of references)."""
    return [s for s, v in load(env)["enabled"].items() if v]


def servers_for_env(env: str) -> dict[str, dict[str, Any]]:
    """Server configs to hand to an agent of `env`: enabled + references set + defined in config/mcp.json.
    ${NEED} in the definition is replaced only from the referenced variables; nothing else leaks in."""
    try:
        raw = json.loads((CONFIG_DIR / "mcp.json").read_text(encoding="utf-8")).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    out = {}
    for sid in enabled_ids(env):
        refs = _ref_names(env, sid)
        if refs is None or not isinstance(raw.get(sid), dict):
            continue

        def sub(v: Any, refs=refs) -> Any:
            if isinstance(v, str):
                return _VAR.sub(lambda m: os.environ.get(refs.get(m.group(1), ""), ""), v)
            if isinstance(v, list):
                return [sub(x) for x in v]
            if isinstance(v, dict):
                return {k: sub(x) for k, x in v.items()}
            return v

        out[sid] = sub(raw[sid])
    return out
