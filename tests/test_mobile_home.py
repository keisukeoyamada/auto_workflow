"""Phone home: saved layout, 表示優先, month-end クレジット精算 row (offline, temp dirs only)."""
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from nakama import bizdays, mobile

from nakama.personal import rongo

from nakama.family import credit

INDEX = Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(mobile, "FILE", tmp_path / "ui" / "mobile.json")
    monkeypatch.setattr(credit, "DIR", tmp_path / "credit")
    monkeypatch.setattr(credit, "load_fleet", lambda: SimpleNamespace(credit={"enabled": True}))
    monkeypatch.setattr(rongo, "config", lambda: {"enabled": True})
    monkeypatch.setattr(bizdays, "holidays", lambda: {})
    return tmp_path


def _statement(env, month, imported_at):
    p = env / "credit" / "statements" / f"{month}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"month": month, "rows": [], "source": {"file": "x.csv", "imported_at": imported_at}}))


def test_missing_or_broken_file_gives_default_layout(env):
    assert mobile.layout() == {"order": [], "priority": []}
    mobile.FILE.parent.mkdir(parents=True)
    mobile.FILE.write_text("{ not json")
    assert mobile.layout() == {"order": [], "priority": []}
    mobile.FILE.write_text('["list"]')
    assert mobile.view(date(2026, 10, 1))["order"] == []


def test_layout_is_saved_and_sanitised(env):
    out = mobile.set_layout(order=["tasks", "cal", "tasks", "../x", 5, "Bad Key"], priority=["rongo"])
    assert out == {"order": ["tasks", "cal"], "priority": ["rongo"]}
    assert mobile.layout() == out  # persisted in the file
    assert mobile.set_layout(order=["cal"])["priority"] == ["rongo"]  # None keeps the other value
    with pytest.raises(ValueError):
        mobile.set_layout(order="cal")


def test_priority_only_for_enabled_features(env, monkeypatch):
    with pytest.raises(ValueError):
        mobile.set_layout(priority=["settings"])
    monkeypatch.setattr(rongo, "config", lambda: {})
    with pytest.raises(ValueError):
        mobile.set_layout(priority=["rongo"])
    mobile.set_layout(priority=["credit"])
    assert not (env / "config").exists()  # fleet.yaml is not touched


def test_priority_hidden_when_feature_gets_disabled(env, monkeypatch):
    mobile.set_layout(priority=["rongo", "credit"])
    monkeypatch.setattr(rongo, "config", lambda: {})
    assert mobile.layout()["priority"] == ["credit"]


def test_credit_row_from_last_business_day_until_done(env):
    # 2026-10-30 (Fri) is October's last business day; 10/31 is a Saturday
    assert mobile.credit_period(date(2026, 10, 30)) == "202610"
    assert mobile.credit_period(date(2026, 10, 29)) == "202609"
    assert mobile.credit_period(date(2026, 11, 2)) == "202610"  # carried into early next month
    assert mobile.credit_period(date(2027, 1, 5)) == "202612"
    row = mobile.credit_row(date(2026, 10, 30))
    assert row == {"show": True, "month": "202610", "imported": False}  # only state, no amounts / names
    # not imported yet: "完了" is refused and the row stays
    with pytest.raises(ValueError, match="取込"):
        mobile.credit_done(date(2026, 10, 30))
    assert mobile.credit_row(date(2026, 11, 2))["show"] is True
    _statement(env, "202610", "2026-11-02T09:00:00")
    assert mobile.credit_row(date(2026, 11, 2))["imported"] is True
    assert mobile.credit_done(date(2026, 11, 2), datetime(2026, 11, 2, 9, 5))["show"] is False
    assert mobile.credit_row(date(2026, 11, 20))["show"] is False  # stays hidden for the rest of the cycle
    assert mobile.credit_row(date(2026, 11, 27))["show"] is False
    assert mobile.credit_row(date(2026, 11, 30))["show"] is True  # next month's last business day


def test_old_statement_does_not_count_as_this_months_import(env):
    _statement(env, "202609", "2026-10-05T09:00:00")
    assert mobile.credit_row(date(2026, 10, 30))["imported"] is False


def test_credit_row_hidden_when_credit_disabled(env, monkeypatch):
    monkeypatch.setattr(credit, "load_fleet", lambda: SimpleNamespace(credit={}))
    assert mobile.credit_row(date(2026, 10, 30))["show"] is False


def test_holiday_moves_last_business_day(env, monkeypatch):
    monkeypatch.setattr(bizdays, "holidays", lambda: {"2026-10-30": {"name": "x"}})
    assert mobile.credit_period(date(2026, 10, 29)) == "202610"  # the holiday moves it to Thursday
    assert mobile.credit_period(date(2026, 10, 28)) == "202609"


def test_guest_cannot_reach_mobile_api():
    from nakama import ui

    for tab in ui.GUEST_TAB_APIS:
        assert not any("/api/mobile".startswith(p) for p in ui.GUEST_TAB_APIS[tab])


def test_front_end_is_phone_only_and_has_the_pieces():
    html = INDEX.read_text(encoding="utf-8")
    assert "@media (max-width: 640px)" in html and "(max-width: 640px)" in html
    i = html.index("phone UI (<= 640px)")
    css = html[i : html.index("</style>")]
    # every phone rule sits inside the media query (the only rules outside just hide the new elements)
    outside = css[: css.index("@media (max-width: 640px)")]
    assert "#bnav, #moresheet { display: none; }" in outside and "body.mob" not in outside
    for needle in ("#bnav", ".mt-body", "min-height: 56px", "touch-action: none"):
        assert needle in css
    for label in ("ダッシュボード", "タスク", "対応", "勤怠", "その他"):
        assert label in html
    assert 'BOTTOM_GROUPS = ["g-home", "g-work", "g-inbox", "g-team"]' in html
    for api in ("/api/mobile", "/api/mobile/layout", "/api/mobile/credit_done"):
        assert api in html
    assert "data-pri" in html and "クレジット精算" in html
