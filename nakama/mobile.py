"""Phone home screen settings (dashboard, width <= 640px): tile order, 「表示優先」 Personal features and
the month-end 「クレジット精算」 row.

Everything lives in workspace/ui/mobile.json (this server only; all of workspace/ is git-ignored):
  {"order": ["cal", ...], "priority": ["rongo", ...], "credit_done": {"202610": "2026-11-02T09:00:00"}}
A missing or broken file means the default layout. `priority` is separate from fleet.yaml `enabled`:
it only chooses what the phone home shows first, and only enabled features can be switched on.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta
from typing import Any

from . import bizdays
from .config import WORKSPACE_DIR

FILE = WORKSPACE_DIR / "ui" / "mobile.json"
PRIORITY_FEATURES = ("rongo", "credit")  # Personal features that can be pinned (tab ids)
_KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_MAX_KEYS = 40
_lock = threading.Lock()


def _read() -> dict[str, Any]:
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict[str, Any]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_name(FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(FILE)


def _keys(v: Any) -> list[str]:
    out: list[str] = []
    for x in v if isinstance(v, list) else []:
        if isinstance(x, str) and _KEY.fullmatch(x) and x not in out:
            out.append(x)
    return out[:_MAX_KEYS]


def _enabled_features() -> set[str]:
    from .family import credit
    from .personal import rongo

    from . import spaces

    out = set()
    if spaces.feature_on("credit", credit.config()):
        out.add("credit")
    if spaces.feature_on("rongo", rongo.config()):
        out.add("rongo")
    return out


def layout() -> dict[str, list[str]]:
    d = _read()
    on = _enabled_features()
    return {"order": _keys(d.get("order")), "priority": [k for k in _keys(d.get("priority")) if k in on]}


def set_layout(order: Any = None, priority: Any = None) -> dict[str, list[str]]:
    """Save what is given (None = keep). Unknown / not-enabled priority ids are refused."""
    with _lock:
        d = _read()
        if order is not None:
            if not isinstance(order, list):
                raise ValueError("order はリストで指定してください")
            d["order"] = _keys(order)
        if priority is not None:
            if not isinstance(priority, list):
                raise ValueError("priority はリストで指定してください")
            want = _keys(priority)
            on = _enabled_features()
            bad = [k for k in want if k not in PRIORITY_FEATURES or k not in on]
            if bad:
                raise ValueError("有効でない機能は表示優先にできません: " + ", ".join(bad))
            d["priority"] = want
        _write(d)
    return layout()


# ---------- 月末のクレジット精算 ----------

def _month_key(y: int, m: int) -> str:
    return f"{y:04d}{m:02d}"


def credit_period(today: date) -> str:
    """The month being settled: this month from its last business day on, otherwise last month (it stays
    open until it is marked done)."""
    last = bizdays.nth_business_day(today.year, today.month, -1)
    if last is None or today < last:
        y, m = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        return _month_key(y, m)
    return _month_key(today.year, today.month)


def _imported_since(month: str) -> bool:
    """Has a statement been imported on/after the last business day of `month` (the 取込 of that settlement)?"""
    from .family import credit

    y, m = int(month[:4]), int(month[4:])
    start = bizdays.nth_business_day(y, m, -1) or date(y, m, 1)
    folder = credit.DIR / "statements"
    if not folder.exists():
        return False
    for p in folder.glob("*.json"):
        try:
            at = json.loads(p.read_text(encoding="utf-8"))["source"]["imported_at"]
            if datetime.fromisoformat(at).date() >= start:
                return True
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return False


def credit_row(today: date | None = None) -> dict[str, Any]:
    """{"show", "month", "imported"}: no amounts, names or accounts, only the state."""
    from .family import credit

    today = today or date.today()
    month = credit_period(today)
    if not credit.enabled():
        return {"show": False, "month": month, "imported": False}
    data = _read()
    done = data.get("credit_done")
    finished = isinstance(done, dict) and month in done
    snz = data.get("credit_snooze")
    until = snz.get(month) if isinstance(snz, dict) else None
    snoozed = isinstance(until, str) and until > today.isoformat()
    return {"show": not finished and not snoozed, "month": month, "imported": _imported_since(month)}


def credit_snooze(today: date | None = None) -> dict[str, Any]:
    """Hide this month's クレジット reminder until today + 10 calendar days (can be pressed again)."""
    from . import reminders
    from .family import credit

    credit._require_enabled()
    today = today or date.today()
    month = credit_period(today)
    with _lock:
        d = _read()
        snz = d.get("credit_snooze") if isinstance(d.get("credit_snooze"), dict) else {}
        snz[month] = (today + timedelta(days=reminders.SNOOZE_DAYS)).isoformat()
        d["credit_snooze"] = snz
        _write(d)
    return credit_row(today)


def credit_done(today: date | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Mark the current settlement done. Refused until that month's statement has been imported."""
    from .family import credit

    credit._require_enabled()
    today = today or date.today()
    month = credit_period(today)
    if not _imported_since(month):
        raise ValueError("取込がまだ済んでいません（クレジット精算タブで明細を取り込んでから完了にしてください）")
    with _lock:
        d = _read()
        done = d.get("credit_done") if isinstance(d.get("credit_done"), dict) else {}
        done[month] = (now or datetime.now()).isoformat(timespec="seconds")
        d["credit_done"] = done
        _write(d)
    return credit_row(today)


def view(today: date | None = None) -> dict[str, Any]:
    return layout() | {"credit": credit_row(today)}
