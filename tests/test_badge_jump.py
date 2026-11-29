from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html"


def _html():
    return INDEX.read_text(encoding="utf-8")


def test_badges_are_clickable_in_top_nav():
    html = _html()
    assert 'data-badge="g:${g.id}"' in html and 'data-badge="${t.id}"' in html


def test_badge_lists_use_same_conditions_as_counts():
    html = _html()
    i = html.index("const BADGE_LISTS")
    line = html[i : html.index("\n", i)]
    assert 'action_items: m => m.status === "open"' in line and 'requests: m => m.status === "open"' in line
    assert "drafts: () => true" in line


def test_badge_jump_is_safe_and_guest_not_affected():
    html = _html()
    assert "見つかりません" in html and "scrollIntoView" in html and "flash-jump" in html
    # guests return from renderHeader before any badge is drawn
    j = html.index("function renderHeader")
    assert html.index("guestmode", j) < html.index('data-badge="g:${g.id}"', j)
    # only title + status are shown in the list rows (no body / meta such as from)
    body = html[html.index("async function showBadgePop") : html.index("document.addEventListener", html.index("async function showBadgePop"))]
    assert "i.meta.from" not in body and "i.title" in body
