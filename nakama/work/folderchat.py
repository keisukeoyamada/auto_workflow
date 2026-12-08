"""Claude Code inside a work folder, from the WBS page: the same as opening the folder in VS Code.

- Each turn runs in a hidden child process (`python -m nakama folder-turn <fid>`) with cwd = the work folder and the
  same settings Claude Code uses there (~/.claude, the folder's CLAUDE.md and .claude/). A restart of this app does not
  lose the conversation: Claude Code itself keeps it in ~/.claude/projects/<folder>/<session>.jsonl.
- So sessions started in VS Code show up here and can be continued, and sessions started here can be resumed in
  VS Code (Claude Code: past conversations).
- 作業メモ.md in the folder is the shared work memo: the owner writes in it from the WBS page, Claude reads it first
  and updates it at the end of each turn (CLAUDE.md says so, so VS Code sessions do the same).
- Claude may read anything, but write only inside the work folder (a PreToolUse guard). Shell commands only when
  fleet.yaml folder_chat.allow_bash is true.

  workspace/folderchat/<fid>.json  {"folder", "prompt", "sid", "running", "started", "error", "session"}
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import WORKSPACE_DIR, load_fleet

log = logging.getLogger(__name__)
DIR = WORKSPACE_DIR / "folderchat"
PROJECTS = Path.home() / ".claude" / "projects"
MEMO_NAME = "作業メモ.md"
DEFAULT_MODEL = "claude-opus-5-5"
STALE_SECONDS = 30 * 60
FID_RE = re.compile(r"[0-9a-f]{6,40}")
READ_TOOLS = ["Read", "Glob", "Grep", "TodoWrite", "WebSearch", "WebFetch"]
WRITE_TOOLS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]

MEMO_TEMPLATE = """# 作業メモ

オーナーと Claude が一緒に書くメモ。新しいことは各見出しの下に足す（日付つき）。

## 決まったこと

## やったこと

## 次にやること

## 気になっていること・確認待ち
"""

CLAUDE_MD_SECTION = f"""
## 作業メモ（{MEMO_NAME}）
- 作業を始める前に {MEMO_NAME} を読む（オーナーの書き込みもここにある）
- 作業の区切りで {MEMO_NAME} を更新する: 決まったこと・やったこと・次にやること・確認待ち（日付つきで足す。オーナーの文は消さない）
"""

APPEND_SYSTEM = f"""この会話はオーナーのダッシュボード（WBS のページ）から送られています。作業フォルダは cwd です。
- 最初に {MEMO_NAME} と README.md を読み、依頼と経緯を踏まえて答える
- 作業の区切りで {MEMO_NAME} を更新する（決まったこと・やったこと・次にやること・確認待ち。日付つき。オーナーの文は消さない）
- ファイルを書けるのはこの作業フォルダの中だけ
- 答えは日本語で簡潔に"""


def settings() -> dict[str, Any]:
    raw = dict(getattr(load_fleet(), "folder_chat", None) or {})
    return {"model": str(raw.get("model") or DEFAULT_MODEL), "allow_bash": bool(raw.get("allow_bash"))}


def _state_path(fid: str) -> Path:
    if not FID_RE.fullmatch(fid or ""):
        raise ValueError("WBS の id が不正です")
    return DIR / f"{fid}.json"


def _read(fid: str) -> dict[str, Any]:
    try:
        return json.loads(_state_path(fid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(fid: str, data: dict[str, Any]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = _state_path(fid).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_state_path(fid))


def folder_of(fid: str) -> Path:
    from . import wbs

    return wbs.by_id(fid).parent


def project_dir(folder: Path) -> Path | None:
    """Claude Code's session folder for a cwd: every character that is not a letter or digit becomes '-'."""
    want = re.sub(r"[^A-Za-z0-9]", "-", str(folder)).lower()
    if not PROJECTS.is_dir():
        return None
    return next((p for p in PROJECTS.iterdir() if p.is_dir() and p.name.lower() == want), None)


def ensure_files(folder: Path) -> Path:
    """作業メモ.md (created if missing) and the memo rule in the folder's CLAUDE.md (added once)."""
    memo = folder / MEMO_NAME
    if not memo.exists():
        memo.write_text(MEMO_TEMPLATE, encoding="utf-8")
    cm = folder / "CLAUDE.md"
    text = cm.read_text(encoding="utf-8") if cm.exists() else "# この作業フォルダについて\n"
    if MEMO_NAME not in text:
        cm.write_text(text.rstrip("\n") + "\n" + CLAUDE_MD_SECTION, encoding="utf-8")
    return memo


# ---------- sessions (read straight from Claude Code's own logs) ----------

SOURCE = {"claude-vscode": "VS Code", "claude-desktop": "デスクトップ", "cli": "ターミナル", "sdk-py": "アプリ", "sdk-ts": "アプリ"}


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


TAG_RE = re.compile(r"<(ide_[a-z_]+|system-reminder|command-[a-z-]+|local-command-[a-z-]+)>.*?</\1>", re.S)


def _user_text(content: Any) -> str:
    """What the owner typed: editor context (<ide_...>) and reminders taken out; tool results are not user text."""
    return TAG_RE.sub("", _text_of(content)).strip()


def _brief(block: dict[str, Any]) -> str:
    args = block.get("input") or {}
    target = args.get("file_path") or args.get("path") or args.get("pattern") or args.get("command") or args.get("url") or ""
    return f"{block.get('name', '')} {Path(str(target)).name if args.get('file_path') else str(target)[:80]}".strip()


def messages(path: Path, limit: int = 400) -> list[dict[str, str]]:
    """One session as chat lines: user text, Claude's text, and a short line per tool use."""
    out: list[dict[str, str]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        msg = d.get("message") or {}
        if d.get("type") == "user" and not d.get("isMeta") and not d.get("isSidechain"):
            text = _user_text(msg.get("content"))
            if text and not text.startswith("<"):
                out.append({"role": "user", "text": text, "at": str(d.get("timestamp", ""))})
        elif d.get("type") == "assistant" and not d.get("isSidechain"):
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and str(b.get("text", "")).strip():
                    out.append({"role": "assistant", "text": b["text"].strip(), "at": str(d.get("timestamp", ""))})
                elif b.get("type") == "tool_use":
                    out.append({"role": "tool", "text": _brief(b), "at": str(d.get("timestamp", ""))})
    return out[-limit:]


def sessions(folder: Path) -> list[dict[str, Any]]:
    """Every Claude Code session of this folder (VS Code, terminal or this app), newest first."""
    pdir = project_dir(folder)
    if not pdir:
        return []
    out = []
    for f in pdir.glob("*.jsonl"):
        title, source = "", ""
        try:
            with f.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    source = source or SOURCE.get(str(d.get("entrypoint", "")), "")
                    if d.get("type") == "user" and not d.get("isMeta"):
                        t = _user_text((d.get("message") or {}).get("content"))
                        if t and not t.startswith("<"):
                            title = t
                            break
        except OSError:
            continue
        if not title:
            continue
        st = f.stat()
        out.append({"sid": f.stem, "title": title[:80], "source": source or "?",
                    "updated": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="minutes"), "mtime": st.st_mtime})
    return sorted(out, key=lambda s: -s["mtime"])


def view(fid: str, sid: str = "") -> dict[str, Any]:
    _state_path(fid)  # validates the id
    if sid and sid != "__new" and not re.fullmatch(r"[0-9A-Za-z-]{1,60}", sid):
        raise ValueError("会話の id が不正です")
    folder = folder_of(fid)
    memo = ensure_files(folder)
    st = _read(fid)
    running = bool(st.get("running")) and time.time() - float(st.get("started_ts") or 0) < STALE_SECONDS
    lst = sessions(folder)
    starting_new = running and not st.get("sid") and not st.get("session")  # a new conversation, id not known yet
    sid = "" if sid == "__new" or (not sid and starting_new) else (sid or st.get("session") or (lst[0]["sid"] if lst else ""))
    pdir = project_dir(folder)
    msgs = messages(pdir / f"{sid}.jsonl") if pdir and sid else []
    return {"folder": str(folder), "memo": memo.read_text(encoding="utf-8"), "memo_name": MEMO_NAME,
            "sessions": [{k: v for k, v in s.items() if k != "mtime"} for s in lst], "sid": sid, "messages": msgs,
            "running": running, "pending": st.get("prompt", "") if running else "", "error": st.get("error", "")}


def save_memo(fid: str, text: str) -> dict[str, Any]:
    folder = folder_of(fid)
    (folder / MEMO_NAME).write_text(str(text).replace("\r\n", "\n"), encoding="utf-8")
    return {"ok": True}


def send(fid: str, text: str, sid: str = "") -> dict[str, Any]:
    """Queue one message and start the child that answers it (sid = continue that session; "" = a new one)."""
    from ..spawn import spawn_nakama

    text = str(text or "").strip()
    if not text:
        raise ValueError("メッセージが空です")
    st = _read(fid)
    if st.get("running") and time.time() - float(st.get("started_ts") or 0) < STALE_SECONDS:
        raise ValueError("前のメッセージに回答中です。終わってから送ってください")
    folder = folder_of(fid)
    ensure_files(folder)
    _write(fid, {"folder": str(folder), "prompt": text[:20000], "sid": sid, "running": True, "error": "",
                 "started_ts": time.time(), "session": sid})
    spawn_nakama(["folder-turn", fid])
    return {"ok": True}


# ---------- the child process ----------

def _inside(path: str, folder: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(folder.resolve())
    except (OSError, ValueError):
        return False


def _guard(folder: Path):
    async def hook(input_data, tool_use_id, context):  # noqa: ARG001 - SDK hook signature
        name = input_data.get("tool_name", "")
        args = input_data.get("tool_input") or {}
        target = args.get("file_path") or args.get("notebook_path") or ""
        if name in WRITE_TOOLS and target and not _inside(target, folder):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": f"書き込めるのは作業フォルダ（{folder}）の中だけです"}}
        return {}
    return hook


async def _turn(fid: str) -> None:
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, ResultMessage, SystemMessage, query

    from ..state import record_cost

    st = _read(fid)
    folder = Path(st["folder"])
    s = settings()
    tools = READ_TOOLS + WRITE_TOOLS + (["Bash"] if s["allow_bash"] else [])
    options = ClaudeAgentOptions(
        model=s["model"], cwd=str(folder),
        setting_sources=["user", "project", "local"],       # the same CLAUDE.md / .claude settings as VS Code
        system_prompt={"type": "preset", "preset": "claude_code", "append": APPEND_SYSTEM},
        allowed_tools=tools, permission_mode="dontAsk", max_turns=60, resume=st.get("sid") or None,
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[_guard(folder)])]},
        stderr=lambda line: log.debug("[folder-chat cli] %s", line),
    )
    async for msg in query(prompt=st["prompt"], options=options):
        if isinstance(msg, SystemMessage) and (msg.data or {}).get("session_id"):
            cur = _read(fid)
            cur["session"] = msg.data["session_id"]  # the screen can follow the new session at once
            _write(fid, cur)
        elif isinstance(msg, ResultMessage):
            record_cost("folder-chat", datetime.now().astimezone(), msg.total_cost_usd or 0.0, msg.num_turns, msg.is_error)
            cur = _read(fid)
            cur["session"] = msg.session_id or cur.get("session", "")
            _write(fid, cur)


def run_turn(fid: str) -> int:
    """Entry point of `python -m nakama folder-turn <fid>`."""
    from ..runner import resolve_auth

    code = 0
    try:
        resolve_auth(load_fleet())
        asyncio.run(_turn(fid))
    except Exception as exc:  # noqa: BLE001 - shown on the WBS page
        log.exception("folder chat turn failed")
        cur = _read(fid)
        cur["error"] = f"Claude の呼び出しに失敗しました: {exc}"
        _write(fid, cur)
        code = 1
    cur = _read(fid)
    cur["running"] = False
    _write(fid, cur)
    return code
