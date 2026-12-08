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


def test_relative_paths_count_as_inside(work):
    hook = fc._guard(work)
    assert asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": "inventory_sit.sh"}}, "t", None)) == {}
    assert asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": "../x.sh"}}, "t", None))[
        "hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_command_waits_for_the_owner(work):
    from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny
    fc._write("abcdef123456", {"folder": str(work), "running": True, "started_ts": __import__("time").time()})
    ask = fc._ask_owner("abcdef123456")

    async def run(allow):
        task = asyncio.ensure_future(ask("PowerShell", {"command": "Get-ChildItem", "description": "一覧"}, None))
        for _ in range(100):
            await asyncio.sleep(0.05)
            pending = fc.view("abcdef123456")["ask"]
            if pending:
                fc.answer("abcdef123456", pending["id"], allow, "代わりに CSV で")
                break
        return await asyncio.wait_for(task, 10)
    assert isinstance(asyncio.run(run(True)), PermissionResultAllow)
    denied = asyncio.run(run(False))
    assert isinstance(denied, PermissionResultDeny) and "CSV" in denied.message
    assert fc.view("abcdef123456")["ask"] is None
    with pytest.raises(ValueError):
        fc.answer("abcdef123456", "old", True)


def test_wbs_tool_stages_edits_through_the_app(work, monkeypatch):
    from nakama.work import wbs
    data = {"sheets": [{"name": "WBS", "rows": [
        {"row": 2, "no": "1", "title": "現状把握", "parent": True},
        {"row": 3, "no": "1.1", "title": "コスト内訳", "parent": False, "owner": "KK", "start": "", "end": "", "status": "未着手",
         "actual_start": "", "actual_end": "", "note": ""}]}]}
    staged = []
    monkeypatch.setattr(wbs, "by_id", lambda fid: work / "x_WBS.xlsx")
    monkeypatch.setattr(wbs, "parse", lambda p: data)
    monkeypatch.setattr(wbs, "stage", lambda *a, **k: staged.append((a, k)) or {"pending": 1})
    server = fc._wbs_server("abcdef123456")
    rows_tool, set_tool = fc._last_wbs_tools
    listing = asyncio.run(rows_tool.handler({}))["content"][0]["text"]
    assert "1.1\tコスト内訳\t担当=KK" in listing
    out = asyncio.run(set_tool.handler({"no": "1.1", "field": "end", "value": "2026-12-10", "reason": "見積"}))
    assert staged == [(("abcdef123456", "WBS", 3, "end", "2026-12-10", "見積"), {"expected_no": "1.1"})] and "未転記" in out["content"][0]["text"]
    assert asyncio.run(set_tool.handler({"no": "9.9", "field": "end", "value": "2026-12-10"}))["is_error"]
