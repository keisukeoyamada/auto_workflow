import shutil
import subprocess
from pathlib import Path

import pytest

INDEX = Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html"


def _html():
    return INDEX.read_text(encoding="utf-8")


def test_by_who_defined_before_release_notes_view():
    # const byWho used in the release-note view must be declared first (TDZ ReferenceError otherwise)
    body = _html()[_html().index("async function renderDevreq") :]
    assert body.count("const byWho =") == 1
    assert body.index("const byWho =") < body.index("if (state.dqNotes)")


def test_order_selector_wired():
    html = _html()
    assert 'id="dq-order"' in html and "nakama.dqorder" in html
    assert "dqSortRows(" in html


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_sort_rows():
    html = _html()
    code = html[html.index("function dqSortRows") : html.index("async function renderDevreq")]
    script = code + """
const rows = [{id: "q002", created: "2026-01-02"}, {id: "q010"}, {id: "q001", created: "2026-01-01"}];
const ids = m => dqSortRows(rows, m).map(x => x.id).join(",");
console.log(ids("default"), "|", ids("old"), "|", ids("new"));
"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout.strip()
    assert out == "q002,q010,q001 | q001,q002,q010 | q010,q002,q001"
