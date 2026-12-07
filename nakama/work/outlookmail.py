"""Outlook (classic desktop app, COM) -> workspace/mail/inbox/*.md. Read only: nothing is sent, moved or marked read.

Work space only. Each new mail becomes one inbox file in the same shape Henji reads (front matter + body).
By default a mail comes in as `status: hold`: it is listed in the 受信 tab but NOT given to Claude; pressing
「返信案を作る」 (status new) hands that one mail to Henji. `auto_reply: true` makes every imported mail `new`.

config/fleet.yaml (local, git-ignored):
  outlook:
    enabled: true
    folders: [""]            # "" = the default inbox; "受信トレイ/案件A" = a subfolder (path from the mailbox root or the inbox)
    senders: []              # allow list: "a@example.com" or "@example.com"; empty = every sender in those folders
    days: 3                  # look back this many days
    max_per_run: 50
    interval_minutes: 15     # background import; 0 = only by the button
    auto_reply: false        # true: imported mails go straight to Henji (status new)

The new Outlook for Windows (olk.exe) has no COM interface, so this needs the classic OUTLOOK.EXE, running.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import WORKSPACE_DIR, load_fleet

INBOX = WORKSPACE_DIR / "mail" / "inbox"
SEEN = WORKSPACE_DIR / "mail" / "outlook_seen.json"      # EntryID -> inbox id (never import a mail twice)
STATUS = WORKSPACE_DIR / "mail" / "outlook_status.json"  # last run, for the card in the 受信 tab
OL_FOLDER_INBOX = 6
OL_MAIL = 43  # MailItem (meeting requests, reports etc. are skipped)
BODY_MAX = 20000
_lock = threading.Lock()


class OutlookError(ValueError):
    pass


def settings() -> dict[str, Any]:
    raw = dict(getattr(load_fleet(), "outlook", None) or {})
    folders = raw.get("folders")
    if folders is None:
        folders = [""]
    return {"enabled": bool(raw.get("enabled")),
            "folders": [str(f or "").strip("/ ") for f in (folders if isinstance(folders, list) else [folders])],
            "senders": [str(s).strip().lower() for s in raw.get("senders") or [] if str(s).strip()],
            "days": max(1, min(30, int(raw.get("days") or 3))),
            "max_per_run": max(1, min(500, int(raw.get("max_per_run") or 50))),
            "interval_minutes": max(0, int(raw.get("interval_minutes", 15) or 0)),
            "auto_reply": bool(raw.get("auto_reply"))}


def sender_allowed(addr: str, senders: list[str]) -> bool:
    """Empty list = everyone; "@example.com" matches the domain, anything else the exact address."""
    if not senders:
        return True
    addr = (addr or "").strip().lower()
    return any(addr.endswith(s) if s.startswith("@") else addr == s for s in senders)


# ---------- Outlook access ----------

def _app():
    """The running Outlook (never starts one: a scheduled job must not pop up Outlook)."""
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()  # every thread that talks COM needs this
    try:
        return win32com.client.GetActiveObject("Outlook.Application")
    except Exception as exc:  # noqa: BLE001 - not running / not the classic app
        raise OutlookError("Outlook（従来版）が起動していません。Outlook を開いてからもう一度") from exc


def _folder(ns, path: str):
    """'' = default inbox; 'A/B' = from the inbox first, else from the mailbox root."""
    inbox = ns.GetDefaultFolder(OL_FOLDER_INBOX)
    if not path:
        return inbox
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == inbox.Name:
        parts = parts[1:]
    for start in (inbox, inbox.Parent):
        f = start
        try:
            for p in parts:
                fs = f.Folders
                f = fs.Item(p) if hasattr(fs, "Item") else fs[p]  # COM collections index by name through Item()
            return f
        except Exception:  # noqa: BLE001 - not under this start
            continue
    raise OutlookError(f"Outlook のフォルダ「{path}」が見つかりません")


def _sender(m) -> str:
    """SMTP address of the sender (Exchange senders come as /O=EXCHANGE/... otherwise)."""
    try:
        if str(m.SenderEmailType) == "EX":
            u = m.Sender.GetExchangeUser()
            if u is not None and u.PrimarySmtpAddress:
                return str(u.PrimarySmtpAddress)
    except Exception:  # noqa: BLE001 - fall back to what Outlook gives
        pass
    return str(m.SenderEmailAddress or "")


def _local(dt, tz: ZoneInfo) -> datetime:
    """pywin32 hands back local wall-clock time tagged as UTC: keep the wall clock, attach the real zone."""
    return datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, tzinfo=tz)


def read_mails(app, folders: list[str], since: datetime, tz: ZoneInfo, limit: int) -> list[dict[str, Any]]:
    ns = app.GetNamespace("MAPI")
    out: list[dict[str, Any]] = []
    for path in folders:
        items = _folder(ns, path).Items
        items.Sort("[ReceivedTime]", True)  # newest first: stop at the first one older than `since`
        for m in items:
            if len(out) >= limit:
                return out
            try:
                if int(m.Class) != OL_MAIL:
                    continue
                at = _local(m.ReceivedTime, tz)
            except Exception:  # noqa: BLE001 - odd item (no ReceivedTime etc.)
                continue
            if at < since:
                break
            out.append({"entry_id": str(m.EntryID), "thread": str(getattr(m, "ConversationID", "") or ""),
                        "from": _sender(m), "from_name": str(m.SenderName or ""), "to": str(m.To or ""),
                        "cc": str(m.CC or ""), "subject": str(m.Subject or ""), "date": at.isoformat(timespec="seconds"),
                        "body": str(m.Body or "")[:BODY_MAX], "folder": path or "受信トレイ"})
    return out


# ---------- inbox files ----------

def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _next_id() -> int:
    nums = [int(m.group(1)) for p in INBOX.glob("M-*.md") if (m := re.match(r"M-(\d+)$", p.stem))]
    return max(nums, default=0) + 1


def _q(s: str) -> str:
    return json.dumps(s.replace("\r", " ").replace("\n", " "), ensure_ascii=False)  # one quoted line


def write_mail(mail: dict[str, Any], status: str) -> str:
    INBOX.mkdir(parents=True, exist_ok=True)
    mid = f"M-{_next_id():04d}"
    thread = "T-" + (mail["thread"][:12] or mid[2:])
    head = [f"id: {mid}", f"thread_id: {thread}", f"from: {_q(mail['from'])}", f"from_name: {_q(mail['from_name'])}",
            f"to: {_q(mail['to'])}", f"cc: {_q(mail['cc'])}", f"subject: {_q(mail['subject'])}", f"date: {mail['date']}",
            "lang: ja", f"status: {status}", "source: outlook", f"folder: {_q(mail['folder'])}"]
    body = mail["body"].replace("\r\n", "\n").strip()
    (INBOX / f"{mid}.md").write_text("---\n" + "\n".join(head) + "\n---\n" + body + "\n", encoding="utf-8")
    return mid


def fetch(app=None, now: datetime | None = None) -> dict[str, Any]:
    """Import new mails once. `app` is for tests (a fake Outlook)."""
    s = settings()
    tz = ZoneInfo(load_fleet().timezone)
    now = now or datetime.now(tz)
    with _lock:
        result: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "added": [], "skipped": 0, "error": ""}
        try:
            mails = read_mails(app or _app(), s["folders"], now - timedelta(days=s["days"]), tz, s["max_per_run"])
            seen = _read_json(SEEN, {})
            status = "new" if s["auto_reply"] else "hold"
            for mail in reversed(mails):  # oldest first, so ids follow the arrival order
                if mail["entry_id"] in seen:
                    continue
                if not sender_allowed(mail["from"], s["senders"]):
                    result["skipped"] += 1
                    continue
                mid = write_mail(mail, status)
                seen[mail["entry_id"]] = mid
                result["added"].append({"id": mid, "subject": mail["subject"], "from": mail["from_name"] or mail["from"]})
            SEEN.parent.mkdir(parents=True, exist_ok=True)
            SEEN.write_text(json.dumps(seen, ensure_ascii=False, indent=0), encoding="utf-8")
        except OutlookError as exc:
            result["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - COM errors come in many shapes; report, never crash the job
            result["error"] = f"Outlook を読めませんでした: {exc}"
        STATUS.parent.mkdir(parents=True, exist_ok=True)
        STATUS.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return result


def status() -> dict[str, Any]:
    s = settings()
    return {"settings": s, "last": _read_json(STATUS, {}), "imported": len(_read_json(SEEN, {}))}
