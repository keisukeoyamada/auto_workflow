"""Dashboard embedded above 設定 / 要望 / 使い方 (owner only) - static checks on index.html."""
import re
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")


def test_host_sits_outside_main():
    assert HTML.index('id="dashhost"') < HTML.index('<main id="main">')


def test_embed_tabs_are_owner_only():
    assert 'const DASH_EMBED_TABS = ["settings", "devreq", "guide"]' in HTML
    assert "!GUEST_TABS.length && !ONLY && DASH_EMBED_TABS.includes(state.tab)" in HTML


def test_toggle_state_is_remembered_and_closed_skips_fetch():
    assert 'store.get("dashEmbedOpen")' in HTML and 'store.set("dashEmbedOpen"' in HTML
    assert 'if (!open) body.innerHTML = ""; else renderHome();' in HTML


def test_refresh_follows_visible_tab_only():
    assert "if (changed && dashOn()) renderHome();" in HTML
    assert len(re.findall(r"setInterval\(refreshOverview", HTML)) == 1


def test_mobile_css_has_no_sideways_scroll():
    assert ".dashhost { max-width: 100%; overflow-x: hidden; }" in HTML
