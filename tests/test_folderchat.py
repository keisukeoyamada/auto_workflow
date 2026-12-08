"""Claude Code in a work folder from the WBS page: sessions read from Claude Code's own logs, the shared 作業メモ.md,
writes only inside the folder."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from nakama.work import folderchat as fc


@pytest.fixture
def work(tmp_path, monkeypatch):
    folder = tmp_path / "20261208_コスト削減"
    folder.mkdir()
    (folder / "CLAUDE.md").write_text("# この作業フォルダについて\n", encoding="utf-8")
    projects = tmp_path / "projects"
    monkeypatch.setattr(fc, "PROJECTS", projects)
    monkeypatch.setattr(fc, "DIR", tmp_path / "state")
    monkeypatch.setattr(fc, "folder_of", lambda fid: folder)
    monkeypatch.setattr(fc, "load_fleet", lambda: SimpleNamespace(folder_chat={}))
    pdir = projects / __import__("re").sub(r"[^A-Za-z0-9]", "-", str(folder)).lower()
    pdir.mkdir(parents=True)
    log = [
        {"type": "user", "entrypoint": "claude-vscode", "timestamp": "2026-12-08T04:00:00Z",
         "message": {"content": "<ide_opened_file>README.md</ide_opened_file>コストの内訳を見て"}},
        {"type": "assistant", "entrypoint": "claude-vscode", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": str(folder / "README.md")}},
            {"type": "text", "text": "EC2 その他が 48% です"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "..."}]}},
        {"type": "user", "isMeta": True, "message": {"content": "<command-name>/clear</command-name>"}},
    ]
    (pdir / "s1.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in log), encoding="utf-8")
    return folder


def test_vscode_sessions_show_up_with_their_lines(work):
    v = fc.view("abcdef123456")
    assert [(s["sid"], s["source"], s["title"]) for s in v["sessions"]] == [("s1", "VS Code", "コストの内訳を見て")]
    assert [(m["role"], m["text"]) for m in v["messages"]] == [("user", "コストの内訳を見て"), ("tool", "Read README.md"),
                                                              ("assistant", "EC2 その他が 48% です")]
    assert v["memo"].startswith("# 作業メモ") and (work / fc.MEMO_NAME).exists()
    assert "作業メモ.md" in (work / "CLAUDE.md").read_text(encoding="utf-8")   # VS Code sessions keep the memo too
    fc.view("abcdef123456")
    assert (work / "CLAUDE.md").read_text(encoding="utf-8").count("## 作業メモ") == 1


def test_memo_and_send_state(work, monkeypatch):
    fc.save_memo("abcdef123456", "## 決まったこと\r\n- 12/10 までに棚卸し")
    assert (work / fc.MEMO_NAME).read_text(encoding="utf-8") == "## 決まったこと\n- 12/10 までに棚卸し"
    spawned = []
    import nakama.spawn as spawn
    monkeypatch.setattr(spawn, "spawn_nakama", lambda args: spawned.append(args))
    fc.send("abcdef123456", "棚卸しを始めて", sid="s1")
    assert spawned == [["folder-turn", "abcdef123456"]] and fc.view("abcdef123456")["running"]
    with pytest.raises(ValueError):
        fc.send("abcdef123456", "もう一つ")   # one turn at a time
    with pytest.raises(ValueError):
        fc.view("../../etc")


def test_writes_are_kept_inside_the_folder(work, tmp_path):
    hook = fc._guard(work)
    run = lambda name, path: asyncio.run(hook({"tool_name": name, "tool_input": {"file_path": str(path)}}, "t", None))
    assert run("Write", work / "out.md") == {}
    assert run("Edit", tmp_path / "elsewhere.md")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert run("Read", tmp_path / "elsewhere.md") == {}   # reading outside is fine
