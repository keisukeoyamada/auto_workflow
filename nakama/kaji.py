"""Household chore whiteboard (dashboard tab 「家事」). Optional; off unless fleet.yaml `kaji.enabled`.

The real board at home: rows = chores, columns = Mon..Sun, then a "Done" column.
- A "K" / "Y" written in a cell = that person did that chore that day (no time).
- A numbered magnet = minutes spent. After the Sunday settlement all magnets sit in the Done column, so
  only the per-person total is known (`done_magnets` / `minutes_total`), not the split per chore.
- A magnet left on the board = planned but not done (`unfinished`).

Each week is one JSON file (workspace/kaji/weeks/<monday>.json, same schema as the old 家事可視化 folder)
plus an optional photo (workspace/kaji/photos/<monday>.jpg). All of workspace/ is git-ignored.
Claude can read the photo and fill in the board (one call, no tools, the image is sent inline).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import ROOT, WORKSPACE_DIR, load_fleet

log = logging.getLogger(__name__)

DIR = WORKSPACE_DIR / "kaji"
DAYS = ["M", "T", "W", "T2", "F", "S", "S2"]  # Mon..Sun as written on the board (T / S appear twice)
DAY_LABEL = {"M": "月", "T": "火", "W": "水", "T2": "木", "F": "金", "S": "土", "S2": "日"}
DEFAULT_MEMBERS = [{"key": "K", "label": "kei", "color": "green"}, {"key": "Y", "label": "yuka", "color": "pink"}]
DEFAULT_TASKS = ["ゴミ(燃える)", "ゴミ(ビン・カン)", "ゴミ(ペット・古紙)", "料理", "食後の片付け",
                 "せんたく(干しこみ)", "せんたく(取り込み)", "洗面所のそうじ", "トイレそうじ", "部屋の片付け", "買い物"]
DEFAULT_MODEL = "claude-opus-5-5"  # handwriting on a photo: the stronger model misreads less
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_TASKS, MAX_ENTRIES, MAX_MINUTES = 40, 400, 600

_lock = threading.Lock()
_read_lock = threading.Lock()


# ---------- config & files ----------

def config() -> dict[str, Any]:
    cfg = getattr(load_fleet(), "kaji", None) or {}
    return cfg if isinstance(cfg, dict) else {}


def enabled() -> bool:
    return bool(config().get("enabled"))


def _require_enabled() -> dict[str, Any]:
    cfg = config()
    if not cfg.get("enabled"):
        raise PermissionError("家事ボードは無効です（fleet.yaml の kaji.enabled を true に）")
    return cfg


def members() -> list[dict[str, str]]:
    """Exactly two people; `key` is the letter written on the board (K / Y)."""
    raw = config().get("members") or []
    out = []
    for i, d in enumerate(DEFAULT_MEMBERS):
        m = raw[i] if i < len(raw) and isinstance(raw[i], dict) else {}
        out.append({"key": d["key"], "label": str(m.get("label") or d["label"]), "color": str(m.get("color") or d["color"])})
    return out


def _week_ok(ws: str) -> str:
    """A week is named by its Monday (YYYY-MM-DD). Any other day is rejected so files never drift."""
    try:
        d = date.fromisoformat(str(ws))
    except ValueError as exc:
        raise ValueError(f"週の指定が不正です: {ws!r}（YYYY-MM-DD）") from exc
    if d.weekday() != 0:
        raise ValueError(f"{ws} は月曜日ではありません（週は月曜始まり）")
    return d.isoformat()


def _path(ws: str):
    return DIR / "weeks" / f"{_week_ok(ws)}.json"


def _photo_path(ws: str):
    """The stored photo of a week (jpg or png), or None."""
    for ext in ("jpg", "png"):
        p = DIR / "photos" / f"{_week_ok(ws)}.{ext}"
        if p.exists():
            return p
    return None


def _write(path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)  # atomic: a reader never sees half a file


def _load(ws: str) -> dict[str, Any]:
    path = _path(ws)
    if not path.exists():
        raise FileNotFoundError(f"{ws} の週はまだありません")
    return json.loads(path.read_text(encoding="utf-8"))


def _all_weeks() -> list[dict[str, Any]]:
    out = []
    for p in sorted((DIR / "weeks").glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            log.warning("kaji: skipped unreadable %s", p.name)
    return sorted(out, key=lambda w: w.get("week_start", ""))


# ---------- aggregation ----------

def _people(field: str) -> list[str]:
    return [p.strip() for p in str(field).split(",") if p.strip()]


def aggregate(w: dict[str, Any]) -> dict[str, Any]:
    """Counts and minutes per person. Minutes come from the Done column when it was recorded (the
    settled board), else from magnets still on cells; never both (that would count them twice)."""
    counts: dict[str, int] = defaultdict(int)
    minutes: dict[str, int] = defaultdict(int)
    by_task: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for e in w.get("entries", []):
        for p in _people(e.get("person", "")):
            counts[p] += 1
            by_task[e.get("task", "")][p] += 1
            by_day[e.get("day", "")][p] += 1
            minutes[p] += int(e.get("minutes") or 0)
    source = "entries"
    done = w.get("done_magnets") or {}
    total = w.get("minutes_total") or {}
    if any(done.get(k) for k in done):
        minutes, source = defaultdict(int, {k: sum(int(x) for x in v) for k, v in done.items()}), "done"
    elif total:
        minutes, source = defaultdict(int, {k: int(v) for k, v in total.items()}), "done"
    return {"counts": dict(counts), "minutes": dict(minutes), "minutes_source": source,
            "by_task": {k: dict(v) for k, v in by_task.items()}, "by_day": {k: dict(v) for k, v in by_day.items()},
            "unfinished": len(w.get("unfinished") or [])}


# ---------- read ----------

def overview() -> dict[str, Any]:
    """Every week with its totals (newest first) and the running total, for the week picker and the charts."""
    cfg = config()
    weeks, cum_counts, cum_minutes = [], defaultdict(int), defaultdict(int)
    cum_task: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for w in _all_weeks():
        a = aggregate(w)
        for k, v in a["counts"].items():
            cum_counts[k] += v
        for k, v in a["minutes"].items():
            cum_minutes[k] += v
        for t, d in a["by_task"].items():
            for k, v in d.items():
                cum_task[t][k] += v
        ws = w.get("week_start", "")
        weeks.append({"week": ws, "counts": a["counts"], "minutes": a["minutes"], "unfinished": a["unfinished"],
                      "photo": bool(ws and _photo_path(ws)), "entries": len(w.get("entries") or [])})
    return {"config": {"enabled": bool(cfg.get("enabled")), "members": members(), "days": DAYS, "day_label": DAY_LABEL},
            "weeks": weeks[::-1],
            "total": {"counts": dict(cum_counts), "minutes": dict(cum_minutes),
                      "by_task": {t: dict(d) for t, d in sorted(cum_task.items(), key=lambda x: -sum(x[1].values()))}},
            "reading": _reading_state()}


def week_view(ws: str) -> dict[str, Any]:
    _require_enabled()
    w = _load(ws)
    return w | {"agg": aggregate(w), "photo": bool(_photo_path(ws)),
                "reading": _reading_state().get(_week_ok(ws))}


def photo_bytes(ws: str) -> tuple[bytes, str]:
    _require_enabled()
    p = _photo_path(ws)
    if not p:
        raise FileNotFoundError(f"{ws} の写真はありません")
    return p.read_bytes(), "image/png" if p.suffix == ".png" else "image/jpeg"


# ---------- write ----------

def _latest_tasks() -> list[str]:
    weeks = _all_weeks()
    return list(weeks[-1].get("tasks") or DEFAULT_TASKS) if weeks else list(DEFAULT_TASKS)


def _new(ws: str) -> dict[str, Any]:
    d = date.fromisoformat(ws)
    return {"week_start": ws, "week_end": (d + timedelta(days=6)).isoformat(), "tasks": _latest_tasks(),
            "entries": [], "done_magnets": {"K": [], "Y": []}, "unfinished": [], "notes": "", "updated": ""}


def new_week(ws: str, who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start a week (chores copied from the latest week). Returns the existing one if it is already there."""
    _require_enabled()
    ws = _week_ok(ws)
    with _lock:
        if not _path(ws).exists():
            w = _new(ws) | {"updated": _now(), "updated_by": (who or {}).get("name", "")}
            _write(_path(ws), w)
    return week_view(ws)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clean_text(v: Any, limit: int) -> str:
    return str(v or "").strip()[:limit]


def _clean_minutes(v: Any) -> int | None:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if 0 < n <= MAX_MINUTES else None


def _clean(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate what the browser (or Claude) sends. Unknown keys are dropped; bad values raise ValueError."""
    tasks = []
    for t in payload.get("tasks") or []:
        t = _clean_text(t, 40)
        if t and t not in tasks:
            tasks.append(t)
    if len(tasks) > MAX_TASKS:
        raise ValueError(f"家事は {MAX_TASKS} 個までです")
    entries = []
    for e in (payload.get("entries") or [])[:MAX_ENTRIES]:
        if not isinstance(e, dict):
            continue
        day, task = str(e.get("day", "")), _clean_text(e.get("task"), 40)
        people = [p for p in _people(e.get("person", "")) if p in ("K", "Y")]
        if day not in DAYS or not task or not people:
            raise ValueError(f"記入の形が不正です: {e}")
        if task not in tasks:
            tasks.append(task)  # a cell under a chore that is not a row yet: keep it, add the row
        item: dict[str, Any] = {"day": day, "task": task, "person": ",".join(sorted(set(people)))}
        m = _clean_minutes(e.get("minutes"))
        if m:
            item["minutes"] = m
        entries.append(item)
    done = {}
    for k in ("K", "Y"):
        vals = [_clean_minutes(x) for x in ((payload.get("done_magnets") or {}).get(k) or [])]
        done[k] = [x for x in vals if x][:60]
    unfinished = []
    for u in payload.get("unfinished") or []:
        u = u if isinstance(u, dict) else {"task": u}
        t = _clean_text(u.get("task"), 40)
        if t and t not in [x["task"] for x in unfinished]:
            unfinished.append({"task": t, "note": _clean_text(u.get("note"), 300)})
    out = {"tasks": tasks, "entries": entries, "done_magnets": done, "unfinished": unfinished,
           "notes": _clean_text(payload.get("notes"), 4000)}
    if "minutes_total" in payload:  # older weeks: only the per-person total was kept
        mt = {k: _clean_minutes(v) for k, v in (payload.get("minutes_total") or {}).items() if k in ("K", "Y")}
        out["minutes_total"] = {k: v for k, v in mt.items() if v}
    return out


def save_week(ws: str, payload: dict[str, Any], base: str = "", who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Replace the board of a week. `base` = the `updated` the browser started from: if someone else saved in
    between, refuse instead of silently dropping their change (two phones, one board)."""
    _require_enabled()
    ws = _week_ok(ws)
    clean = _clean(payload)
    with _lock:
        try:
            w = _load(ws)
        except FileNotFoundError:
            w = _new(ws)
        if base != (w.get("updated") or ""):
            raise ValueError("ほかの人が先に更新しました。画面を読み込み直してからもう一度入力してください")
        if "minutes_total" not in clean and any(clean["done_magnets"].values()):
            w.pop("minutes_total", None)  # the magnets now say it; drop the old total
        w |= clean | {"updated": _now(), "updated_by": (who or {}).get("name", "")}
        _write(_path(ws), w)
    return week_view(ws)


def save_photo(ws: str, data_b64: str, who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Store the week's photo (the browser has already shrunk it to a JPEG). Creates the week if needed."""
    _require_enabled()
    ws = _week_ok(ws)
    try:
        raw = base64.b64decode(data_b64, validate=True)
    except ValueError as exc:
        raise ValueError("写真を読み込めませんでした") from exc
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValueError("写真が大きすぎます（8 MB まで）")
    if raw[:3] == b"\xff\xd8\xff":
        ext = "jpg"
    elif raw[:8] == b"\x89PNG\r\n\x1a\n":
        ext = "png"
    else:
        raise ValueError("JPEG か PNG の写真を選んでください")
    with _lock:
        old = _photo_path(ws)
        if old:
            old.unlink()
        dest = DIR / "photos" / f"{ws}.{ext}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        if not _path(ws).exists():
            _write(_path(ws), _new(ws) | {"updated": _now(), "updated_by": (who or {}).get("name", "")})
    return week_view(ws)


def delete_week(ws: str) -> dict[str, Any]:
    _require_enabled()
    ws = _week_ok(ws)
    with _lock:
        _path(ws).unlink(missing_ok=True)
        p = _photo_path(ws)
        if p:
            p.unlink()
    return {"deleted": ws}


# ---------- read the photo with Claude ----------

Ask = Callable[[bytes, str, str], Awaitable[tuple[str, float]]]

READ_SYSTEM = (
    "あなたは家庭の家事分担ホワイトボードの写真を読み取り、JSON に書き起こす係です。JSON 以外は一切出力しないでください。\n"
    "ボードの構成: 行＝家事（左端の列に家事名）、列＝曜日 M T W T F S S（月〜日）、右端に Done 列。左上に週の表記（例 9/21w）。\n"
    "- セルの「K」「Y」の手書き＝その日にその家事をした人。1 セルに複数あれば複数件。\n"
    "- 数字入りの丸い磁石＝所要時間（分）。緑＝K、ピンク＝Y。\n"
    "  磁石がセルの中にあれば、その記入の minutes とする。Done 列にあるものは done_magnets に色ごとに並べる。\n"
    "- 家事の行に磁石が置かれたまま（Done 列でもセル内の実績でもない）＝予定していたが未実施 → unfinished。\n"
    "出力形式:\n"
    '{"week_label": "ボード左上の表記", "tasks": ["家事名", ...], '
    '"entries": [{"day": "M|T|W|T2|F|S|S2", "task": "家事名", "person": "K|Y|K,Y", "minutes": 数字(任意)}], '
    '"done_magnets": {"K": [数字, ...], "Y": [数字, ...]}, "unfinished": [{"task": "家事名", "note": "理由など"}], '
    '"notes": "読み取りの確度が低い箇所・気づき（日本語・短く）"}\n'
    "曜日キー: 月=M 火=T 水=W 木=T2 金=F 土=S 日=S2。家事名はボードの表記どおり（括弧は半角）。"
    "読めない・自信がない箇所は推測で埋めず、notes に書く。"
)


async def _ask_claude(image: bytes, media_type: str, prompt: str) -> tuple[str, float]:
    """One call, no tools; the photo goes inline as an image block (streaming input)."""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    from .runner import resolve_auth

    resolve_auth(load_fleet())
    options = ClaudeAgentOptions(
        system_prompt=READ_SYSTEM, model=str(config().get("model") or DEFAULT_MODEL),
        tools=[], allowed_tools=[], permission_mode="dontAsk", max_turns=1, cwd=str(ROOT),
        setting_sources=[], extra_args={"no-session-persistence": None},
    )

    async def messages():
        yield {"type": "user", "session_id": "", "parent_tool_use_id": None,
               "message": {"role": "user", "content": [
                   {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                                "data": base64.b64encode(image).decode()}},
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


def parse_reply(text: str) -> dict[str, Any]:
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


def _reading_state() -> dict[str, Any]:
    try:
        return json.loads((DIR / "reading.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _set_reading(ws: str, value: dict[str, Any]) -> None:
    st = _reading_state()
    st[ws] = value
    _write(DIR / "reading.json", st)


async def read_photo(ws: str, ask: Ask | None = None) -> dict[str, Any]:
    """Read the week's photo and replace the board with what Claude saw (the previous board is kept in
    `previous` so a bad read can be undone from the tab)."""
    from .state import record_cost, spend_on

    fleet = load_fleet()
    budget = float(fleet.limits.get("daily_budget_usd") or 0)
    tz = ZoneInfo(fleet.timezone)
    now = datetime.now(tz)
    if budget and sum(spend_on(now.date().isoformat(), tz).values()) >= budget:
        raise RuntimeError(f"日次予算 ${budget:.2f} に到達しているので読み取りませんでした")
    image, media = photo_bytes(ws)
    w = _load(ws)
    prompt = (f"この写真は {ws}（月）〜{w.get('week_end', '')}（日）の週のボードです。"
              f"前の週の家事の並び（参考）: {', '.join(w.get('tasks') or _latest_tasks())}")
    text, cost = await (ask or _ask_claude)(image, media, prompt)
    record_cost("kaji", now, cost, 1, False)
    data = parse_reply(text)
    clean = _clean(data)
    label = _clean_text(data.get("week_label"), 20)
    with _lock:
        w = _load(ws)
        previous = {k: w.get(k) for k in ("tasks", "entries", "done_magnets", "minutes_total", "unfinished", "notes") if k in w}
        w.pop("minutes_total", None)
        w |= clean | {"updated": _now(), "updated_by": "Claude（写真から）", "previous": previous,
                      "_note": f"写真を Claude が読み取り（ボード表記: {label or '不明'}）。誤読がないか確認してください"}
        _write(_path(ws), w)
    return {"entries": len(clean["entries"]), "cost_usd": round(cost, 4)}


def run_read(ws: str, ask: Ask | None = None) -> dict[str, Any]:
    """Blocking: one read at a time; progress / error kept in reading.json for the tab."""
    if not _read_lock.acquire(blocking=False):
        return {"skipped": True, "reason": "running"}
    try:
        _set_reading(ws, {"running": True, "started": _now()})
        try:
            result = asyncio.run(read_photo(ws, ask))
            _set_reading(ws, {"running": False, "at": _now(), **result})
            return result
        except Exception as exc:  # noqa: BLE001 - shown on the tab, never crashes the server
            log.exception("kaji photo read failed")
            _set_reading(ws, {"running": False, "at": _now(), "error": str(exc)[:300]})
            return {"error": str(exc)}
    finally:
        _read_lock.release()


def start_read(ws: str) -> dict[str, Any]:
    """Dashboard button: read the photo in the background (20-60 s)."""
    _require_enabled()
    ws = _week_ok(ws)
    if not _photo_path(ws):
        raise ValueError("先に写真をアップロードしてください")
    if _read_lock.locked():
        raise ValueError("いま別の写真を読み取り中です。少し待ってください")
    threading.Thread(target=run_read, args=(ws,), name="kaji-read", daemon=True).start()
    return {"started": ws}


def undo_read(ws: str) -> dict[str, Any]:
    """Put back the board as it was before the last photo read."""
    _require_enabled()
    with _lock:
        w = _load(ws)
        prev = w.pop("previous", None)
        if not prev:
            raise ValueError("戻せる読み取り前の状態がありません")
        for k in ("tasks", "entries", "done_magnets", "minutes_total", "unfinished", "notes"):
            w.pop(k, None)
        w |= prev | {"updated": _now(), "updated_by": "元に戻す"}
        w.pop("_note", None)
        _write(_path(ws), w)
    return week_view(ws)
