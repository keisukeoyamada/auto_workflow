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
                             "LEARNED": "learned.md", "LEARN_STATE": "learned_state.json", "MONITOR": "kinds.json", "MONITOR_HIDDEN": "hidden.json", "MONITOR_TAGS": "tags.json",
                             "ACTION_ITEMS": "action_items", "ESC_DIR": "escalations"}),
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



def test_check_mail_keeps_a_draft_but_info_mail_does_not(ws):
    check = put("c", "申込の締切")
    info = put("i", "お知らせ")
    def ask(prompt, system):
        is_check = "申込の締切" in prompt
        return json.dumps({"summary": "s", "needs_reply": False, "action": "check" if is_check else "none",
                           "todo": "申し込む" if is_check else "", "draft": "受領しました。確認して申し込みます。"}, ensure_ascii=False)
    mt.triage(ask=ask)
    assert mt.read(ws / "inbox" / f"{check}.md")[0]["status"] == "check"
    assert mt.draft_text(check) == "受領しました。確認して申し込みます。"   # 要確認 mail gets a draft too (12/9)
    assert not mt.draft_path(info).exists()                                 # 読めば済む mail: no draft even if one came back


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


def test_alert_tags_hide_kinds_and_board_memos(ws, monkeypatch):
    monkeypatch.setattr(goyoukiki.threading, "Thread", lambda target, **k: SimpleNamespace(start=target))
    assert mt.kind_tags("[SYS-IF:ALERT][WARN][batch#]Disk I/O") == ["SYS-IF", "WARN", "batch#"]
    assert mt.kind_tags("【障害検知連絡】x") == ["障害検知連絡"] and mt.kind_tags("no tag") == []
    for i, subj in enumerate(["[SYS-IF:ALERT][WARN]Disk full on 1", "[SYS-IF][RECOVERY]Disk full on 1", "[OTHER:ALERT]Job failed 3"]):
        put(f"t{i}", subj, folder="受信トレイ/監視", status="monitor", kind=om.alert_kind(subj), date=f"2026-12-07T10:0{i}:00+09:00")
    mt.triage(ask=lambda p, s: json.dumps({"summary": "s"}))
    at = datetime(2026, 12, 7, 11, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
    b = mt.monitor_board(at)
    assert len(b["kinds"]) == 3 and next(t for t in b["tags"] if t["tag"] == "SYS-IF")["kinds"] == 2
    mt.set_hidden(tag="SYS-IF")
    b = mt.monitor_board(at)
    assert [k["kind"] for k in b["kinds"]] == [om.alert_kind("[OTHER:ALERT]Job failed 3")] and b["hidden"] == 2
    other = b["kinds"][0]["kind"]
    mt.set_hidden(kind=other)
    assert mt.monitor_board(at)["kinds"] == [] and mt.monitor_board(at)["hidden_kinds"] == [other]
    mt.set_hidden(tag="SYS-IF", hide=False)
    mt.set_hidden(kind=other, hide=False)
    assert len(mt.monitor_board(at)["kinds"]) == 3
    r = mt.kind_memo(other, "夜間バッチの既知事象。翌朝の再実行で解消")
    assert r["memos"][0]["text"].startswith("夜間バッチ")
    assert next(k for k in mt.monitor_board(at)["kinds"] if k["kind"] == other)["memos"][0]["text"].startswith("夜間バッチ")
    with pytest.raises(ValueError):
        mt.kind_memo("no such kind", "x")


def test_board_by_day_with_totals_and_quiet_hidden_tags(ws):
    for i, d in enumerate(("2026-12-13T09:00:00+09:00", "2026-12-15T08:00:00+09:00", "2026-12-15T22:00:00+09:00")):
        put(f"d{i}", f"[SYS-IF:ALERT] job {i}", status="monitor", folder="監視", kind="[SYS-IF:ALERT] job #", date=d)
    mt.index_monitor(ask=lambda p, s: json.dumps({"summary": "s"}))
    now = datetime(2026, 12, 15, 23, tzinfo=ZoneInfo("Asia/Tokyo"))
    r = mt.monitor_board(now=now, hours=3, unit="day")
    assert r["unit"] == "day" and r["start"].startswith("2026-12-13T00:00") and r["totals"] == [1, 0, 2]
    assert r["kinds"][0]["hours"] == [1, 0, 2]
    sm = r["slot_mails"]  # the mails behind each bar, newest first, numbered by inbox id
    assert [len(x) for x in sm] == [1, 0, 2] and sm[2][0]["at"] == "12/15 22:00" and sm[2][0]["no"].startswith("#")
    assert sm[2][0]["subject"] == "[SYS-IF:ALERT] job 2"
    mt.set_hidden(tag="OLD-IF")  # hidden, nothing in the window: still offered so it can be shown again
    tags = {t["tag"]: t for t in mt.monitor_board(now=now, hours=3, unit="day")["tags"]}
    assert tags["OLD-IF"]["hidden"] and tags["SYS-IF"]["recent"] == 3


def test_own_tags_show_on_kinds_hide_and_drive_the_purge(ws):
    put("u1", "Developer script exception from A : 'JobA'", status="monitor", folder="監視", kind="Developer script exception from A : 'JobA'")
    put("u2", "Developer script exception from A : 'JobB'", status="monitor", folder="監視", kind="Developer script exception from A : 'JobB'")
    put("u3", "[SYS-IF:ALERT] disk", status="monitor", folder="監視", kind="[SYS-IF:ALERT] disk")
    mt.index_monitor(ask=lambda p, s: json.dumps({"summary": "s"}))
    now = datetime(2026, 12, 7, 12, tzinfo=ZoneInfo("Asia/Tokyo"))
    r = mt.tag_rule("Salesforce", "developer script EXCEPTION")  # case ignored, every matching kind
    assert r["kinds"] == 2 and not r["hidden"]
    rows = {k["kind"]: k for k in mt.monitor_board(now=now)["kinds"]}
    assert rows["[SYS-IF:ALERT] disk"]["tags"] == ["SYS-IF"]
    assert rows["Developer script exception from A : 'JobA'"]["user_tags"] == [{"tag": "Salesforce", "match": "developer script EXCEPTION"}]
    assert mt.purge_alerts(0, tags=["Salesforce"], now=now)["count"] == 2

    assert mt.tag_rule(mt.NO_WATCH, "JobB")["hidden"]  # 「ウォッチしない」 hides at once
    b = mt.monitor_board(now=now)
    assert {k["kind"] for k in b["kinds"]} == {"Developer script exception from A : 'JobA'", "[SYS-IF:ALERT] disk"} and b["hidden"] == 1
    mt.tag_rule(mt.NO_WATCH, "JobB", remove=True)
    assert len(mt.monitor_board(now=now)["kinds"]) == 3  # rule gone (the tag stays hidden, but nothing carries it)


def test_purge_old_alerts_counts_then_deletes_here_and_in_outlook(ws, monkeypatch):
    monkeypatch.setattr(mt, "ALERT_TRASH", ws / "trash")
    old, new = "2026-11-01T09:00:00+09:00", "2026-12-14T09:00:00+09:00"
    a = put("e1", "[SYS-IF:ALERT] job 1 failed", status="monitor", folder="監視", kind="[SYS-IF:ALERT] job # failed", date=old)
    b = put("e2", "[SYS-IF:ALERT] job 2 failed", status="monitor", folder="監視", kind="[SYS-IF:ALERT] job # failed", date=new)
    c = put("e3", "[DB] slow", status="monitor", folder="監視", kind="[DB] slow", date=old)
    d = put("e4", "見積の件", date=old)  # not an alert: never touched
    (ws / "seen.json").write_text(json.dumps({"e1": a, "e2": b, "e3": c, "e4": d}), encoding="utf-8")
    mt.index_monitor(ask=lambda p, s: json.dumps({"summary": "ジョブ失敗"}))
    mt.kind_memo("[SYS-IF:ALERT] job # failed", "夜間バッチの既知事象")
    now = datetime(2026, 12, 15, 9, tzinfo=ZoneInfo("Asia/Tokyo"))

    p = mt.purge_alerts(30, now=now)  # dry run, no filter: the picker's counts
    assert (p["all"], p["count"], p["total"]) == (2, 2, 3)
    assert p["by_tag"] == [{"tag": "SYS-IF", "count": 1, "total": 2}, {"tag": "DB", "count": 1, "total": 1}]

    deleted = []
    item = lambda eid: SimpleNamespace(Delete=lambda: deleted.append(eid))
    def get(eid):
        if eid == "gone":
            raise RuntimeError("not found")
        return item(eid)
    app = SimpleNamespace(GetNamespace=lambda n: SimpleNamespace(GetItemFromID=get))
    r = mt.purge_alerts(30, tags=["SYS-IF"], dry_run=False, now=now, app=app)
    assert (r["deleted"], r["outlook_deleted"], r["outlook_missing"]) == (1, 1, 0) and deleted == ["e1"]
    assert not (ws / "inbox" / f"{a}.md").exists() and (ws / "trash" / f"{a}.md").exists()
    assert (ws / "inbox" / f"{b}.md").exists() and (ws / "inbox" / f"{c}.md").exists() and (ws / "inbox" / f"{d}.md").exists()
    row = mt._kinds()["[SYS-IF:ALERT] job # failed"]
    assert [o[1] for o in row["seen"]] == [b] and row["memos"] and row["summary"]  # memo and summary stay

    # alerts without a tag: picked by their kind or a word in the subject; days=0 = any age
    e = put("e5", "Developer script exception from X", status="monitor", folder="監視", kind="Developer script exception from X", date=new)
    p = mt.purge_alerts(0, now=now)
    assert p["by_kind"] == [{"kind": "Developer script exception from X", "count": 1, "total": 1}] and p["untagged_total"] == 1
    assert mt.purge_alerts(30, kinds=["Developer script exception from X"], now=now)["count"] == 0  # too new
    assert mt.purge_alerts(0, kinds=["Developer script exception from X"], now=now)["count"] == 1
    assert mt.purge_alerts(0, keyword="script EXCEPTION", now=now)["count"] == 1
    assert mt.purge_alerts(0, keyword="slow", now=now)["count"] == 1 and (ws / "inbox" / f"{e}.md").exists()

    # Outlook closed: nothing is deleted on either side
    monkeypatch.setattr(om, "_app", lambda: (_ for _ in ()).throw(om.OutlookError("Outlook が起動していません")))
    with pytest.raises(ValueError, match="Outlook"):
        mt.purge_alerts(30, tags=None, dry_run=False, now=now)
    assert (ws / "inbox" / f"{c}.md").exists()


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


class FakeCategories:
    def __init__(self):
        self.names = []

    @property
    def Count(self):
        return len(self.names)

    def Item(self, i):
        return SimpleNamespace(Name=self.names[i - 1])

    def Add(self, name, color):
        self.names.append(name)


class FakeOutlook:
    """Just enough of Outlook.Application for the write-back: one namespace, items by EntryID."""
    def __init__(self, items):
        self.items, self.Categories = items, FakeCategories()

    def GetNamespace(self, _):
        return self

    def GetItemFromID(self, eid):
        return self.items[eid]


def fake_item():
    item = SimpleNamespace(UnRead=True, Categories="", saved=0)
    item.Save = lambda: setattr(item, "saved", item.saved + 1)
    return item


def test_decisions_are_written_back_to_outlook(ws, monkeypatch):
    mt.load_fleet().outlook.update(mark_read=True, reply_category="要返信")
    a, b = put("ea", "見積の件"), put("eb", "お知らせ")
    for m in (a, b):
        mt.update(mt.mail_path(m), source="outlook")
    (ws / "seen.json").write_text(json.dumps({"ea": a, "eb": b}), encoding="utf-8")
    items = {"ea": fake_item(), "eb": fake_item()}
    ol = FakeOutlook(items)
    monkeypatch.setattr(om, "_app", lambda: ol)
    mt.triage(ask=answer(True))                     # Claude: both need a reply -> red category in Outlook
    assert items["ea"].Categories == "要返信" and ol.Categories.names == ["要返信"]
    assert items["ea"].UnRead                       # judging alone does not mark it read
    mt.set_judgement(a, "skipped")                  # 返信不要 -> read, category off
    assert (items["ea"].UnRead, items["ea"].Categories) == (False, "")
    mt.set_judgement(b, "done")                     # 返信した -> read too
    assert items["eb"].UnRead is False


def test_write_back_is_off_by_default_and_never_breaks_the_app(ws, monkeypatch):
    a = put("ea", "見積の件")
    mt.update(mt.mail_path(a), source="outlook")
    monkeypatch.setattr(om, "_app", lambda: (_ for _ in ()).throw(om.OutlookError("closed")))
    mt.triage(ask=answer(True))
    assert mt.set_judgement(a, "skipped")["meta"]["status"] == "skipped"   # off: Outlook never touched
    mt.load_fleet().outlook.update(mark_read=True)
    assert om.mark_in_outlook(a, read=True) is False                       # Outlook closed: no error


def test_needs_reply_and_check_are_raised_on_youtaiou(ws):
    a, b, c = put("a", "見積の件"), put("b", "申込締切のお知らせ"), put("c", "メルマガ")
    answers = {
        "見積の件": {"summary": "見積の依頼", "needs_reply": True, "priority": "high", "draft": "承知しました", "todo": "見積の可否を返事する"},
        "申込締切のお知らせ": {"summary": "研修の申込", "needs_reply": False, "action": "check", "todo": "研修に申し込むか決める",
                         "due": "2026-12-16"},
        "メルマガ": {"summary": "宣伝", "needs_reply": False, "action": "none"}}
    mt.triage(ask=lambda p, s: json.dumps(next(v for k, v in answers.items() if k in p), ensure_ascii=False))
    st = {m: mt.read(mt.mail_path(m))[0]["status"] for m in (a, b, c)}
    assert st == {a: "reply", b: "check", c: "info"}
    ra, _ = mt.read(ws / "action_items" / f"mail-{a}.md")
    rb, body_b = mt.read(ws / "action_items" / f"mail-{b}.md")
    assert (ra["status"], ra["owner_action"], rb["owner_action"], rb["remind_on"]) == ("open", "reply", "check", "2026-12-16")
    assert "研修に申し込むか決める" in body_b and "D-" in (ws / "action_items" / f"mail-{a}.md").read_text(encoding="utf-8")
    assert not (ws / "action_items" / f"mail-{c}.md").exists()
    assert mt.detail(a)["action"]["kind"] == "reply"
    mt.set_judgement(b, "read")                       # 読んだ -> hidden, 要対応 closed
    assert mt.read(mt.mail_path(b))[0]["status"] == "read"
    assert mt.read(ws / "action_items" / f"mail-{b}.md")[0]["status"] == "done"
    mt.set_judgement(c, "reply")                      # owner says it needs a reply -> raised now
    assert mt.read(ws / "action_items" / f"mail-{c}.md")[0]["owner_action"] == "reply"


def test_read_on_an_alert_keeps_it_on_the_board(ws):
    mid = put("x", "Job failed", folder="監視", status="alert", kind="Job failed")
    mt.set_judgement(mid, "read")
    meta, _ = mt.read(mt.mail_path(mid))
    assert (meta["status"], meta["read"]) == ("alert", "yes")


def test_read_folder_marks_only_that_folder(ws):
    a = put("a", "お知らせ1", folder="通知", status="info")
    b = put("b", "見積の件", folder="受信トレイ", status="reply")
    c = put("c", "Job failed", folder="監視", status="alert", kind="Job failed")
    d = put("d", "お知らせ2", folder="通知", status="skipped")
    assert mt.read_folder("通知", write_back=False)["count"] == 1          # the skipped one is already handled
    assert mt.read(mt.mail_path(a))[0]["status"] == "read" and mt.read(mt.mail_path(b))[0]["status"] == "reply"
    assert mt.read_folder("監視", write_back=False)["count"] == 1
    assert mt.read(mt.mail_path(c))[0]["read"] == "yes" and mt.read(mt.mail_path(d))[0]["status"] == "skipped"
    assert mt.read_folder("監視", write_back=False)["count"] == 0          # twice = nothing more


def test_report_notice_gets_a_draft_from_that_days_material(ws, monkeypatch):
    from nakama.work import reportassist, timesheet, overtime
    mt.load_fleet().outlook["report_assist"] = [{"match": "超過報告", "title": "超過報告"}]
    monkeypatch.setattr(reportassist, "WORKSPACE_DIR", ws)
    monkeypatch.setattr(reportassist, "load_fleet", mt.load_fleet)
    monkeypatch.setattr(reportassist, "_task_titles", lambda: {})
    monkeypatch.setattr(reportassist, "_routines_on", lambda day: ["ルーティン 週次確認: done"])
    monkeypatch.setattr(timesheet, "load", lambda: {"days": {"2026-12-07": {"working": 11.0, "schedule": 8.0, "overtime": 3.0}}})
    monkeypatch.setattr(overtime, "load", lambda: [{"date": "2026-12-07", "start": "18:00", "end": "21:00", "hours": 3.0, "reason": "移行作業"}])
    (ws / "notes").mkdir()
    (ws / "notes" / "k.jsonl").write_text(json.dumps({"ts": "2026-12-07T19:00", "title": "サーバー移行", "text": "切り替え完了"},
                                                     ensure_ascii=False) + "\n", encoding="utf-8")
    mid = put("r", "Action required: 超過報告を行ってください", date="2026-12-08T11:15:00+09:00")
    seen = {}
    def ask(p, s):
        if "勤怠の報告文" in s:
            seen["material"] = p
            return "12/7 実働 11h（超過 3h）。サーバー移行の切り替え作業のため。"
        return json.dumps({"summary": "超過報告の依頼", "needs_reply": False, "action": "check", "todo": "報告する"}, ensure_ascii=False)
    mt.triage(ask=ask)
    assert "対象日 2026-12-07" in seen["material"] and "実働 11.0h" in seen["material"] and "移行作業" in seen["material"]
    assert "切り替え完了" in seen["material"] and "週次確認" in seen["material"]
    meta, _ = mt.read(mt.mail_path(mid))
    assert (meta["status"], meta["report"], meta["report_day"]) == ("check", "超過報告", "2026-12-07")
    assert mt.draft_text(mid).startswith("12/7 実働 11h")
    assert "D-" in (ws / "action_items" / f"mail-{mid}.md").read_text(encoding="utf-8")
    assert reportassist.target_day({"date": "2026-12-08T09:00:00+09:00"}, "対象日 2026/12/04 の件") == __import__("datetime").date(2026, 12, 4)


def test_escalation_from_triage_then_owner_makes_it_a_task(ws, monkeypatch):
    from nakama import todo_note
    added = []
    monkeypatch.setattr(todo_note, "add_item", lambda text, **k: added.append(text) or {"line": 3, "raw": "□" + text, "section": "仕事"})
    monkeypatch.setattr(todo_note, "set_due", lambda line, raw, due: added.append(("due", line, due)))
    mid = put("e", "サーバ設定の変更依頼")
    esc = {"title": "設定変更を実施する", "ask": "相手から変更依頼", "why": "担当サーバ", "impact": "リリースが遅れる", "next": "手順を確認"}
    mt.triage(ask=lambda p, s: json.dumps({"summary": "依頼", "needs_reply": True, "action": "reply", "draft": "承知しました",
                                           "due": "2026-12-12", "escalate": esc}, ensure_ascii=False))
    e = mt.detail(mid)["escalation"]
    assert e["status"] == "pending" and e["by"] == "ai" and e["due"] == "2026-12-12"
    assert "【エスカレ】設定変更を実施する" in (ws / "action_items" / f"mail-{mid}-esc.md").read_text(encoding="utf-8")
    d = mt.decide_escalation(mid, "task", title="設定変更（本番）", due="2026-12-11")
    assert d["escalation"]["status"] == "task" and added[0].startswith("設定変更（本番）（メール「サーバ設定の変更依頼」から）")
    assert added[1] == ("due", 3, "2026-12-11")
    assert "status: done" in (ws / "action_items" / f"mail-{mid}-esc.md").read_text(encoding="utf-8")
    assert "エスカレ「設定変更（本番）」→ オーナーはタスクにした" in mt._describe(mt._events()[-1])   # learned
    with pytest.raises(ValueError):
        mt.decide_escalation(mid, "dismiss")                                   # decided once


def test_escalation_on_request_and_dismiss(ws):
    mid = put("f", "共有です")
    mt.triage(ask=lambda p, s: json.dumps({"summary": "共有", "needs_reply": False, "action": "none", "escalate": None}))
    assert mt.detail(mid)["escalation"] is None                                # nothing made by itself
    d = mt.escalate(mid, ask=lambda p, s: '{"title": "資料に目を通す", "ask": "共有", "why": "", "impact": "", "next": "読む", "due": "x"}')
    assert d["escalation"]["by"] == "owner" and d["escalation"]["due"] == ""   # a bad date is dropped
    assert mt.decide_escalation(mid, "dismiss")["escalation"]["status"] == "dismiss"
