"""MTG Tracker's numbers for the morning summary, read straight from its SQLite file (read-only, no Claude call).

The MTG Tracker repo is mounted read-only at /app/mtg (compose: NAKAMA_MTG_DIR). Only plain facts are picked
here: collection value, the owned cards that moved most, meta shares of the formats of your decks, the newest
deck / collection advice, unread shared articles and recent events. asa curates them into a few lines.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from ..config import ROOT

DEFAULT_DIR = ROOT / "mtg"     # the mounted MTG Tracker folder (config.yaml + data/mtg.sqlite)
MIN_JPY = 300                  # cheaper cards are noise in a "big movers" list
MIN_MOVE = 0.05                # +-5 %
TOP = 3


def _connect(base: Path) -> sqlite3.Connection | None:
    db = base / "data" / "mtg.sqlite"
    if not db.is_file():
        return None
    # immutable: never takes a lock or writes a journal next to the file (the mount is read-only anyway)
    return sqlite3.connect(f"file:{db.as_posix()}?mode=ro&immutable=1", uri=True)


def _formats(base: Path, conn: sqlite3.Connection) -> list[str]:
    """Formats of your tracked decks: config.yaml `decks:` plus decks/<name>.txt saved from the page (`# format: x`)."""
    decks: dict[str, str] = {}
    try:
        cfg = yaml.safe_load((base / "config.yaml").read_text(encoding="utf-8")) or {}
        decks |= {str(d.get("name")): str(d.get("format")) for d in cfg.get("decks") or [] if isinstance(d, dict) and d.get("format")}
    except (OSError, yaml.YAMLError):
        pass
    for f in sorted((base / "decks").glob("*.txt")):
        try:
            head = f.read_text(encoding="utf-8")[:2000]
        except OSError:
            continue
        m = re.search(r"^#\s*format:\s*([a-z]+)", head, re.MULTILINE)
        if m:
            decks.setdefault(f.stem, m.group(1))
    off = {d for d, a in conn.execute("SELECT deck, active FROM deck_state") if not a}
    return sorted({fmt for name, fmt in decks.items() if name not in off and not name.startswith("sample")})


def _before(conn: sqlite3.Connection, table: str, latest: str, days: int) -> str | None:
    """The newest date at least `days` before `latest` (or the oldest one there is)."""
    edge = (date.fromisoformat(latest) - timedelta(days=days)).isoformat()
    row = conn.execute(f"SELECT max(date) FROM {table} WHERE date <= ?", (edge,)).fetchone()  # noqa: S608 - fixed names
    if row and row[0]:
        return row[0]
    row = conn.execute(f"SELECT min(date) FROM {table} WHERE date < ?", (latest,)).fetchone()  # noqa: S608
    return row[0] if row else None


def _ja(conn: sqlite3.Connection, card: str) -> str:
    row = conn.execute("SELECT name_ja FROM card_names WHERE card = ?", (card,)).fetchone()
    return f"{row[0]}（{card}）" if row and row[0] else card


def _movers(conn: sqlite3.Connection, days: int) -> dict[str, Any]:
    latest = conn.execute("SELECT max(date) FROM prices").fetchone()[0]
    if not latest:
        return {}
    prev = _before(conn, "prices", latest, days)
    rows = []
    for card, lang in conn.execute("SELECT card, lang FROM collection"):
        source = "hareruya_jp" if lang == "ja" else "hareruya_en"
        price = {d: p for d, p in conn.execute(
            "SELECT date, price FROM prices WHERE card = ? AND source = ? AND date IN (?, ?)", (card, source, latest, prev))}
        now, then = price.get(latest), price.get(prev)
        if now and then and max(now, then) >= MIN_JPY and abs(now / then - 1) >= MIN_MOVE:
            rows.append({"card": _ja(conn, card), "from_jpy": round(then), "to_jpy": round(now), "pct": round((now / then - 1) * 100, 1)})
    rows.sort(key=lambda r: r["pct"])
    return {"from": prev, "to": latest, "up": rows[::-1][:TOP], "down": [r for r in rows if r["pct"] < 0][:TOP]}


def _assets(conn: sqlite3.Connection, days: int) -> dict[str, Any]:
    latest = conn.execute("SELECT max(date) FROM assets").fetchone()[0]
    if not latest:
        return {}
    prev = _before(conn, "assets", latest, days)
    val = dict(conn.execute("SELECT date, total_jpy FROM assets WHERE date IN (?, ?)", (latest, prev)).fetchall())
    out = {"date": latest, "total_jpy": round(val.get(latest) or 0)}
    if prev and val.get(prev):
        out |= {"since": prev, "change_jpy": round(val[latest] - val[prev])}
    return out


def _meta(conn: sqlite3.Connection, formats: list[str], days: int) -> list[dict[str, Any]]:
    out = []
    for fmt in formats:
        latest = conn.execute("SELECT max(date) FROM meta_shares WHERE format = ?", (fmt,)).fetchone()[0]
        if not latest:
            continue
        edge = (date.fromisoformat(latest) - timedelta(days=days)).isoformat()
        prev = conn.execute("SELECT max(date) FROM meta_shares WHERE format = ? AND date <= ?", (fmt, edge)).fetchone()[0]
        now = conn.execute("SELECT archetype, share_pct FROM meta_shares WHERE format = ? AND date = ? ORDER BY share_pct DESC LIMIT 5",
                           (fmt, latest)).fetchall()
        then = dict(conn.execute("SELECT archetype, share_pct FROM meta_shares WHERE format = ? AND date = ?", (fmt, prev)).fetchall()) if prev else {}
        out.append({"format": fmt, "date": latest, "since": prev,
                    "top": [{"archetype": a, "share_pct": s, **({"change": round(s - then[a], 1)} if a in then else {})} for a, s in now]})
    return out


def _advice(conn: sqlite3.Connection, today: date) -> list[dict[str, Any]]:
    edge = (today - timedelta(days=3)).isoformat()
    rows = conn.execute("SELECT deck, max(date), payload FROM advice WHERE date >= ? GROUP BY deck", (edge,)).fetchall()
    out = []
    for deck, day, payload in rows:
        try:
            p = json.loads(payload)
        except json.JSONDecodeError:
            continue
        out.append({"deck": deck, "date": day, "summary": str(p.get("summary", ""))[:400], "meta_changes": list(p.get("meta_changes") or [])[:2]})
    return out


def digest(today: date | None = None, base: Path | None = None, days: int = 7) -> dict[str, Any]:
    """The facts, or {"error": ...} when MTG Tracker is not mounted / unreadable."""
    base = base or DEFAULT_DIR
    today = today or date.today()
    conn = _connect(base)
    if conn is None:
        return {"error": "MTG Tracker のデータが見つかりません（.env の NAKAMA_MTG_DIR）"}
    try:
        with conn:
            coll = conn.execute("SELECT date, payload FROM collection_advice ORDER BY date DESC LIMIT 1").fetchone()
            arts = conn.execute("SELECT title, shared_on FROM articles WHERE status = 'done' AND read = 0 ORDER BY shared_on DESC LIMIT 5").fetchall()
            edge = (today - timedelta(days=14)).isoformat()
            events = conn.execute(
                "SELECT e.date, e.name, e.deck, group_concat(m.games, ' ') FROM events e LEFT JOIN matches m ON m.event_id = e.id "
                "WHERE e.date >= ? GROUP BY e.id ORDER BY e.date DESC", (edge,)).fetchall()
            return {
                "assets": _assets(conn, days),
                "movers": _movers(conn, days),
                "meta": _meta(conn, _formats(base, conn), days),
                "deck_advice": _advice(conn, today),
                "collection_advice": ({"date": coll[0], "summary": str(json.loads(coll[1]).get("summary", ""))[:400]} if coll else {}),
                "unread_articles": [{"title": t or "(無題)", "shared_on": d} for t, d in arts],
                "recent_events": [{"date": d, "name": n, "deck": k, "games": g or ""} for d, n, k, g in events],
            }
    except (sqlite3.Error, json.JSONDecodeError, ValueError) as exc:
        return {"error": f"MTG Tracker のデータを読めませんでした: {exc}"}
    finally:
        conn.close()
