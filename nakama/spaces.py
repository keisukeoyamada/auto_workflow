"""Which spaces this instance serves: Work / Personal / Family.

- Work      (work PC):  tasks, WBS, meetings, attendance, sales, records.
- Personal  (home NAS): the owner's own tasks, the Analects, private Gmail / Calendar.
- Family    (home NAS): chores and the credit card split, shared with the household
            (the family uses the guest login, which sees only NAKAMA_UI_GUEST_TABS).

Set NAKAMA_SPACE ("personal,family") or `space:` in config/fleet.yaml (a name or a list).
Unset = every space, which is how an install behaved before the split (nothing changes until you opt in).
`space_links` in fleet.yaml gives the URLs of spaces served elsewhere, for the switcher at the top.
"""
from __future__ import annotations

import os

from .config import ConfigError, load_fleet

SPACES = ("work", "personal", "family")
ALL = "all"
# Optional features (fleet.yaml `<name>.enabled`) and the space each one belongs to
FEATURE_SPACE = {"credit": "family", "kaji": "family", "rongo": "personal", "sysmon": "personal", "mtg": "personal", "house": "family", "morning": "personal", "study": "work"}
# Feed items that only make sense at work (meetings, overtime, WBS, ticketing, workday nudges)
WORK_NOTICES = frozenset({"meeting", "overtime", "timesheet", "deckprep", "wbs", "script", "escalated", "attention", "created", "close", "append",
                          "unclear", "dup", "unassigned", "log", "lunch", "break", "evening"})


def _parse(value) -> tuple[str, ...]:
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    names = {str(x).strip().lower() for x in items}
    return tuple(s for s in SPACES if s in names)


def served() -> tuple[str, ...]:
    """The spaces this instance serves, in SPACES order. Unset, "all" or only unknown names = every space."""
    env = os.environ.get("NAKAMA_SPACE", "").strip()
    if env.lower() == ALL:  # explicit: every space, whatever fleet.yaml says
        return SPACES
    value = env
    if not value:
        try:
            value = getattr(load_fleet(), "space", "") or ""
        except ConfigError:
            value = ""
    return _parse(value) or SPACES


def has(space: str) -> bool:
    """True when this instance serves `space`."""
    return space in served()


def feature_on(name: str, cfg: dict | None) -> bool:
    """An optional feature is on when enabled in fleet.yaml and its space is served here."""
    return bool((cfg or {}).get("enabled")) and has(FEATURE_SPACE.get(name, ""))


def links() -> dict[str, str]:
    """URLs of spaces served elsewhere (fleet.yaml `space_links`); only http(s) URLs for known spaces are kept."""
    try:
        raw = getattr(load_fleet(), "space_links", None) or {}
    except ConfigError:
        return {}
    here = served()
    return {k: str(v) for k, v in raw.items()
            if k in SPACES and k not in here and isinstance(v, str) and v.startswith(("http://", "https://"))}


def info() -> dict:
    """What the page needs to draw the space switcher."""
    return {"spaces": list(served()), "space_links": links()}
