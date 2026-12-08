"""q170: 「AI に聞く」 on each space's home, and 「調べ物」 (saved threads) per space.

- A question starts a thread; the answer is written in a background thread (the page polls the thread).
- Follow-up questions go to the same thread (the model sees the earlier turns).
- Personal / Family may search the web (WebSearch / WebFetch); Work never does (questions stay out of search engines).
- 保存 moves a thread from the home's 「最近」 list to the 調べ物 tab. In Family a thread can be shared with the
  family (the guest login sees shared Family threads, read-only).
- Threads live in workspace/askai/<id>.json (git-ignored). Nothing here logs the content.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import askai_out
from .config import WORKSPACE_DIR

DIR = WORKSPACE_DIR / "askai"
SPACES = ("work", "personal", "family")
WEB_SPACES = frozenset({"personal", "family"})
MODEL = "claude-opus-5-5"   # the default; Sonnet only when the owner picks it in the pull-down
MODELS = {"claude-opus-5-5": "Opus（標準・高性能）", "claude-sonnet-5-5": "Sonnet（速い・安い）"}
MAX_INPUT = 2000      # characters per question
HISTORY_TURNS = 8     # earlier turns given to the model
RECENT = 5            # unsaved threads shown on the home

SYSTEM = (
    "あなたはダッシュボードの「AI に聞く」欄の調べもの係です。日本語で、結論から簡潔に答えてください。\n"
    "- 回答は Markdown。複数の候補・選択肢を比べるときは表（| 列 | 列 |）にまとめる。\n"
    "- 手順は番号付きリスト。長くなる補足は最後に「補足」としてまとめる。\n"
    "- 分からないことは分からないと書き、推測なら推測と書く。\n"
)
WEB_NOTE = "- 必要なら Web 検索で最新情報を確かめ、使った情報源の URL を最後に「出典」として並べる。\n"
OUT_NOTE = ("- Excel・グラフ・ファイルを頼まれたら（または表が大きく保存向きなら）mcp__out__save_xlsx / save_chart / save_text で作る。"
            "図解は save_text で .svg を書く。作ったファイル名を回答の最後に「📎 ファイル」として並べる（画面にダウンロードボタンが出る）。\n")
WORK_NOTE = "- Web 検索は使えません（仕事の質問は外部の検索に出さない）。一般的な知識で答え、最新情報が要るならそう伝える。\n"

_lock = threading.Lock()
_ID = re.compile(r"^a\d{14}[0-9a-f]{4}$")


class AskError(ValueError):
    pass


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _path(tid: str) -> Path:
    if not _ID.match(tid or ""):
        raise AskError("不正な id です")
    return DIR / f"{tid}.json"


def _read(tid: str) -> dict[str, Any]:
    p = _path(tid)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AskError("見つかりません（削除された可能性があります）") from None


def _write(t: dict[str, Any]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    p = _path(t["id"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(20):  # Windows: replace fails while a reader (the page's poll) has the file open
        try:
            tmp.replace(p)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def _space(space: str) -> str:
    if space not in SPACES:
        raise AskError(f"space は {', '.join(SPACES)} のどれかです")
    return space


def _visible(t: dict[str, Any], guest: bool) -> bool:
    return not guest or (t.get("space") == "family" and bool(t.get("shared")))


def listing(space: str, guest: bool = False) -> dict[str, Any]:
    """The space's threads, newest first: saved ones (調べ物) and the latest unsaved ones (home's 最近)."""
    _space(space)
    rows = []
    for p in DIR.glob("a*.json") if DIR.exists() else []:
        try:
            t = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if t.get("space") == space and _visible(t, guest):
            rows.append(t)
    rows.sort(key=lambda t: t.get("updated", ""), reverse=True)
    head = lambda t: {k: t.get(k) for k in ("id", "title", "status", "saved", "shared", "updated", "created", "agent")} | {  # noqa: E731
        "model": t.get("model") or MODEL, "turns": len(t.get("turns") or []), "files": len(t.get("files") or []),
        "question": ((t.get("turns") or [{}])[0].get("text") or "")[:120]}
    return {"space": space, "web": space in WEB_SPACES, "max_input": MAX_INPUT, "models": MODELS, "model": MODEL,
            "styles": {k: v[0] for k, v in STYLES.items()},
            "saved": [head(t) for t in rows if t.get("saved")],
            "recent": [head(t) for t in rows if not t.get("saved")][:RECENT]}


def get(tid: str, guest: bool = False) -> dict[str, Any]:
    t = _read(tid)
    if not _visible(t, guest):
        raise PermissionError("共有されていません")
    return t


# q170 phase 3: answer templates (the owner picks one per question; "" = the model decides)
STYLES = {
    "table": ("比較表", "回答は比較表を中心に。候補を列、比べる観点を行にした Markdown の表を最初に置き、その下に結論（どれを選ぶとよいか）を 3 行以内で。"),
    "steps": ("手順", "回答は番号付きの手順で。各手順は 1 行、必要な準備・注意点は最後にまとめる。"),
    "share": ("共有用まとめ", "家族・チームにそのまま共有できる要約で。見出し 1 行、要点 3〜5 個の箇条書き、最後に「次にやること」。専門用語は避ける。"),
    "procon": ("メリット・デメリット", "メリットとデメリットを表（| 観点 | メリット | デメリット |）で整理し、最後に判断の目安を 2〜3 行で。"),
}


def ask(space: str, text: str, tid: str = "", by: str = "owner", model: str = "", agent: str = "",
        style: str = "") -> dict[str, Any]:
    """Add a question (new thread, or a follow-up) and start answering it in the background.

    model: one of MODELS (empty = the thread's model, or the default for a new thread). A follow-up keeps the
    thread's model unless another is picked. agent: a question to one agent (instructions + knowledge, no tools).
    """
    text = (text or "").strip()
    if not text:
        raise AskError("質問を書いてください")
    if len(text) > MAX_INPUT:
        raise AskError(f"質問は {MAX_INPUT} 文字までです")
    if model and model not in MODELS:
        raise AskError("使えないモデルです")
    if style and style not in STYLES:
        raise AskError("使えない回答の型です")
    with _lock:
        if tid:
            t = _read(tid)
            if t.get("status") == "thinking":
                raise AskError("前の質問に回答中です。終わってから続けてください")
            if model:
                t["model"] = model
        else:
            now = datetime.now()
            t = {"id": f"a{now:%Y%m%d%H%M%S}{secrets.token_hex(2)}", "space": _space(space), "title": text[:40],
                 "turns": [], "saved": False, "shared": False, "created": _now(), "by": by, "model": model or MODEL}
            if agent:
                t["agent"] = agent
        t["turns"].append({"role": "user", "text": text, "at": _now(), **({"style": style} if style else {})})
        t.update(status="thinking", error="", updated=_now())
        _write(t)
    threading.Thread(target=_answer, args=(t["id"],), daemon=True).start()
    return t


def _answer(tid: str) -> None:
    t = _read(tid)
    try:
        extra = {k: v for k, v in (("model", t.get("model") or MODEL), ("agent", t.get("agent") or "")) if v and v != MODEL}
        reply, cost = answer(t["space"], t["turns"], tid, **extra)  # only a non-default model / an agent is passed on
        err = ""
    except Exception as exc:  # noqa: BLE001 - the thread shows the error, the server keeps running
        reply, cost, err = "", 0.0, f"回答できませんでした: {exc}"
    with _lock:
        try:
            t = _read(tid)
        except AskError:
            return  # deleted while answering
        if reply:
            t["turns"].append({"role": "assistant", "text": reply, "at": _now()})
        t.update(status="error" if err else "done", error=err, updated=_now(), cost=round(t.get("cost", 0) + cost, 4))
        _write(t)
    if cost:
        try:
            from .state import record_cost
            # an agent's question is booked to that agent (a hand-off's cost is inside its caller's total)
            record_cost(t.get("agent") or "askai", datetime.now(), cost, 1, bool(err))
        except Exception:  # noqa: BLE001
            pass


def _prompt(turns: list[dict[str, Any]]) -> str:
    past, last = turns[:-1][-HISTORY_TURNS:], turns[-1]["text"]
    lines = [("質問: " if m["role"] == "user" else "あなたの回答: ") + m["text"] for m in past]
    style = STYLES.get(turns[-1].get("style") or "")
    how = f"\n\n（回答の型: {style[0]}。{style[1]}）" if style else ""
    return ("これまでのやり取り:\n" + "\n\n".join(lines) + "\n\n" if lines else "") + "質問: " + last + how


def _record_file(tid: str, path: Path) -> None:
    """A tool wrote a file: list it on the thread (a rewrite of the same name just refreshes its entry)."""
    with _lock:
        t = _read(tid)
        files = [f for f in t.get("files") or [] if f["name"] != path.name]
        files.append({"name": path.name, "size": path.stat().st_size, "at": _now(), "turn": len(t["turns"])})
        t["files"] = files
        _write(t)


def file_path(tid: str, name: str, guest: bool = False) -> Path:
    """A file of a thread, for download (the name must be one the thread lists)."""
    t = get(tid, guest=guest)
    if name not in {f["name"] for f in t.get("files") or []}:
        raise FileNotFoundError(name)
    p = askai_out.files_dir(DIR, tid) / name
    if not p.is_file():
        raise FileNotFoundError(name)
    return p


def _call_claude(space: str, turns: list[dict[str, Any]], tid: str = "", model: str = MODEL, agent: str = "") -> tuple[str, float]:
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    from .config import load_fleet
    from .runner import WEB_TOOLS, resolve_auth

    resolve_auth(load_fleet())
    web = space in WEB_SPACES
    tools = (list(WEB_TOOLS) if web else []) + (askai_out.OUT_TOOLS if tid else [])
    system = SYSTEM + (WEB_NOTE if web else WORK_NOTE) + (OUT_NOTE if tid else "")
    servers = {"out": askai_out.mcp_server(askai_out.files_dir(DIR, tid), lambda p: _record_file(tid, p))} if tid else {}
    subagents, agent_turns = None, 1
    if agent:  # a question to one agent: its instructions + knowledge; no file tools, nothing is written or run
        from claude_agent_sdk import AgentDefinition

        from . import agentdesk
        from .config import load_fleet as _fleet
        spec = _fleet().agents[agent]
        system, tools, servers, web = agentdesk.system_for(agent), [], {}, False
        if spec.web and space in WEB_SPACES:  # the search agent itself: web search / fetch only
            tools, agent_turns = list(WEB_TOOLS), spec.max_turns
        called = agentdesk.callable_agents(agent) if space in WEB_SPACES else []
        if called:  # hand-off: only the allow-listed agents, each with only its own tools (gurume holds no web tools)
            # A sub-agent can only get tools the session has, so the web tools are in the session too;
            # handoff_guard denies them to the caller itself (only a called agent, which has an agent_id, may search).
            tools, agent_turns = ["Agent"] + list(WEB_TOOLS), spec.max_turns
            subagents = {c: AgentDefinition(description=agentdesk.role_of(c), prompt=agentdesk.subagent_prompt(c),
                                            tools=list(WEB_TOOLS), model=_fleet().agents[c].model) for c in called}
    model = model if model in MODELS else MODEL

    trace = _open_trace(agent) if agent else None

    async def run() -> tuple[str, float]:
        with tempfile.TemporaryDirectory() as empty:  # an empty working directory: no files to read
            allowed = tools + (["Task"] if subagents else [])
            from claude_agent_sdk import HookMatcher
            hooks = {"PreToolUse": [HookMatcher(matcher=None, hooks=[handoff_guard(allowed=tuple(subagents))])]} if subagents else None
            options = ClaudeAgentOptions(model=model, system_prompt=system, tools=tools, allowed_tools=allowed, agents=subagents,
                                         permission_mode="dontAsk", cwd=empty, setting_sources=[],
                                         strict_mcp_config=True, mcp_servers=servers, hooks=hooks,
                                         max_turns=agent_turns if agent else (16 if (web or tid) else 1),
                                         extra_args={"no-session-persistence": None})
            text, cost = "", 0.0
            async for msg in query(prompt=_prompt(turns), options=options):
                if trace:
                    from .runner import _to_jsonable
                    trace.write(json.dumps(_to_jsonable(msg), ensure_ascii=False, default=str) + "\n")
                    trace.flush()
                if isinstance(msg, AssistantMessage):
                    if msg.parent_tool_use_id:
                        continue  # the called agent's own narration is not the answer; the caller reinterprets it
                    parts = [b.text for b in msg.content if isinstance(b, TextBlock)]
                    if parts:
                        text = "\n".join(parts)  # the last text is the answer (earlier ones narrate searching)
                elif isinstance(msg, ResultMessage):
                    cost = msg.total_cost_usd or 0.0
                    if msg.is_error and not text:
                        raise RuntimeError(f"Claude がエラーを返しました: {msg.subtype}")
            if not text:
                raise RuntimeError("回答が空でした")
            return text, cost

    try:
        return asyncio.run(run())
    finally:
        if trace:
            trace.close()


MAX_HANDOFFS = 2   # hand-offs (e.g. gurume -> research) per question; later ones are refused


def _deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def handoff_guard(limit: int = MAX_HANDOFFS, allowed: tuple[str, ...] = ()):
    """PreToolUse hook for a question with hand-offs.

    - Only the allow-listed agents may be called (no built-in general-purpose agent), and only `limit` times.
    - Web tools are for the called agent only: the hook input carries `agent_id` only inside a sub-agent,
      so the caller (which holds the owner's private data) never searches by itself.
    """
    used = {"n": 0}

    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        from .runner import WEB_TOOLS
        tool = input_data.get("tool_name")
        if tool in WEB_TOOLS:
            if input_data.get("agent_id"):
                return {}
            return _deny("自分では検索しない。検索は許可されたエージェントに Agent ツールで依頼してください。")
        if tool not in ("Agent", "Task"):
            return {}
        target = str((input_data.get("tool_input") or {}).get("subagent_type", ""))
        if allowed and target not in allowed:
            return _deny(f"依頼できるのは {'、'.join(allowed)} だけです。")
        used["n"] += 1
        if used["n"] <= limit:
            return {}
        return _deny("検索依頼の上限に達しました。これ以上は依頼せず、検索なしで分かる範囲で答え、「検索できなかった」旨を書いてください。")

    return guard


def _open_trace(agent: str):
    """A question to an agent leaves a run trace (logs/runs, git-ignored) so 思考の流れ can show the hand-off."""
    from .config import LOGS_DIR
    now = datetime.now()
    d = LOGS_DIR / "runs" / now.date().isoformat()
    d.mkdir(parents=True, exist_ok=True)
    return (d / f"{agent}-{now:%H%M%S}.jsonl").open("w", encoding="utf-8")


answer: Callable[..., tuple[str, float]] = _call_claude  # replaced in tests


def update(tid: str, *, saved: bool | None = None, shared: bool | None = None, title: str | None = None) -> dict[str, Any]:
    """Save to / take out of 調べ物, share with the family (Family only), rename."""
    with _lock:
        t = _read(tid)
        if saved is not None:
            t["saved"] = bool(saved)
        if shared is not None:
            if t["space"] != "family":
                raise AskError("家族への共有は Family の調べ物だけです")
            t["shared"] = bool(shared)
        if title is not None:
            title = title.strip()[:80]
            if not title:
                raise AskError("タイトルを書いてください")
            t["title"] = title
        t["updated"] = _now()
        _write(t)
    return t


def delete(tid: str) -> dict[str, Any]:
    with _lock:
        _path(tid).unlink(missing_ok=True)
        shutil.rmtree(askai_out.files_dir(DIR, tid), ignore_errors=True)
    return {"ok": True}
