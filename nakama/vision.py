"""Ask Claude about one image (a board photo, a timesheet screenshot): one call, no tools, reply as text."""
from __future__ import annotations

import base64
import json
import re
from typing import Any

from .config import ROOT, load_fleet

DEFAULT_MODEL = "claude-opus-5-5"  # small print and handwriting: the stronger model


async def ask_image(image: bytes, media_type: str, prompt: str, system: str, model: str = "") -> tuple[str, float]:
    """Returns (reply text, cost in USD). The image goes inline as an image block (streaming input)."""
    return await ask_files([(image, media_type)], prompt, system, model)


async def ask_files(files: list[tuple[bytes, str]], prompt: str, system: str, model: str = "") -> tuple[str, float]:
    """Several images and/or PDFs (bytes, media type) in one question; PDFs go as document blocks."""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    from .runner import resolve_auth

    resolve_auth(load_fleet())
    options = ClaudeAgentOptions(
        system_prompt=system, model=model or DEFAULT_MODEL,
        tools=[], allowed_tools=[], permission_mode="dontAsk", max_turns=1, cwd=str(ROOT),
        setting_sources=[], extra_args={"no-session-persistence": None},
    )

    async def messages():
        yield {"type": "user", "session_id": "", "parent_tool_use_id": None,
               "message": {"role": "user", "content": [
                   *({"type": "document" if mt == "application/pdf" else "image",
                      "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(raw).decode()}}
                     for raw, mt in files),
                   {"type": "text", "text": prompt}]}}

    text, cost = "", 0.0
    async for message in query(prompt=messages(), options=options):
        if isinstance(message, AssistantMessage):
            parts = [b.text for b in message.content if isinstance(b, TextBlock)]
            if parts:
                text = "\n".join(parts)
        elif isinstance(message, ResultMessage):
            cost = message.total_cost_usd or 0.0
            if message.is_error:
                raise RuntimeError(f"Claude がエラーを返しました: {message.subtype}")
    return text, cost


async def ask_text(prompt: str, system: str, model: str = "") -> tuple[str, float]:
    """One text-only question (no tools). Returns (reply text, cost in USD)."""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    from .runner import resolve_auth

    resolve_auth(load_fleet())
    options = ClaudeAgentOptions(
        system_prompt=system, model=model or DEFAULT_MODEL,
        tools=[], allowed_tools=[], permission_mode="dontAsk", max_turns=1, cwd=str(ROOT),
        setting_sources=[], extra_args={"no-session-persistence": None},
    )
    text, cost = "", 0.0
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, AssistantMessage):
            parts = [b.text for b in message.content if isinstance(b, TextBlock)]
            if parts:
                text = "\n".join(parts)
        elif isinstance(message, ResultMessage):
            cost = message.total_cost_usd or 0.0
            if message.is_error:
                raise RuntimeError(f"Claude がエラーを返しました: {message.subtype}")
    return text, cost


def parse_json_reply(text: str) -> dict[str, Any]:
    """The JSON object in Claude's reply (tolerates a ```json fence)."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("読み取り結果が JSON ではありませんでした")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        raise ValueError(f"読み取り結果の JSON が壊れていました: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("読み取り結果の形が想定と違いました")
    return data
