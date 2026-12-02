"""スライド作成の依頼: request checks, the deck allow-list (incl. decomposed names), job listing; slidemaker text fit."""
import json
import unicodedata

import pytest

from nakama import ui
from nakama.helpers import slides
from nakama.work import slidemaker


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    base = tmp_path / "meetings" / "20261204"
    base.mkdir(parents=True)
    name = unicodedata.normalize("NFD", "20261204_ご相談.pptx")  # as a synced folder may store it
    (base / name).write_bytes(b"pptx")
    monkeypatch.setattr(slides, "_roots", lambda: [(tmp_path / "meetings").resolve()])
    monkeypatch.setattr(ui, "SLIDEREQ_DIR", tmp_path / "slidereq")
    monkeypatch.setattr(ui, "_is_running", lambda name: False)
    return base


def test_deck_allow_list_and_composed_names(roots, tmp_path):
    typed = roots / unicodedata.normalize("NFC", "20261204_ご相談.pptx")
    assert slides._deck(str(typed)).exists()
    (tmp_path / "other.pptx").write_bytes(b"x")
    with pytest.raises(slides.SlidesError):
        slides._deck(str(tmp_path / "other.pptx"))  # not under a meeting folder
    assert "20261204" in slides.find_decks()


def test_start_writes_the_job_and_starts_zuhan(roots, monkeypatch):
    started = {}

    class Done:  # a finished process: later checks (_is_running) must not see a running Zuhan
        def poll(self):
            return 0

    monkeypatch.setattr(ui, "_spawned", {})  # keep the shared process table of other tests untouched
    monkeypatch.setattr(ui, "spawn_agent", lambda name, force=False, extra_args=None: started.update(name=name, extra=extra_args[-1]) or Done())
    with pytest.raises(ValueError):
        ui.slidereq_start({"text": " ", "deck": str(next(roots.iterdir()))})
    r = ui.slidereq_start({"text": "Sample schedule", "deck": str(next(roots.iterdir())), "model_slide": 10,
                           "pasted": "- task A 12/9", "sources": [], "meeting": "Weekly"})
    d = ui.SLIDEREQ_DIR / r["job"]
    req = json.loads((d / "request.json").read_text(encoding="utf-8"))
    assert req["model_slide"] == 10 and (d / "pasted.md").exists()
    assert started["name"] == "zuhan" and "Sample schedule" in started["extra"] and r["job"] in started["extra"]
    (d / "report.md").write_text("# done", encoding="utf-8")
    monkeypatch.setattr(slides, "find_decks", lambda limit=30: "")
    monkeypatch.setattr("nakama.work.wbs.discover", lambda: [])
    job = ui.slidereq_list()["jobs"][0]
    assert job["status"] == "done" and job["report"] == "# done"


def test_label_fit():
    assert slidemaker._fits("経過観察・振り返り", 83) and not slidemaker._fits("設計書更新", 21)
