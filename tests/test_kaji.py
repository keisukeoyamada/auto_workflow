"""Offline tests for the chore whiteboard tab (no network, no Claude)."""
import base64
import json
import threading
from types import SimpleNamespace

import pytest

from nakama import kaji, ui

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
    assert v["agg"]["minutes"] == {"K": 280, "Y": 548} and v["agg"]["minutes_source"] == "done"
    ov = kaji.overview()
    assert [m["label"] for m in ov["config"]["members"]] == ["圭佑", "侑花"]
    assert ov["weeks"][0]["week"] == "2026-09-21" and ov["total"]["minutes"] == {"K": 280, "Y": 548}


def test_done_magnets_win_over_cell_minutes(cfg):
    w = {"entries": [{"day": "M", "task": "a", "person": "K", "minutes": 30}], "done_magnets": {"K": [5, 10], "Y": []}}
    assert kaji.aggregate(w)["minutes"] == {"K": 15, "Y": 0}
    w["done_magnets"] = {"K": [], "Y": []}
    assert kaji.aggregate(w)["minutes"] == {"K": 30}


def test_new_week_copies_latest_chores_and_must_be_a_monday(cfg):
    _put(OLD_WEEK)
    v = kaji.new_week("2026-09-28")
    assert v["tasks"] == ["料理", "トイレそうじ"] and v["entries"] == [] and v["week_end"] == "2026-10-04"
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
    assert saved["entries"] == [{"day": "T2", "task": "買い物", "person": "K,Y", "minutes": 20}]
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
             '"entries": [{"day": "W", "task": "料理", "person": "Y"}, {"day": "S", "task": "買い物", "person": "K", "minutes": 30}], '
             '"done_magnets": {"K": [10, 20], "Y": [60]}, "unfinished": [], "notes": "18 か 20 か不明"}\n```')
    seen = {}

    async def fake(image, media, prompt):
        seen.update(image=image, media=media, prompt=prompt)
        return reply, 0.05

    assert kaji.run_read("2026-09-21", fake) == {"entries": 2, "cost_usd": 0.05}
    assert seen["image"] == JPEG and seen["media"] == "image/jpeg" and "2026-09-21" in seen["prompt"]
    v = kaji.week_view("2026-09-21")
    assert v["agg"]["minutes"] == {"K": 30, "Y": 60} and "minutes_total" not in v
    assert v["previous"]["minutes_total"] == {"K": 280, "Y": 548} and v["reading"]["entries"] == 2
    back = kaji.undo_read("2026-09-21")
    assert back["entries"] == OLD_WEEK["entries"] and back["minutes_total"] == {"K": 280, "Y": 548} and "previous" not in back


def test_a_bad_reply_is_reported_and_the_board_kept(cfg):
    _put(OLD_WEEK)
    kaji.save_photo("2026-09-21", base64.b64encode(JPEG).decode())

    async def fake(image, media, prompt):
        return "読めませんでした", 0.01

    assert "JSON" in kaji.run_read("2026-09-21", fake)["error"]
    v = kaji.week_view("2026-09-21")
    assert v["entries"] == OLD_WEEK["entries"] and "JSON" in v["reading"]["error"]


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
