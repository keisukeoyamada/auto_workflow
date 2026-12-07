"""Mail triage: summary / needs-reply / draft per mail, learning from the owner's corrections, alert kinds, memos."""
import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from nakama import goyoukiki
from nakama.work import mailtriage as mt
from nakama.work import outlookmail as om


@pytest.fixture
def ws(tmp_path, monkeypatch):
    for mod, names in ((mt, {"MAIL_DIR": "", "INBOX": "inbox", "DRAFTS": "drafts", "FEEDBACK": "feedback.jsonl",
                             "LEARNED": "learned.md", "LEARN_STATE": "learned_state.json", "MONITOR": "kinds.json"}),
                       (om, {"INBOX": "inbox", "SEEN": "seen.json", "STATUS": "status.json"}),
                       (goyoukiki, {"DIR": "gy", "NOTES": "gy/notes.jsonl", "SHARED": "gy/shared.md"})):
        for k, v in names.items():
            monkeypatch.setattr(mod, k, tmp_path / v if v else tmp_path)
    cfg = {"enabled": True, "monitor_folders": ["監視"]}
    fleet = SimpleNamespace(outlook=cfg, timezone="Asia/Tokyo")
    monkeypatch.setattr(mt, "load_fleet", lambda: fleet)
    monkeypatch.setattr(om, "load_fleet", lambda: fleet)
    return tmp_path


def put(mail_id, subject, sender="a@example.com", status="triage", folder="受信トレイ", kind="", date="2026-12-07T09:00:00+09:00",
        body="本文です"):
    m = {"entry_id": mail_id, "thread": "", "from": sender, "from_name": "相手", "to": "me", "cc": "",
         "subject": subject, "date": date, "body": body, "folder": folder}
    return om.write_mail(m, status, kind=kind)


def answer(needs, draft="お世話になっております。承知しました。"):
    return lambda prompt, system: json.dumps({"summary": "見積の確認依頼", "needs_reply": needs, "priority": "high",
                                              "reason": "質問されている", "draft": draft if needs else ""}, ensure_ascii=False)


def test_triage_summarises_judges_and_drafts(ws):
    mid = put("a", "見積の件")
    r = mt.triage(ask=answer(True))
    assert r["done"][0]["needs_reply"] and not r["errors"]
    meta, _ = mt.read(ws / "inbox" / f"{mid}.md")
    assert (meta["status"], meta["needs_reply"], meta["priority"], meta["summary"]) == ("reply", "yes", "high", "見積の確認依頼")
    assert mt.draft_text(mid) == "お世話になっております。承知しました。"
    assert mt.pending() == []  # judged once


def test_corrections_become_feedback_and_rules(ws):
    a, b = put("a", "見積の件"), put("b", "お知らせ")
    mt.triage(ask=answer(True))
    mt.set_judgement(a, "skipped")                       # AI said reply, owner says no
    mt.save_draft(b, "了解です")                          # owner rewrote the AI draft -> edit event
    evs = [json.loads(x) for x in (ws / "feedback.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["type"] for e in evs] == ["no_reply", "edit"]
    assert "返信不要にした" in mt._describe(evs[0])
    c = put("c", "再見積")
    mt.triage(ask=answer(True))
    mt.save_draft(c, "直した返信")
    assert json.loads((ws / "feedback.jsonl").read_text(encoding="utf-8").splitlines()[-1])["after"] == "直した返信"
    seen = []
    assert mt.learn(force=True, ask=lambda p, s: seen.append(p) or "- 見積の件は返信不要")
    assert mt.learned_rules() == "- 見積の件は返信不要" and "AI の案" in seen[0]
    assert "見積の件は返信不要" in mt._prompt({"subject": "x"}, "body")  # rules go into the next judgement


def test_alert_kinds_counts_and_memos(ws, monkeypatch):
    monkeypatch.setattr(goyoukiki.threading, "Thread", lambda target, **k: SimpleNamespace(start=target))
    kind = om.alert_kind("[ALERT] Job 1830 failed on db01")
    ids = [put(str(i), f"[ALERT] Job {1800 + i} failed on db01", folder="受信トレイ/監視", status="monitor", kind=kind,
               date=f"2026-12-07T10:{i:02d}:00+09:00") for i in range(6)]
    asked = []
    mt.triage(ask=lambda p, s: asked.append(s) or json.dumps({"summary": "夜間ジョブの失敗"}))
    assert len(asked) == 1  # one summary per kind, not per mail
    b = mt.monitor_board(datetime(2026, 12, 7, 11, 0, tzinfo=ZoneInfo("Asia/Tokyo")))
    k = b["kinds"][0]
    assert (k["kind"], k["recent"], k["burst"], k["summary"]) == (kind, 6, True, "夜間ジョブの失敗")
    d = mt.save_memo(ids[0], "DB のディスク逼迫が原因。再実行で解消")
    assert d["same_kind"]["memos"][0]["text"].startswith("DB のディスク逼迫")
    assert "DB のディスク逼迫" in goyoukiki.shared_block()  # shared with every agent at once


def test_goyoukiki_digest_shares_files_devreq_and_rule(ws, monkeypatch):
    added, rules = [], []
    import nakama.devreq as devreq
    monkeypatch.setattr(devreq, "add", lambda text, note="": added.append(text) or {"id": "q999"})
    out = goyoukiki.digest("このアラートは無視でいい。一覧で色を変えてほしい", "メール M-0001", ask=lambda p: json.dumps(
        {"share": "夜間ジョブのアラートは対応不要", "devreq": "監視メールの一覧で色分け", "mail_rule": "夜間ジョブは返信不要"},
        ensure_ascii=False), on_rule=rules.append)
    assert out["devreq_id"] == "q999" and added == ["監視メールの一覧で色分け"] and rules == ["夜間ジョブは返信不要"]
    assert "夜間ジョブのアラートは対応不要" in goyoukiki.shared_block()


def test_every_agent_prompt_gets_shared_memos(ws):
    from nakama.prompt import build_user_prompt
    goyoukiki._append_shared("- 2026-12-07 [メール] 夜間ジョブは対応不要")
    spec = SimpleNamespace(name="henji", connectors=[], writes=[], helpers=[])
    fleet = SimpleNamespace(owner={}, connectors={}, timezone="Asia/Tokyo", ticketing={})
    text = build_user_prompt(spec, fleet, datetime(2026, 12, 7, 9, tzinfo=ZoneInfo("Asia/Tokyo")), [])
    assert "オーナーからの共有メモ" in text and "夜間ジョブは対応不要" in text


def test_alert_body_splits_a_kind_into_patterns(ws):
    kind = om.alert_kind("[ALERT][ERROR][ap01] app log on ap01")
    order = "[検知内容]\napp console:\n2026-12-07 10:0{i},1 [ERROR] (task-{i}) OrderLogic - order {i} timeout.\n# 過去検知内容"
    login = "[検知内容]\napp console:\n2026-12-07 10:0{i},1 [ERROR] (task-{i}) LoginLogic - auth failed.\n# 過去検知内容"
    ids = [put(str(i), "[ALERT][ERROR][ap01] app log on ap01", folder="監視", status="monitor", kind=kind,
               date=f"2026-12-07T10:{i:02d}:00+09:00", body=b.format(i=i)) for i, b in enumerate([order] * 3 + [login] * 2)]
    mt.triage(ask=lambda p, s: json.dumps({"summary": "アプリのエラー"}))
    k = mt.monitor_board(datetime(2026, 12, 7, 11, 0, tzinfo=ZoneInfo("Asia/Tokyo")))["kinds"][0]
    assert [(v["text"], v["recent"]) for v in k["variants"]] == [
        ("[ERROR] (task-#) OrderLogic - order # timeout.", 3), ("[ERROR] (task-#) LoginLogic - auth failed.", 2)]
    d = mt.detail(ids[4])
    assert (d["same_kind"]["variant_total"], d["same_kind"]["total"]) == (2, 5)


def test_old_occurrences_get_their_pattern_once(ws):
    kind = om.alert_kind("Job failed")
    mid = put("x", "Job failed", folder="監視", status="alert", kind=kind,
              body="caused by: System.LimitException: too many rows: 50001")
    (ws / "kinds.json").write_text(json.dumps({kind: {"summary": "s", "folder": "監視", "memos": [],
                                                      "seen": [["2026-12-07T10:00:00+09:00", mid]]}}), encoding="utf-8")
    mt.index_monitor(ask=lambda p, s: "{}")
    assert mt._kinds()[kind]["seen"][0][2] == "System.LimitException: too many rows: #"
