"""A small tracker for requests to Nakama itself (what the owner asked for and where it stands).

Stored in workspace/dev/requests.json (git-ignored):
  [{id, text, status: open|partial|consult|done|hold|dropped, instruction, note, change, usage, created, updated,
    by, by_name, family}]
  instruction = the owner's direction for this item (answers to 要相談, priorities, "this is fine")
  change = what was changed and how (release note), usage = how to use it
  pr = the pull request(s) that resolved it, e.g. "#17" or "#17, #18" or URLs (shown as links)
  by / by_name = which login added it (owner | guest) and the name typed at login
  family = shown to the guest login too. Requests the guest adds are always family; the owner's own requests
  stay private unless the owner ticks them (so nothing personal or work-related reaches the family by default).
  The guest can use family requests fully (status, reply to the memo) but never sees or touches the others.
  attachments = stored file names (owner only) in workspace/dev/attachments/ under random names;
  files = [{name, kind, orig, size}] (original name is display-only metadata)
  triage = the requirements Claude wrote (devtriage.py): {summary, size, questions, spec, hash, at}
  turns = [{n, questions, answers, asked, answered}] deep-dive Q&A, one entry per round trip (Claude asks, the owner
  answers = 1 turn). Rows saved before this have none: turns() reads their triage questions + instruction as turn 1.
  research = a research memo (owner only, never sent to the guest login; shown in the row's detail form)
  impl = what the devbox did (devimpl.py): {state: queued|pr|merged|closed|failed, number, url, error, at}
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import secrets
from datetime import datetime
from typing import Any

from .config import WORKSPACE_DIR

FILE = WORKSPACE_DIR / "dev" / "requests.json"
ATTACH_DIR = WORKSPACE_DIR / "dev" / "attachments"
ATTACH_MAX_FILES = 5
ATTACH_MAX_BYTES = 8 * 1024 * 1024
IMAGE_EXTS = ("png", "jpg", "webp", "gif")
# Allow-list only. Executables, scripts, HTML and SVG are never accepted (they would run / render in a browser).
DOC_EXTS = ("pdf", "txt", "csv", "tsv", "md", "log", "json", "rtf", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
            "odt", "ods", "odp")
_ATTACH_NAME = re.compile(r"^[0-9a-f]{32}\.(" + "|".join(IMAGE_EXTS + DOC_EXTS) + r")$")
ATTACH_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif",
               "pdf": "application/pdf"}
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
STATUSES = ("open", "ready", "working", "review", "partial", "consult", "done", "hold", "dropped")
# ready = 着手OK (the owner approved the spec; only the owner sets it), working = the devbox is implementing,
# review = a draft PR waits for the owner's review (devimpl.py), consult = needs a decision,
# dropped = withdrawn by whoever asked


def load() -> list[dict[str, Any]]:
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [r for r in data if isinstance(r, dict) and r.get("id")] if isinstance(data, list) else []


def _save(rows: list[dict[str, Any]]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(FILE)


def for_family(rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """What the guest login may see: family requests only."""
    return [{k: v for k, v in r.items() if k not in ("attachments", "files", "research")}
            for r in (load() if rows is None else rows) if r.get("family")]


def _image_ext(raw: bytes) -> str:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    raise ValueError("画像は PNG / JPEG / WebP / GIF だけ添付できます")


def safe_orig_name(name: str) -> str:
    """The uploaded file name as display-only metadata: no directories, no .., no control characters."""
    base = re.split(r"[\\/]", str(name or ""))[-1]
    base = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "", base).replace("..", ".").strip(" .")
    return base[:80]


def _file_ext(raw: bytes, filename: str) -> str:
    """Extension for the stored file. Images are told by their bytes; others need an allowed extension that fits the bytes."""
    orig = safe_orig_name(filename)
    ext = orig.rpartition(".")[2].lower() if "." in orig else ""
    if not ext:
        return _image_ext(raw)  # a pasted image has no name
    if ext == "jpeg":
        ext = "jpg"
    if ext in IMAGE_EXTS:
        return _image_ext(raw)
    if ext not in DOC_EXTS:
        raise ValueError("この種類のファイルは添付できません（PDF・Word・Excel・PowerPoint・CSV・テキスト・画像など）")
    if ext == "pdf":
        ok = raw[:5] == b"%PDF-"
    elif ext == "rtf":
        ok = raw[:5] == b"{\\rtf"
    elif ext in ("docx", "xlsx", "pptx", "odt", "ods", "odp"):
        ok = raw[:4] == b"PK\x03\x04"
    elif ext in ("doc", "xls", "ppt"):
        ok = raw[:8] == _OLE
    else:
        ok = b"\x00" not in raw[:8192]
    if not ok:
        raise ValueError(f"ファイルの中身が .{ext} ではありません")
    return ext


def kind_of(name: str) -> str:
    ext = name.rpartition(".")[2]
    return "image" if ext in IMAGE_EXTS else "pdf" if ext == "pdf" else "file"


def _meta_path(name: str):
    return ATTACH_DIR / (name + ".meta.json")


def save_attachment(data: str, filename: str = "") -> str:
    """Store one base64 file (a data: URL is fine) under a random name; the type is checked from its bytes and an
    allowed extension. The original name is kept only as metadata beside it."""
    data = str(data or "")
    if data.startswith("data:"):
        data = data.partition(",")[2]
    too_big = f"ファイルが大きすぎます（1 件 {ATTACH_MAX_BYTES // 1048576} MB まで）"
    if len(data) > ATTACH_MAX_BYTES * 4 // 3 + 16:
        raise ValueError(too_big)
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("ファイルを読み取れませんでした") from None
    if not raw or len(raw) > ATTACH_MAX_BYTES:
        raise ValueError(too_big)
    name = f"{secrets.token_hex(16)}.{_file_ext(raw, filename)}"
    ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    (ATTACH_DIR / name).write_bytes(raw)
    _meta_path(name).write_text(json.dumps({"orig": safe_orig_name(filename), "size": len(raw)}, ensure_ascii=False),
                                encoding="utf-8")
    return name


def attachment_path(name: str):
    """The stored file for a name we generated; anything else (paths, ../) is refused."""
    name = str(name or "")
    if not _ATTACH_NAME.match(name):
        raise FileNotFoundError(name)
    path = ATTACH_DIR / name
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def file_info(name: str) -> dict[str, Any]:
    """{name, kind: image|pdf|file, orig, size} for a stored attachment (old image-only ones have no meta file)."""
    path = attachment_path(name)
    try:
        meta = json.loads(_meta_path(name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    orig = safe_orig_name(meta.get("orig", "")) if isinstance(meta, dict) else ""
    return {"name": name, "kind": kind_of(name), "orig": orig or name, "size": path.stat().st_size}


def files_of(row: dict[str, Any]) -> list[dict[str, Any]]:
    """The row's attachments as info dicts: `files` when present, else derived from the legacy `attachments` names."""
    saved = row.get("files")
    if isinstance(saved, list) and saved:
        return [f for f in saved if isinstance(f, dict) and f.get("name")]
    return [{"name": n, "kind": kind_of(str(n)), "orig": str(n), "size": 0} for n in row.get("attachments") or []]


def describe_files(row: dict[str, Any]) -> str:
    """Prompt text: file name / kind / size only. Contents are never included."""
    kinds = {"image": "画像", "pdf": "PDF", "file": "ファイル"}
    return "\n".join(f"- {f.get('orig') or f['name']}（{kinds.get(f.get('kind'), 'ファイル')}・{int(f.get('size') or 0) // 1024} KB）"
                     for f in files_of(row))


def add(text: str, status: str = "open", note: str = "", by: str = "owner", by_name: str = "",
        family: bool = False, attachments: list[str] | None = None) -> dict[str, Any]:
    text = text.strip()
    if not text:
        raise ValueError("要望が空です")
    if status not in STATUSES:
        raise ValueError(f"status は {STATUSES} のどれか")
    files = [str(n) for n in (attachments or [])]
    if len(files) > ATTACH_MAX_FILES:
        raise ValueError(f"添付は 1 件につき {ATTACH_MAX_FILES} 個までです")
    infos = []
    for n in files:
        try:
            infos.append(file_info(n))  # must be a file we stored
        except FileNotFoundError:
            raise ValueError("添付ファイルが見つかりません。もう一度添付してください") from None
    rows = load()
    now = datetime.now().isoformat(timespec="minutes")
    row = {"id": f"q{len(rows) + 1:03d}", "text": text[:1000], "status": status, "note": note[:1000],
           "created": now, "updated": now,
           "by": by if by in ("owner", "guest") else "owner", "by_name": str(by_name)[:40],
           "family": bool(family) or by == "guest"}
    if files:
        row["attachments"] = files  # legacy key (older rows only have it); `files` adds kind / name / size
        row["files"] = infos
    while any(r["id"] == row["id"] for r in rows):
        row["id"] = f"q{int(row['id'][1:]) + 1:03d}"
    rows.append(row)
    _save(rows)
    return row


def update(rid: str, status: str | None = None, note: str | None = None,
           change: str | None = None, usage: str | None = None, instruction: str | None = None,
           family: bool | None = None, guest: bool = False, pr: str | None = None) -> dict[str, Any]:
    """guest=True: the family login. It may change only family requests, and not which ones are family."""
    rows = load()
    row = next((r for r in rows if r["id"] == rid), None)
    if row is None or (guest and not row.get("family")):
        raise ValueError(f"unknown request: {rid}")  # the same answer as for a missing id: nothing leaks
    if guest and family is not None:
        raise PermissionError("家族に見せるかどうかは、オーナーだけが変えられます")
    if guest and status in ("ready", "working", "review"):
        raise PermissionError("着手OK・実装中・レビュー待ちにできるのはオーナーだけです")
    if status is not None:
        if status not in STATUSES:
            raise ValueError(f"status は {STATUSES} のどれか")
        row["status"] = status
    for key, value in (("note", note), ("change", change), ("usage", usage), ("instruction", instruction),
                       ("pr", pr)):
        if value is not None:
            row[key] = str(value)[:4000]
    if family is not None:
        row["family"] = bool(family)
    row["updated"] = datetime.now().isoformat(timespec="minutes")
    _save(rows)
    return row


def set_research(rid: str, memo: str) -> dict[str, Any]:
    """Store a research memo (owner only: for_family drops it). Rewriting identical text changes nothing."""
    rows = load()
    row = next((r for r in rows if r["id"] == rid), None)
    if row is None:
        raise ValueError(f"unknown request: {rid}")
    memo = str(memo)[:8000]
    if row.get("research") != memo:
        row["research"] = memo
        row["updated"] = datetime.now().isoformat(timespec="minutes")
        _save(rows)
    return row


def turns(row: dict[str, Any]) -> list[dict[str, Any]]:
    """The Q&A turns of a request. Old rows (no `turns`) read as turn 1: the stored questions and the 指示 as its answer."""
    saved = row.get("turns")
    if isinstance(saved, list) and saved:
        return [t for t in saved if isinstance(t, dict)]
    qs = [str(q) for q in ((row.get("triage") or {}).get("questions") or [])]
    if not qs:
        return []
    answer = str(row.get("instruction") or "").strip()
    return [{"n": 1, "questions": qs, "answers": [answer] + [""] * (len(qs) - 1),
             "asked": (row.get("triage") or {}).get("at", ""), "answered": row.get("updated", "") if answer else ""}]


def with_turns(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """For the page: each row with its turns filled in (nothing is written)."""
    return [r | {"turns": turns(r)} if turns(r) else r for r in rows]


AUTO_READY_FROM = ("open", "consult")  # 要件定義待ち／回答待ち. Anything further along (or hold/dropped) is never touched.
AUTO_READY_NOTE = "要件定義完了により自動で実装OK"


def requirements_done(row: dict[str, Any]) -> bool:
    """The latest triage has no open questions: none asked, or every question of every turn is answered."""
    triage = row.get("triage")
    if not isinstance(triage, dict) or not (triage.get("summary") or triage.get("spec")):
        return False
    if not triage.get("questions"):
        return True
    ts = turns(row)
    return bool(ts) and all(
        t.get("questions") and len(t.get("answers") or []) >= len(t["questions"])
        and all(str(a).strip() for a in t["answers"][:len(t["questions"])]) for t in ts)


def _answer_state(row: dict[str, Any]) -> str:
    """Identifies the current answered state, so the same one never auto-promotes twice."""
    ts = turns(row)
    said = "\n".join(str(a) for t in ts for a in (t.get("answers") or []))
    digest = hashlib.sha256(said.encode()).hexdigest()[:12]
    return f"{(row.get('triage') or {}).get('at', '')}#{len(ts)}#{digest}"


def _auto_ready(row: dict[str, Any]) -> bool:
    """Move a finished-requirements request to 着手OK (ready), once per answered state. Caller saves."""
    if row.get("status") not in AUTO_READY_FROM or not requirements_done(row):
        return False
    state = _answer_state(row)
    if row.get("auto_ready") == state:
        return False
    row["auto_ready"] = state
    row["status"] = "ready"
    row.setdefault("history", []).append({"at": datetime.now().isoformat(timespec="minutes"), "text": AUTO_READY_NOTE})
    return True


def answer_turn(rid: str, n: int, answers: list[str]) -> dict[str, Any]:
    """Save the answers (one per question) to turn n. Only the latest turn can be answered; older ones stay as they were."""
    rows = load()
    row = next((r for r in rows if r["id"] == rid), None)
    if row is None:
        raise ValueError(f"unknown request: {rid}")
    ts = turns(row)
    if not ts or int(n) != ts[-1].get("n"):
        raise ValueError("回答できるのは最新のターンだけです")
    last = ts[-1]
    size = len(last.get("questions") or [])
    cleaned = [str(a).strip()[:1000] for a in (answers or [])][:size]
    last["answers"] = cleaned + [""] * (size - len(cleaned))
    last["answered"] = datetime.now().isoformat(timespec="minutes") if any(cleaned) else ""
    row["turns"] = ts
    _auto_ready(row)
    row["updated"] = datetime.now().isoformat(timespec="minutes")
    _save(rows)
    return row


def set_triage(rid: str, triage: dict[str, Any]) -> dict[str, Any]:
    """Store Claude's requirements on a request. Questions -> 要相談; answered (no questions) -> back to オープン.
    New questions are appended as the next turn (old rows: turn 1 is made from the previous triage first)."""
    rows = load()
    row = next((r for r in rows if r["id"] == rid), None)
    if row is None:
        raise ValueError(f"unknown request: {rid}")
    ts = turns(row)
    new_qs = list(triage.get("questions") or [])
    if new_qs and not (ts and ts[-1].get("questions") == new_qs and not any(ts[-1].get("answers") or [])):
        ts.append({"n": (ts[-1].get("n", len(ts)) if ts else 0) + 1, "questions": new_qs,
                   "answers": [""] * len(new_qs), "asked": triage.get("at", ""), "answered": ""})
    if ts:
        row["turns"] = ts
    row["triage"] = triage
    if triage.get("questions") and row.get("status") in ("open", "partial"):
        row["status"] = "consult"
    elif not triage.get("questions") and row.get("status") == "consult":
        row["status"] = "open"
    _auto_ready(row)
    row["updated"] = datetime.now().isoformat(timespec="minutes")
    _save(rows)
    return row


def set_impl(rid: str, impl: dict[str, Any], status: str | None = None) -> dict[str, Any]:
    """Record the devbox's progress on a request (and optionally its status)."""
    rows = load()
    row = next((r for r in rows if r["id"] == rid), None)
    if row is None:
        raise ValueError(f"unknown request: {rid}")
    row["impl"] = {k: v for k, v in impl.items() if v not in (None, "")}
    if status:
        row["status"] = status
    row["updated"] = datetime.now().isoformat(timespec="minutes")
    _save(rows)
    return row
