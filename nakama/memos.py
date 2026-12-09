"""Quick memos beyond plain text: photos, later additions (追記) and an AI proofread (添削).

Same for Work and Personal (each space has its own workspace/memos). Files:
  workspace/memos/<stem>.md          the memo (front matter + body); photos are lines like ![写真](images/<name>)
  workspace/memos/images/<name>      the photos (random names; type checked from the bytes)
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import re
import secrets
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import WORKSPACE_DIR, load_fleet

MEMOS_DIR = WORKSPACE_DIR / "memos"
IMAGES_DIR = MEMOS_DIR / "images"
STEM_RE = re.compile(r"\d{8}-\d{6}")
IMAGE_RE = re.compile(r"[0-9a-f]{24}\.(png|jpg|webp|gif)")
IMAGE_LINE_RE = re.compile(r"^!\[[^\]]*\]\(images/([0-9a-f]{24}\.(?:png|jpg|webp|gif))\)\s*$", re.M)
MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGES = 6
MAX_TEXT = 20000
REVIEW_MODEL = "claude-opus-5-5"
REVIEW_PROMPT = """あなたは走り書きメモの清書担当です。渡されたメモを、意味を変えずに読みやすく直してください。
- 誤字・脱字・変換ミスを直し、箇条書きや改行で整理する。事実（固有名詞・数字・日付・英文）は変えない・足さない
- 「![写真](images/...)」の行はそのまま同じ位置に残す
- 直したメモの本文だけを返す（前置き・説明・コードブロックの囲みは書かない）"""


def _now() -> datetime:
    return datetime.now(ZoneInfo(load_fleet().timezone))


def _ext(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    raise ValueError("写真は PNG / JPEG / WebP / GIF だけです")


def save_image(data: str) -> str:
    """One photo as base64 (a data: URL is fine) -> its stored name."""
    data = str(data or "").partition(",")[2] if str(data or "").startswith("data:") else str(data or "")
    if len(data) > MAX_IMAGE_BYTES * 4 // 3 + 16:
        raise ValueError(f"写真が大きすぎます（1 枚 {MAX_IMAGE_BYTES // 1048576} MB まで）")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("写真を読み取れませんでした") from None
    if not raw:
        raise ValueError("写真が空です")
    name = f"{secrets.token_hex(12)}.{_ext(raw)}"
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    (IMAGES_DIR / name).write_bytes(raw)
    return name


def image_lines(images: list[str]) -> str:
    """Store the photos and return their Markdown lines (empty string for none)."""
    if len(images) > MAX_IMAGES:
        raise ValueError(f"写真は 1 回 {MAX_IMAGES} 枚までです")
    return "\n".join(f"![写真](images/{save_image(d)})" for d in images)


def image_path(name: str) -> Path:
    """A stored photo by the name we generated; anything else (paths, ../) is refused."""
    if not IMAGE_RE.fullmatch(str(name or "")):
        raise FileNotFoundError(name)
    path = IMAGES_DIR / name
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def _memo_path(stem: str) -> Path:
    if not STEM_RE.fullmatch(stem or ""):
        raise ValueError("bad memo id")
    path = MEMOS_DIR / f"{stem}.md"
    if not path.exists():
        raise FileNotFoundError(stem)
    return path


def _split(text: str) -> tuple[str, str]:
    m = re.match(r"^(---\r?\n.*?\r?\n---\r?\n?)", text, re.S)
    return (m.group(1), text[m.end():]) if m else ("", text)


def append(stem: str, text: str, images: list[str] | None = None) -> dict:
    """追記: add text / photos below the memo with a timestamp line. The memo keeps its status."""
    text = (text or "").strip()
    pics = image_lines(images or [])
    if not text and not pics:
        raise ValueError("追記する内容がありません")
    path = _memo_path(stem)
    old = path.read_text(encoding="utf-8")
    block = "\n".join(x for x in (text, pics) if x)
    new = old.rstrip("\n") + f"\n\n**追記 {_now():%m/%d %H:%M}**\n{block}\n"
    if len(new) > MAX_TEXT + 2000:
        raise ValueError("メモが長すぎます（2 万字まで）")
    path.write_text(new, encoding="utf-8")
    return {"memo": stem}


def _ask(prompt: str, system: str) -> str:
    from .devtriage import _ask_claude

    text, _cost = asyncio.run(_ask_claude(prompt, system_prompt=system, model=REVIEW_MODEL))
    return text


def proofread(text: str, ask=None) -> dict:
    """AI 添削: a cleaned-up version of the text. Nothing is saved; the owner adopts it (replace) or not."""
    text = (text or "").strip()
    if not text:
        raise ValueError("添削する内容がありません")
    if len(text) > MAX_TEXT:
        raise ValueError("長すぎます（2 万字まで）")
    out = (ask or _ask)(text, REVIEW_PROMPT).strip()
    out = re.sub(r"^```[a-z]*\n|\n```$", "", out).strip()
    if not out:
        raise ValueError("添削の結果が空でした。もう一度どうぞ")
    # a photo line the model dropped is put back at the end, so no photo is ever lost
    lost = [n for n in IMAGE_LINE_RE.findall(text) if n not in out]
    if lost:
        out += "\n" + "\n".join(f"![写真](images/{n})" for n in lost)
    return {"text": out}


def replace_body(stem: str, body: str) -> dict:
    """Save an edited body (e.g. the adopted 添削). The front matter is kept; photos left out are kept at the end."""
    body = (body or "").strip()
    if not body:
        raise ValueError("本文が空です")
    if len(body) > MAX_TEXT:
        raise ValueError("メモが長すぎます（2 万字まで）")
    path = _memo_path(stem)
    head, old = _split(path.read_text(encoding="utf-8"))
    lost = [n for n in IMAGE_LINE_RE.findall(old) if n not in body]
    if lost:
        body += "\n" + "\n".join(f"![写真](images/{n})" for n in lost)
    path.write_text(head + body + "\n", encoding="utf-8")
    return {"memo": stem}


TRASH_DIR = MEMOS_DIR / "trash"


def archive(stem: str, on: bool = True) -> dict:
    """アーカイブ: hidden from the list (shown again with 処理済みも表示). on=False puts it back as done -> new."""
    path = _memo_path(stem)
    text = path.read_text(encoding="utf-8")
    status = "archived" if on else "new"
    if re.search(r"^status:.*$", text, re.M):
        text = re.sub(r"^status:.*$", f"status: {status}", text, count=1, flags=re.M)
    else:
        text = f"---\nstatus: {status}\n---\n" + text
    path.write_text(text, encoding="utf-8")
    return {"memo": stem, "status": status}


def delete(stem: str) -> dict:
    """削除: move the memo (and its photos) to workspace/memos/trash/ - out of every list, but not gone for good."""
    path = _memo_path(stem)
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    for name in IMAGE_LINE_RE.findall(path.read_text(encoding="utf-8")):
        pic = IMAGES_DIR / name
        if pic.is_file():
            (TRASH_DIR / "images").mkdir(exist_ok=True)
            pic.replace(TRASH_DIR / "images" / name)
    path.replace(TRASH_DIR / path.name)
    return {"memo": stem, "deleted": True}
