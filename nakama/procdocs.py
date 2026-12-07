"""Procedure documents (手順書) under folders set in fleet.yaml, linked to routines; read-only previews.

fleet.yaml:
  procedure_docs:
    roots: ["C:/path/to/notes"]       # walked for documents (md txt html xlsx xlsm docx pptx pdf)
A routine's `docs` (routines.json) lists linked files. A routine without links gets suggestions: files whose
name / folder shares words with the routine name (e.g. "EC2スナップショットの削除" -> "EC2スナップショット_削除方法.md").
Nothing here writes into the folders.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Any

from .config import load_fleet

EXTS = {".md", ".txt", ".html", ".htm", ".xlsx", ".xlsm", ".docx", ".pptx", ".pdf"}
SKIP = {".obsidian", ".git", "node_modules", "__pycache__", ".trash"}
MAX_FILES = 8000
_cache: tuple[float, tuple, list[Path]] = (0.0, (), [])
WORD = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}|[ァ-ヶー]{2,}|[一-龠々]{2,}")
# words too common in routine names to tell documents apart
STOP = {"確認", "作成", "対応", "更新", "管理", "実施", "資料", "定例", "格納", "共有", "依頼", "送付", "最新化", "棚卸", "チェック",
        "週次", "月次", "設定", "実績", "新規", "追加", "変更", "レビュー"}


class DocError(ValueError):
    pass


_roots_cache: tuple[float, list[Path]] = (0.0, [])


def roots() -> list[Path]:
    """fleet.yaml procedure_docs.roots (kept 10 s: one routine screen asks once per row)."""
    global _roots_cache
    if time.time() - _roots_cache[0] > 10:
        cfg = getattr(load_fleet(), "procedure_docs", None) or {}
        _roots_cache = (time.time(), [Path(os.path.expanduser(str(r))).resolve() for r in cfg.get("roots") or [] if str(r).strip()])
    return list(_roots_cache[1])


def index() -> list[Path]:
    """Documents under the roots (cached 10 min: walking a vault takes seconds)."""
    global _cache
    rs = tuple(roots())
    if _cache[1] == rs and time.time() - _cache[0] < 600:
        return _cache[2]
    out: list[Path] = []
    for r in rs:
        for dirpath, dirs, files in os.walk(r):
            dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith(".")]
            for f in files:
                if Path(f).suffix.lower() in EXTS and not f.startswith("~$"):
                    out.append(Path(dirpath) / f)
            if len(out) >= MAX_FILES:
                break
    _cache = (time.time(), rs, out)
    return out


def _allowed(path: str) -> Path:
    p = Path(path).expanduser().resolve()
    if not p.is_file() or not any(p.is_relative_to(r) for r in roots()):
        raise DocError(f"手順書のフォルダ（procedure_docs.roots）の外か、ファイルがありません: {path}")
    return p


def _words(text: str) -> set[str]:
    t = unicodedata.normalize("NFKC", text)
    return {w.lower() for w in WORD.findall(t)}


def suggest(name: str, limit: int = 5) -> list[dict[str, Any]]:
    """Files whose name (and folder) share words with the routine name, best first."""
    want = {w for w in _words(name) if w not in STOP}
    if not want:
        return []
    best: dict[str, tuple[int, Path]] = {}
    for p in index():
        have_name = {h for h in _words(p.stem) if h not in STOP}
        have_dir = {h for h in _words(p.parent.name) if h not in STOP}

        def part(w: str, have: set[str]) -> int:  # the length that matches: the whole word, or a long piece of it
            if any(w in h for h in have):
                return len(w)
            return max((len(h) for h in have if len(h) >= 4 and h in w), default=0)

        score = sum(part(w, have_name) for w in want) * 2 + sum(part(w, have_dir) for w in want)
        if score < 8:
            continue
        key = p.stem.lower()  # an Obsidian note and its HTML export (often in another folder): keep one (the .md)
        if key not in best or (p.suffix.lower() == ".md" and best[key][1].suffix.lower() != ".md"):
            best[key] = (score, p)
    scored = sorted(best.values(), key=lambda x: (-x[0], len(str(x[1]))))
    return [describe(p) | {"score": s} for s, p in scored[:limit]]


_sug_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def suggest_cached(name: str, limit: int = 5) -> list[dict[str, Any]]:
    """suggest() kept 10 minutes per name: the routine screen shows every row's candidates at once."""
    hit = _sug_cache.get(name)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    out = suggest(name, limit)
    _sug_cache[name] = (time.time(), out)
    return out


def browse(path: str = "") -> dict[str, Any]:
    """One folder under the roots: its sub-folders and documents (the first root when no path is given)."""
    rs = roots()
    if not rs:
        raise DocError("fleet.yaml の procedure_docs.roots に手順書のフォルダを書いてください")
    p = Path(path).expanduser().resolve() if path else rs[0]
    if not p.is_dir() or not any(p.is_relative_to(r) for r in rs):
        raise DocError(f"手順書のフォルダ（procedure_docs.roots）の外です: {path}")
    root = next(r for r in rs if p.is_relative_to(r))
    dirs, files = [], []
    for c in sorted(p.iterdir(), key=lambda x: x.name.lower()):
        if c.is_dir() and c.name not in SKIP and not c.name.startswith("."):
            dirs.append({"name": c.name, "path": str(c)})
        elif c.is_file() and c.suffix.lower() in EXTS and not c.name.startswith("~$"):
            files.append(describe(c))
    return {"path": str(p), "root": str(root), "parent": str(p.parent) if p != root else "",
            "crumbs": [{"name": x.name or str(x), "path": str(x)} for x in [root, *reversed([q for q in p.parents if q.is_relative_to(root) and q != root])]]
            + ([{"name": p.name, "path": str(p)}] if p != root else []),
            "dirs": dirs, "files": files, "roots": [str(r) for r in rs]}


def describe(p: Path) -> dict[str, Any]:
    r = next((r for r in roots() if p.is_relative_to(r)), None)
    st = p.stat() if p.exists() else None
    return {"path": str(p), "name": p.name, "folder": str(p.parent), "rel": str(p.relative_to(r)) if r else p.name,
            "ext": p.suffix.lower().lstrip("."), "exists": p.exists(),
            "updated": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)) if st else ""}


def preview(path: str, limit: int = 40000) -> dict[str, Any]:
    """Read-only preview: md / txt as text, html as html (shown sandboxed), office files as their text, pdf by URL."""
    p = _allowed(path)
    ext = p.suffix.lower()
    base = describe(p)
    if ext in (".md", ".txt"):
        return base | {"kind": "markdown" if ext == ".md" else "text", "text": p.read_text(encoding="utf-8", errors="replace")[:limit]}
    if ext in (".html", ".htm"):
        return base | {"kind": "html", "html": p.read_text(encoding="utf-8", errors="replace")[:limit * 5]}
    if ext == ".pdf":
        return base | {"kind": "pdf"}
    if ext in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        wb = load_workbook(p, read_only=True, data_only=True)
        parts = []
        for ws in wb.worksheets[:8]:
            rows = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 200:
                    break
                vals = ["" if v is None else str(v) for v in row[:15]]
                if any(vals):
                    rows.append(vals)
            parts.append({"sheet": ws.title, "rows": rows})
        wb.close()
        return base | {"kind": "sheets", "sheets": parts}
    if ext == ".docx":
        xml = zipfile.ZipFile(p).read("word/document.xml").decode("utf-8")
        paras = ["".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", m)) for m in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S)]
        return base | {"kind": "text", "text": "\n".join(x for x in paras if x.strip())[:limit]}
    if ext == ".pptx":
        from pptx import Presentation

        out = []
        for no, s in enumerate(Presentation(str(p)).slides, 1):
            texts = [sh.text_frame.text for sh in s.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
            out.append(f"--- スライド {no} ---\n" + "\n".join(texts))
        return base | {"kind": "text", "text": "\n".join(out)[:limit]}
    raise DocError(f"プレビューできない形式です: {ext}")


def file_bytes(path: str) -> tuple[bytes, str]:
    p = _allowed(path)
    if p.suffix.lower() != ".pdf":
        raise DocError("ファイルとして返すのは PDF だけです")
    return p.read_bytes(), "application/pdf"


def reveal(path: str) -> dict[str, Any]:
    """Open the folder with the file selected (Windows Explorer; elsewhere the folder)."""
    p = _allowed(path)
    if os.name == "nt":
        subprocess.Popen(["explorer", "/select,", str(p)])  # noqa: S603,S607 - a path checked against the roots
    else:
        subprocess.Popen(["xdg-open", str(p.parent)])  # noqa: S603,S607
    return {"ok": True}
