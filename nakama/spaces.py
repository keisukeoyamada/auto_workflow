"""Which space this instance serves: Work / Personal / Family (one image, one container per space).

- Work      (work PC):  tasks, WBS, meetings, attendance, sales, records.
- Personal  (home NAS): the owner's own tasks, the Analects, private Gmail / Calendar.
- Family    (home NAS): chores and the credit card split, shared with the household.

Set NAKAMA_SPACE (compose) or `space:` in config/fleet.yaml. Unset = "all": every space in one
instance, which is how a single install behaved before the split (nothing changes until you opt in).
`space_links` in fleet.yaml gives the other spaces' URLs for the switcher at the top of the page.
"""
from __future__ import annotations

import os

from .config import ConfigError, load_fleet

SPACES = ("work", "personal", "family")
ALL = "all"
# Optional features (fleet.yaml `<name>.enabled`) and the space each one belongs to
FEATURE_SPACE = {"credit": "family", "kaji": "family", "rongo": "personal"}
# Feed items that only make sense at work (meetings, overtime, WBS, ticketing, workday nudges)
WORK_NOTICES = frozenset({"meeting", "overtime", "wbs", "script", "escalated", "attention", "created", "close", "append",
                          "unclear", "dup", "unassigned", "log", "lunch", "break", "evening"})


def current() -> str:
    """The space this instance serves, or "all" when none is set (or the value is unknown)."""
    value = os.environ.get("NAKAMA_SPACE", "").strip().lower()
    if value == ALL:  # explicit: every space, whatever fleet.yaml says
        return ALL
    if not value:
        try:
            value = str(getattr(load_fleet(), "space", "") or "").strip().lower()
        except ConfigError:
            value = ""
    return value if value in SPACES else ALL


def has(space: str) -> bool:
    """True when this instance serves `space` (always true for "all")."""
    cur = current()
    return cur == ALL or cur == space


def feature_on(name: str, cfg: dict | None) -> bool:
    """An optional feature is on when enabled in fleet.yaml and its space is served here."""
    return bool((cfg or {}).get("enabled")) and has(FEATURE_SPACE.get(name, ALL))


def links() -> dict[str, str]:
    """Other spaces' URLs (fleet.yaml `space_links`); only http(s) URLs for known spaces are kept."""
    try:
        raw = getattr(load_fleet(), "space_links", None) or {}
    except ConfigError:
        return {}
    return {k: str(v) for k, v in raw.items()
            if k in SPACES and isinstance(v, str) and v.startswith(("http://", "https://"))}


def info() -> dict:
    """What the page needs to draw the space switcher."""
    return {"space": current(), "space_links": links()}
