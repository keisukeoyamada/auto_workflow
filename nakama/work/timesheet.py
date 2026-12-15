"""Timesheet (勤務表): half-month screenshots -> hours per day; monthly actuals, forecasts and overtime pay.

Flow: paste a screenshot of the timesheet (half a month) in 勤怠 > 勤務表 -> Claude reads the totals rows
(no tools) -> hours per day, and hours per charge code per day, are stored. Storage (git-ignored, local only):
workspace/attendance/timesheet.json
  {"days": {"2026-11-16": {"working": 7.0, "schedule": 8.0, "overtime": 0.0, "leave": 1.0, "holiday": 0.0}},
   "codes": {"2026-11-16": {"CODE-1": 7.0}}, "code_names": {"CODE-1": "name on the sheet"},
   "imports": [{"at", "from", "to", "days", "previous": {date: old row or null}, "previous_codes": {...}}]}
Per code: the month's actual hours from the sheet, and the forecast hours split by each code's share of the
worked hours in the same last-3-months window as the overtime average.

Forecast: business days not on the sheet yet count `daily_hours` (0 on a day off in the Kintai calendar,
half on a half-day off) plus the average overtime per worked day of the last 3 months with data.
Pay: hourly = monthly_salary / standard_hours; overtime x hourly x overtime_rate, and over60_rate for the
part above 60 h a month (Labor Standards Act art. 37). fleet.yaml (git-ignored):
  timesheet:
    monthly_salary: 300000   # the monthly amount overtime pay is based on (yen)
    standard_hours: 160      # monthly scheduled hours (hourly = salary / this)
    overtime_rate: 1.25
    over60_rate: 1.5
    daily_hours: 8
    member: "表示名"          # your name in the Kintai calendar (else team.yaml `me` / owner.name)
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from ..config import WORKSPACE_DIR, load_fleet, load_team

FILE = WORKSPACE_DIR / "attendance" / "timesheet.json"
CALENDAR = WORKSPACE_DIR / "attendance" / "outbox" / "calendar.json"  # written by Kintai
XLSX = WORKSPACE_DIR / "attendance" / "勤務表.xlsx"
FIELDS = ("working", "schedule", "overtime", "leave", "holiday")
HALF_DAY = ("午前休", "午後休", "半休", "半日")
AVG_MONTHS = 3
TIME_RANGE = re.compile(r"(\d{1,2}):(\d{2})\s*[-~〜～–]\s*(\d{1,2}):(\d{2})")
LUNCH = (12 * 60, 13 * 60)  # an hour-off range over lunch does not count the lunch hour
_lock = threading.Lock()
Ask = Callable[[bytes, str, str], Awaitable[tuple[str, float]]]

READ_SYSTEM = (
    "あなたは勤務表（タイムシート）のスクリーンショットを読み取る係です。数字だけを JSON で返します。\n"
    "画面: 列 = 日付（月/日と曜日）、行 = チャージコードごとの時間と、下の集計行"
    "（Total hours / Work Schedule / Daily Overtime / Working Hours / Statutory Holiday）。\n"
    "日ごとに次を返す: working = Working Hours の値、schedule = Work Schedule の値、overtime = Daily Overtime の値、"
    "leave = 休暇系のチャージコード（Vacation・有休・Leave など）の時間の合計、holiday = 祝日系（Public Holiday など）の時間。"
    "空欄は 0。\n"
    "返す形（これ以外は書かない）: {\"from\": \"YYYY-MM-DD\", \"to\": \"YYYY-MM-DD\", "
    "\"days\": [{\"date\": \"YYYY-MM-DD\", \"working\": 0, \"schedule\": 0, \"overtime\": 0, \"leave\": 0, \"holiday\": 0}], "
    "\"codes\": [{\"code\": \"チャージコード（画面の表記どおり）\", \"name\": \"コードの説明（画面にあれば。無ければ空）\", "
    "\"kind\": \"work か leave か holiday\", \"hours\": {\"YYYY-MM-DD\": 0}}], "
    "\"notes\": \"読み取りに自信がない箇所（日本語・短く）\"}\n"
    "codes はチャージコードの行ごと（集計行は入れない）。hours は時間のある日だけ。人名は返さない。年は画面の日付表示や曜日から決める。"
    "読めない数字は推測せず 0 にして notes に書く。"
)


_cfg: tuple[float, dict[str, Any]] = (-1e9, {})


def config() -> dict[str, Any]:
    """fleet.yaml `timesheet:`; kept 5 s (one page asks for it ~60 times, and parsing the YAML each time took seconds)."""
    global _cfg
    if time.monotonic() - _cfg[0] > 5:
        _cfg = (time.monotonic(), dict(getattr(load_fleet(), "timesheet", None) or {}))
    return dict(_cfg[1])


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def load() -> dict[str, Any]:
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    return {"days": dict(data.get("days") or {}), "codes": dict(data.get("codes") or {}),
            "code_names": dict(data.get("code_names") or {}), "imports": list(data.get("imports") or [])}


def _save(data: dict[str, Any]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, FILE)


def _today() -> date:
    return datetime.now(ZoneInfo(load_fleet().timezone)).date()


# ---------- reading a screenshot ----------

def clean_read(data: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Claude's reply -> {date: row}; unknown keys dropped, hours clamped to 0-24 and rounded to 0.1."""
    out: dict[str, dict[str, float]] = {}
    for d in data.get("days") or []:
        if not isinstance(d, dict):
            continue
        try:
            day = date.fromisoformat(str(d.get("date", ""))).isoformat()
        except ValueError:
            continue
        out[day] = {f: round(min(24.0, max(0.0, _num(d.get(f)))), 1) for f in FIELDS}
    if not out:
        raise ValueError("日付ごとの時間を読み取れませんでした（勤務表の集計行が写っているか確認してください）")
    return out


def clean_codes(data: dict[str, Any], days: dict[str, dict]) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, str]]]:
    """Claude's codes -> ({date: {code: hours}} for the days read, {code: {name, kind}}); bad rows dropped."""
    per_day: dict[str, dict[str, float]] = {d: {} for d in days}
    info: dict[str, dict[str, str]] = {}
    for c in data.get("codes") or []:
        if not isinstance(c, dict) or not str(c.get("code") or "").strip() or not isinstance(c.get("hours"), dict):
            continue
        code = str(c["code"]).strip()[:60]
        kind = c.get("kind") if c.get("kind") in ("work", "leave", "holiday") else "work"
        info[code] = {"name": str(c.get("name") or "").strip()[:80], "kind": kind}
        for d, h in c["hours"].items():
            v = round(min(24.0, max(0.0, _num(h))), 1)
            if str(d) in per_day and v > 0:
                per_day[str(d)][code] = round(per_day[str(d)].get(code, 0.0) + v, 1)
    return per_day, info


async def _read(image: bytes, media_type: str, ask: Ask | None) -> tuple[dict[str, Any], float]:
    from ..vision import ask_image, parse_json_reply

    today = _today()
    prompt = f"今日は {today.isoformat()}（{'月火水木金土日'[today.weekday()]}）です。この勤務表の日ごとの時間を読み取ってください。"
    if ask:
        text, cost = await ask(image, media_type, prompt)
    else:
        text, cost = await ask_image(image, media_type, prompt, READ_SYSTEM, str(config().get("model") or ""))
    return parse_json_reply(text), cost


def import_image(data_b64: str, media_type: str = "image/jpeg", ask: Ask | None = None) -> dict[str, Any]:
    """Blocking (20-60 s): read one screenshot and merge its days (later screenshots win)."""
    from ..state import record_cost, spend_on

    try:
        image = base64.b64decode(data_b64, validate=True)
    except ValueError as exc:
        raise ValueError("画像を読めませんでした") from exc
    if not image or len(image) > 8 * 1024 * 1024:
        raise ValueError("画像が空か大きすぎます（8 MB まで）")
    fleet = load_fleet()
    tz = ZoneInfo(fleet.timezone)
    now = datetime.now(tz)
    budget = float(fleet.limits.get("daily_budget_usd") or 0)
    if budget and sum(spend_on(now.date().isoformat(), tz).values()) >= budget:
        raise RuntimeError(f"日次予算 ${budget:.2f} に到達しているので読み取りませんでした")
    raw, cost = asyncio.run(_read(image, media_type, ask))
    record_cost("timesheet", now, cost, 1, False)
    return {**_merge(raw, clean_read(raw), now, "screenshot"), "cost_usd": round(cost, 4)}


def _merge(raw: dict[str, Any], days: dict[str, dict[str, float]], now: datetime, source: str) -> dict[str, Any]:
    """Store the days read (later reads win) and remember the previous values for undo_last."""
    codes, info = clean_codes(raw, days)
    with _lock:
        data = load()
        previous = {d: data["days"].get(d) for d in days}
        previous_codes = {d: data["codes"].get(d) for d in days}
        data["days"].update(days)
        data["codes"].update(codes)  # a later screenshot replaces the day's codes as a whole
        data["code_names"].update(info)
        data["imports"] = (data["imports"] + [{"at": now.isoformat(timespec="minutes"), "from": min(days), "to": max(days),
                                               "days": len(days), "previous": previous, "previous_codes": previous_codes,
                                               "notes": str(raw.get("notes") or "")[:300], "source": source}])[-30:]
        _save(data)
    return {"from": min(days), "to": max(days), "days": days, "codes": len(info), "notes": str(raw.get("notes") or "")[:300]}


# ---------- reading the timesheet site directly (fleet.yaml timesheet.reader) ----------
# A local command that signs in to the timesheet site, reads one half-month period and prints the same
# JSON as the screenshot reader ({"from", "to", "days": [...], "codes": [...], "notes"}), or
# {"error", "message"}. Nakama appends `--period YYYY-MM-DD` (the period's last day: the 15th or month end).
#   timesheet:
#     reader:
#       label: "勤務表サイトから読む"
#       command: ["uv", "run", "--directory", "C:/path/to/tool", "python", "C:/path/to/reader.py"]
#       timeout_sec: 300

_reader_lock = threading.Lock()


def _period_end(d: date) -> date:
    if d.day <= 15:
        return d.replace(day=15)
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def reader_periods(today: date) -> list[dict[str, str]]:
    """This half-month period and the one before (newest first), as the reader button offers them."""
    cur = _period_end(today)
    prev = _period_end(cur.replace(day=1) - timedelta(days=1)) if cur.day == 15 else cur.replace(day=15)
    return [{"end": e.isoformat(), "from": (e.replace(day=1) if e.day == 15 else e.replace(day=16)).isoformat(),
             "name": f"{e:%Y-%m} {'15P' if e.day == 15 else '30P'}"} for e in (cur, prev)]


def reader_info() -> dict[str, Any] | None:
    """What the 勤務表 tab needs to show the reader button; None when no reader is configured."""
    r = config().get("reader")
    if not isinstance(r, dict) or not isinstance(r.get("command"), list) or not r["command"]:
        return None
    return {"label": str(r.get("label") or "勤務表サイトから読む"), "periods": reader_periods(_today()),
            "busy": _reader_lock.locked()}


def _reader_reply(stdout: bytes) -> dict[str, Any]:
    """The last JSON object line of the reader's output (tools may print progress before it)."""
    for line in reversed(stdout.decode("utf-8", errors="replace").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                break
    raise ValueError("読み取りコマンドの出力を JSON として読めませんでした")


def import_from_reader(period: str = "", run: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Blocking (about 1-2 min): run the configured reader for one period and merge its days.

    The site shows the whole period, so only days that are filled in are kept: days after today and workdays
    with nothing booked yet stay forecast."""
    import subprocess

    r = config().get("reader")
    if not isinstance(r, dict) or not isinstance(r.get("command"), list) or not r["command"]:
        raise ValueError("fleet.yaml の timesheet.reader.command が未設定です")
    today = _today()
    try:
        end = date.fromisoformat(period) if period else _period_end(today)
    except ValueError as exc:
        raise ValueError(f"ピリオドの日付が不正です: {period}") from exc
    if _period_end(end) != end or end > _period_end(today):
        raise ValueError(f"ピリオドの最終日（15 日か月末・今のピリオドまで）を指定してください: {end}")
    if not _reader_lock.acquire(blocking=False):
        raise ValueError("いま読み取り中です。終わるまでお待ちください")
    try:
        cmd = [str(c) for c in r["command"]] + ["--period", end.isoformat()]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console window on Windows (the browser still shows)
        try:
            proc = (run or subprocess.run)(cmd, capture_output=True, stdin=subprocess.DEVNULL,  # no console: see __main__
                                           timeout=int(_num(r.get("timeout_sec"), 300)), creationflags=flags)
        except FileNotFoundError as exc:
            raise ValueError(f"読み取りコマンドが見つかりません: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ValueError("読み取りが時間切れになりました（サインイン待ちのままなら、開いたブラウザでサインインしてから再実行）") from exc
        raw = _reader_reply(proc.stdout or b"")
        if raw.get("error") or proc.returncode:
            raise ValueError(f"読み取りに失敗しました: {raw.get('message') or raw.get('error') or f'終了コード {proc.returncode}'}")
    finally:
        _reader_lock.release()
    # A workday with nothing booked has not been entered on the site yet: leave it to the forecast, like a day
    # with no screenshot. Days off (no schedule) are kept, but only once the period has something booked.
    booked = lambda row: row["working"] + row["leave"] + row["holiday"] > 0  # noqa: E731
    rows = {d: row for d, row in clean_read(raw).items() if d <= today.isoformat()}
    if not any(booked(row) for row in rows.values()):
        raise ValueError(f"このピリオドは勤務表サイトにまだ時間が入っていません（{str(raw.get('notes') or '').strip() or '未入力'}）。"
                         "入力してから読んでください")
    keep = {d: row for d, row in rows.items() if booked(row) or (row["schedule"] == 0 and d < today.isoformat())}
    return _merge(raw, keep, datetime.now(ZoneInfo(load_fleet().timezone)), "reader")


def undo_last() -> dict[str, Any]:
    """Put back the days as they were before the last screenshot."""
    with _lock:
        data = load()
        if not data["imports"]:
            raise ValueError("取り消せる取り込みがありません")
        last = data["imports"].pop()
        for d, old in (last.get("previous") or {}).items():
            if old is None:
                data["days"].pop(d, None)
            else:
                data["days"][d] = old
        for d, old in (last.get("previous_codes") or {}).items():
            if old is None:
                data["codes"].pop(d, None)
            else:
                data["codes"][d] = old
        _save(data)
    return {"undone": f"{last.get('from')}〜{last.get('to')}"}


# ---------- Kintai: planned days off ----------

def my_names() -> set[str]:
    names = {str(config().get("member") or "").strip()}
    try:
        names |= {str(m.get("name") or "").strip() for m in load_team().get("members") or [] if isinstance(m, dict) and m.get("me")}
    except Exception:  # noqa: BLE001 - team.yaml is optional
        pass
    names.add(str((load_fleet().owner or {}).get("name") or "").strip())
    return {n for n in names if n and n != "Your Name"}


def planned_leave() -> dict[str, dict[str, str]]:
    """{date: {kind, level, hours}} of my days off in the Kintai calendar (level off / partial)."""
    try:
        cal = json.loads(CALENDAR.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    names, out = my_names(), {}
    for e in cal.get("entries") or []:
        if isinstance(e, dict) and str(e.get("member", "")).strip() in names and e.get("level") in ("off", "partial"):
            out[str(e.get("date", ""))] = {k: str(e.get(k, "")) for k in ("kind", "level", "hours")}
    return out


def _leave_hours(leave: dict[str, str] | None, daily: float) -> float:
    """Hours off on a planned day: all of it (off), half (half-day kinds), else none (time change etc.)."""
    if not leave:
        return 0.0
    if leave.get("level") == "off":
        return daily
    kind = leave.get("kind", "")
    if any(k in kind for k in HALF_DAY):
        return daily / 2
    m = TIME_RANGE.search(leave.get("hours", ""))
    if m and "休" in kind:  # hourly leave such as 有休 16:00-19:00 (a 時間変更 is not time off)
        h1, m1, h2, m2 = map(int, m.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        lunch = max(0, min(end, LUNCH[1]) - max(start, LUNCH[0]))
        return min(daily, max(0.0, (end - start - lunch) / 60))
    return 0.0


# ---------- months ----------

def _months_between(a: date, b: date) -> list[tuple[int, int]]:
    out, y, m = [], a.year, a.month
    while (y, m) <= (b.year, b.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _avg_basis(days: dict[str, dict], before: date) -> dict[str, Any]:
    """Overtime per worked day over the last AVG_MONTHS months (before `before`'s month) that have data,
    with what it was made of (shown on hover so the forecast can be checked by hand)."""
    by_month: dict[str, list[float]] = {}
    for d, r in days.items():
        if d < before.replace(day=1).isoformat() and _num(r.get("working")) > 0:
            by_month.setdefault(d[:7], []).append(_num(r.get("overtime")))
    used = sorted(by_month)[-AVG_MONTHS:]
    recent = [v for k in used for v in by_month[k]]
    return {"avg": round(sum(recent) / len(recent), 2) if recent else 0.0, "months": used,
            "overtime": round(sum(recent), 1), "days": len(recent),
            "per_month": [{"month": k, "days": len(by_month[k]), "overtime": round(sum(by_month[k]), 1)} for k in used]}


def _avg_overtime(days: dict[str, dict], before: date) -> float:
    return _avg_basis(days, before)["avg"]


def pay(overtime_hours: float) -> dict[str, Any] | None:
    cfg = config()
    salary = _num(cfg.get("monthly_salary"))
    if salary <= 0:
        return None
    hourly = salary / max(1.0, _num(cfg.get("standard_hours"), 160))
    rate, over60 = _num(cfg.get("overtime_rate"), 1.25), _num(cfg.get("over60_rate"), 1.5)
    base, extra = min(overtime_hours, 60.0), max(0.0, overtime_hours - 60.0)
    return {"hourly": round(hourly), "amount": round(base * hourly * rate + extra * hourly * over60)}


def month(year: int, mon: int, data: dict | None = None, today: date | None = None,
          leave: dict | None = None) -> dict[str, Any]:
    """One month: actual hours from the sheet, forecast for business days not on it yet, overtime pay."""
    from ..bizdays import business_days_of_month, holiday_kind, holidays

    data, today = data or load(), today or _today()
    leave = planned_leave() if leave is None else leave
    daily = _num(config().get("daily_hours"), 8)
    basis = _avg_basis(data["days"], date(year, mon, 1) if (year, mon) <= (today.year, today.month) else today)
    avg_ot = basis["avg"]
    biz = {d.isoformat() for d in business_days_of_month(year, mon)}
    hol = holidays()
    first = date(year, mon, 1)
    last = (first.replace(year=year + 1, month=1) if mon == 12 else first.replace(month=mon + 1)) - timedelta(days=1)
    rows, leave_days, tot = [], [], {k: 0.0 for k in ("schedule", "working", "overtime", "f_schedule", "f_working", "f_overtime")}
    for i in range((last - first).days + 1):
        d = (first + timedelta(days=i)).isoformat()
        r, lv = data["days"].get(d), leave.get(d)
        row = {"date": d, "wd": "月火水木金土日"[(first + timedelta(days=i)).weekday()], "business": d in biz,
               "holiday": (hol.get(d) or {}).get("name", ""), "hol_kind": holiday_kind(d), "leave": lv, "actual": r, "forecast": None}
        if r:
            for k in ("schedule", "working", "overtime"):
                tot[k] += _num(r.get(k))
        elif d in biz:  # not on the sheet yet: what the day is expected to be
            sched = max(0.0, daily - _leave_hours(lv, daily))
            ot = avg_ot if sched > 0 else 0.0
            row["forecast"] = {"schedule": sched, "working": round(sched + ot, 2), "overtime": ot, "past": d < today.isoformat()}
            tot["f_schedule"] += sched
            tot["f_working"] += sched + ot
            tot["f_overtime"] += ot
        if lv and d in biz and _leave_hours(lv, daily) > 0:
            leave_days.append({"date": d, "kind": lv.get("kind", ""), "hours": round(_leave_hours(lv, daily), 2), "on_sheet": bool(r)})
        rows.append(row)
    ot_total = tot["overtime"] + tot["f_overtime"]
    r1 = {k: round(v, 1) for k, v in tot.items()}
    return {"month": f"{year:04d}-{mon:02d}", "business_days": len(biz), "avg_overtime": avg_ot,
            "actual": {k: r1[k] for k in ("schedule", "working", "overtime")},
            "forecast": {"schedule": r1["f_schedule"], "working": r1["f_working"], "overtime": r1["f_overtime"]},
            "total": {"schedule": round(tot["schedule"] + tot["f_schedule"], 1), "working": round(tot["working"] + tot["f_working"], 1),
                      "overtime": round(ot_total, 1)},
            "on_sheet": sum(1 for r in rows if r["actual"]), "missing_past": sum(1 for r in rows if r["forecast"] and r["forecast"]["past"]),
            "pay": pay(ot_total), "pay_actual": pay(tot["overtime"]), "halves": _halves(rows, last, today),
            "basis": {**basis, "daily": daily, "forecast_days": sum(1 for r in rows if r["forecast"] and r["forecast"]["schedule"] > 0),
                      "leave_days": leave_days},
            "report": _report(mon, tot), "codes": _codes(data, rows, basis["months"]), "days": rows}


def _codes(data: dict[str, Any], rows: list[dict], window: list[str]) -> dict[str, Any]:
    """Hours per charge code: actual (the sheet) and forecast (forecast working hours split by each work
    code's share of the coded work hours in `window`, the months the overtime average uses)."""
    names = data["code_names"]
    actual: dict[str, float] = {}
    for r in rows:
        for c, h in (data["codes"].get(r["date"]) or {}).items():
            actual[c] = actual.get(c, 0.0) + _num(h)
    base: dict[str, float] = {}
    for d, cs in data["codes"].items():
        if d[:7] in window:
            for c, h in cs.items():
                if (names.get(c) or {}).get("kind", "work") == "work":
                    base[c] = base.get(c, 0.0) + _num(h)
    fc_hours = sum(_num((r["forecast"] or {}).get("working")) for r in rows)
    whole = sum(base.values())
    forecast = {c: fc_hours * h / whole for c, h in base.items()} if whole else {}
    out = [{"code": c, "name": (names.get(c) or {}).get("name", ""), "kind": (names.get(c) or {}).get("kind", "work"),
            "actual": round(actual.get(c, 0.0), 1), "forecast": round(forecast.get(c, 0.0), 1),
            "total": round(actual.get(c, 0.0) + forecast.get(c, 0.0), 1), "share": round(base.get(c, 0.0) / whole, 3) if whole else 0.0}
           for c in set(actual) | set(forecast)]
    on_sheet = [r["date"] for r in rows if r["actual"]]
    return {"rows": sorted(out, key=lambda x: (-x["total"], x["code"])), "window": [m for m in window if any(d[:7] == m for d in data["codes"])],
            "unread_days": sum(1 for d in on_sheet if d not in data["codes"]), "forecast_hours": round(fc_hours, 1),
            "forecast_unsplit": round(fc_hours, 1) if fc_hours and not whole else 0.0}


def _report(mon: int, tot: dict[str, float]) -> str:
    """One line for the monthly 'working + overtime forecast' report (hours, actual + forecast)."""
    work, ot = tot["working"] + tot["f_working"], tot["overtime"] + tot["f_overtime"]
    line = f"{mon}月 実働見込み {work:.1f}h（勤務 {work - ot:.1f}h＋残業 {ot:.1f}h）"
    return line + (f"／うち実績 {tot['working']:.1f}h（残業 {tot['overtime']:.1f}h）" if tot["working"] else "")


def _halves(rows: list[dict], last: date, today: date) -> list[dict[str, Any]]:
    """15P (1st-15th) and 30P (16th-end): hours (actual / forecast) and whether the screenshot is in.
    status: done (every business day on the sheet), open (period not over yet), missing (over, nothing on
    the sheet), partial (over, some business days missing)."""
    out = []
    for name, lo, hi in (("15P", 1, 15), ("30P", 16, last.day)):
        part = [r for r in rows if lo <= int(r["date"][8:]) <= hi]
        biz = [r for r in part if r["business"]]
        on = sum(1 for r in biz if r["actual"])
        a = {k: round(sum(_num((r["actual"] or {}).get(k)) for r in part), 1) for k in ("working", "overtime")}
        f = {k: round(sum(_num((r["forecast"] or {}).get(k)) for r in part), 1) for k in ("working", "overtime")}
        if not biz or on == len(biz):
            status = "done"
        elif today <= last.replace(day=hi):
            status = "open"
        else:
            status = "partial" if any(r["actual"] for r in part) else "missing"
        out.append({"name": name, "from": part[0]["date"], "to": part[-1]["date"], "business_days": len(biz), "on_sheet": on,
                    "actual": a, "forecast": f, "total": {k: round(a[k] + f[k], 1) for k in a}, "status": status})
    return out


def overview(selected: str = "", ahead: int = 3) -> dict[str, Any]:
    """Months from the first one on the sheet to `ahead` months ahead, plus the selected month's days."""
    data, today, leave = load(), _today(), planned_leave()
    start = min([date.fromisoformat(d) for d in data["days"]] + [today])
    end_m = (today.month - 1 + ahead) % 12 + 1
    end = date(today.year + (today.month - 1 + ahead) // 12, end_m, 1)
    months = [month(y, m, data, today, leave) for y, m in _months_between(start, end)]
    sel = next((m for m in months if m["month"] == selected), None) or next(m for m in months if m["month"] == today.isoformat()[:7])
    cfg = config()
    first = min(data["days"])[:7] if data["days"] else ""
    missing = [{"month": m["month"], **{k: h[k] for k in ("name", "from", "to", "status", "business_days", "on_sheet")}}
               for m in months if first and m["month"] >= first for h in m["halves"] if h["status"] in ("missing", "partial")]
    return {"today": today.isoformat(), "months": [{k: v for k, v in m.items() if k != "days"} for m in months],
            "first_month": first, "missing_periods": missing,
            "selected": sel, "imports": [{k: v for k, v in i.items() if k != "previous"} for i in data["imports"][-5:]][::-1],
            "gaps": leave_gaps(today, data, leave), "xlsx": str(XLSX), "reader": reader_info(),
            "settings": {"salary": _num(cfg.get("monthly_salary")) > 0, "standard_hours": _num(cfg.get("standard_hours"), 160),
                         "overtime_rate": _num(cfg.get("overtime_rate"), 1.25), "over60_rate": _num(cfg.get("over60_rate"), 1.5),
                         "daily_hours": _num(cfg.get("daily_hours"), 8), "names": bool(my_names())}}


def leave_gaps(today: date | None = None, data: dict | None = None, leave: dict | None = None,
               back: int = 14, ahead: int = 21) -> list[dict[str, Any]]:
    """My planned days off (Kintai) around today that the timesheet does not show as leave yet."""
    today, data = today or _today(), data or load()
    leave = planned_leave() if leave is None else leave
    daily = _num(config().get("daily_hours"), 8)
    lo, hi = (today - timedelta(days=back)).isoformat(), (today + timedelta(days=ahead)).isoformat()
    out = []
    for d, lv in sorted(leave.items()):
        need = _leave_hours(lv, daily)
        r = data["days"].get(d) or {}
        if lo <= d <= hi and need > 0 and _num(r.get("leave")) + _num(r.get("holiday")) < need:
            out.append({"date": d, "kind": lv.get("kind", ""), "hours": need, "on_sheet": bool(r)})
    return out


# ---------- Excel ----------

def export_xlsx() -> dict[str, Any]:
    """workspace/attendance/勤務表.xlsx: a summary sheet (months, actual + forecast, chart) and one sheet per month."""
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Font, PatternFill

    ov = overview()
    data, today, leave = load(), _today(), planned_leave()
    wb = Workbook()
    ws = wb.active
    ws.title = "集計"
    head = ["月", "営業日", "所定(実績)", "実働(実績)", "残業(実績)", "所定(予測込み)", "実働(予測込み)", "残業(予測込み)", "残業代(予測込み・円)"]
    ws.append(head)
    for m in ov["months"]:
        ws.append([m["month"], m["business_days"], m["actual"]["schedule"], m["actual"]["working"], m["actual"]["overtime"],
                   m["total"]["schedule"], m["total"]["working"], m["total"]["overtime"], (m["pay"] or {}).get("amount")])
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.column_dimensions["A"].width = 10
    for col in "BCDEFGHI":
        ws.column_dimensions[col].width = 15
    n = len(ov["months"]) + 1
    chart = BarChart()
    chart.title, chart.y_axis.title = "残業時間（月別・予測込み）", "時間"
    chart.add_data(Reference(ws, min_col=8, min_row=1, max_row=n), titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=n))
    chart.height, chart.width = 7, 18
    ws.add_chart(chart, f"A{n + 3}")
    gray = PatternFill("solid", fgColor="EEEEEE")
    for m in ov["months"]:
        y, mo = int(m["month"][:4]), int(m["month"][5:])
        full = month(y, mo, data, today, leave)
        sh = wb.create_sheet(m["month"])
        sh.append(["日付", "曜日", "区分", "所定", "実働", "残業", "休暇", "祝日", "休み予定（Kintai）"])
        for r in full["days"]:
            a, f = r["actual"], r["forecast"]
            src = a or f or {}
            kind = "実績" if a else ("予測" if f else ("祝日" if r["holiday"] else "休日"))
            sh.append([r["date"], r["wd"], kind, src.get("schedule"), src.get("working"), src.get("overtime"),
                       (a or {}).get("leave"), (a or {}).get("holiday"), (r["leave"] or {}).get("kind", "")])
            if not r["business"]:
                for c in sh[sh.max_row]:
                    c.fill = gray
        for c in sh[1]:
            c.font = Font(bold=True)
        sh.column_dimensions["A"].width, sh.column_dimensions["I"].width = 12, 18
    XLSX.parent.mkdir(parents=True, exist_ok=True)
    tmp = XLSX.with_name("~勤務表.tmp.xlsx")
    wb.save(tmp)
    try:
        os.replace(tmp, XLSX)
    except PermissionError as exc:
        tmp.unlink(missing_ok=True)
        raise ValueError("勤務表.xlsx を Excel で開いているので上書きできません。閉じてからもう一度") from exc
    return {"path": str(XLSX), "months": len(ov["months"])}
