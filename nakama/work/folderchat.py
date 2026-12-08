"""Claude Code inside a work folder, from the WBS page: the same as opening the folder in VS Code.

- Each turn runs in a hidden child process (`python -m nakama folder-turn <fid>`) with cwd = the work folder and the
  same settings Claude Code uses there (~/.claude, the folder's CLAUDE.md and .claude/). A restart of this app does not
  lose the conversation: Claude Code itself keeps it in ~/.claude/projects/<folder>/<session>.jsonl.
- So sessions started in VS Code show up here and can be continued, and sessions started here can be resumed in
  VS Code (Claude Code: past conversations).
- 作業メモ.md in the folder is the shared work memo: the owner writes in it from the WBS page, Claude reads it first
  and updates it at the end of each turn (CLAUDE.md says so, so VS Code sessions do the same).
- Claude may read anything, but write only inside the work folder (a PreToolUse guard). Shell commands
  (PowerShell / Bash) wait for the owner: the command shows on the WBS page with 実行する / やめる (can_use_tool),
  up to ASK_TIMEOUT; fleet.yaml folder_chat.allow_bash: true runs them without asking.

  workspace/folderchat/<fid>.json  {"folder", "prompt", "sid", "running", "started", "error", "session"}
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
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
ASK_TIMEOUT = 15 * 60      # how long a command waits for 実行する / やめる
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
- WBS（このフォルダの *_WBS.xlsx）の日付・状態・担当・備考は mcp__wbs__wbs_rows で読み、mcp__wbs__wbs_set で変える
  （Excel ファイルを直接書き換えない。変更は画面に「未転記」で出て、アプリが Excel に転記・変更履歴を残す）
- コマンド（PowerShell / Bash）はオーナーが画面で確認してから実行される。何をするか description に一言書く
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
    """Atomic replace. On Windows the rename fails while another process (the page polling the state) has the file
    open, so it is retried for a few seconds; the tmp name is per process so two writers never share one."""
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = _state_path(fid).with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    for i in range(50):
        try:
            tmp.replace(_state_path(fid))
            return
        except PermissionError:
            time.sleep(0.1 + 0.02 * i)
    tmp.replace(_state_path(fid))  # last try: raise if it still fails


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
            "running": running, "pending": st.get("prompt", "") if running else "", "error": st.get("error", ""),
            "ask": st.get("ask") if running else None}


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
        p = Path(path)
        return (p if p.is_absolute() else folder / p).resolve().is_relative_to(folder.resolve())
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


WBS_TOOLS = ["mcp__wbs__wbs_rows", "mcp__wbs__wbs_set"]
_last_wbs_tools: tuple = ()  # the two tools of the last server made (tests call their handlers)


def _wbs_server(fid: str):
    """The folder's WBS through the app's own safe path: edits are staged (pending, shown on the page), the app
    copies them into Excel with a change-log row and a backup. Claude never writes the .xlsx itself."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    from . import wbs

    def text(t, err=False):
        return {"content": [{"type": "text", "text": t}], **({"is_error": True} if err else {})}

    async def rows(args: dict[str, Any]) -> dict[str, Any]:
        try:
            data = wbs.parse(wbs.by_id(fid))
        except Exception as exc:  # noqa: BLE001 - told to the model
            return text(f"WBS を読めませんでした: {exc}", True)
        out = []
        for sh in data["sheets"]:
            for r in sh["rows"]:
                if r["parent"]:
                    out.append(f"[{sh['name']}] {r['no']} {r['title']}")
                    continue
                out.append(f"[{sh['name']}] {r['no']}\t{r['title']}\t担当={r['owner']}\t開始={r['start']}\t終了={r['end']}"
                           f"\t状態={r['status']}\t実績開始={r['actual_start']}\t実績完了={r['actual_end']}\t備考={r['note']}")
        return text("\n".join(out) or "作業行がありません")

    async def set_cell(args: dict[str, Any]) -> dict[str, Any]:
        no, field, value = str(args.get("no", "")).strip(), str(args.get("field", "")).strip(), str(args.get("value", "")).strip()
        try:
            data = wbs.parse(wbs.by_id(fid))
            hit = next(((sh, r) for sh in data["sheets"] for r in sh["rows"] if r["no"] == no and not r["parent"]), None)
            if not hit:
                return text(f"WBS 番号 {no} の作業行がありません（mcp__wbs__wbs_rows で確認）", True)
            sh, r = hit
            res = wbs.stage(fid, sh["name"], r["row"], field, value, str(args.get("reason") or "Claude（作業フォルダの会話）"), expected_no=no)
        except Exception as exc:  # noqa: BLE001 - told to the model
            return text(f"変えられませんでした: {exc}", True)
        return text(f"{no} の {wbs.LABELS.get(field, field)} を「{value}」にしました（画面に未転記で表示・Excel への転記はアプリが行う。未転記 {res.get('pending', 0)} 件）")

    fields = "、".join(f"{k}={v}" for k, v in wbs.LABELS.items())
    global _last_wbs_tools
    _last_wbs_tools = (
        tool("wbs_rows", "このフォルダの WBS の行（WBS 番号・タスク・担当・予定開始/終了・状態・実績・備考）をタブ区切りで返す", {})(rows),
        tool("wbs_set", f"WBS の 1 セルを変える。field は {fields}。日付は YYYY-MM-DD、状態は 未着手/進行中/完了 など Excel と同じ言葉。"
             "reason に理由（変更履歴に残る）", {"no": str, "field": str, "value": str, "reason": str})(set_cell))
    return create_sdk_mcp_server("wbs", tools=list(_last_wbs_tools))


def _ask_owner(fid: str):
    """can_use_tool: put the request on the WBS page and wait for 実行する / やめる (the screen writes the answer)."""
    from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

    async def ask(tool_name, tool_input, context):  # noqa: ARG001 - SDK signature
        ask_id = f"a{int(time.time() * 1000)}"
        cmd = str(tool_input.get("command") or tool_input.get("file_path") or json.dumps(tool_input, ensure_ascii=False))[:4000]
        cur = _read(fid)
        cur["ask"] = {"id": ask_id, "tool": tool_name, "command": cmd, "description": str(tool_input.get("description") or "")[:300],
                      "at": datetime.now().isoformat(timespec="seconds")}
        cur.pop("answer", None)
        _write(fid, cur)
        t0 = time.time()
        while time.time() - t0 < ASK_TIMEOUT:
            await asyncio.sleep(1)
            ans = _read(fid).get("answer") or {}
            if ans.get("id") == ask_id:
                cur = _read(fid)
                cur.pop("ask", None)
                cur.pop("answer", None)
                _write(fid, cur)
                if ans.get("allow"):
                    return PermissionResultAllow()
                return PermissionResultDeny(message="オーナーが実行しないことにしました。" + str(ans.get("note") or ""))
        cur = _read(fid)
        cur.pop("ask", None)
        _write(fid, cur)
        return PermissionResultDeny(message=f"{ASK_TIMEOUT // 60} 分待っても確認されなかったので実行していません")
    return ask


def answer(fid: str, ask_id: str, allow: bool, note: str = "") -> dict[str, Any]:
    """The owner's 実行する / やめる for the command waiting on the WBS page."""
    cur = _read(fid)
    if (cur.get("ask") or {}).get("id") != ask_id:
        raise ValueError("その確認はもう終わっています（画面を更新してください）")
    cur["answer"] = {"id": ask_id, "allow": bool(allow), "note": str(note or "")[:300]}
    _write(fid, cur)
    return {"ok": True}


async def _turn(fid: str) -> None:
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, ResultMessage, SystemMessage, query

    from ..state import record_cost

    st = _read(fid)
    folder = Path(st["folder"])
    s = settings()
    tools = READ_TOOLS + WRITE_TOOLS + WBS_TOOLS + (["Bash", "PowerShell"] if s["allow_bash"] else [])
    options = ClaudeAgentOptions(
        can_use_tool=_ask_owner(fid),                        # anything not pre-approved (commands) asks on the WBS page
        mcp_servers={"wbs": _wbs_server(fid)},
        model=s["model"], cwd=str(folder),
        setting_sources=["user", "project", "local"],       # the same CLAUDE.md / .claude settings as VS Code
        system_prompt={"type": "preset", "preset": "claude_code", "append": APPEND_SYSTEM},
        allowed_tools=tools, permission_mode="default", max_turns=60, resume=st.get("sid") or None,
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
