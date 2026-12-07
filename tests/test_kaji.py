"""Offline tests for the chore whiteboard tab (no network, no Claude)."""
import base64
import json
import threading
from types import SimpleNamespace

import pytest

from nakama import ui

from nakama.family import kaji

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100
OLD_WEEK = {  # the schema of the old 家事可視化 folder: only the per-person total of the settled magnets
    "week_start": "2026-09-21", "week_end": "2026-09-27", "tasks": ["料理", "トイレそうじ"],
    "entries": [{"day": "M", "task": "料理", "person": "Y"}, {"day": "S", "task": "トイレそうじ", "person": "K"},
                {"day": "S2", "task": "料理", "person": "K,Y"}],
    "minutes_total": {"K": 280, "Y": 548}, "unfinished": [{"task": "玄関", "note": ""}], "notes": "",
}


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(kaji, "DIR", tmp_path / "kaji")
    fleet = SimpleNamespace(kaji={"enabled": True, "members": [{"label": "圭佑"}, {"label": "侑花"}]},
                            timezone="Asia/Tokyo", limits={})
    monkeypatch.setattr(kaji, "load_fleet", lambda: fleet)
    monkeypatch.setattr("nakama.state.record_cost", lambda *a, **k: None)
    monkeypatch.setattr("nakama.state.spend_on", lambda *a, **k: {})
    return fleet


def _put(week: dict) -> None:
    (kaji.DIR / "weeks").mkdir(parents=True, exist_ok=True)
    (kaji.DIR / "weeks" / f"{week['week_start']}.json").write_text(json.dumps(week, ensure_ascii=False), encoding="utf-8")


def test_old_weeks_are_read_as_is_and_totals_add_up(cfg):
    _put(OLD_WEEK)
    v = kaji.week_view("2026-09-21")
    assert v["agg"]["counts"] == {"Y": 2, "K": 2}
    assert v["agg"]["minutes"] == {"K": 280, "Y": 548}
    ov = kaji.overview()
    assert [m["label"] for m in ov["config"]["members"]] == ["圭佑", "侑花"]
    assert ov["weeks"][0]["week"] == "2026-09-21" and ov["total"]["minutes"] == {"K": 280, "Y": 548}


def test_magnets_on_entries_and_in_done_add_up(cfg):
    # a magnet is either on an entry (done from a plan) or loose in the Done column: both count, once
    w = {"entries": [{"day": "M", "task": "a", "person": "K", "minutes": 30},
                     {"day": "M", "task": "b", "person": "K,Y", "minutes": 20}], "done_magnets": {"K": [5, 10], "Y": []}}
    assert kaji.aggregate(w)["minutes"] == {"K": 55, "Y": 10}
    # an old week with only the per-person total: used only while the Done column has no magnets
    assert kaji.aggregate({"entries": [], "done_magnets": {"K": []}, "minutes_total": {"K": 280}})["minutes"] == {"K": 280}


def test_new_week_copies_latest_chores_and_must_be_a_monday(cfg):
    _put(OLD_WEEK)
    v = kaji.new_week("2026-09-28")
    assert v["tasks"] == ["料理", "トイレそうじ"] and v["entries"] == [] and v["plans"] == [] and v["week_end"] == "2026-10-04"
    with pytest.raises(ValueError, match="月曜"):
        kaji.new_week("2026-09-29")
    with pytest.raises(ValueError):
        kaji.week_view("../../etc/passwd")


def test_save_validates_and_refuses_a_stale_base(cfg):
    v = kaji.new_week("2026-09-28")
    board = {"tasks": ["料理"], "entries": [{"day": "T2", "task": "買い物", "person": "Y,K", "minutes": "20"}],
             "done_magnets": {"K": [10, 0, 999], "Y": ["15"]}, "unfinished": ["料理"], "notes": "x"}
    saved = kaji.save_week("2026-09-28", board, v["updated"], {"name": "圭佑"})
    assert saved["tasks"] == ["料理", "買い物"]  # a cell under an unknown chore adds the row
    e = saved["entries"][0]
    assert {k: e[k] for k in ("day", "task", "person", "minutes")} == {"day": "T2", "task": "買い物", "person": "K,Y", "minutes": 20}
    assert e["by"] == "圭佑" and e["at"] and e["id"]
    assert saved["done_magnets"] == {"K": [10], "Y": [15]} and saved["unfinished"] == [{"task": "料理", "note": ""}]
    assert saved["updated_by"] == "圭佑"
    with pytest.raises(ValueError, match="ほかの人"):
        kaji.save_week("2026-09-28", board, v["updated"] + "old")
    with pytest.raises(ValueError, match="記入の形"):
        kaji.save_week("2026-09-28", {"entries": [{"day": "X", "task": "a", "person": "K"}]}, saved["updated"])


def test_magnets_replace_an_old_minutes_total(cfg):
    _put(OLD_WEEK | {"updated": "u1"})
    saved = kaji.save_week("2026-09-21", {**OLD_WEEK, "minutes_total": None, "done_magnets": {"K": [5], "Y": [6]}} |
                           {"minutes_total": {}}, "u1")
    assert "minutes_total" not in saved or not saved["minutes_total"]
    assert saved["agg"]["minutes"] == {"K": 5, "Y": 6}


def test_photo_upload_checks_the_bytes(cfg):
    v = kaji.save_photo("2026-10-05", base64.b64encode(JPEG).decode())
    assert v["photo"] and v["tasks"]  # the week is created on the first photo
    assert kaji.photo_bytes("2026-10-05") == (JPEG, "image/jpeg")
    with pytest.raises(ValueError, match="JPEG"):
        kaji.save_photo("2026-10-05", base64.b64encode(b"<svg></svg>").decode())


def test_read_photo_fills_the_board_and_can_be_undone(cfg):
    _put(OLD_WEEK | {"updated": "u1"})
    kaji.save_photo("2026-09-21", base64.b64encode(JPEG).decode())
    reply = ('```json\n{"week_label": "9/21w", "tasks": ["料理", "買い物"], '
             '"entries": [{"day": "W", "task": "料理", "person": "Y"}, {"day": "S", "task": "買い物", "person": "K"}], '
             '"plans": [{"day": "F", "task": "買い物", "person": "Y", "minutes": 30}], '
             '"done_magnets": {"K": [10, 20], "Y": [60]}, "notes": "18 か 20 か不明"}\n```')
    seen = {}

    async def fake(image, media, prompt):
        seen.update(image=image, media=media, prompt=prompt)
        return reply, 0.05

    assert kaji.run_read("2026-09-21", fake, {"name": "侑花", "role": "guest"}) == {"entries": 2, "plans": 1, "cost_usd": 0.05}
    assert seen["image"] == JPEG and seen["media"] == "image/jpeg" and "2026-09-21" in seen["prompt"]
    v = kaji.week_view("2026-09-21")
    assert v["agg"]["minutes"] == {"K": 30, "Y": 60} and "minutes_total" not in v and v["agg"]["plans_open"] == 1
    assert v["entries"][0]["by"] == "Claude（写真から・侑花）"
    assert v["history"][0]["action"] == "写真から読み取り（Claude）" and v["history"][0]["by"] == "侑花"
    assert v["previous"]["minutes_total"] == {"K": 280, "Y": 548} and v["reading"]["entries"] == 2
    back = kaji.undo_read("2026-09-21")
    assert [{k: e[k] for k in ("day", "task", "person")} for e in back["entries"]] == OLD_WEEK["entries"] and back["minutes_total"] == {"K": 280, "Y": 548} and "previous" not in back


def test_a_bad_reply_is_reported_and_the_board_kept(cfg):
    _put(OLD_WEEK)
    kaji.save_photo("2026-09-21", base64.b64encode(JPEG).decode())

    async def fake(image, media, prompt):
        return "読めませんでした", 0.01

    assert "JSON" in kaji.run_read("2026-09-21", fake)["error"]
    v = kaji.week_view("2026-09-21")
    assert len(v["entries"]) == len(OLD_WEEK["entries"]) and "JSON" in v["reading"]["error"]


KEI, YUKA = {"name": "圭佑", "role": "owner"}, {"name": "侑花", "role": "guest"}


def test_plan_then_done_is_traced_to_who_and_when(cfg):
    v = kaji.new_week("2026-11-30", KEI, carry="none")
    board = {"tasks": v["tasks"], "entries": [], "done_magnets": {}, "unfinished": [], "notes": "",
             "plans": [{"id": "p1", "day": "W", "task": "料理", "person": "Y", "minutes": 40, "by": "なりすまし"}]}
    v = kaji.save_week("2026-11-30", board, v["updated"], KEI)
    assert v["plans"][0]["by"] == "圭佑"  # stamped by the server from the login, not taken from the browser
    assert v["updated_by"] == "圭佑" and v["agg"]["plans_open"] == 1
    # done: the magnet leaves the plans and becomes an entry with the same id; the other person marks it
    board |= {"plans": [], "entries": [{"id": "p1", "day": "T2", "task": "料理", "person": "Y", "minutes": 40,
                                        "plan": {"day": "W", "person": "Y", "minutes": 40}}]}
    v = kaji.save_week("2026-11-30", board, v["updated"], YUKA)
    e = v["entries"][0]
    assert e["by"] == "侑花" and e["plan"] == {"day": "W", "person": "Y", "minutes": 40}
    assert v["agg"]["minutes"] == {"Y": 40} and (v["agg"]["plans_done"], v["agg"]["plans_open"]) == (1, 0)
    assert v["updated_by"] == "侑花"
    h = v["history"]
    assert [x["by"] for x in h] == ["侑花", "圭佑", "圭佑"] and h[-1]["action"].startswith("週を作成")
    assert h[1]["changes"] == ["🧲 計画 料理（水） 侑花 40分"]
    assert h[0]["changes"] == ["✅ 完了 料理（木） 侑花 40分"]
    # undo "done": the entry goes back to a plan
    board |= {"entries": [], "plans": [{"id": "p1", "day": "W", "task": "料理", "person": "Y", "minutes": 40}]}
    v = kaji.save_week("2026-11-30", board, v["updated"], KEI)
    assert v["history"][0]["changes"] == ["↩ 完了を取り消し 料理（木） 侑花"]
    assert v["plans"][0]["by"] == "圭佑"  # the plan is back; who put it back is the stamp


def test_saving_old_data_keeps_it_unstamped_and_logs_nothing(cfg):
    _put(OLD_WEEK | {"updated": "u1"})
    v = kaji.week_view("2026-09-21")
    assert [e["id"] for e in v["entries"]] == ["L0", "L1", "L2"]
    board = {k: v[k] for k in ("tasks", "entries", "plans", "done_magnets", "unfinished", "notes", "minutes_total") if k in v}
    v = kaji.save_week("2026-09-21", board, "u1", KEI)
    assert all("by" not in e for e in v["entries"]) and v["history"] == []


def test_new_week_carries_over_the_magnets_left_on_the_board(cfg):
    _put({"week_start": "2026-11-23", "week_end": "2026-11-29", "tasks": ["料理", "玄関"], "updated": "u",
          "plans": [{"id": "a", "day": "S", "task": "玄関", "person": "K", "minutes": 30}],
          "entries": [{"id": "b", "day": "M", "task": "料理", "person": "Y", "minutes": 40,
                       "plan": {"day": "M", "person": "Y", "minutes": 40}},
                      {"id": "c", "day": "T", "task": "料理", "person": "K"}]})
    rest = kaji.new_week("2026-11-30", YUKA)
    assert [(p["task"], p["day"], p["person"], p["minutes"], p["carried"], p["by"]) for p in rest["plans"]] == \
        [("玄関", "S", "K", 30, "2026-11-23", "侑花")]
    assert "前週の残りを持ち越し" in rest["history"][0]["action"]
    every = kaji.new_week("2026-12-07", YUKA, carry="all")  # the week before it is 11/30 (only the carried one)
    assert len(every["plans"]) == 1
    kaji.delete_week("2026-11-30", KEI)
    every = kaji.new_week("2026-11-30", KEI, carry="all")
    assert sorted((p["task"], p["day"]) for p in every["plans"]) == [("料理", "M"), ("玄関", "S")]
    assert kaji.history("2026-11-30")[1]["action"] == "週を削除（ボードと写真）"  # deleting keeps the trail
    with pytest.raises(ValueError):
        kaji.new_week("2026-12-14", KEI, carry="x")


def test_quick_plan_without_minutes_done_and_undone_keep_history(cfg):
    ACT_A, ACT_B = {"name": "利用者A", "role": "owner"}, {"name": "利用者B", "role": "guest"}
    v = kaji.new_week("2026-11-30", ACT_A, carry="none")
    board = {"tasks": ["ゴミ出し"], "entries": [], "done_magnets": {}, "unfinished": [], "notes": "",
             "plans": [{"id": "q1", "day": "M", "task": "ゴミ出し", "person": "K"}]}  # name only: no minutes
    v = kaji.save_week("2026-11-30", board, v["updated"], ACT_A)
    assert v["plans"][0]["id"] == "q1" and "minutes" not in v["plans"][0]
    board |= {"plans": [], "entries": [{"id": "q1", "day": "M", "task": "ゴミ出し", "person": "K", "plan": {"day": "M", "person": "K"}}]}
    v = kaji.save_week("2026-11-30", board, v["updated"], ACT_B)  # done in one tap: no K / Y typing, no minutes
    assert v["agg"]["plans_done"] == 1 and v["history"][0]["changes"][0].startswith("✅ 完了 ゴミ出し（月）")
    assert v["history"][0]["by"] == "利用者B"
    board |= {"entries": [], "plans": [{"id": "q1", "day": "M", "task": "ゴミ出し", "person": "K"}]}
    v = kaji.save_week("2026-11-30", board, v["updated"], ACT_B)
    assert v["history"][0]["changes"][0].startswith("↩ 完了を取り消し ゴミ出し（月）")
    with pytest.raises(ValueError):  # a stale screen never overwrites someone else's change
        kaji.save_week("2026-11-30", board, "stale", ACT_A)


def test_one_off_chore_is_counted_but_not_carried_over(cfg):
    _put({"week_start": "2026-11-23", "week_end": "2026-11-29", "tasks": ["料理"], "updated": "u", "entries": [], "plans": []})
    board = {"tasks": ["料理", "大掃除", "窓ふき"], "once": ["大掃除", "存在しない"],
             "entries": [{"id": "e1", "day": "S", "task": "大掃除", "person": "K,Y", "minutes": 35}],
             "plans": [{"id": "p1", "day": "S2", "task": "大掃除", "person": "K", "minutes": 20},
                       {"id": "p2", "day": "M", "task": "窓ふき", "person": "Y", "minutes": 10}]}
    saved = kaji.save_week("2026-11-23", board, "u", KEI)
    assert saved["once"] == ["大掃除"]  # unknown names dropped
    assert "📝 家事を追加 大掃除（今週だけ）" in saved["history"][0]["changes"]
    assert saved["agg"]["counts"] == {"K": 1, "Y": 1} and saved["agg"]["task_minutes"] == {"大掃除": {"K": 18, "Y": 17}}
    nxt = kaji.new_week("2026-11-30", KEI)
    assert nxt["tasks"] == ["料理", "窓ふき"]  # the one-off row stays in its week
    assert [p["task"] for p in nxt["plans"]] == ["窓ふき"]  # and its open magnet is not carried either


def test_suggestions_come_from_recent_weeks_and_can_be_dismissed(cfg):
    def week(ws, entries):
        end = (kaji.date.fromisoformat(ws) + kaji.timedelta(days=6)).isoformat()
        _put({"week_start": ws, "week_end": end, "tasks": ["料理", "玄関"], "entries": entries, "plans": [], "updated": "u"})
    week("2026-11-02", [{"day": "M", "task": "料理", "person": "Y", "minutes": 40}])
    week("2026-11-09", [{"day": "M", "task": "料理", "person": "Y", "minutes": 30}, {"day": "S", "task": "玄関", "person": "K"}])
    week("2026-11-16", [{"day": "M", "task": "料理", "person": "K", "minutes": 20}])
    week("2026-11-23", [{"day": "M", "task": "料理", "person": "K"}])
    week("2026-11-30", [])
    # 料理 on Monday: done all 4 weeks, 2-2 tie -> K (the most recent); K's median 20 min. 玄関: 1 of 4 weeks, not enough
    assert kaji.suggestions("2026-11-30") == [{"task": "料理", "day": "M", "person": "K", "weeks": 4, "of": 4, "minutes": 20}]
    saved = kaji.save_week("2026-11-30", {"tasks": ["料理", "玄関"], "dismissed": ["料理|M"]}, "u", KEI)
    assert saved["dismissed"] == ["料理|M"] and kaji.suggestions("2026-11-30") == []
    assert "💡 おすすめを外す 1 個" in saved["history"][0]["changes"]
    # a week already over gets no suggestions in the view
    assert kaji.week_view("2026-11-23")["suggest"] == []


def test_disabled_tab_refuses_writes(cfg):
    cfg.kaji = {}
    with pytest.raises(PermissionError):
        kaji.new_week("2026-09-28")


# ---------- through the HTTP server: the guest (family) login can use it, but not delete ----------

@pytest.fixture()
def server(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "SESSION_FILE", tmp_path / "ui-sessions.json")
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_PASSWORD", "guest-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_TABS", "credit,kaji")
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def test_guest_uses_the_board_but_cannot_delete_a_week(server):
    from tests.test_guest import _login, _req

    cookie = _login(server, "guest-pw")
    token = server.RequestHandlerClass.token
    code, text = _req(server, "POST", "/api/kaji/photo", token=token, cookie=cookie,
                      body={"week": "2026-10-05", "data": base64.b64encode(JPEG).decode()})
    assert code == 200, text
    code, text = _req(server, "GET", "/api/kaji/photo?week=2026-10-05", token=token, cookie=cookie)
    assert code == 200
    code, text = _req(server, "POST", "/api/kaji/delete", token=token, cookie=cookie, body={"week": "2026-10-05"})
    assert code == 403
    code, _ = _req(server, "GET", "/api/kaji", cookie=cookie)  # no token: refused like every API
    assert code == 403
    owner = _login(server, "owner-pw")
    code, text = _req(server, "POST", "/api/kaji/delete", token=token, cookie=owner, body={"week": "2026-10-05"})
    assert code == 200 and json.loads(text) == {"deleted": "2026-10-05"}
