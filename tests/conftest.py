"""Shared test setup."""
import pytest


@pytest.fixture(autouse=True)
def _every_space(monkeypatch):
    """Tests see every space, whatever `space:` this machine's config/fleet.yaml says (tests/test_spaces.py overrides)."""
    monkeypatch.setenv("NAKAMA_SPACE", "all")


@pytest.fixture(autouse=True)
def _wbs_cache_in_tmp(monkeypatch, tmp_path):
    """WBS discovery / parse caches go to workspace/wbs (STAGE_DIR): keep tests out of the real one."""
    from nakama.work import wbs

    monkeypatch.setattr(wbs, "STAGE_DIR", tmp_path / "wbs-stage")
    monkeypatch.setattr(wbs, "_discover_cache", {})
