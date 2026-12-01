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
  4. a checklist of the hand work, last week's ToDo (from the minutes) and the Teams post text.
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
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import WORKSPACE_DIR, load_fleet

STATE = WORKSPACE_DIR / "deckprep" / "state.json"
DATE_DIR = re.compile(r"^\d{8}$")
JP_DATE = re.compile(r"\d{4}年\d{1,2}月\d{1,2}日")
WD = "月火水木金土日"
DEFAULT_CHECKLIST = ["リーダー定例の WBS を貼り替え、今日の線をずらす", "前回 ToDo の状況を更新する（下の前回 ToDo を参照）",
                     "会議の 2 日前に ToDo をリマインドする", "当日: 会議室を確認して連携する"]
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


def target_date(s: dict[str, Any], today: date | None = None) -> date:
    """The next meeting day on or after today."""
    today = today or _today()
    return today + timedelta(days=(int(s.get("meeting_weekday", 4)) - today.weekday()) % 7)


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
        tpl = s.get("teams_text") or DEFAULT_TEAMS  # a list = one line each (fleet.yaml stays easy to edit)
        text = ("\n".join(map(str, tpl)) if isinstance(tpl, list) else str(tpl).replace("\\n", "\n")).format(
            name=s.get("name") or "定例", date_jp=md, date=target.isoformat(), folder=dst.name, path=str(dst))
        out.append({"id": sid, "name": str(s.get("name") or "定例"), "target": target.isoformat(), "target_label": md,
                    "prep_day": WD[int(s.get("prep_weekday", 1))], "source": src.name if src else "", "folder": str(dst),
                    "ready": dst.is_dir(), "files": sorted(p.name for p in dst.iterdir()) if dst.is_dir() else [],
                    "result": st.get("result"), "checklist": [{"text": c, "done": i in (st.get("done") or [])} for i, c in enumerate(checklist)],
                    "todo": last_todo(src), "teams_text": text})
    return {"today": today.isoformat(), "meetings": out}


def due_reminders(today: date | None = None) -> list[dict[str, Any]]:
    """From the prep day until the meeting: meetings whose folder for this week is not there yet."""
    today = today or _today()
    out = []
    for s in specs():
        target = target_date(s, today)
        prep = target - timedelta(days=(target.weekday() - int(s.get("prep_weekday", 1))) % 7)
        if prep <= today <= target and not (Path(os.path.expanduser(str(s["dir"]))) / target.strftime("%Y%m%d")).is_dir():
            out.append({"id": str(s.get("id") or "default"), "name": str(s.get("name") or "定例"), "target": target.isoformat()})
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


# ---------- prepare ----------

def prepare(spec_id: str, edit=None) -> dict[str, Any]:
    """Blocking (20-90 s with PowerPoint): copy last week's folder to this week's date and fix the deck.
    `edit(path, old, new, spec)` = the deck editor (tests pass a fake; default drives PowerPoint)."""
    s = spec(spec_id)
    target = target_date(s)
    src = source_folder(s, target)
    if not src:
        raise DeckPrepError("コピー元になる前回のフォルダ（YYYYMMDD）が見つかりません")
    new, old = target.strftime("%Y%m%d"), src.name
    dst = src.parent / new
    if dst.exists():
        raise DeckPrepError(f"{new} のフォルダはもうあります（作り直すなら、先にフォルダを消すか名前を変えてください）")
    steps: list[str] = []
    with _lock:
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
        for d in decks:
            steps += (edit or edit_deck)(d, old, new, s)
    result = {"at": datetime.now(ZoneInfo(load_fleet().timezone)).isoformat(timespec="minutes"), "folder": str(dst), "steps": steps}
    with _lock:
        data = _load_state()
        data.setdefault(spec_id, {}).setdefault(target.isoformat(), {})["result"] = result
        _save_state(data)
    return result


def edit_deck(path: Path, old: str, new: str, s: dict[str, Any]) -> list[str]:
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
        if old not in names():
            raise DeckPrepError(f"{path.name} に {old} のセクションがありません（セクション: {', '.join(names())}）")
        # 1. older snapshots go (last week's file keeps them)
        for i in range(sp.Count, 0, -1):
            if DATE_DIR.match(sp.Name(i)) and sp.Name(i) != old:
                steps.append(f"🗑 セクション {sp.Name(i)}（{sp.SlidesCount(i)} 枚）を削除")
                sp.Delete(i, True)
        # 2. slides after EOF in last week's section -> Appendix
        cur = names().index(old) + 1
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
        # 3. duplicate: the copy stays as the past snapshot (old date), the original becomes this week's
        cur = names().index(old) + 1
        first, count = sp.FirstSlide(cur), sp.SlidesCount(cur)
        pres.Slides.Range(list(range(first, first + count))).Duplicate()
        sp.AddBeforeSlide(first + count, old)
        sp.Rename(cur, new)
        steps.append(f"📑 セクション {old}（{count} 枚）を複製: 前を {new}、後ろを過去断面 {old} に")
        # 4. cover date (the first slide of this week's section)
        cover, fixed = pres.Slides(first), 0
        for sh in cover.Shapes:
            if sh.HasTextFrame and sh.TextFrame.HasText:
                tr = sh.TextFrame.TextRange
                for m in set(JP_DATE.findall(tr.Text)):
                    tr.Replace(m, _jp(new_date))
                    fixed += 1
        steps.append(f"📅 表紙の日付 → {_jp(new_date)}" if fixed else "⚠ 表紙に「YYYY年M月D日」の日付が見つかりませんでした")
        pres.Save()
    finally:
        pres.Close()
        if not was_open and app.Presentations.Count == 0:
            app.Quit()
        pythoncom.CoUninitialize()
    return steps
