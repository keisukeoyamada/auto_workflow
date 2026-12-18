"""稼働予定/実績: the member's rows in a shared daily work-record workbook (plan hours and actual hours per task).

config/fleet.yaml (local):
  workplan:
    path: C:/path/to/work_record.xlsx   # shared workbook (often open in Excel by someone, AutoSave)
    member: "Name"                      # 作業者 column value to read / update
    sheet: Sheet1                       # the daily rows (default Sheet1)
    header_row: 3

The tab can change path / member (workspace/workplan/settings.json wins over fleet.yaml).
Columns (1-based): B 作業分類 C 大分類 D 小分類 E 作業概要 G 作業名 H 内容 I 見込/実績 J 対応日
K 見込工数 L 実績工数 N 作業者. Rows of one day are grouped per person; below the last dated row the
sheet keeps blank rows that already carry the formulas, so new rows are written there (no insert).

Reading uses the workbook open in Excel (COM) when it is open, else a copy of the file (openpyxl).
Writing only ever happens through Excel (the open workbook, or the file opened in Excel the way a
person would), only on explicit request, and every target cell is re-checked right before writing.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import WORKSPACE_DIR, load_fleet

SETTINGS = WORKSPACE_DIR / "workplan" / "settings.json"
# Column numbers are read from the header row each time (the sheet's columns get added / removed); these are the
# fallback. HEADERS: key -> header text (exact) or a prefix ending with "*".
COLS = {"kind": 2, "major": 3, "minor": 4, "menu": 5, "task": 7, "content": 8, "flag": 9, "date": 10,
        "plan": 11, "actual": 12, "who": 14}
HEADERS = {"kind": "作業分類", "major": "大分類", "minor": "小分類", "menu": "作業概要", "task": "作業名", "content": "内容",
           "flag": "見込/実績", "date": "対応日", "plan": "見込工数*", "actual": "実績工数*", "who": "作業者",
           "transfer": "移管作業"}  # optional; filled from past rows of the same task (see transfer_for)
TRANSFER_KIND = "運用"   # only these rows take 移管作業 (the sheet greys it out for 管理 / その他)
YELLOW, NO_FILL = 65535, -4142  # Interior.Color yellow / ColorIndex xlNone
REQUIRED = ("task", "date", "plan", "actual", "who")
TEXT_KEYS = ("kind", "major", "minor", "menu", "task", "content", "flag")
CACHE = WORKSPACE_DIR / "workplan" / "cache.json"  # parsed rows of the closed workbook, keyed by its mtime + size
HEADER_FILE = WORKSPACE_DIR / "workplan" / "header.json"  # the header row last confirmed + a pending change
WIDTH = 30  # columns read (the same for the open workbook, the file copy and writes, so headers compare)
_cache: dict[str, Any] = {}
_lock = threading.Lock()


class WorkplanError(ValueError):
    pass


# ---------- settings ----------

def settings() -> dict[str, Any]:
    base = dict(getattr(load_fleet(), "workplan", None) or {})
    try:
        base.update({k: v for k, v in json.loads(SETTINGS.read_text(encoding="utf-8")).items() if v})
    except (OSError, ValueError):
        pass
    return {"path": str(base.get("path") or ""), "member": str(base.get("member") or ""),
            "sheet": str(base.get("sheet") or "Sheet1"), "header_row": int(base.get("header_row") or 3),
            "day_start": str(base.get("day_start") or "10:00"), "lunch": str(base.get("lunch") or "13:00-14:00")}


def save_settings(path: str, member: str) -> dict[str, Any]:
    path, member = path.strip().strip('"'), member.strip()
    if path and not path.lower().endswith((".xlsx", ".xlsm")):
        raise WorkplanError("Excel ファイル（.xlsx / .xlsm）のパスを入れてください")
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps({"path": path, "member": member}, ensure_ascii=False, indent=1), encoding="utf-8")
    _cache.clear()
    return settings()


# ---------- reading ----------

def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def _as_date(v: Any) -> date | None:
    if isinstance(v, datetime):
        return date(v.year, v.month, v.day)
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and 30000 < v < 80000:  # Excel serial day
        return date(1899, 12, 30) + timedelta(days=int(v))
    return None


def _num(v: Any) -> float:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return 0.0


def _open_book(path: str, open_if_closed: bool):
    """The workbook in the running Excel (matched by file name), else None / opened in Excel on request."""
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    name = _nfc(Path(path).name)
    try:
        xl = win32com.client.GetObject(Class="Excel.Application")
    except Exception:  # noqa: BLE001 - Excel is not running
        xl = None
    if xl is not None:
        for wb in xl.Workbooks:
            if _nfc(wb.Name) == name:
                return wb
    if not open_if_closed:
        return None
    if xl is None:
        xl = win32com.client.Dispatch("Excel.Application")
    xl.Visible = True  # opened the way a person would, so co-authoring / AutoSave behave as usual
    return xl.Workbooks.Open(path)


def _values_com(path: str, sheet: str) -> list[tuple] | None:
    wb = _open_book(path, open_if_closed=False)
    if wb is None:
        return None
    ws = wb.Worksheets(sheet)
    last = ws.UsedRange.Row + ws.UsedRange.Rows.Count - 1
    return list(ws.Range(ws.Cells(1, 1), ws.Cells(last, WIDTH)).Value)  # one COM call for the whole block


def _values_copy(path: str, sheet: str) -> list[tuple]:
    from openpyxl import load_workbook

    if not Path(path).is_file():
        raise WorkplanError(f"Excel が見つかりません: {path}")
    tmp = Path(tempfile.mkdtemp()) / "book.xlsx"
    try:
        shutil.copyfile(path, tmp)  # the original may be locked by Excel / sync
        wb = load_workbook(tmp, read_only=True, data_only=True)
        rows = [tuple(r[:WIDTH]) for r in wb[sheet].iter_rows(values_only=True)]
        wb.close()
        return rows
    finally:
        shutil.rmtree(tmp.parent, ignore_errors=True)


def detect_columns(header: tuple) -> dict[str, int]:
    """1-based column of each key from the header row's texts. Missing optional columns (e.g. 見込/実績) are left out."""
    found: dict[str, int] = {}
    for c, v in enumerate(header, start=1):
        text = str(v or "").strip().replace("\n", "")
        for key, name in HEADERS.items():
            if key in found:
                continue
            if (name.endswith("*") and text.startswith(name[:-1])) or text == name:
                found[key] = c
    missing = [HEADERS[k].rstrip("*") for k in REQUIRED if k not in found]
    if missing:
        raise WorkplanError(f"見出し行（{settings()['header_row']} 行目）に「{'・'.join(missing)}」の列が見つかりません。シートの見出しを確認してください")
    return found


def _header_texts(header: tuple) -> list[str]:
    texts = [str(v or "").strip().replace("\n", "") for v in header]
    while texts and not texts[-1]:
        texts.pop()
    return texts


def _letter_of(col: int) -> str:
    s = ""
    while col:
        col, rem = divmod(col - 1, 26)
        s = chr(65 + rem) + s
    return s


def header_diff(old: list[str], new: list[str]) -> list[str]:
    """Human-readable changes between two header rows (removed / added / moved columns)."""
    out = []
    for c, name in enumerate(old, start=1):
        if name and name not in new:
            out.append(f"{_letter_of(c)} 列「{name}」が無くなった")
    for c, name in enumerate(new, start=1):
        if name and name not in old:
            out.append(f"{_letter_of(c)} 列に「{name}」が増えた")
        elif name and name in old and old.index(name) + 1 != c:
            out.append(f"「{name}」が {_letter_of(old.index(name) + 1)} 列 → {_letter_of(c)} 列に移った")
    blanks_old, blanks_new = old.count(""), new.count("")
    if blanks_old != blanks_new:
        out.append(f"見出しの空いた列が {blanks_old} → {blanks_new} 個")
    return out or ["列の並びが変わった"]


def _header_state() -> dict[str, Any]:
    try:
        return json.loads(HEADER_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _used_width(texts: list[str]) -> int:
    """The last column this app reads or writes: the rightmost header it knows (作業者 etc.)."""
    width = 0
    for c, text in enumerate(texts, start=1):
        if any((n.endswith("*") and text.startswith(n[:-1])) or text == n for n in HEADERS.values()):
            width = c
    return width


def _note_header(texts: list[str]) -> None:
    """First read: remember the header. Later reads: a different header becomes a pending change (writes stop),
    unless only columns right of the ones this app uses changed: then it is adopted at once and just noted."""
    st = _header_state()
    now = datetime.now().isoformat(timespec="seconds")
    width = _used_width(st.get("header") or [])
    if not st.get("header"):
        st = {"header": texts, "at": now}
    elif texts == st["header"]:
        st.pop("pending", None)
    elif width and texts[:width] == st["header"][:width]:  # e.g. columns added / removed after 備考
        st = {"header": texts, "at": now, "auto": {"changes": header_diff(st["header"], texts), "at": now}}
    elif (st.get("pending") or {}).get("header") != texts:
        st["pending"] = {"header": texts, "changes": header_diff(st["header"], texts), "at": datetime.now().isoformat(timespec="seconds")}
    else:
        return
    HEADER_FILE.parent.mkdir(parents=True, exist_ok=True)
    HEADER_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def header_status() -> dict[str, Any]:
    """{changed, changes, at}: a header change seen and not yet confirmed (writes are stopped while changed)."""
    p = _header_state().get("pending")
    auto = _header_state().get("auto") or {}  # the last change adopted without asking (outside the used columns)
    return {"changed": bool(p), "changes": (p or {}).get("changes", []), "at": (p or {}).get("at", ""),
            "auto": auto.get("changes", []), "auto_at": auto.get("at", "")}


def confirm_header() -> dict[str, Any]:
    """The owner checked the new layout: adopt it, writes resume."""
    st = _header_state()
    if st.get("pending"):
        st = {"header": st["pending"]["header"], "at": datetime.now().isoformat(timespec="seconds")}
        HEADER_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    return header_status()


def _use_columns(found: dict[str, int]) -> None:
    COLS.clear()
    COLS.update(found)


def _file_stamp(path: str) -> list:
    st = os.stat(path)
    return [st.st_mtime_ns, st.st_size]


def load(force: bool = False) -> dict[str, Any]:
    """All rows of the member + where the blank rows start; cached for 60 s."""
    s = settings()
    if not s["path"] or not s["member"]:
        raise WorkplanError("Excel のパスと作業者名を設定してください（このタブの ⚙ 設定）")
    key = s["path"] + "|" + s["member"]
    with _lock:
        hit = _cache.get(key)
        if hit and not force and time.time() - hit["at"] < 60:
            return hit["data"]
        vals, source = None, "open"
        try:
            vals = _values_com(s["path"], s["sheet"])
        except Exception:  # noqa: BLE001 - COM trouble: fall back to the file
            vals = None
        if vals is None:  # closed in Excel: the saved parse is good while the file is unchanged
            stamp = _file_stamp(s["path"])
            try:
                disk = json.loads(CACHE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                disk = {}
            if (not force and disk.get("key") == key and disk.get("stamp") == stamp and disk.get("sheet") == s["sheet"]
                    and "transfers" in (disk.get("data") or {})):  # caches from before 移管作業 are parsed again
                _use_columns(disk["cols"])
                data = disk["data"] | {"source": "cache"}
                _cache[key] = {"at": time.time(), "data": data}
                return data
            vals, source = _values_copy(s["path"], s["sheet"]), "file"
        if len(vals) < s["header_row"]:
            raise WorkplanError(f"シート「{s['sheet']}」に見出し行（{s['header_row']} 行目）がありません")
        _note_header(_header_texts(tuple(vals[s["header_row"] - 1])))
        _use_columns(detect_columns(tuple(vals[s["header_row"] - 1])))
        width = max(COLS.values())
        rows, last_dated, catalog, transfers = [], s["header_row"], {}, {}
        for i, v in enumerate(vals, start=1):
            if i <= s["header_row"]:
                continue
            v = tuple(v) + (None,) * (width - len(v))
            day = _as_date(v[COLS["date"] - 1])
            if day:
                last_dated = i
                task = str(v[COLS["task"] - 1] or "").strip()
                if task:  # categories of every task name (anyone's rows), newest wins
                    catalog[task] = {k: str(v[COLS[k] - 1] or "").strip() for k in ("kind", "major", "minor", "menu")}
                    tv = str(v[COLS["transfer"] - 1] or "").strip() if "transfer" in COLS else ""
                    if tv:  # 移管作業 of the task (month tags dropped), newest wins
                        transfers[task_key(task)] = tv
            if not day or s["member"] not in str(v[COLS["who"] - 1] or ""):
                continue
            row = {k: (str(v[COLS[k] - 1] or "").strip() if k in COLS else "") for k in TEXT_KEYS}
            row.update(row=i, date=day.isoformat(), plan=_num(v[COLS["plan"] - 1]), actual=_num(v[COLS["actual"] - 1]),
                       transfer=str(v[COLS["transfer"] - 1] or "").strip() if "transfer" in COLS else "")
            rows.append(row)
        for row in rows:  # what the sheet would get: the known value, or ask at the evening meeting
            row["transfer_auto"], row["transfer_ask"] = transfer_for(row, transfers)
        data = {"rows": rows, "catalog": catalog, "transfers": transfers, "last_dated": last_dated, "source": source, "read_at": datetime.now().isoformat(timespec="seconds")}
        _cache[key] = {"at": time.time(), "data": data}
        if source == "file":  # keep the parse of the closed file (next start / next read skips the 2 MB workbook)
            try:
                CACHE.parent.mkdir(parents=True, exist_ok=True)
                CACHE.write_text(json.dumps({"key": key, "sheet": s["sheet"], "stamp": _file_stamp(s["path"]),
                                             "cols": dict(COLS), "data": data}, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return data


def task_key(task: str) -> str:
    """作業名 without its month tag, so 「問い合わせ対応（202612）」 and 「202612障害対応」 match the rows of other
    months."""
    t = unicodedata.normalize("NFKC", task or "")
    t = re.sub(r"[(]?\d{6}[)]?", "", t)
    return re.sub(r"\s+", " ", t).strip()


def transfer_for(row: dict[str, Any], transfers: dict[str, str]) -> tuple[str, bool]:
    """(移管作業 to write, ask?) for a row: 運用 rows take the value past rows of the same task had; a 運用 task never
    given one is to be asked (yellow). Other kinds, and rows that already have a value, get nothing."""
    if row.get("transfer") or str(row.get("kind") or "").strip() != TRANSFER_KIND:
        return "", False
    known = transfers.get(task_key(str(row.get("task") or "")), "")
    return known, not known


def _fill_transfer(ws, rr: int, row: dict[str, Any], transfers: dict[str, str]) -> str:
    """Write 移管作業 into an empty cell of a 運用 row, or paint it yellow to ask. Returns "filled" / "ask" / ""."""
    if "transfer" not in COLS:
        return ""
    cell = ws.Cells(rr, COLS["transfer"])
    if str(cell.Value or "").strip():
        return ""
    value, ask = transfer_for({**row, "transfer": ""}, transfers)
    if value:
        cell.Value = value
        if int(cell.Interior.Color) == YELLOW:  # asked earlier, answered by the catalog now
            cell.Interior.ColorIndex = NO_FILL
        return "filled"
    if ask:
        cell.Interior.Color = YELLOW
        return "ask"
    return ""


# ---------- views ----------

def _working_hours() -> dict[str, float]:
    from . import timesheet

    return {d: float(v.get("working") or 0) for d, v in timesheet.load()["days"].items()}


def summary(month: str = "", today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    month = month or today.strftime("%Y-%m")
    data = load()
    rows = [r for r in data["rows"] if r["date"].startswith(month)]
    worked = _working_hours()
    days: dict[str, dict[str, float]] = {}
    for r in rows:
        d = days.setdefault(r["date"], {"plan": 0.0, "actual": 0.0})
        d["plan"] += r["plan"]
        d["actual"] += r["actual"]
    out_days = []
    for d in sorted(days):
        w = worked.get(d)
        gap = None if w is None or d >= today.isoformat() else round(w - days[d]["actual"], 2)
        out_days.append({"date": d, "plan": round(days[d]["plan"], 2), "actual": round(days[d]["actual"], 2),
                         "working": w, "gap": gap})

    def group(key: str) -> list[dict[str, Any]]:
        g: dict[str, dict[str, float]] = {}
        for r in rows:
            x = g.setdefault(r[key] or "（空欄）", {"plan": 0.0, "actual": 0.0})
            x["plan"] += r["plan"]
            x["actual"] += r["actual"]
        return sorted(({"name": k, "plan": round(v["plan"], 2), "actual": round(v["actual"], 2)} for k, v in g.items()),
                      key=lambda x: -x["actual"] - x["plan"])

    months = sorted({r["date"][:7] for r in data["rows"]}, reverse=True)
    return {"settings": settings(), "source": data["source"], "read_at": data["read_at"], "month": month, "months": months,
            "header": header_status(),
            "days": out_days, "by_task": group("task"), "by_menu": group("menu"), "by_content": group("content")[:15]}


def _round_half(x: float) -> float:
    return round(x * 2) / 2


def propose_actuals(day: str) -> dict[str, Any]:
    """Actual hours for the day's rows: keep entered ones, spread the rest of the 勤怠 hours by the plan."""
    rows = [r for r in load()["rows"] if r["date"] == day]
    if not rows:
        return {"date": day, "rows": [], "target": None, "note": "この日の行がありません（先に予定を入れてください）"}
    target = _working_hours().get(day)
    fixed = sum(r["actual"] for r in rows if r["actual"])
    open_rows = [r for r in rows if not r["actual"]]
    plan_sum = sum(r["plan"] for r in open_rows) or 1.0
    rest = (target - fixed) if target is not None else sum(r["plan"] for r in open_rows)
    # scale the entered rows when every row is filled and the day differs from 勤怠, or when the entered rows
    # alone are already over 勤怠 (open rows then stay at 0; 11/4: 17.5h entered vs 勤怠 11.2h)
    rescale = target is not None and fixed and ((not open_rows and abs(target - fixed) >= 0.05) or fixed - target >= 0.05)
    out = []
    for r in rows:
        if rescale:  # every row is filled but the day differs from 勤怠: scale them all
            new = _round_half(r["actual"] * target / fixed)
        else:
            new = r["actual"] if r["actual"] else _round_half(max(0.0, rest) * r["plan"] / plan_sum)
        out.append({**r, "proposed": new})
    movable = out if rescale else [x for x in out if not x["actual"]]
    if target is not None and movable:  # put the rounding remainder on the biggest movable row
        # Excel takes 0.5h steps only: aim at 勤怠 rounded to 0.5h (11.2h -> 11h), never at 11.2 itself
        diff = _round_half(target - sum(x["proposed"] for x in out))
        big = max(movable, key=lambda x: x["actual"] if rescale else x["plan"])
        big["proposed"] = max(0.0, round(big["proposed"] + diff, 2))
    note = "勤怠（勤務表）にこの日の実働がないので、見込どおりの案です" if target is None else         "Excel の実績の合計が勤怠と違うので、比率を保って勤怠に合わせた案です" if rescale else ""
    return {"date": day, "rows": out, "target": target, "note": note,
            "plan_total": round(sum(r["plan"] for r in rows), 2), "actual_total": round(fixed, 2),
            "elapsed": elapsed_hours(day)}


def _hm(text: str) -> float:
    h, m = text.strip().split(":")
    return int(h) + int(m) / 60


def elapsed_hours(day: str, now: datetime | None = None) -> float | None:
    """Working hours from the usual start until now, without the lunch break (today only, else None)."""
    now = now or datetime.now()
    if day != now.date().isoformat():
        return None
    s = settings()
    try:
        start = _hm(s.get("day_start") or "10:00")
        l0, l1 = (_hm(x) for x in (s.get("lunch") or "13:00-14:00").split("-"))
    except ValueError:
        return None
    cur = now.hour + now.minute / 60
    worked = max(0.0, cur - start) - max(0.0, min(cur, l1) - max(start, l0))
    return round(max(0.0, worked), 2)


def apply_gaps(month: str, today: date | None = None) -> dict[str, Any]:
    """Every past day of the month whose actuals differ from 勤怠 by 0.5h or more: write the proposal."""
    today = today or date.today()
    done, skipped = [], []
    for d in summary(month, today)["days"]:
        if d["gap"] is None or abs(d["gap"]) < 0.5:
            continue
        prop = propose_actuals(d["date"])
        if not prop["rows"] or prop["target"] is None:
            skipped.append(d["date"])
            continue
        apply_actuals(d["date"], {str(r["row"]): {"actual": r["proposed"], "task": r["task"]} for r in prop["rows"]})
        done.append({"date": d["date"], "from": d["actual"], "to": prop["target"]})
    return {"month": month, "done": done, "skipped": skipped}


def propose_plan(day: str) -> dict[str, Any]:
    """Plan rows for a day: the member's rows of the latest earlier day, with yesterday's actual as the estimate."""
    data = load()
    have = [r for r in data["rows"] if r["date"] == day]
    if have:
        return {"date": day, "exists": True, "rows": have, "tsv": ""}
    before = sorted({r["date"] for r in data["rows"] if r["date"] < day})
    if not before:
        return {"date": day, "exists": False, "rows": [], "tsv": ""}
    base = [r for r in data["rows"] if r["date"] == before[-1]]
    rows = [{**{k: r[k] for k in TEXT_KEYS}, "date": day, "plan": r["actual"] or r["plan"], "actual": 0.0} for r in base]
    for r in rows:  # 移管作業 the new row will get (or be asked about)
        r["transfer_auto"], r["transfer_ask"] = transfer_for(r, data.get("transfers") or {})
    return {"date": day, "exists": False, "from": before[-1], "rows": rows, "tsv": to_tsv(rows), "layout": layout()}


def _letter(col: int) -> str:
    s = ""
    while col:
        col, rem = divmod(col - 1, 26)
        s = chr(65 + rem) + s
    return s


def layout() -> dict[str, Any]:
    """What a pasted row looks like in the current sheet: the keys from column B to 実績 (None = a column to leave
    empty), and the letters of the paste start and of 作業者 (typed by hand)."""
    by_col = {c: k for k, c in COLS.items()}
    keys = [by_col.get(c) if by_col.get(c) != "who" else None for c in range(2, COLS["actual"] + 1)]
    return {"keys": keys, "start": "B", "who": _letter(COLS["who"])}


def to_tsv(rows: list[dict[str, Any]]) -> str:
    """Tab-separated rows in the sheet's column order (see layout), pasted at column B."""
    keys = layout()["keys"]
    lines = []
    for r in rows:
        cells = []
        for k in keys:
            v = r.get(k, "") if k else ""
            if k == "date":
                v = str(v).replace("-", "/")
            elif k in ("plan", "actual"):
                v = f"{float(v or 0):g}"
            cells.append(str(v or "").replace("\t", " ").replace("\n", " "))
        lines.append("\t".join(cells))
    return "\n".join(lines)


def suggest(text: str, limit: int = 3) -> list[dict[str, Any]]:
    """Categories for a new task: the member's past rows with a similar 作業名 (B..E come from them)."""
    text = (text or "").strip()
    if not text:
        return []
    catalog = load()["catalog"]
    hits = [n for n in catalog if text in n or n in text]  # substring first, then fuzzy
    hits += [n for n in difflib.get_close_matches(text, list(catalog), n=limit * 2, cutoff=0.3) if n not in hits]
    return [{"task": n, **catalog[n]} for n in hits[:limit]]


# ---------- writing (through Excel, on request only) ----------

def _sheet_for_write():
    s = settings()
    wb = _open_book(s["path"], open_if_closed=True)
    ws = wb.Worksheets(s["sheet"])
    hr = s["header_row"]
    header = tuple(ws.Range(ws.Cells(hr, 1), ws.Cells(hr, WIDTH)).Value[0])
    _note_header(_header_texts(header))
    st = header_status()
    if st["changed"]:
        raise WorkplanError("共有 Excel の列の構成が変わったため、書き込みを止めています（" + "／".join(st["changes"][:4])
                            + "）。稼働予定/実績タブで確認してから書き込んでください")
    _use_columns(detect_columns(header))
    return s, ws


def apply_actuals(day: str, values: dict[str, Any]) -> dict[str, Any]:
    """Write 実績工数 (and 内容 when given) into the member's rows of the day.
    values: {row: hours} or {row: {"actual": h, "content": text, "task": the 作業名 shown}}. Every row is checked
    first (date + 作業者 + 作業名 still those of the row on screen), nothing is written if one differs, and the
    written cells are read back."""
    s, ws = _sheet_for_write()
    plan: list[tuple[int, float, str | None]] = []
    for row_s, v in values.items():
        r = int(row_s)
        v = v if isinstance(v, dict) else {"actual": v}
        who = str(ws.Cells(r, COLS["who"]).Value or "")
        d = _as_date(ws.Cells(r, COLS["date"]).Value)
        if s["member"] not in who or not d or d.isoformat() != day:
            raise WorkplanError(f"{r} 行目が {day} の {s['member']} さんの行ではなくなっています（並べ替え等）。読み直してください")
        if v.get("task") is not None and str(ws.Cells(r, COLS["task"]).Value or "").strip() != str(v["task"]).strip():
            raise WorkplanError(f"{r} 行目の作業名が画面と違います（「{str(ws.Cells(r, COLS['task']).Value or '')[:30]}」）。読み直してください")
        h = _round_half(float(v.get("actual") or 0))  # the sheet takes 0.5h steps: round instead of refusing (12/9)
        if not 0 <= h <= 24:
            raise WorkplanError(f"{r} 行目の時間が範囲外です: {h}")
        content = v.get("content")
        plan.append((r, h, None if content is None else str(content).strip()[:500]))
    transfers = _transfers_for_write() if "transfer" in COLS else {}
    marks = {"filled": 0, "ask": 0}
    for r, h, content in plan:
        ws.Cells(r, COLS["actual"]).Value = h
        if content is not None and str(ws.Cells(r, COLS["content"]).Value or "").strip() != content:
            ws.Cells(r, COLS["content"]).Value = content
        m = _fill_transfer(ws, r, {"kind": ws.Cells(r, COLS["kind"]).Value if "kind" in COLS else "",
                                   "task": ws.Cells(r, COLS["task"]).Value}, transfers)
        if m:
            marks[m] += 1
    bad = [r for r, h, content in plan  # read back: a co-author or a cell rule may have changed it
           if float(ws.Cells(r, COLS["actual"]).Value or 0) != h
           or (content is not None and str(ws.Cells(r, COLS["content"]).Value or "").strip() != content)]
    _cache.clear()
    if bad:
        raise WorkplanError(f"書いた値が Excel で確認できません（{', '.join(map(str, bad))} 行目）。Excel で確認してください")
    return {"date": day, "rows": [r for r, _, _ in plan], "verified": True, "transfer": marks}


MTG_WORDS = ("MTG", "ミーティング", "会議")


def mtg_rank(row: dict[str, Any]) -> int:
    """The owner's rule for a day's rows (12/10): タスク外MTG first, then the other meetings, then the rest."""
    text = " ".join(str(row.get(k) or "") for k in ("task", "content", "menu")).upper()
    if "タスク外MTG" in text:
        return 0
    return 1 if any(w in text for w in MTG_WORDS) else 2


def append_plan(day: str, rows: list[dict[str, Any]], extra: bool = False) -> dict[str, Any]:
    """Write a day's new plan rows by the sheet's order (12/11): the date blocks come first, then the members.
    The rows are always INSERTED (行の挿入, nothing is overwritten) and get the format and formulas of the row above:
    - the day already has someone's rows (e.g. 原口 12/11): right below the last row of that date;
    - no row of that date yet: right below the last row of an earlier date (or above the first later one).
    extra=True: add rows to a day the member already has (a task that came up during the day), among the member's
    rows of that day (member unit kept).
    Whatever the order on screen, meetings come first (mtg_rank): a new day is written in that order, and an added
    meeting goes in among the day's meetings (タスク外MTG at the very top) instead of below the last row."""
    if not rows:
        raise WorkplanError("書く行がありません")
    rows = sorted(rows, key=mtg_rank)  # stable: the screen's order is kept within each group
    s, ws = _sheet_for_write()
    last = ws.UsedRange.Row + ws.UsedRange.Rows.Count - 1
    same, mine, earlier, later = [], [], [], []  # rows of the day (anyone's / mine), of earlier and of later dates
    vals = ws.Range(ws.Cells(1, COLS["date"]), ws.Cells(last, COLS["who"])).Value  # 対応日 .. 作業者
    for i, v in enumerate(vals, start=1):
        d = _as_date(v[0]) if i > s["header_row"] else None
        if not d:
            continue
        iso = d.isoformat()
        if iso == day:
            same.append(i)
            if s["member"] in str(v[-1] or ""):
                mine.append(i)
        (earlier if iso < day else later if iso > day else []).append(i)
    if extra:
        if not mine:
            raise WorkplanError(f"{day} の行がまだありません。先に「今日の予定」を書き込んでください")
        return _insert_into_day(ws, s, day, rows, mine)
    if mine:  # never write the same day's plan twice
        raise WorkplanError(f"{day} の {s['member']} さんの行はもうあります（{mine[0]} 行目）。読み直してください")
    if same:                      # the date block exists: at its end (below the other members of the day)
        start, like = max(same) + 1, max(same)
    elif earlier:                 # date order: below the last row of an earlier date
        start, like = max(earlier) + 1, max(earlier)
    elif later:                   # only later dates on the sheet: above the first of them
        start = like = min(later)
    else:                         # an empty sheet: the first row under the header
        start = like = s["header_row"] + 1
    _insert_rows(ws, start, len(rows), like=like)
    serial = (date.fromisoformat(day) - date(1899, 12, 30)).days  # a serial day: pywin32 shifts datetimes by the timezone
    for k, row in enumerate(rows):
        _write_row(ws, start + k, row, serial, s["member"])
    bad = [start + k for k, row in enumerate(rows)  # read back
           if str(ws.Cells(start + k, COLS["task"]).Value or "") != (row.get("task") or "")
           or s["member"] not in str(ws.Cells(start + k, COLS["who"]).Value or "")]
    _cache.clear()
    if bad:
        raise WorkplanError(f"書いた行が Excel で確認できません（{', '.join(map(str, bad))} 行目）。Excel で確認してください")
    return {"date": day, "first_row": start, "count": len(rows)}


def _write_row(ws, rr: int, row: dict[str, Any], serial: int, member: str) -> None:
    for key in TEXT_KEYS:
        if key in COLS:
            ws.Cells(rr, COLS[key]).Value = row.get(key) or ""
    ws.Cells(rr, COLS["date"]).Value = serial
    ws.Cells(rr, COLS["plan"]).Value = float(row.get("plan") or 0)
    ws.Cells(rr, COLS["actual"]).Value = float(row.get("actual") or 0)
    ws.Cells(rr, COLS["who"]).Value = member
    if "transfer" in COLS:  # an inserted row copies the row above's fill: start clean, then fill / ask
        ws.Cells(rr, COLS["transfer"]).Value = ""
        ws.Cells(rr, COLS["transfer"]).Interior.ColorIndex = NO_FILL
        _fill_transfer(ws, rr, row, _transfers_for_write())


def _transfers_for_write() -> dict[str, str]:
    try:
        return load().get("transfers") or {}
    except WorkplanError:
        return {}


def _insert_into_day(ws, s: dict[str, Any], day: str, rows: list[dict[str, Any]], day_rows: list[int]) -> dict[str, Any]:
    """Add rows to a day the member already has: each one right below the last of the day's rows of the same or an
    earlier group (mtg_rank), or above the day's first row when there is none (a タスク外MTG goes to the very top)."""
    ranks = {i: mtg_rank({k: ws.Cells(i, COLS[k]).Value for k in ("task", "content", "menu")}) for i in day_rows}
    groups: dict[int, list[dict[str, Any]]] = {}
    for row in rows:  # rows are already in mtg_rank order
        pos = max((i for i in day_rows if ranks[i] <= mtg_rank(row)), default=day_rows[0] - 1) + 1
        groups.setdefault(pos, []).append(row)
    serial = (date.fromisoformat(day) - date(1899, 12, 30)).days
    placed: list[tuple[int, dict[str, Any]]] = []
    for pos in sorted(groups, reverse=True):  # bottom first, so the positions above stay valid
        like = pos - 1 if pos - 1 in day_rows else day_rows[0]
        _insert_rows(ws, pos, len(groups[pos]), like=like)
        placed = [(rr + len(groups[pos]), row) for rr, row in placed]  # rows written lower down moved down
        for k, row in enumerate(groups[pos]):
            _write_row(ws, pos + k, row, serial, s["member"])
            placed.append((pos + k, row))
    bad = [rr for rr, row in placed if str(ws.Cells(rr, COLS["task"]).Value or "") != (row.get("task") or "")
           or s["member"] not in str(ws.Cells(rr, COLS["who"]).Value or "")]
    _cache.clear()
    if bad:
        raise WorkplanError(f"書いた行が Excel で確認できません（{', '.join(map(str, bad))} 行目）。Excel で確認してください")
    return {"date": day, "first_row": min(rr for rr, _ in placed), "count": len(rows), "rows": sorted(rr for rr, _ in placed)}


def _insert_rows(ws, at: int, count: int, like: int) -> None:
    """Insert `count` whole rows at `at` (Excel's 行の挿入) and give them row `like`'s format and formulas
    (row numbers, sums: column A, M, P..U), so the sheet looks as if the rows had always been there."""
    ws.Range(ws.Rows(at), ws.Rows(at + count - 1)).Insert(-4121, 0)  # xlShiftDown, xlFormatFromLeftOrAbove
    src = like if like < at else like + count
    last_col = ws.UsedRange.Column + ws.UsedRange.Columns.Count - 1
    for c in range(1, last_col + 1):
        cell = ws.Cells(src, c)
        if cell.HasFormula:
            for k in range(count):
                ws.Cells(at + k, c).FormulaR1C1 = cell.FormulaR1C1  # relative references follow the new row


# ---------- reminders (the notice feed) ----------

def reminders(now: datetime) -> list[dict[str, str]]:
    """Morning: today's plan (and yesterday's actuals) by 10:15. Afternoon: today's actuals as of 15:00."""
    hm = now.strftime("%H:%M")
    if not ("09:30" <= hm < "11:00" or "14:45" <= hm < "16:00"):
        return []
    today = now.date().isoformat()
    rows = load()["rows"]
    out = []
    if hm < "11:00":
        if not any(r["date"] == today for r in rows):
            out.append({"key": f"workplan-plan-{today}", "title": "今日の稼働予定を Excel に入れてください（10:15 まで）"})
        prev = sorted({r["date"] for r in rows if r["date"] < today})
        if prev and not sum(r["actual"] for r in rows if r["date"] == prev[-1]):
            out.append({"key": f"workplan-actual-{prev[-1]}", "title": f"{prev[-1][5:].replace('-', '/')} の実績工数が空です"})
    elif any(r["date"] == today for r in rows) and not sum(r["actual"] for r in rows if r["date"] == today):
        out.append({"key": f"workplan-actual-{today}", "title": "今日の実績工数（15:00 時点）を入れてください"})
    return out
