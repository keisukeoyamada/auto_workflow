"""Outlook (classic desktop app, COM) -> workspace/mail/inbox/*.md. Read only: nothing is sent, moved or marked read.

Work space only. Each new mail becomes one inbox file (front matter + body) with `status: triage`; mailtriage.py
then has Claude summarise every mail, judge whether it needs a reply and write a reply draft (see that module).
`triage: false` imports as `status: hold` instead (listed, never given to Claude).

config/fleet.yaml (local, git-ignored):
  outlook:
    enabled: true
    folders: ["*"]           # "*" = every mail folder of the mailbox (the inbox and the folders rules move mail
                             # to), minus sent / deleted / drafts / junk / sync issues / outbox / RSS;
                             # "" = the inbox only; "受信トレイ/案件A" = one folder
    exclude_folders: []      # folder names "*" should skip as well (e.g. アーカイブ)
    monitor_days: 14         # alert folders are read further back (history of each alert kind)
    monitor_folders: []      # folder names (or paths) of system-alert mail: grouped by kind, counted per hour,
                             # past memos shown per kind; no reply judgement / draft, one Claude summary per kind
    senders: []              # allow list: "a@example.com" or "@example.com"; empty = every sender in those folders
    days: 3                  # look back this many days
    max_per_run: 50
    interval_minutes: 10     # background import (+ triage); 0 = only by the button
    triage: true             # false: import only, nothing goes to Claude
    model: claude-sonnet-5-5 # model for the summary / judgement / draft

The new Outlook for Windows (olk.exe) has no COM interface, so this needs the classic OUTLOOK.EXE, running.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import WORKSPACE_DIR, load_fleet

log = logging.getLogger(__name__)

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
        folders = ["*"]
    return {"enabled": bool(raw.get("enabled")),
            "folders": [str(f or "").strip("/ ") for f in (folders if isinstance(folders, list) else [folders])],
            "senders": [str(s).strip().lower() for s in raw.get("senders") or [] if str(s).strip()],
            "days": max(1, min(30, int(raw.get("days") or 3))),
            "max_per_run": max(1, min(2000, int(raw.get("max_per_run") or 300))),
            "monitor_folders": [str(f).strip("/ ") for f in raw.get("monitor_folders") or [] if str(f).strip("/ ")],
            "exclude_folders": [str(f).strip() for f in raw.get("exclude_folders") or [] if str(f).strip()],
            "monitor_days": max(1, min(90, int(raw.get("monitor_days") or 14))),
            "interval_minutes": max(0, int(raw.get("interval_minutes", 10) or 0)),
            "triage": raw.get("triage", True) is not False,
            # write-back to Outlook (off unless set): mark read on 返信不要 / 返信した, a category on needs-reply mail
            "mark_read": bool(raw.get("mark_read")),
            "reply_category": str(raw.get("reply_category") or "").strip()}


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


def _subfolders(folder, path: str):
    """(path, folder) for the folder and everything under it."""
    yield path, folder
    try:
        children = list(folder.Folders)
    except Exception:  # noqa: BLE001 - no subfolders / not readable
        children = []
    for c in children:
        yield from _subfolders(c, f"{path}/{c.Name}" if path else str(c.Name))


# Default folders "*" never reads: deleted 3, outbox 4, sent 5, conflicts 19, sync issues 20, local / server
# failures 21 / 22, drafts 16, junk 23, RSS 25. Non-mail folders (calendar, contacts...) are skipped by item type.
SKIP_DEFAULT = (3, 4, 5, 16, 19, 20, 21, 22, 23, 25)
SKIP_NAMES = {"会話の履歴", "Conversation History", "Yammer のルート", "Yammer Root", "Conversation Action Settings",
              "クイック操作設定", "Quick Step Settings", "同期の問題", "Sync Issues"}


def _all_mail_folders(ns, exclude: list[str]):
    """Every mail folder of the default mailbox (rules move mail to folders next to the inbox, not under it)."""
    inbox = ns.GetDefaultFolder(OL_FOLDER_INBOX)
    skip = set()
    for n in SKIP_DEFAULT:
        try:
            skip.add(str(ns.GetDefaultFolder(n).EntryID))
        except Exception:  # noqa: BLE001 - this mailbox has no such folder
            pass
    names = SKIP_NAMES | set(exclude)
    try:
        roots = list(inbox.Parent.Folders)
    except Exception:  # noqa: BLE001 - no parent (tests / odd stores): the inbox tree only
        roots = [inbox]
    for top in roots:
        try:
            if int(getattr(top, "DefaultItemType", 0)) != 0 or str(top.Name) in names or str(getattr(top, "EntryID", "")) in skip:
                continue
        except Exception:  # noqa: BLE001
            continue
        for path, f in _subfolders(top, str(top.Name)):
            if str(f.Name) not in names:
                yield path, f


def _targets(ns, folders: list[str], exclude: list[str] | None = None):
    seen = set()
    for path in folders:
        if path == "*":
            pairs = _all_mail_folders(ns, exclude or [])
        else:
            f = _folder(ns, path)
            pairs = [(path or str(f.Name), f)]
        for p, f in pairs:
            if p not in seen:
                seen.add(p)
                yield p, f


def is_monitor(folder_path: str, monitor: list[str]) -> bool:
    """A monitor entry matches the folder's own name or its whole path."""
    name = folder_path.rsplit("/", 1)[-1]
    return any(m in (name, folder_path) for m in monitor)


def read_mails(app, folders: list[str], since: datetime, tz: ZoneInfo, limit: int, known: set | None = None,
               monitor: list[str] | None = None, monitor_since: datetime | None = None,
               exclude: list[str] | None = None) -> list[dict[str, Any]]:
    """Newest mails since `since` (alert folders: `monitor_since`); `limit` per folder (a busy alert folder must not
    starve the others). Newest first, so reading a folder stops at the first mail already imported (`known`)."""
    ns = app.GetNamespace("MAPI")
    out: list[dict[str, Any]] = []
    known = known or set()
    for path, folder in _targets(ns, folders, exclude):
        mon = is_monitor(path, monitor or [])
        floor = monitor_since if mon and monitor_since else since
        items = folder.Items
        items.Sort("[ReceivedTime]", True)  # newest first: stop at the first one older than the floor
        n = 0
        for m in items:
            if n >= (limit * 10 if mon else limit):
                break
            try:
                if int(m.Class) != OL_MAIL:
                    continue
                at = _local(m.ReceivedTime, tz)
            except Exception:  # noqa: BLE001 - odd item (no ReceivedTime etc.)
                continue
            if at < floor or str(m.EntryID) in known:
                break
            n += 1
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


def write_mail(mail: dict[str, Any], status: str, num: int | None = None, kind: str = "", source: str = "outlook",
               extra: dict[str, str] | None = None) -> str:
    """One inbox file. `source` / `extra` let other importers (Teams) share the format and the triage."""
    INBOX.mkdir(parents=True, exist_ok=True)
    mid = f"M-{num or _next_id():04d}"
    thread = "T-" + (mail["thread"][:12] or mid[2:])
    head = [f"id: {mid}", f"thread_id: {thread}", f"from: {_q(mail['from'])}", f"from_name: {_q(mail['from_name'])}",
            f"to: {_q(mail['to'])}", f"cc: {_q(mail['cc'])}", f"subject: {_q(mail['subject'])}", f"date: {mail['date']}",
            "lang: ja", f"status: {status}", f"source: {source}", f"folder: {_q(mail['folder'])}"] + ([f"kind: {_q(kind)}"] if kind else [])
    head += [f"{k}: {_q(v)}" for k, v in (extra or {}).items() if v]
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
            seen = _read_json(SEEN, {})
            mails = read_mails(app or _app(), s["folders"], now - timedelta(days=s["days"]), tz, s["max_per_run"],
                               set(seen), s["monitor_folders"], now - timedelta(days=s["monitor_days"]), s["exclude_folders"])
            status = "triage" if s["triage"] else "hold"
            num = _next_id()
            mails.sort(key=lambda m: m["date"])  # oldest first, so ids follow the arrival order
            for mail in mails:
                if mail["entry_id"] in seen:
                    continue
                if not sender_allowed(mail["from"], s["senders"]):
                    result["skipped"] += 1
                    continue
                mon = is_monitor(mail["folder"], s["monitor_folders"])
                mid = write_mail(mail, "monitor" if mon else status, num, alert_kind(mail["subject"]) if mon else "")
                num += 1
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


NOISE_TAGS = ("external", "外部", "外部メール", "ext")  # added by the mail gateway, not part of the alert


def alert_kind(subject: str) -> str:
    """Same kind of alert = same subject once reply prefixes, gateway tags, ids, numbers and dates are taken out.
    Tags such as [ERROR][win01] stay: they are what tells one alert from another."""
    s = (subject or "").strip()
    while True:  # leading "Re:" / "Fwd:" / "[External]" in any order
        t = re.sub(r"^((re|fw|fwd|転送|返信)\s*[:：]\s*)", "", s, flags=re.I)
        m = re.match(r"^[\[【]\s*([^\]】]*)\s*[\]】]\s*", t)
        if m and m.group(1).strip().lower() in NOISE_TAGS:
            t = t[m.end():]
        if t == s:
            break
        s = t
    s = re.sub(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{8,}(?![A-Za-z0-9])", "<id>", s)  # ids
    s = re.sub(r"\d+([:/.\-]\d+)*", "#", s)
    return re.sub(r"\s+", " ", s).strip()[:120] or "(件名なし)"


def _mask(s: str) -> str:
    """Hide what changes between two mails of the same alert: ids, numbers, times."""
    s = re.sub(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{8,}(?![A-Za-z0-9])", "<id>", s)
    s = re.sub(r"\d+([:/.,\-]\d+)*", "#", s)
    return re.sub(r"\s+", " ", s).strip()


# Labels monitoring tools put before the actual message ([検知内容] / 【障害内容】 / Message: ...)
VARIANT_LABELS = ("検知内容", "障害内容", "エラー内容", "エラーメッセージ", "メッセージ", "message", "details", "error")
_ERROR_LINE = (r"caused by\s*[:：]\s*(.+)", r"([\w.$]*(?:Exception|Error)\b.*)")
_JSON_KEYS = ("detail-type", "source", "eventTypeCode", "eventName", "errorCode", "state", "status")


def alert_variant(body: str) -> str:
    """What the body says went wrong, with ids and numbers taken out: splits one subject kind into
    the different errors behind it. "" when the body has nothing more than the subject."""
    lines = [l.strip() for l in (body or "").splitlines()]
    lines = [l for l in lines if l and not re.match(r"^(caution|注意)\b", l, re.I)][:200]
    # 1) JSON events (AWS SNS etc.): the type fields, not the ids
    for l in lines:
        if l.startswith("{"):
            try:
                data = json.loads(l)
            except ValueError:
                break
            detail = data.get("detail") if isinstance(data.get("detail"), dict) else {}
            parts = [str(src[k]) for k in _JSON_KEYS for src in (data, detail) if isinstance(src.get(k), (str, int))]
            if parts:
                return _mask(" / ".join(dict.fromkeys(parts)))[:100]
            break
    # 2) the first real line after a "message" label (inline value or the lines below);
    #    labels in VARIANT_LABELS order, so a forwarded 検知内容 beats the operator's 障害内容
    labelled = []
    for i, l in enumerate(lines):
        m = re.match(r"^[\[【]\s*([^\]】]+?)\s*[\]】]\s*(.*)$", l) or re.match(r"^([^:：]{2,20})\s*[:：]\s*(.*)$", l)
        if m and m.group(1).strip().lower() in VARIANT_LABELS:
            labelled.append((VARIANT_LABELS.index(m.group(1).strip().lower()), i, m))
    for _, i, m in sorted(labelled, key=lambda x: x[:2]):
        for cand in [m.group(2)] + lines[i + 1:i + 6]:
            cand = cand.strip()
            if re.match(r"^([\[【#]|-{2,})", cand) and cand != m.group(2):
                break  # next section
            text = re.sub(r"^(#\s*)+", "", _mask(cand))  # drop a leading date / time
            if cand and not cand.endswith((":", "：")) and re.search(r"[A-Za-z\u3040-\u9fff]{3}", text):
                return text[:100]
    # 3) an exception line
    for pat in _ERROR_LINE:
        for l in lines:
            m = re.search(pat, l)
            if m:
                return _mask(m.group(1))[:100]
    return ""


def status() -> dict[str, Any]:
    s = settings()
    return {"settings": s, "last": _read_json(STATUS, {}), "imported": len(_read_json(SEEN, {}))}


# ---------- open / reply in Outlook (the owner sends it; nothing is sent from here) ----------

def entry_id(mid: str) -> str:
    for eid, m in _read_json(SEEN, {}).items():
        if m == mid:
            return eid
    raise OutlookError(f"{mid} は Outlook から取り込んだメールではありません")


def _html(text: str) -> str:
    import html

    return "<div style=\"font-family:Meiryo UI,sans-serif;font-size:11pt\">" + "<br>".join(html.escape(ln) for ln in text.splitlines()) + "</div><br>"


OL_CATEGORY_RED = 1  # olCategoryColorRed
_categories_ready: set[str] = set()


def _ensure_category(ns, name: str) -> None:
    """A category Outlook does not know shows without colour: add it once, red."""
    if name in _categories_ready:
        return
    try:
        names = {ns.Categories.Item(i + 1).Name for i in range(ns.Categories.Count)}
        if name not in names:
            ns.Categories.Add(name, OL_CATEGORY_RED)
    except Exception:  # noqa: BLE001 - colour is a nicety; the category itself still works
        pass
    _categories_ready.add(name)


def _split_categories(value: str) -> list[str]:
    return [c.strip() for c in re.split(r"[,;、]", value or "") if c.strip()]


def mark_in_outlook(mid: str, read: bool = False, add_category: str = "", remove_category: str = "", app=None) -> bool:
    """Write the owner's decision back to the mail in Outlook: mark it read and/or add / remove a category.
    Returns False (never raises) when Outlook is closed or the mail moved: the app's own state is what counts."""
    if not (read or add_category or remove_category):
        return False
    try:
        eid = entry_id(mid)
        ns = (app or _app()).GetNamespace("MAPI")
        item = ns.GetItemFromID(eid)
        cats = _split_categories(str(item.Categories or ""))
        changed = False
        if read and item.UnRead:
            item.UnRead, changed = False, True
        if add_category and add_category not in cats:
            _ensure_category(ns, add_category)
            cats.append(add_category)
            changed = True
        if remove_category and remove_category in cats:
            cats.remove(remove_category)
            changed = True
        if changed:
            item.Categories = ", ".join(cats)
            item.Save()
        return True
    except Exception as exc:  # noqa: BLE001 - Outlook closed / mail moved or deleted
        log.info("Outlook write-back for %s skipped: %s", mid, exc)
        return False


def delete_in_outlook(mids: list[str], app=None) -> dict[str, list[str]]:
    """Delete imported mails in Outlook (item.Delete -> 削除済みアイテム, so the owner can still restore them).
    Mails Outlook no longer has (moved / already deleted) are listed in `missing`; the import map is kept so a mail
    is never imported again. Raises OutlookError when Outlook is not running (nothing is deleted then)."""
    by_mid = {m: eid for eid, m in _read_json(SEEN, {}).items()}
    ns = (app or _app()).GetNamespace("MAPI")
    done, missing = [], []
    for mid in mids:
        eid = by_mid.get(mid)
        if not eid:
            missing.append(mid)
            continue
        try:
            ns.GetItemFromID(eid).Delete()
            done.append(mid)
        except Exception as exc:  # noqa: BLE001 - moved or deleted by hand already
            log.info("Outlook delete of %s skipped: %s", mid, exc)
            missing.append(mid)
    return {"deleted": done, "missing": missing}


def open_in_outlook(mid: str, reply: bool = False, body: str = "", app=None) -> dict[str, Any]:
    """Show the mail in Outlook, or a reply window with `body` put above the quoted original (not sent)."""
    eid = entry_id(mid)
    try:
        item = (app or _app()).GetNamespace("MAPI").GetItemFromID(eid)
    except OutlookError:
        raise
    except Exception as exc:  # noqa: BLE001 - moved / deleted in Outlook
        raise OutlookError("Outlook にこのメールが見つかりません（移動・削除された可能性）") from exc
    if not reply:
        item.Display()
        return {"ok": True}
    r = item.Reply()
    if body.strip():
        h = str(r.HTMLBody or "")
        m = re.search(r"<body[^>]*>", h, re.I)
        r.HTMLBody = h[:m.end()] + _html(body) + h[m.end():] if m else _html(body) + h
    r.Display()
    return {"ok": True}
