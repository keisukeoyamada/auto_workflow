from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")


def test_phone_square_tiles_icon_and_count_only():
    assert "grid-template-columns: repeat(3, 1fr)" in HTML and "aspect-ratio: 1 / 1" in HTML
    i = HTML.index('<button class="dq-sqt"')
    tile = HTML[i : HTML.index("</button>", i)]
    assert "aria-label" in tile and 'title="${l}"' in tile
    assert "${l}</span>" not in tile  # no visible text label


def test_tile_opens_list_and_back_returns():
    assert "data-dqst" in HTML and 'id="dq-back"' in HTML
    assert 't.id === "dq-back"' in HTML and "t.dataset.dqst" in HTML
