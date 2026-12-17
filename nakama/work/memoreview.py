"""q174: 議事メモレビュー — runs a Claude Code skill installed on this PC (default: meeting-memo-review) from the
定例資料 tab, with a conversation window under the result.

- The skill is read from the user's skill folder at run time (fleet.yaml `memo_review.skill`, default
  ~/.claude/skills/meeting-memo-review). Nothing of it is copied into this repository.
- SKILL.md is the system prompt; the model may Read the skill's other files (reference, examples) itself.
- Reads: the skill folder, the meeting decks' folders (fleet.yaml `deck_prep`), the folder of a file the user
  passed, plus what the dashboard chat may read. Edits / writes: only the deck folders and the passed file's folder.
  `.env` files never. Enforced by a PreToolUse hook, not by the prompt.
- Sessions live in workspace/memoreview/<id>.json; the answer is written in a background thread (the page polls).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..config import WORKSPACE_DIR, load_fleet

DIR = WORKSPACE_DIR / "memoreview"
DEFAULT_SKILL = "~/.claude/skills/meeting-memo-review"
DEFAULT_MODEL = "claude-opus-5-5"  # careful Japanese proofreading: Opus by default (fleet.yaml memo_review.model)
READ_TOOLS = ["Read", "Glob", "Grep"]
WRITE_TOOLS = ["Edit", "Write"]
MAX_INPUT = 30000
HISTORY_TURNS = 8
_lock = threading.Lock()
_ID = re.compile(r"^m\d{14}[0-9a-f]{4}$")
_running: set[str] = set()


class ReviewError(ValueError):
    pass


def config() -> dict[str, Any]:
    raw = getattr(load_fleet(), "memo_review", None) or {}
    return raw if isinstance(raw, dict) else {}


def skill_dir() -> Path:
    return Path(os.path.expanduser(str(config().get("skill") or DEFAULT_SKILL)))


def skill() -> dict[str, Any]:
    """The installed skill: name, description and its instructions (SKILL.md without the front matter)."""
    d = skill_dir()
    try:
        text = (d / "SKILL.md").read_text(encoding="utf-8")
    except OSError:
        return {"ok": False, "dir": str(d), "error": f"スキルが見つかりません: {d / 'SKILL.md'}（fleet.yaml の memo_review.skill）"}
    meta, body = {}, text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if m:
        body = text[m.end():]
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip('"')
    files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file() and p.name != "SKILL.md")[:50]
    return {"ok": True, "dir": str(d), "name": meta.get("name") or d.name, "description": meta.get("description", ""),
            "body": body, "files": files}


def _deck_roots() -> list[Path]:
    out = []
    for s in getattr(load_fleet(), "deck_prep", None) or []:
        if isinstance(s, dict) and s.get("dir"):
            out.append(Path(os.path.expanduser(str(s["dir"]))).resolve())
    return out


def _under(target: Path, base: Path) -> bool:
    return target == base or base in target.parents


def check(tool: str, raw: str, extra_root: str = "") -> str | None:
    """Denial reason for one tool call, or None (pure apart from the config; tested)."""
    from .. import chat

    if not raw and tool in WRITE_TOOLS:
        return "書き込み先のパスがありません"
    target = Path(raw).expanduser().resolve() if raw else None
    if target is not None and target.name.casefold().startswith(".env"):
        return ".env は扱えません"
    writable = _deck_roots() + ([Path(extra_root).resolve()] if extra_root else [])
    if tool in WRITE_TOOLS:
        return None if any(_under(target, b) for b in writable) else "書き込めるのは定例資料のフォルダと、渡したファイルのフォルダだけです"
    if tool.startswith("mcp__docx__"):
        return None  # the docx tools check their own path (see _docx_server)
    if tool in READ_TOOLS:
        if target is not None and any(_under(target, b) for b in writable + [skill_dir().resolve()]):
            return None
        return chat.check_read(raw, tool)
    return f"{tool} は使えません"


def _hook(extra_root: str):
    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        args = input_data.get("tool_input") or {}
        name, target = input_data.get("tool_name", ""), str(args.get("file_path") or args.get("path") or "")
        reason = check(name, target, extra_root)
        if not reason and name in WRITE_TOOLS:
            try:
                backup(target)  # the original is kept before Write / Edit change it
            except OSError as exc:
                reason = f"退避ファイルを作れなかったので書き込みません: {exc}"
        if reason:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": reason}}
        return {}
    return guard


# ---------- sessions ----------

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _path(sid: str) -> Path:
    if not _ID.match(sid or ""):
        raise ReviewError("不正な id です")
    return DIR / f"{sid}.json"


def get(sid: str) -> dict[str, Any]:
    try:
        return json.loads(_path(sid).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ReviewError("見つかりません") from None


def _write(s: dict[str, Any]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    p = _path(s["id"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(20):  # Windows: replace fails while the page's poll has the file open
        try:
            tmp.replace(p)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def listing() -> dict[str, Any]:
    rows = []
    for p in DIR.glob("m*.json") if DIR.exists() else []:
        try:
            s = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows.append({k: s.get(k) for k in ("id", "title", "status", "updated", "file")} | {"turns": len(s.get("turns") or [])})
    rows.sort(key=lambda r: r.get("updated") or "", reverse=True)
    sk = skill()
    return {"skill": {k: sk.get(k) for k in ("ok", "name", "description", "dir", "error", "files")},
            "sessions": rows[:20], "max_input": MAX_INPUT, "deck_roots": [str(p) for p in _deck_roots()]}


def status() -> dict[str, Any]:
    """For the dashboard's job list."""
    rows = listing()["sessions"]
    last = rows[0] if rows else {}
    return {"running": bool(_running), "last": last.get("updated") or "", "error": "" if skill()["ok"] else skill()["error"],
            "count": len(rows)}


def ask(text: str, sid: str = "", file: str = "") -> dict[str, Any]:
    """Start a review (memo text and / or a file path) or continue a session; answered in the background."""
    text, file = (text or "").strip(), (file or "").strip().strip('"')
    if not text and not file:
        raise ReviewError("議事メモを貼るか、ファイルのパスを入れてください")
    if len(text) > MAX_INPUT:
        raise ReviewError(f"{MAX_INPUT} 文字までです")
    if file and not sid:
        f = Path(os.path.expanduser(file))
        if not f.is_file():
            raise ReviewError(f"ファイルがありません: {file}")
        if f.name.casefold().startswith(".env"):
            raise ReviewError(".env は扱えません")
    if not skill()["ok"]:
        raise ReviewError(skill()["error"])
    with _lock:
        if sid:
            s = get(sid)
            if s.get("status") == "thinking":
                raise ReviewError("回答中です。終わってから続けてください")
        else:
            now = datetime.now()
            title = Path(file).name if file else text.splitlines()[0][:40]
            s = {"id": f"m{now:%Y%m%d%H%M%S}{secrets.token_hex(2)}", "title": title, "file": file, "turns": [], "created": _now()}
        prompt = text if sid else _first_prompt(text, file)
        s["turns"].append({"role": "user", "text": prompt, "at": _now()})
        s.update(status="thinking", error="", updated=_now())
        _write(s)
    threading.Thread(target=_answer, args=(s["id"],), daemon=True).start()
    return s


def _first_prompt(text: str, file: str) -> str:
    parts = ["次の議事メモをレビューしてください（スキルの手順と出力フォーマットどおりに）。"]
    if file:
        parts.append(f"ファイル: {file}（Read で読むこと）")
    if text:
        parts.append("議事メモ本文:\n" + text)
    return "\n\n".join(parts)


def _answer(sid: str) -> None:
    s = get(sid)
    _running.add(sid)
    try:
        reply, cost = answer(s["turns"], str(Path(os.path.expanduser(s["file"])).parent) if s.get("file") else "")
        err = ""
    except Exception as exc:  # noqa: BLE001 - shown in the window, the server keeps running
        reply, cost, err = "", 0.0, f"失敗しました: {exc}"
    finally:
        _running.discard(sid)
    with _lock:
        try:
            s = get(sid)
        except ReviewError:
            return
        if reply:
            s["turns"].append({"role": "assistant", "text": reply, "at": _now()})
        s.update(status="error" if err else "done", error=err, updated=_now(), cost=round(s.get("cost", 0) + cost, 4))
        _write(s)
    if cost:
        try:
            from ..state import record_cost
            record_cost("memoreview", datetime.now(), cost, 1, bool(err))
        except Exception:  # noqa: BLE001
            pass


def _system() -> str:
    sk = skill()
    files = "\n".join(f"- {sk['dir']}/{f}" for f in sk["files"])
    return (f"あなたは Claude Code のスキル「{sk['name']}」を実行しています。以下がスキルの指示です。\n\n{sk['body']}\n\n"
            f"スキルの付属ファイル（必要に応じて Read で読む。reference や examples の参照指示があれば必ず読む）:\n{files}\n\n"
            "Word（.docx）は Read では読めないので mcp__docx__read_docx で読み、直すときは mcp__docx__edit_docx を使う"
            "（自動で退避ファイルを作る。直した所は既定でピンクのハイライト）。"
            "PowerPoint（.pptx）も Read では読めないので mcp__docx__read_pptx で読む（スライド番号順の文字・表・ノート）。"
            "議事メモを投影資料から更新するときは、同じフォルダの .pptx をこれで読んでから書く。"
            "Write / Edit で既存のファイルを書き換えると、元のファイルは自動で退避される（退避先を答えに書く）。"
            "ファイルの編集・書き込みは、利用者が明示的に頼んだときだけ行う（先に何をどう変えるか示す）。日本語で答える。")


DOCX_TOOLS = ["mcp__docx__read_docx", "mcp__docx__edit_docx", "mcp__docx__read_pptx"]
BACKUP_DIR = DIR / "backup"  # originals before any change (Word edits and Write / Edit); kept, never pruned


def backup(path: str) -> Path | None:
    """Copy an existing file into BACKUP_DIR before it is changed (name_退避_YYYYmmdd-HHMMSS.ext). None if it is new."""
    src = Path(path).expanduser()
    if not src.is_file():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dst = BACKUP_DIR / f"{src.stem}_退避_{datetime.now():%Y%m%d-%H%M%S}{src.suffix}"
    shutil.copy2(src, dst)
    return dst


def _docx_server(extra_root: str):
    """read_docx / edit_docx for Word files, with the same read / write rules as the other tools."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    from . import docx_tools

    def ok(text: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}]}

    def err(text: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "is_error": True}

    async def read(args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path", ""))
        reason = check("Read", path, extra_root)
        if reason:
            return err(reason)
        try:
            return ok(await asyncio.to_thread(docx_tools.read_docx, path))
        except Exception as exc:  # noqa: BLE001 - reported to the model
            return err(f"読めませんでした: {exc}")

    async def edit(args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path", ""))
        reason = check("Write", path, extra_root)
        if reason:
            return err(reason)
        try:
            r = await asyncio.to_thread(docx_tools.edit_docx, path, list(args.get("edits") or []), BACKUP_DIR)
        except Exception as exc:  # noqa: BLE001
            return err(f"直せませんでした（何も書き込んでいません）: {exc}")
        return ok(json.dumps(r, ensure_ascii=False))

    async def read_ppt(args: dict[str, Any]) -> dict[str, Any]:
        path = str(args.get("path", ""))
        reason = check("Read", path, extra_root)
        if reason:
            return err(reason)
        try:
            return ok(await asyncio.to_thread(docx_tools.read_pptx, path))
        except Exception as exc:  # noqa: BLE001 - reported to the model
            return err(f"読めませんでした: {exc}")

    t_ppt = tool("read_pptx", "PowerPoint(.pptx) を読む。スライド番号順に文字・表（| 区切りの行）・ノート。図やグラフの中身は読めない。",
                 {"path": str})(read_ppt)
    t_read = tool("read_docx", "Word(.docx) を読む。段落番号つき、ハイライトは [[yellow:…]] [[pink:…]]、箇条書きは「•」。",
                  {"path": str})(read)
    t_edit = tool("edit_docx", "Word(.docx) を直す（Windows）。自動で退避ファイルを作る。edits=[{para, old, new, highlight}] で"
                  "段落 para の old を new に置換、{after, text, highlight} で段落 after の後に追加。highlight は pink(既定)/green/yellow/none。"
                  "old は read_docx で読んだとおりの文字列（[[ ]] の印は含めない）。", {"path": str, "edits": list})(edit)
    return create_sdk_mcp_server("docx", tools=[t_read, t_edit, t_ppt])


def _call_claude(turns: list[dict[str, Any]], extra_root: str = "") -> tuple[str, float]:
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, HookMatcher, ResultMessage, TextBlock, query

    from ..runner import resolve_auth

    resolve_auth(load_fleet())
    past, last = turns[:-1][-HISTORY_TURNS:], turns[-1]["text"]
    lines = [("利用者: " if m["role"] == "user" else "あなた: ") + m["text"] for m in past]
    prompt = ("これまでのやり取り:\n" + "\n\n".join(lines) + "\n\n" if lines else "") + "利用者: " + last
    tools = READ_TOOLS + WRITE_TOOLS + DOCX_TOOLS

    async def run() -> tuple[str, float]:
        options = ClaudeAgentOptions(
            model=str(config().get("model") or DEFAULT_MODEL), system_prompt=_system(), tools=tools, allowed_tools=tools,
            permission_mode="dontAsk", cwd=str(skill_dir()), setting_sources=[], strict_mcp_config=True,
            mcp_servers={"docx": _docx_server(extra_root)},
            max_turns=24, hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[_hook(extra_root)])]},
            extra_args={"no-session-persistence": None})
        text, cost = "", 0.0
        async for msg in query(prompt=prompt, options=options):
            if isinstance(msg, AssistantMessage):
                parts = [b.text for b in msg.content if isinstance(b, TextBlock)]
                if parts:
                    text = "\n".join(parts)
            elif isinstance(msg, ResultMessage):
                cost = msg.total_cost_usd or 0.0
                if msg.is_error and not text:
                    raise RuntimeError(f"Claude がエラーを返しました: {msg.subtype}")
        if not text:
            raise RuntimeError("回答が空でした")
        return text, cost

    return asyncio.run(run())


answer: Callable[..., tuple[str, float]] = _call_claude  # replaced in tests


def delete(sid: str) -> dict[str, Any]:
    with _lock:
        _path(sid).unlink(missing_ok=True)
    return {"ok": True}
