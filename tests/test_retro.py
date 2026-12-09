"""Nokori's 1 日の振り返り: the material Nakama hands over, and the scheduler passing it."""
from datetime import datetime
from types import SimpleNamespace

from nakama import scheduler, ui


def test_retro_material_has_today_only(monkeypatch, tmp_path):
    today = datetime.now().date().isoformat()
    monkeypatch.setattr(ui, "load_fleet", lambda: SimpleNamespace(timezone="Asia/Tokyo"))
    monkeypatch.setattr(ui, "completed_index", lambda: {"rows": [{"title": "資料を送る", "when": today + "T10:00", "where": "ノート"},
                                                                   {"title": "昨日の件", "when": "2000-01-01", "where": "ノート"}]})
    monkeypatch.setattr(ui.spaces, "has", lambda s: False)
    monkeypatch.setattr(ui, "assist_prompt", lambda kind, body: {"prompt": "- 未完了: 見積の確認"})
    monkeypatch.setattr(ui, "MEMOS_DIR", tmp_path)
    (tmp_path / (today.replace("-", "") + "-090000.md")).write_text("x", encoding="utf-8")
    text = ui.retro_material()
    assert "資料を送る" in text and "昨日の件" not in text and "見積の確認" in text
    assert today.replace("-", "") + "-090000.md" in text and f"retro-{today}.md" in text


def test_nokori_gets_the_material(monkeypatch):
    got = {}
    monkeypatch.setattr(scheduler.loadguard, "low_memory", lambda: None)
    monkeypatch.setattr(ui, "retro_material", lambda: "材料")
    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "spawn_agent", lambda name, extra_args=None: got.update(name=name, extra=extra_args)
                        or SimpleNamespace(wait=lambda timeout=None: 0))
    scheduler._job("nokori")
    assert got == {"name": "nokori", "extra": ["--extra", "材料"]}
