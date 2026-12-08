"""Teams messages written by Power Automate (one JSON per message) -> the inbox, then the same triage as mail."""
import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from nakama.work import mailtriage as mt
from nakama.work import outlookmail as om
from nakama.work import teamsmsg as tm

TZ = ZoneInfo("Asia/Tokyo")
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=TZ)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    flow = tmp_path / "onedrive" / "teams-inbox"
    flow.mkdir(parents=True)
    for mod, names in ((mt, {"MAIL_DIR": "", "INBOX": "inbox", "DRAFTS": "drafts", "FEEDBACK": "feedback.jsonl",
                             "LEARNED": "learned.md", "LEARN_STATE": "learned_state.json", "MONITOR": "kinds.json",
                             "ACTION_ITEMS": "action_items"}),
                       (om, {"INBOX": "inbox", "SEEN": "seen.json", "STATUS": "status.json"}),
                       (tm, {"SEEN": "teams_seen.json", "STATUS": "teams_status.json"})):
        for k, v in names.items():
            monkeypatch.setattr(mod, k, tmp_path / v if v else tmp_path)
    fleet = SimpleNamespace(outlook={"enabled": True}, timezone="Asia/Tokyo",
                            teams_inbox={"enabled": True, "folder": str(flow), "me": ["自分"]})
    for mod in (mt, om, tm):
        monkeypatch.setattr(mod, "load_fleet", lambda: fleet)
    return SimpleNamespace(root=tmp_path, flow=flow)


def drop(ws, name, data):
    (ws.flow / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_contract_and_raw_trigger_output_are_both_read(ws):
    drop(ws, "a.json", {"id": "111", "created": "2026-12-08T01:00:00Z", "from_name": "佐藤", "chat": "開発チーム",
                        "chat_id": "19:abc@thread.v2", "body": "<p>明日の会議、<b>15時</b>で大丈夫ですか？</p>"})
    drop(ws, "b.json", {"id": "222", "createdDateTime": "2026-12-08T02:00:00Z", "chatId": "19:xyz123@unq.gbl.spaces",
                        "from": {"user": {"displayName": "鈴木", "id": "u-1"}}, "body": {"content": "資料ありがとうございます"}})
    drop(ws, "c.json", {"id": "333", "created": "2026-12-08T02:30:00Z", "from_name": "自分", "body": "了解です"})
    r = tm.fetch(NOW)
    assert len(r["added"]) == 2 and r["skipped"] == 1 and not r["error"]   # my own message is not triaged
    a, _ = mt.read(mt.mail_path(r["added"][0]))
    b, body_b = mt.read(mt.mail_path(r["added"][1]))
    assert (a["source"], a["folder"], a["status"], a["date"]) == ("teams", "Teams/開発チーム", "triage", "2026-12-08T10:00:00+09:00")
    assert a["subject"] == "[開発チーム] 明日の会議、15時で大丈夫ですか？"
    assert a["link"].startswith("https://teams.microsoft.com/l/message/19%3Aabc%40thread.v2/111")
    assert (b["from_name"], b["folder"], body_b.strip()) == ("鈴木", "Teams/チャット spaces", "資料ありがとうございます")
    assert sorted(p.name for p in (ws.flow / "done").iterdir()) == ["a.json", "b.json", "c.json"]   # flow folder stays small
    drop(ws, "a.json", {"id": "111", "created": "2026-12-08T01:00:00Z", "body": "same again"})
    assert tm.fetch(NOW)["added"] == []                                     # never twice


def test_teams_messages_go_through_the_same_triage(ws):
    drop(ws, "a.json", {"id": "111", "created": "2026-12-08T01:00:00Z", "from_name": "佐藤", "chat": "開発チーム",
                        "body": "見積の件、今日中に返事もらえますか？"})
    mid = tm.fetch(NOW)["added"][0]
    prompts = []
    mt.triage(ask=lambda p, s: prompts.append(p) or json.dumps(
        {"summary": "見積の返事の催促", "needs_reply": True, "priority": "high", "draft": "今日中に返します", "todo": "見積の返事"},
        ensure_ascii=False))
    assert "Teams のチャットメッセージ" in prompts[0]
    meta, _ = mt.read(mt.mail_path(mid))
    assert meta["status"] == "reply" and mt.draft_text(mid) == "今日中に返します"
    assert (ws.root / "action_items" / f"mail-{mid}.md").exists()


def test_status_and_missing_folder(ws, monkeypatch):
    st = tm.status()
    assert st["folder_ok"] and st["waiting"] == 0 and "Power Automate" in st["guide"]
    tm.load_fleet().teams_inbox["folder"] = str(ws.root / "nope")
    assert "フォルダが見つかりません" in tm.fetch(NOW)["error"]
    tm.load_fleet().teams_inbox["enabled"] = False
    assert "未設定" in tm.fetch(NOW)["error"]


def test_html_to_text():
    assert tm.html_to_text("<div>a<br>b</div><ul><li>x</li><li>y</li></ul>&amp;&nbsp;z") == "a\nb\n・x\n・y\n& z"
