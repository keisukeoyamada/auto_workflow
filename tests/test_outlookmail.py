"""Outlook import: a fake Outlook (COM shape) -> inbox files; read only, no duplicates, sender filter, hold by default."""
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from nakama.work import outlookmail as om

TZ = ZoneInfo("Asia/Tokyo")


class Items(list):
    def Sort(self, key, desc):  # noqa: N802 - COM name
        self.sort(key=lambda m: m.ReceivedTime, reverse=desc)


def mail(eid, subject, sender, hour, cls=43, kind="SMTP"):
    # pywin32 gives local wall-clock time tagged UTC
    return SimpleNamespace(Class=cls, EntryID=eid, ConversationID="conv" + eid, SenderEmailType=kind,
                           SenderEmailAddress=sender, SenderName="名前 " + eid, To="me", CC="", Subject=subject,
                           Body="本文\r\n2 行目", ReceivedTime=datetime(2026, 12, 7, hour, 0, tzinfo=timezone.utc))


class Folders(list):
    def Item(self, name):  # noqa: N802 - COM name
        for f in self:
            if f.Name == name:
                return f
        raise KeyError(name)


def fake_app(mails):
    inbox = SimpleNamespace(Name="受信トレイ", Items=Items(mails), Folders=Folders(), DefaultItemType=0, EntryID="in")
    inbox.Folders.append(SimpleNamespace(Name="案件", Items=Items([mail("x9", "案件のメール", "c@client.example", 11)]),
                                         Folders=Folders(), DefaultItemType=0, EntryID="sub"))
    sent = SimpleNamespace(Name="送信済みアイテム", Items=Items([mail("s1", "送ったメール", "me@example.com", 11)]),
                           Folders=Folders(), DefaultItemType=0, EntryID="sent")
    alerts = SimpleNamespace(Name="ALERTS@example.com", Items=Items([mail("al", "[ALERT] Job 1 failed", "mon@example.com", 8)]),
                             Folders=Folders(), DefaultItemType=0, EntryID="al")
    cal = SimpleNamespace(Name="予定表", Items=Items([]), Folders=Folders(), DefaultItemType=1, EntryID="cal")
    inbox.Parent = SimpleNamespace(Folders=Folders([inbox, sent, alerts, cal]))
    ns = SimpleNamespace(GetDefaultFolder=lambda n: {6: inbox, 5: sent}.get(n) or (_ for _ in ()).throw(KeyError(n)))
    return SimpleNamespace(GetNamespace=lambda name: ns)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr(om, "INBOX", tmp_path / "inbox")
    monkeypatch.setattr(om, "SEEN", tmp_path / "seen.json")
    monkeypatch.setattr(om, "STATUS", tmp_path / "status.json")
    cfg = {"enabled": True}
    monkeypatch.setattr(om, "load_fleet", lambda: SimpleNamespace(outlook=cfg, timezone="Asia/Tokyo"))
    return tmp_path, cfg


NOW = datetime(2026, 12, 7, 12, 0, tzinfo=TZ)


def test_imports_new_mails_once_for_triage(ws):
    tmp, _ = ws
    app = fake_app([mail("a", "見積の件", "a@example.com", 9), mail("b", "会議招集", "b@example.com", 10, cls=53),
                    mail("c", "Re: 見積の件", "a@example.com", 10)])
    r = om.fetch(app, NOW)
    # every mail folder of the mailbox ("*": rule folders next to the inbox too, not sent / calendar), oldest first,
    # meeting item skipped
    assert [x["subject"] for x in r["added"]] == ["[ALERT] Job 1 failed", "見積の件", "Re: 見積の件", "案件のメール"]
    text = (tmp / "inbox" / "M-0002.md").read_text(encoding="utf-8")  # M-0001 = the 08:00 alert
    assert "status: triage" in text and 'subject: "見積の件"' in text and "source: outlook" in text
    assert "date: 2026-12-07T09:00:00+09:00" in text and text.rstrip().endswith("本文\n2 行目")
    assert om.fetch(app, NOW)["added"] == []  # second run: nothing twice


def test_sender_filter_days_and_auto_reply(ws):
    tmp, cfg = ws
    cfg.update(senders=["@example.com"], days=1, triage=False, folders=[""])
    app = fake_app([mail("a", "社内", "a@example.com", 9), mail("z", "外部", "z@other.example", 10),
                    SimpleNamespace(**{**vars(mail("old", "古い", "a@example.com", 9)),
                                       "ReceivedTime": datetime(2026, 12, 1, 9, tzinfo=timezone.utc)})])
    r = om.fetch(app, NOW)
    assert [x["subject"] for x in r["added"]] == ["社内"] and r["skipped"] == 1
    assert "status: hold" in (tmp / "inbox" / "M-0001.md").read_text(encoding="utf-8")  # triage off: never to Claude


def test_monitor_folder_gets_kind(ws):
    tmp, cfg = ws
    cfg["monitor_folders"] = ["ALERTS@example.com"]
    r = om.fetch(fake_app([]), NOW)
    text = (tmp / "inbox" / f"{r['added'][0]['id']}.md").read_text(encoding="utf-8")
    assert "status: monitor" in text and 'kind: "[ALERT] Job # failed"' in text
    assert "status: triage" in (tmp / "inbox" / f"{r['added'][1]['id']}.md").read_text(encoding="utf-8")


def test_subfolder_and_missing_folder(ws):
    tmp, cfg = ws
    cfg["folders"] = ["受信トレイ/案件"]
    assert [x["subject"] for x in om.fetch(fake_app([]), NOW)["added"]] == ["案件のメール"]
    cfg["folders"] = ["ない"]
    assert "見つかりません" in om.fetch(fake_app([]), NOW)["error"]


def test_sender_allowed():
    assert om.sender_allowed("A@Example.com", [])
    assert om.sender_allowed("A@Example.com", ["@example.com"])
    assert not om.sender_allowed("a@example.com.evil", ["@example.com"])
    assert om.sender_allowed("a@x.jp", ["a@x.jp"]) and not om.sender_allowed("b@x.jp", ["a@x.jp"])


def test_alert_kind_groups_the_same_alert():
    k = om.alert_kind
    assert k("[External] Developer script exception : 'Batch_A' for job id '707fR00001DQgIL'") ==         k("[External] Fwd: Developer script exception : 'Batch_A' for job id '707fR00001DWxrl'")
    assert k("[External] Re: [ERROR][win01]Data Purge Error") == "[ERROR][win#]Data Purge Error"  # severity / host stay
    assert k("[SFDC-IF][RECOVERY][batch01]Disk I/O") != k("[SFDC-IF:ALERT][WARN][batch01]Disk I/O")


def test_alert_variant_reads_the_error_from_the_body():
    v = om.alert_variant
    assert v("CAUTION: External email.\nFailed for job id '707fR00001C4sNh'\n"
             "caused by: System.LimitException: Too many query rows: 50001\nClass.A.b: line 570") == \
        "System.LimitException: Too many query rows: #"
    assert v('{"version":"0","id":"f7fe-01","detail-type":"AWS API Call via CloudTrail","source":"aws.events",'
             '"detail":{"eventName":"PutTargets"}}') == "AWS API Call via CloudTrail / aws.events / PutTargets"
    # a forwarded tool message beats the operator's one-line summary above it
    assert v("【障害内容】連携にエラーが発生しています。\n---- Forwarded ----\n[検知内容]\nconsole:\n"
             "2026-11-24 09:15:35 [ERROR] Logic - E001 send error.") == "[ERROR] Logic - E# send error."
    assert v("[検知内容]\nCPU time:\n16.93 %\n# 過去検知内容") == ""  # only numbers: nothing more than the subject
