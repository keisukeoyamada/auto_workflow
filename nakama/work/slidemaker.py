"""Slide maker: a new schedule (Gantt) slide that follows an existing slide of a deck (PowerPoint COM).

The deck is copied first (the original is only read); the model slide is duplicated in the copy, its content
is removed and the timeline is redrawn from a JSON spec by cloning the model slide's own shapes (header cells,
grid lines, phase pentagons, callouts, today / deadline markers, legend), so fonts and colours match the deck.
The result keeps only the new slide and is saved as a separate file next to a PNG preview.

spec (dates YYYY-MM-DD; lanes top to bottom; rows inside a lane start at 0):
  {"model_slide": 10, "title": "...", "message": ["line 1", "line 2"],
   "start": "2026-10-26", "weeks": 12, "today": "2026-12-04",
   "deadline": {"date": "2027-01-12", "text": "対応期限▼", "note": "Windows Server 2016\\r延長サポート終了"},
   "closed": ["2026-12-28", "2027-01-04"],            # grey block (year end)
   "legend": ["ACN", "完了", "利用者・アプリ"],          # labels for the three legend chevrons (acn / done / user)
   "lanes": [{"name": "準備", "sub": "IP検証", "height": 60}],
   "bars": [{"lane": 0, "row": 0, "start": "...", "end": "...", "kind": "done|acn|user", "label": "..."}],
   "milestones": [{"lane": 1, "date": "...", "label": "切替", "done": true, "side": "right|left", "y": 64}],
   "markers": [{"lane": 1, "y": 84, "date": "...", "label": "..."}],   # due dates (no start): ▲ + label
   "callouts": [{"lane": 1, "date": "...", "y": 32, "width": 160, "text": "...", "gap": 12}],
   "footnote": "...",
   "patterns": {...}}                                   # shape ids on the model slide (defaults below)
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ..config import WORKSPACE_DIR

OUT_DIR = WORKSPACE_DIR / "deckprep" / "out"
WORK_DIR = WORKSPACE_DIR / "deckprep" / "work"
# shape ids on the model slide (the "#1.パブリッククラウドガバナンス" schedule); ids survive slide duplication
PATTERNS = {"month": 61, "week": 63, "vline": 38, "hline": 10, "lane": 224, "num": 104, "done": 226, "acn": 228,
            "user": 229, "callout": 96, "tri": 98, "closed": 12, "today_txt": 16, "today_line": 3, "deadline": 234,
            "lg_box": 111, "lg_acn": 113, "lg_done": 114, "lg_user": 24, "message": 221}
X0, X1, CHART_TOP, LANES_TOP = 67.0, 943.0, 148.0, 184.0
BAR_H, ROW_STEP = 24.0, 28.0


class SlideMakerError(ValueError):
    pass


def _d(s: str) -> date:
    return date.fromisoformat(str(s))


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _fits(label: str, width: float, per_char: float = 8.5, pad: float = 4.0) -> bool:
    return width >= max(len(line) for line in label.replace("\r", "\n").split("\n")) * per_char + pad


def build(deck: str | Path, spec: dict[str, Any], out_name: str) -> dict[str, Any]:
    """Blocking (10-30 s): returns {"out", "png", "shapes", "original_sha256"}. The original deck is not written:
    its hash is taken before and checked after."""
    import pythoncom
    import win32com.client

    deck = Path(deck)
    if not deck.is_file():
        raise SlideMakerError(f"資料が見つかりません: {deck}")
    before = sha256(deck)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    work = WORK_DIR / f"work-{before[:8]}.pptx"
    shutil.copyfile(deck, work)
    out = OUT_DIR / (out_name if out_name.endswith(".pptx") else out_name + ".pptx")
    png = out.with_suffix(".png")

    start, weeks = _d(spec["start"]), int(spec.get("weeks") or 12)
    colw = (X1 - X0) / weeks
    lanes = spec.get("lanes") or []
    tops, t = [], LANES_TOP
    for ln in lanes:
        tops.append(t)
        t += float(ln.get("height") or 78)
    bottom = t
    x = lambda d: X0 + (d - start).days / 7 * colw  # noqa: E731
    pat_ids = {**PATTERNS, **(spec.get("patterns") or {})}

    pythoncom.CoInitialize()
    app = win32com.client.Dispatch("PowerPoint.Application")
    pres = app.Presentations.Open(str(work), False, False, False)
    try:
        model = pres.Slides(int(spec.get("model_slide") or 1))
        s = model.Duplicate().Item(1)
        by_id = {sh.Id: sh for sh in s.Shapes}
        try:
            P = {k: by_id[v] for k, v in pat_ids.items()}
        except KeyError as exc:
            raise SlideMakerError(f"手本スライドに部品の図形（id {exc}）がありません。patterns を指定してください") from exc
        keep = {P[k].Id for k in ("lg_box", "lg_acn", "lg_done", "lg_user", "message")} | {s.Shapes.Title.Id}
        patterns = {sh.Id for sh in P.values()}
        for i in range(s.Shapes.Count, 0, -1):  # the model's own content goes
            if s.Shapes(i).Id not in keep and s.Shapes(i).Id not in patterns:
                s.Shapes(i).Delete()

        def clone(src, left, top, width, height, text=None, name=None):
            sh = src.Duplicate().Item(1)
            sh.Left, sh.Top, sh.Width, sh.Height = left, top, width, height
            if text is not None:
                sh.TextFrame.TextRange.Text = text
            if name:
                sh.Name = name
            return sh

        def textbox(left, top, width, height, text, size=8, bold=False, align=1, name=None):
            tb = s.Shapes.AddTextbox(1, left, top, width, height)
            tb.TextFrame.TextRange.Text = text
            tb.TextFrame.TextRange.Font.Size = size
            tb.TextFrame.TextRange.Font.Bold = bold
            tb.TextFrame.TextRange.ParagraphFormat.Alignment = align
            tb.TextFrame.MarginLeft = tb.TextFrame.MarginRight = tb.TextFrame.MarginTop = tb.TextFrame.MarginBottom = 0
            if name:
                tb.Name = name
            return tb

        s.Shapes.Title.TextFrame.TextRange.Text = spec.get("title") or ""
        P["message"].TextFrame.TextRange.Text = "\r".join(spec.get("message") or [])
        legend = (spec.get("legend") or ["ACN", "完了", "利用者・アプリ"]) + ["", "", ""]
        for key, label in zip(("lg_acn", "lg_done", "lg_user"), legend):
            P[key].TextFrame.TextRange.Text = label
        P["lg_done"].Fill.ForeColor.RGB = P["done"].Fill.ForeColor.RGB
        P["lg_user"].TextFrame.TextRange.Font.Size = P["lg_user"].TextFrame.TextRange.Font.Size - 1

        # header + grid
        top_m, top_w, hm, hw = P["month"].Top, P["week"].Top, P["month"].Height, P["week"].Height
        month_at: dict[tuple[int, int], int] = {}
        for i in range(weeks):
            d = start + timedelta(weeks=i)
            clone(P["week"], x(d) + 0.5, top_w, colw - 1, hw, str(d.day), f"wk-{i}")
            month_at.setdefault((d.year, d.month), i)
            if i:
                clone(P["vline"], x(d), LANES_TOP - 4, 0, bottom - LANES_TOP + 4, None, f"grid-{i}")
        keys = sorted(month_at)
        for j, ym in enumerate(keys):
            a, b = month_at[ym], (month_at[keys[j + 1]] if j + 1 < len(keys) else weeks)
            clone(P["month"], X0 + a * colw + 0.5, top_m, (b - a) * colw - 1, hm, f"{ym[1]}月", f"mon-{ym[1]}")
        if spec.get("closed"):
            a, b = (_d(v) for v in spec["closed"])
            clone(P["closed"], x(a), LANES_TOP - 4, x(b) - x(a), bottom - LANES_TOP + 4, None, "closed")

        # lanes
        for k, ln in enumerate(lanes):
            h = float(ln.get("height") or 78)
            text = str(ln.get("name") or "") + (("\r" + str(ln["sub"])) if ln.get("sub") else "")
            lb = clone(P["lane"], 10, tops[k] + 2, 56, h - 4, text, f"lane-{k}")
            lb.TextFrame.MarginTop = 14
            lb.TextFrame.TextRange.Font.Size = 12
            if ln.get("sub"):
                lb.TextFrame.TextRange.Paragraphs(2).Font.Size = 8
            clone(P["num"], 10 + (56 - 15) / 2, tops[k] + 5, 15, 15, str(k + 1), f"num-{k}")
            if k:
                clone(P["hline"], 10, tops[k], X1 - 10, 0, None, f"sep-{k}")
        clone(P["hline"], 10, bottom, X1 - 10, 0, None, "sep-end")

        # bars (pentagons); a name that does not fit goes under the bar
        for i, b in enumerate(spec.get("bars") or []):
            a, e = _d(b["start"]), _d(b["end"])
            left, width = x(a), max(x(e + timedelta(days=1)) - x(a), 12.0)
            top = tops[b["lane"]] + 6 + int(b.get("row", 0)) * ROW_STEP
            label = str(b.get("label") or "")
            inside = _fits(label.replace("\r", ""), width)
            sh = clone(P[b.get("kind", "acn")], left, top, width, BAR_H, label.replace("\r", "") if inside else "", f"bar-{i}")
            sh.TextFrame.VerticalAnchor = 3
            sh.TextFrame.MarginLeft = sh.TextFrame.MarginRight = 2
            sh.TextFrame.MarginTop = sh.TextFrame.MarginBottom = 0
            if inside:
                sh.TextFrame.TextRange.Font.Size = 9 if _fits(label.replace("\r", ""), width, 9.5, 10) else 8
            elif label:
                textbox(left - 6, top + BAR_H + 1, max(width + 12, 46), 22, label, 8, align=2, name=f"bar-label-{i}")

        # milestones (diamond + date)
        for i, m in enumerate(spec.get("milestones") or []):
            d = _d(m["date"])
            cx, cy = x(d) + colw / 14, tops[m["lane"]] + float(m.get("y", 64))
            dm = s.Shapes.AddShape(4, cx - 6, cy - 6, 12, 12)
            dm.Name = f"ms-{i}"
            dm.Fill.ForeColor.RGB = P["done"].Fill.ForeColor.RGB if m.get("done") else 0x0000C0
            dm.Line.Visible = False
            right = m.get("side", "right") == "right"
            textbox(cx + 8 if right else cx - 98, cy - 8, 90, 16, f"{d.month}/{d.day} {m.get('label', '')}", 9, True,
                    1 if right else 3, f"ms-label-{i}")

        # markers: a due date without a start (e.g. a Planner task): small ▲ + label
        for i, mk in enumerate(spec.get("markers") or []):
            d = _d(mk["date"])
            cx, cy = x(d) + colw / 14, tops[mk["lane"]] + float(mk.get("y", 84))
            tri = clone(P["tri"], cx - 5, cy - 5, 10, 9, None, f"mk-{i}")
            tri.Fill.Visible = True
            tri.Fill.Solid()
            tri.Fill.ForeColor.RGB = P[mk.get("kind", "acn")].Fill.ForeColor.RGB
            tri.Line.Visible = False
            right = mk.get("side", "right") == "right"
            textbox(cx + 7 if right else cx - 7 - float(mk.get("width", 110)), cy - 7, float(mk.get("width", 110)), 14,
                    f"{d.month}/{d.day} {mk.get('label', '')}", 8, False, 1 if right else 3, f"mk-label-{i}")

        # callouts (rounded box + tail pointing right, at the point they describe)
        for i, c in enumerate(spec.get("callouts") or []):
            right = x(_d(c["date"])) - float(c.get("gap", 12))
            top, w = tops[c["lane"]] + float(c.get("y", 32)), float(c.get("width", 160))
            box = clone(P["callout"], right - w, top, w, 34, c["text"], f"note-{i}")
            box.TextFrame.TextRange.Font.Size = 9
            tail = clone(P["tri"], right - 2, top + 11, 12, 12, None, f"note-tail-{i}")
            tail.Rotation = 90

        # ▼本日 and the deadline
        if spec.get("today"):
            tx = x(_d(spec["today"])) + colw / 14
            clone(P["today_line"], tx, LANES_TOP + 12, 0, bottom - LANES_TOP - 12, None, "today-line")
            clone(P["today_txt"], tx - 9, LANES_TOP, 70, 13, "▼本日", "today-text")
        if spec.get("deadline"):
            dl = spec["deadline"]
            dxp = x(_d(dl["date"])) + colw / 7
            note = str(dl.get("note") or "")
            lines = 1 + note.count("\r") + (1 if note else 0)
            clone(P["today_line"], dxp, LANES_TOP + 12 * lines + 1, 0, bottom - LANES_TOP - 12 * lines - 1, None, "deadline-line")
            box = clone(P["deadline"], dxp - 110 + 6, LANES_TOP - 1, 110, 12 * lines, (dl.get("text") or "対応期限▼") + ("\r" + note if note else ""),
                        "deadline-text")
            box.TextFrame.MarginRight = 0
            box.TextFrame.TextRange.ParagraphFormat.Alignment = 3  # right: the ▼ sits over the line
            for p in range(2, lines + 1):
                box.TextFrame.TextRange.Paragraphs(p).Font.Size = 7
        if spec.get("footnote"):
            textbox(20, bottom + 6, 900, 14, spec["footnote"], 8, name="footnote")
        for nm in ("today-line", "deadline-line"):
            try:
                s.Shapes(nm).ZOrder(1)
            except Exception:  # noqa: BLE001 - no such marker on this slide
                pass
        try:
            s.Shapes("closed").ZOrder(1)
        except Exception:  # noqa: BLE001
            pass
        for sh in P.values():
            if sh.Id not in keep:
                sh.Delete()

        new_id = s.SlideID
        for i in range(pres.Slides.Count, 0, -1):
            if pres.Slides(i).SlideID != new_id:
                pres.Slides(i).Delete()
        sp = pres.SectionProperties
        for i in range(sp.Count, 0, -1):
            if sp.SlidesCount(i) == 0:
                sp.Delete(i, False)
        pres.SaveAs(str(out))
        pres.Slides(1).Export(str(png), "PNG", 1920, 1080)
        count = pres.Slides(1).Shapes.Count
    finally:
        pres.Close()
        if app.Presentations.Count == 0:
            app.Quit()
        pythoncom.CoUninitialize()
        work.unlink(missing_ok=True)
    after = sha256(deck)
    if after != before:
        raise SlideMakerError("元の資料が作業中に変わりました（だれかが保存した可能性）。確認してください")
    (OUT_DIR / (out.stem + ".spec.json")).write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"out": str(out), "png": str(png), "shapes": count, "original_sha256": before}


def slide_list(deck: str | Path) -> list[dict[str, Any]]:
    """Titles of the deck's slides (to pick a model slide)."""
    from pptx import Presentation

    out = []
    for no, slide in enumerate(Presentation(str(deck)).slides, 1):
        t = slide.shapes.title.text_frame.text.strip().replace("\n", " ") if slide.shapes.title else ""
        out.append({"no": no, "title": t, "layout": slide.slide_layout.name})
    return out


if __name__ == "__main__":  # python -m nakama.work.slidemaker <deck> <spec.json> <out name>
    import sys

    print(json.dumps(build(sys.argv[1], json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")), sys.argv[3]), ensure_ascii=False))
