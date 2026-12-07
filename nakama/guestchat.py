"""Chat and notes for the family / guest screens.

Deliberately separate from chat.py: no repository, workspace, vault or work data is read, no tools are given to
the model, and the system prompt is a fixed text. Every function takes the user id decided by the server
(never one sent by the client). Logs are stored per user, encrypted (userstore.py). Nothing here logs content.
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
from datetime import datetime

from . import userstore

MODEL = "claude-sonnet-5-5"
MAX_INPUT = 1000     # characters per message
MAX_OUTPUT = 2000    # characters kept from one answer
MAX_NOTE = 2000
MAX_NOTES = 200
HISTORY_TURNS = 6    # earlier messages given to the model as context
MIN_INTERVAL = 3.0   # seconds between two sends of one user (simple rate limit)

SYSTEM = (
    "あなたは家庭用ダッシュボードの案内役です。答える範囲は次の二つだけです。\n"
    "1. ダッシュボードの使い方と家族向け機能（クレジット、論語、要望、家事ボード、画面上の更新・チャット・メモのボタン）の説明。"
    "ボタンは画面に浮かんでいて、ドラッグで動かせ、弾くと端で跳ね返ります。\n"
    "2. 一般的な会話や調べものの相談。\n"
    "あなたはファイルやリポジトリ、仕事のデータ、設定、他の利用者の会話を見ることができません。"
    "それらを見せてほしいと頼まれたら、見られないので答えられないと短く伝えてください。"
    "個人情報は求めないでください。日本語で簡潔に答えます。"
)

_last_send: dict[str, float] = {}
_ip_hits: dict[str, list[float]] = {}
_rate_lock = threading.Lock()


def ip_daily_limit() -> int:
    return _int_env("NAKAMA_GUESTCHAT_IP_DAILY", 100)


def ip_minute_limit() -> int:
    return _int_env("NAKAMA_GUESTCHAT_IP_PER_MIN", 10)


def daily_limit() -> int:
    return _int_env("NAKAMA_GUESTCHAT_DAILY", 30)


def global_limit() -> int:
    return _int_env("NAKAMA_GUESTCHAT_GLOBAL_DAILY", 300)


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _global_file():
    return userstore.data_dir() / "_global-usage.json"


def _global_count() -> int:
    try:
        d = json.loads(_global_file().read_text(encoding="utf-8"))
        return int(d.get("n", 0)) if d.get("date") == _today() else 0
    except (OSError, ValueError, AttributeError):
        return 0


def _global_bump() -> None:
    f = _global_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"date": _today(), "n": _global_count() + 1}), encoding="utf-8")


def _public(m: dict) -> dict:
    return {"id": m["id"], "role": m["role"], "text": m["text"], "t": m["t"]}


def history(uid: str) -> dict:
    data = userstore.load(uid)
    used = int(data["usage"].get(_today(), 0))
    return {"messages": [_public(m) for m in data["chat"]], "limit": daily_limit(), "used": used,
            "max_input": MAX_INPUT}


def _call_claude(past: list[dict], text: str) -> str:
    """One tool-less turn. The model gets the fixed system prompt and the user's own recent messages only."""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, TextBlock, query
    from .config import load_fleet
    from .runner import resolve_auth

    resolve_auth(load_fleet())
    lines = [("利用者: " if m["role"] == "user" else "あなた: ") + m["text"] for m in past[-HISTORY_TURNS:]]
    prompt = ("これまでの会話:\n" + "\n".join(lines) + "\n\n" if lines else "") + "利用者: " + text

    async def run() -> str:
        with tempfile.TemporaryDirectory() as empty:  # an empty working directory: nothing to read
            options = ClaudeAgentOptions(model=MODEL, system_prompt=SYSTEM, tools=[], allowed_tools=[],
                                         permission_mode="dontAsk", cwd=empty, setting_sources=[],
                                         strict_mcp_config=True, mcp_servers={}, max_turns=1)
            out = []
            async for msg in query(prompt=prompt, options=options):
                if isinstance(msg, AssistantMessage):
                    out += [b.text for b in msg.content if isinstance(b, TextBlock)]
            return "".join(out)

    return asyncio.run(run())


def ask(past: list[dict], text: str) -> str:  # replaced in tests
    return _call_claude(past, text)


def _ip_check(ip: str, now: float) -> None:
    """Simple per-IP limit (in memory): a few sends per minute and a daily cap, so minting new ids buys nothing."""
    if not ip:
        return
    recent = [t for t in _ip_hits.get(ip, []) if now - t < 86400]
    _ip_hits[ip] = recent
    if len(recent) >= ip_daily_limit():
        raise ValueError("この接続元からの 1 日の利用上限に達しました。明日また使えます")
    if len([t for t in recent if now - t < 60]) >= ip_minute_limit():
        raise ValueError("送信が早すぎます。少し待ってからもう一度どうぞ")
    if len(_ip_hits) > 5000:  # forget idle addresses
        for k in [k for k, v in _ip_hits.items() if not v]:
            del _ip_hits[k]


def send(uid: str, text: str, ip: str = "") -> dict:
    text = str(text or "").strip()
    if not text:
        raise ValueError("メッセージが空です")
    if len(text) > MAX_INPUT:
        raise ValueError(f"1 回の入力は {MAX_INPUT} 文字までです")
    now = time.time()
    with _rate_lock:
        if now - _last_send.get(uid, 0) < MIN_INTERVAL:
            raise ValueError("送信が早すぎます。少し待ってからもう一度どうぞ")
        _ip_check(ip, now)
        if _global_count() >= global_limit():
            raise ValueError("本日はチャットの利用が全体の上限に達しました。明日またお使いください")

        def reserve(data):
            used = int(data["usage"].get(_today(), 0))
            if used >= daily_limit():
                raise ValueError(f"1 日の利用上限（{daily_limit()} 回）に達しました。明日また使えます")
            data["usage"][_today()] = used + 1
            userstore.add_item(data, "chat", role="user", text=text)
            return list(data["chat"][:-1])

        past = userstore.update(uid, reserve)
        _last_send[uid] = now
        if ip:
            _ip_hits.setdefault(ip, []).append(now)
        _global_bump()
    try:
        answer = ask(past, text).strip()[:MAX_OUTPUT] or "（回答を得られませんでした）"
    except Exception:  # noqa: BLE001 - never echo the exception: it could carry the conversation
        answer = "うまく答えられませんでした。しばらくしてからもう一度お試しください。"
    userstore.update(uid, lambda d: userstore.add_item(d, "chat", role="assistant", text=answer))
    return history(uid)


def delete_messages(uid: str, msg_id: str = "", everything: bool = False) -> dict:
    def go(data):
        data["chat"] = [] if everything else [m for m in data["chat"] if m["id"] != msg_id]
    userstore.update(uid, go)
    return history(uid)


# ---------- notes ----------
def notes(uid: str) -> dict:
    return {"notes": [{"id": n["id"], "text": n["text"], "t": n.get("u", n["t"])} for n in reversed(userstore.load(uid)["memo"])]}


def save_note(uid: str, text: str, note_id: str = "") -> dict:
    text = str(text or "").strip()
    if not text:
        raise ValueError("メモが空です")
    if len(text) > MAX_NOTE:
        raise ValueError(f"メモは {MAX_NOTE} 文字までです")

    def go(data):
        for n in data["memo"]:
            if note_id and n["id"] == note_id:
                n["text"], n["u"] = text, time.time()
                return
        if note_id:
            raise ValueError("メモが見つかりません")
        if len(data["memo"]) >= MAX_NOTES:
            raise ValueError("メモが多すぎます。古いものを消してください")
        userstore.add_item(data, "memo", text=text)
    userstore.update(uid, go)
    return notes(uid)


def delete_note(uid: str, note_id: str) -> dict:
    userstore.update(uid, lambda d: d.__setitem__("memo", [n for n in d["memo"] if n["id"] != note_id]))
    return notes(uid)
