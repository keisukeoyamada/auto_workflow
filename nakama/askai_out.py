"""Files the 「AI に聞く」 model may produce: Excel, SVG charts, and plain-text formats.

No code runs: the model only calls these fixed tools (an in-process MCP server), each writing one file into
workspace/askai/files/<thread id>/. Names are sanitized, the extension decides the format, sizes are capped.
"""
from __future__ import annotations

import json
import math
import re
from html import escape
from pathlib import Path
from typing import Any

MIME = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "svg": "image/svg+xml",
        "csv": "text/csv", "md": "text/markdown", "txt": "text/plain", "html": "text/html", "json": "application/json"}
TEXT_EXT = ("csv", "md", "txt", "html", "json", "svg")
MAX_BYTES = 2 * 1024 * 1024
MAX_FILES = 20            # per thread
MAX_ROWS = 5000           # per sheet
# Okabe-Ito: a colour-blind safe categorical order (fixed order, never cycled past its end)
PALETTE = ["#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7", "#56B4E9", "#F0E442", "#000000"]


class OutError(ValueError):
    pass


def files_dir(base: Path, tid: str) -> Path:
    return base / "files" / tid


def safe_name(name: str, ext: str) -> str:
    """'売上 比較.xlsx' -> '売上_比較.xlsx'. Only the given extension is allowed; no folders."""
    stem = Path(str(name or "").replace("\\", "/")).name
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", stem)
    stem = re.sub(r"[^\w\-ー一-龯ぁ-んァ-ヶ]+", "_", stem).strip("._")[:60] or "output"
    if ext not in MIME:
        raise OutError(f"使える形式は {', '.join(MIME)} です")
    return f"{stem}.{ext}"


def _check(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    existing = [p for p in folder.iterdir() if p.is_file()]
    if len(existing) >= MAX_FILES and not (folder / name).exists():
        raise OutError(f"1 つの質問で作れるファイルは {MAX_FILES} 個までです")
    return folder / name


def write_text(folder: Path, filename: str, content: str) -> Path:
    ext = Path(str(filename)).suffix.lstrip(".").lower() or "txt"
    if ext not in TEXT_EXT:
        raise OutError(f"テキストで作れるのは {', '.join(TEXT_EXT)} です（Excel は save_xlsx）")
    raw = str(content).encode("utf-8-sig" if ext == "csv" else "utf-8")  # BOM: Excel opens Japanese CSV correctly
    if len(raw) > MAX_BYTES:
        raise OutError("ファイルが大きすぎます（2MB まで）")
    if ext == "json":
        json.loads(content)  # must be valid
    p = _check(folder, safe_name(filename, ext))
    p.write_bytes(raw)
    return p


def write_xlsx(folder: Path, filename: str, sheets: list[dict[str, Any]]) -> Path:
    """sheets: [{"name": "比較", "rows": [["項目", "A", "B"], ["価格", 1000, 1200]]}]; the first row is bold."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    if not sheets:
        raise OutError("sheets が空です")
    wb = Workbook()
    wb.remove(wb.active)
    for i, s in enumerate(sheets[:20]):
        ws = wb.create_sheet(re.sub(r"[\[\]:*?/\\]", "_", str(s.get("name") or f"Sheet{i + 1}"))[:31])
        rows = list(s.get("rows") or [])[:MAX_ROWS]
        for r in rows:
            ws.append([c if isinstance(c, (int, float)) or c is None else str(c) for c in (r if isinstance(r, list) else [r])])
        for c in ws[1] if rows else []:
            c.font = Font(bold=True)
        for col in ws.columns:  # rough auto width
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(60, max(8, width * 1.6))
        ws.freeze_panes = "A2" if rows else None
    p = _check(folder, safe_name(filename, "xlsx"))
    wb.save(p)
    return p


def chart_svg(kind: str, title: str, labels: list[str], series: list[dict[str, Any]], unit: str = "") -> str:
    """A small, plain SVG chart (bar / line / pie). One y axis; values are labelled sparingly."""
    W, H, L, R, T, B = 720, 420, 64, 24, 48, 64
    labels = [str(x) for x in labels][:40]
    series = [{"name": str(s.get("name") or f"系列{i + 1}"), "values": [float(v or 0) for v in (s.get("values") or [])][:len(labels)]}
              for i, s in enumerate(series[:len(PALETTE)])]
    if not labels or not series:
        raise OutError("labels と series が必要です")
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" font-family="sans-serif" font-size="12">',
           f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
           f'<text x="{W / 2}" y="26" text-anchor="middle" font-size="16" font-weight="700" fill="#222">{escape(title)}</text>']
    if kind == "pie":
        vals = series[0]["values"]
        total = sum(v for v in vals if v > 0) or 1
        cx, cy, r, a0 = 260, 230, 150, -math.pi / 2
        for i, (lab, v) in enumerate(zip(labels, vals)):
            if v <= 0:
                continue
            a1 = a0 + 2 * math.pi * v / total
            x0, y0, x1, y1 = cx + r * math.cos(a0), cy + r * math.sin(a0), cx + r * math.cos(a1), cy + r * math.sin(a1)
            big = 1 if a1 - a0 > math.pi else 0
            col = PALETTE[i % len(PALETTE)]
            out.append(f'<path d="M{cx},{cy} L{x0:.1f},{y0:.1f} A{r},{r} 0 {big} 1 {x1:.1f},{y1:.1f} Z" fill="{col}" stroke="#fff" stroke-width="2"/>')
            out.append(f'<rect x="460" y="{80 + i * 24}" width="14" height="14" fill="{col}"/>'
                       f'<text x="482" y="{92 + i * 24}" fill="#222">{escape(lab)}  {v:g}{escape(unit)}（{v / total:.0%}）</text>')
            a0 = a1
        return "".join(out + ["</svg>"])
    allv = [v for s in series for v in s["values"]] + [0]
    lo, hi = min(allv), max(allv)
    hi = hi if hi > lo else lo + 1
    pw, ph = W - L - R, H - T - B
    y = lambda v: T + ph - (v - lo) / (hi - lo) * ph  # noqa: E731
    for k in range(5):  # recessive grid
        v = lo + (hi - lo) * k / 4
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#e5e5e5"/>'
                   f'<text x="{L - 6}" y="{y(v) + 4:.1f}" text-anchor="end" fill="#666">{v:g}</text>')
    step = pw / len(labels)
    for i, lab in enumerate(labels):
        out.append(f'<text x="{L + step * (i + .5):.1f}" y="{H - B + 18}" text-anchor="middle" fill="#444">{escape(lab[:12])}</text>')
    if kind == "line":
        for si, s in enumerate(series):
            pts = " ".join(f"{L + step * (i + .5):.1f},{y(v):.1f}" for i, v in enumerate(s["values"]))
            out.append(f'<polyline points="{pts}" fill="none" stroke="{PALETTE[si]}" stroke-width="2"/>')
            if s["values"]:
                lx, lv = L + step * (len(s["values"]) - .5), s["values"][-1]
                out.append(f'<circle cx="{lx:.1f}" cy="{y(lv):.1f}" r="4" fill="{PALETTE[si]}"/>'
                           f'<text x="{lx:.1f}" y="{y(lv) - 8:.1f}" text-anchor="middle" fill="#222">{lv:g}</text>')
    else:  # grouped bars
        bw = step * .8 / len(series)
        for si, s in enumerate(series):
            for i, v in enumerate(s["values"]):
                x0 = L + step * i + step * .1 + bw * si
                top, base = y(max(v, 0)), y(min(v, 0) if lo < 0 else lo)
                out.append(f'<rect x="{x0 + 1:.1f}" y="{top:.1f}" width="{max(bw - 2, 1):.1f}" height="{max(base - top, 0):.1f}" rx="3" fill="{PALETTE[si]}"/>')
                if len(series) * len(labels) <= 12:
                    out.append(f'<text x="{x0 + bw / 2:.1f}" y="{top - 4:.1f}" text-anchor="middle" fill="#222">{v:g}</text>')
    if len(series) > 1 or kind == "line":  # legend
        for si, s in enumerate(series):
            out.append(f'<rect x="{L + si * 130}" y="{H - 22}" width="12" height="12" fill="{PALETTE[si]}"/>'
                       f'<text x="{L + si * 130 + 18}" y="{H - 12}" fill="#222">{escape(s["name"][:14])}</text>')
    if unit:
        out.append(f'<text x="{L}" y="{T - 10}" fill="#666">({escape(unit)})</text>')
    return "".join(out + ["</svg>"])


def write_chart(folder: Path, filename: str, kind: str, title: str, labels: list, series: list, unit: str = "") -> Path:
    if kind not in ("bar", "line", "pie"):
        raise OutError("kind は bar / line / pie です")
    p = _check(folder, safe_name(filename, "svg"))
    p.write_text(chart_svg(kind, title, labels, series, unit), encoding="utf-8")
    return p


def mcp_server(folder: Path, on_file):
    """The tools given to the model for one answer; on_file(path) records each file on the thread."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    def wrap(fn):
        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            try:
                p = fn(args)
                on_file(p)
            except Exception as exc:  # noqa: BLE001 - report to the model, never crash the answer
                return {"content": [{"type": "text", "text": f"作れませんでした: {exc}"}], "is_error": True}
            return {"content": [{"type": "text", "text": f"保存しました: {p.name}（{p.stat().st_size:,} バイト）"}]}
        return handler

    xlsx = tool("save_xlsx", "Excel ファイルを作る。sheets=[{name, rows:[[見出し...],[値...]]}]。数値は数値のまま渡す。",
                {"filename": str, "sheets": list})(wrap(lambda a: write_xlsx(folder, a["filename"], a["sheets"])))
    chart = tool("save_chart", "グラフを SVG 画像で作る。kind=bar|line|pie, labels=[...], series=[{name, values:[...]}]（pie は最初の系列だけ）。",
                 {"filename": str, "kind": str, "title": str, "labels": list, "series": list, "unit": str})(
        wrap(lambda a: write_chart(folder, a["filename"], a["kind"], a.get("title", ""), a["labels"], a["series"], a.get("unit", ""))))
    text = tool("save_text", "テキストのファイルを作る（拡張子で形式: .csv .md .txt .html .json .svg）。図解は自分で書いた SVG を .svg で。",
                {"filename": str, "content": str})(wrap(lambda a: write_text(folder, a["filename"], a["content"])))
    return create_sdk_mcp_server("out", tools=[xlsx, chart, text])


OUT_TOOLS = ["mcp__out__save_xlsx", "mcp__out__save_chart", "mcp__out__save_text"]
