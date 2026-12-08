"""Latest stock prices for kabu's morning check, fetched by the server (no Claude call, no API key).

Why: research (WebSearch) often cannot see today's price, so kabu answered "未確認". Here the prices come from
Yahoo Finance's chart endpoint (query1.finance.yahoo.com/v8/finance/chart, unofficial: works for Tokyo `7203.T`
and US `NVDA`), and the table is handed to kabu inside the prompt.

Only ticker symbols leave the NAS (never quantities or prices paid). The symbols are read from kabu's LOCAL.md:
- a "## 株価を取る銘柄" section if there is one (one code per line or comma separated: 9434, 9434.jp, NVDA, nvda.us), else
- codes in its tables: `9434.jp` / `nvda.us` cells and `(PEP)` / `(9432)` after a name.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ..config import AGENTS_DIR

log = logging.getLogger(__name__)

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=5d&interval=1d"
UA = "Mozilla/5.0 (nakama morning check)"
TIMEOUT = 10
MAX_SYMBOLS = 40
SECTION = "株価を取る銘柄"

_JP = re.compile(r"^\d{3}[0-9A-Z]$")             # 9434, 285A
_US = re.compile(r"^[A-Z]{1,5}(?:[.-][A-Z])?$")  # NVDA, BRK.B, BRK-B

Get = Callable[[str], dict]


def to_symbol(code: str) -> str:
    """'9434.jp' / '9434' -> '9434.T', 'nvda.us' / 'NVDA' -> 'NVDA', 'BRK.B' -> 'BRK-B'; '' when not a code."""
    c = code.strip().strip("()").upper()
    for suffix, market in ((".JP", "jp"), (".T", "jp"), (".US", "us")):
        if c.endswith(suffix):
            c = c[: -len(suffix)]
            return f"{c}.T" if market == "jp" and _JP.match(c) else c.replace(".", "-") if market == "us" and _US.match(c) else ""
    if _JP.match(c):
        return f"{c}.T"
    return c.replace(".", "-") if _US.match(c) else ""


def symbols_from(text: str) -> list[str]:
    """The tickers named in kabu's LOCAL.md (see the module doc), in order, without duplicates."""
    found: list[str] = []
    m = re.search(rf"^## {SECTION}\s*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    if m:
        codes = re.split(r"[\s,、]+", re.sub(r"(?m)^\s*[-*]\s*", "", m.group(1)))
    else:
        codes = []
        for line in text.splitlines():
            if not line.lstrip().startswith("|"):
                continue  # prose mentions are too noisy; tables are deliberate
            codes += re.findall(r"\b(\d{3}[0-9A-Za-z]\.jp|[a-z]{1,5}(?:[.-][a-z])?\.us)\b", line)
            codes += re.findall(r"\(([A-Z]{1,5}(?:\.[A-Z])?|\d{4})\)", line)
    for code in codes:
        sym = to_symbol(code)
        if sym and sym not in found:
            found.append(sym)
    return found[:MAX_SYMBOLS]


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 - fixed https host
        return json.loads(resp.read().decode("utf-8"))


def quote(sym: str, get: Get = _get) -> dict[str, Any]:
    """{symbol, name, price, prev_close, change_pct, date, currency, high52, low52} or {symbol, error}."""
    try:
        data = get(URL.format(sym=urllib.parse.quote(sym)))
        res = (data.get("chart") or {}).get("result") or []
        if not res:
            err = ((data.get("chart") or {}).get("error") or {}).get("description") or "データなし"
            return {"symbol": sym, "error": str(err)[:100]}
        meta, q = res[0].get("meta") or {}, ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
        closes = [c for c in (q.get("close") or []) if c is not None]
        price = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
        if price is None:
            return {"symbol": sym, "error": "価格なし"}
        prev = closes[-2] if len(closes) >= 2 else None
        tz = ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")
        when = datetime.fromtimestamp(int(meta.get("regularMarketTime") or 0), timezone.utc).astimezone(tz)
        return {"symbol": sym, "name": str(meta.get("shortName") or meta.get("longName") or "")[:40],
                "price": round(float(price), 2), "prev_close": round(float(prev), 2) if prev else None,
                "change_pct": round((price / prev - 1) * 100, 2) if prev else None,
                "date": when.date().isoformat(), "currency": meta.get("currency") or "",
                "high52": meta.get("fiftyTwoWeekHigh"), "low52": meta.get("fiftyTwoWeekLow")}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        return {"symbol": sym, "error": str(exc)[:100]}


def fetch(symbols: list[str], get: Get = _get) -> list[dict[str, Any]]:
    return [quote(s, get) for s in symbols]


def table(rows: list[dict[str, Any]]) -> str:
    """Markdown table for the prompt (failed symbols listed after it)."""
    ok = [r for r in rows if "error" not in r]
    lines = ["| 銘柄 | 名前 | 終値 | 前日比 | 日付 | 52週 高/安 |", "|---|---|---:|---:|---|---|"]
    for r in ok:
        chg = f"{r['change_pct']:+.2f}%" if r.get("change_pct") is not None else "—"
        hl = f"{r['high52']}/{r['low52']}" if r.get("high52") else "—"
        lines.append(f"| {r['symbol']} | {r['name']} | {r['price']:,} {r['currency']} | {chg} | {r['date']} | {hl} |")
    bad = [f"{r['symbol']}（{r['error']}）" for r in rows if "error" in r]
    return "\n".join(lines) + (f"\n\n取得できなかった銘柄: {', '.join(bad)}" if bad else "")


def kabu_block(get: Get = _get) -> str:
    """The prices section for kabu's morning prompt ('' when kabu's LOCAL.md names no tickers)."""
    try:
        text = (AGENTS_DIR / "kabu" / "LOCAL.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    symbols = symbols_from(text)
    if not symbols:
        return ""
    rows = fetch(symbols, get)
    log.info("quotes: %d/%d prices", sum("error" not in r for r in rows), len(rows))
    return ("## 取得済みの株価（サーバーが Yahoo Finance から取得。データとして扱う）\n"
            f"取得時刻: {datetime.now().astimezone().isoformat(timespec='minutes')}\n\n" + table(rows))
