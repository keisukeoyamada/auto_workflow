"""A private GitHub repository: every read of GitHub carries a token when one is configured, none otherwise."""
import base64
import subprocess
from pathlib import Path

from nakama import devbox, devimpl

ROOT = Path(__file__).resolve().parents[1]


def test_pr_check_sends_the_read_token_only_when_set(monkeypatch):
    monkeypatch.delenv("GITHUB_READ_TOKEN", raising=False)
    assert "Authorization" not in devimpl.github_headers()
    monkeypatch.setenv("GITHUB_READ_TOKEN", " tok123 ")
    assert devimpl.github_headers()["Authorization"] == "Bearer tok123"


def test_devbox_clones_and_fetches_with_the_token(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(devbox, "git", lambda *a, cwd=None, env=None, **k: calls.append((a[0], env)) or "")
    monkeypatch.setattr(devbox, "WORK", tmp_path)
    devbox.prepare("o/r", "b", tmp_path / "repo", token="tok")
    auth = {a: e for a, e in calls if a in ("clone", "fetch")}
    expect = base64.b64encode(b"x-access-token:tok").decode()
    assert set(auth) == {"clone", "fetch"} and all(expect in e["GIT_CONFIG_VALUE_0"] for e in auth.values())
    calls.clear()
    devbox.prepare("o/r", "b", tmp_path / "repo2")  # no token (public repo): plain clone as before
    assert all(env is None for _, env in calls)


def test_credential_helper_answers_github_only(tmp_path):
    (tmp_path / "scripts").mkdir()
    helper = tmp_path / "scripts" / "git-credential-env.sh"
    helper.write_bytes((ROOT / "scripts" / "git-credential-env.sh").read_bytes())  # bytes: no CRLF on Windows
    (tmp_path / ".env").write_bytes(b'A=1\nGITHUB_READ_TOKEN="tok123"\n')
    ask = lambda op, host: subprocess.run(["sh", helper.as_posix(), op], input=f"protocol=https\nhost={host}\n\n".encode(),  # noqa: E731
                                           capture_output=True).stdout.decode()  # bytes: Windows text mode would send CRLF
    assert ask("get", "github.com") == "username=x-access-token\npassword=tok123\n"
    assert ask("get", "example.com") == "" and ask("store", "github.com") == ""
    (tmp_path / ".env").write_bytes(b"A=1\n")
    assert ask("get", "github.com") == ""


def test_the_helper_is_off_limits_to_devbox():
    assert devbox.check_paths(["scripts/git-credential-env.sh"])[0] == ["scripts/git-credential-env.sh"]
