"""The chore board on a phone: touch scrolls the board, only a long press drags a magnet, repaints keep the scroll."""
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")


def test_phone_css_lets_touch_scroll_over_magnets():
    i = HTML.index("phone: touch on a magnet scrolls the board")
    block = HTML[i : HTML.index(".kj-mag.ghost", i)]
    assert "@media (max-width: 640px)" in block
    assert "touch-action: pan-x pan-y" in block
    # the desktop rule is untouched
    assert ".kj-mag.plan { touch-action: none; cursor: grab;" in HTML


def test_phone_block_comes_after_base_rules():
    m = HTML.index("phone: touch on a magnet scrolls the board")
    for base in (".kj-mag.plan { touch-action: none", ".kj-board { background", ".kj-board .kj-task { text-align"):
        assert HTML.index(base) < m, base


def test_touch_drag_needs_long_press():
    i = HTML.index("function kjDragStart(ev)")
    body = HTML[i : HTML.index("function kjAskMinutes", i)]
    assert 'ev.pointerType === "touch"' in body
    assert "setTimeout(() =>" in body and "passive: false" in body
    assert 'e.type === "pointercancel"' in body


def test_repaint_keeps_scroll_position():
    i = HTML.index("function kjPaint()")
    body = HTML[i : HTML.index("function kjStatusLine", i)]
    assert "scrollLeft" in body and "window.scrollTo" in body
