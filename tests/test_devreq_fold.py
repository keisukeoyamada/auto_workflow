from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html"


def _spec_src():
    html = INDEX.read_text(encoding="utf-8")
    i = html.index("function dqSpec(")
    return html[i : html.index("// Question turns", i)]


def test_spec_is_folded_by_default_with_summary_title():
    src = _spec_src()
    assert "<details" in src and "<summary" in src
    # open only when the user opened it
    assert 'DQ_SPEC_OPEN.has(x.id) ? " open" : ""' in src


def test_open_state_survives_rerender():
    src = _spec_src()
    assert "DQ_SPEC_OPEN.add" in src and "DQ_SPEC_OPEN.delete" in src and '"toggle"' in src
