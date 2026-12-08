"""Teams messages -> 受信 (the same Claude triage as Outlook mail: summary, needs-reply, draft, 要対応).

Teams has no COM, so a Power Automate flow writes one JSON file per message into a OneDrive folder
that syncs to this PC (docs/teams-import.md). This module reads that folder:

  <folder>/<message id>.json  --fetch()-->  workspace/mail/inbox/M-xxxx.md (source: teams, folder: Teams/<chat>)
                                            the file then moves to <folder>/done/ (the flow folder stays small)

Accepted JSON: the small contract of the guide ({"id", "created", "from_name", "chat", "body", "link", ...})
or the raw Teams message the trigger gives (createdDateTime, from.user.displayName, body.content, chatId, webUrl).
Nothing is ever posted to Teams from here.
"""
from __future__ import annotations

import html
import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..config import WORKSPACE_DIR, load_fleet

SEEN = WORKSPACE_DIR / "mail" / "teams_seen.json"      # message id -> inbox id (never import twice)
STATUS = WORKSPACE_DIR / "mail" / "teams_status.json"  # last run, for the Teams tab
GUIDE = Path(__file__).resolve().parents[2] / "docs" / "teams-import.md"
_lock = threading.Lock()


def settings() -> dict[str, Any]:
    raw = dict(getattr(load_fleet(), "teams_inbox", None) or {})
    folder = str(raw.get("folder") or "").strip()
    return {"enabled": bool(raw.get("enabled")) and bool(folder),
            "folder": str(Path(folder).expanduser()) if folder else "",
            "interval_minutes": max(0, int(raw.get("interval_minutes", 10) or 0)),
            "days": max(1, min(60, int(raw.get("days") or 14))),
            # your own display names: your own messages are not triaged (you do not answer yourself)
            "me": [str(n).strip() for n in raw.get("me") or [] if str(n).strip()]}


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def html_to_text(s: str) -> str:
    """Teams bodies are HTML: keep line breaks, drop tags, decode entities."""
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", s or "")
    s = re.sub(r"(?i)<li[^>]*>", "・", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\xa0", " ")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(ln.rstrip() for ln in s.splitlines())).strip()


def _get(d: dict, *path, default=""):
    for k in path:
        if not isinstance(d, dict):
            return default
        d = d.get(k)
    return default if d is None else d


def parse(data: dict[str, Any], tz: ZoneInfo) -> dict[str, Any]:
    """One message file -> the mail dict outlookmail.write_mail takes (+ link)."""
    mid = str(data.get("id") or data.get("messageId") or "").strip()
    if not mid:
        raise ValueError("id がありません")
    created = str(data.get("created") or data.get("createdDateTime") or "")
    try:
        when = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(tz)
    except ValueError:
        when = datetime.now(tz)
    sender = str(data.get("from_name") or _get(data, "from", "user", "displayName") or "（不明）")
    chat_id = str(data.get("chat_id") or data.get("chatId") or _get(data, "channelIdentity", "channelId") or "")
    chat = str(data.get("chat") or data.get("chatTopic") or data.get("channel") or "").strip()
    if not chat:  # the raw trigger output has no chat name: tell chats apart by the end of their id
        chat = f"チャット {re.sub(r'[^0-9A-Za-z]', '', chat_id)[-6:]}" if chat_id else "チャット"
    body = html_to_text(str(data.get("body") if isinstance(data.get("body"), str) else _get(data, "body", "content")))
    link = str(data.get("link") or data.get("webUrl") or "")
    if not link and chat_id:  # deep link to the message in a chat
        link = (f"https://teams.microsoft.com/l/message/{quote(chat_id, safe='')}/{quote(mid, safe='')}"
                f"?context={quote(json.dumps({'contextType': 'chat'}), safe='')}")
    first = re.sub(r"\s+", " ", body)[:60]
    return {"entry_id": mid, "thread": chat_id[-12:], "from": str(data.get("from_id") or _get(data, "from", "user", "id") or ""),
            "from_name": sender, "to": "", "cc": "", "subject": str(data.get("subject") or "").strip() or f"[{chat}] {first}",
            "date": when.isoformat(timespec="seconds"), "body": body or "（本文なし）", "folder": f"Teams/{chat}", "link": link}


def fetch(now: datetime | None = None) -> dict[str, Any]:
    """Import every new message file once; files move to done/ after import (or when they are too old / mine)."""
    from . import outlookmail

    s = settings()
    tz = ZoneInfo(load_fleet().timezone)
    now = now or datetime.now(tz)
    result: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "added": [], "skipped": 0, "error": ""}
    if not s["enabled"]:
        result["error"] = "fleet.yaml の teams_inbox（enabled と folder）が未設定です"
        return result
    folder = Path(s["folder"])
    with _lock:
        try:
            if not folder.is_dir():
                raise FileNotFoundError(f"フォルダが見つかりません: {folder}（OneDrive の同期を確認）")
            seen = _read_json(SEEN, {})
            done = folder / "done"
            files = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime)
            for f in files:
                try:
                    msg = parse(json.loads(f.read_text(encoding="utf-8-sig")), tz)
                except (OSError, ValueError) as exc:
                    result["error"] = f"{f.name}: {exc}"
                    continue
                old = datetime.fromisoformat(msg["date"]) < now - timedelta(days=s["days"])
                if msg["entry_id"] not in seen and not old and msg["from_name"] not in s["me"]:
                    status = "triage" if outlookmail.settings()["triage"] else "hold"
                    mid = outlookmail.write_mail(msg, status, source="teams", extra={"link": msg["link"]})
                    seen[msg["entry_id"]] = mid
                    result["added"].append(mid)
                else:
                    result["skipped"] += 1
                done.mkdir(exist_ok=True)
                try:
                    f.replace(done / f.name)
                except OSError:
                    pass  # OneDrive may hold it for a moment; seen keeps it from coming in twice
            SEEN.parent.mkdir(parents=True, exist_ok=True)
            SEEN.write_text(json.dumps(seen, ensure_ascii=False, indent=0), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 - shown on the Teams tab
            result["error"] = str(exc)
        STATUS.parent.mkdir(parents=True, exist_ok=True)
        STATUS.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return result


def status() -> dict[str, Any]:
    s = settings()
    folder = Path(s["folder"]) if s["folder"] else None
    waiting = len(list(folder.glob("*.json"))) if folder and folder.is_dir() else 0
    return {"settings": s, "last": _read_json(STATUS, {}), "imported": len(_read_json(SEEN, {})),
            "folder_ok": bool(folder and folder.is_dir()), "waiting": waiting,
            "guide": GUIDE.read_text(encoding="utf-8") if GUIDE.exists() else ""}
