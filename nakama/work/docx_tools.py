"""Word (.docx) tools for the 議事メモレビュー agent: read with highlights, and edit with a backup.

- read_docx: parses word/document.xml directly (any OS). Each paragraph is numbered like Word's Paragraphs(n);
  highlighted runs are shown as [[色:text]] and list paragraphs start with "•".
- edit_docx: drives Word through COM (Windows only), like a person would: a backup copy is made first, every
  target paragraph must still contain the text the model expects (else nothing is written), replaced / inserted
  text gets a highlight (pink by default), and inserted paragraphs take the list format of the paragraph above.
The caller decides which paths are allowed (memoreview.check); these functions trust the path they are given.
"""
from __future__ import annotations

import shutil
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
HIGHLIGHT_INDEX = {"none": 0, "yellow": 7, "pink": 5, "green": 4, "turquoise": 3, "red": 6, "gray": 16}
MAX_CHARS = 120_000


def _main_paragraphs(node):
    """Paragraphs of the main text in order (tables included, text boxes skipped: Word numbers them separately)."""
    for child in node:
        if child.tag == f"{W}p":
            yield child
        elif not child.tag.endswith("}txbxContent") and not child.tag.endswith("}AlternateContent"):
            yield from _main_paragraphs(child)


def _runs(node):
    """Text runs of one paragraph (in hyperlinks / insertions too), not the ones inside a text box or drawing."""
    for child in node:
        if child.tag == f"{W}r":
            yield child
        elif not child.tag.endswith(("}txbxContent", "}AlternateContent", "}drawing", "}pict")):
            yield from _runs(child)


def read_docx(path: str) -> str:
    """Numbered paragraphs with highlights marked, e.g. `0022 • [[yellow:12月中旬リリース…]]`."""
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    body = root.find(f"{W}body")
    out = []
    for i, p in enumerate(_main_paragraphs(body), start=1):
        bullet = "• " if p.find(f"{W}pPr/{W}numPr") is not None else ""
        parts: list[tuple[str, str]] = []
        for r in _runs(p):
            text = "".join(t.text or "" for t in r.findall(f"{W}t"))  # direct text only (not a nested text box)
            if not text:
                continue
            h = r.find(f"{W}rPr/{W}highlight")
            color = h.get(f"{W}val") if h is not None else ""
            if parts and parts[-1][0] == color:
                parts[-1] = (color, parts[-1][1] + text)
            else:
                parts.append((color, text))
        line = "".join(f"[[{c}:{s}]]" if c and c not in ("none", "white") else s for c, s in parts)
        out.append(f"{i:04d} {bullet}{line}")
    text = "\n".join(out)
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + "\n…（長いため以降は省略）"


def edit_docx(path: str, edits: list[dict[str, Any]], backup_dir: Path) -> dict[str, Any]:
    """edits: [{"para": n, "old": "今の文の一部", "new": "直した文"}  -> replace that part
               {"after": n, "text": "新しい段落"}                       -> insert a paragraph after n]
    each may carry "highlight": pink (default) / green / yellow / none."""
    if sys.platform != "win32":
        raise RuntimeError("docx の編集は Windows（Word）でだけできます")
    if not edits:
        raise ValueError("edits が空です")
    import pythoncom
    import win32com.client

    src = Path(path)
    backup_dir.mkdir(parents=True, exist_ok=True)
    bk = backup_dir / f"{src.stem}_退避_{datetime.now():%Y%m%d-%H%M%S}{src.suffix}"
    shutil.copy2(src, bk)
    pythoncom.CoInitialize()
    word = win32com.client.DispatchEx("Word.Application")  # its own hidden instance, never the user's Word
    word.Visible = False
    word.DisplayAlerts = 0
    doc = None
    try:
        doc = word.Documents.Open(str(src), AddToRecentFiles=False)
        P = doc.Paragraphs

        def body(n: int):
            r = P(n).Range
            r.MoveEnd(1, -1)  # without the paragraph mark
            return r

        for e in edits:  # check everything before writing anything
            if "para" in e:
                n, old = int(e["para"]), str(e.get("old", ""))
                if not (1 <= n <= P.Count) or not old or old not in body(n).Text:
                    raise ValueError(f"段落 {n} に「{old[:30]}」がありません（読み直してから指定してください）")
            elif "after" in e:
                if not (1 <= int(e["after"]) <= P.Count) or not str(e.get("text", "")).strip():
                    raise ValueError(f"after {e.get('after')} の段落追加が不正です")
            else:
                raise ValueError("各 edit には para か after が必要です")
        done = []
        key = lambda e: int(e.get("para", e.get("after", 0)))  # noqa: E731
        for e in sorted(edits, key=key, reverse=True):  # bottom up: earlier numbers stay valid
            color = HIGHLIGHT_INDEX.get(str(e.get("highlight") or "pink"), 5)
            if "para" in e:
                n, old, new = int(e["para"]), str(e["old"]), str(e.get("new", ""))
                r = body(n)
                start = r.Start + r.Text.index(old)
                doc.Range(start, start + len(old)).Text = new
                if new:
                    doc.Range(start, start + len(new)).HighlightColorIndex = color
                done.append(f"段落 {n} を修正")
            else:
                n = int(e["after"])
                P(n).Range.InsertParagraphAfter()
                lf = P(n).Range.ListFormat
                if lf.ListType:  # keep the bullet / numbering of the paragraph above
                    P(n + 1).Range.ParagraphFormat = P(n).Range.ParagraphFormat
                    P(n + 1).Range.ListFormat.ApplyListTemplateWithLevel(
                        ListTemplate=lf.ListTemplate, ContinuePreviousList=True, ApplyTo=0, DefaultListBehavior=2)
                    P(n + 1).Range.ListFormat.ListLevelNumber = lf.ListLevelNumber
                body(n + 1).Text = str(e["text"])
                body(n + 1).HighlightColorIndex = color
                done.append(f"段落 {n} の後に追加")
        doc.Save()
        return {"ok": True, "backup": str(bk), "done": done}
    finally:
        if doc is not None:
            doc.Close(SaveChanges=False)
        word.Quit()
