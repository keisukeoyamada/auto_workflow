"""Shared test setup."""
import pytest


@pytest.fixture(autouse=True)
def _every_space(monkeypatch):
    """Tests see every space, whatever `space:` this machine's config/fleet.yaml says (tests/test_spaces.py overrides)."""
    monkeypatch.setenv("NAKAMA_SPACE", "all")
