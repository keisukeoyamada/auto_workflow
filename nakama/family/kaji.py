"""Household chore whiteboard (dashboard tab 「家事」). Optional; off unless fleet.yaml `kaji.enabled`.

The real board at home: rows = chores, columns = Mon..Sun, then a "Done" column. The app keeps its rules:
- Plan: put a numbered magnet (minutes, colour = who) on a cell            -> `plans`
- Do it: move the magnet to the Done column and write K / Y in the cell    -> the plan becomes an entry
  (same id) that keeps its minutes and the original plan; the magnet is drawn in the Done column.
- A magnet still on the board at the end of the week = planned, not done; a new week carries it over.
- Suggested magnets: from the last few weeks of what was actually done, the board proposes who takes which
  cell (`suggest` in the week view, computed, never stored). Tapping one makes it a plan; erasing one adds the
  cell to `dismissed` so it is not proposed again that week.
- Older weeks (and photo reads) also have plain letters (`entries` without a plan), Done-column magnets
  without a chore (`done_magnets`) or only a per-person total (`minutes_total`).

Audit trail: every entry / plan records who added it and when (`by` / `at`, stamped by the server from the
login, never trusted from the browser), and each change is appended to workspace/kaji/history/<monday>.jsonl
(who, when, what changed). The week file keeps `updated` / `updated_by` of the latest change.

Files: workspace/kaji/weeks/<monday>.json, photos/<monday>.jpg, history/<monday>.jsonl (all git-ignored).
Claude can read a photo of the real board and fill in the week (one call, no tools, the image sent inline).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from ..config import ROOT, WORKSPACE_DIR, load_fleet

log = logging.getLogger(__name__)

DIR = WORKSPACE_DIR / "kaji"
DAYS = ["M", "T", "W", "T2", "F", "S", "S2"]  # Mon..Sun as written on the board (T / S appear twice)
DAY_LABEL = {"M": "月", "T": "火", "W": "水", "T2": "木", "F": "金", "S": "土", "S2": "日"}
DEFAULT_MEMBERS = [{"key": "K", "label": "kei", "color": "green"}, {"key": "Y", "label": "yuka", "color": "pink"}]
DEFAULT_TASKS = ["ゴミ(燃える)", "ゴミ(ビン・カン)", "ゴミ(ペット・古紙)", "料理", "食後の片付け",
                 "せんたく(干しこみ)", "せんたく(取り込み)", "洗面所のそうじ", "トイレそうじ", "部屋の片付け", "買い物"]
DEFAULT_MODEL = "claude-opus-5-5"  # handwriting on a photo: the stronger model misreads less
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_TASKS, MAX_ITEMS, MAX_MINUTES = 40, 400, 600
BOARD_KEYS = ("tasks", "entries", "plans", "done_magnets", "minutes_total", "unfinished", "notes")
SUGGEST_WEEKS = 4  # suggestions look at this many weeks before the one shown
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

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
    """A week, with an id on every entry / plan. Old files have none: they get L<n> / P<n> from their position,
    which stays stable until the next save (and that save stores them)."""
    path = _path(ws)
    if not path.exists():
        raise FileNotFoundError(f"{ws} の週はまだありません")
    w = json.loads(path.read_text(encoding="utf-8"))
    w.setdefault("plans", [])
    w.setdefault("unfinished", [])
    for prefix, key in (("L", "entries"), ("P", "plans")):
        for i, x in enumerate(w.get(key) or []):
            x.setdefault("id", f"{prefix}{i}")
    return w


def _all_weeks() -> list[dict[str, Any]]:
    out = []
    for p in sorted((DIR / "weeks").glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            log.warning("kaji: skipped unreadable %s", p.name)
    return sorted(out, key=lambda w: w.get("week_start", ""))


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _who(who: dict[str, Any] | None) -> tuple[str, str]:
    """(name, role) of the login that made a change; the server fills it in, never the browser."""
    who = who or {}
    return str(who.get("name") or "不明")[:40], str(who.get("role") or "")


# ---------- history (audit trail) ----------

def _history_path(ws: str):
    return DIR / "history" / f"{_week_ok(ws)}.jsonl"


def _log(ws: str, who: dict[str, Any] | None, action: str, changes: list[str] | None = None) -> None:
    """Append one line: who did what, when. Append-only; deleting a week keeps its history."""
    name, role = _who(who)
    row = {"at": _now(), "by": name, "role": role, "action": action, "changes": (changes or [])[:40]}
    path = _history_path(ws)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def history(ws: str, limit: int = 100) -> list[dict[str, Any]]:
    """Newest first."""
    path = _history_path(ws)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows[::-1][:limit]


def _changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """What a save changed, in words, for the history."""
    names = {m["key"]: m["label"] for m in members()}
    who = lambda p: "・".join(names.get(x, x) for x in str(p).split(",") if x)  # noqa: E731
    at = lambda x: f"{x.get('task', '')}（{DAY_LABEL.get(x.get('day', ''), x.get('day', ''))}）"  # noqa: E731
    mins = lambda x: f" {x['minutes']}分" if x.get("minutes") else ""  # noqa: E731
    out: list[str] = []
    oe, ne = {e["id"]: e for e in old.get("entries") or []}, {e["id"]: e for e in new.get("entries") or []}
    op, np_ = {p["id"]: p for p in old.get("plans") or []}, {p["id"]: p for p in new.get("plans") or []}
    for i, e in ne.items():
        if i not in oe:
            out.append(f"✅ 完了 {at(e)} {who(e['person'])}{mins(e)}" if e.get("plan") else f"✏️ 記入 {at(e)} {who(e['person'])}")
        elif (oe[i]["day"], oe[i]["person"], oe[i].get("minutes")) != (e["day"], e["person"], e.get("minutes")):
            out.append(f"✏️ 変更 {at(oe[i])} {who(oe[i]['person'])} → {at(e)} {who(e['person'])}{mins(e)}")
    for i, e in oe.items():
        if i not in ne:
            out.append(f"↩ 完了を取り消し {at(e)} {who(e['person'])}" if i in np_ else f"🧽 消去 {at(e)} {who(e['person'])}")
    for i, p in np_.items():
        if i not in op and i not in oe:
            out.append(f"🧲 計画 {at(p)} {who(p['person'])}{mins(p)}")
        elif i in op and (op[i]["day"], op[i]["person"], op[i].get("minutes")) != (p["day"], p["person"], p.get("minutes")):
            out.append(f"🧲 計画を変更 {at(op[i])} {who(op[i]['person'])}{mins(op[i])} → {at(p)} {who(p['person'])}{mins(p)}")
    for i, p in op.items():
        if i not in np_ and i not in ne:
            out.append(f"🧽 計画を外す {at(p)} {who(p['person'])}{mins(p)}")
    ot, nt = old.get("tasks") or [], new.get("tasks") or []
    gone, added = [t for t in ot if t not in nt], [t for t in nt if t not in ot]
    if len(gone) == 1 and len(added) == 1:
        out.append(f"📝 家事名を変更 {gone[0]} → {added[0]}")
    else:
        out += [f"📝 家事を追加 {t}" for t in added] + [f"📝 家事を削除 {t}" for t in gone]
    for k in names:
        a, b = (old.get("done_magnets") or {}).get(k) or [], (new.get("done_magnets") or {}).get(k) or []
        if sorted(a) != sorted(b):
            out.append(f"🧲 Done 列 {who(k)} {sum(a)}分 → {sum(b)}分")
    if [u.get("task") for u in old.get("unfinished") or []] != [u.get("task") for u in new.get("unfinished") or []]:
        out.append("📝 未実施を更新")
    if (old.get("notes") or "") != (new.get("notes") or ""):
        out.append("📝 メモを更新")
    gone_sug = set(new.get("dismissed") or []) - set(old.get("dismissed") or [])
    if gone_sug:
        out.append(f"💡 おすすめを外す {len(gone_sug)} 個")
    return out


# ---------- aggregation ----------

def _people(field: str) -> list[str]:
    return [p.strip() for p in str(field).split(",") if p.strip()]


def aggregate(w: dict[str, Any]) -> dict[str, Any]:
    """Counts and minutes per person. A magnet is either on an entry (done from a plan, or a timed cell on an
    old board) or loose in the Done column, so the two add up. `minutes_total` (old weeks: only the
    per-person total was written down) is used only when the Done column has no magnets."""
    counts: dict[str, int] = defaultdict(int)
    minutes: dict[str, int] = defaultdict(int)
    by_task: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for e in w.get("entries", []):
        people = _people(e.get("person", ""))
        for p in people:
            counts[p] += 1
            by_task[e.get("task", "")][p] += 1
            by_day[e.get("day", "")][p] += 1
        if e.get("minutes") and people:  # a shared chore: the magnet's minutes split between the two
            share, rest = divmod(int(e["minutes"]), len(people))
            for j, p in enumerate(people):
                minutes[p] += share + (1 if j < rest else 0)  # 35 min for two -> 18 + 17, none lost
    done = w.get("done_magnets") or {}
    if any(done.get(k) for k in done):
        for k, v in done.items():
            minutes[k] += sum(int(x) for x in v)
    else:
        for k, v in (w.get("minutes_total") or {}).items():
            minutes[k] += int(v)
    plans_done = sum(1 for e in w.get("entries", []) if e.get("plan"))
    plans_open = len(w.get("plans") or [])
    return {"counts": dict(counts), "minutes": dict(minutes),
            "by_task": {k: dict(v) for k, v in by_task.items()}, "by_day": {k: dict(v) for k, v in by_day.items()},
            "plans_done": plans_done, "plans_open": plans_open,
            "unfinished": plans_open + len(w.get("unfinished") or [])}


# ---------- suggestions ----------

def _median(vals: list[int]) -> int | None:
    if not vals:
        return None
    v = sorted(vals)
    return v[len(v) // 2] if len(v) % 2 else round((v[len(v) // 2 - 1] + v[len(v) // 2]) / 2)


def suggestions(ws: str, w: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Magnets to propose for a week, from the last SUGGEST_WEEKS weeks before it.
    A cell (chore x day) is proposed when it was done in at least half of those weeks; the person is the one
    who did it most often there (a tie goes to whoever did it most recently); the minutes are that person's
    median for the chore (else anyone's). Cells already planned / done, or dismissed this week, are skipped."""
    ws = _week_ok(ws)
    w = w if w is not None else _load(ws)
    past = [x for x in _all_weeks() if x.get("week_start", "") < ws][-SUGGEST_WEEKS:]
    if not past:
        return []
    cell_weeks: dict[tuple[str, str], int] = defaultdict(int)  # weeks in which anyone did the cell
    by_person: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))  # -> week indexes
    mins: dict[tuple[str, str], list[int]] = defaultdict(list)  # (chore, person) -> minutes
    for i, pw in enumerate(past):
        done: set[tuple[str, str, str]] = set()
        for e in pw.get("entries") or []:
            people = [p for p in _people(e.get("person", "")) if p in ("K", "Y")]
            for p in people:
                done.add((e.get("task", ""), e.get("day", ""), p))
                if e.get("minutes"):
                    mins[(e.get("task", ""), p)].append(int(e["minutes"]))
        for p in pw.get("plans") or []:  # magnets left on the board still say how long a chore takes
            if p.get("minutes"):
                mins[(p.get("task", ""), str(p.get("person", "")).split(",")[0])].append(int(p["minutes"]))
        for t, d, p in done:
            by_person[(t, d)][p].append(i)
        for t, d in {(t, d) for t, d, _ in done}:
            cell_weeks[(t, d)] += 1
    need = (len(past) + 1) // 2  # 4 weeks -> 2, 3 -> 2, 1 -> 1
    taken = {(x.get("task"), x.get("day")) for x in (w.get("entries") or []) + (w.get("plans") or [])}
    dismissed = set(w.get("dismissed") or [])
    out = []
    for task in w.get("tasks") or []:
        for day in DAYS:
            n = cell_weeks.get((task, day), 0)
            if n < need or (task, day) in taken or f"{task}|{day}" in dismissed:
                continue
            person = max(by_person[(task, day)].items(), key=lambda kv: (len(kv[1]), max(kv[1])))[0]
            m = _median(mins.get((task, person), [])) or _median(mins.get((task, "K"), []) + mins.get((task, "Y"), []))
            item: dict[str, Any] = {"task": task, "day": day, "person": person, "weeks": n, "of": len(past)}
            if m and 0 < m <= MAX_MINUTES:
                item["minutes"] = m
            out.append(item)
    return out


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
                      "plans_done": a["plans_done"], "plans_open": a["plans_open"],
                      "photo": bool(ws and _photo_path(ws)), "entries": len(w.get("entries") or []),
                      "updated": w.get("updated", ""), "updated_by": w.get("updated_by", "")})
    return {"config": {"enabled": bool(cfg.get("enabled")), "members": members(), "days": DAYS, "day_label": DAY_LABEL},
            "weeks": weeks[::-1],
            "total": {"counts": dict(cum_counts), "minutes": dict(cum_minutes),
                      "by_task": {t: dict(d) for t, d in sorted(cum_task.items(), key=lambda x: -sum(x[1].values()))}},
            "reading": _reading_state()}


def week_view(ws: str) -> dict[str, Any]:
    _require_enabled()
    w = _load(ws)
    current = w.get("week_end", "") >= date.today().isoformat()  # no suggestions for weeks already over
    return w | {"agg": aggregate(w), "suggest": suggestions(ws, w) if current else [], "photo": bool(_photo_path(ws)),
                "reading": _reading_state().get(_week_ok(ws)), "history": history(ws, 60)}


def photo_bytes(ws: str) -> tuple[bytes, str]:
    _require_enabled()
    p = _photo_path(ws)
    if not p:
        raise FileNotFoundError(f"{ws} の写真はありません")
    return p.read_bytes(), "image/png" if p.suffix == ".png" else "image/jpeg"


# ---------- write ----------

def _previous_week(ws: str) -> dict[str, Any] | None:
    before = [w for w in _all_weeks() if w.get("week_start", "") < ws]
    return before[-1] if before else None


def _new(ws: str) -> dict[str, Any]:
    d = date.fromisoformat(ws)
    prev = _previous_week(ws)
    return {"week_start": ws, "week_end": (d + timedelta(days=6)).isoformat(),
            "tasks": list((prev or {}).get("tasks") or DEFAULT_TASKS), "entries": [], "plans": [],
            "done_magnets": {"K": [], "Y": []}, "unfinished": [], "notes": "", "updated": ""}


def _new_id() -> str:
    return "n" + secrets.token_hex(5)


def new_week(ws: str, who: dict[str, Any] | None = None, carry: str = "rest") -> dict[str, Any]:
    """Start a week; chores come from the week before. `carry`:
    "rest" = the magnets still on last week's board (plans not done) move over, like on the real board;
    "all"  = last week's whole plan again (done ones too), for a routine week; "none" = an empty board.
    Returns the existing week unchanged if it is already there."""
    _require_enabled()
    ws = _week_ok(ws)
    if carry not in ("rest", "all", "none"):
        raise ValueError(f"carry は rest / all / none のどれかです: {carry!r}")
    name, _ = _who(who)
    with _lock:
        if _path(ws).exists():
            return week_view(ws)
        w = _new(ws)
        prev = _previous_week(ws)
        src: list[dict[str, Any]] = []
        if prev and carry != "none":
            src = [p for p in prev.get("plans") or []]
            if carry == "all":
                src += [{"task": e["task"], "day": e["plan"].get("day", e["day"]), "person": e["plan"].get("person", e["person"]),
                         "minutes": e["plan"].get("minutes")} for e in prev.get("entries") or [] if e.get("plan")]
        now = _now()
        for p in src:
            item = {"id": _new_id(), "day": p["day"], "task": p["task"], "person": p["person"], "at": now, "by": name,
                    "carried": prev["week_start"]}
            if p.get("minutes"):
                item["minutes"] = p["minutes"]
            if item["task"] not in w["tasks"]:
                w["tasks"].append(item["task"])
            w["plans"].append(item)
        w |= {"updated": now, "updated_by": name}
        _write(_path(ws), w)
    label = {"rest": "前週の残りを持ち越し", "all": "前週の計画をコピー", "none": "空のボード"}[carry]
    _log(ws, who, f"週を作成（{label}・計画 {len(w['plans'])} 件）")
    return week_view(ws)


def _clean_text(v: Any, limit: int) -> str:
    return str(v or "").strip()[:limit]


def _clean_minutes(v: Any) -> int | None:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if 0 < n <= MAX_MINUTES else None


def _clean_item(x: Any, tasks: list[str], kind: str) -> dict[str, Any]:
    """One entry (a letter in a cell) or plan (a magnet on a cell). `at` / `by` are dropped here and set by
    the server in _stamp."""
    if not isinstance(x, dict):
        raise ValueError(f"{kind}の形が不正です: {x}")
    day, task = str(x.get("day", "")), _clean_text(x.get("task"), 40)
    people = sorted({p for p in _people(x.get("person", "")) if p in ("K", "Y")})
    if day not in DAYS or not task or not people:
        raise ValueError(f"{kind}の形が不正です: {x}")
    if task not in tasks:
        tasks.append(task)  # a cell under a chore that is not a row yet: keep it, add the row
    xid = str(x.get("id") or "")
    item: dict[str, Any] = {"id": xid if ID_RE.match(xid) else _new_id(), "day": day, "task": task, "person": ",".join(people)}
    m = _clean_minutes(x.get("minutes"))
    if m:
        item["minutes"] = m
    if kind == "記入" and isinstance(x.get("plan"), dict):  # done from a plan: remember what was planned
        p = x["plan"]
        plan = {"day": str(p.get("day", "")) if str(p.get("day", "")) in DAYS else day,
                "person": ",".join(sorted({q for q in _people(p.get("person", "")) if q in ("K", "Y")})) or item["person"]}
        if _clean_minutes(p.get("minutes")):
            plan["minutes"] = _clean_minutes(p.get("minutes"))
        item["plan"] = plan
    if kind == "計画" and x.get("carried"):
        item["carried"] = _clean_text(x.get("carried"), 10)
    return item


def _clean(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate what the browser (or Claude) sends. Unknown keys are dropped; bad values raise ValueError."""
    tasks: list[str] = []
    for t in payload.get("tasks") or []:
        t = _clean_text(t, 40)
        if t and t not in tasks:
            tasks.append(t)
    entries = [_clean_item(e, tasks, "記入") for e in (payload.get("entries") or [])[:MAX_ITEMS]]
    plans = [_clean_item(p, tasks, "計画") for p in (payload.get("plans") or [])[:MAX_ITEMS]]
    if len(tasks) > MAX_TASKS:
        raise ValueError(f"家事は {MAX_TASKS} 個までです")
    ids = [x["id"] for x in entries + plans]
    if len(ids) != len(set(ids)):
        raise ValueError("同じ id の記入・計画が重なっています。画面を読み込み直してください")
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
    out = {"tasks": tasks, "entries": entries, "plans": plans, "done_magnets": done, "unfinished": unfinished,
           "notes": _clean_text(payload.get("notes"), 4000)}
    if "dismissed" in payload:  # suggested cells the couple did not want this week ("chore|day")
        out["dismissed"] = sorted({_clean_text(x, 50) for x in (payload.get("dismissed") or [])[:MAX_ITEMS] if _clean_text(x, 50)})
    if "minutes_total" in payload:  # older weeks: only the per-person total was kept
        mt = {k: _clean_minutes(v) for k, v in (payload.get("minutes_total") or {}).items() if k in ("K", "Y")}
        out["minutes_total"] = {k: v for k, v in mt.items() if v}
    return out


def _stamp(old: dict[str, Any], new: dict[str, Any], name: str, now: str) -> None:
    """Who added each entry / plan, and when: kept from the stored copy (same id), else this login, now.
    A plan done becomes an entry with the same id: that entry gets a new stamp (who marked it done)."""
    for key in ("entries", "plans"):
        before = {x["id"]: x for x in old.get(key) or []}
        for x in new[key]:
            prev = before.get(x["id"])
            if prev and (prev.get("at") or prev.get("by")):
                x["at"], x["by"] = prev.get("at", ""), prev.get("by", "")
            elif not prev:
                x["at"], x["by"] = now, name
        # entries / plans from the old files keep no stamp: they came over from the old folder


def save_week(ws: str, payload: dict[str, Any], base: str = "", who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Replace the board of a week. `base` = the `updated` the browser started from: if someone else saved in
    between, refuse instead of silently dropping their change (two phones, one board)."""
    _require_enabled()
    ws = _week_ok(ws)
    clean = _clean(payload)
    name, _ = _who(who)
    with _lock:
        try:
            w = _load(ws)
        except FileNotFoundError:
            w = _new(ws)
        if base != (w.get("updated") or ""):
            raise ValueError("ほかの人が先に更新しました。画面を読み込み直してからもう一度入力してください")
        now = _now()
        _stamp(w, clean, name, now)
        changes = _changes(w, clean)
        if "minutes_total" not in clean and any(clean["done_magnets"].values()):
            w.pop("minutes_total", None)  # the magnets now say it; drop the old total
        w |= clean | {"updated": now, "updated_by": name}
        _write(_path(ws), w)
    if changes:
        _log(ws, who, "ボードを更新", changes)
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
    name, _ = _who(who)
    with _lock:
        old = _photo_path(ws)
        if old:
            old.unlink()
        dest = DIR / "photos" / f"{ws}.{ext}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        w = _load(ws) if _path(ws).exists() else _new(ws)
        w |= {"updated": _now(), "updated_by": name}
        _write(_path(ws), w)
    _log(ws, who, "写真を差し替え" if old else "写真をアップ")
    return week_view(ws)


def delete_week(ws: str, who: dict[str, Any] | None = None) -> dict[str, Any]:
    _require_enabled()
    ws = _week_ok(ws)
    with _lock:
        _path(ws).unlink(missing_ok=True)
        p = _photo_path(ws)
        if p:
            p.unlink()
    _log(ws, who, "週を削除（ボードと写真）")
    return {"deleted": ws}


# ---------- read the photo with Claude ----------

Ask = Callable[[bytes, str, str], Awaitable[tuple[str, float]]]

READ_SYSTEM = (
    "あなたは家庭の家事分担ホワイトボードの写真を読み取り、JSON に書き起こす係です。JSON 以外は一切出力しないでください。\n"
    "ボードの構成: 行＝家事（左端の列に家事名）、列＝曜日 M T W T F S S（月〜日）、右端に Done 列。左上に週の表記（例 9/21w）。\n"
    "- セルの「K」「Y」の手書き＝その日にその家事をした人（実績）。1 セルに複数あれば複数件 → entries。\n"
    "- 数字入りの丸い磁石＝所要時間（分）。緑＝K、ピンク＝Y。\n"
    "  セルの上にある磁石＝計画（まだやっていない）→ plans。Done 列にある磁石＝やった分 → done_magnets に色ごとに並べる。\n"
    "出力形式:\n"
    '{"week_label": "ボード左上の表記", "tasks": ["家事名", ...], '
    '"entries": [{"day": "M|T|W|T2|F|S|S2", "task": "家事名", "person": "K|Y|K,Y"}], '
    '"plans": [{"day": "M|T|W|T2|F|S|S2", "task": "家事名", "person": "K|Y", "minutes": 数字}], '
    '"done_magnets": {"K": [数字, ...], "Y": [数字, ...]}, '
    '"notes": "読み取りの確度が低い箇所・気づき（日本語・短く）"}\n'
    "曜日キー: 月=M 火=T 水=W 木=T2 金=F 土=S 日=S2。家事名はボードの表記どおり（括弧は半角）。"
    "読めない・自信がない箇所は推測で埋めず、notes に書く。"
)


async def _ask_claude(image: bytes, media_type: str, prompt: str) -> tuple[str, float]:
    """One call, no tools; the photo goes inline as an image block (streaming input)."""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    from ..runner import resolve_auth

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


async def read_photo(ws: str, ask: Ask | None = None, who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read the week's photo and replace the board with what Claude saw (the previous board is kept in
    `previous` so a bad read can be undone from the tab)."""
    from ..state import record_cost, spend_on

    fleet = load_fleet()
    budget = float(fleet.limits.get("daily_budget_usd") or 0)
    tz = ZoneInfo(fleet.timezone)
    now = datetime.now(tz)
    if budget and sum(spend_on(now.date().isoformat(), tz).values()) >= budget:
        raise RuntimeError(f"日次予算 ${budget:.2f} に到達しているので読み取りませんでした")
    image, media = photo_bytes(ws)
    w = _load(ws)
    prompt = (f"この写真は {ws}（月）〜{w.get('week_end', '')}（日）の週のボードです。"
              f"前の週の家事の並び（参考）: {', '.join(w.get('tasks') or DEFAULT_TASKS)}")
    text, cost = await (ask or _ask_claude)(image, media, prompt)
    record_cost("kaji", now, cost, 1, False)
    data = parse_reply(text)
    clean = _clean(data)
    label = _clean_text(data.get("week_label"), 20)
    name, _ = _who(who)
    by = f"Claude（写真から・{name}）"
    with _lock:
        w = _load(ws)
        stamp = _now()
        _stamp({}, clean, by, stamp)
        changes = _changes(w, clean)
        previous = {k: w.get(k) for k in BOARD_KEYS if k in w}
        w.pop("minutes_total", None)
        w |= clean | {"updated": stamp, "updated_by": by, "previous": previous,
                      "_note": f"写真を Claude が読み取り（ボード表記: {label or '不明'}）。誤読がないか確認してください"}
        _write(_path(ws), w)
    _log(ws, who, "写真から読み取り（Claude）", changes)
    return {"entries": len(clean["entries"]), "plans": len(clean["plans"]), "cost_usd": round(cost, 4)}


def run_read(ws: str, ask: Ask | None = None, who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Blocking: one read at a time; progress / error kept in reading.json for the tab."""
    if not _read_lock.acquire(blocking=False):
        return {"skipped": True, "reason": "running"}
    try:
        _set_reading(ws, {"running": True, "started": _now()})
        try:
            result = asyncio.run(read_photo(ws, ask, who))
            _set_reading(ws, {"running": False, "at": _now(), **result})
            return result
        except Exception as exc:  # noqa: BLE001 - shown on the tab, never crashes the server
            log.exception("kaji photo read failed")
            _set_reading(ws, {"running": False, "at": _now(), "error": str(exc)[:300]})
            return {"error": str(exc)}
    finally:
        _read_lock.release()


def start_read(ws: str, who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dashboard button: read the photo in the background (20-60 s)."""
    _require_enabled()
    ws = _week_ok(ws)
    if not _photo_path(ws):
        raise ValueError("先に写真をアップロードしてください")
    if _read_lock.locked():
        raise ValueError("いま別の写真を読み取り中です。少し待ってください")
    threading.Thread(target=run_read, args=(ws, None, who), name="kaji-read", daemon=True).start()
    return {"started": ws}


def undo_read(ws: str, who: dict[str, Any] | None = None) -> dict[str, Any]:
    """Put back the board as it was before the last photo read."""
    _require_enabled()
    name, _ = _who(who)
    with _lock:
        w = _load(ws)
        prev = w.pop("previous", None)
        if not prev:
            raise ValueError("戻せる読み取り前の状態がありません")
        before = dict(w)
        for k in BOARD_KEYS:
            w.pop(k, None)
        w |= prev | {"updated": _now(), "updated_by": name}
        w.pop("_note", None)
        changes = _changes(before, w | {"plans": w.get("plans") or []})
        _write(_path(ws), w)
    _log(ws, who, "読み取り前に戻す", changes)
    return week_view(ws)
