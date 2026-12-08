"""御用聞き: takes the owner's memos (on a mail, for now) and passes them on to the whole system.

hear(text, source) stores the memo, then (in the background) asks Claude what it means for the system:
  - share:   one or two sentences every agent should know -> workspace/goyoukiki/shared.md, which prompt.py puts
             into every agent run ("オーナーからの共有メモ") and mailtriage puts into every mail judgement
  - devreq:  a change the owner wants in this app -> added to the 要望 tab (status open)
  - mail_rule: how mails like this should be judged -> a feedback event the mail learning picks up
The raw memo is shared at once (before Claude answers), so nothing waits on the model.
Everything is under workspace/ (git-ignored).
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
from datetime import datetime
from typing import Any

from .config import WORKSPACE_DIR

DIR = WORKSPACE_DIR / "goyoukiki"
NOTES = DIR / "notes.jsonl"   # every memo heard + what was done with it
SHARED = DIR / "shared.md"    # what every agent reads
SHARED_LINES = 60             # newest lines given to the agents
MODEL = "claude-opus-5-5"  # Work: Opus by default
_lock = threading.Lock()

SYSTEM_PROMPT = """あなたは「御用聞き」です。オーナーが書いたメモを読み、システム（複数の AI エージェントと業務アプリ）に
何を伝えるべきかを JSON だけで返します（前後に文章を書かない）。
{"share": "全エージェントが知っておくべきこと（1〜2 文。なければ空）",
 "devreq": "このアプリへの改善要望として起票すべき文（はっきり要望のときだけ。なければ空）",
 "mail_rule": "このメモから分かるメールの扱い方（例: この種類のアラートは〇〇が原因で、対応不要）。なければ空"}
メモが単なる事実の記録なら share だけを書く。推測で要望を作らない。"""


def _now() -> str:
    return datetime.now().isoformat(timespec="minutes")


def _append_shared(line: str) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    with SHARED.open("a", encoding="utf-8") as f:
        f.write(line.rstrip() + "\n")


def shared_block(limit: int = SHARED_LINES) -> str:
    """The newest shared lines (for agent prompts); empty when nothing was shared yet."""
    try:
        lines = [ln for ln in SHARED.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return ""
    return "\n".join(lines[-limit:])


def notes(limit: int = 50) -> list[dict[str, Any]]:
    try:
        rows = [json.loads(ln) for ln in NOTES.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, ValueError):
        return []
    return rows[-limit:][::-1]


def _save_note(row: dict[str, Any]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    with NOTES.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _ask(prompt: str) -> str:
    from .devtriage import _ask_claude

    text, _cost = asyncio.run(_ask_claude(prompt, system_prompt=SYSTEM_PROMPT, model=MODEL))
    return text


def digest(text: str, source: str, context: str = "", ask=None, on_rule=None) -> dict[str, Any]:
    """Ask Claude what the memo means, then act on it (shared line, 要望, mail rule)."""
    raw = (ask or _ask)(f"## メモの出どころ\n{source}\n\n## 関連する情報\n{context[:3000] or '（なし）'}\n\n## メモ\n{text}")
    m = re.search(r"\{.*\}", raw or "", re.S)
    d = json.loads(m.group(0)) if m else {}
    out = {k: str(d.get(k) or "").strip() for k in ("share", "devreq", "mail_rule")}
    with _lock:
        if out["share"] and out["share"] != text:
            _append_shared(f"- {_now()} [{source}] {out['share']}")
        if out["devreq"]:
            from . import devreq

            out["devreq_id"] = devreq.add(out["devreq"], note=f"御用聞き: {source} のメモから")["id"]
        if out["mail_rule"] and on_rule:
            on_rule(out["mail_rule"])
        _save_note({"at": _now(), "source": source, "text": text, **out})
    return out


def hear(text: str, source: str, context: str = "", on_rule=None, background: bool = True) -> dict[str, Any]:
    """A memo from the owner: shared right away as written, then digested by Claude in the background."""
    text = text.strip()
    if not text:
        return {}
    with _lock:
        _append_shared(f"- {_now()} [{source}] オーナーのメモ: {text.replace(chr(10), ' / ')}")
    if not background:
        return digest(text, source, context, on_rule=on_rule)

    def run():
        try:
            digest(text, source, context, on_rule=on_rule)
        except Exception as exc:  # noqa: BLE001 - the raw memo is already shared; log the miss
            _save_note({"at": _now(), "source": source, "text": text, "error": str(exc)})

    threading.Thread(target=run, daemon=True, name="goyoukiki").start()
    return {"shared": True}
