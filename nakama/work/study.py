"""勉強部屋: one study folder (exam prep etc.) shown as a tab - exam dates, today's plan, links, notes.

fleet.yaml (one sub tab per room, up to MAX_ROOMS):
  study:
    enabled: true
    rooms:
      - {title: "資格 A", root: "C:/path/to/study/a"}
      - {title: "英語", root: "C:/path/to/study/english"}
  (the older single-folder form `title:` + `root:` is read as one room)

The folder is the source of truth (edit it in your editor / Obsidian). The page only writes one thing:
the 状態 cell of a plan row (⬜ / 🟦 / ✅), via set_status.
  - ics/*.ics           exam (or any) appointments -> countdown list
  - *.md                notes; tables with 開始 / 終了 columns are read as the plan (WBS),
                        URLs anywhere become the link list
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import ConfigError, load_fleet

MAX_MD_BYTES = 300_000
MAX_ROOMS = 6  # the page has this many sub tab slots
DONE_MARKS = ("✅", "完了", "done")
_URL = re.compile(r"https?://[^\s)|<>」）]+")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_DATE = re.compile(r"^(?:(\d{4})/)?(\d{1,2})/(\d{1,2})")


class StudyError(ValueError):  # shown to the user as a 400 by the UI dispatcher
    pass


def rooms(cfg: dict | None = None) -> list[dict[str, Any]]:
    """[{title, root, exists}] from fleet.yaml study (empty when off)."""
    if cfg is None:
        try:
            cfg = load_fleet().study or {}
        except ConfigError:
            return []
    if not cfg.get("enabled"):
        return []
    raw = cfg.get("rooms") or ([{"title": cfg.get("title"), "root": cfg.get("root")}] if cfg.get("root") else [])
    out = []
    for r in raw[:MAX_ROOMS]:
        if isinstance(r, dict) and r.get("root"):
            root = Path(str(r["root"]))
            out.append({"title": str(r.get("title") or root.name), "root": str(root), "exists": root.is_dir()})
    return out


def _config(room: int) -> dict[str, Any]:
    all_rooms = rooms()
    if not all_rooms:
        raise StudyError("fleet.yaml の study で enabled: true と rooms（タイトルとフォルダ）を書くと使えます")
    if not 0 <= room < len(all_rooms):
        raise StudyError("その勉強部屋はありません")
    return {"title": all_rooms[room]["title"], "root": Path(all_rooms[room]["root"])}


# ---------- ics: appointments ----------

def _ics_time(value: str, tz: ZoneInfo) -> datetime | None:
    try:
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).astimezone(tz)
        if "T" in value:
            return datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=tz)
        return datetime.strptime(value, "%Y%m%d").replace(tzinfo=tz)
    except ValueError:
        return None


def parse_ics(text: str, tz: ZoneInfo) -> list[dict[str, Any]]:
    """VEVENTs as {title, start, end, location, detail} (ISO strings, local time)."""
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold continued lines
    events, cur = [], None
    for line in text.splitlines():
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT" and cur is not None:
            if cur.get("start"):
                events.append(cur)
            cur = None
        elif cur is not None and ":" in line:
            key, value = line.split(":", 1)
            key = key.split(";")[0]
            if key == "SUMMARY":
                cur["title"] = value
            elif key in ("DTSTART", "DTEND"):
                when = _ics_time(value, tz)
                if when:
                    cur["start" if key == "DTSTART" else "end"] = when.isoformat(timespec="minutes")
            elif key == "LOCATION":
                cur["location"] = value
            elif key == "DESCRIPTION":
                cur["detail"] = value.replace("\\n", "\n").replace("\\,", ",")
    return events


# ---------- markdown: plan rows and links ----------

def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _md_day(text: str, today: date) -> date | None:
    """'12/26（土）' -> the nearest such date around today (the plan spans a few months)."""
    m = _MD_DATE.match(re.sub(r"[*\s]", "", text))
    if not m:
        return None
    year = int(m.group(1)) if m.group(1) else today.year
    try:
        d = date(year, int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if not m.group(1):  # no year: pick the year that puts it within ~6 months of today
        if (d - today).days < -183:
            d = d.replace(year=year + 1)
        elif (d - today).days > 183:
            d = d.replace(year=year - 1)
    return d


def plan_rows(md: str, today: date) -> list[dict[str, Any]]:
    """Rows of every table that has 開始 and 終了 columns (a WBS), with the heading they sit under."""
    rows, header, section = [], None, ""
    for line in md.splitlines():
        if line.startswith("#"):
            section, header = line.lstrip("#").strip(), None
            continue
        if not line.lstrip().startswith("|"):
            header = None
            continue
        cells = _cells(line)
        if header is None:
            header = cells if "開始" in cells and "終了" in cells else []
            continue
        if not header or set("".join(cells)) <= set("-: "):
            continue
        row = dict(zip(header, cells))
        start, end = _md_day(row.get("開始", ""), today), _md_day(row.get("終了", ""), today)
        if not start:
            continue
        status = row.get("状態", "")
        rows.append({"section": section, "id": row.get(header[0], ""), "task": row.get("タスク", "") or row.get(header[1], ""),
                     "start": start.isoformat(), "end": (end or start).isoformat(), "hours": row.get("工数", ""),
                     "goal": row.get("完了条件", ""), "status": status, "done": any(k in status for k in DONE_MARKS)})
    return rows


def links(md: str) -> list[dict[str, str]]:
    """(label, url) pairs: [text](url), table rows '| label | url |', and 'label: url' lines."""
    out: list[dict[str, str]] = []
    for line in md.splitlines():
        found = _MD_LINK.findall(line)
        if not found:
            for url in _URL.findall(line):
                label = line.split(url)[0]
                label = re.sub(r"[|*`\-]+", " ", label).strip().rstrip(":：").strip() or url
                found.append((label.split("  ")[-1], url))
        out.extend({"label": label.strip(), "url": url} for label, url in found)
    seen, unique = set(), []
    for link in out:
        if link["url"] not in seen:
            seen.add(link["url"])
            unique.append(link)
    return unique


# ---------- the one write: a plan row's 状態 cell ----------

STATUSES = ("⬜", "🟦", "✅")


def set_status(room: int, file: str, row_id: str, status: str) -> dict[str, Any]:
    """Set the 状態 cell of the plan row whose first cell is row_id in <root>/<file>, keeping the rest of the line."""
    if status not in STATUSES:
        raise StudyError("状態は ⬜ / 🟦 / ✅ のどれかです")
    root = _config(room)["root"]
    path = root / file
    if path.parent != root or path.suffix != ".md" or not path.is_file():  # only a .md directly in the room folder
        raise StudyError("そのファイルは更新できません")
    raw = path.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(newline)
    header: list[str] | None = None
    for i, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            header = None
            continue
        cells = _cells(line)
        if header is None:
            header = cells if "開始" in cells and "終了" in cells and "状態" in cells else []
            continue
        if header and cells and cells[0] == row_id.strip():
            parts = line.split("|")  # parts[0] is what is left of the first "|"
            parts[header.index("状態") + 1] = f" {status} "
            lines[i] = "|".join(parts)
            path.write_bytes(newline.join(lines).encode("utf-8"))
            return {"ok": True, "id": row_id, "status": status}
    raise StudyError(f"{file} に {row_id} の行（状態の列つき）が見つかりません")


# ---------- the tab ----------

def overview(room: int = 0) -> dict[str, Any]:
    cfg = _config(room)
    tz = ZoneInfo(load_fleet().timezone)
    now = datetime.now(tz)
    today = now.date()
    root: Path = cfg["root"]
    if not root.is_dir():  # not made yet: the page explains what to put there
        return {"title": cfg["title"], "root": str(root), "missing": True, "today": today.isoformat(), "events": [], "plan": [],
                "now": [], "overdue": [], "next": [], "plan_total": 0, "plan_done": 0, "links": [], "docs": []}
    events = []
    for path in sorted(root.glob("**/*.ics")):
        for ev in parse_ics(path.read_text(encoding="utf-8", errors="replace"), tz):
            start = datetime.fromisoformat(ev["start"])
            events.append(ev | {"file": path.name, "days_left": (start.date() - today).days, "past": start < now})
    events.sort(key=lambda e: e["start"])
    docs, plan, link_list = [], [], []
    for path in sorted(root.glob("*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")[:MAX_MD_BYTES]
        docs.append({"name": path.name, "content": text})
        plan += [r | {"file": path.name} for r in plan_rows(text, today)]
        link_list += links(text)
    seen = set()
    link_list = [x for x in link_list if not (x["url"] in seen or seen.add(x["url"]))]
    iso, week = today.isoformat(), (today + timedelta(days=7)).isoformat()
    open_rows = [r for r in plan if not r["done"]]
    return {
        "title": cfg["title"], "root": str(root), "today": iso, "missing": False,
        "events": events, "plan": plan,
        "now": [r for r in open_rows if r["start"] <= iso <= r["end"]],
        "overdue": [r for r in open_rows if r["end"] < iso],
        "next": [r for r in open_rows if iso < r["start"] <= week],
        "plan_total": len(plan), "plan_done": sum(r["done"] for r in plan),
        "links": link_list, "docs": docs,
    }
