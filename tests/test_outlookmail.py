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


def fake_app(mails):
    inbox = SimpleNamespace(Name="受信トレイ", Items=Items(mails), Folders={})
    inbox.Parent = SimpleNamespace(Folders={"受信トレイ": inbox})
    inbox.Folders["案件"] = SimpleNamespace(Name="案件", Items=Items([mail("x9", "案件のメール", "c@client.example", 11)]))
    ns = SimpleNamespace(GetDefaultFolder=lambda n: inbox)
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


def test_imports_new_mails_once_as_hold(ws):
    tmp, _ = ws
    app = fake_app([mail("a", "見積の件", "a@example.com", 9), mail("b", "会議招集", "b@example.com", 10, cls=53),
                    mail("c", "Re: 見積の件", "a@example.com", 10)])
    r = om.fetch(app, NOW)
    assert [x["subject"] for x in r["added"]] == ["見積の件", "Re: 見積の件"]  # oldest first, meeting item skipped
    text = (tmp / "inbox" / "M-0001.md").read_text(encoding="utf-8")
    assert "status: hold" in text and 'subject: "見積の件"' in text and "source: outlook" in text
    assert "date: 2026-12-07T09:00:00+09:00" in text and text.rstrip().endswith("本文\n2 行目")
    assert om.fetch(app, NOW)["added"] == []  # second run: nothing twice


def test_sender_filter_days_and_auto_reply(ws):
    tmp, cfg = ws
    cfg.update(senders=["@example.com"], days=1, auto_reply=True)
    app = fake_app([mail("a", "社内", "a@example.com", 9), mail("z", "外部", "z@other.example", 10),
                    SimpleNamespace(**{**vars(mail("old", "古い", "a@example.com", 9)),
                                       "ReceivedTime": datetime(2026, 12, 1, 9, tzinfo=timezone.utc)})])
    r = om.fetch(app, NOW)
    assert [x["subject"] for x in r["added"]] == ["社内"] and r["skipped"] == 1
    assert "status: new" in (tmp / "inbox" / "M-0001.md").read_text(encoding="utf-8")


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
