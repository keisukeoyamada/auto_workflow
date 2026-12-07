"""Helper tools for making a slide that follows an existing deck (agent `zuhan`), without a shell.

- find_decks     the decks of the meeting folders (deck_prep in fleet.yaml), newest first
- list_slides    slide numbers, titles and layouts of a deck
- slide_shapes   shapes of one slide (id, kind, position in pt, fill, text) to understand a model slide
- render_slide   one slide (or a built file) as a PNG the agent can look at with Read
- read_wbs       a WBS Excel file through Excel (formula dates calculated), as rows
- build_gantt    a schedule slide from a JSON spec, by cloning the model slide's shapes (nakama.work.slidemaker);
                 the original deck is only read (hash checked before and after); the result is a separate file
- check_pptx     reopen the built file (zip / XML / slide count) - a broken file is reported
- request_review Tensaku's review of the built file (style guide + past decks), waits for it and returns it

Only decks under the deck_prep folders and WBS files found by the WBS tab can be read.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from ..config import WORKSPACE_DIR, load_fleet

SERVER_NAME = "slides"
JOBS = WORKSPACE_DIR / "slidereq"


class SlidesError(ValueError):  # a ValueError: the dashboard shows the message (400), not "internal error"
    pass


def _existing(p: Path) -> Path:
    """The file as it is on disk: synced names may be in decomposed form (こ + ゛), typed ones composed (ご)."""
    import unicodedata

    if p.exists() or not p.parent.is_dir():
        return p
    want = unicodedata.normalize("NFC", p.name)
    return next((f for f in p.parent.iterdir() if unicodedata.normalize("NFC", f.name) == want), p)


def _roots() -> list[Path]:
    from ..work import deckprep

    return [Path(os.path.expanduser(str(s["dir"]))).resolve() for s in deckprep.specs()]


def _deck(path: str) -> Path:
    p = _existing(Path(path).expanduser().resolve())
    from ..work.slidemaker import OUT_DIR

    allowed = _roots() + [OUT_DIR.resolve()]
    if p.suffix.lower() != ".pptx" or not p.is_file() or not any(p.is_relative_to(r) for r in allowed):
        raise SlidesError(f"読めない資料です（定例フォルダか出力フォルダの .pptx だけ）: {path}")
    return p


def find_decks(limit: int = 12) -> str:
    out = []
    for root in _roots():
        dated = sorted((d for d in root.iterdir() if d.is_dir() and d.name[:8].isdigit()), reverse=True)[:3]
        for d in dated:
            out += [str(f) for f in sorted(d.glob("*.pptx")) if not f.name.startswith("~$")]
    return "\n".join(out[:limit]) or "（資料が見つかりません）"


def list_slides(path: str) -> str:
    from ..work.slidemaker import slide_list

    return "\n".join(f"{s['no']}\t{s['layout']}\t{s['title']}" for s in slide_list(_deck(path)))


def _with_deck(path: Path, fn):
    """Open a read-only copy in PowerPoint and run fn(pres)."""
    import pythoncom
    import win32com.client

    tmp = Path(tempfile.mkdtemp()) / "read.pptx"
    shutil.copyfile(path, tmp)
    pythoncom.CoInitialize()
    app = win32com.client.Dispatch("PowerPoint.Application")
    pres = app.Presentations.Open(str(tmp), True, False, False)
    try:
        return fn(pres)
    finally:
        pres.Close()
        if app.Presentations.Count == 0:
            app.Quit()
        pythoncom.CoUninitialize()
        tmp.unlink(missing_ok=True)


def slide_shapes(path: str, no: int) -> str:
    def dump(pres):
        lines = [f"slide size {pres.PageSetup.SlideWidth}x{pres.PageSetup.SlideHeight} pt, layout {pres.Slides(no).CustomLayout.Name}"]

        def walk(shapes, depth=0):
            for sh in shapes:
                txt = sh.TextFrame.TextRange.Text.replace("\r", " / ")[:60] if sh.HasTextFrame and sh.TextFrame.HasText else ""
                fill = ""
                try:
                    fill = f" fill={sh.Fill.ForeColor.RGB:06X}(BGR)" if sh.Fill.Visible else ""
                except Exception:  # noqa: BLE001 - shapes without a fill
                    pass
                lines.append(f"{'  ' * depth}id={sh.Id} type={sh.Type} name={sh.Name[:24]} L={sh.Left:.0f} T={sh.Top:.0f} "
                             f"W={sh.Width:.0f} H={sh.Height:.0f}{fill} | {txt}")
                if sh.Type == 6:
                    walk(sh.GroupItems, depth + 1)
        walk(pres.Slides(no).Shapes)
        return "\n".join(lines)
    return _with_deck(_deck(path), dump)


def render_slide(path: str, no: int, job: str) -> str:
    d = _job(job)
    out = d / f"render-{Path(path).stem[:40]}-{no}.png"
    _with_deck(_deck(path), lambda pres: pres.Slides(no).Export(str(out), "PNG", 1920, 1080))
    return f"{out}（Read で見られます）"


def read_wbs(path: str) -> str:
    """Rows of the first sheet with a 'WBS' header, values as Excel shows them (dates calculated)."""
    import pythoncom
    import win32com.client

    from ..work import wbs as wbs_tab

    p = Path(path).expanduser().resolve()
    if p not in {Path(x).resolve() for x in wbs_tab.discover()}:
        raise SlidesError(f"WBS タブで見つかる Excel だけ読めます: {path}")
    tmp = Path(tempfile.mkdtemp()) / p.name
    shutil.copyfile(p, tmp)  # the original is never opened
    pythoncom.CoInitialize()
    xl = win32com.client.DispatchEx("Excel.Application")
    xl.Visible = False
    xl.DisplayAlerts = False
    wb = xl.Workbooks.Open(str(tmp), 0, True)

    def text(ws, r, c) -> str:
        """As Excel shows it; a column too narrow shows ##### - then the value itself (dates as YYYY/MM/DD)."""
        cell = ws.Cells(r, c)
        t = str(cell.Text)
        if t.startswith("#") and set(t) == {"#"}:
            v = cell.Value
            t = v.strftime("%Y/%m/%d") if hasattr(v, "strftime") else str(v)
        return t

    try:
        xl.CalculateFull()
        out = []
        for ws in wb.Worksheets:
            used = ws.UsedRange
            rows, cols = min(used.Rows.Count, 120), min(used.Columns.Count, 20)
            head_row = next((r for r in range(1, 12) if text(ws, r, 1).strip().upper() == "WBS"), None)
            if not head_row:
                continue
            out.append(f"## sheet {ws.Name}")
            for r in range(1, head_row):
                vals = [text(ws, r, c).strip() for c in range(1, cols + 1)]
                if any(vals):
                    out.append("\t".join(v for v in vals if v))
            head = [text(ws, head_row, c).replace("\n", "") for c in range(1, cols + 1)]
            out.append("\t".join(head))
            for r in range(head_row + 1, rows + 1):
                vals = [text(ws, r, c).replace("\n", " ")[:80] for c in range(1, cols + 1)]
                if vals[0].strip():
                    out.append("\t".join(vals))
            break
        return "\n".join(out) or "（WBS の表が見つかりません）"
    finally:
        wb.Close(False)
        xl.Quit()
        pythoncom.CoUninitialize()
        tmp.unlink(missing_ok=True)


def build_gantt(path: str, spec: str, out_name: str, job: str) -> str:
    from ..work import slidemaker

    try:
        data = json.loads(spec)
    except json.JSONDecodeError as exc:
        raise SlidesError(f"spec が JSON ではありません: {exc}") from exc
    r = slidemaker.build(_deck(path), data, Path(out_name).name)
    d = _job(job)
    shutil.copyfile(r["png"], d / Path(r["png"]).name)
    (d / "result.json").write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    return json.dumps(r, ensure_ascii=False)


def check_pptx(path: str) -> str:
    from pptx import Presentation

    p = _deck(path)
    with zipfile.ZipFile(p) as z:
        bad = z.testzip()
    if bad:
        raise SlidesError(f"壊れた部品があります: {bad}")
    prs = Presentation(str(p))
    texts = [sh.text_frame.text for s in prs.slides for sh in s.shapes if sh.has_text_frame]
    return f"ok: {len(prs.slides)} slide(s), {sum(len(s.shapes) for s in prs.slides)} shapes, text boxes {len(texts)}"


def request_review(path: str, meeting: str, timeout_sec: int = 900) -> str:
    """Start Tensaku on the file and wait for its review (it runs as its own agent)."""
    from .. import ui

    reviews = WORKSPACE_DIR / "decks" / "reviews"
    before = set(reviews.glob("*.md")) if reviews.exists() else set()
    ui.deck_job("review", meeting, str(_deck(path)))
    end = time.time() + timeout_sec
    while time.time() < end:
        time.sleep(10)
        new = sorted(set(reviews.glob("*.md")) - before, key=lambda f: f.stat().st_mtime) if reviews.exists() else []
        lock = WORKSPACE_DIR.parent / "logs" / "locks" / "tensaku.lock"
        if new and not lock.exists():
            return f"review file: {new[-1]}\n\n" + new[-1].read_text(encoding="utf-8")[:12000]
    raise SlidesError("Tensaku の添削が時間内に終わりませんでした（あとで 定例 > 資料 の添削結果を見てください）")


def _job(job: str) -> Path:
    d = (JOBS / Path(job).name)
    if not d.is_dir():
        raise SlidesError(f"ジョブがありません: {job}")
    return d


def _text(result: str, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": result}], **({"is_error": True} if error else {})}


def build_server():
    def wrap(fn):
        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            import asyncio

            try:
                return _text(await asyncio.to_thread(fn, args))
            except SlidesError as exc:
                return _text(str(exc), error=True)
            except Exception as exc:  # noqa: BLE001 - report to the agent instead of killing the run
                return _text(f"unexpected error: {exc}", error=True)
        return handler

    tools = [
        tool("find_decks", "Decks (.pptx) of the meeting folders, newest first.", {})(wrap(lambda a: find_decks())),
        tool("list_slides", "Slide numbers, layouts and titles of a deck.", {"path": str})(wrap(lambda a: list_slides(a["path"]))),
        tool("slide_shapes", "Shapes of one slide: id, type, name, position (pt), fill (BGR), text.", {"path": str, "no": int})(
            wrap(lambda a: slide_shapes(a["path"], int(a["no"])))),
        tool("render_slide", "Render one slide as PNG into the job folder; look at it with Read.", {"path": str, "no": int, "job": str})(
            wrap(lambda a: render_slide(a["path"], int(a["no"]), a["job"]))),
        tool("read_wbs", "A WBS Excel file (from the WBS tab) as rows, dates calculated by Excel.", {"path": str})(
            wrap(lambda a: read_wbs(a["path"]))),
        tool("build_gantt", "Build a schedule slide from a JSON spec (see the agent instructions) following the model slide. "
             "Writes a separate .pptx + .png to workspace/deckprep/out and a copy of the PNG to the job folder.",
             {"path": str, "spec": str, "out_name": str, "job": str})(
            wrap(lambda a: build_gantt(a["path"], a["spec"], a["out_name"], a["job"]))),
        tool("check_pptx", "Reopen a built file and report problems.", {"path": str})(wrap(lambda a: check_pptx(a["path"]))),
        tool("request_review", "Tensaku's review of a built file (meeting = the meeting name in the 資料 tab). Waits up to 15 min.",
             {"path": str, "meeting": str})(wrap(lambda a: request_review(a["path"], a["meeting"]))),
    ]
    return create_sdk_mcp_server(SERVER_NAME, tools=tools)
