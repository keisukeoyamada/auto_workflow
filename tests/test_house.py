"""家の計画 (Family): read-only papers folder (no way out of it), ToDo / notes, and who may use the API (offline)."""
import http.client
import json
import re
import threading
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from nakama import ui
from nakama.family import house, kaji


@pytest.fixture()
def docs(tmp_path, monkeypatch):
    """A papers folder with a sub-folder, junk Synology/macOS files, a hidden file and a symlink out of it."""
    base = tmp_path / "docs"
    (base / "01_契約").mkdir(parents=True)
    (base / "01_契約" / "売買契約書.pdf").write_bytes(b"%PDF-1.4 test")
    (base / "間取り.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (base / "見積.xlsx").write_bytes(b"PK\x03\x04")
    (base / "@eaDir").mkdir()
    (base / "@eaDir" / "x.pdf").write_bytes(b"x")
    (base / ".DS_Store").write_bytes(b"x")
    (base / ".secret.pdf").write_bytes(b"x")
    outside = tmp_path / "outside.txt"
    outside.write_text("not yours")
    (base / "link.txt").symlink_to(outside)
    cfg = {"enabled": True, "docs_dir": str(base)}
    monkeypatch.setattr(house, "load_fleet", lambda: SimpleNamespace(house=cfg))
    monkeypatch.setattr(kaji, "load_fleet", lambda: SimpleNamespace(kaji={"members": [{"label": "けい"}, {"label": "ゆか"}]}))
    monkeypatch.setattr(house, "DIR", tmp_path / "ws")
    monkeypatch.setattr(house, "BOARD", tmp_path / "ws" / "board.json")
    monkeypatch.setattr(house, "HISTORY", tmp_path / "ws" / "history.jsonl")
    return base


OWNER = {"name": "けい", "role": "owner"}
GUEST = {"name": "ゆか", "role": "guest"}


def test_lists_papers_and_skips_junk(docs):
    files, err = house.list_docs()
    assert err == ""
    # folders first, then files by name (code point order: 見 U+898B before 間 U+9593)
    assert [f["path"] for f in files] == ["01_契約/売買契約書.pdf", "見積.xlsx", "間取り.png"]
    assert [f["kind"] for f in files] == ["pdf", "other", "image"]


def test_missing_folder_is_reported_not_raised(docs, monkeypatch):
    monkeypatch.setattr(house, "load_fleet", lambda: SimpleNamespace(house={"enabled": True, "docs_dir": str(docs / "nope")}))
    files, err = house.list_docs()
    assert files == [] and "見つかりません" in err


@pytest.mark.parametrize("rel", ["../outside.txt", "/etc/passwd", "link.txt", ".secret.pdf", "01_契約/../../outside.txt",
                                 "nope.pdf", "", "01_契約", "a\\b"])
def test_no_way_out_of_the_folder(docs, rel):
    with pytest.raises(FileNotFoundError):
        house.doc_bytes(rel)


def test_papers_inline_or_download(docs):
    raw, mime, name, inline = house.doc_bytes("01_契約/売買契約書.pdf")
    assert (raw[:5], mime, name, inline) == (b"%PDF-", "application/pdf", "売買契約書.pdf", True)
    assert house.doc_bytes("見積.xlsx")[3] is False


def test_todo_lifecycle_and_audit(docs):
    v = house.save_todo({"title": "本審査の書類を出す", "due": "2027-01-15", "owner": "K", "docs": ["01_契約/売買契約書.pdf"],
                         "by": "spoofed"}, OWNER)
    t = v["todos"][0]
    assert t["by"] == "けい" and t["owner"] == "K" and t["docs"] == ["01_契約/売買契約書.pdf"]
    v = house.save_todo({**t, "status": "done"}, GUEST)
    t2 = v["todos"][0]
    assert t2["status"] == "done" and t2["done_at"] and t2["updated_by"] == "ゆか" and t2["by"] == "けい"
    v = house.save_todo({**t2, "status": "todo"}, GUEST)
    assert "done_at" not in v["todos"][0]
    v = house.delete_todo(t["id"], OWNER)
    assert v["todos"] == []
    assert [h["action"] for h in v["history"]] == ["ToDo を削除", "ToDo を更新", "ToDo を更新", "ToDo を追加"]


@pytest.mark.parametrize("body", [{"title": ""}, {"title": "x", "due": "2027-02-30"}, {"title": "x", "due": "1/15"},
                                  {"title": "x", "owner": "Z"}, {"title": "x", "status": "later"}, {"title": "x" * 201}])
def test_todo_validation(docs, body):
    with pytest.raises(ValueError):
        house.save_todo(body, OWNER)


def test_open_todos_sorted_by_due_then_done(docs):
    house.save_todo({"title": "c", "due": ""}, OWNER)
    house.save_todo({"title": "b", "due": "2027-03-01"}, OWNER)
    house.save_todo({"title": "a", "due": "2027-01-01"}, OWNER)
    house.save_todo({"title": "d", "status": "done"}, OWNER)
    assert [t["title"] for t in house.view()["todos"]] == ["a", "b", "c", "d"]


def test_notes(docs):
    v = house.add_note("ローンは変動で比較する", "", OWNER)
    v = house.add_note("第3条の引渡し日を確認", "01_契約/売買契約書.pdf", GUEST)
    assert [(n["by"], n["doc"]) for n in v["notes"]] == [("ゆか", "01_契約/売買契約書.pdf"), ("けい", "")]
    v = house.delete_note(v["notes"][0]["id"], OWNER)
    assert len(v["notes"]) == 1
    with pytest.raises(ValueError):
        house.add_note("  ", "", OWNER)


def test_disabled(docs, monkeypatch):
    monkeypatch.setattr(house, "load_fleet", lambda: SimpleNamespace(house={}))
    assert house.view() == {"enabled": False}
    with pytest.raises(PermissionError):
        house.save_todo({"title": "x"}, OWNER)
    with pytest.raises(PermissionError):
        house.doc_bytes("見積.xlsx")


def test_unreadable_board_is_never_overwritten(docs):
    house.DIR.mkdir(parents=True)
    house.BOARD.write_text("{broken")
    with pytest.raises(RuntimeError):
        house.save_todo({"title": "x"}, OWNER)
    assert house.BOARD.read_text() == "{broken"


# ---------- HTTP: both logins may use it when the guest has the tab; nobody gets out of the folder ----------

@pytest.fixture()
def server(monkeypatch, docs):
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_PASSWORD", "guest-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_TABS", "kaji,house")
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _session(srv, pw):
    def call(method, p, headers=None, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        conn.request(method, p, body=data, headers={"Host": "localhost", **(headers or {})})
        return conn.getresponse()

    res = call("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"}, f"username=x&password={pw}".encode())
    cookie = res.getheader("Set-Cookie").split(";", 1)[0]
    res.read()
    token = re.search(r'const TOKEN = "([^"]+)"', call("GET", "/", {"Cookie": cookie}).read().decode()).group(1)
    auth = {"Cookie": cookie, "X-Nakama-Token": token}

    def get(path):
        return call("GET", path, auth)

    def post(path, body):
        return call("POST", path, {**auth, "Content-Type": "application/json"}, json.dumps(body).encode())
    return get, post


def test_guest_with_the_tab_reads_and_edits(server):
    get, post = _session(server, "guest-pw")
    assert get("/api/house").status == 200
    res = post("/api/house/todo", {"title": "内覧会の日程を決める"})
    assert res.status == 200 and json.loads(res.read())["todos"][0]["title"] == "内覧会の日程を決める"
    res = get("/api/house/file?path=" + quote("01_契約/売買契約書.pdf"))
    assert res.status == 200 and res.getheader("Content-Type").startswith("application/pdf")
    assert res.getheader("Content-Disposition").startswith("inline")
    res.read()
    assert get("/api/house/file?path=" + quote("見積.xlsx")).getheader("Content-Disposition").startswith("attachment")
    for bad in ("../outside.txt", "link.txt", "/etc/passwd"):
        assert get("/api/house/file?path=" + quote(bad)).status == 404, bad


def test_guest_without_the_tab_is_refused(monkeypatch, docs):
    monkeypatch.setenv("NAKAMA_UI_PASSWORD", "owner-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_PASSWORD", "guest-pw")
    monkeypatch.setenv("NAKAMA_UI_GUEST_TABS", "kaji")  # read when the server starts
    srv = ui.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        get, post = _session(srv, "guest-pw")
        assert get("/api/house").status == 403
        assert post("/api/house/todo", {"title": "x"}).status == 403
        get, _ = _session(srv, "owner-pw")
        assert get("/api/house").status == 200
    finally:
        srv.shutdown()


# ---------- 🤖 書類から ToDo を整理: Claude reads only the ticked papers ----------

@pytest.fixture()
def no_cost(monkeypatch):
    import nakama.state as st
    monkeypatch.setattr(st, "record_cost", lambda *a, **k: None)


def _photo(path, size=(3000, 2000)):
    from PIL import Image
    Image.new("RGB", size, "white").save(path, "JPEG")


def test_organize_reads_only_the_ticked_papers(docs, no_cost):
    _photo(docs / "重要事項説明.jpg")
    _photo(docs / "未チェック.jpg")
    seen = {}

    def fake(files, prompt):
        seen["files"], seen["prompt"] = files, prompt
        return json.dumps({"summary": "手付金の振込が先", "todos": [
            {"title": "手付金を振り込む", "due": "2026-12-20", "owner": "both", "docs": ["重要事項説明.jpg", "勝手な.pdf"], "memo": "p.3"},
            {"title": "期日が変", "due": "12/20", "owner": "誰か"}, {"title": ""}]}), 0.05

    r = house.organize(["重要事項説明.jpg", "01_契約/売買契約書.pdf", "見積.xlsx"], GUEST, ask=fake)
    assert r["read"] == ["重要事項説明.jpg", "01_契約/売買契約書.pdf"]
    assert [s["path"] for s in r["skipped"]] == ["見積.xlsx"]
    assert "未チェック" not in seen["prompt"] and len(seen["files"]) == 2
    from PIL import Image
    from io import BytesIO
    raw, mt = seen["files"][0]
    assert mt == "image/jpeg" and max(Image.open(BytesIO(raw)).size) == house.AI_LONG_SIDE  # shrunk before sending
    assert seen["files"][1][1] == "application/pdf"
    t1, t2 = r["todos"]
    assert t1["docs"] == ["重要事項説明.jpg"] and t1["due"] == "2026-12-20"  # a paper it was not given is dropped
    assert t2["due"] == "" and t2["owner"] == ""
    assert house.view()["todos"] == []  # nothing saved until they pick


def test_organize_refuses_paths_outside_and_empty_picks(docs, no_cost):
    with pytest.raises(ValueError):
        house.organize([], OWNER, ask=lambda f, p: ("{}", 0))
    with pytest.raises(FileNotFoundError):
        house.organize(["../outside.txt"], OWNER, ask=lambda f, p: ("{}", 0))
    with pytest.raises(ValueError):
        house.organize(["見積.xlsx"], OWNER, ask=lambda f, p: ("{}", 0))  # nothing readable
    with pytest.raises(ValueError):
        house.organize([f"x{i}.pdf" for i in range(house.AI_MAX_FILES + 1)], OWNER)


def test_add_picked_todos_in_one_save(docs):
    v = house.add_todos([{"title": "手付金を振り込む", "due": "2026-12-20", "owner": "both", "docs": ["01_契約/売買契約書.pdf"]},
                         {"title": "ローン特約の期限を確認"}], GUEST)
    assert [t["title"] for t in v["todos"]] == ["手付金を振り込む", "ローン特約の期限を確認"]
    assert all(t["from_ai"] and t["by"] == "ゆか" for t in v["todos"])
    assert "2 件追加" in v["history"][0]["action"]
    with pytest.raises(ValueError):
        house.add_todos([{"title": ""}], GUEST)
