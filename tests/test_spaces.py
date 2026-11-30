"""Spaces: Work / Personal / Family; one instance serves one or more of them (unset = all)."""
from pathlib import Path
from types import SimpleNamespace

from nakama import spaces


def _fleet(monkeypatch, **kw):
    monkeypatch.setattr(spaces, "load_fleet", lambda: SimpleNamespace(**({"space": "", "space_links": {}} | kw)))


def test_unset_means_every_space(monkeypatch):
    monkeypatch.delenv("NAKAMA_SPACE", raising=False)
    _fleet(monkeypatch)
    assert spaces.served() == spaces.SPACES
    assert spaces.feature_on("kaji", {"enabled": True}) and spaces.feature_on("rongo", {"enabled": True})


def test_home_nas_serves_personal_and_family_in_one(monkeypatch):
    monkeypatch.delenv("NAKAMA_SPACE", raising=False)
    _fleet(monkeypatch, space=["family", "Personal"])
    assert spaces.served() == ("personal", "family")  # SPACES order, case-insensitive
    assert spaces.feature_on("kaji", {"enabled": True}) and spaces.feature_on("rongo", {"enabled": True})
    assert not spaces.has("work")
    assert not spaces.feature_on("kaji", {"enabled": False})


def test_env_wins_and_takes_a_comma_list(monkeypatch):
    _fleet(monkeypatch, space="work")
    monkeypatch.setenv("NAKAMA_SPACE", "personal, family")
    assert spaces.served() == ("personal", "family")
    monkeypatch.setenv("NAKAMA_SPACE", "all")
    assert spaces.served() == spaces.SPACES


def test_work_pc_and_unknown_names(monkeypatch):
    monkeypatch.delenv("NAKAMA_SPACE", raising=False)
    _fleet(monkeypatch, space="work")
    assert spaces.served() == ("work",)
    assert not spaces.feature_on("rongo", {"enabled": True})
    monkeypatch.setenv("NAKAMA_SPACE", "office")  # typo: fall back to every space rather than hide everything
    assert spaces.served() == spaces.SPACES


def test_links_only_for_spaces_served_elsewhere(monkeypatch):
    monkeypatch.setenv("NAKAMA_SPACE", "personal,family")
    _fleet(monkeypatch, space_links={"work": "https://pc.example:8765", "family": "http://x", "personal": "javascript:alert(1)"})
    assert spaces.info() == {"spaces": ["personal", "family"], "space_links": {"work": "https://pc.example:8765"}}


def test_work_only_feed_items():
    assert {"overtime", "meeting", "wbs", "evening"} <= spaces.WORK_NOTICES
    assert "reminder" not in spaces.WORK_NOTICES and "devreq" not in spaces.WORK_NOTICES


def test_page_has_space_switcher():
    html = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="spacebar"' in html and "data-space=" in html and "overview || {}).spaces" in html
    for sp in ("work", "personal", "family"):
        assert f'id: "{sp}"' in html
