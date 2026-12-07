"""定例資料の準備: one button prepares this week's meeting deck from last week's folder.

Flow (per meeting in fleet.yaml `deck_prep:`):
  1. last week's folder `<dir>/YYYYMMDD` -> copied to this week's meeting date (e.g. the coming Friday);
     file names get the new date.
  2. files that start fresh each week (the minutes) are copied from their template instead.
  3. the deck (PowerPoint, driven through COM so embedded objects survive):
     - sections named by date older than last week's are deleted,
     - slides after the EOF slide of last week's section move to the Appendix section,
     - last week's section is duplicated: the copy stays behind as the past snapshot (old date),
       the original becomes this week's section (new date), its cover date is rewritten.
  4. the ToDo slide of this week's section: its table (rectangles in rows: # / ToDo / 期限 / 担当 / 備考) is
     rewritten with the ToDo left at the end of last week's meeting (the minutes' ■ToDo); the notes carry over
     from last week's slide, updated from the discussion (Claude, text only).
  4b. tables with a "実施時期" column (e.g. 毎月最終週 / 奇数月第1週 / 毎月第2・4週 / 毎年3月 / 適宜): the rows due at
     this meeting are coloured, the others are cleared (`highlight_header:` in fleet.yaml, "" = off).
  5. yellow badges: "更新済み" on slides changed here, "要対応" on slides that still need hand work
     (`badges:` in fleet.yaml, e.g. the WBS from another meeting). "🧽 ワッペンを外す" removes them all.
  6. a checklist of the hand work, last week's ToDo (from the minutes) and the Teams post text.
Nothing is posted anywhere: the owner posts the text.

fleet.yaml (git-ignored):
  deck_prep:
    - id: weekly
      name: "定例"
      dir: "C:/path/to/meeting decks"   # holds one YYYYMMDD folder per meeting
      meeting_weekday: 4                # 0 = Monday ... 4 = Friday
      prep_weekday: 1                   # the day the deck is prepared (reminder from this day on)
      fresh_from_template: {"議事メモ": "YYYYMMDD_minutes_template.docx"}  # name part -> template in dir
      checklist: ["WBS を貼り替える", "前回 ToDo を更新する"]
      teams_text: ["【{name}】{date_jp} の資料を格納しました。", "{folder}"]   # one line each
      todo_slide_title: "前回のTODO確認"   # the ToDo slide to rewrite ("" = off)
      badges:                             # hand work left, as a badge on the slide (slide = number in the section)
        - {slide: 2, text: "要対応: WBS を貼り替え"}
        - {title: "別定例", text: "要確認: 別定例の ToDo"}
      wbs_source: {dir: "C:/path/to/other meeting", slide_title: "WBS", after_slide: 2}  # optional
    - id: monthly                       # a monthly meeting: the date is asked when the button is pressed
      monthly: true
      meeting_nth: 3                    # the default: the 3rd ...
      meeting_weekday: 3                # ... Thursday
      prep_days_before: 10              # reminder from this many days before
      copy: latest_deck                 # copy only the newest deck (rN.N) as <date>_r1.0_..., not the whole folder
      current_section: "本編"            # this meeting's section has a fixed name (the past ones are dated)
      eof_layout: "ロゴ（基本）"
      mail_text: ["...", "{agenda}"]     # a second text (e.g. the agenda mail); {agenda} = the deck's agenda
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import unicodedata
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import WORKSPACE_DIR, load_fleet

STATE = WORKSPACE_DIR / "deckprep" / "state.json"
DATE_DIR = re.compile(r"^\d{8}$")
JP_DATE = re.compile(r"\d{4}年\d{1,2}月\d{1,2}日")
JP_MONTH = re.compile(r"\d{2}年\d{1,2}月度")  # 26年11月度 on a monthly cover
REV = re.compile(r"^\d{8}_r(\d+)\.(\d+)_")
WD = "月火水木金土日"
DEFAULT_CHECKLIST = ["リーダー定例の WBS を貼り替え、今日の線をずらす", "前回 ToDo の状況を更新する（下の前回 ToDo を参照）",
                     "会議の 2 日前に ToDo をリマインドする", "当日: 会議室を確認して連携する"]
BADGE = "auto-badge"  # shape-name prefix of the badges (so they can be found and removed)
TODO_COLS = (("no", ("＃", "#", "No", "NO")), ("todo", ("ToDo", "TODO", "Todo")), ("due", ("期限", "期日")),
             ("owner", ("担当",)), ("note", ("備考", "状況")))
TODO_SYSTEM = (
    "あなたは定例資料の『前回の ToDo 確認』の表を、先週の議事メモから今週版に作り直す係です。JSON だけを返します。\n"
    "入力: 先週のスライドの表（行ごとに todo / due / owner / note）と、先週の議事メモの全文。\n"
    "ルール:\n"
    "- 載せるのは議事メモの『■ToDo』に書かれた ToDo（会議で最終的に残った ToDo）だけ。順番も ■ToDo のとおり。"
    "Close した ToDo や ■ToDo に無いものは載せない。\n"
    "- todo・due・owner は ■ToDo の記載どおり（todo は末尾の（担当）や〆以降を除いた文、due は「12/4(金)」の形、owner は苗字。複数なら「・」でつなぐ）。\n"
    "- note: 先週のスライドに同じ ToDo の行があれば、その note を議事メモの議論で更新して 1〜2 行（各 40 字以内）。"
    "無ければ、議事メモにその ToDo の経緯があれば 1 行、無ければ空。書かれていないことを推測で埋めない。\n"
    "- from は、先週のスライドに同じ ToDo があれば carried、無ければ new。status は open。\n"
    '返す形: {"rows": [{"todo": "...", "due": "...", "owner": "...", "note": "...", "status": "open", "from": "carried|new"}], '
    '"notes": "判断に迷った点（短く）"}'
)
DEFAULT_TEAMS = "【{name}】{date_jp}分の資料を格納しました。\n格納先: {folder}\nご確認のほど、よろしくお願いいたします。"
_lock = threading.Lock()


class DeckPrepError(ValueError):
    pass


def specs() -> list[dict[str, Any]]:
    raw = getattr(load_fleet(), "deck_prep", None) or []
    raw = [raw] if isinstance(raw, dict) else raw
    return [s for s in raw if isinstance(s, dict) and s.get("dir")]


def spec(spec_id: str) -> dict[str, Any]:
    for s in specs():
        if str(s.get("id") or "default") == spec_id:
            return s
    raise DeckPrepError(f"定例資料の設定が見つかりません: {spec_id}")


def _today() -> date:
    return datetime.now(ZoneInfo(load_fleet().timezone)).date()


def nth_weekday(year: int, month: int, nth: int, weekday: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def _dated(s: dict[str, Any]) -> list[str]:
    base = Path(os.path.expanduser(str(s["dir"])))
    return sorted(p.name for p in base.iterdir() if p.is_dir() and DATE_DIR.match(p.name)) if base.is_dir() else []


def target_date(s: dict[str, Any], today: date | None = None) -> date:
    """The next meeting on or after today. Weekly: the next `meeting_weekday`. Monthly: a folder already made
    for an upcoming day wins (the meeting may move, e.g. to the 3rd week); else the n-th weekday of the month."""
    today = today or _today()
    wd = int(s.get("meeting_weekday", 4))
    if not s.get("monthly"):
        return today + timedelta(days=(wd - today.weekday()) % 7)
    made = [n for n in _dated(s) if n >= today.strftime("%Y%m%d")]
    if made:
        return datetime.strptime(made[0], "%Y%m%d").date()
    nth = int(s.get("meeting_nth", 3))
    d = nth_weekday(today.year, today.month, nth, wd)
    if d < today:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        d = nth_weekday(y, m, nth, wd)
    return d


def source_folder(s: dict[str, Any], target: date) -> Path | None:
    """The latest YYYYMMDD folder before the target meeting."""
    base = Path(os.path.expanduser(str(s["dir"])))
    names = sorted(p.name for p in base.iterdir() if p.is_dir() and DATE_DIR.match(p.name) and p.name < target.strftime("%Y%m%d")) if base.is_dir() else []
    return base / names[-1] if names else None


def _jp(d: date) -> str:
    return f"{d.year}年{d.month}月{d.day}日"


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(data: dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


def last_todo(folder: Path | None) -> list[str]:
    """The ToDo lines of last week's minutes (the block under a '■ToDo' heading), for updating the ToDo slide."""
    if not folder:
        return []
    for f in sorted(folder.glob("*.docx")):
        try:
            xml = zipfile.ZipFile(f).read("word/document.xml").decode("utf-8")
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
        paras = ["".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", m)) for m in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S)]
        paras = [p.strip() for p in paras if p.strip()]
        start = next((i for i, p in enumerate(paras) if p.startswith("■") and re.search(r"to\s*do", p, re.I)), None)
        if start is None:
            continue
        out = []
        for p in paras[start + 1:]:
            if p.startswith("■"):
                break
            out.append(p)
        return out[:30]
    return []


def status(spec_id: str = "") -> dict[str, Any]:
    """Every configured meeting: this week's target, whether it is ready, the checklist and the post text."""
    today, state, out = _today(), _load_state(), []
    for s in specs():
        if spec_id and str(s.get("id") or "default") != spec_id:
            continue
        sid = str(s.get("id") or "default")
        target = target_date(s, today)
        src = source_folder(s, target)
        dst = Path(os.path.expanduser(str(s["dir"]))) / target.strftime("%Y%m%d")
        st = (state.get(sid) or {}).get(target.isoformat()) or {}
        checklist = [str(x) for x in s.get("checklist") or DEFAULT_CHECKLIST]
        md = f"{target.month}/{target.day}（{WD[target.weekday()]}）"
        # {deck}: this meeting's deck file name (made, or what it will be named from last time's)
        decks = sorted(p.name for p in dst.glob("*.pptx") if not p.name.startswith("~$")) if dst.is_dir() else \
            [_new_name(p.name, src.name, dst.name, s) for p in _source_decks(src, s)] if src else []
        fill = {"name": s.get("name") or "定例", "date_jp": md, "date": target.isoformat(), "folder": dst.name, "path": str(dst),
                "date_slash": f"{target.year}/{target.month:02d}/{target.day:02d}({WD[target.weekday()]})",
                "deck": decks[0] if decks else "", "agenda": "", "month": str(target.month),
                "check_date": _check_date(sid, target)}
        if dst.is_dir() and s.get("mail_text"):
            fill["agenda"] = "\n".join(f"{i}. {x}" for i, x in enumerate(deck_agenda(dst / decks[0], s), 1)) if decks else ""
        text = _render(s.get("teams_text") or DEFAULT_TEAMS, fill)
        mail = _render(s["mail_text"], fill) if s.get("mail_text") else ""
        out.append({"id": sid, "name": str(s.get("name") or "定例"), "target": target.isoformat(), "target_label": md,
                    "prep_day": WD[int(s.get("prep_weekday", 1))], "source": src.name if src else "", "folder": str(dst),
                    "ready": dst.is_dir(), "files": sorted(p.name for p in dst.iterdir()) if dst.is_dir() else [],
                    "result": st.get("result"), "todo_update": st.get("todo_update"), "checklist": [{"text": c, "done": i in (st.get("done") or [])} for i, c in enumerate(checklist)],
                    "todo": last_todo(src), "teams_text": text, "mail_text": mail,
                    "monthly": bool(s.get("monthly")), "rule": _rule_label(s),
                    "has_agenda_layout": bool(s.get("agenda_layout")), "has_houpa_check": bool(s.get("houpa_check"))})
    return {"today": today.isoformat(), "meetings": out}


def _check_date(sid: str, target: date) -> str:
    """{check_date}: the first meeting of the month of a weekly meeting that checks this one (houpa_check.from)."""
    for o in specs():
        if str((o.get("houpa_check") or {}).get("from") or "") == sid:
            first = nth_weekday(target.year, target.month, 1, int(o.get("meeting_weekday", 4)))
            return f"{first.month}/{first.day}"
    return ""


def _render(tpl: Any, fill: dict[str, str]) -> str:
    """A text from fleet.yaml: a list = one line each (fleet.yaml stays easy to edit), {placeholders} filled."""
    text = "\n".join(map(str, tpl)) if isinstance(tpl, list) else str(tpl).replace("\\n", "\n")
    return re.sub(r"\{(\w+)\}", lambda m: str(fill.get(m.group(1), m.group(0))), text)


def _rule_label(s: dict[str, Any]) -> str:
    wd = WD[int(s.get("meeting_weekday", 4))]
    return f"毎月第{int(s.get('meeting_nth', 3))}{wd}曜" if s.get("monthly") else f"毎週{wd}曜"


def _source_decks(src: Path, s: dict[str, Any]) -> list[Path]:
    """The decks to copy: all of them, or (copy: latest_deck) the newest revision only."""
    decks = [f for f in src.glob("*.pptx") if not f.name.startswith("~$")]
    if s.get("copy") != "latest_deck" or not decks:
        return sorted(decks)
    rev = lambda f: (tuple(int(x) for x in REV.match(f.name).groups()) if REV.match(f.name) else (0, 0), f.stat().st_mtime)  # noqa: E731
    return [max(decks, key=rev)]


def _new_name(name: str, old: str, new: str, s: dict[str, Any]) -> str:
    if s.get("copy") == "latest_deck":
        return REV.sub(f"{new}_r1.0_", name) if REV.match(name) else f"{new}_r1.0_{name}"
    return name.replace(old, new, 1)


def deck_agenda(deck: Path, s: dict[str, Any]) -> list[str]:
    """The agenda of a deck: the title of the first slide after each agenda divider in this meeting's section."""
    from pptx import Presentation

    try:
        prs = Presentation(str(deck))
        ids = set(_section_slides(deck).get(str(s.get("current_section") or deck.parent.name)) or [])
    except Exception:  # noqa: BLE001 - an open / odd deck: no agenda
        return []
    out, after_divider = [], False
    for slide in prs.slides:
        if ids and slide.slide_id not in ids:
            continue
        if "アジェンダ" in slide.slide_layout.name:
            after_divider = True
            continue
        title = slide.shapes.title.text_frame.text.strip() if slide.shapes.title else ""
        if after_divider and title:
            out.append(title.replace("\n", " "))
            after_divider = False
    return out


def due_reminders(today: date | None = None) -> list[dict[str, Any]]:
    """From the prep day until the meeting: meetings whose folder for this week is not there yet."""
    today = today or _today()
    out = []
    for s in specs():
        target = target_date(s, today)
        prep = (target - timedelta(days=int(s["prep_days_before"]))) if s.get("prep_days_before") else \
            target - timedelta(days=(target.weekday() - int(s.get("prep_weekday", 1))) % 7)
        if prep <= today <= target and not (Path(os.path.expanduser(str(s["dir"]))) / target.strftime("%Y%m%d")).is_dir():
            out.append({"id": str(s.get("id") or "default"), "name": str(s.get("name") or "定例"), "target": target.isoformat()})
    return out


def seasonal_reminders(today: date | None = None) -> list[dict[str, Any]]:
    """houpa_check.seasonal: in the given months, remind to put a recurring topic on the agenda.

      seasonal: [{contains: "Topic", months: [3, 9], note: "starts in April / October"}]
    """
    today = today or _today()
    out = []
    for s in specs():
        for x in (s.get("houpa_check") or {}).get("seasonal") or []:
            if today.month in [int(m) for m in x.get("months") or []] and x.get("contains"):
                out.append({"id": str(s.get("id") or "default"), "name": str(s.get("name") or "定例"),
                            "topic": str(x["contains"]), "note": str(x.get("note") or ""), "month": today.strftime("%Y-%m")})
    return out


def check(spec_id: str, index: int, done: bool) -> dict[str, Any]:
    s = spec(spec_id)
    target = target_date(s).isoformat()
    with _lock:
        data = _load_state()
        st = data.setdefault(spec_id, {}).setdefault(target, {})
        marks = set(st.get("done") or [])
        (marks.add if done else marks.discard)(int(index))
        st["done"] = sorted(marks)
        _save_state(data)
    return {"ok": True}


# ---------- rows due at this meeting (実施時期) ----------

def schedule_hit(text: str, d: date) -> bool:
    """Is a 実施時期 like 毎月最終週 / 奇数月第1週 / 毎月第2・4週 / 偶数月第2週 / 毎年3月 due at the meeting on `d`?
    The week = the n-th meeting weekday of the month; 最終週 = the last one. 適宜 (as needed) never is."""
    import calendar

    s = unicodedata.normalize("NFKC", str(text)).replace("\n", "").replace(" ", "")
    if not s or "適宜" in s or not re.search(r"毎月|奇数月|偶数月|毎年|毎週", s):
        return False
    month_ok = True
    if "奇数月" in s:
        month_ok = d.month % 2 == 1
    elif "偶数月" in s:
        month_ok = d.month % 2 == 0
    m = re.search(r"毎年([\d・,、]+)月", s)
    if m:
        month_ok = d.month in {int(x) for x in re.findall(r"\d+", m.group(1))}
    if not month_ok:
        return False
    if "毎週" in s:
        return True
    if "最終週" in s:
        return d.day + 7 > calendar.monthrange(d.year, d.month)[1]
    w = re.search(r"第([\d・,、]+)週", s)
    if w:
        return (d.day - 1) // 7 + 1 in {int(x) for x in re.findall(r"\d+", w.group(1))}
    return True  # 毎月 / 毎年3月 with no week: every meeting of that month


def _highlight_rows(pres, slide_range: range, d: date, s: dict[str, Any]) -> list[tuple[Any, list[str]]]:
    """Colour the rows of tables with the 実施時期 column that are due at this meeting; clear the rest.
    The colours are taken from the table itself (a highlighted row / a plain row), else peach / white."""
    header = str(s.get("highlight_header", "実施時期"))
    if not header:
        return []
    out = []
    for i in slide_range:
        slide = pres.Slides(i)
        for sh in slide.Shapes:
            if not sh.HasTable:
                continue
            tb = sh.Table
            cols = [unicodedata.normalize("NFKC", tb.Cell(1, c).Shape.TextFrame.TextRange.Text).strip() for c in range(1, tb.Columns.Count + 1)]
            col = next((c + 1 for c, x in enumerate(cols) if header in x), None)
            if not col:
                continue
            fills = [(bool(tb.Cell(r, 1).Shape.Fill.Visible), tb.Cell(r, 1).Shape.Fill.ForeColor.RGB) for r in range(2, tb.Rows.Count + 1)]
            plain = max(set(fills), key=fills.count) if fills else (True, 0xFFFFFF)  # the most common = not highlighted
            marked = [f[1] for f in fills if f != plain and f[0]]
            mark = int(s.get("highlight_rgb_bgr") or (marked[0] if marked else 0xD6E4FC))  # BGR; default peach (252, 228, 214)
            title_col = next((c + 1 for c, x in enumerate(cols) if "タイトル" in x or "項目" in x), 2)
            hits = []
            for r in range(2, tb.Rows.Count + 1):
                due = schedule_hit(tb.Cell(r, col).Shape.TextFrame.TextRange.Text, d)
                for c in range(1, tb.Columns.Count + 1):
                    fill = tb.Cell(r, c).Shape.Fill
                    if due or plain[0]:
                        fill.Visible = True
                        fill.Solid()
                        fill.ForeColor.RGB = mark if due else plain[1]
                    else:
                        fill.Visible = False  # the plain rows have no fill
                if due:
                    hits.append(tb.Cell(r, title_col).Shape.TextFrame.TextRange.Text.strip())
            out.append((slide, hits))
    return out


# ---------- the ToDo slide ----------

def minutes_text(folder: Path | None, limit: int = 15000) -> str:
    """Last week's minutes (.docx) as plain text, one paragraph per line."""
    for f in sorted(folder.glob("*.docx")) if folder else []:
        try:
            xml = zipfile.ZipFile(f).read("word/document.xml").decode("utf-8")
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
        paras = ["".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", m)) for m in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S)]
        return "\n".join(p.strip() for p in paras if p.strip())[:limit]
    return ""


def _section_slides(path: Path) -> dict[str, list[int]]:
    """{section name: [slide ids]} from the deck's XML."""
    x = zipfile.ZipFile(path).read("ppt/presentation.xml").decode("utf-8")
    return {name: [int(i) for i in re.findall(r'<p14:sldId id="(\d+)"', body)]
            for name, body in re.findall(r'<p14:section name="([^"]*)"[^>]*>(.*?)</p14:section>', x, re.S)}


def read_todo_table(path: Path, section: str, title: str) -> dict[str, Any] | None:
    """The ToDo slide of `section`: header cells and the data rows (rectangles grouped by their top edge)."""
    from pptx import Presentation

    prs = Presentation(str(path))
    ids = set(_section_slides(path).get(section) or [])
    for no, slide in enumerate(prs.slides, 1):
        head = slide.shapes.title
        if slide.slide_id not in ids or not head or head.text_frame.text.strip() != title:
            continue
        cols: dict[str, Any] = {}
        for sh in slide.shapes:
            if sh.has_text_frame and not sh.is_placeholder:
                txt = sh.text_frame.text.strip()
                for key, labels in TODO_COLS:
                    if key not in cols and any(txt.startswith(lb) for lb in labels):
                        cols[key] = sh
        if len(cols) < 3 or "todo" not in cols:
            return None
        head_top = min(c.top for c in cols.values())
        head_bottom = max(c.top + c.height for c in cols.values())
        cells = [sh for sh in slide.shapes if sh.has_text_frame and not sh.is_placeholder and sh not in cols.values()
                 and sh.top >= head_bottom - 36000 and sh.name != "" and not sh.name.startswith(BADGE)]
        rows: list[dict[str, Any]] = []
        for sh in sorted(cells, key=lambda s: s.top):
            col = min(cols, key=lambda k: abs(cols[k].left - sh.left))
            if abs(cols[col].left - sh.left) > 360000:  # not under a header (a note on top): skip
                continue
            row = next((r for r in rows if abs(r["top"] - sh.top) < 150000), None)
            if row is None:
                row = {"top": sh.top, "cells": {}}
                rows.append(row)
            if col in row["cells"]:  # two shapes in one cell (a note box on top): keep the text, drop the shape later
                row["cells"][col]["text"] += "\n" + sh.text_frame.text.strip()
                row.setdefault("extra", []).append(sh.shape_id)
            else:
                row["cells"][col] = {"id": sh.shape_id, "text": sh.text_frame.text.strip()}
        rows = [r for r in rows if r["cells"].get("todo")]
        return {"slide_no": no, "slide_id": slide.slide_id, "head_top": head_top,
                "cols": {k: v.shape_id for k, v in cols.items()}, "rows": rows} if rows else None
    return None


def plan_todo(deck: Path, section: str, s: dict[str, Any], minutes: str, ask=None) -> dict[str, Any] | None:
    """Read the ToDo table of last week's section and ask Claude for this week's rows."""
    import asyncio

    from ..vision import ask_text, parse_json_reply

    title = str(s.get("todo_slide_title") or "前回のTODO確認")
    try:
        table = read_todo_table(deck, section, title)
    except Exception as exc:  # noqa: BLE001 - a deck we cannot parse: leave the slide to the owner
        return {"error": f"ToDo スライドを読めませんでした（{exc}）"}
    if not table:
        return {"error": f"「{title}」のスライド（表）が見つかりませんでした"}
    if not minutes:
        return {"error": "前回の議事メモが見つかりませんでした", "table": table}
    last = [{k: r["cells"].get(k, {}).get("text", "") for k in ("todo", "due", "owner", "note")} for r in table["rows"]]
    prompt = ("先週のスライドの表:\n" + json.dumps(last, ensure_ascii=False, indent=1) + "\n\n先週の議事メモ:\n" + minutes)
    try:
        text, cost = asyncio.run(ask(prompt, TODO_SYSTEM)) if ask else asyncio.run(ask_text(prompt, TODO_SYSTEM, str(s.get("model") or "")))
        from ..state import record_cost

        record_cost("deckprep", datetime.now(ZoneInfo(load_fleet().timezone)), cost, 1, False)
        data = parse_json_reply(text)
    except Exception as exc:  # noqa: BLE001 - Claude down / odd reply: the rest of the prep still runs
        return {"error": f"Claude に聞けませんでした（{exc}）", "table": table}
    rows = [{k: str(r.get(k) or "").strip()[:200] for k in ("todo", "due", "owner", "note", "status", "from")}
            for r in data.get("rows") or [] if isinstance(r, dict) and str(r.get("todo") or "").strip()]
    if not rows:
        return {"error": "ToDo の行が返ってきませんでした", "table": table}
    return {"table": table, "rows": rows[:12], "notes": str(data.get("notes") or "")[:300], "last": last}


# ---------- prepare ----------

def prepare(spec_id: str, edit=None, ask=None, on: str = "") -> dict[str, Any]:
    """Blocking (1-2 min with PowerPoint + Claude): copy last time's folder to this meeting's date and fix the deck.
    `on` = the meeting date (YYYY-MM-DD) for a monthly meeting (asked in the UI); default = the rule.
    `edit(path, old, new, spec, todo)` = the deck editor, `ask(prompt, system)` = Claude (tests pass fakes)."""
    s = spec(spec_id)
    target = target_date(s)
    if on:
        try:
            target = date.fromisoformat(on)
        except ValueError as exc:
            raise DeckPrepError(f"開催日の形が違います（YYYY-MM-DD）: {on}") from exc
        if not -7 <= (target - _today()).days <= 70:
            raise DeckPrepError(f"開催日 {on} が今日から離れすぎています")
    src = source_folder(s, target)
    if not src:
        raise DeckPrepError("コピー元になる前回のフォルダ（YYYYMMDD）が見つかりません")
    new, old = target.strftime("%Y%m%d"), src.name
    dst = src.parent / new
    if dst.exists():
        raise DeckPrepError(f"{new} のフォルダはもうあります（作り直すなら、先にフォルダを消すか名前を変えてください）")
    steps: list[str] = []
    with _lock:
        if s.get("copy") == "latest_deck":  # only the newest deck, as r1.0 of this meeting
            dst.mkdir()
            for f in _source_decks(src, s):
                shutil.copy2(f, dst / _new_name(f.name, old, new, s))
                steps.append(f"📁 {old}/{f.name} → {new}/{_new_name(f.name, old, new, s)} をコピー（最新版だけ）")
        else:
            shutil.copytree(src, dst)
            steps.append(f"📁 {old} → {new} をコピー")
        templates = {str(k): str(v) for k, v in (s.get("fresh_from_template") or {}).items()}
        for f in sorted(dst.iterdir()):
            name = f.name.replace(old, new, 1)
            if name != f.name:
                f = f.rename(dst / name)
                steps.append(f"✏️ ファイル名 → {name}")
            for part, tpl in templates.items():
                tpath = src.parent / tpl
                if part in f.name and tpath.is_file():
                    shutil.copyfile(tpath, f)
                    steps.append(f"📄 {f.name} はテンプレートから作り直し")
        decks = [f for f in dst.iterdir() if f.suffix.lower() == ".pptx" and not f.name.startswith("~$")]
        minutes = minutes_text(src)
        for d in decks:
            todo = plan_todo(d, s.get("current_section") or old, s, minutes, ask) if s.get("todo_slide_title", "前回のTODO確認") else None
            if todo and todo.get("error"):
                steps.append(f"⚠ ToDo の自動更新はできませんでした: {todo['error']}")
            steps += (edit or edit_deck)(d, old, new, s, todo)
    result = {"at": datetime.now(ZoneInfo(load_fleet().timezone)).isoformat(timespec="minutes"), "folder": str(dst), "steps": steps}
    with _lock:
        data = _load_state()
        data.setdefault(spec_id, {}).setdefault(target.isoformat(), {})["result"] = result
        _save_state(data)
    return result


def _shape(slide, shape_id: int):
    for sh in slide.Shapes:
        if sh.Id == shape_id:
            return sh
    return None


def _badge(pres, slide, text: str, n: int) -> None:
    """A yellow seal at the top right of the slide (named BADGE-* so it can be removed)."""
    w, h = 190, 44
    sh = slide.Shapes.AddShape(5, pres.PageSetup.SlideWidth - w - 14 - (n % 3) * 6, 10 + n * (h + 6), w, h)  # 5 = rounded rectangle
    sh.Name = f"{BADGE}-{n}"
    sh.Fill.ForeColor.RGB = 0x00D7FF  # BGR: (255, 215, 0) yellow
    sh.Line.ForeColor.RGB = 0x0090C0
    sh.Line.Weight = 1.5
    sh.Rotation = -4
    tr = sh.TextFrame.TextRange
    tr.Text = text
    tr.Font.Size = 11
    tr.Font.Bold = True
    tr.Font.Color.RGB = 0x202020
    sh.TextFrame.WordWrap = True


def _write_todo(pres, slide, todo: dict[str, Any]) -> int:
    """Rewrite the data rows: the first row's rectangles are the pattern, one copy per new row."""
    table, rows = todo["table"], todo["rows"]
    first = table["rows"][0]["cells"]
    pattern = {k: _shape(slide, c["id"]) for k, c in first.items()}
    pattern = {k: v for k, v in pattern.items() if v is not None}
    if "todo" not in pattern:
        raise DeckPrepError("ToDo の行の図形が見つかりませんでした")
    tops = sorted({_shape(slide, r["cells"]["todo"]["id"]).Top for r in table["rows"] if _shape(slide, r["cells"]["todo"]["id"])})
    h = pattern["todo"].Height
    gap = max(2.0, (tops[1] - tops[0] - h)) if len(tops) > 1 else 6.0
    top0 = tops[0]
    room = pres.PageSetup.SlideHeight - 24 - top0
    if len(rows) * (h + gap) > room:  # more rows than fit: make them lower
        h = max(18.0, room / len(rows) - gap)
    values = lambda i, r: {"no": str(i + 1), "todo": r["todo"], "due": r["due"], "owner": r["owner"], "note": r["note"]}  # noqa: E731
    for i, r in enumerate(rows):
        for key, src in pattern.items():
            dup = src.Duplicate().Item(1)
            dup.Left, dup.Top, dup.Height = src.Left, top0 + i * (h + gap), h
            dup.Name = f"todo-{i + 1}-{key}"
            dup.TextFrame.TextRange.Text = values(i, r).get(key, "").replace("\n", "\r")
    for r in table["rows"]:  # the old rows go
        for sid in [c["id"] for c in r["cells"].values()] + list(r.get("extra") or []):
            sh = _shape(slide, sid)
            if sh is not None:
                sh.Delete()
    return len(rows)


def _wbs_source(s: dict[str, Any], target: date) -> tuple[Path, int] | None:
    """The other meeting's latest deck (within the last 7 days) and the number of its WBS slide."""
    from pptx import Presentation

    ws = s.get("wbs_source") or {}
    base = Path(os.path.expanduser(str(ws.get("dir") or "")))
    if not ws.get("dir") or not base.is_dir():
        return None
    dated = sorted((p for p in base.iterdir() if p.is_dir() and re.match(r"\d{8}", p.name) and p.name[:8] <= target.strftime("%Y%m%d")),
                   key=lambda p: p.name)
    if not dated or datetime.strptime(dated[-1].name[:8], "%Y%m%d").date() < target - timedelta(days=7):
        return None
    for f in sorted(dated[-1].glob("*.pptx")):
        try:
            for no, slide in enumerate(Presentation(str(f)).slides, 1):
                if slide.shapes.title and str(ws.get("slide_title") or "WBS") in slide.shapes.title.text_frame.text:
                    return f, no
        except Exception:  # noqa: BLE001 - an unreadable deck: try the next one
            continue
    return None


def _this_week_deck(s: dict[str, Any]) -> list[Path]:
    folder = Path(os.path.expanduser(str(s["dir"]))) / target_date(s).strftime("%Y%m%d")
    decks = [f for f in folder.glob("*.pptx") if not f.name.startswith("~$")] if folder.is_dir() else []
    if not decks:
        raise DeckPrepError("今週の資料がまだありません")
    return decks


def update_todo(spec_id: str, ask=None) -> dict[str, Any]:
    """🔄 on a deck already made this week: rewrite the ToDo slide from last week's minutes and put the
    badges again (the old badges are removed first). Other slides are left as they are."""
    import pythoncom
    import win32com.client

    s = spec(spec_id)
    target = target_date(s)
    new = target.strftime("%Y%m%d")
    src = source_folder(s, target)
    minutes = minutes_text(src)
    steps: list[str] = []
    for d in _this_week_deck(s):
        todo = plan_todo(d, s.get("current_section") or new, s, minutes, ask)
        if todo and todo.get("error"):
            steps.append(f"⚠ ToDo の自動更新はできませんでした: {todo['error']}")
        with _lock:
            pythoncom.CoInitialize()
            app = win32com.client.Dispatch("PowerPoint.Application")
            already = next((p for p in app.Presentations if p.Name == d.name), None)  # synced files: FullName is a URL
            pres = already or app.Presentations.Open(str(d), False, False, False)
            try:
                for slide in pres.Slides:
                    for i in range(slide.Shapes.Count, 0, -1):
                        if slide.Shapes(i).Name.startswith(BADGE):
                            slide.Shapes(i).Delete()
                _finish(pres, s, new, todo, [], steps, with_wbs=False)
                pres.Save()
            finally:
                if not already:
                    pres.Close()
                if app.Presentations.Count == 0:
                    app.Quit()
                pythoncom.CoUninitialize()
    result = {"at": datetime.now(ZoneInfo(load_fleet().timezone)).isoformat(timespec="minutes"), "steps": steps}
    with _lock:
        data = _load_state()
        data.setdefault(spec_id, {}).setdefault(target.isoformat(), {})["todo_update"] = result
        _save_state(data)
    return result


def bump_month_text(text: str, pattern: str) -> str:
    """'26年9月実績' -> '26年10月実績' (12月 -> next year's 1月) for every match of `pattern` (groups: YY, M)."""
    def nxt(m: re.Match) -> str:
        yy, mm = int(m.group(1)), int(m.group(2))
        yy, mm = (yy + 1, 1) if mm == 12 else (yy, mm + 1)
        s = m.group(0)
        a, b = m.span(1)[0] - m.start(0), m.span(2)[0] - m.start(0)
        return s[:a] + f"{yy:02d}" + s[m.end(1) - m.start(0):b] + str(mm) + s[m.end(2) - m.start(0):]
    return re.sub(pattern, nxt, text)


def _agenda_layout(pres, s: dict[str, Any], sec: str, new_date: date, steps: list[str], badges: list) -> None:
    """The agenda divider slides of this meeting use a layout of their own ('YYYYMM_アジェンダ'): copy last
    month's, move the results month on (agenda_layout.month_bump), point this section's dividers at the copy,
    label the old one 前月開催分 and drop agenda layouts no slide uses any more."""
    cfg = s.get("agenda_layout") or {}
    if not cfg:
        return
    key = str(cfg.get("contains") or "アジェンダ")
    sp = pres.SectionProperties
    names = [sp.Name(i) for i in range(1, sp.Count + 1)]
    if sec not in names:
        return
    i = names.index(sec) + 1
    slides = [pres.Slides(j) for j in range(sp.FirstSlide(i), sp.FirstSlide(i) + sp.SlidesCount(i))]
    dividers = [sl for sl in slides if key in sl.CustomLayout.Name]
    if not dividers:
        steps.append(f"⚠ 「{key}」のレイアウトのスライドが見つかりませんでした")
        return
    old = dividers[0].CustomLayout
    name = f"{new_date:%Y%m}_{key}"
    if old.Name == name:
        steps.append(f"📋 アジェンダのレイアウトはもう今月分（{name}）です")
        return
    lay = old.Duplicate()
    lay.Name = name
    bumped = 0
    pat = str(cfg.get("month_bump") or "")
    for sh in lay.Shapes:
        if sh.Name.startswith("前月開催分") or (sh.HasTextFrame and sh.TextFrame.HasText and sh.TextFrame.TextRange.Text.strip() == "前月開催分"):
            sh.Delete()  # the copy is this month's
            continue
        if pat and sh.HasTextFrame and sh.TextFrame.HasText:
            tr = sh.TextFrame.TextRange
            found = {x.group(0): (int(x.group(1)), int(x.group(2))) for x in re.finditer(pat, tr.Text)}
            for m in sorted(found, key=found.get, reverse=True):  # later months first: 9→10 never meets a 10→11
                tr.Replace(m, bump_month_text(m, pat))
                bumped += 1
    for sl in dividers:
        sl.CustomLayout = lay
    if not any(sh.HasTextFrame and sh.TextFrame.HasText and sh.TextFrame.TextRange.Text.strip() == "前月開催分" for sh in old.Shapes):
        tag = old.Shapes.AddTextbox(1, 7, 5, 90, 20)
        tag.Name = "前月開催分"
        tag.TextFrame.TextRange.Text = "前月開催分"
        tag.TextFrame.TextRange.Font.Size = 12
        tag.TextFrame.TextRange.Font.Bold = True
        tag.Fill.Visible = True
        tag.Fill.ForeColor.RGB = 0xD9D9D9
    used = {pres.Slides(j).CustomLayout.Name for j in range(1, pres.Slides.Count + 1)}
    lays = pres.SlideMaster.CustomLayouts
    dropped = 0
    for k in range(lays.Count, 0, -1):
        nm = lays(k).Name
        if key in nm and re.match(r"\d{6}_", nm) and nm not in used:
            lays(k).Delete()
            dropped += 1
    steps.append(f"📋 アジェンダのレイアウトを今月分（{name}）に複製" + (f"・実績月を {bumped} か所 1 か月進めた" if bumped else "")
                 + (f"・使われていない {dropped} 個を削除" if dropped else ""))
    badges.append((dividers[0], "更新済み: アジェンダ（実績月）・要確認"))


WD_JA = "月火水木金土日"


def agenda_items(app, deck: Path, s: dict[str, Any], bump: bool) -> list[tuple[int, str]]:
    """(level, text) of a deck's agenda (the text of its agenda layout, as used in this meeting's section)."""
    key = str((s.get("agenda_layout") or {}).get("contains") or "アジェンダ")
    tmp = Path(tempfile.mkdtemp()) / "agenda.pptx"
    opened = next((p for p in app.Presentations if p.Name == deck.name), None)  # a synced file opened in PowerPoint has a URL as FullName
    if opened is None:
        try:
            shutil.copyfile(deck, tmp)
        except PermissionError:  # locked by someone else's PowerPoint: nothing to read
            return []
    pres = opened or app.Presentations.Open(str(tmp), True, False, False)  # open in this PowerPoint: read it as it is
    try:
        lay = next((pres.Slides(i).CustomLayout for i in range(1, pres.Slides.Count + 1) if key in pres.Slides(i).CustomLayout.Name), None)
        if lay is None:
            return []
        box = max((sh for sh in lay.Shapes if sh.HasTextFrame and sh.TextFrame.HasText), key=lambda sh: len(sh.TextFrame.TextRange.Text))
        out = []
        pat = str((s.get("agenda_layout") or {}).get("month_bump") or "")
        for k in range(1, box.TextFrame.TextRange.Paragraphs().Count + 1):
            para = box.TextFrame.TextRange.Paragraphs(k)
            text = para.Text.replace("\r", "").replace("\u200b", "").strip()
            if text and text != "前月開催分":
                out.append((int(para.IndentLevel), bump_month_text(text, pat) if bump and pat else text))
        return out
    finally:
        if opened is None:
            pres.Close()
        tmp.unlink(missing_ok=True)


def _houpa_check(app, pres, s: dict[str, Any], sec: str, new_date: date, steps: list[str], badges: list, force: bool = False) -> None:
    """First meeting of the month (houpa_check in fleet.yaml): the 'please check the other meeting's deck' page.
    The page of an earlier month is brought in (its layout kept); the date and the agenda are rewritten."""
    cfg = s.get("houpa_check") or {}
    if not cfg or (new_date.day > 7 and not force):
        return
    other = spec(str(cfg.get("from") or ""))
    oname = str(other.get("name") or "別の定例")
    when = target_date(other, new_date)
    base = Path(os.path.expanduser(str(other["dir"])))
    folder = base / when.strftime("%Y%m%d")
    decks = sorted(f for f in folder.glob("*.pptx") if not f.name.startswith("~$")) if folder.is_dir() else []
    bump = False
    if not decks:  # not made yet: last time's deck, its results month moved on
        src = source_folder(other, when)
        decks = _source_decks(src, other) if src else []
        bump = True
    if not decks:
        steps.append(f"⚠ {oname}の資料確認ページ: 元にする資料がありません")
        return
    items = agenda_items(app, decks[0], other, bump)
    skip = [str(x) for x in cfg.get("skip") or [] if str(x)]  # one-off agenda lines not to carry over
    dropped = [t for _, t in items if any(k in t for k in skip)]
    items = [(lv, t) for lv, t in items if not any(k in t for k in skip)]
    if dropped:
        steps.append(f"✂ 転記しなかった行: {' / '.join(dropped)}（houpa_check.skip）")
    marker = str(cfg.get("marker") or "定例資料確認")
    # the page of an earlier month: the newest deck of this meeting that has the marker text
    model = None
    for f in sorted(Path(os.path.expanduser(str(s["dir"]))).glob("2*/*.pptx"), reverse=True):
        try:
            from pptx import Presentation

            for no, sl in enumerate(Presentation(str(f)).slides, 1):
                if any(sh.has_text_frame and marker in sh.text_frame.text for sh in sl.shapes):
                    model = (f, no)
                    break
        except Exception:  # noqa: BLE001 - a deck that cannot be read: the next one
            continue
        if model:
            break
    sp = pres.SectionProperties
    names = [sp.Name(i) for i in range(1, sp.Count + 1)]
    i = names.index(sec) + 1
    first, count = sp.FirstSlide(i), sp.SlidesCount(i)
    if any(pres.Slides(j).Shapes.HasTitle is not None and any(sh.HasTextFrame and sh.TextFrame.HasText and marker in sh.TextFrame.TextRange.Text
                                                             for sh in pres.Slides(j).Shapes) for j in range(first, first + count)):
        steps.append(f"📋 {oname}の資料確認ページはもう入っています")
        return
    title = str(cfg.get("after_title") or "その他(ご確認・ご共有事項)")
    after = next((j for j in range(first, first + count) if pres.Slides(j).Shapes.HasTitle
                  and pres.Slides(j).Shapes.Title.TextFrame.TextRange.Text.strip() == title.strip()), first + count - 1)
    if not model:
        steps.append(f"⚠ {oname}の資料確認ページ: 手本にする過去のページ（「{marker}」）が見つかりません")
        return
    pres.Slides.InsertFromFile(str(model[0]), after, model[1], model[1])
    page = pres.Slides(after + 1)
    box = next((sh for sh in page.Shapes if sh.HasTextFrame and marker in sh.TextFrame.TextRange.Text), None)
    tr = box.TextFrame.TextRange
    d = f"{when.month}/{when.day}({WD_JA[when.weekday()]})"
    paras = [tr.Paragraphs(k) for k in range(1, tr.Paragraphs().Count + 1)]
    for para in paras:  # the date of the other meeting
        m = re.search(r"\d{1,2}/\d{1,2}\([月火水木金土日]\)", para.Text)
        if m:
            para.Replace(m.group(0), d)
            break
    head = next((k for k, para in enumerate(paras, 1) if "想定アジェンダ" in para.Text), None)
    if head and items:
        # new lines in the same shape as the old page: ① title<TAB>time for a heading, "N. text" below it
        lines, n_top, n_sub = [], 0, 0
        for level, text in items:
            if level <= 1:
                n_top, n_sub = n_top + 1, 0
                label, mins = (text.split("\t")[0].strip(), text.split("\t")[-1].strip()) if "\t" in text else (text, "")
                lines.append(("top", f"{'①②③④⑤⑥⑦⑧⑨'[n_top - 1]} {label}" + (f"\t{mins}" if mins else "")))
            else:
                n_sub += 1
                lines.append(("sub", f"{n_sub}. {text}"))
        old = [k for k in range(head + 1, tr.Paragraphs().Count + 1) if tr.Paragraphs(k).Text.strip()]
        kind = lambda k: "top" if re.match(r"\s*[①-⑨]", tr.Paragraphs(k).Text) else "sub"  # noqa: E731
        pattern = {kd: next((k for k in old if kind(k) == kd), None) for kd in ("top", "sub")}

        def put(k: int, text: str) -> None:  # replace a paragraph's text, keeping its format (indent, tabs)
            para = tr.Paragraphs(k)
            body = para.Text.rstrip("\r")
            lead = len(body) - len(body.lstrip(" \u3000\t"))  # the old page indents some lines with spaces
            old_sep = re.search(r"\t+", body[lead:])
            if old_sep and "\t" in text:  # the time stays in the old page's column: its own run of tabs
                label, mins = text.split("\t", 1)
                text = label + old_sep.group(0) + mins.strip("\t")
            para.Characters(lead + 1, len(body) - lead).Text = text

        for i, (kd, text) in enumerate(lines):
            if i < len(old):
                put(old[i], text)
            else:  # more lines than the old page: a new paragraph after the last one, formatted like it
                tr.Paragraphs(old[-1] if not lines[:i] else tr.Paragraphs().Count).InsertAfter("\r" + text)
        for k in reversed(old[len(lines):]):  # fewer lines: the rest goes
            tr.Paragraphs(k).Delete()
    steps.append(f"📋 {oname}の資料確認ページを追加（{d} 開催・アジェンダ {len(items)} 行・手本 {model[0].parent.name} の {model[1]} 枚目）"
                 + (f"（{oname}の今月分の資料がまだ無いので、前回の資料の月を進めた）" if bump else ""))
    badges.append((page, str(cfg.get("badge") or f"要確認: {oname}の資料確認ページ")))


def add_houpa_check(spec_id: str) -> dict[str, Any]:
    """On this week's deck already made: add the page (even when this is not the first week, it is asked for)."""
    import pythoncom
    import win32com.client

    s = spec(spec_id)
    target = target_date(s)
    steps: list[str] = []
    for d in _this_week_deck(s):
        with _lock:
            pythoncom.CoInitialize()
            app = win32com.client.Dispatch("PowerPoint.Application")
            already = next((p for p in app.Presentations if p.Name == d.name), None)  # synced files: FullName is a URL
            pres = already or app.Presentations.Open(str(d), False, False, False)
            try:
                badges: list = []
                _houpa_check(app, pres, s, str(s.get("current_section") or target.strftime("%Y%m%d")), target, steps, badges, force=True)
                for k, (sl, text) in enumerate(badges):
                    _badge(pres, sl, text, k)
                pres.Save()
            finally:
                if not already:
                    pres.Close()
                if app.Presentations.Count == 0:
                    app.Quit()
                pythoncom.CoUninitialize()
    return {"steps": steps}


def update_agenda(spec_id: str) -> dict[str, Any]:
    """On a deck already made: the agenda layout step only (it skips when the layout is already this month's)."""
    import pythoncom
    import win32com.client

    s = spec(spec_id)
    target = target_date(s)
    steps: list[str] = []
    for d in _this_week_deck(s):
        with _lock:
            pythoncom.CoInitialize()
            app = win32com.client.Dispatch("PowerPoint.Application")
            already = next((p for p in app.Presentations if p.Name == d.name), None)  # synced files: FullName is a URL
            pres = already or app.Presentations.Open(str(d), False, False, False)
            try:
                badges: list = []
                _agenda_layout(pres, s, str(s.get("current_section") or target.strftime("%Y%m%d")), target, steps, badges)
                for k, (sl, text) in enumerate(badges):
                    _badge(pres, sl, text, 1 + k)
                pres.Save()
            finally:
                if not already:
                    pres.Close()
                if app.Presentations.Count == 0:
                    app.Quit()
                pythoncom.CoUninitialize()
    return {"steps": steps}


def remove_badges(spec_id: str) -> dict[str, Any]:
    """🧽: take every badge off this week's deck (before the meeting)."""
    import pythoncom
    import win32com.client

    decks = _this_week_deck(spec(spec_id))
    removed = 0
    with _lock:
        pythoncom.CoInitialize()
        app = win32com.client.Dispatch("PowerPoint.Application")
        try:
            for d in decks:
                already = next((p for p in app.Presentations if p.Name == d.name), None)  # synced files: FullName is a URL
                pres = already or app.Presentations.Open(str(d), False, False, False)
                for slide in pres.Slides:
                    for i in range(slide.Shapes.Count, 0, -1):
                        if slide.Shapes(i).Name.startswith(BADGE):
                            slide.Shapes(i).Delete()
                            removed += 1
                pres.Save()
                if not already:
                    pres.Close()
        finally:
            if app.Presentations.Count == 0:
                app.Quit()
            pythoncom.CoUninitialize()
    return {"removed": removed}


def _finish(pres, s: dict[str, Any], new: str, todo: dict[str, Any] | None, badges: list, steps: list[str],
            with_wbs: bool = True) -> None:
    """Steps 5-7 on an open deck: the ToDo rows, the WBS slide, the badges (this week's section = `new`)."""
    sp = pres.SectionProperties
    names = lambda: [sp.Name(i) for i in range(1, sp.Count + 1)]  # noqa: E731
    new_date = datetime.strptime(new, "%Y%m%d").date()
    sec = str(s.get("current_section") or new)  # this meeting's section
    first = sp.FirstSlide(names().index(sec) + 1)
    # 5. the ToDo slide: same slide id as in last week's section (the original became this week's)
    if todo and todo.get("table"):
        slide = next((sl for sl in pres.Slides if sl.SlideID == todo["table"]["slide_id"]), None)
        if slide is not None and todo.get("rows"):
            try:
                n = _write_todo(pres, slide, todo)
                carried = sum(1 for r in todo["rows"] if r.get("from") != "new")
                dropped = len(todo.get("last") or []) - carried
                steps.append(f"✅ ToDo スライドを更新: 議事メモの ■ToDo の {n} 行（前回から引き継ぎ {carried}・新規 {n - carried}・外した {max(0, dropped)}）")
                badges.append((slide, "更新済み: ToDo（議事メモの ■ToDo から・要確認）"))
            except Exception as exc:  # noqa: BLE001 - leave the slide as it was, say so
                steps.append(f"⚠ ToDo スライドを書き換えられませんでした: {exc}")
                badges.append((slide, "要対応: ToDo を手で更新"))
        elif slide is not None:
            badges.append((slide, "要対応: ToDo を手で更新"))
    # 6. the WBS slide from the other meeting, when its deck is there
    ws = s.get("wbs_source") or {}
    if ws and with_wbs:
        found = _wbs_source(s, new_date)
        after = first + int(ws.get("after_slide", 2)) - 1
        if found:
            pres.Slides.InsertFromFile(str(found[0]), after, found[1], found[1])
            badges.append((pres.Slides(after + 1), f"更新済み: {found[0].parent.name} から取り込み（前の WBS と差し替え・線をずらす）"))
            steps.append(f"🧩 {found[0].name} の {found[1]} 枚目を取り込み")
        else:
            badges.append((pres.Slides(after), "要対応: WBS を貼り替え（取り込み元が見つからない）"))
            steps.append("⚠ WBS の取り込み元（直近 7 日の資料）が見つかりませんでした")
    # 7. badges for the hand work left (fleet.yaml `badges:`), counted inside this week's section
    cur = names().index(sec) + 1
    first, count = sp.FirstSlide(cur), sp.SlidesCount(cur)
    # 6b. rows due at this meeting (実施時期)
    for slide, hits in _highlight_rows(pres, range(first, first + count), new_date, s):
        steps.append(f"🖍 実施時期が今回の行に色付け: {len(hits)} 行" + (f"（{'、'.join(hits)[:120]}）" if hits else "（該当なし・前回の色は外した）"))
        badges.append((slide, f"更新済み: ハイライト行（実施時期から {len(hits)} 行）"))
    for b in s.get("badges") or []:
        if not isinstance(b, dict) or not b.get("text"):
            continue
        hit = None
        if b.get("slide") and 1 <= int(b["slide"]) <= count:
            hit = pres.Slides(first + int(b["slide"]) - 1)
        elif b.get("title"):
            hit = next((pres.Slides(i) for i in range(first, first + count)
                        if pres.Slides(i).Shapes.HasTitle and str(b["title"]) in pres.Slides(i).Shapes.Title.TextFrame.TextRange.Text), None)
        if hit is not None:
            badges.append((hit, str(b["text"])))
    per_slide: dict[int, int] = {}
    for sl, text in badges:
        k = per_slide.get(sl.SlideID, 0)
        _badge(pres, sl, text, k)
        per_slide[sl.SlideID] = k + 1
    if badges:
        steps.append(f"🟨 ワッペンを {len(badges)} 枚（更新済み {sum(1 for _, x in badges if x.startswith('更新済み'))}・要対応 {sum(1 for _, x in badges if not x.startswith('更新済み'))}）")

def edit_deck(path: Path, old: str, new: str, s: dict[str, Any], todo: dict[str, Any] | None = None) -> list[str]:
    """PowerPoint (COM): sections, Appendix, duplicate last week's section, cover date. Windows + PowerPoint only."""
    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        raise DeckPrepError("PowerPoint の操作には Windows と pywin32 が必要です") from exc
    appendix, eof = str(s.get("appendix_section") or "Appendix"), str(s.get("eof_layout") or "EOF")
    new_date = datetime.strptime(new, "%Y%m%d").date()
    steps: list[str] = []
    pythoncom.CoInitialize()
    app = win32com.client.Dispatch("PowerPoint.Application")
    was_open = app.Presentations.Count
    pres = app.Presentations.Open(str(path), False, False, False)  # ReadOnly, Untitled, WithWindow
    try:
        sp = pres.SectionProperties
        names = lambda: [sp.Name(i) for i in range(1, sp.Count + 1)]  # noqa: E731
        cur_name = str(s.get("current_section") or old)  # last time's section (dated, or a fixed name like 本編)
        new_name = str(s.get("current_section") or new)
        if cur_name not in names():
            raise DeckPrepError(f"{path.name} に {cur_name} のセクションがありません（セクション: {', '.join(names())}）")
        # 1. older snapshots go (last time's file keeps them)
        for i in range(sp.Count, 0, -1):
            if DATE_DIR.match(sp.Name(i)) and sp.Name(i) != cur_name:
                steps.append(f"🗑 セクション {sp.Name(i)}（{sp.SlidesCount(i)} 枚）を削除")
                sp.Delete(i, True)
        # 2. slides after EOF in last time's section -> Appendix
        cur = names().index(cur_name) + 1
        first, count = sp.FirstSlide(cur), sp.SlidesCount(cur)
        slides = [pres.Slides(i) for i in range(first, first + count)]
        at = next((k for k, sl in enumerate(slides) if sl.CustomLayout.Name == eof), None)
        tail = slides[at + 1:] if at is not None else []
        if tail:
            if appendix not in names():
                sp.AddSection(sp.Count + 1, appendix)
            ax = names().index(appendix) + 1
            for sl in reversed(tail):  # reversed + to-start keeps their order
                sl.MoveToSectionStart(ax)
            steps.append(f"📎 EOF 以降の {len(tail)} 枚を {appendix} へ")
        # 3. duplicate: the copy stays as the past snapshot (old date), the original becomes this meeting's
        cur = names().index(cur_name) + 1
        first, count = sp.FirstSlide(cur), sp.SlidesCount(cur)
        pres.Slides.Range(list(range(first, first + count))).Duplicate()
        sp.AddBeforeSlide(first + count, old)
        if new_name != cur_name:
            sp.Rename(cur, new_name)
        steps.append(f"📑 セクション {cur_name}（{count} 枚）を複製: 前を {new_name}、後ろを過去断面 {old} に")
        # 4. cover date (the first slide of this week's section)
        cover, fixed = pres.Slides(first), 0
        for sh in cover.Shapes:
            if sh.HasTextFrame and sh.TextFrame.HasText:
                tr = sh.TextFrame.TextRange
                for m in set(JP_DATE.findall(tr.Text)):
                    tr.Replace(m, _jp(new_date))
                    fixed += 1
                for m in set(JP_MONTH.findall(tr.Text)):  # 26年11月度 -> this meeting's month
                    tr.Replace(m, f"{new_date.year % 100:02d}年{new_date.month}月度")
        steps.append(f"📅 表紙の日付 → {_jp(new_date)}" if fixed else "⚠ 表紙に「YYYY年M月D日」の日付が見つかりませんでした")
        badges: list[tuple[Any, str]] = [(cover, "更新済み: 日付")] if fixed else []
        _agenda_layout(pres, s, new_name, new_date, steps, badges)
        _houpa_check(app, pres, s, new_name, new_date, steps, badges)
        _finish(pres, s, new, todo, badges, steps)
        pres.Save()
    finally:
        pres.Close()
        if not was_open and app.Presentations.Count == 0:
            app.Quit()
        pythoncom.CoUninitialize()
    return steps
