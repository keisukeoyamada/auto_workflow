"""Phone: 「ダッシュボード」 is a tab next to 要望 (bottom of the tab list), not embedded in 要望; tiles are 5 columns."""
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")


def test_dashboard_is_not_embedded_in_other_tabs():
    for word in ("dashhost", "DASH_EMBED_TABS", "syncDashHost", "dashOn", "dash-toggle"):
        assert word not in HTML


def test_phone_sheet_puts_dashboard_last_in_request_group():
    assert 'g === rest[rest.length - 1] && byId.home ? ["home"] : []' in HTML
    # PC grouping is unchanged: home stays only in its own group
    assert '{ id: "g-sys", label: "設定", tabs: ["settings", "holidays", "devreq", "improve", "guide"] }' in HTML
    assert '{ id: "g-home", label: "ダッシュボード", tabs: ["home", "askai", "agents"] }' in HTML  # q170: 調べ物 beside the home


def test_phone_tiles_are_five_columns_and_small():
    assert "body.mob .mt-body .tiles.home-tiles { grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 4px;" in HTML
    assert "-webkit-line-clamp: 2;" in HTML
    # PC rule untouched
    assert ".tiles.home-tiles { grid-template-columns: repeat(3, minmax(0, 150px));" in HTML
