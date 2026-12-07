"""Private Gmail / Google Calendar via MCP (dashboard cards on 「概要」). Off unless every gate is open.

Shared-repo framework only: no account, token or server address lives in the repo.
The gate (private_mcp_active) needs ALL of:
  1. fleet.yaml `private_mcp.enabled: true`
  2. the git-ignored file config/private-mcp.yaml says `private: true` (this machine is explicitly a private one)
  3. the account of the token file (its `account` field) is in that file's `allowed_accounts` (allow-list only)
  and a token file (fleet `private_mcp.token_path`, default private-mcp/token.json) with read-only scopes only.
Anything missing, or any error while deciding, means "off" with a one-line reason. Mail subjects / event titles
go only to the owner's card (in memory, short cache): never to logs, prompts, Slack or chat.
The optional `mcp` package is imported lazily.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from ..config import CONFIG_DIR, ROOT, load_fleet

log = logging.getLogger(__name__)

LOCAL_FILE = CONFIG_DIR / "private-mcp.yaml"
DEFAULT_TOKEN = "private-mcp/token.json"
SERVICES = ("gmail", "calendar")
READONLY_SCOPES = {
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
}
TIMEOUT = 20
CACHE_SECONDS = 60
REASONS = {
    "not_configured": "有効化されていません（既定はオフ。仕事用アカウント・仕事用 PC では有効にしないでください）",
    "disabled": "fleet.yaml の private_mcp.enabled が false です（仕事用アカウント・仕事用 PC では有効にしないでください）",
    "no_optin": "私用の確認がありません（config/private-mcp.yaml に private: true がありません）",
    "bad_local": "config/private-mcp.yaml を読めませんでした",
    "no_account": "許可アカウントが未設定です（config/private-mcp.yaml の allowed_accounts）",
    "account_unknown": "接続先アカウントを確認できません（トークンの account）",
    "account_mismatch": "接続先アカウントが許可アカウントと一致しません",
    "no_token": "トークンファイルがありません",
    "no_server": "MCP サーバーの設定がありません（config/private-mcp.yaml に gmail / calendar の接続を書いてください）",
    "bad_token":"トークンを読めませんでした",
    "bad_scope": "読み取り専用以外の権限を持つトークンです。接続しません",
    "gui_off": "設定タブの MCP で、プライベートの Gmail・カレンダーがオフです",
    "error": "有効判定でエラーが出たため無効にしました",
}
_cache: dict[str, Any] = {"at": 0.0, "data": None}


def config() -> dict[str, Any]:
    cfg = getattr(load_fleet(), "private_mcp", None) or {}
    return cfg if isinstance(cfg, dict) else {}


def token_path(cfg: dict[str, Any] | None = None) -> Path:
    raw = str((cfg if cfg is not None else config()).get("token_path") or DEFAULT_TOKEN)
    p = Path(raw)
    return (p if p.is_absolute() else ROOT / p).resolve()


def protected_paths() -> list[Path]:
    """Files the agent sandbox must never read or write (see guard.py). Never raises."""
    out = [LOCAL_FILE.resolve(), (ROOT / DEFAULT_TOKEN).resolve().parent]
    try:
        out.append(token_path())
    except Exception:  # noqa: BLE001 - config trouble must not open anything
        pass
    return out


def _scopes(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    raw = data.get("scopes", data.get("scope", ""))
    if isinstance(raw, str):
        raw = raw.split()
    return [str(s) for s in raw] if isinstance(raw, list) else []


def private_mcp_active() -> tuple[bool, str]:
    """(active, reason code). The single gate; fails closed."""
    try:
        cfg = config()
        if not cfg:
            return False, "not_configured"
        if cfg.get("enabled") is not True:
            return False, "disabled"
        local = _local_settings()
        if local is None:
            return False, "bad_local" if LOCAL_FILE.is_file() else "no_optin"
        if local.get("private") is not True:
            return False, "no_optin"
        path = token_path(cfg)
        if not path.is_file():
            return False, "no_token"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            scopes = _scopes(path)
        except (OSError, ValueError, AttributeError):
            return False, "bad_token"
        if not scopes or any(s not in READONLY_SCOPES for s in scopes):
            return False, "bad_scope"
        allowed = local.get("allowed_accounts")
        allowed = {str(a).strip().lower() for a in allowed if str(a).strip()} if isinstance(allowed, list) else set()
        if not allowed:
            return False, "no_account"
        account = data.get("account") if isinstance(data, dict) else None
        if not isinstance(account, str) or not account.strip():
            return False, "account_unknown"
        if account.strip().lower() not in allowed:
            return False, "account_mismatch"
        return True, "ok"
    except Exception:  # noqa: BLE001
        log.warning("private_mcp gate error (off)")
        return False, "error"


def _services(cfg: dict[str, Any]) -> list[str]:
    s = cfg.get("services")
    s = s if isinstance(s, list) else list(SERVICES)
    out = [x for x in SERVICES if x in s]
    from .. import mcp_gui

    if mcp_gui.FILES["private"].is_file():  # switched in the 設定 tab: only what is on there (gates are not loosened)
        on = set(mcp_gui.enabled_ids("private"))
        out = [x for x in out if x in on]
    return out


def _local_settings() -> dict[str, Any] | None:
    """The git-ignored local file as a dict; None if missing or broken (callers treat that as off)."""
    try:
        data = yaml.safe_load(LOCAL_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


MAX_ITEMS = 5
MAX_TEXT = 80


def _short(v: Any) -> str:
    return " ".join(str(v or "").split())[:MAX_TEXT]


def extract_items(text: str) -> list[dict[str, str]]:
    """Display fields only (mail: subject/from, event: title/start) from an MCP text result; bodies are dropped."""
    try:
        v = json.loads(text)
    except ValueError:
        return []
    if isinstance(v, dict):
        v = next((v[k] for k in ("events", "messages", "items", "threads") if isinstance(v.get(k), list)), [])
    if not isinstance(v, list):
        return []
    out = []
    for it in v[:MAX_ITEMS]:
        if not isinstance(it, dict):
            continue
        when = it.get("start")
        if isinstance(when, dict):
            when = when.get("dateTime") or when.get("date")
        out.append({"title": _short(it.get("subject") or it.get("summary") or it.get("title")),
                    "sub": _short(it.get("from") or it.get("sender") or when)})
    return out


def count_result(text: str) -> int | None:
    """Item count from an MCP tool's text result (JSON list / {count|events|messages|...}). Contents dropped."""
    try:
        v = json.loads(text)
    except ValueError:
        return None
    if isinstance(v, list):
        return len(v)
    if isinstance(v, dict):
        for k in ("count", "resultSizeEstimate", "unread"):
            if isinstance(v.get(k), int):
                return v[k]
        for k in ("events", "messages", "items", "threads"):
            if isinstance(v.get(k), list):
                return len(v[k])
    return None


def _fill(args: Any, repl: dict[str, str]) -> Any:
    if isinstance(args, str):
        for k, val in repl.items():
            args = args.replace("{" + k + "}", val)
        return args
    if isinstance(args, list):
        return [_fill(a, repl) for a in args]
    if isinstance(args, dict):
        return {k: _fill(v, repl) for k, v in args.items()}
    return args


CHILD_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "SYSTEMROOT")


def child_env() -> dict[str, str]:
    """Minimal environment for the MCP server process: never the UI password, API keys or other secrets."""
    env = {k: os.environ[k] for k in CHILD_ENV_KEYS if k in os.environ}
    env["NAKAMA_PRIVATE_MCP_TOKEN"] = str(token_path())
    return env


async def _call_tool(spec: dict[str, Any], repl: dict[str, str]) -> str:
    from mcp import ClientSession, StdioServerParameters  # optional dependency
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=str(spec["command"]), args=[str(a) for a in spec.get("args") or []],
                                   env=child_env())
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            res = await session.call_tool(str(spec["tool"]), _fill(spec.get("arguments") or {}, repl))
            return "".join(getattr(c, "text", "") for c in res.content)


def _fetch_count(service: str) -> dict[str, Any]:
    spec = (_local_settings() or {}).get(service)
    if not isinstance(spec, dict) or not spec.get("command") or not spec.get("tool"):
        raise RuntimeError("not set up")
    tz = ZoneInfo(str(load_fleet().timezone or "UTC"))
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    repl = {"today_start": start.isoformat(), "today_end": (start + timedelta(days=1)).isoformat()}
    text = asyncio.run(asyncio.wait_for(_call_tool(spec, repl), TIMEOUT))
    n = count_result(text)
    if n is None:
        raise RuntimeError("unreadable result")
    return {"count": n, "items": extract_items(text)}


def status(fetch=_fetch_count, force: bool = False) -> dict[str, Any]:
    """What the card needs: {show, active, reason, message, cards:{gmail:{ok,count}}}. Counts only; never raises."""
    try:
        active, reason = private_mcp_active()
        out: dict[str, Any] = {"show": True, "active": active, "reason": reason,
                               "message": "プライベートアカウント接続中（読み取り専用）" if active else REASONS.get(reason, "")}
        if not active:
            return out
        now = time.monotonic()
        if not force and _cache["data"] is not None and now - _cache["at"] < CACHE_SECONDS:
            return _cache["data"]
        services = _services(config())
        if not services:
            return {**out, "active": False, "reason": "gui_off", "message": REASONS["gui_off"]}
        local = _local_settings() or {}
        if not any(isinstance(local.get(s), dict) for s in services):
            # gate is open but no MCP server is described: a state of its own, no fetch
            return {**out, "active": False, "reason": "no_server", "message": REASONS["no_server"]}

        def one(svc: str) -> dict[str, Any]:
            try:
                r = fetch(svc)
                r = r if isinstance(r, dict) else {"count": r}
                return {"ok": True, "count": int(r["count"]), "items": list(r.get("items") or [])}
            except Exception as exc:  # noqa: BLE001 - one card fails alone; log the class only, never contents
                log.warning("private_mcp %s fetch failed: %s", svc, type(exc).__name__)
                return {"ok": False}

        # services run in parallel so a dead server costs one timeout, not one per service
        with ThreadPoolExecutor(max_workers=max(1, len(services))) as pool:
            cards = dict(zip(services, pool.map(one, services)))
        out["cards"] = cards
        _cache.update(at=now, data=out)
        return out
    except Exception:  # noqa: BLE001
        log.warning("private_mcp status error")
        return {"show": True, "active": False, "reason": "error", "message": REASONS["error"]}
