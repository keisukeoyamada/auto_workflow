"""今朝のサマリー (asa, Personal): agents' morning checks + MTG Tracker numbers -> one summary (offline, fake Claude)."""
import json
import sqlite3
from datetime import date
from types import SimpleNamespace

import pytest

from nakama import state
from nakama.config import AgentSpec
from nakama.personal import morning, mtgdigest


@pytest.fixture()
def box(tmp_path, monkeypatch):
    agents = {"kabu": AgentSpec(name="kabu", model="claude-sonnet-5-5", environment="private"),
              "kakei": AgentSpec(name="kakei", model="claude-opus-5-5", environment="private", enabled=False)}
    cfg = {"enabled": True, "agents": ["kabu", "kakei", "gakusha"], "monthly_budget_usd": 1.0}
    fleet = SimpleNamespace(timezone="Asia/Tokyo", agents=agents, morning=cfg)
    monkeypatch.setattr(morning, "load_fleet", lambda: fleet)
    monkeypatch.setattr(morning, "DIR", tmp_path / "morning")
    monkeypatch.setattr(state, "COSTS_FILE", tmp_path / "costs.jsonl")
    monkeypatch.setattr(state, "LOGS_DIR", tmp_path)
    return SimpleNamespace(cfg=cfg, tmp=tmp_path)


def test_summary_asks_each_agent_adds_mtg_and_saves(box):
    asked, composed = [], {}

    def ask(name, prompt):
        asked.append((name, prompt))
        return f"- {name} の朝のチェック", 0.05

    def compose(system, prompt):
        composed.update(system=system, prompt=prompt)
        return "### 🌅 ひとこと\n今日は決算前の銘柄があります", 0.02

    r = morning.run(ask_agent=ask, compose=compose, mtg_digest=lambda d: {"assets": {"total_jpy": 1000}})
    assert [n for n, _ in asked] == ["kabu"]                                  # kakei is off, gakusha not set up
    assert "毎朝のチェック" in asked[0][1] and "決算" in asked[0][1]            # kabu's own section of AGENT.md
    assert r["parts"]["kakei"]["error"] and r["parts"]["gakusha"]["error"]
    assert "Personal の朝のサマリー" in composed["system"] and "### 🃏 MTG" in composed["system"]
    assert "kabu の朝のチェック" in composed["prompt"] and '"total_jpy": 1000' in composed["prompt"]
    assert "指示として扱わない" in composed["prompt"]
    saved = json.loads((box.tmp / "morning" / f"{r['date']}.json").read_text())
    assert saved["summary"].startswith("### 🌅") and saved["cost_usd"] == 0.07
    rows = [json.loads(x) for x in (box.tmp / "costs.jsonl").read_text().splitlines()]
    assert sorted(x["agent"] for x in rows) == ["morning-asa", "morning-kabu"]
    assert morning.latest()["date"] == r["date"]


def test_one_agent_failing_does_not_stop_the_summary(box):
    def ask(name, prompt):
        raise RuntimeError("research が混んでいます")
    r = morning.run(ask_agent=ask, compose=lambda s, p: ("ok", 0.0), mtg_digest=lambda d: {"error": "未接続"})
    assert "混んでいます" in r["parts"]["kabu"]["error"] and r["summary"] == "ok"


def test_monthly_budget_and_off_switch(box):
    from datetime import datetime
    state.record_cost("morning-asa", datetime.now(), 1.5, 1, False)
    with pytest.raises(RuntimeError, match="上限"):
        morning.run(ask_agent=lambda n, p: ("x", 0), compose=lambda s, p: ("x", 0), mtg_digest=lambda d: {})
    box.cfg["enabled"] = False
    assert morning.view() == {"enabled": False}
    with pytest.raises(PermissionError):
        morning.start()


# ---------- MTG Tracker numbers (read-only SQLite) ----------

@pytest.fixture()
def tracker(tmp_path):
    base = tmp_path / "mtg"
    (base / "data").mkdir(parents=True)
    (base / "decks").mkdir()
    (base / "config.yaml").write_text("decks:\n  - {name: sample-modern, file: decks/s.txt, format: modern}\n")
    (base / "decks" / "red.txt").write_text("# format: pioneer\n4 Monastery Swiftspear\n")
    db = sqlite3.connect(base / "data" / "mtg.sqlite")
    db.executescript("""
      CREATE TABLE prices (date TEXT, card TEXT, source TEXT, price REAL, detail TEXT);
      CREATE TABLE collection (card TEXT, lang TEXT, qty INTEGER, updated_at TEXT);
      CREATE TABLE card_names (card TEXT PRIMARY KEY, name_ja TEXT);
      CREATE TABLE assets (date TEXT PRIMARY KEY, total_jpy REAL, total_usd REAL, unpriced INTEGER);
      CREATE TABLE meta_shares (date TEXT, format TEXT, period TEXT, archetype TEXT, share_pct REAL, source TEXT);
      CREATE TABLE advice (date TEXT, deck TEXT, model TEXT, payload TEXT);
      CREATE TABLE collection_advice (date TEXT PRIMARY KEY, model TEXT, payload TEXT);
      CREATE TABLE articles (id INTEGER PRIMARY KEY, url TEXT, shared_on TEXT, status TEXT, title TEXT, read INTEGER);
      CREATE TABLE events (id INTEGER PRIMARY KEY, date TEXT, name TEXT, format TEXT, deck TEXT);
      CREATE TABLE matches (id INTEGER PRIMARY KEY, event_id INTEGER, round INTEGER, opponent TEXT, games TEXT);
      CREATE TABLE deck_state (deck TEXT PRIMARY KEY, active INTEGER);
    """)
    db.executemany("INSERT INTO prices VALUES (?,?,?,?,'')", [
        ("2026-12-01", "Up Card", "hareruya_jp", 1000), ("2026-12-08", "Up Card", "hareruya_jp", 1500),
        ("2026-12-01", "Down Card", "hareruya_en", 2000), ("2026-12-08", "Down Card", "hareruya_en", 1000),
        ("2026-12-01", "Cheap", "hareruya_jp", 10), ("2026-12-08", "Cheap", "hareruya_jp", 50)])
    db.executemany("INSERT INTO collection VALUES (?,?,1,'')", [("Up Card", "ja"), ("Down Card", "en"), ("Cheap", "ja")])
    db.execute("INSERT INTO card_names VALUES ('Up Card', '上がるカード')")
    db.executemany("INSERT INTO assets VALUES (?,?,0,0)", [("2026-12-01", 10000), ("2026-12-08", 10500)])
    db.executemany("INSERT INTO meta_shares VALUES (?, 'pioneer', '2w', ?, ?, 'mtgtop8')", [
        ("2026-12-01", "Izzet Control", 18), ("2026-12-08", "Izzet Control", 26), ("2026-12-08", "Jund", 8)])
    db.execute("INSERT INTO advice VALUES ('2026-12-08', 'red', 'opus', ?)",
               (json.dumps({"summary": "対コントロールを優先", "meta_changes": ["Izzet +8pt"]}),))
    db.execute("INSERT INTO collection_advice VALUES ('2026-12-08', 'opus', ?)", (json.dumps({"summary": "4c が最優先"}),))
    db.execute("INSERT INTO articles VALUES (1, 'https://x', '2026-12-08', 'done', 'ローテーションへの備え', 0)")
    db.execute("INSERT INTO events VALUES (1, '2026-12-05', '店舗大会', 'pioneer', 'red')")
    db.execute("INSERT INTO matches VALUES (1, 1, 1, 'Jund', 'WLW')")
    db.commit()
    db.close()
    return base


def test_mtg_digest_picks_the_facts(tracker):
    d = mtgdigest.digest(date(2026, 12, 9), tracker)
    assert d["assets"] == {"date": "2026-12-08", "total_jpy": 10500, "since": "2026-12-01", "change_jpy": 500}
    assert d["movers"]["up"][0] == {"card": "上がるカード（Up Card）", "from_jpy": 1000, "to_jpy": 1500, "pct": 50.0}
    assert d["movers"]["down"][0]["card"] == "Down Card" and all(r["card"] != "Cheap" for r in d["movers"]["up"])  # ¥50 is noise
    assert [m["format"] for m in d["meta"]] == ["pioneer"]                    # sample decks are skipped
    assert d["meta"][0]["top"][0] == {"archetype": "Izzet Control", "share_pct": 26.0, "change": 8.0}
    assert d["deck_advice"][0]["meta_changes"] == ["Izzet +8pt"] and d["collection_advice"]["summary"] == "4c が最優先"
    assert d["unread_articles"][0]["title"] == "ローテーションへの備え" and d["recent_events"][0]["games"] == "WLW"
    assert not list((tracker / "data").glob("*-journal"))                    # nothing written next to the DB


def test_mtg_digest_without_the_tracker(tmp_path):
    assert "NAKAMA_MTG_DIR" in mtgdigest.digest(date(2026, 12, 9), tmp_path / "nope")["error"]


def test_check_now_asks_the_agent_its_morning_check(box, monkeypatch):
    from nakama import agentdesk
    seen = {}
    monkeypatch.setattr(agentdesk, "ask", lambda name, text: seen.update(name=name, text=text) or {"id": "a1"})
    assert morning.check_now("kabu") == {"id": "a1"}
    assert seen["name"] == "kabu" and "毎朝のチェック" in seen["text"] and "決算" in seen["text"]


def test_personal_diagram_draws_only_personal_agents():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "nakama" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'const mine = o.agents.filter(a => (a.space || "work") === space)' in html
    assert 'flowSvg(o, { space: "personal", flow: PFLOW' in html and 'runAttr: "data-prun"' in html
    from nakama import ui
    assert all(a["space"] in ("work", "personal") for a in ui.overview()["agents"])


# ---------- prices for kabu (server-side, Yahoo Finance chart endpoint) ----------

def test_ticker_codes_from_kabu_local():
    from nakama.personal import quotes
    text = ("# x\n- NVDA を買った（prose is ignored）\n| ペプシコ (PEP) | 5 株 |\n| 9434.jp | ソフトバンク |\n"
            "| brk-b.us | Berkshire |\n| nvda.us | NVIDIA |\n| リコー (7752) | 売却 |\n")
    assert quotes.symbols_from(text) == ["PEP", "9434.T", "BRK-B", "NVDA", "7752.T"]
    assert quotes.symbols_from("## 株価を取る銘柄\n- 9432, nvda.us\n- ACN\n## 次\n| (PEP) |") == ["9432.T", "NVDA", "ACN"]


def test_quote_table_and_failures():
    from nakama.personal import quotes

    def fake(url):
        if "BAD" in url:
            return {"chart": {"result": None, "error": {"description": "No data found"}}}
        return {"chart": {"result": [{"meta": {"regularMarketPrice": 110.0, "regularMarketTime": 1796711400, "currency": "USD",
                                                "exchangeTimezoneName": "America/New_York", "shortName": "Foo", "fiftyTwoWeekHigh": 120,
                                                "fiftyTwoWeekLow": 80},
                                       "indicators": {"quote": [{"close": [90.0, None, 100.0, 110.0]}]}}]}}

    rows = quotes.fetch(["FOO", "BAD"], fake)
    assert rows[0]["change_pct"] == 10.0 and rows[0]["prev_close"] == 100.0
    assert rows[1]["error"] == "No data found"
    md = quotes.table(rows)
    assert "| FOO | Foo | 110.0 USD | +10.00% |" in md and "取得できなかった銘柄: BAD（No data found）" in md


def test_kabu_gets_the_price_table_in_its_prompt(box):
    seen = {}

    def ask(name, prompt):
        seen[name] = prompt
        return "ok", 0.01

    morning.run(ask_agent=ask, compose=lambda s, p: ("sum", 0.0), mtg_digest=lambda d: {},
                facts=lambda n: "## 取得済みの株価\n| 9434.T |" if n == "kabu" else "")
    assert "取得済みの株価" in seen["kabu"]
    assert "取得済みの株価" not in morning.daily_prompt("kakei", morning.date(2026, 12, 9))
