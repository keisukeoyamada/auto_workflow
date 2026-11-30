"""Spaces: one image, one instance per space (Work / Personal / Family); unset = all in one."""
from pathlib import Path
from types import SimpleNamespace

from nakama import spaces


def _fleet(monkeypatch, **kw):
    monkeypatch.setattr(spaces, "load_fleet", lambda: SimpleNamespace(**({"space": "", "space_links": {}} | kw)))


def test_unset_means_every_space(monkeypatch):
    monkeypatch.delenv("NAKAMA_SPACE", raising=False)
    _fleet(monkeypatch)
    assert spaces.current() == "all"
    assert all(spaces.has(s) for s in spaces.SPACES)
    assert spaces.feature_on("kaji", {"enabled": True})


def test_env_wins_over_fleet_and_limits_features(monkeypatch):
    _fleet(monkeypatch, space="work")
    monkeypatch.setenv("NAKAMA_SPACE", "Family")
    assert spaces.current() == "family"
    assert spaces.has("family") and not spaces.has("work")
    assert spaces.feature_on("kaji", {"enabled": True})
    assert not spaces.feature_on("rongo", {"enabled": True})  # a Personal feature stays off on the Family instance
    assert not spaces.feature_on("kaji", {"enabled": False})


def test_fleet_space_and_unknown_value(monkeypatch):
    monkeypatch.delenv("NAKAMA_SPACE", raising=False)
    _fleet(monkeypatch, space="personal")
    assert spaces.current() == "personal"
    monkeypatch.setenv("NAKAMA_SPACE", "office")  # typo: fall back to all rather than hide everything
    assert spaces.current() == "all"


def test_links_keep_known_spaces_and_http_only(monkeypatch):
    monkeypatch.setenv("NAKAMA_SPACE", "personal")
    _fleet(monkeypatch, space_links={"family": "http://nas.local:8767", "work": "javascript:alert(1)", "x": "http://a"})
    assert spaces.info() == {"space": "personal", "space_links": {"family": "http://nas.local:8767"}}


def test_work_only_feed_items():
    assert {"overtime", "meeting", "wbs", "evening"} <= spaces.WORK_NOTICES
    assert "reminder" not in spaces.WORK_NOTICES and "devreq" not in spaces.WORK_NOTICES


def test_page_has_space_switcher():
    html = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="spacebar"' in html and "data-space=" in html
    for sp in ("work", "personal", "family"):
        assert f'id: "{sp}"' in html
