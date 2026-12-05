"""The MCP survey memo is saved on its request (owner only), shown in the request detail, and carries no secrets."""
import re
from pathlib import Path

import pytest

from nakama import devreq, mcp_survey


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(devreq, "FILE", tmp_path / "dev" / "requests.json")


def test_saved_on_the_request_not_others():
    devreq.add("別の要望")
    q = devreq.add("メルカリの出品とかのエムシーピーあるかな？")
    row = mcp_survey.save()
    assert row["id"] == q["id"]
    saved = {r["id"]: r for r in devreq.load()}
    assert saved[q["id"]]["research"] == mcp_survey.MEMO
    assert "research" not in saved["q001"]
    before = saved[q["id"]]["updated"]
    mcp_survey.save()  # idempotent
    assert devreq.load()[1]["updated"] == before


def test_no_matching_request_is_a_noop():
    devreq.add("別の要望")
    assert mcp_survey.save() is None
    assert all("research" not in r for r in devreq.load())


def test_hidden_from_family_even_if_shared():
    devreq.add("メルカリの MCP は？", family=True)
    mcp_survey.save()
    assert devreq.load()[0]["research"]
    assert all("research" not in r for r in devreq.for_family())


def test_page_shows_research_for_owner_only():
    html = (Path(mcp_survey.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    assert "x.research && !r.guest" in html


def test_memo_content():
    m = mcp_survey.MEMO
    assert len(m) <= 8000
    for name in ("メルカリ", "Gmail", "カレンダー", "Slack", "Planner", "Obsidian", "最終更新", "追加サービス",
                 "下書き", "本人", "おすすめ", "認証"):
        assert name in m
    assert "未確認" in m and "確認できていない" in m  # honest about what could not be checked
    assert "github.com/modelcontextprotocol/servers" in m
    assert not re.search(r"(sk-|xox[bp]-|ghp_|AKIA)[A-Za-z0-9-]{8,}", m)
    assert not re.search(r"[0-9]+\s*円", m)
