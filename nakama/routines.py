"""Routine (定常) jobs: definitions, monthly occurrences on business days, progress and per-task notes.

Storage (git-ignored):
  workspace/routine/routines.json         definitions [{id, name, schedule_text, rule, manual, assignee, mine, active, note}]
  workspace/routine/progress/<YYYY-MM>.json  {routine_id: {status, updated, weeks?: {"YYYY-MM-DD": {status, updated}}}}
                                             weekly routines keep one status per occurrence (weeks); the month-level
                                             status of a weekly routine only means "skip" (今月なし) for the whole month
  workspace/notes/<key>.jsonl             notes per task; key = routine-<id>-<YYYY-MM> | planner-<hash>

rule (machine form of schedule_text):
  {"type": "monthly", "windows": [[start_bd, end_bd], ...]}   bd >= 1 from the start, -1 = last business day
  {"type": "weekly", "weekday": 0..4, "every": 1 | 2}         every Monday / every other Monday
  {"type": "adhoc"}                                            随時・半年次など（カレンダーには出さない）
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any

from .bizdays import business_days_of_month, is_business_day, nth_business_day
from .config import WORKSPACE_DIR

ROUTINE_DIR = WORKSPACE_DIR / "routine"
ROUTINES_FILE = ROUTINE_DIR / "routines.json"
PROGRESS_DIR = ROUTINE_DIR / "progress"
NOTES_DIR = WORKSPACE_DIR / "notes"
STATUSES = ("todo", "urgent", "doing", "review", "pending", "done", "skip")  # urgent = 優先対応
WEEKDAYS = "月火水木金"


# ---------- parsing 実施日 ----------

def parse_schedule(text: str) -> dict[str, Any]:
    """Best-effort conversion of the free-text schedule ('1-3営業日', '毎週月曜日', '6営業日、月末' ...)."""
    t = unicodedata.normalize("NFKC", str(text or "")).replace(" ", "")
    if not t or t in ("随時", "-"):
        return {"type": "adhoc"}
    m = re.search(r"毎週([月火水木金])", t)
    if m:
        return {"type": "weekly", "weekday": WEEKDAYS.index(m.group(1)), "every": 1}
    if t in ("週次",):
        return {"type": "weekly", "weekday": 0, "every": 1}
    if t.startswith("隔週"):
        return {"type": "weekly", "weekday": 0, "every": 2}
    if "最終週" in t:
        return {"type": "monthly", "windows": [[-5, -1]]}
    if re.search(r"半年|年次|毎年", t):
        return {"type": "adhoc"}
    windows: list[list[int]] = []
    for part in re.split(r"[、,，/]", t):
        if not part:
            continue
        if part.startswith("月末"):
            windows.append([-1, -1])
            continue
        m = re.fullmatch(r"末(\d+)[-~〜～]月末営?業?日?", part)  # the last N business days
        if m:
            windows.append([-int(m.group(1)), -1])
            continue
        m = re.fullmatch(r"(\d+)[-~〜～](\d+)営?業?日?", part)
        if m:
            windows.append([int(m.group(1)), int(m.group(2))])
            continue
        m = re.fullmatch(r"(\d+)営?業?日?まで", part)
        if m:
            windows.append([1, int(m.group(1))])
            continue
        m = re.fullmatch(r"(\d+)営?業?日?以降", part)
        if m:
            windows.append([int(m.group(1)), -1])
            continue
        m = re.fullmatch(r"(\d+)(営業日|営|)", part)
        if m:
            windows.append([int(m.group(1)), int(m.group(1))])
    return {"type": "monthly", "windows": windows} if windows else {"type": "adhoc"}


def describe(rule: dict[str, Any]) -> str:
    if rule.get("type") == "weekly":
        return ("隔週" if rule.get("every") == 2 else "毎週") + WEEKDAYS[int(rule.get("weekday", 0))] + "曜"
    if rule.get("type") == "monthly":
        def bd(n: int) -> str:
            return "月末" if n == -1 else (f"末{-n}" if n < 0 else str(n))
        return "・".join(f"{bd(a)}営" if a == b else f"{bd(a)}-{bd(b)}営" for a, b in rule.get("windows") or [])
    return "随時"


# ---------- storage ----------

def _read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def load_routines() -> list[dict[str, Any]]:
    data = _read(ROUTINES_FILE, [])
    out = []
    for r in data if isinstance(data, list) else []:
        if isinstance(r, dict) and r.get("id") and r.get("name"):
            r.setdefault("rule", parse_schedule(r.get("schedule_text", "")))
            r.setdefault("active", True)
            r.setdefault("mine", False)
            out.append(r)
    return out


def save_routines(rows: list[dict[str, Any]]) -> None:
    _write(ROUTINES_FILE, rows)


def progress(month: str) -> dict[str, dict[str, str]]:
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("month は YYYY-MM")
    data = _read(PROGRESS_DIR / f"{month}.json", {})
    return data if isinstance(data, dict) else {}


def _weekly(r: dict[str, Any]) -> bool:
    return (r.get("rule") or {}).get("type") == "weekly"


def occ_status(r: dict[str, Any], row: dict[str, Any] | None, occ: list[tuple[date, date]], day: date) -> str:
    """Status of one occurrence (starting `day`). Monthly routines: the month's status. Weekly: that week's own
    status, so each week starts as 未着手. A month-level status set before weeks existed counts only for the week
    it was set in (it must not carry over to the next Monday)."""
    row = row or {}
    if not _weekly(r):
        return row.get("status", "todo")
    if row.get("status") == "skip":
        return "skip"  # 今月なし: the whole month
    wk = (row.get("weeks") or {}).get(day.isoformat())
    if wk:
        return wk.get("status", "todo")
    upd = str(row.get("updated", ""))[:10]
    if row.get("status") and upd:
        starts = [a for a, _ in occ]
        later = [a for a in starts if a > day]
        if day.isoformat() <= upd and (not later or upd < later[0].isoformat()):
            return row["status"]
    return "todo"


def pick_occurrence(r: dict[str, Any], occ: list[tuple[date, date]], row: dict[str, Any] | None, pivot: date) -> tuple[date, date]:
    """The occurrence a task row shows: monthly = current / next window (else the last). Weekly = this week's
    until it is done (or skipped), then the next one."""
    if _weekly(r):
        # only this week's (from this week's Monday; every other week: from last week's): older weeks are not dragged along
        since = pivot - timedelta(days=pivot.weekday() + 7 * (int((r.get("rule") or {}).get("every", 1) or 1) - 1))
        past = [w for w in occ if since <= w[0] <= pivot]
        if past and occ_status(r, row, occ, past[-1][0]) not in ("done", "skip"):
            return past[-1]
        return next((w for w in occ if w[0] > pivot), occ[-1])
    return next(((a, b) for a, b in occ if b >= pivot), occ[-1])


def set_progress(routine_id: str, month: str, status: str, occurrence: str = "") -> dict[str, str]:
    """Monthly routine: the month's status. Weekly: the status of one occurrence (`occurrence` = its date;
    default the one the task list shows), except 今月なし (skip), which is for the whole month."""
    if status not in STATUSES:
        raise ValueError(f"status は {STATUSES} のどれか")
    r = next((x for x in load_routines() if x["id"] == routine_id), None)
    if r is None:
        raise ValueError("unknown routine")
    data = progress(month)
    row = dict(data.get(routine_id) or {})
    now = datetime.now().isoformat(timespec="minutes")
    if _weekly(r) and status != "skip":
        y, m = (int(x) for x in month.split("-"))
        occ = occurrences(r["rule"], y, m)
        if occurrence:
            day = date.fromisoformat(occurrence)
            if not day.isoformat().startswith(month):
                raise ValueError("その月の実施日を指定してください")
        elif occ:
            today = date.today()
            day = pick_occurrence(r, occ, row, today if today.strftime("%Y-%m") == month else date(y, m, 1))[0]
        else:
            raise ValueError("この月に実施日がありません")
        weeks = dict(row.get("weeks") or {})
        legacy = row.pop("status", None)  # month-level status: skip ends here; an older one moves to its own week
        if legacy and legacy not in ("skip", "todo"):
            for a, _ in occ:
                if a.isoformat() not in weeks and occ_status(r, {"status": legacy, "updated": row.get("updated", "")}, occ, a) == legacy:
                    weeks[a.isoformat()] = {"status": legacy, "updated": row.get("updated", "")}
        weeks[day.isoformat()] = {"status": status, "updated": now}
        row["weeks"] = weeks
        row["updated"] = now
    else:
        row.update(status=status, updated=now)
    data[routine_id] = row
    _write(PROGRESS_DIR / f"{month}.json", data)
    return row


# ---------- who does it ----------

def my_names() -> set[str]:
    """Names that mean "me" in the assignee field: the owner / team.yaml `me`, plus the name every routine
    marked `mine` has in common (the assignee is free text such as "Name・Other")."""
    from .config import load_fleet, load_team

    names = {str((load_fleet().owner or {}).get("name") or "").strip()}
    names |= {str(m.get("name") or "").strip() for m in load_team().get("members") or [] if isinstance(m, dict) and m.get("me")}
    names.add(str((getattr(load_fleet(), "timesheet", None) or {}).get("member") or "").strip())
    mine = [set(_people(r.get("assignee", ""))) for r in load_routines() if r.get("mine") and r.get("assignee")]
    if mine:  # the name in most of "my" routines (a few say ALL / 各メンバー)
        counts: dict[str, int] = {}
        for s in mine:
            for n in s:
                counts[n] = counts.get(n, 0) + 1
        names |= {n for n, c in counts.items() if c >= max(2, len(mine) * 0.6)}
    return {n for n in names if n}


def _people(text: str) -> list[str]:
    return [x.strip() for x in re.split(r"[・,、/／&＆]+", str(text or "")) if x.strip()]


def assignee_options() -> list[str]:
    """Everyone who appears as an assignee, plus team.yaml members (for the dropdown)."""
    from .config import load_team

    seen: list[str] = []
    for r in load_routines():
        for n in _people(r.get("assignee", "")):
            if n not in seen:
                seen.append(n)
    for m in load_team().get("members") or []:
        n = str((m or {}).get("name") or "").strip() if isinstance(m, dict) else ""
        if n and n not in seen and n not in ("Your Name", "Teammate A", "Teammate B"):
            seen.append(n)
    return seen


def set_assignee(routine_id: str, assignee: str, month: str = "") -> dict[str, Any]:
    """Change who does a routine: from now on (routines.json), or for one month only (that month's progress file)."""
    assignee = str(assignee or "").strip()[:60]
    rows = load_routines()
    r = next((x for x in rows if x["id"] == routine_id), None)
    if r is None:
        raise ValueError("unknown routine")
    me = my_names()
    if month:
        data = progress(month)
        data[routine_id] = {**(data.get(routine_id) or {"status": "todo"}), "assignee": assignee}
        _write(PROGRESS_DIR / f"{month}.json", data)
        return {"id": routine_id, "assignee": assignee, "month": month}
    r["assignee"] = assignee
    r["mine"] = any(n in me for n in _people(assignee))
    save_routines(rows)
    return {"id": routine_id, "assignee": assignee, "mine": r["mine"]}


def schedule_preview(text: str, month: str) -> dict[str, Any]:
    """What a schedule text means and its windows in a month (shown before saving)."""
    y, m = (int(x) for x in month.split("-"))
    rule = parse_schedule(text)
    return {"rule": rule, "rule_text": describe(rule),
            "windows": [[a.isoformat(), b.isoformat()] for a, b in occurrences(rule, y, m)]}


def set_schedule(routine_id: str, text: str) -> dict[str, Any]:
    """New planned business days (e.g. "1-3営業日", "毎週月曜", "末5-月末") from now on: routines.json."""
    text = str(text or "").strip()[:60]
    if not text:
        raise ValueError("実施日を入れてください（例: 1-3営業日、毎週月曜、月末）")
    rule = parse_schedule(text)
    if rule.get("type") == "adhoc" and text not in ("随時", "-"):
        raise ValueError(f"「{text}」を実施日として読めませんでした（例: 1-3営業日、5営業日、毎週月曜、月末、6営業日以降）")
    rows = load_routines()
    r = next((x for x in rows if x["id"] == routine_id), None)
    if r is None:
        raise ValueError("unknown routine")
    r["schedule_text"], r["rule"] = text, rule
    save_routines(rows)
    return {"id": routine_id, "schedule_text": text, "rule_text": describe(rule)}


def set_docs(routine_id: str, path: str, add: bool = True) -> list[str]:
    """Link / unlink a procedure document (a file under procedure_docs.roots) to a routine."""
    from . import procdocs

    rows = load_routines()
    r = next((x for x in rows if x["id"] == routine_id), None)
    if r is None:
        raise ValueError("unknown routine")
    docs = [str(x) for x in r.get("docs") or []]
    if add:
        p = str(procdocs._allowed(path))
        if p not in docs:
            docs.append(p)
    else:
        docs = [x for x in docs if x != path]
    r["docs"] = docs
    save_routines(rows)
    return docs


# ---------- occurrences ----------

def occurrences(rule: dict[str, Any], year: int, month: int) -> list[tuple[date, date]]:
    """Windows (first, last business day) of this routine within the month."""
    if rule.get("type") == "monthly":
        out = []
        for a, b in rule.get("windows") or []:
            first, last = nth_business_day(year, month, int(a)), nth_business_day(year, month, int(b))
            if first and last and first <= last:
                out.append((first, last))
        return out
    if rule.get("type") == "weekly":
        wd, every = int(rule.get("weekday", 0)), int(rule.get("every", 1))
        out, d = [], date(year, month, 1)
        while d.month == month:
            if d.weekday() == wd and (every == 1 or d.isocalendar()[1] % 2 == 0):
                day = d
                while not is_business_day(day) and day.month == month:  # holiday Monday -> next business day
                    day += timedelta(days=1)
                if day.month == month:
                    out.append((day, day))
            d += timedelta(days=1)
        return out
    return []


def month_view(month: str, mine_only: bool = True) -> dict[str, Any]:
    from .bizdays import calendar_month

    year, mon = (int(x) for x in month.split("-"))
    prog = progress(month)
    me = my_names()
    rows = []
    for r in load_routines():
        month_who = (prog.get(r["id"]) or {}).get("assignee")
        who = r.get("assignee", "") if month_who is None else month_who
        mine = r.get("mine") if month_who is None else any(n in me for n in _people(who))
        if not r.get("active") or (mine_only and not mine):
            continue
        occ = occurrences(r["rule"], year, mon)
        today = date.today()
        pivot = today if (today.year, today.month) == (year, mon) else date(year, mon, 1)
        shown = pick_occurrence(r, occ, prog.get(r["id"]), pivot) if occ else None
        rows.append({"id": r["id"], "name": r["name"], "schedule": r.get("schedule_text") or describe(r["rule"]),
                     "weekly": _weekly(r), "occurrence": shown[0].isoformat() if shown and _weekly(r) else "",
                     "window_status": [occ_status(r, prog.get(r["id"]), occ, a) for a, _ in occ],
                     "rule_text": describe(r["rule"]), "assignee": who, "assignee_base": r.get("assignee", ""),
                     "assignee_month": month_who is not None, "manual": r.get("manual", ""), "docs": _docs(r),
                     "doc_suggest": [] if r.get("docs") else _suggest(r["name"]),
                     "note": r.get("note", ""), "windows": [[a.isoformat(), b.isoformat()] for a, b in occ],
                     "status": occ_status(r, prog.get(r["id"]), occ, shown[0]) if shown else prog.get(r["id"], {}).get("status", "todo"),
                     "notes": note_count(routine_key(r["id"], month))})
    first_bd = lambda row: row["windows"][0][0] if row["windows"] else "9999"
    rows.sort(key=lambda x: (first_bd(x), x["name"]))
    return {"month": month, "days": calendar_month(year, mon), "rows": rows,
            "business_days": len(business_days_of_month(year, mon)), "assignees": assignee_options()}


def _suggest(name: str) -> list[dict[str, Any]]:
    from . import procdocs

    try:
        return procdocs.suggest_cached(name) if procdocs.roots() else []
    except Exception:  # noqa: BLE001 - an unreachable folder must not break the routine screen
        return []


def _docs(r: dict[str, Any]) -> list[dict[str, Any]]:
    from pathlib import Path

    from . import procdocs

    return [procdocs.describe(Path(p)) for p in r.get("docs") or []]


# ---------- notes per executed task ----------

def routine_key(routine_id: str, month: str) -> str:
    return f"routine-{routine_id}-{month}"


def planner_key(task_id_or_title: str) -> str:
    return "planner-" + hashlib.sha1(task_id_or_title.encode("utf-8")).hexdigest()[:12]


def _note_path(key: str):
    if not re.fullmatch(r"(routine-[\w\-]+-\d{4}-\d{2}|(planner|note)-[0-9a-f]{12})", key or ""):
        raise ValueError("bad note key")
    return NOTES_DIR / f"{key}.jsonl"


def notes(key: str) -> list[dict[str, str]]:
    try:
        lines = _note_path(key).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def note_count(key: str) -> int:
    try:
        return sum(1 for _ in _note_path(key).open(encoding="utf-8"))
    except OSError:
        return 0


def add_note(key: str, text: str, title: str = "") -> dict[str, str]:
    text = text.strip()
    if not text:
        raise ValueError("メモが空です")
    path = _note_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": datetime.now().isoformat(timespec="minutes"), "text": text[:20000], "title": title[:200]}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def items_for_tasks(today: date) -> list[dict[str, Any]]:
    """This month's routine windows (mine, active) as rows for the unified task list."""
    month = today.strftime("%Y-%m")
    prog = progress(month)
    out = []
    for r in load_routines():
        if not (r.get("active") and r.get("mine")):
            continue
        occ = occurrences(r["rule"], today.year, today.month)
        if not occ:
            continue
        # one row per routine: the window that is current or next; after the last one, keep showing the last
        a, b = pick_occurrence(r, occ, prog.get(r["id"]), today)
        st = occ_status(r, prog.get(r["id"]), occ, a)
        out.append({"source": "routine", "id": r["id"], "title": r["name"], "due": b.isoformat(), "start": a.isoformat(),
                    "occurrence": a.isoformat() if _weekly(r) else "",
                    "window": describe(r["rule"]), "status": st, "key": routine_key(r["id"], month),
                    "notes": note_count(routine_key(r["id"], month))})
    return out


def items_for_month(year: int, month: int, today: date) -> list[dict[str, Any]]:
    """Routine rows for the unified task list of any month (mine, active, one row per routine)."""
    key_month = f"{year:04d}-{month:02d}"
    prog = progress(key_month)
    pivot = today if (today.year, today.month) == (year, month) else date(year, month, 1)
    out = []
    me = my_names()
    for r in load_routines():
        month_who = (prog.get(r["id"]) or {}).get("assignee")
        mine = r.get("mine") if month_who is None else any(n in me for n in _people(month_who))
        if not (r.get("active") and mine):
            continue
        occ = occurrences(r["rule"], year, month)
        if not occ:
            continue
        a, b = pick_occurrence(r, occ, prog.get(r["id"]), pivot)  # current / next window, else the last
        key = routine_key(r["id"], key_month)
        due = prog.get(r["id"], {}).get("due") or b.isoformat()  # owner may move it for this month
        out.append({"source": "routine", "id": r["id"], "title": r["name"], "due": due, "start": a.isoformat(),
                    "due_moved": bool(prog.get(r["id"], {}).get("due")),
                    "window": describe(r["rule"]), "status": occ_status(r, prog.get(r["id"]), occ, a),
                    "occurrence": a.isoformat() if _weekly(r) else "",
                    "month": key_month, "key": key, "notes": note_count(key), "docs": len(r.get("docs") or [])})
    return out


def set_due_override(routine_id: str, month: str, due: str) -> dict[str, str]:
    """Move this month's due date of one routine (e.g. done early / postponed). Empty = back to the rule."""
    if due:
        datetime.strptime(due, "%Y-%m-%d")
        if not due.startswith(month):
            raise ValueError("その月の日付を指定してください")
    data = progress(month)
    row = data.get(routine_id, {"status": "todo"})
    if due:
        row["due"] = due
    else:
        row.pop("due", None)
    row["updated"] = datetime.now().isoformat(timespec="minutes")
    data[routine_id] = row
    _write(PROGRESS_DIR / f"{month}.json", data)
    return row


def history(routine_id: str, months: int = 6, until: str | None = None) -> list[dict[str, Any]]:
    """The same routine in previous months: status, due override and number of notes (newest first)."""
    y, m = (int(x) for x in (until or datetime.now().strftime("%Y-%m")).split("-"))
    out = []
    for _ in range(months):
        key = f"{y:04d}-{m:02d}"
        p = progress(key).get(routine_id, {})
        out.append({"month": key, "status": p.get("status", ""), "due": p.get("due", ""),
                    "updated": p.get("updated", ""), "notes": note_count(routine_key(routine_id, key))})
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out
