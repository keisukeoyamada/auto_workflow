"""Local web dashboard: `python -m nakama ui` (or `serve --ui`). Standard library only.

Security model:
- Binds to 127.0.0.1 by default.
- Every /api call needs a per-process token embedded in the page (blocks cross-site requests).
- The Host header must be localhost or listed in NAKAMA_UI_ALLOW_HOSTS (blocks DNS rebinding).
- Optional login via NAKAMA_UI_PASSWORD (use it when exposing on a LAN, e.g. a NAS): a login page sets an
  HttpOnly session cookie (90 days); "ログアウト" drops it. Changing a password signs out its sessions.
- Optional guest login via NAKAMA_UI_GUEST_PASSWORD: a guest sees only NAKAMA_UI_GUEST_TABS (default
  "credit"); the server refuses every other API for that login, so editing the URL does not widen it.
- File access is limited to workspace/ and knowledge/; secrets (.env, config/) are never served.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import unicodedata
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, urlparse
from urllib.parse import quote as url_quote
from zoneinfo import ZoneInfo

from .config import AGENTS_DIR, KNOWLEDGE_DIR, LOGS_DIR, ROOT, SAMPLES_DIR, TEMPLATES_DIR, WORKSPACE_DIR, ConfigError, load_fleet, load_team
from . import chat, cronja, guestchat, spaces, userstore
from .todo_note import NoteError
from .vault import VaultError
from .work.wbs import WbsError
from .work.decks import DeckError
from .scripts import ScriptError
from .spawn import spawn_agent, spawn_nakama
from .state import LOCK_DIR, STALE_LOCK_SECONDS, changed_files, last_success, spend_on

log = logging.getLogger(__name__)

INDEX_HTML = Path(__file__).with_name("static") / "index.html"
GUIDE_MD = ROOT / "docs" / "GUIDE.md"
REFERENCES_DIR = ROOT / "references"   # q128: PDFs shown in the guide tab (git-ignored)
MAX_REFERENCE_BYTES = 30 * 1024 * 1024


def reference_pdfs() -> list[dict]:
    """PDFs directly under references/, newest first."""
    if not REFERENCES_DIR.is_dir():
        return []
    files = sorted(REFERENCES_DIR.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [{"name": p.name, "size": p.stat().st_size} for p in files if p.is_file()]


def _reference_path(name: str) -> Path:
    """Resolve a reference by bare file name only (no sub-paths, no traversal)."""
    if not name or name != Path(name).name or not name.lower().endswith(".pdf"):
        raise PermissionError("bad reference name")
    path = REFERENCES_DIR / name
    if not path.is_file():
        raise FileNotFoundError(name)
    if path.stat().st_size > MAX_REFERENCE_BYTES:
        raise PermissionError("reference too large")
    return path
READABLE_ROOTS = (WORKSPACE_DIR, KNOWLEDGE_DIR)
# kind -> (folder, glob)
KINDS = {
    "drafts": (WORKSPACE_DIR / "mail" / "drafts", "*.md"),
    "inbox": (WORKSPACE_DIR / "mail" / "inbox", "*.md"),
    "action_items": (WORKSPACE_DIR / "action_items", "*.md"),
    "reports": (WORKSPACE_DIR / "reports", "*.md"),
    "requests": (WORKSPACE_DIR / "requests", "*.md"),
    "assignments": (WORKSPACE_DIR / "assignments", "*.md"),
    "leads": (WORKSPACE_DIR / "crm" / "leads", "*.json"),
    "opportunities": (WORKSPACE_DIR / "crm" / "opportunities", "*.json"),
    "knowledge": (KNOWLEDGE_DIR, "*.md"),
    "attendance": (WORKSPACE_DIR / "attendance", "**/*.md"),  # mine.md + sources/ + outbox/
    "memos": (WORKSPACE_DIR / "memos", "*.md"),
}
ATTENDANCE_DIR = WORKSPACE_DIR / "attendance"
MINE_MD = ATTENDANCE_DIR / "mine.md"
MINE_HEADER = (
    "# 自分の勤怠（マスター）\n\n"
    "Kintai がここを正として Teams / Loop 用の貼り付け文を作る。手で編集しても OK。\n\n"
    "| 日付 | 種別 | 時間 | メモ |\n|---|---|---|---|\n"
)
PASTE_SOURCES = {"teams", "loop", "memo"}  # memo = one absence line routed from a dashboard memo
# Which statuses the UI may set, per folder
EDITABLE_STATUS = {
    WORKSPACE_DIR / "action_items": {"open", "waiting", "done"},
    WORKSPACE_DIR / "requests": {"open", "done"},
    WORKSPACE_DIR / "memos": {"new", "triaged", "done", "archived"},
    WORKSPACE_DIR / "mail" / "drafts": {"draft", "done", "closed"},  # 送った / 送らずクローズ / 下書きに戻す
}
DRAFT_CLOSED = {"done", "closed"}
DRAFT_TRASH = WORKSPACE_DIR / "mail" / "drafts" / "_deleted"  # out of the list's glob; kept so a mistake can be undone
MAX_LIST = 200
MAX_FILE_BYTES = 512 * 1024


def _editable(path: Path) -> set[str]:
    """Statuses the UI may set on this (resolved) file; empty if none."""
    for folder, statuses in EDITABLE_STATUS.items():
        if path.parent == folder.resolve():
            return statuses
    return set()

_spawned: dict[str, subprocess.Popen] = {}  # agent -> process started from the UI
_spawn_lock = threading.Lock()


# ---------- helpers ----------

def _front_matter(text: str) -> dict[str, str]:
    """Tiny `key: value` front matter parser (enough for list views; not full YAML)."""
    m = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
    if not m:
        return {}
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith((" ", "\t", "#")):
            key, value = line.split(":", 1)
            meta[key.strip()] = value.split(" #", 1)[0].strip().strip("\"'")
    return meta


def _title(text: str, meta: dict) -> str:
    if meta.get("subject"):
        return meta["subject"]
    body = re.sub(r"^---\r?\n.*?\r?\n---\r?\n?", "", text, count=1, flags=re.S)
    for line in body.splitlines():
        line = line.strip().lstrip("#>").strip()
        if line and not line.startswith(("<!--", "```")):
            return line[:120]
    return ""


# Parsed list items by file: re-read a file only when its mtime or size changed (受信 has ~1000 files)
_item_cache: dict[str, tuple[int, int, dict]] = {}
ALERT_STATUS = ("monitor", "alert")


def _list_kind(kind: str, samples: bool = True, alerts: bool = True) -> list[dict]:
    """`alerts=False` (受信 only): leave out monitor alerts, which are many and shown on their own board."""
    folder, pattern = KINDS[kind]
    if not folder.exists():
        return []
    files = [p for p in folder.glob(pattern) if p.name != "README.md"]  # folder docs, not data
    sample_set, tokens = _sample_paths(), _sample_tokens()
    if not samples:
        files = [p for p in files if not _is_sample(p, sample_set, tokens)]
    stats = {}
    for p in files:
        try:
            stats[p] = p.stat()
        except OSError:
            continue
    files = sorted(stats, key=lambda p: stats[p].st_mtime, reverse=True)
    items = []
    for p in files:
        if len(items) >= MAX_LIST:
            break
        st = stats[p]
        key = str(p)
        hit = _item_cache.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            item = hit[2]
        else:
            item = _parse_item(p, st, sample_set, tokens)
            if item is None:
                continue
            _item_cache[key] = (st.st_mtime_ns, st.st_size, item)
        if not alerts and item["meta"].get("status") in ALERT_STATUS:
            continue
        items.append(item)
    return items


def _parse_item(p: Path, st, sample_set, tokens) -> dict | None:
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if p.suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = {}
        keep = ("status", "owner", "priority", "stage", "category", "next_step")
        meta = {k: str(data[k]) for k in keep if data.get(k) not in (None, "")}
        title = data.get("company") or data.get("account") or p.stem
    else:
        meta = _front_matter(text)
        title = _title(text, meta)
    return {
        "path": p.relative_to(ROOT).as_posix(),
        "name": p.name,
        "mtime": st.st_mtime,
        "title": title,
        "meta": meta,
        "sample": _is_sample(p, sample_set, tokens),
    }


def _safe_path(rel: str) -> Path:
    """Resolve a repo-relative path and make sure it stays inside workspace/ or knowledge/."""
    path = (ROOT / rel).resolve()
    if not any(path.is_relative_to(root.resolve()) for root in READABLE_ROOTS):
        raise PermissionError(rel)
    return path


def _is_running(agent: str) -> bool:
    proc = _spawned.get(agent)
    if proc and proc.poll() is None:
        return True
    lock = LOCK_DIR / f"{agent}.lock"
    return lock.exists() and time.time() - lock.stat().st_mtime < STALE_LOCK_SECONDS


def _auth_label(fleet) -> str:
    has_token = bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip())
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    has_token = has_token or key.startswith("sk-ant-oat")  # mis-pasted token; runner fixes this up
    has_key = bool(key) and not key.startswith("sk-ant-oat")
    mode = fleet.auth if fleet.auth != "auto" else ("subscription" if has_token else "api_key")
    ready = has_token if mode == "subscription" else has_key
    return mode if ready else f"{mode} (未設定)"


STARTED_AT = datetime.now().astimezone().isoformat(timespec="seconds")  # = when this version went live


def build_info() -> dict:
    """Which commit is running (from the image, see Dockerfile) and since when."""
    try:
        data = json.loads((ROOT / "build-info.json").read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    repo = str(data.get("repo") or "")
    return {"commit": str(data.get("commit") or "")[:40], "commit_date": str(data.get("commit_date") or ""),
            "repo": repo if re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", repo) else "",
            "built_at": str(data.get("built_at") or ""), "started_at": STARTED_AT}


DEPLOY_OK = ("up to date", "waiting for CI", "deployed", "deploying", "started", "skipped (failed before)")


def deploy_check(now: float | None = None) -> dict:
    """When the NAS auto-deploy last looked and what it found (logs/autodeploy-check.json). problem = needs a look."""
    try:
        data = json.loads((LOGS_DIR / "autodeploy-check.json").read_text(encoding="utf-8"))
        at = float(data["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    now = now if now is not None else time.time()
    result = str(data.get("result") or "")
    stale = now - at > 15 * 60  # the task runs every 5 minutes
    return {"at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="minutes"), "result": result,
            "problem": "自動デプロイが 15 分以上動いていません" if stale
            else "" if result in DEPLOY_OK else f"自動デプロイ: {result}"}


def deploy_state(now: float | None = None) -> dict:
    """The NAS auto-deploy in progress (scripts/nas-autodeploy.sh writes logs/autodeploy-state.json)."""
    try:
        data = json.loads((LOGS_DIR / "autodeploy-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("state") != "deploying":
        return {}
    now = now if now is not None else time.time()
    try:
        elapsed, estimate = now - float(data["started"]), float(data.get("seconds") or 180)
    except (KeyError, TypeError, ValueError):
        return {}
    if elapsed > max(1800, estimate * 3):  # stale: the script must have died
        return {}
    return {"deploying": True, "to": str(data.get("to") or "")[:7], "remaining": int(max(0, estimate - elapsed))}


def system_jobs() -> list[dict]:
    """The built-in jobs next to the agents (論語の解説, 要件定義, devbox): enabled ones only, for the dashboard."""
    jobs: list[dict] = []
    try:
        from .personal import rongo

        if rongo.enabled():
            g = rongo._read_json("generation.json", {})
            sched = str(rongo.config().get("schedule") or rongo.DEFAULT_SCHEDULE)
            jobs.append({"id": "rongo", "label": "論語の解説", "tab": "rongo", "schedule_ja": cronja.describe(sched),
                         "running": bool(g.get("running")), "last": g.get("at") or "", "error": g.get("error") or "",
                         "detail": f"{len(g.get('made') or [])} 章を作成" if g.get("at") and not g.get("error") else ""})
    except Exception:  # noqa: BLE001 - one job's state never breaks the dashboard
        log.exception("rongo job state")
    try:
        from . import devtriage

        t = devtriage.state()
        if devtriage.enabled() or t.get("running"):  # a manual run shows up even with the schedule off
            jobs.append({"id": "devtriage", "label": "要件定義", "tab": "devreq",
                         "schedule_ja": cronja.describe(devtriage.schedule()), "running": bool(t.get("running")),
                         "last": t.get("at") or "", "error": t.get("error") or "",
                         "detail": f"{len(t.get('done') or [])} 件を定義・待ち {t.get('pending', 0)} 件"})
    except Exception:  # noqa: BLE001
        log.exception("triage job state")
    try:
        from . import devimpl

        if devimpl.enabled():
            s = devimpl.status()
            b = s.get("devbox") or {}
            waiting = [x for x in s.get("queued") or [] if x != b.get("current")]
            jobs.append({"id": "devbox", "label": "実装（devbox）", "tab": "devreq",
                         "schedule_ja": cronja.describe(devimpl.schedule()), "running": bool(b.get("current")) and s["alive"],
                         "last": b.get("at") or "", "error": "" if s["alive"] else "devbox の応答がありません",
                         "detail": (f"{b['current']} を{b.get('phase') or '作業'}中" if b.get("current") else "待機中")
                         + (f"・順番待ち {len(waiting)} 件" if waiting else "")})
    except Exception:  # noqa: BLE001
        log.exception("devbox job state")
    try:
        from .work import memoreview

        if memoreview.config().get("enabled", True) and memoreview.skill_dir().joinpath("SKILL.md").exists():
            m = memoreview.status()
            jobs.append({"id": "memoreview", "label": "議事メモレビュー", "tab": "deckprep", "schedule_ja": "定例資料タブから実行",
                         "running": m["running"], "last": m["last"], "error": m["error"],
                         "detail": f"レビュー {m['count']} 件"})
    except Exception:  # noqa: BLE001
        log.exception("memo review job state")
    return jobs


# Inbox mails still waiting for the owner: hand-made "new", Outlook mails not yet judged
# (triage / hold) and those Claude says need a reply. Monitor alerts and handled mail are left out.
INBOX_WAITING = {"new", "triage", "hold", "reply", "check"}
# What the 受信 list hides unless 読んだ・返信不要・返信済みも表示: mail the owner handled, and monitor alerts
INBOX_HANDLED = {"read", "skipped", "done", "closed", "skip", "monitor", "alert"}

def _inbox_counts(items: list[dict], now: datetime) -> dict:
    """Dashboard numbers: mail that arrived in the last 24 h (monitor alerts counted apart),
    and what still waits for the owner whatever its age."""
    since = now - timedelta(hours=24)
    new = alerts = 0
    for it in items:
        meta = it["meta"]
        try:
            when = datetime.fromisoformat(str(meta.get("date", "")))
            recent = (when if when.tzinfo else when.replace(tzinfo=now.tzinfo)) >= since
        except ValueError:
            recent = False
        if not recent:
            continue
        if meta.get("status") in ("monitor", "alert"):
            alerts += 1
        else:
            new += 1
    return {
        "inbox_new": new,
        "inbox_alerts": alerts,
        "inbox_reply": sum(1 for i in items if i["meta"].get("status") == "reply"),
        "inbox_check": sum(1 for i in items if i["meta"].get("status") == "check"),
        "inbox_waiting": sum(1 for i in items if i["meta"].get("status") in INBOX_WAITING),
        # the dashboard's big number: what the 受信 list shows (not handled yet, any age; Teams has its own tab)
        "inbox_open": sum(1 for i in items if i["meta"].get("status") not in INBOX_HANDLED and i["meta"].get("source") != "teams"),
    }


def _study_rooms(fleet) -> list[dict]:
    """勉強部屋の部屋（fleet.yaml study.rooms）: only when the Work space is served here."""
    from .work import study
    return study.rooms(fleet.study) if spaces.feature_on("study", fleet.study) else []


def _study_features(fleet) -> dict[str, bool]:
    """One optional tab per room: study1 .. study6."""
    from .work import study
    n = len(_study_rooms(fleet))
    return {f"study{i + 1}": i < n for i in range(study.MAX_ROOMS)}


def overview(samples: bool = True) -> dict:
    fleet = load_fleet()
    tz = ZoneInfo(fleet.timezone)
    today = datetime.now(tz).date().isoformat()
    spent = spend_on(today, tz)
    agents = []
    runs = _last_runs()
    for spec in fleet.agents.values():
        last = last_success(spec.name)
        agents.append({
            "name": spec.name, "model": spec.model, "effort": spec.effort,
            "schedule": spec.schedule, "enabled": spec.enabled,
            "space": "personal" if spec.environment == "private" else "work",
            "schedule_ja": [cronja.describe(e) for e in spec.schedule],
            "advisor": bool(spec.advisor),
            "last_success": last.astimezone(tz).isoformat(timespec="minutes") if last else None,
            "cost_today": round(spent.get(spec.name, 0.0), 4),
            "running": _is_running(spec.name),
            "last_run": runs.get(spec.name),
        })

    def count(kind: str, status: str | set[str] | None = None) -> int:
        items = _list_kind(kind, samples)
        wanted = {status} if isinstance(status, str) else status
        return sum(1 for i in items if wanted is None or i["meta"].get("status") in wanted)

    # the ticket folder may be a slow synced drive (10 s+): counted in a thread, never blocks the overview
    my_open = _my_open_nonblocking() if fleet.ticketing.get("base") else 0
    return {
        "now": datetime.now(tz).isoformat(timespec="minutes"),
        "timezone": fleet.timezone,
        "owner": fleet.owner.get("name", ""),
        "auth": _auth_label(fleet),
        "has_samples": bool(_sample_paths()),
        "budget": float(fleet.limits.get("daily_budget_usd") or 0),
        "spent": round(sum(spent.values()), 4),
        "agents": agents,
        "jobs": system_jobs(),
        "deploy": deploy_state(),
        "counts": {
            "drafts": sum(1 for i in _list_kind("drafts", samples) if i["meta"].get("status") not in DRAFT_CLOSED),
            "action_items_open": count("action_items", "open"),
            "requests_open": count("requests", "open"),
            **_inbox_counts(_list_kind("inbox", samples), datetime.now(tz)),
            "my_tasks_open": my_open,
        },
        "has_ticketing": bool((fleet.ticketing or {}).get("base")),
        "version": build_info() | {"check": deploy_check()},
        "features": {"credit": spaces.feature_on("credit", fleet.credit),
                     "rongo": spaces.feature_on("rongo", fleet.rongo),
                     "morning": spaces.feature_on("morning", fleet.morning),
                     "kaji": spaces.feature_on("kaji", fleet.kaji),
                     "sysmon": spaces.feature_on("sysmon", fleet.sysmon),
                     "mtg": spaces.feature_on("mtg", fleet.mtg),
                     "house": spaces.feature_on("house", fleet.house),
                     **_study_features(fleet)},
        "study_rooms": [{"title": r["title"]} for r in _study_rooms(fleet)],
        **spaces.info(),
        "family_devreq": family_devreq(),
        "queues": _queues(fleet, samples),
        "checks": _checks_nonblocking(datetime.now(tz).date()),
    }


_my_open_last: dict = {}
_my_open_busy = threading.Event()


def _my_open_nonblocking() -> int:
    """Open ticket count from the last read; a stale value triggers a refresh in a thread (first call: 0)."""
    if not _my_open_busy.is_set() and time.time() - _my_open_last.get("at", 0) > 60:
        _my_open_busy.set()

        def work():
            try:
                n = sum(1 for r in my_tasks()["tasks"] if r["status"] == "open")
                _my_open_last.update(value=n, at=time.time())
            except Exception:  # noqa: BLE001
                log.exception("my_tasks failed")
                _my_open_last["at"] = time.time()  # retry in a minute, not on every poll
            finally:
                _my_open_busy.clear()

        threading.Thread(target=work, daemon=True).start()
    return int(_my_open_last.get("value", 0))


_checks_last: dict = {}
_checks_busy = threading.Event()


def _checks_nonblocking(today: date) -> dict | None:
    """The overview is polled every 15 s and must stay fast: counts are refreshed in a thread, last value returned."""
    if not _checks_busy.is_set() and time.time() - _checks_last.get("at", 0) > 60:
        _checks_busy.set()

        def work():
            try:
                _checks_last.update(value=_check_counts(today), at=time.time())
            except Exception:  # noqa: BLE001
                log.exception("check counts failed")
            finally:
                _checks_busy.clear()

        threading.Thread(target=work, daemon=True).start()
    return _checks_last.get("value")


KIHYO_DETAIL_IN_FEED = False  # q120: created / append / close / dup rows are read in the Kihyo report instead


def add_reaction(body: dict) -> dict:
    """q123: a comment on a notice becomes a change request for Coordinator (runs in its batch, every 15 min)."""
    text, title = str(body.get("text", "")).strip(), str(body.get("title", "")).strip()
    if not text:
        raise ValueError("リアクションを書いてください")
    kind = str(body.get("kind", ""))
    path = create_request(f"エスカレへのリアクション（{kind}: {title[:80]}）\n\n{text}\n\n"
                          "→ 関係するエージェントの指示（agents/*/LOCAL.md）かナレッジに反映し、次回以降の判断・文面に活かすこと。"
                          "単発の対応で済むものは action_items に回すこと。")
    return {"ok": True, "path": path}


NOTE_SECTION = "## ひとこと指示"
MAX_NOTE = 1000


def agent_note(body: dict) -> dict:
    """A casual instruction for one agent: appended to its LOCAL.md as is, or handed to Coordinator to fold in."""
    from . import agentdesk
    name, text, via = str(body.get("name", "")), " ".join(str(body.get("text", "")).split()), str(body.get("via", ""))
    agentdesk._spec(name)  # unknown agent -> error
    if not text:
        raise ValueError("指示を書いてください")
    if len(text) > MAX_NOTE:
        raise ValueError(f"指示は {MAX_NOTE} 字までにしてください")
    rel = f"agents/{name}/LOCAL.md"
    if via == "coordinator":
        if not agentdesk.coordinator_can_edit(name):
            raise ValueError(f"コーディネーターが {rel} を書けません（停止中か、fleet.yaml の coordinator.writes に {rel} がない）。"
                             "「そのまま追記」を使うか、writes に足してください")
        path = create_request(f"{name} への指示（エージェント画面から）\n\n{text}\n\n"
                              f"→ {rel} に反映すること。既存の指示と重なる・矛盾するときは追記を重ねず該当箇所を書き換える。")
        return {"message": "コーディネーターに頼みました（次の巡回で反映）", "path": path}
    if via != "append":
        raise ValueError("via は append か coordinator です")
    current = (ROOT / rel).read_text(encoding="utf-8") if (ROOT / rel).exists() else ""
    day = datetime.now(ZoneInfo(load_fleet().timezone)).strftime("%Y-%m-%d")
    line = f"- {text}（{day}）"
    if NOTE_SECTION in current:  # add to the end of the existing section (before the next heading)
        head, tail = current.split(NOTE_SECTION, 1)
        lines = tail.split("\n")
        end = next((i for i, ln in enumerate(lines[1:], 1) if ln.startswith("#")), len(lines))
        while end > 1 and not lines[end - 1].strip():
            end -= 1
        content = head + NOTE_SECTION + "\n".join(lines[:end] + [line] + lines[end:])
    else:
        content = (current.rstrip() + "\n\n" if current.strip() else "") + f"{NOTE_SECTION}\n{line}\n"
    save_setting(rel, content)
    return {"message": "LOCAL.md に追記しました", "local": content.strip()}


def _check_counts(today: date) -> dict:
    """q111: the numbers worth a glance besides the agent queues (same 5-minute cache as the escalation feed)."""
    from . import devreq
    from .work import wbs

    iso = today.isoformat()
    try:
        tasks = _ttl(("notif-tasks", iso), 300, lambda: unified_tasks())["tasks"]
    except Exception:  # noqa: BLE001
        tasks = []
    live = [t for t in tasks if t["status"] not in ("done", "skip")]
    try:
        wbs_pending = len(wbs.load_pending())
    except Exception:  # noqa: BLE001
        wbs_pending = 0
    return {
        "overdue": sum(1 for t in live if t.get("due") and t["due"] < iso),
        "duetoday": sum(1 for t in live if t.get("due") == iso),
        "routine_left": sum(1 for t in live if t["source"] == "routine"),
        "wbs_pending": wbs_pending,
        "devreq_open": sum(1 for q in devreq.load() if q.get("status") in ("open", "partial")),
    }


def start_run(agent: str) -> str:
    fleet = load_fleet()
    if agent not in fleet.agents:
        raise ValueError(f"unknown agent: {agent}")
    tz = ZoneInfo(fleet.timezone)
    budget = float(fleet.limits.get("daily_budget_usd") or 0)
    spent = sum(spend_on(datetime.now(tz).date().isoformat(), tz).values())
    if budget and spent >= budget:
        raise ValueError(f"日次予算 ${budget:.2f} に到達しています（${spent:.2f}）")
    with _spawn_lock:
        if _is_running(agent):
            raise ValueError(f"{agent} は実行中です")
        # --force skips the trigger/enabled checks (budget was checked above).
        _spawned[agent] = spawn_agent(agent, force=True)
    return f"{agent} を起動しました"


def create_request(text: str) -> str:
    text = text.strip()
    if not text:
        raise ValueError("依頼内容が空です")
    now = datetime.now(ZoneInfo(load_fleet().timezone))
    path = WORKSPACE_DIR / "requests" / f"{now.strftime('%Y%m%d-%H%M%S')}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nstatus: open\ncreated: {now.isoformat(timespec='minutes')}\n---\n{text}\n",
                    encoding="utf-8")
    return path.relative_to(ROOT).as_posix()


def _cell(value: str, limit: int = 100) -> str:
    """One Markdown table cell: single line, no pipes."""
    return " ".join(str(value).split()).replace("|", "/")[:limit]


def add_my_attendance(date: str, kind: str, hours: str = "", memo: str = "") -> str:
    """Append one row to the owner's attendance master (workspace/attendance/mine.md)."""
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("日付は YYYY-MM-DD で指定してください") from exc
    if not _cell(kind):
        raise ValueError("種別が空です")
    MINE_MD.parent.mkdir(parents=True, exist_ok=True)
    text = MINE_MD.read_text(encoding="utf-8") if MINE_MD.exists() else MINE_HEADER
    if not text.endswith("\n"):
        text += "\n"
    text += f"| {date} | {_cell(kind, 20)} | {_cell(hours, 40) or '終日'} | {_cell(memo)} |\n"
    MINE_MD.write_text(text, encoding="utf-8")
    return MINE_MD.relative_to(ROOT).as_posix()


def save_memo(text: str, images: list | None = None) -> str:
    """Quick note from the dashboard (things heard in person etc.). status: new until something handles it.
    images: photos as base64 / data: URLs, stored under workspace/memos/images and linked from the memo."""
    from . import memos

    text = text.strip()
    if not text and not images:
        raise ValueError("メモが空です")
    if len(text) > 20000:
        raise ValueError("メモが長すぎます（2 万字まで）")
    now = datetime.now(ZoneInfo(load_fleet().timezone))
    # Same text again within 60 s (double click, Ctrl+Enter + button): keep the first one only (photos: always new).
    for prev in sorted((WORKSPACE_DIR / "memos").glob("*.md"), reverse=True)[:5] if text and not images else []:
        if time.time() - prev.stat().st_mtime < 60 and prev.read_text(encoding="utf-8").rstrip().endswith(text):
            return prev.relative_to(ROOT).as_posix()
    path = WORKSPACE_DIR / "memos" / f"{now.strftime('%Y%m%d-%H%M%S')}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(x for x in (text, memos.image_lines([str(d) for d in images or []])) if x)
    path.write_text(f"---\nstatus: new\ncreated: {now.isoformat(timespec='minutes')}\n---\n{body}\n", encoding="utf-8")
    return path.relative_to(ROOT).as_posix()


def save_paste(source: str, text: str) -> str:
    """Store text copied from Teams / Loop as a new input file for Kintai."""
    if source not in PASTE_SOURCES:
        raise ValueError(f"source は {sorted(PASTE_SOURCES)} のどれか")
    text = text.strip()
    if not text:
        raise ValueError("貼り付け内容が空です")
    now = datetime.now(ZoneInfo(load_fleet().timezone))
    path = ATTENDANCE_DIR / "sources" / f"{now.strftime('%Y%m%d-%H%M%S')}-{source}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nsource: {source}\npasted: {now.isoformat(timespec='minutes')}\n---\n{text}\n",
                    encoding="utf-8")
    return path.relative_to(ROOT).as_posix()


def _sample_paths() -> set[Path]:
    """Workspace files that came from samples/ via `init --demo` (same relative path / file name)."""
    found: set[Path] = set()
    for src in SAMPLES_DIR.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(SAMPLES_DIR)
        if rel.parts[0] == "calendar":  # copied into calendar/<date>/
            found.update(p.resolve() for p in (WORKSPACE_DIR / "calendar").glob(f"*/{rel.name}"))
        else:
            found.add((WORKSPACE_DIR / rel).resolve())
    return found


SAMPLE_ID_RE = re.compile(r"\b(?:[A-Z]-\d{4}|D-SAMPLE-\d+)\b")
_derived_cache: dict[Path, tuple[float, bool]] = {}
SAMPLE_MARKER = "【サンプル】"


def _sample_tokens() -> set[str]:
    """Ids (L-0001, M-0001, T-0001...) and file stems (kawasemi-demo...) that only exist in samples/."""
    tokens: set[str] = set()
    for src in SAMPLES_DIR.rglob("*"):
        if src.is_file():
            tokens.add(src.stem)
            try:
                tokens.update(SAMPLE_ID_RE.findall(src.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                pass
    return tokens


def _is_sample(path: Path, sample_set: set[Path], tokens: set[str]) -> bool:
    """Copied from samples/, or produced by an agent from sample data (mentions a sample id in its name/head)."""
    path = path.resolve()
    if path in sample_set:
        return True
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return False
    hit = _derived_cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        head = ""
    # Knowledge templates carry a 【サンプル】 marker until the owner rewrites them; an untouched copy of a
    # template counts as sample too (some templates have no marker).
    template = TEMPLATES_DIR / "knowledge" / path.name
    untouched = path.parent == KNOWLEDGE_DIR.resolve() and template.exists() and \
        template.read_bytes() == path.read_bytes()
    result = untouched or SAMPLE_MARKER in head or any(tok in path.name or tok in head for tok in tokens)
    _derived_cache[path] = (mtime, result)
    return result


# ---------- settings editor ----------
# Only these files are editable from the UI. .env (secrets) and mcp.json (starts programs) are not.
SETTINGS_BACKUP_DIR = LOGS_DIR / "settings-backup"


def settings_files() -> list[dict]:
    items = [
        {"path": "config/fleet.yaml", "group": "設定", "label": "エージェント・スケジュール・予算（fleet.yaml）"},
        {"path": "config/team.yaml", "group": "設定", "label": "チームメンバー・不在日（team.yaml）"},
    ]
    try:  # every agent in fleet.yaml, even before its LOCAL.md exists (saving creates it), plus leftovers on disk
        names = set(load_fleet().agents)
    except ConfigError:
        names = set()
    names |= {p.parent.name for p in AGENTS_DIR.glob("*/LOCAL.md")}
    for name in sorted(n for n in names if not n.startswith("_") and (AGENTS_DIR / n / "AGENT.md").exists()):
        items.append({"path": f"agents/{name}/LOCAL.md", "group": "エージェントの個別チューニング",
                      "label": f"{name} の追加指示（LOCAL.md）"})
    items.append({"path": "workspace/routine/routines.json", "group": "ルーティン",
                  "label": "定常ジョブの定義（routines.json）"})
    for md in sorted(KNOWLEDGE_DIR.glob("*.md")):
        if md.name != "README.md":
            items.append({"path": md.relative_to(ROOT).as_posix(), "group": "ナレッジ", "label": md.name})
    return items


def _settings_path(rel: str) -> Path:
    if rel not in {i["path"] for i in settings_files()}:
        raise PermissionError(rel)
    return ROOT / rel


def read_setting(rel: str) -> dict:
    path = _settings_path(rel)
    if path.exists():
        content = path.read_text(encoding="utf-8")
    else:  # not created yet: start from the committed example
        example = path.with_name(path.name.replace(".yaml", ".example.yaml"))
        content = example.read_text(encoding="utf-8") if example.exists() else ""
    return {"path": rel, "content": content, "exists": path.exists()}


def _validate_setting(rel: str, content: str) -> None:
    """Refuse to save config that would break the fleet (bad YAML, unknown keys, bad cron)."""
    if rel.endswith(".json"):
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON の書式エラー: {exc}") from exc
        if not isinstance(data, list) or not all(isinstance(r, dict) and r.get("id") and r.get("name") for r in data):
            raise ValueError("routines.json は [{id, name, schedule_text, ...}] の配列にしてください")
        if len({r["id"] for r in data}) != len(data):
            raise ValueError("id が重複しています")
        return
    if not rel.endswith(".yaml"):
        return
    import tempfile

    import yaml
    from apscheduler.triggers.cron import CronTrigger

    try:
        data = yaml.safe_load(content) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML の書式エラー: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("トップレベルは key: value の形にしてください")
    if rel == "config/fleet.yaml":
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "fleet.yaml"
            probe.write_text(content, encoding="utf-8")
            fleet = load_fleet(probe)  # raises ConfigError with a readable message
        ZoneInfo(fleet.timezone)
        for spec in fleet.agents.values():
            for expr in spec.schedule:
                try:
                    CronTrigger.from_crontab(expr, timezone=fleet.timezone)
                except ValueError as exc:
                    raise ValueError(f"{spec.name} の schedule '{expr}' が不正: {exc}") from exc
    elif rel == "config/team.yaml" and not isinstance(data.get("members", []), list):
        raise ValueError("members はリストにしてください")


def save_setting(rel: str, content: str) -> str:
    path = _settings_path(rel)
    try:
        _validate_setting(rel, content)
    except ConfigError as exc:
        raise ValueError(str(exc)) from exc
    if path.exists():  # keep the previous version (logs/ is git-ignored)
        SETTINGS_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (SETTINGS_BACKUP_DIR / f"{rel.replace('/', '__')}.{stamp}.bak").write_bytes(path.read_bytes())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if content.endswith("\n") else content + "\n", encoding="utf-8")
    return "保存しました" + ("（スケジュールは 1 分以内に反映）" if rel == "config/fleet.yaml" else "")


# ---------- my tasks (from the ticketing pipeline's promotion history) ----------
_json_cache: dict[Path, tuple[float, Any]] = {}  # path -> (mtime, parsed) so polling stays cheap


def _cached_json(path: Path) -> Any:
    try:
        mtime = path.stat().st_mtime
        hit = _json_cache.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    _json_cache[path] = (mtime, data)
    return data


def _state_dir(base: Path) -> Path:
    from .helpers.ticketing import Paths

    return Paths(base, (load_fleet().ticketing or {}).get("layout")).state


def _latest_planner_state(base: Path) -> Path | None:
    """Most recently exported planner_state_*.json across the am/pm folders."""
    # Pick the newest name per folder first (stat on hundreds of cloud placeholders is slow),
    # then compare just those candidates by mtime.
    newest = []
    for sub in ("planner_state_am", "planner_state_pm"):
        names = sorted((_state_dir(base) / sub).glob("planner_state_*.json"), key=lambda p: p.name)
        newest += names[-1:]
    return max(newest, key=lambda p: p.stat().st_mtime) if newest else None


_ttl_cache: dict[tuple, tuple[float, Any]] = {}
MY_TASKS_TTL = 60  # seconds; the dashboard polls every 15 s and the synced folder changes a few times a day


def _ttl(key: tuple, seconds: int, fn):
    hit = _ttl_cache.get(key)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    value = fn()
    _ttl_cache[key] = (time.time(), value)
    return value


RELOAD_KINTAI_TABS = {"attendance", "timesheet", "overtime", "home"}  # tabs that show Kintai's calendar.json


def reload_tab(tab: str = "") -> dict:
    """「🔄 最新を読み込む」: forget every in-memory read of Excel / Markdown / JSON so the next request reads the
    files again. The parse caches on disk are keyed by the file's mtime, so they stay (an unchanged file needs no
    re-parse). On a tab that shows the Kintai calendar, Kintai is started when its inputs changed since its last run
    (calendar.json is Kintai's output: reading it again alone would not pick up a new paste or mine.md entry)."""
    from . import bizdays, procdocs
    from .work import wbs, workplan

    _ttl_cache.clear()
    _json_cache.clear()
    _derived_cache.clear()
    workplan._cache.clear()
    wbs._cache.clear()
    procdocs._cache = (0.0, (), [])
    procdocs._sug_cache.clear()
    bizdays._cache = None
    message = ""
    if tab in RELOAD_KINTAI_TABS:
        spec = load_fleet().agents.get("kintai")
        pending = len(changed_files(spec.trigger_paths, last_success("kintai"))) if spec and spec.trigger_paths else 0
        if pending and _is_running("kintai"):
            message = "Kintai が実行中です（終わると表に反映）"
        elif pending:
            try:
                message = f"勤怠の元データに未反映の変更が {pending} 件 → " + start_run("kintai")
            except ValueError as exc:
                message = f"Kintai を起動できません: {exc}"
    return {"at": datetime.now().isoformat(timespec="seconds"), "message": message}


def _norm_title(s: str) -> str:
    """Planner titles drift in width/spacing (全角/半角, extra spaces); compare them normalised."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(s)))


def my_tasks(include_done: bool = False) -> dict:
    """Cached wrapper (see MY_TASKS_TTL): reading the synced folder can take seconds."""
    full = _ttl(("my_tasks",), MY_TASKS_TTL, lambda: _my_tasks(True))  # one read serves both views
    if include_done:
        return full
    return {**full, "tasks": [r for r in full["tasks"] if r["status"] not in ("done", "stale")]}


def _my_tasks(include_done: bool = False) -> dict:
    cfg = load_fleet().ticketing or {}
    base, owner = cfg.get("base"), str(cfg.get("owner_id") or "")
    if not base:
        return {"tasks": [], "error": "ticketing.base が未設定です（設定タブの fleet.yaml）"}
    if not owner:
        return {"tasks": [], "error": "ticketing.owner_id（roster.json の自分の id）が未設定です"}
    base = Path(base).expanduser()
    paths = _ticket_paths()
    promoted = list(paths.tickets.glob("tickets_*.json")) + list(paths.archive.glob("*.json"))
    mine: dict[str, dict] = {}
    for f in sorted(promoted, key=lambda p: p.name):
        data = _cached_json(f)
        if not isinstance(data, dict):
            continue
        for t in data.get("tasks") or []:
            if not isinstance(t, dict):
                continue
            ids = [str(t.get("assignee_id") or "")] + [str(i) for i in t.get("assignee_ids") or []]
            if owner in ids and t.get("title"):
                mine[str(t["title"])] = {  # later files win (re-issued titles keep the newest)
                    "title": str(t["title"]), "due": str(t.get("due") or ""), "priority": str(t.get("priority") or ""),
                    "memo": str(t.get("memo") or "")[:300], "issued": str(data.get("generated_at") or "")[:10],
                    "file": f.name, "unprocessed": f.name.startswith("_UNPROCESSED"),
                }
    state_file = _latest_planner_state(base)
    state = {_norm_title(s.get("title")): s for s in (_cached_json(state_file) or []) if isinstance(s, dict)} if state_file else {}
    stale_before = (datetime.now(ZoneInfo(load_fleet().timezone)).date().toordinal() - 30)
    rows = []
    for t in mine.values():
        s = state.get(_norm_title(t["title"]))
        status = "unknown" if s is None else ("done" if (s.get("percentComplete") or 0) >= 100 else "open")
        try:
            old = datetime.strptime(t["issued"], "%Y-%m-%d").date().toordinal() < stale_before
        except ValueError:
            old = True
        if status == "unknown" and old:
            status = "stale"  # not on the board any more (deleted / renamed / long gone): hidden by default
        if s is not None and s.get("due"):
            t["due"] = str(s["due"])[:10]  # Planner is the truth once the card exists
        t["status"], t["percent"] = status, (s or {}).get("percentComplete")
        t["link"] = _task_link(str((s or {}).get("id") or ""))
        if include_done or status not in ("done", "stale"):
            rows.append(t)
    order = {"open": 0, "unknown": 1, "done": 2, "stale": 3}
    rows.sort(key=lambda r: (order[r["status"]], r["due"] or "9999", r["title"]))
    return {"tasks": rows, "error": None, "state_file": state_file.name if state_file else None,
            "state_dir": state_file.parent.name if state_file else None, "history_files": len(promoted)}


# ---------- routines, holidays, unified task list, task notes ----------

def routine_month(month: str, mine_only: bool) -> dict:
    from . import routines

    if not re.fullmatch(r"\d{4}-\d{2}", month or ""):
        month = datetime.now(ZoneInfo(load_fleet().timezone)).strftime("%Y-%m")
    return routines.month_view(month, mine_only)


def _month_or_current(month: str) -> str:
    if re.fullmatch(r"\d{4}-\d{2}", month or ""):
        return month
    return datetime.now(ZoneInfo(load_fleet().timezone)).strftime("%Y-%m")


def unified_tasks(include_done: bool = False, month: str = "") -> dict:
    """One list of my tasks for a month, each with its source (🗂 Planner / 🔁 routine / 📓 hand-written note).

    Hidden unless include_done: done / skipped items. An empty list therefore means "everything handled".
    - routine: windows of that month with that month's progress
    - planner: due in that month; for the current month also anything open and overdue / undated
    - note:    open items (no dates); only in the current month view (done ones with include_done)
    """
    from . import bizdays, routines, todo_note

    tz = ZoneInfo(load_fleet().timezone)
    today = datetime.now(tz).date()
    month = _month_or_current(month)
    year, mon = (int(x) for x in month.split("-"))
    current = month == today.strftime("%Y-%m")
    rows: list[dict] = []
    errors = []
    # q154: ✓ / 🗑 on Planner and WBS rows are this app's own overrides (the source files are not changed)
    closed_here, hidden, stale_done = _load_json_map(PLANNER_DONE_FILE), _load_json_map(HIDDEN_TASKS_FILE), []

    if (load_fleet().ticketing or {}).get("base"):
        planner = my_tasks(include_done=True)
        if planner.get("error"):
            errors.append(planner["error"])
        for t in planner["tasks"]:
            key = routines.planner_key(t.get("link") or t["title"])
            if key in hidden:
                continue
            if key in closed_here and t["status"] == "done":  # Planner caught up: the app's override is not needed
                stale_done.append(key)
            elif key in closed_here:  # closed in this app; Planner not updated (yet)
                t = {**t, "status": "done", "closed_here": closed_here[key]}
            due = t.get("due") or ""
            in_month = due.startswith(month) or (current and (not due or due < month) and t["status"] != "done")
            if t["status"] == "stale" or not in_month or (t["status"] == "done" and not include_done):
                continue
            planner_due = due
            due = _load_planner_due().get(key) or due
            in_month = due.startswith(month) or (current and (not due or due < month) and t["status"] != "done")
            if not in_month:
                continue
            rows.append({"source": "planner", "title": t["title"], "due": due, "planner_due": planner_due, "status": t["status"], "link": t.get("link", ""),
                         "closed_here": t.get("closed_here", ""),
                         "priority": t.get("priority", ""), "memo": t.get("memo", ""), "key": key,
                         "notes": routines.note_count(key)})

    for r in routines.items_for_month(year, mon, today):
        if include_done or r["status"] not in ("done", "skip"):
            rows.append(r)

    try:
        from .work import wbs

        for w in _ttl(("wbs-mine",), 60, lambda: wbs.my_items(today)):
            due = w.get("end") or w.get("start") or ""
            in_month = due.startswith(month) or (current and (not due or due < month) and not w["done"])
            if not in_month or (w["done"] and not include_done):
                continue
            key = routines.planner_key(f"wbs:{w['file']}:{w['sheet']}:{w['no']}")
            if key in hidden:
                continue
            here = "" if w["done"] else closed_here.get(key, "")
            if w["done"] and key in closed_here:
                stale_done.append(key)
            if here and not include_done:
                continue
            rows.append({"source": "wbs", "title": f"{w['no']} {w['title']}", "due": due, "closed_here": here,
                         "status": "done" if w["done"] or here else (w["status"] or "open"),
                         "wbs_file": w["file"], "wbs_sheet": w["sheet"], "wbs_row": w["row"], "wbs_no": w["no"],
                         "memo": f"{w['file_name']} / {w['owner']}",
                         "key": key, "notes": routines.note_count(key)})
    except Exception as exc:  # noqa: BLE001 - a broken spreadsheet must not break the task list
        errors.append(f"WBS: {exc}")

    note = todo_note.load(include_done) if current else {"configured": False, "items": []}
    if note.get("error"):
        errors.append(note["error"])
    for i in note["items"]:
        title = (f"{i['parent']} › " if i["parent"] else "") + i["text"]
        rows.append({"source": "note", "title": title, "text": i["text"], "due": i.get("due", ""), "status": "done" if i["done"] else "open",
                     "star": i["star"], "section": i["section"], "line": i["line"], "raw": i["raw"],
                     "parent_line": i.get("parent_line", -1), "key": i["key"], "notes": routines.note_count(i["key"])})

    if stale_done:
        _save_json_map(PLANNER_DONE_FILE, {k: v for k, v in closed_here.items() if k not in stale_done})
    # working status set in this app (作業中 / レビュー中 / 保留) for Planner / WBS / note rows, like a routine's progress
    work_status = _load_json_map(TASK_STATUS_FILE)
    for r in rows:
        if r["source"] != "routine" and r.get("key") in work_status and r["status"] not in ("done", "skip"):
            r["status"], r["status_here"] = work_status[r["key"]], True
    stars = _load_stars()
    related = _wbs_link_index()
    assignees = _load_json_map(ASSIGNEES_FILE)
    for r in rows:  # business-day label of the due date (e.g. "18営")
        r["assignee"] = assignees.get(r.get("key", ""), "")
        try:
            d = date.fromisoformat(r["due"]) if r.get("due") else None
        except ValueError:
            d = None
        r["bd"] = bizdays.business_day_index(d) if d else None
        if r["source"] != "note":  # note rows carry ★ in the file itself
            r["star"] = bool(stars.get(r["key"]))
        if r["source"] != "wbs":
            r["related"] = _related_wbs(r["title"], related)
    order = {"urgent": -1, "open": 0, "todo": 0, "doing": 0, "review": 0, "pending": 1, "unknown": 1, "done": 2, "skip": 2}
    rows.sort(key=lambda r: (not r.get("star"), order.get(r["status"], 1), r.get("due") or "9999", r["title"]))
    rows = _nest_note_rows(rows)
    idx = bizdays.business_day_index(today)
    return {"tasks": rows, "error": " / ".join(errors) or None, "today": today.isoformat(), "month": month,
            "current": current, "bd": idx, "bd_total": len(bizdays.business_days_of_month(today.year, today.month)),
            "holiday": bizdays.holidays().get(today.isoformat(), {}).get("name", ""),
            "note_configured": note.get("configured", False) or bool(todo_note.note_path()),
            "hidden": len(hidden),
            "members": _member_names()}


def _member_names() -> list[str]:
    """People a task can be handed to (team.yaml, without me: "me" is the default)."""
    return [str(m.get("name")) for m in load_team().get("members") or [] if isinstance(m, dict) and m.get("name") and not m.get("me")]


ASSIGNEES_FILE = WORKSPACE_DIR / "tasks" / "assignees.json"   # {task key: name} set from the task list
TASK_STATUS_FILE = WORKSPACE_DIR / "tasks" / "status.json"  # {task key: todo|doing|review|pending} set in this app
WORK_STATUSES = ("todo", "urgent", "doing", "review", "pending")  # urgent = 優先対応 (red, listed first)
HIDDEN_TASKS_FILE = WORKSPACE_DIR / "tasks" / "hidden.json"  # {task key: {title, source, at}} Planner / WBS rows hidden here
PLANNER_DONE_FILE = WORKSPACE_DIR / "tasks" / "planner_done.json"  # {task key: date} Planner cards closed in this app


def _load_json_map(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_json_map(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def assign_task(body: dict) -> dict:
    """Who is in charge of a task (any source). Empty = me (the default). Kept in this app only."""
    key = str(body.get("key", "")).strip()
    if not key:
        raise ValueError("key がありません")
    name = str(body.get("name", "")).strip()[:40]
    data = _load_json_map(ASSIGNEES_FILE)
    if name:
        data[key] = name
    else:
        data.pop(key, None)
    _save_json_map(ASSIGNEES_FILE, data)
    return {"key": key, "assignee": name}


def _nest_note_rows(rows: list[dict]) -> list[dict]:
    """Note children follow their parent (in file order) with depth for indenting, like the Markdown outline.
    A child whose parent is not in the list (done and hidden) keeps its place and the "parent › " prefix."""
    by_line = {r["line"]: r for r in rows if r["source"] == "note"}
    kids: dict[int, list[dict]] = {}
    for r in rows:
        if r["source"] == "note" and r.get("parent_line", -1) in by_line:
            kids.setdefault(r["parent_line"], []).append(r)
    out: list[dict] = []

    def emit(r: dict, depth: int) -> None:
        r["depth"] = depth
        if depth:
            r["title"] = r.get("text") or r["title"]  # the parent is shown right above
        out.append(r)
        for c in sorted(kids.get(r["line"], []), key=lambda x: x["line"]):
            emit(c, depth + 1)

    for r in rows:
        if r["source"] == "note" and r.get("parent_line", -1) in by_line:
            continue  # placed under its parent
        emit(r, 0) if r["source"] == "note" else out.append(r)
    return out


def add_note_child(body: dict) -> dict:
    from . import todo_note

    try:
        return todo_note.add_child(int(body.get("line", -1)), str(body.get("raw", "")), str(body.get("text", "")), bool(body.get("star")))
    except todo_note.NoteError as exc:
        raise ValueError(str(exc)) from exc


STARS_FILE = WORKSPACE_DIR / "tasks" / "stars.json"


def _load_stars() -> dict[str, bool]:
    data = _cached_json(STARS_FILE) if STARS_FILE.exists() else None
    return data if isinstance(data, dict) else {}


def star_task(body: dict) -> dict:
    """★ pins a task to the top. Note rows: ★ is written into the note line; others: stored in workspace/tasks/stars.json."""
    from . import todo_note

    star = body.get("star", True) is not False
    if body.get("source") == "note":
        try:
            return todo_note.set_star(int(body.get("line", -1)), str(body.get("raw", "")), star)
        except todo_note.NoteError as exc:
            raise ValueError(str(exc)) from exc
    key = str(body.get("key", ""))
    if not re.fullmatch(r"(routine-[\w\-]+-\d{4}-\d{2}|(planner|note)-[0-9a-f]{12})", key):
        raise ValueError("bad task key")
    stars = dict(_load_stars())
    if star:
        stars[key] = True
    else:
        stars.pop(key, None)
    STARS_FILE.parent.mkdir(parents=True, exist_ok=True)
    STARS_FILE.write_text(json.dumps(stars, indent=1), encoding="utf-8")
    return {"key": key, "star": star}


def _tokens(text: str) -> set[str]:
    """ASCII words of 6+ chars, lower-cased and without separators (e.g. "Winserver" -> "winserver")."""
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]{5,}", unicodedata.normalize("NFKC", text))}


def _wbs_link_index() -> list[dict]:
    """[{id, name, path_key}] of detected WBS files (cached with the WBS index)."""
    try:
        from .work import wbs

        files = _ttl(("wbs-index",), 60, lambda: wbs.index(date.today()))
    except Exception:  # noqa: BLE001 - links are a convenience
        return []
    out = []
    for f in files:
        if f.get("is_wbs"):
            key = re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", f["path"]).lower())
            out.append({"id": f["id"], "name": f["name"], "path_key": key})
    return out


def _related_wbs(title: str, index: list[dict]) -> list[dict]:
    toks = _tokens(title)
    return [{"id": w["id"], "name": w["name"]} for w in index if any(t in w["path_key"] for t in toks)][:3]


def completed_index(limit: int = 300) -> dict:
    """Everything marked done, from every place it is stored, newest first, with where it lives."""
    from .work import agenda
    from . import devreq, reminders, routines, todo_note

    rows: list[dict] = []

    def add(source, title, when, where, tab="", path="", link="", extra=None):
        rows.append({"source": source, "title": title, "when": when or "", "where": where, "tab": tab, "path": path,
                     "link": link, **(extra or {})})

    # routines: every month file
    names = {r["id"]: r["name"] for r in routines.load_routines()}
    for f in sorted(routines.PROGRESS_DIR.glob("*.json"), reverse=True):
        for rid, p in (_cached_json(f) or {}).items():
            if isinstance(p, dict) and p.get("status") in ("done", "skip"):
                add("routine", f"{names.get(rid, rid)}（{f.stem}）" + ("・今月なし" if p["status"] == "skip" else ""),
                    p.get("updated", ""), f"workspace/routine/progress/{f.name}", tab="routine", extra={"rid": rid, "month": f.stem})
    # hand-written note: ■ lines
    try:
        note = todo_note.load(include_done=True)
        for i in note.get("items", []):
            if i["done"]:
                add("note", (f"{i['parent']} › " if i["parent"] else "") + i["text"], "", f"{note.get('path')}（{i['line'] + 1} 行目・■）",
                    tab="note", extra={"line": i["line"]})
    except Exception:  # noqa: BLE001
        pass
    # Planner (from the promotion history x latest planner_state)
    try:
        if (load_fleet().ticketing or {}).get("base"):
            for t in my_tasks(include_done=True)["tasks"]:
                if t["status"] == "done":
                    add("planner", t["title"], t.get("issued", ""), "Planner（planner_state で完了）", link=t.get("link", ""))
    except Exception:  # noqa: BLE001
        pass
    # WBS rows marked 完了
    try:
        from .work import wbs

        for w in _ttl(("wbs-mine",), 60, lambda: wbs.my_items(date.today())):
            if w["done"]:
                add("wbs", f"{w['no']} {w['title']}", w.get("actual_end", ""), f"{w['file_name']}（{w['sheet']} {w['row']} 行目）",
                    tab="wbs", extra={"wbs_file": w["file"], "wbs_row": w["row"]})
    except Exception:  # noqa: BLE001
        pass
    for kind, label in (("action_items", "要対応"), ("requests", "変更依頼"), ("memos", "メモ")):
        for it in _list_kind(kind, True):
            if it["meta"].get("status") in ("done", "skipped", "closed"):
                add(kind, it["title"] or it["name"], fmt_mtime(it["mtime"]), it["path"], tab=kind, path=it["path"])
    for a in agenda.load():
        if a["status"] == "closed":
            add("agenda", f"{a['meeting']}: {a['topic']}", a.get("last", ""), "workspace/agenda/items.json", tab="agenda")
    for r in reminders.load():
        if r.get("done"):
            add("reminder", r["title"], r.get("done_at") or r["date"], "workspace/reminders.json（✓ 済んだ）", link=r.get("link", ""))
    for snap in _load_acks().values():  # notices you OK'd in the escalation feed
        if isinstance(snap, dict) and snap.get("title"):
            add("notice", snap["title"], str(snap.get("acked_at", "")), "エスカレで OK → 確認済み（workspace/notifications/acks.json）",
                tab=snap.get("tab") or "", path=snap.get("path") or "", link=snap.get("link") or "")
    for q in devreq.load():
        if q["status"] == "done":
            add("devreq", f"{q['id']} {q['text']}", q.get("updated", ""), "workspace/dev/requests.json", tab="devreq")
    rows.sort(key=lambda r: r["when"], reverse=True)
    from collections import Counter

    return {"rows": rows[:limit], "total": len(rows), "by_source": dict(Counter(r["source"] for r in rows))}


def complete_task(body: dict) -> dict:
    """✓ from the task list: routine -> that month's progress; note -> flip □ to ■ in the note file."""
    from . import routines, todo_note

    source = str(body.get("source", ""))
    done = body.get("done", True) is not False
    if source == "routine":
        return routines.set_progress(str(body.get("id", "")), _month_or_current(str(body.get("month", ""))),
                                     "done" if done else "todo", str(body.get("occurrence") or ""))
    if source == "note":
        try:
            return todo_note.set_done(int(body.get("line", -1)), str(body.get("raw", "")), done)
        except todo_note.NoteError as exc:
            raise ValueError(str(exc)) from exc
    if source in ("planner", "wbs"):
        key = str(body.get("key", "")).strip()
        if not key:
            raise ValueError("key がありません")
        data = _load_json_map(PLANNER_DONE_FILE)
        if done:
            data[key] = datetime.now(ZoneInfo(load_fleet().timezone)).date().isoformat()
        else:
            data.pop(key, None)
        _save_json_map(PLANNER_DONE_FILE, data)
        where = "Planner" if source == "planner" else "WBS（Excel）"
        return {"ok": True, "note": f"このアプリ上で完了にしました。{where} 側も完了にしてください" if done else "未完了に戻しました"}
    raise ValueError(f"この出典のタスクは完了にできません: {source}")


def delete_task(body: dict) -> dict:
    """🗑 from the task list. note: remove the line (+ subtasks) from the note file;
    routine: turn the routine off (kept in the routine tab, can be switched back on)."""
    from . import routines, todo_note

    source = str(body.get("source", ""))
    if source == "note":
        try:
            return todo_note.delete_item(int(body.get("line", -1)), str(body.get("raw", "")))
        except todo_note.NoteError as exc:
            raise ValueError(str(exc)) from exc
    if source == "routine":
        rows = routines.load_routines()
        hit = next((r for r in rows if r["id"] == str(body.get("id", ""))), None)
        if hit is None:
            raise ValueError("そのルーティンが見つかりません")
        hit["active"] = False
        routines.save_routines(rows)
        return {"id": hit["id"], "active": False}
    if source in ("planner", "wbs"):  # q154: hidden in this app only; restored from the tasks tab
        key = str(body.get("key", "")).strip()
        if not key:
            raise ValueError("key がありません")
        data = _load_json_map(HIDDEN_TASKS_FILE)
        data[key] = {"title": str(body.get("title", ""))[:200], "source": source,
                     "at": datetime.now(ZoneInfo(load_fleet().timezone)).date().isoformat()}
        _save_json_map(HIDDEN_TASKS_FILE, data)
        return {"ok": True, "hidden": key}
    raise ValueError(f"この出典のタスクは削除できません: {source}")


def set_task_status(body: dict) -> dict:
    """The status chip of a task row: a routine's monthly progress, or this app's own status for the other sources."""
    from . import routines

    status, source = str(body.get("status", "")), str(body.get("source", ""))
    if source == "routine":
        return routines.set_progress(str(body.get("id", "")), _month_or_current(str(body.get("month", ""))), status,
                                     str(body.get("occurrence") or ""))
    key = str(body.get("key", "")).strip()
    if not key:
        raise ValueError("key がありません")
    if status and status not in WORK_STATUSES:
        raise ValueError(f"status は {', '.join(WORK_STATUSES)} のどれか（空で元に戻す）")
    data = _load_json_map(TASK_STATUS_FILE)
    if status and status != "todo":
        data[key] = status
    else:
        data.pop(key, None)
    _save_json_map(TASK_STATUS_FILE, data)
    return {"ok": True, "key": key, "status": status or "todo"}


def hidden_tasks() -> dict:
    return {"items": [{"key": k, **(v if isinstance(v, dict) else {"title": k})} for k, v in _load_json_map(HIDDEN_TASKS_FILE).items()]}


def unhide_task(key: str) -> dict:
    data = _load_json_map(HIDDEN_TASKS_FILE)
    if data.pop(key, None) is None:
        raise ValueError("非表示の一覧にありません")
    _save_json_map(HIDDEN_TASKS_FILE, data)
    return {"ok": True}


def add_note_task(text: str, star: bool) -> dict:
    from . import todo_note

    try:
        return todo_note.add_item(text, star=star)
    except todo_note.NoteError as exc:
        raise ValueError(str(exc)) from exc


def data_sources() -> dict:
    """Where each part of the dashboard comes from (shown in the tabs' detail areas)."""
    from . import todo_note
    from .bizdays import HOLIDAYS_FILE

    def read(path: Path) -> list:
        data = _cached_json(path) if path.exists() else None
        return data if isinstance(data, list) else []

    cfg = load_fleet().ticketing or {}
    return {
        "routine": read(WORKSPACE_DIR / "routine" / "source.json") + [
            {"what": "定義（ダッシュボードの正本）", "kind": "file", "path": str(WORKSPACE_DIR / "routine" / "routines.json")}],
        "holidays": read(HOLIDAYS_FILE.with_name("holidays.source.json")) + [
            {"what": "祝日一覧（ダッシュボードの正本）", "kind": "file", "path": str(HOLIDAYS_FILE)}],
        "tasks": ([{"what": "Planner（起票履歴 × planner_state）", "kind": "folder", "path": str(cfg["base"])}] if cfg.get("base") else [])
                 + ([{"what": "手書き ToDo（□/■/★ で双方向に更新）", "kind": "file", "path": str(todo_note.note_path())}]
                    if todo_note.note_path() else [])
                 + [{"what": "ルーティン", "kind": "file", "path": str(WORKSPACE_DIR / "routine" / "routines.json")}],
        "kihyo": ([{"what": "同期フォルダ", "kind": "folder", "path": str(cfg["base"])}] if cfg.get("base") else [])
                 + [{"what": "手順書（正本）", "kind": "file", "path": p} for p in
                    (load_fleet().agents.get("kihyo").instructions_files if load_fleet().agents.get("kihyo") else [])],
    }


# ---------- Claude assist: context for a "相談" chat (the chat itself is read-only) ----------

def assist_prompt(kind: str, ref: dict) -> dict:
    """Build a self-contained question for the chat panel. Nothing is changed by the assistant."""
    from . import bizdays, routines

    today = datetime.now(ZoneInfo(load_fleet().timezone)).date()
    head = [f"今日: {today.isoformat()}（{bizdays.business_day_index(today) or '休日'} 営業日目）"]
    ups = bizdays.upcoming_holidays(today, 45)
    head.append("今後 45 日の祝日: " + (", ".join(f"{d} {n}" for d, n in ups) or "なし"))
    cal = _cached_json(CALENDAR_JSON) if CALENDAR_JSON.exists() else None
    if isinstance(cal, dict):
        future = [e for e in cal.get("entries") or [] if isinstance(e, dict) and str(e.get("date", "")) >= today.isoformat()
                  and e.get("level") != "remote"]  # working from home is not an absence
        head.append("チームの不在予定（Kintai）: " + ("; ".join(f"{e.get('date')} {e.get('member')} {e.get('kind')}" for e in future[:40]) or "なし"))
    mine = MINE_MD.read_text(encoding="utf-8")[-3000:] if MINE_MD.exists() else "（未登録）"
    head.append("自分の勤怠予定（mine.md）:\n" + mine)

    def task_lines(limit: int = 40) -> str:
        t = unified_tasks()
        return "\n".join(f"- [{x['source']}] {x['title']} / 期日 {x.get('due') or '-'} / 状態 {x['status']}"
                         for x in t["tasks"][:limit]) or "- なし"

    if kind == "task":
        title = str(ref.get("title", ""))[:300]
        notes = "\n".join(f"- {n['ts']} {n['text']}" for n in routines.notes(str(ref.get("key", "")))[-10:]) if ref.get("key") else ""
        body = (f"次のタスクについてアシストしてください。\n\nタスク: {title}\n出典: {ref.get('source')} / 期日: {ref.get('due') or '-'} / "
                f"状態: {ref.get('status')}\n補足: {str(ref.get('memo') or '')[:800]}\n作業メモ:\n{notes or '- なし'}\n\n"
                "お願い: ①次の一手（具体的に・30 分で終わる単位）②関係者への返答・連絡文の案 ③完了にしてよいかの判断と、"
                "Planner に追記するクローズ文の案（📝/🔴 の書式）④締切までの営業日と、他のタスク・不在予定とのぶつかり。")
    elif kind == "notice" and ref.get("kind") == "reminder":
        body = (f"次のリマインドは、自分が関係者に催促する立場のものです。送る文面を整えてください。\n\n内容: {str(ref.get('title', ''))[:300]}\n"
                f"リンク: {str(ref.get('link') or '')[:500]}\n補足: {str(ref.get('detail') or '')[:800]}\n今の文面案:\n{str(ref.get('draft') or '')[:1500]}\n\n"
                "お願い: ①Teams のチャネル投稿用（短く・柔らかく）②個別にメンションで送る用 ③締切を過ぎた場合の再催促用 の 3 案。"
                "相手を責めない言い回しで、リンクはそのまま残してください。最後に「こちらでいかがでしょう？」と確認してください。")
    elif kind == "notice" and ref.get("kind") == "overtime":
        act = today_activity(today)
        body = ("今日の残業申請の理由を提案してください。理由は「〇〇の対応のため」の形で、1 行・30 字以内。\n\n今日の動き:\n"
                + ("\n".join("- " + x for x in act["lines"]) or "- 記録なし")
                + "\n\n未完了のタスク:\n" + task_lines(20)
                + "\n\nお願い: ①今日の動きの要約（3 行まで）②理由の案を 3 つ（一番それらしいものを先頭に）③そのまま貼れる申請文（下の今の文面の理由だけ差し替え）。"
                  "社外秘の具体名は避け、案件名程度にとどめてください。\n今の文面:\n" + str(ref.get("draft") or "")[:800])
    elif kind == "notice":
        body = (f"エスカレ欄の次の通知について判断材料と推奨を出してください。\n\n種類: {ref.get('kind')}\n内容: {str(ref.get('title', ''))[:500]}\n"
                f"詳細: {str(ref.get('detail') or '')[:2000]}\n\n"
                "お願い: ①何を判断すべきか ②推奨（起票する/しない、どの既存カードに寄せるか、誰に確認するか）③そのまま送れる返答・クローズ文の案。")
    elif kind == "overall":
        notices = notifications()["items"][:30]
        body = ("ダッシュボード全体を見て、総合的にアシストしてください。\n\n未確認の通知:\n"
                + ("\n".join(f"- {n['kind']}: {n['title']}" for n in notices) or "- なし")
                + "\n\n未完了のタスク:\n" + task_lines()
                + "\n\nお願い: ①今日やるべき順番（理由つき、上位 5 件）②返答・クローズ文の案が必要なもの ③期限切れ・詰まりの解消策 "
                  "④休暇の提案（締切・ルーティンの実施枠・チームの不在かぶり・祝日を踏まえて、休みを取りやすい日と避けるべき日）。")
    else:
        raise ValueError("kind は task / notice / overall")
    from . import projects

    if projects.prompt_block():  # q076: always ground project work in the registered folders, cite paths
        body += ("\n\nプロジェクトに関わる内容なら、下の参照フォルダを先に調べ、根拠のファイルをフルパスで引用してください。\n"
                 + projects.prompt_block())
    return {"title": {"task": "🤖 タスク: ", "notice": "🤖 通知: ", "overall": "🤖 総合アシスト "}[kind]
            + (str(ref.get("title", ""))[:30] if kind != "overall" else today.isoformat()),
            "prompt": body + "\n\n--- 参考情報 ---\n" + "\n".join(head)}


# ---------- profile, run-all, task due dates, memo history ----------

def save_profile(name: str, signature: str) -> dict:
    """Edit owner.name / owner.signature in config/fleet.yaml in place (keeps comments and layout)."""
    name, signature = name.strip(), signature.strip()
    if not name:
        raise ValueError("名前を入力してください")
    path = ROOT / "config" / "fleet.yaml"
    if not path.exists():
        raise ValueError("config/fleet.yaml がありません（python -m nakama init）")
    lines = path.read_text(encoding="utf-8").splitlines()
    try:
        start = lines.index("owner:")
    except ValueError as exc:
        raise ValueError("fleet.yaml に owner: がありません") from exc
    quote = lambda v: '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"'
    done = set()
    for i in range(start + 1, len(lines)):
        if lines[i] and not lines[i].startswith((" ", "\t")):
            break  # end of the owner block
        for key, value in (("name", name), ("signature", signature)):
            if lines[i].lstrip().startswith(f"{key}:") and key not in done:
                indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
                comment = lines[i].split(" #", 1)[1] if " #" in lines[i] else ""
                lines[i] = f"{indent}{key}: {quote(value)}" + (f"  #{comment}" if comment else "")
                done.add(key)
    text = "\n".join(lines) + "\n"
    _validate_setting("config/fleet.yaml", text)
    path.write_text(text, encoding="utf-8")
    return {"ok": True, "updated": sorted(done)}


RUN_ALL_SKIP = {"kihyo"}  # creates Planner tickets: never as part of a bulk run


def start_run_all() -> dict:
    fleet = load_fleet()
    names = [n for n, s in fleet.agents.items() if s.enabled and n not in RUN_ALL_SKIP and not _is_running(n)]
    if not names:
        raise ValueError("実行できるエージェントがありません")
    with _spawn_lock:
        _spawned["_all"] = spawn_nakama(["run-all", *names])
    return {"started": names, "skipped": sorted(RUN_ALL_SKIP & set(fleet.agents))}


def set_task_due(body: dict) -> dict:
    from . import routines, todo_note

    source, due = str(body.get("source", "")), str(body.get("due", ""))
    if source == "routine":
        return routines.set_due_override(str(body.get("id", "")), _month_or_current(str(body.get("month", ""))), due)
    if source == "note":
        try:
            return todo_note.set_due(int(body.get("line", -1)), str(body.get("raw", "")), due)
        except todo_note.NoteError as exc:
            raise ValueError(str(exc)) from exc
    if source == "planner":
        # PA cannot update a card's due date, so Nakama keeps its own date and reminds the owner to fix Planner too
        key = str(body.get("key", ""))
        if not key:
            raise ValueError("key がありません")
        data = _load_planner_due()
        if due:
            date.fromisoformat(due)
            data[key] = due
        else:
            data.pop(key, None)
        PLANNER_DUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        PLANNER_DUE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"ok": True, "due": due, "note": "ダッシュボード上の期日を変えました。Planner 側も直してください"}
    if source == "wbs":
        from .work import wbs

        try:
            r = wbs.stage(str(body.get("wbs_file", "")), str(body.get("wbs_sheet", "")), int(body.get("wbs_row", 0)), "end", due,
                          expected_no=str(body.get("wbs_no", "")))
        except wbs.WbsError as exc:
            raise ValueError(str(exc)) from exc
        _ttl_cache.pop(("wbs-mine",), None)
        return {"ok": True, "due": due, "staged": r, "note": "WBS の終了予定に反映待ちで記録しました（Excel へは WBS タブの転記で）"}
    raise ValueError(f"この出典の期日は変えられません: {source}")


PLANNER_DUE_FILE = WORKSPACE_DIR / "tasks" / "planner_due.json"


def _load_planner_due() -> dict:
    try:
        return json.loads(PLANNER_DUE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def memo_history() -> dict:
    """Every memo with where it went: Kikitori's routes, actions taken, and requests that cite it."""
    from . import devreq

    applied = _load_applied()
    reqs = devreq.load()
    rows = []
    for p in sorted(MEMOS_DIR.glob("*.md"), reverse=True)[:300]:
        text = p.read_text(encoding="utf-8")
        meta = _front_matter(text)
        stem = p.stem
        created = meta.get("created", "")[:16].replace("T", " ")
        sug = _cached_json(SUGGEST_DIR / f"{stem}.json") if (SUGGEST_DIR / f"{stem}.json").exists() else None
        routes = [str(x.get("route")) for x in (sug or {}).get("items") or [] if isinstance(x, dict)] if isinstance(sug, dict) else []
        went = []
        for idx, a in (applied.get(stem) or {}).items():
            route = routes[int(idx)] if idx.isdigit() and int(idx) < len(routes) else ""
            went.append({"route": route, "action": a.get("action"), "job": a.get("job", ""), "path": a.get("path", ""), "at": a.get("at", "")})
        cites = [{"id": r["id"], "status": r["status"], "text": r["text"]} for r in reqs
                 if f"メモ {stem}" in (r.get("note") or "")]  # requests cite memos by their id (file name)
        rows.append({"memo": stem, "created": created, "status": meta.get("status", "new"), "route": meta.get("route", ""),
                     "title": _title(text, meta), "routes": routes, "went": went, "requests": cites})
    return {"rows": rows}


# ---------- decks (Tensaku) + agenda ----------

def deck_job(kind: str, meeting: str, path: str = "") -> dict:
    """Prepare extracts and start Tensaku (learn = style guide + carry-over proposals, review = one deck)."""
    from .work import decks

    if _is_running("tensaku"):
        raise ValueError("Tensaku は実行中です。終わってからもう一度どうぞ")
    m = decks.meeting(meeting)
    slug = decks.slug(meeting)
    if kind == "learn":
        files = decks.extract(meeting)
        extra = (f"## 学習モード（定例: {meeting}）\n- 過去の資料の抜き出し（新しい順）: " + ", ".join(f"`{f}`" for f in files)
                 + f"\n- スタイルガイド: `knowledge/decks/{slug}-style.md` を作成・更新する\n"
                 f"- 持ち越しの候補は `workspace/agenda/suggestions/` に書く（定例名は「{meeting}」）")
    elif kind == "review":
        found = decks.list_decks(meeting)
        if not path and not found:
            raise ValueError("この定例のフォルダに資料がありません")
        target = path or str(found[0])
        review = decks.extract_file(target)
        refs = decks.extract(meeting, 3)
        extra = (f"## 添削モード（定例: {meeting}）\n- 添削する資料: `{review}`（元ファイル: {target}）\n"
                 f"- スタイルガイド: `knowledge/decks/{slug}-style.md`（無ければ過去の資料から直接判断）\n"
                 "- 比較用の過去の資料: " + ", ".join(f"`{f}`" for f in refs if f != review)
                 + "\n- 結果は `workspace/decks/reviews/` に書く")
    else:
        raise ValueError("kind は learn / review")
    with _spawn_lock:
        _spawned["tensaku"] = spawn_agent("tensaku", force=True, extra_args=["--extra", extra])
    return {"started": kind, "meeting": m["name"]}


# ---------- slide requests (Zuhan): "make this slide" from the dashboard ----------
SLIDEREQ_DIR = WORKSPACE_DIR / "slidereq"


def slidereq_start(body: dict) -> dict:
    """A slide request: the job folder + Zuhan started on it (a separate file; the deck is only read)."""
    from .helpers import slides

    text = str(body.get("text") or "").strip()
    if not text:
        raise ValueError("作ってほしいスライドの内容を書いてください")
    if _is_running("zuhan"):
        raise ValueError("Zuhan は別の依頼を作成中です。終わってからもう一度どうぞ")
    deck = str(slides._deck(str(body.get("deck") or "")))  # only decks of the meeting folders
    model = int(body.get("model_slide") or 0)
    sources = [str(x).strip() for x in body.get("sources") or [] if str(x).strip()][:10]
    pasted = str(body.get("pasted") or "")[:20000]
    meeting = str(body.get("meeting") or "")
    now = datetime.now(ZoneInfo(load_fleet().timezone))
    job = now.strftime("%Y%m%d-%H%M%S")
    d = SLIDEREQ_DIR / job
    d.mkdir(parents=True)
    req = {"job": job, "created": now.isoformat(timespec="seconds"), "text": text, "deck": deck, "model_slide": model,
           "sources": sources, "meeting": meeting, "out_name": str(body.get("out_name") or "").strip()[:80]}
    (d / "request.json").write_text(json.dumps(req, ensure_ascii=False, indent=1), encoding="utf-8")
    if pasted:
        (d / "pasted.md").write_text(pasted, encoding="utf-8")
    rel = f"workspace/slidereq/{job}"
    extra = (f"## スライド作成の依頼 {job}（この節が最優先）\n"
             f"- ジョブのフォルダ: `{rel}`（`job` 引数には \"{job}\" を渡す）\n"
             f"- 依頼: {text}\n"
             f"- 手本の資料: `{deck}`" + (f"（手本スライド: {model} 枚目）" if model else "（手本スライドは資料の中から選ぶ）") + "\n"
             + (f"- 元データ（ファイル）: " + ", ".join(f"`{x}`" for x in sources) + "\n" if sources else "")
             + (f"- 元データ（貼り付け）: `{rel}/pasted.md`\n" if pasted else "")
             + (f"- 添削に使う定例名: {meeting}\n" if meeting else "")
             + (f"- 出力ファイル名: {req['out_name']}\n" if req["out_name"] else "")
             + f"- 最後に `{rel}/report.md` を書く。")
    with _spawn_lock:
        _spawned["zuhan"] = spawn_agent("zuhan", force=True, extra_args=["--extra", extra])
    return {"job": job}


def slidereq_list() -> dict:
    jobs = []
    running = _is_running("zuhan")
    dirs = sorted((p for p in SLIDEREQ_DIR.iterdir() if p.is_dir()), reverse=True)[:20] if SLIDEREQ_DIR.exists() else []
    for i, d in enumerate(dirs):
        req = _cached_json(d / "request.json") or {}
        report = (d / "report.md").read_text(encoding="utf-8") if (d / "report.md").exists() else ""
        result = _cached_json(d / "result.json") or {}
        status = "done" if report else ("running" if running and i == 0 else "stopped")
        jobs.append({"job": d.name, "request": req, "status": status, "report": report[:20000],
                     "out": result.get("out", ""), "pngs": sorted(p.name for p in d.glob("*.png"))[-6:]})
    from .helpers import slides
    from .work import deckprep, wbs as wbs_tab

    try:
        decks = slides.find_decks(30).splitlines()
    except Exception:  # noqa: BLE001 - an unreachable share: no list
        decks = []
    return {"running": running, "jobs": jobs, "decks": [x for x in decks if x.endswith(".pptx")],
            "meetings": [str(s.get("name") or "") for s in deckprep.specs()],
            "wbs": [str(p) for p in wbs_tab.discover()]}


def slidereq_file(job: str, name: str) -> tuple[bytes, str]:
    p = (SLIDEREQ_DIR / Path(job).name / Path(name).name)
    if p.suffix.lower() != ".png" or not p.is_file():
        raise FileNotFoundError(name)
    return p.read_bytes(), "image/png"


# ---------- morning brief (Asa) ----------
BRIEF_DIR = WORKSPACE_DIR / "brief"


def brief_material() -> str:
    """Everything Asa needs, prepared by Nakama (the agent cannot reach the synced folders itself)."""
    from .work import agenda

    base = assist_prompt("overall", {})["prompt"]
    carry = [f"- {i['meeting']}: {i['topic']}（{i['status']}・次: {i.get('next_action') or '-'}）"
             for i in agenda.load() if i["status"] != "closed"][:30]
    nl = chr(10)
    today = datetime.now(ZoneInfo(load_fleet().timezone)).date().isoformat()
    return (f"## Asa への材料（Nakama が作成）{nl}{base}{nl}{nl}## 定例の持ち越し課題{nl}"
            + (nl.join(carry) or "- なし") + f"{nl}{nl}出力: `workspace/brief/{today}.md`")


def retro_material() -> str:
    """Nokori's 1 日の振り返り: today's done items, hours, memos and what is still open (prepared by Nakama)."""
    nl = chr(10)
    today = datetime.now(ZoneInfo(load_fleet().timezone)).date().isoformat()
    parts = [f"## Nokori への振り返りの材料（Nakama が作成・{today}）"]
    try:
        done = [r for r in completed_index()["rows"] if str(r.get("when", "")).startswith(today)]
        parts.append("### 今日完了したもの" + nl + (nl.join(f"- {r['title']}（{r['where']}）" for r in done[:40]) or "- なし"))
    except Exception as exc:  # noqa: BLE001 - one missing source must not stop the review
        parts.append(f"### 今日完了したもの{nl}- 読めませんでした: {exc}")
    if spaces.has("work"):
        try:
            from .work import workplan

            rows = [r for r in workplan.load()["rows"] if r["date"] == today]
            parts.append("### 今日の稼働（見込 / 実績 h）" + nl + (nl.join(
                f"- {r['task']}: {r.get('content', '')}（{r['plan']} / {r['actual']}）" for r in rows) or "- 記録なし"))
        except Exception as exc:  # noqa: BLE001
            parts.append(f"### 今日の稼働{nl}- 読めませんでした: {exc}")
    memos = [p for p in sorted(MEMOS_DIR.glob(today.replace("-", "") + "-*.md"))]
    parts.append("### 今日のメモ" + nl + (nl.join(f"- workspace/memos/{p.name}" for p in memos) or "- なし"))
    try:
        parts.append("### まだ残っているもの（タスク・要対応など）" + nl + assist_prompt("overall", {})["prompt"])
    except Exception as exc:  # noqa: BLE001
        parts.append(f"### まだ残っているもの{nl}- 読めませんでした: {exc}")
    parts.append(f"出力: `workspace/reports/retro-{today}.md` と要対応 `workspace/action_items/{today}-nokori-retro.md`")
    return (nl + nl).join(parts)


def latest_brief() -> dict:
    files = sorted(BRIEF_DIR.glob("*.md"), reverse=True)
    if not files:
        return {"date": "", "content": ""}
    return {"date": files[0].stem, "content": files[0].read_text(encoding="utf-8")[:20000]}


# ---------- chat side panel ----------
_chat_procs: dict[str, subprocess.Popen] = {}


def _chat_running(chat_id: str) -> bool:
    proc = _chat_procs.get(chat_id)
    if proc and proc.poll() is None:
        return True
    lock = LOCK_DIR / f"{chat.lock_name(chat_id)}.lock" if chat.CHAT_ID_RE.fullmatch(chat_id or "") else None
    return bool(lock and lock.exists() and time.time() - lock.stat().st_mtime < STALE_LOCK_SECONDS)


def send_chat(chat_id: str, text: str) -> dict:
    if _chat_running(chat_id):
        raise ValueError("前の質問に回答中です。終わってから送ってください")
    chat.add_user_message(chat_id, text)
    with _spawn_lock:
        _chat_procs[chat_id] = spawn_nakama(["chat-turn", chat_id])
    return {"ok": True}


# ---------- memo routing (Kikitori suggests, the owner clicks) ----------
MEMOS_DIR = WORKSPACE_DIR / "memos"
SUGGEST_DIR = WORKSPACE_DIR / "kikitori" / "suggestions"
APPLIED_FILE = WORKSPACE_DIR / "kikitori" / "applied.json"
MEMO_STEM_RE = re.compile(r"\d{8}-\d{6}")
ROUTES = ("task", "attendance", "knowledge", "reminder", "keep")
ATT_KINDS = ("有休", "午前休", "午後休", "時間変更", "早退", "研修", "その他")


def _load_applied() -> dict[str, dict]:
    data = _cached_json(APPLIED_FILE) if APPLIED_FILE.exists() else None
    return data if isinstance(data, dict) else {}


def memo_detail(stem: str) -> dict:
    if not MEMO_STEM_RE.fullmatch(stem or ""):
        raise ValueError("bad memo id")
    path = MEMOS_DIR / f"{stem}.md"
    if not path.exists():
        raise FileNotFoundError(stem)
    text = path.read_text(encoding="utf-8")
    sug = _cached_json(SUGGEST_DIR / f"{stem}.json") if (SUGGEST_DIR / f"{stem}.json").exists() else None
    items = []
    for x in (sug or {}).get("items") or [] if isinstance(sug, dict) else []:
        if isinstance(x, dict) and x.get("route") in ROUTES:  # agent output is untrusted: keep known shapes only
            items.append({k: str(x.get(k) or "") for k in
                          ("route", "summary", "text", "who", "name", "date", "kind", "hours", "request", "link")})
    return {"memo": stem, "meta": _front_matter(text), "body": re.sub(r"^---\r?\n.*?\r?\n---\r?\n?", "", text, count=1, flags=re.S),
            "items": items, "applied": _load_applied().get(stem, {}), "has_suggestions": sug is not None}


def apply_memo_item(stem: str, index: int, action: str) -> dict:
    """Run one Kikitori suggestion (or dismiss it). Every action goes through the normal, validated paths."""
    detail = memo_detail(stem)
    if not 0 <= index < len(detail["items"]):
        raise ValueError("bad item index")
    key = str(index)
    if key in detail["applied"]:
        raise ValueError("この提案は処理済みです")
    item = detail["items"][index]
    result: dict[str, Any] = {"action": action}
    if action == "apply":
        route = item["route"]
        if route == "task":
            result["job"] = start_manual_job("text", text=item["text"] or item["summary"])["job"]  # still needs approval
        elif route == "attendance":
            if item["kind"] not in ATT_KINDS:
                raise ValueError(f"種別が不正: {item['kind']}")
            if item["who"] == "self":
                result["path"] = add_my_attendance(item["date"], item["kind"], item["hours"], "")
            else:
                datetime.strptime(item["date"], "%Y-%m-%d")  # raises ValueError on a bad date
                line = f"{item['name']} {item['date']} {item['kind']} {item['hours']}".strip()
                result["path"] = save_paste("memo", line)
        elif route == "reminder":
            from . import reminders
            result["path"] = "reminder " + reminders.add(item["date"], item["summary"], item.get("link", ""), f"メモ {stem} より")["id"]
        elif route == "knowledge":
            result["path"] = create_request(f"{item['request'] or item['summary']}\n\n（メモ {stem} より）")
    elif action != "dismiss":
        raise ValueError("action は apply か dismiss")
    applied = _load_applied()
    applied.setdefault(stem, {})[key] = result | {"at": datetime.now().isoformat(timespec="seconds")}
    APPLIED_FILE.parent.mkdir(parents=True, exist_ok=True)
    APPLIED_FILE.write_text(json.dumps(applied, ensure_ascii=False, indent=1), encoding="utf-8")
    if len(applied[stem]) >= len(detail["items"]):  # every suggestion handled -> the memo is done
        set_status(f"workspace/memos/{stem}.md", "done")
    return result


# ---------- notifications (right-hand column of the dashboard) ----------
DECISIONS_DIR = WORKSPACE_DIR / "kihyo" / "decisions"
ACKS_FILE = WORKSPACE_DIR / "notifications" / "acks.json"
MAX_DECISION_FILES = 6  # ~3 days of am/pm cycles


def _load_acks() -> dict[str, str]:
    try:
        data = json.loads(ACKS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _prompt_section(text: str) -> str:
    """The part of a prompt note under '## プロンプト' (up to the next '## ' heading); whole text if absent."""
    m = re.search(r"^##\s*プロンプト\s*$(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    body = m.group(1) if m else text
    return body.strip().strip("＋+").strip()


def _meeting_prompt_path(idx: int) -> Path:
    rows = [mp for mp in load_fleet().meeting_prompts if isinstance(mp, dict)]
    if not 0 <= idx < len(rows) or not str(rows[idx].get("note") or ""):
        raise ValueError("そのプロンプトは設定されていません（fleet.yaml の meeting_prompts）")
    return Path(str(rows[idx]["note"]))


def meeting_prompts_list() -> dict:
    """Prompt notes for recurring meetings, readable any time (not only inside the reminder window)."""
    out = []
    for i, mp in enumerate(mp for mp in load_fleet().meeting_prompts if isinstance(mp, dict)):
        note = Path(str(mp.get("note") or ""))
        row = {"idx": i, "name": str(mp.get("name") or "定例"), "from": str(mp.get("from", "")),
               "until": str(mp.get("until", "")), "path": str(note), "text": "", "prompt": "", "mtime": 0, "error": "",
               "obsidian": f"obsidian://open?path={url_quote(str(note))}" if note.name else ""}
        try:
            row["text"] = note.read_text(encoding="utf-8")
            row["prompt"], row["mtime"] = _prompt_section(row["text"]), note.stat().st_mtime
        except OSError as exc:
            row["error"] = f"ノートを読めません: {exc}"
        out.append(row)
    return {"prompts": out}


def save_meeting_prompt(idx: int, text: str, mtime: float) -> dict:
    """Write back an edited prompt note; refuse if Obsidian saved it in the meantime."""
    note = _meeting_prompt_path(idx)
    if mtime and note.exists() and abs(note.stat().st_mtime - mtime) > 0.001:
        raise ValueError("Obsidian 側で先に保存されています。再読み込みしてから直してください")
    note.write_text(text, encoding="utf-8")
    return {"mtime": note.stat().st_mtime, "prompt": _prompt_section(text)}


def _meeting_prompt_notices(add, now) -> None:
    """q127: around each recurring meeting, remind to take AI minutes and show the prompt note (copyable)."""
    hm = now.strftime("%H:%M")
    for mp in load_fleet().meeting_prompts:
        if not isinstance(mp, dict) or not (str(mp.get("from", "")) <= hm < str(mp.get("until", ""))):
            continue
        name, note = str(mp.get("name") or "定例"), Path(str(mp.get("note") or ""))
        try:
            prompt = _prompt_section(note.read_text(encoding="utf-8"))
        except OSError as exc:
            prompt = f"(プロンプトのノートを読めません: {exc})"
        link = f"obsidian://open?path={url_quote(str(note))}" if mp.get("obsidian", True) and note.name else ""
        add("meeting", f"{name}の AI 議事メモを取りましょう 📝", key=f"meeting-{name}-{now.date().isoformat()}",
            when=now.isoformat(timespec="minutes"), group="リマインド", link=link, tab="prompts",
            detail=f"会議が終わったら Copilot にこのプロンプトを貼って議事メモを作り、OneNote に保存（起票の入力になります）。元ノート: {note}",
            draft=prompt[:4000])


def today_activity(today) -> dict:
    """q133: what happened today (task work notes, chat questions, WBS meeting memos, tasks due today),
    used to suggest a short overtime reason. Code only: no Claude call."""
    from . import chat, routines
    from .work import wbs

    iso, lines, topics, note_topics = today.isoformat(), [], [], []
    for path in sorted(routines.NOTES_DIR.glob("*.jsonl")):
        for row in routines.notes(path.stem):
            if str(row.get("ts", "")).startswith(iso):
                title = str(row.get("title") or "").strip()
                lines.append(f"作業メモ{f'「{title}」' if title else ''}: {str(row.get('text', '')).splitlines()[0][:120]}")
                if title:
                    note_topics.append(title)
    for meta in chat.list_chats()[:40]:
        try:
            log_path = chat._paths(str(meta.get("id")))[1]
            events = [json.loads(x) for x in log_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        except (OSError, ValueError):
            continue
        for ev in events:
            if ev.get("type") == "user" and str(ev.get("ts", "")).startswith(iso):
                lines.append("チャット: " + str(ev.get("text", "")).strip().splitlines()[0][:100])
    try:
        for path in wbs.discover():
            memo = path.with_name(f"{path.stem}_会議メモ.md")
            if memo.exists():
                body = memo.read_text(encoding="utf-8")
                part = body.split(f"## {iso}", 1)[1].split("\n## ", 1)[0] if f"## {iso}" in body else ""
                lines += [f"会議メモ（{path.stem}）: {x.lstrip('- ').strip()[:120]}" for x in part.splitlines() if x.strip()]
                if part.strip():
                    topics.insert(0, path.stem.replace("_WBS", ""))
    except Exception:  # noqa: BLE001 - suggestions only
        pass
    try:
        tasks = _ttl(("notif-tasks", iso), 300, lambda: unified_tasks())["tasks"]
    except Exception:  # noqa: BLE001
        tasks = []
    hot = [x for x in tasks if x["status"] not in ("done", "skip") and (x.get("star") or (x.get("due") and x["due"] <= iso))]
    lines += [f"タスク（{'期限切れ' if x.get('due') and x['due'] < iso else '今日' if x.get('due') == iso else '★'}）: {x['title'][:80]}" for x in hot[:8]]
    # priority: today's WBS meeting memo > ★ tasks > due today / overdue > today's work notes
    topics += [x.get("text") or x["title"] for x in sorted(hot, key=lambda x: not x.get("star"))] + note_topics
    topics = [re.sub(r"\s*📅\s*\S+", "", s or "").strip() for s in topics]  # drop the note's due marker
    topic = next((s for s in topics if s), "〇〇")
    return {"lines": lines[:40], "reason": f"{topic[:40]}の対応のため"}


def _more_notices(add, today, samples: bool) -> None:
    """Things that need you but no agent reports: overdue / due-today tasks, drafts waiting for review,
    memo routing suggestions not yet applied, agent runs that failed today, WBS problems.
    Counts are part of the key, so an OK'd summary comes back when something new is added."""
    iso = today.isoformat()
    try:
        tasks = _ttl(("notif-tasks", iso), 300, lambda: unified_tasks())["tasks"]
    except Exception:  # noqa: BLE001 - the feed must never fail because one source did
        tasks = []
    live = [t for t in tasks if t["status"] not in ("done", "skip") and t.get("due")]
    for kind, rows, label in (("overdue", [t for t in live if t["due"] < iso], "期限切れのタスク"),
                              ("duetoday", [t for t in live if t["due"] == iso], "今日が期日のタスク")):
        if rows:
            add(kind, f"{label} {len(rows)} 件", key=f"{kind}-{iso}-{len(rows)}", when=iso, tab="tasks", group="タスク",
                extra=[{"title": t["title"], "detail": t["due"], "link": t.get("link") or ""} for t in rows[:15]])
    drafts = [d for d in _list_kind("drafts", samples) if d["meta"].get("status") not in DRAFT_CLOSED]
    if drafts:
        add("draft", f"レビュー待ちの下書き {len(drafts)} 件", key=f"drafts-{len(drafts)}-{max(d['mtime'] for d in drafts):.0f}",
            when=fmt_mtime(max(d["mtime"] for d in drafts)), tab="drafts", group="下書き・メモ",
            extra=[{"title": d["title"] or d["name"], "detail": fmt_mtime(d["mtime"]), "link": ""} for d in drafts[:10]])
    applied, memos = _load_applied(), []
    for f in sorted(SUGGEST_DIR.glob("*.json"), reverse=True)[:30] if SUGGEST_DIR.exists() else []:
        sug = _cached_json(f)
        n = len([x for x in (sug or {}).get("items") or [] if isinstance(x, dict)]) if isinstance(sug, dict) else 0
        left = n - len(applied.get(f.stem) or {})
        if left > 0 and (MEMOS_DIR / f"{f.stem}.md").exists():
            text = (MEMOS_DIR / f"{f.stem}.md").read_text(encoding="utf-8")
            memos.append({"title": _title(text, _front_matter(text))[:60], "detail": f"{f.stem}・案 {left} 件", "link": ""})
    if memos:  # one row: memo suggestions are low-urgency and can be many
        add("memo", f"メモの振り分け案が未処理 {len(memos)} 件", key=f"memo-{len(memos)}-{memos[0]['detail']}", when=iso, tab="memos",
            group="下書き・メモ", extra=memos, detail="Kikitori の提案です。メモタブで、実行するものだけボタンを押してください（不要なら「不要」）。")
    for agent, run in _last_runs().items():
        if run.get("error") and run.get("ts", "").startswith(iso):
            add("agent_error", f"{agent} の実行が失敗（{run['ts'][11:16]}）", key=f"err-{agent}-{run['ts']}", when=run["ts"],
                tab="logs", group="エージェント", detail="ログタブで原因を確認し、必要なら「今すぐ実行」でやり直してください。")
    try:
        from .work import wbs

        ov = _ttl(("notif-wbs", iso), 300, lambda: wbs.overview(today))
        for f in ov["files"]:
            if f["deadline"] and f["finish"] and f["finish"] > f["deadline"]:
                add("wbs", f"WBS {f['name']}: 期限 {f['deadline']} を超える見込み（{f['finish']}）", key=f"wbs-over-{f['id']}-{f['finish']}",
                    when=iso, tab="wbs", group="WBS", detail=f"残り {f['remaining_effort']} 人日・余裕 {f['slack']} 日（先行関係からの推定）")
        bad = [p for p in ov["pending"] if p.get("error")]
        if bad:
            add("wbs", f"WBS の Excel 転記に失敗 {len(bad)} 件", key=f"wbs-err-{len(bad)}-{bad[-1]['at']}", when=bad[-1]["at"], tab="wbs",
                group="WBS", extra=[{"title": f"{p['file_name']} {p['no']}", "detail": p["error"], "link": ""} for p in bad[:10]])
    except Exception:  # noqa: BLE001
        pass
    try:  # scheduled ops scripts: the message is ready to send (or the run failed)
        from . import scripts

        for a in scripts.auto_runs():
            s, r = a["spec"], a["run"]
            when = str(r.get("finished") or r.get("started") or "")[:16]
            checks = "\n".join("□ " + c for c in (s.get("checklist") or []))
            if r.get("failed") or not r.get("message"):
                add("script", f"{s.get('name') or s['id']}: 自動実行が失敗（{when[5:].replace('T', ' ')}）", key=f"auto-{s['id']}-{r['run']}",
                    when=when, tab="routine", group="おしらせ",
                    detail=(str(r.get("stderr") or "")[-600:] or "出力がありません") + "\nルーティンの 🛠 カードから「▶ 実行」でやり直せます。")
            else:
                add("script", f"{s.get('name') or s['id']}: 送る文面ができました（{when[5:].replace('T', ' ')} 自動実行）",
                    key=f"auto-{s['id']}-{r['run']}", when=when, tab="routine", group="おしらせ", draft=r["message"],
                    detail=("送る前の確認:\n" + checks) if checks else "文面をコピーして、自分のメーラー / Teams から送ってください。")
    except Exception:  # noqa: BLE001
        pass
    try:  # q116: ask for this month's budget before the ops script is run
        from . import scripts

        for x in scripts.listing():
            missing = [e for e in x["envs"] if e not in x["plans"]]
            if x["routine"] and missing:
                add("script", f"{x['name']}: {x['month']} の計画値（予算）が未入力（{'・'.join(missing)}）", key=f"plan-{x['id']}-{x['month']}",
                    when=iso, tab="routine", group="おしらせ",
                    detail="ルーティンの該当ルーチンを開き、🛠 カードの計画値に入れて保存すると、文案の $XXXXX と内着地/超過が埋まります。")
    except Exception:  # noqa: BLE001
        pass


def recent_handled(limit: int = 12) -> dict:
    """What left the escalation feed recently and where it went (OK'd notices + finished items)."""
    rows = [r for r in completed_index(400)["rows"] if r["source"] in ("notice", "reminder", "action_items", "memos")]
    return {"rows": rows[:limit]}


def ack_notifications(ids: list[str]) -> int:
    """Mark notifications as seen ("OK") and keep a snapshot of what was acknowledged.

    The snapshot means an OK'd item stays viewable ("確認済みも表示") even after its source
    decision file has rolled out of the feed window.
    """
    acks = _load_acks()
    now = datetime.now().isoformat(timespec="seconds")
    current = {i["id"]: i for i in notifications(include_acked=True)["items"]}
    for nid in ids:
        if isinstance(nid, str) and re.fullmatch(r"[0-9a-f]{16}", nid):
            item = current.get(nid, {})
            acks[nid] = {"acked_at": now, **{k: item.get(k) for k in
                         ("kind", "title", "group", "when", "detail", "link", "tab", "path", "extra") if k in item}}
    ACKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ACKS_FILE.write_text(json.dumps(acks, indent=1), encoding="utf-8")
    return len(acks)


def _nid(*parts: str) -> str:
    import hashlib

    return hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


_task_url_memo: dict = {}


def _task_link(task_id: str) -> str:
    """Planner URL from `ticketing.task_url` (a copied task link with the id replaced by {id}).
    The template is re-read at most every 5 s: this runs once per task row (150+ load_fleet calls was ~2 s)."""
    if time.time() - _task_url_memo.get("at", 0) > 5:
        _task_url_memo.update(at=time.time(), url=str((load_fleet().ticketing or {}).get("task_url") or ""))
    template = _task_url_memo["url"]
    return template.replace("{id}", task_id) if task_id and "{id}" in template else ""


def _state_index() -> dict[str, dict]:
    """Normalised title -> planner_state card of the latest export (for links and status)."""
    base = (load_fleet().ticketing or {}).get("base")
    f = _latest_planner_state(Path(base).expanduser()) if base else None
    return {_norm_title(s.get("title")): s for s in (_cached_json(f) or []) if isinstance(s, dict)} if f else {}


def fmt_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M")


def notifications(include_acked: bool = False, samples: bool = True) -> dict:
    acks = _load_acks()
    state = _state_index()

    def link_for_title(title: str) -> str:
        return _task_link(str((state.get(_norm_title(title)) or {}).get("id") or ""))

    items: list[dict] = []
    at_work = spaces.has("work")

    def add(kind: str, title: str, *, key: str, when: str = "", detail: str = "", link: str = "",
            tab: str = "", path: str = "", group: str = "", extra: list | None = None, draft: str = "") -> None:
        if kind in spaces.WORK_NOTICES and not at_work:
            return
        nid = _nid(kind, key, title)
        items.append({"id": nid, "kind": kind, "title": title, "when": when, "detail": detail, "link": link,
                      "tab": tab, "path": path, "group": group, "extra": extra or [], "acked": nid in acks, "draft": draft})

    files = sorted(DECISIONS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_DECISION_FILES]
    for f in files:
        d = _cached_json(f)
        if not isinstance(d, dict):
            continue
        group = f"Kihyo {d.get('date', '')} {d.get('cycle', '')}".strip()
        when = str(d.get("generated_at") or "")[:16]

        def lst(k: str) -> list[dict]:  # agent output is untrusted: normalise to a list of dicts
            v = d.get(k)
            if not isinstance(v, list):
                return []
            return [x if isinstance(x, dict) else {"title": str(x)} for x in v if isinstance(x, (dict, str))]

        if d.get("outcome") == "escalated":
            add("escalated", str(d.get("message") or "ソース不足で起票を見送り"), key=f.name, when=when, group=group, tab="kihyo",
                detail="議事メモが届かず起票できませんでした。メモの書き出し（OneNote → HTML）と OneDrive の同期を確認し、"
                       "届いたら起票タブで再実行。急ぐなら 起票タブの「貼り付けた内容から draft を作る」に議事メモ（Teams の AI 議事メモなど）を"
                       "そのまま貼れば、draft を作って確認後に昇格できます（右のチャットの ✏️ 起票操作でも可）。")
        for x in lst("needs_attention"):
            add("attention", str(x.get("title", "")), key=f.name, when=when, group=group,
                detail=str(x.get("reason") or x.get("note") or "Kihyo が判断を保留した案件です。レポートで背景を確認してください。"))
        if not KIHYO_DETAIL_IN_FEED:
            continue
        for x in lst("created"):
            title = str(x.get("title", ""))
            meta = " / ".join(v for v in (str(x.get("assignee") or ""), str(x.get("due") or ""), str(x.get("priority") or "")) if v)
            add("created", title, key=f.name, when=when, group=group, link=link_for_title(title), detail=meta)
        for x in lst("updates"):
            title = str(x.get("title", ""))
            add("close" if x.get("kind") == "close" else "append", title, key=f.name, when=when, group=group,
                detail=str(x.get("note") or ""),
                link=_task_link(str(x.get("planner_task_id") or "")) or link_for_title(title))
        dropped = lst("dropped")
        for x in (x for x in dropped if x.get("kind") == "unclear"):
            add("unclear", str(x.get("title", "")), key=f.name, when=when, group=group, detail=str(x.get("reason") or ""))
        dups = [x for x in dropped if x.get("kind") != "unclear"]
        if dups:  # certain duplicates are safe: fold them into a single row
            add("dup", f"重複で Drop {len(dups)} 件", key=f.name, when=when, group=group,
                extra=[{"title": str(x.get("title", "")), "detail": str(x.get("ground") or x.get("reason") or ""),
                        "link": link_for_title(str(x.get("ground") or ""))} for x in dups])
        for x in lst("unassigned"):
            title = str(x.get("title", ""))
            add("unassigned", title, key=f.name, when=when, group=group, link=link_for_title(title))

    if not files:  # before Kihyo's first run in Nakama: point at the pipeline's own Step 7 log
        base = (load_fleet().ticketing or {}).get("base")
        logs = sorted((Path(base).expanduser() / "logs").glob("report_*.md"), key=lambda p: p.name, reverse=True) if base else []
        if logs:
            try:
                content = logs[0].read_text(encoding="utf-8-sig", errors="replace")[:20000]
            except OSError as exc:
                content = f"読めません: {exc}"
            add("log", f"起票ログ {logs[0].stem.removeprefix('report_')}", key=logs[0].name, detail=content,
                group="Kihyo（移行前のログ）")

    from .work import overtime  # 18:00 overtime reminder (code, not an agent)

    now = datetime.now(ZoneInfo(load_fleet().timezone))
    if at_work and overtime.reminder_due(now):
        act = _ttl(("today-activity", now.date().isoformat()), 300, lambda: today_activity(now.date()))
        seen = "\n".join("・" + x for x in act["lines"][:10])
        add("overtime", f"残業申請を上げてください（{now:%m/%d}）", key=f"overtime-{now.date().isoformat()}",
            when=now.isoformat(timespec="minutes"), tab="overtime", group="リマインド",
            detail="定時を過ぎる見込みなら申請を。理由は「〇〇の対応のため」くらいで十分です。下の文面の理由は今日の動きからの推測なので、違えば直してください"
                   "（🤖 相談 で今日の内容を要約した理由の案も出せます）。残業しないなら OK。"
                   + (f"\n\n今日の動き:\n{seen}" if seen else ""),
            draft=overtime.render({"date": now.date().isoformat(), "start": "18:00", "end": "20:00", "hours": 2.0,
                                   "reason": act["reason"]}))
    from . import bizdays, devreq, reminders

    today = now.date()
    try:  # 改善ループ: the latest proposals wait for the owner's rating
        from . import improve
        cyc = improve.awaiting()
    except Exception:  # noqa: BLE001
        cyc = None
    if cyc:
        add("improve", f"機能改善案 {len(cyc.get('proposals') or [])} 件と、改善ループへの評価をお願いします",
            key=f"improve-{cyc['id']}", when=cyc["at"][:10], tab="improve", group="要対応",
            detail="設定 > 改善ループ で各案を 1〜5 で評価し、採用なら要望に起票します。評価は次の改善案に反映されます。")
    if at_work:  # Kintai says a day off, the timesheet has no leave on it yet
        from .work import timesheet

        try:
            gaps = _ttl(("ts-gaps", today.isoformat()), 300, timesheet.leave_gaps)
        except Exception:  # noqa: BLE001 - a broken file must not break the feed
            log.exception("timesheet gaps failed")
            gaps = []
        for g in gaps:
            md = f"{int(g['date'][5:7])}/{int(g['date'][8:])}"
            add("timesheet", f"勤務表に休暇を入れてください: {md}（{g['kind']}）", key=f"ts-leave-{g['date']}", when=g["date"],
                tab="timesheet", group="リマインド",
                detail=f"勤怠カレンダー（Kintai）では {md} が{g['kind']}ですが、取り込んだ勤務表には休暇が {g['hours']:g} 時間入っていません"
                       f"{'（その日はまだ取り込んでいません）' if not g['on_sheet'] else ''}。勤務表の休暇のチャージコードに入れて、"
                       "スクショを 勤怠 > 勤務表 に取り込み直すとこの通知は消えます。",
                draft=f"{g['date']} {g['kind']}: 休暇 {g['hours']:g} 時間を勤務表に登録")
        from .work import deckprep

        try:
            preps = _ttl(("deckprep", today.isoformat()), 120, deckprep.due_reminders)
        except Exception:  # noqa: BLE001 - an unreachable share must not break the feed
            log.exception("deck prep reminder failed")
            preps = []
        from .work import workplan

        try:
            wp = _ttl(("workplan", now.strftime("%Y-%m-%d %H")), 600, lambda: workplan.reminders(now))                 if bizdays.is_business_day(today) and workplan.settings()["path"] else []
        except Exception:  # noqa: BLE001 - an unreadable workbook must not break the feed
            log.exception("workplan reminder failed")
            wp = []
        for w in wp:
            add("workplan", w["title"], key=w["key"], when=today.isoformat(), tab="workplan", group="リマインド",
                detail="勤怠 > 稼働予定/実績 で案を確認して、Excel に反映（または貼り付け）します。")
        try:  # the shared workbook's columns changed: writes are stopped until the owner confirms
            hs = workplan.header_status()
        except Exception:  # noqa: BLE001
            hs = {"changed": False}
        if hs["changed"]:
            add("workplan", "共有 Excel（稼働予定/実績）の列の構成が変わりました。確認するまで書き込みを止めています",
                key=f"workplan-header-{hs['at']}", when=today.isoformat(), tab="workplan", group="要対応",
                detail="／".join(hs["changes"]))
        try:  # a past meeting's follow-up (minutes review, sharing, OneNote ...) still open
            from .work import meetsteps
            follow = meetsteps.open_followups(today)
        except Exception:  # noqa: BLE001
            log.exception("meeting follow-ups failed")
            follow = []
        for f in follow:
            add("deckprep", f"{f['name']} {f['label']} 開催分: 残り {f['remaining']} 件" + (f"（期限切れ {f['late']}）" if f["late"] else ""),
                key=f"meetsteps-{f['id']}-{f['date']}-{f['remaining']}", when=f["date"], tab="deckprep", group="要対応",
                detail=f"次: {f['next']}。定例 > 定例資料 の「開催ごとの準備と後処理」でチェック（担当外ならグレーに）。")
        try:
            seasonal = deckprep.seasonal_reminders(today)
        except Exception:  # noqa: BLE001
            log.exception("seasonal agenda reminder failed")
            seasonal = []
        for x in seasonal:
            add("deckprep", f"{x['name']}: 今月は「{x['topic']}」をアジェンダに入れるか検討してください", key=f"seasonal-{x['id']}-{x['topic']}-{x['month']}",
                when=today.isoformat(), tab="deckprep", group="リマインド",
                detail=(x["note"] + "。" if x["note"] else "") + "普段はアドホックな行として転記から外しています（houpa_check.skip）。必要なら別定例のアジェンダ確認ページに手で足してください。")
        for d in preps:
            add("deckprep", f"{d['name']}の資料を用意してください（{int(d['target'][5:7])}/{int(d['target'][8:])} 開催）",
                key=f"deckprep-{d['id']}-{d['target']}", when=d["target"], tab="deckprep", group="リマインド",
                detail="定例 > 定例資料 の「📁 資料を作成」で、前回のフォルダから今週分を用意します（PowerPoint で 1 分ほど）。")
    for r in reminders.due(today):
        when = "今日が期限" if r["date"] == today.isoformat() else ("期限切れ " + r["date"] if r["date"] < today.isoformat() else "期限 " + r["date"])
        add("reminder", f"{r['title']}（{when}）", key=f"reminder-{r['id']}-{r['date']}", when=r["date"], group="リマインド",
            detail=r.get("note") or "", link=r.get("link") or "", extra=[{"title": "rid", "detail": r["id"], "link": ""}],
            draft=reminders.draft_message(r, today))
    for q in devreq.load():
        if q.get("status") == "consult":
            add("devreq", f"{q['id']} {q['text']}", key=f"devreq-{q['id']}-{q.get('updated', '')}", when=q.get("updated", ""),
                tab="devreq", group="あなたの確認が必要な要望", detail=(q.get("note") or "")[:400])
    for a in _list_kind("action_items", samples):
        if a["meta"].get("status") == "open":
            add("action", a["title"] or a["name"], key=a["path"], when=fmt_mtime(a["mtime"]), tab="action_items",
                path=a["path"], group="要対応", detail=a["meta"].get("source", ""))

    _more_notices(add, today, samples)
    # q103: a small nudge before lunch on business days; open requests are applied together during the break
    if bizdays.is_business_day(today) and "11:30" <= now.strftime("%H:%M") < "12:30":
        n_open = sum(1 for q in devreq.load() if q.get("status") in ("open", "partial"))
        add("lunch", f"そろそろお昼ですか？ 🍙 システム改善要望 {n_open} 件", key=f"lunch-{today.isoformat()}", when=now.isoformat(timespec="minutes"),
            tab="devreq", group="おしらせ",
            detail="お昼に行くときに Claude Code へ「昼休み行く」と伝えると、未対応の要望をまとめて反映しておきます。")

    hm = now.strftime("%H:%M")
    if at_work and bizdays.is_business_day(today):
        _meeting_prompt_notices(add, now)
        live_tasks = [t for t in _ttl(("notif-tasks", today.isoformat()), 300, lambda: unified_tasks())["tasks"]
                      if t["status"] not in ("done", "skip") and t.get("due") and t["due"] <= today.isoformat()] if "15:00" <= hm else []
        if "15:00" <= hm < "15:30":
            add("break", "ひと息つきませんか？ ☕", key=f"break-{today.isoformat()}", when=now.isoformat(timespec="minutes"), group="おしらせ",
                detail=f"今日までのタスク残り {len(live_tasks)} 件。休憩に行くとき Claude Code に「休憩」と伝えれば、その間に要望を反映します。")
        if "18:30" <= hm < "20:30":
            add("evening", f"そろそろ上がりますか？ 🌙 今日までのタスク残り {len(live_tasks)} 件", key=f"evening-{today.isoformat()}",
                when=now.isoformat(timespec="minutes"), tab="tasks", group="おしらせ",
                detail="残りは明日に回すなら期日を変更、終わったものは ✓。残業するなら残業申請を。")
    if hm >= "21:30" or hm < "05:00":
        add("night", "もう夜です 🌙 今日はこのへんで", key=f"night-{today.isoformat()}", when=now.isoformat(timespec="minutes"), group="おしらせ",
            detail="続きは明日のブリーフ（Asa・平日 8:30）に載ります。")
    # q122: time-sensitive things first, newest first inside a group (the feed renders groups in this order)
    prio = {k: 0 for k in ("overtime", "reminder", "overdue", "duetoday", "escalated", "agent_error")}
    prio |= {k: 1 for k in ("lunch", "break", "evening", "night", "action", "script", "attention")}
    prio |= {k: 2 for k in ("devreq", "wbs")}
    gmin: dict[str, int] = {}
    for i in items:
        gmin[i["group"]] = min(gmin.get(i["group"], 9), prio.get(i["kind"], 3))
    items.sort(key=lambda i: str(i.get("when") or ""), reverse=True)
    items.sort(key=lambda i: (gmin[i["group"]], i["group"]))
    for i in items:
        i["hot"] = prio.get(i["kind"], 3) == 0

    if include_acked:  # older OK'd items whose source is no longer in the feed window
        live = {i["id"] for i in items}
        for nid, snap in sorted(acks.items(), key=lambda kv: str(kv[1].get("acked_at") if isinstance(kv[1], dict) else kv[1]), reverse=True):
            if nid in live or not isinstance(snap, dict) or not snap.get("title"):
                continue
            items.append({"id": nid, "kind": snap.get("kind", "log"), "title": snap["title"], "when": snap.get("when") or "",
                          "detail": snap.get("detail") or "", "link": snap.get("link") or "", "tab": snap.get("tab") or "",
                          "path": snap.get("path") or "", "group": f"確認済み（{str(snap.get('acked_at', ''))[:10]} OK）",
                          "extra": snap.get("extra") or [], "acked": True})
    unacked = sum(1 for i in items if not i["acked"])
    shown = [i for i in items if include_acked or not i["acked"]]
    week = (today - timedelta(days=6)).isoformat()
    handled = [str(a.get("acked_at", ""))[:10] for a in acks.values() if isinstance(a, dict)]
    return {"items": shown, "unacked": unacked, "total": len(items),
            "handled_today": sum(1 for d in handled if d == today.isoformat()), "handled_week": sum(1 for d in handled if d >= week),
            "has_task_url": "{id}" in str((load_fleet().ticketing or {}).get("task_url") or "")}


# ---------- Kihyo page: history, manual ticketing with validation + approval ----------
KIHYO_DIR = WORKSPACE_DIR / "kihyo"
MANUAL_DIR = KIHYO_DIR / "manual"
ABOUT_MD = KIHYO_DIR / "about.md"  # background / design notes (local only, git-ignored)
JOB_RE = re.compile(r"\d{8}-\d{6}")
REPORT_RE = re.compile(r"report_[\w\-]+\.md")


def _ticket_paths():
    from .helpers.ticketing import Paths

    base = (load_fleet().ticketing or {}).get("base")
    if not base:
        raise ValueError("ticketing.base が未設定です")
    return Paths.from_config(load_fleet().ticketing)


def _job_dir(job: str) -> Path:
    if not JOB_RE.fullmatch(job or ""):
        raise ValueError("bad job id")
    return MANUAL_DIR / job


def _next_fire(spec, tz) -> str | None:
    from apscheduler.triggers.cron import CronTrigger

    now = datetime.now(tz)
    fires = []
    for expr in spec.schedule:
        try:
            nxt = CronTrigger.from_crontab(expr, timezone=tz).get_next_fire_time(None, now)
        except ValueError:
            continue
        if nxt:
            fires.append(nxt)
    return min(fires).strftime("%m-%d %H:%M") if fires else None


def kihyo_overview() -> dict:
    fleet = load_fleet()
    spec = fleet.agents.get("kihyo")
    tz = ZoneInfo(fleet.timezone)
    paths = _ticket_paths()
    last = last_success("kihyo")
    cycles = []
    for f in sorted((KIHYO_DIR / "decisions").glob("*.json"), key=lambda p: p.name, reverse=True)[:30]:
        d = _cached_json(f) or {}
        if isinstance(d, dict):
            dropped = d.get("dropped") if isinstance(d.get("dropped"), list) else []
            cycles.append({"name": f.stem, "outcome": str(d.get("outcome") or ""), "message": str(d.get("message") or ""),
                           "created": len(d.get("created") or []) if isinstance(d.get("created"), list) else 0,
                           "dropped": len(dropped)})
    logs = sorted(paths.logs.glob("report_*.md"), key=lambda p: p.name, reverse=True)[:40]
    jobs = []
    for d in sorted(MANUAL_DIR.glob("*"), key=lambda p: p.name, reverse=True)[:20]:
        if d.is_dir() and JOB_RE.fullmatch(d.name):
            meta = _cached_json(d / "job.json") or {}
            jobs.append({"job": d.name, "mode": meta.get("mode", "text"), "label": meta.get("label", ""),
                         "status": _job_status(d)})
    return {
        "enabled": bool(spec and spec.enabled), "next": _next_fire(spec, tz) if spec and spec.enabled else None,
        "last_success": last.astimezone(tz).isoformat(timespec="minutes") if last else None,
        "running": _is_running("kihyo"), "cycles": cycles,
        "logs": [{"name": p.name, "mtime": fmt_mtime(p.stat().st_mtime)} for p in logs],
        "jobs": jobs, "about": ABOUT_MD.read_text(encoding="utf-8") if ABOUT_MD.exists() else "",
        "root_ticket": next((p.name for p in paths.tickets.glob("tickets_*.json")), None),
    }


def _job_status(d: Path) -> str:
    if (d / "promoted.json").exists():
        return "promoted"
    if (d / "draft.json").exists():
        return "ready"
    if _is_running("kihyo") and (d / "job.json").exists():
        return "running"
    return "failed" if (d / "job.json").exists() and time.time() - (d / "job.json").stat().st_mtime > 1800 else "running"


def kihyo_log(name: str) -> dict:
    if not REPORT_RE.fullmatch(name or ""):
        raise ValueError("bad log name")
    path = _ticket_paths().logs / name
    return {"name": name, "content": path.read_text(encoding="utf-8-sig", errors="replace")[:60000]}


def start_manual_job(mode: str, text: str = "", cycle: str = "") -> dict:
    """Create a job folder and start Kihyo in review mode (no promotion possible from the agent side)."""
    if mode not in ("text", "cycle"):
        raise ValueError("mode は text か cycle")
    if mode == "text" and not text.strip():
        raise ValueError("議事メモ・タスクのテキストを貼り付けてください")
    if mode == "cycle" and cycle not in ("am", "pm"):
        raise ValueError("cycle は am か pm")
    if _is_running("kihyo"):
        raise ValueError("kihyo は実行中です。終わってからもう一度どうぞ")
    tz = ZoneInfo(load_fleet().timezone)
    now = datetime.now(tz)
    job = now.strftime("%Y%m%d-%H%M%S")
    d = _job_dir(job)
    d.mkdir(parents=True, exist_ok=False)
    rel = f"workspace/kihyo/manual/{job}"
    if mode == "text":
        (d / "input.md").write_text(text.strip() + "\n", encoding="utf-8")
        source = (f"入力は `{rel}/input.md`（ユーザーが貼った議事メモやタスクの箇条書き）。当日の議事 html は使わない。"
                  "手順書 Step 0/1 の「当日ソース必須・無ければエスカレーション」はこの入力には適用しない"
                  "（planner_state は dedup のため必ず最新を使う）。")
        label = text.strip().splitlines()[0][:40]
    else:
        source = (f"入力は手順書どおり、今日（{now.date().isoformat()}）の {cycle} サイクルのソース（議事 html と planner_state）。"
                  "当日ソースが無ければ draft を作らず dropped.json にその旨だけ書く。")
        label = f"{now.date().isoformat()} {cycle} の再現（昇格なし）"
    (d / "job.json").write_text(json.dumps({"mode": mode, "cycle": cycle or "manual", "label": label,
                                            "created": now.isoformat(timespec="seconds")}, ensure_ascii=False), encoding="utf-8")
    extra = (
        f"## 手動起票ジョブ {job}（この節が手順書より優先）\n"
        f"- {source}\n"
        "- 手順書の Step 1〜5（抽出、dedup、Step 3G の完了済み逆引き、roster 解決、close/追記）を通常どおり行う。\n"
        f"- 結果は手順書 Step 6 のスキーマで `{rel}/draft.json` に書く（cycle は \"{cycle or 'manual'}\"、"
        "status は \"draft\"、review_required は false）。\n"
        f"- Drop した項目は `{rel}/dropped.json` に `[{{\"title\", \"kind\": \"dup|unclear\", \"reason\", \"ground\"}}]` で書く。\n"
        "- Step 0.5 の退避、Step 6.5 の昇格、BASE の logs/ への書き込み、workspace/kihyo/decisions への書き込みはしない"
        "（このジョブはユーザーが Nakama 上で確認してから昇格する）。"
    )
    _spawned["kihyo"] = spawn_agent("kihyo", force=True, extra_args=["--review", "--extra", extra])
    return {"job": job}


def manual_job(job: str) -> dict:
    from .helpers import ticket_review as tr

    d = _job_dir(job)
    if not d.exists():
        raise FileNotFoundError(job)
    meta = _cached_json(d / "job.json") or {}
    out: dict[str, Any] = {"job": job, "status": _job_status(d), "meta": meta,
                           "input": (d / "input.md").read_text(encoding="utf-8")[:20000] if (d / "input.md").exists() else "",
                           "dropped": _cached_json(d / "dropped.json") or [], "promoted": _cached_json(d / "promoted.json")}
    if (d / "draft.json").exists():
        paths = _ticket_paths()
        out["validation"] = tr.validate(paths, _cached_json(d / "draft.json"))
        if meta.get("mode") == "cycle":  # compare with what the scheduled pipeline produced for the same cycle
            date_s = str(meta.get("created", ""))[:10]
            other = _cached_json(paths.draft / f"tickets_{date_s}_{meta.get('cycle')}.json") or {}
            out["compare"] = {"file": f"draft/tickets_{date_s}_{meta.get('cycle')}.json",
                              "tasks": [str(t.get("title")) for t in other.get("tasks") or [] if isinstance(t, dict)],
                              "closes": [str(c.get("title")) for c in other.get("close_candidates") or [] if isinstance(c, dict)]}
    return out


def approve_manual_job(job: str, tasks: list, closes: list, confirm: bool) -> dict:
    from .helpers import ticket_review as tr

    if confirm is not True:
        raise ValueError("確認が必要です")
    d = _job_dir(job)
    if (d / "promoted.json").exists():
        raise ValueError("このジョブは昇格済みです（二重起票防止）")
    meta = _cached_json(d / "job.json") or {}
    if meta.get("mode") == "cycle":
        raise ValueError("サイクル再現ジョブは検証用なので昇格できません（定時の Kihyo が本番を担当）")
    draft = _cached_json(d / "draft.json")
    if not isinstance(draft, dict):
        raise ValueError("draft.json がありません")
    paths = _ticket_paths()
    t_idx = [int(i) for i in tasks if isinstance(i, int)]
    c_idx = [int(i) for i in closes if isinstance(i, int)]
    result = tr.promote_manual(paths, draft, t_idx, c_idx, job)
    skipped = [str(t.get("title")) for i, t in enumerate(draft.get("tasks") or []) if isinstance(t, dict) and i not in t_idx]
    log_path = tr.write_cycle_log(paths, job, result, skipped)
    (d / "promoted.json").write_text(json.dumps({k: v for k, v in result.items() if k != "final"} | {"log": log_path.name},
                                                ensure_ascii=False, indent=1), encoding="utf-8")
    # Notify the dashboard feed in the same shape as scheduled cycles.
    dropped = [x for x in (_cached_json(d / "dropped.json") or []) if isinstance(x, dict)]
    decision = {
        "date": date_today(), "cycle": f"manual {job[-6:-2]}", "generated_at": datetime.now().isoformat(timespec="minutes"),
        "outcome": "promoted", "message": f"手動起票: 新規 {result['tasks']}・追記/Close {result['closes']}（未承認 {len(skipped)}）",
        "created": [{"title": t.get("title"), "assignee": t.get("assignee_hint") or "", "due": t.get("due") or ""} for t in result["final"]["tasks"]],
        "updates": [{"title": c.get("title"), "kind": "close" if "Close" in str(c.get("note")) else "append",
                     "planner_task_id": c.get("planner_task_id")} for c in result["final"]["close_candidates"]],
        "dropped": dropped + [{"title": s, "kind": "dup", "reason": "ユーザーが承認しなかった"} for s in skipped],
        "unassigned": [t.get("title") for t in result["final"]["tasks"] if not t.get("assignee_id")],
        "needs_attention": [],
    }
    (KIHYO_DIR / "decisions").mkdir(parents=True, exist_ok=True)
    (KIHYO_DIR / "decisions" / f"{date_today()}_manual_{job}.json").write_text(
        json.dumps(decision, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: v for k, v in result.items() if k != "final"} | {"log": log_path.name}


def date_today() -> str:
    return datetime.now(ZoneInfo(load_fleet().timezone)).date().isoformat()


# ---------- costs page ----------
PLANS_HELP = """\
- **① 実際の利用（API 換算）**: このダッシュボード経由のすべての Claude 利用（エージェントの定期・手動実行、右のチャット、🤖 相談・アシスト）で
  Claude CLI が報告する推定額の合計。従量課金の API で動かした場合の目安。Claude Code を直接使った分（このリポジトリの開発など）は含まず、下の「Claude Code を直接使った分」に会話ログのトークン数で別に出す（単価を書けば金額も）。
- **ライセンス**: `config/fleet.yaml` の `cost_plans` で定義（設定タブで編集）。月額 =
  `基本料 + 追加利用 − 会社負担`（会社負担は基本料＋追加利用を上限）。
  - `included`: 基本料に含まれる利用額（API 換算、ドル）。空なら「基本料内で賄われる」とみなし追加利用 0。
  - `overage_rate`: included を超えた API 換算 1 ドルあたりの追加料金。
- 社内ダッシュボードの数値（ほかの利用も含む）とは一致しません。このダッシュボード分の比較用です。
"""


def _plan_cost(plan: dict, usage: float) -> tuple[float | None, str]:
    base = plan.get("base_fee")
    if base is None:
        return None, "規定が未入力（設定タブの fleet.yaml → cost_plans）"
    base = float(base)
    included, rate = plan.get("included"), float(plan.get("overage_rate") or 0)
    extra = max(0.0, usage - float(included)) * rate if included is not None else 0.0
    gross = base + extra
    funding = min(float(plan.get("central_funding") or 0), gross)
    return round(gross - funding, 2), f"基本 ${base:.0f} + 追加 ${extra:.2f} − 会社負担 ${funding:.0f}"


def costs_summary(month: str = "") -> dict:
    """Usage of one month (default: this one). A past month shows its final total instead of a forecast."""
    import calendar

    from .state import COSTS_FILE

    fleet = load_fleet()
    tz = ZoneInfo(fleet.timezone)
    today = datetime.now(tz).date()
    current = today.strftime("%Y-%m")
    month = month if re.fullmatch(r"\d{4}-\d{2}", month or "") and month <= current else current
    year, mon = (int(x) for x in month.split("-"))
    past = month != current
    seen = {current}
    per_day: dict[str, float] = {}
    by_agent: dict[str, float] = {}
    runs_by_agent: dict[str, int] = {}
    try:
        lines = COSTS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
            d = datetime.fromisoformat(row["ts"]).astimezone(tz).date()
        except (json.JSONDecodeError, KeyError, ValueError):
            continue
        seen.add(d.strftime("%Y-%m"))
        if d.strftime("%Y-%m") != month:
            continue
        usd = float(row.get("cost_usd") or 0)
        per_day[d.isoformat()] = per_day.get(d.isoformat(), 0.0) + usd
        agent = str(row.get("agent"))
        by_agent[agent] = by_agent.get(agent, 0.0) + usd
        runs_by_agent[agent] = runs_by_agent.get(agent, 0) + 1
    total = sum(per_day.values())
    days_in_month = calendar.monthrange(year, mon)[1]
    # Average over the days since the first recorded run this month (a fleet started mid-month
    # would otherwise look nearly free), then scale to the whole month.
    first = min((int(k[-2:]) for k in per_day), default=today.day)
    span = max(1, today.day - first + 1)
    forecast = total if past else total / span * days_in_month
    plans = []
    for plan in fleet.cost_plans or []:
        if isinstance(plan, dict):
            monthly, formula = _plan_cost(plan, forecast)
            plans.append({"name": str(plan.get("name") or "plan"), "monthly": monthly, "formula": formula,
                          "note": str(plan.get("note") or "")})
    last_day = days_in_month if past else today.day
    days = [{"date": f"{month}-{d:02d}", "total": round(per_day.get(f"{month}-{d:02d}", 0.0), 4)} for d in range(1, last_day + 1)]
    from . import ccusage

    ccusage.refresh_async()  # direct Claude Code use: rescanned in the background, the page shows the last count
    return {"month": month, "past": past, "months": sorted(seen, reverse=True), "claude_code": ccusage.month_summary(month),
            "month_total": round(total, 4), "month_forecast": round(forecast, 2),
            "today": round(per_day.get(today.isoformat(), 0.0), 4), "month_runs": sum(runs_by_agent.values()),
            "days": days, "by_agent": {k: round(v, 4) for k, v in by_agent.items()}, "runs_by_agent": runs_by_agent,
            "plans": plans, "plans_help": PLANS_HELP}


# ---------- today's schedule (timeline on the dashboard) ----------

def schedule_today() -> dict:
    """Planned fire times (from cron) and recorded runs for every agent, for today in the fleet timezone."""
    from apscheduler.triggers.cron import CronTrigger

    from .state import COSTS_FILE

    fleet = load_fleet()
    tz = ZoneInfo(fleet.timezone)
    now = datetime.now(tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(hour=23, minute=59, second=59)
    runs: dict[str, list[dict]] = {}
    try:
        for line in COSTS_FILE.read_text(encoding="utf-8").splitlines()[-3000:]:
            try:
                row = json.loads(line)
                ts = datetime.fromisoformat(row["ts"]).astimezone(tz)
            except (json.JSONDecodeError, KeyError, ValueError):
                continue
            if start <= ts <= end:
                runs.setdefault(str(row.get("agent")), []).append(
                    {"t": ts.strftime("%H:%M"), "error": bool(row.get("is_error"))})
    except OSError:
        pass
    rows = []
    for spec in fleet.agents.values():
        planned: list[str] = []
        if spec.enabled:
            for expr in spec.schedule:
                try:
                    trig = CronTrigger.from_crontab(expr, timezone=fleet.timezone)
                except ValueError:
                    continue
                prev, fire = None, trig.get_next_fire_time(None, start)
                while fire and fire <= end and len(planned) < 200:
                    planned.append(fire.strftime("%H:%M"))
                    prev, fire = fire, trig.get_next_fire_time(fire, fire + timedelta(seconds=1))
        rows.append({"name": spec.name, "enabled": spec.enabled, "planned": sorted(set(planned)),
                     "runs": runs.get(spec.name, []), "trigger": bool(spec.trigger_paths)})
    return {"now": now.strftime("%H:%M"), "agents": rows}


# ---------- agent flow (diagram on the dashboard) ----------

def _last_runs() -> dict[str, dict]:
    """Last recorded run per agent from logs/costs.jsonl (skipped runs are not recorded)."""
    from .state import COSTS_FILE

    last: dict[str, dict] = {}
    try:
        lines = COSTS_FILE.read_text(encoding="utf-8").splitlines()[-2000:]
    except OSError:
        return last
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        last[str(row.get("agent"))] = {"ts": str(row.get("ts", ""))[:16], "error": bool(row.get("is_error"))}
    return last


def _queues(fleet, samples: bool = True) -> dict[str, int]:
    """Work waiting in front of each agent / for the owner. This is where things pile up."""
    from .state import changed_files

    def count(kind: str, pred) -> int:
        try:
            return sum(1 for i in _list_kind(kind, samples) if pred(i["meta"]))
        except OSError:
            return 0

    q = {
        "furiwake": count("leads", lambda m: m.get("status") == "new"),
        "sabaki": count("leads", lambda m: m.get("status") == "assigned" and m.get("owner") == fleet.owner.get("member_id")),
        "henji": count("inbox", lambda m: m.get("status") in INBOX_WAITING),
        "coordinator": count("requests", lambda m: m.get("status") == "open"),
        "you_drafts": count("drafts", lambda m: m.get("status") not in DRAFT_CLOSED),
        "you_actions": count("action_items", lambda m: m.get("status") == "open"),
    }
    spec = fleet.agents.get("kintai")
    if spec and spec.trigger_paths:
        q["kintai"] = len(changed_files(spec.trigger_paths, last_success("kintai")))
    return q


CALENDAR_JSON = ATTENDANCE_DIR / "outbox" / "calendar.json"
WEEKDAYS_JA = "月火水木金土日"


MAX_CAL_PAST = 730  # days back the "all past" view may reach (keeps the grid a sane size)


def _entry_offset(today, pick=min) -> int:
    """Days from today to the earliest (pick=min) / latest (pick=max) entry in calendar.json (0 if none / unreadable)."""
    try:
        data = json.loads(CALENDAR_JSON.read_text(encoding="utf-8"))
        dates = [str(e.get("date")) for e in data.get("entries") or [] if isinstance(e, dict)]
        hit = pick(d for d in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d))
        return date.fromisoformat(hit).toordinal() - today.toordinal()
    except (OSError, ValueError, json.JSONDecodeError, AttributeError):
        return 0


def _first_entry_offset(today) -> int:
    return _entry_offset(today, min)


def attendance_calendar(days: int = 14, offset: int = 0, past_all: bool = False, ahead: int = 61) -> dict:
    """`days` days starting `offset` days from today, from Kintai's calendar.json, ready to draw as a grid.

    past_all=True: start at the earliest recorded entry (at least 30 days back) and run `ahead` days past today,
    or up to the latest recorded entry when that is further (q171: a leave months ahead is still shown; max 1 year).
    """
    tz = ZoneInfo(load_fleet().timezone)
    today = datetime.now(tz).date()
    if past_all:
        offset = max(-MAX_CAL_PAST, min(-30, _first_entry_offset(today)))
        days = -offset + 1 + max(0, min(max(ahead, _entry_offset(today, max) + 7), 366))
    else:
        days, offset = max(1, min(days, 120)), max(-120, min(offset, 120))
    span = [today.fromordinal(today.toordinal() + offset + i) for i in range(days)]
    from . import bizdays
    hol = bizdays.holidays()
    result = {
        # holiday / hol_kind: public holidays and company days off from config/holidays.json
        "days": [{"date": d.isoformat(), "label": f"{d.month}/{d.day}", "wd": WEEKDAYS_JA[d.weekday()],
                  "weekend": d.weekday() >= 5, "holiday": hol.get(d.isoformat(), {}).get("name", ""),
                  "hol_kind": bizdays.holiday_kind(d.isoformat())} for d in span],
        "members": [], "entries": [], "generated": None, "error": None,
    }
    if not CALENDAR_JSON.exists():
        result["error"] = "まだありません。Kintai を実行すると表示されます。"
        return result
    try:
        data = json.loads(CALENDAR_JSON.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:  # agent output is untrusted: degrade, don't crash
        result["error"] = f"calendar.json を読めません: {exc}"
        return result
    wanted = {d["date"] for d in result["days"]}
    entries = [
        {k: str(e.get(k, "")) for k in ("date", "member", "kind", "hours", "level")}
        for e in data.get("entries") or [] if isinstance(e, dict) and str(e.get("date")) in wanted
    ]
    names = [str(m.get("name")) for m in data.get("members") or [] if isinstance(m, dict) and m.get("name")]
    groups = {str(m.get("name")): str(m.get("group") or "") for m in data.get("members") or [] if isinstance(m, dict)}
    for e in entries:  # anyone mentioned but missing from members still gets a row
        if e["member"] not in names:
            names.append(e["member"])
    result.update(
        members=[{"name": n, "group": groups.get(n, "")} for n in names],
        entries=entries, generated=data.get("generated"),
    )
    return result


def set_status(rel: str, status: str) -> None:
    path = _safe_path(rel)
    allowed = _editable(path) or None
    if allowed is None or status not in allowed:
        raise PermissionError(f"status '{status}' cannot be set on {rel}")
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^(---\r?\n)(.*?)(\r?\n---)", text, re.S)
    if not m:
        raise ValueError("front matter not found")
    head = m.group(2)
    if re.search(r"^status:.*$", head, re.M):
        head = re.sub(r"^status:.*$", f"status: {status}", head, count=1, flags=re.M)
    else:
        head = f"status: {status}\n{head}"
    path.write_text(m.group(1) + head + m.group(3) + text[m.end():], encoding="utf-8")


def draft_close(rel: str, status: str) -> dict[str, Any]:
    """送った (done) / 送らずクローズ (closed) / 下書きに戻す (draft) on a mail draft. The mail it answers
    (in_reply_to: M-...) follows: 送った -> 返信した, 送らずクローズ -> 返信不要, so it leaves 要対応 too."""
    set_status(rel, status)
    path = _safe_path(rel)
    m = re.search(r"^in_reply_to:\s*\"?(M-\d+)", path.read_text(encoding="utf-8"), re.M)
    mail = ""
    if m and status in DRAFT_CLOSED:
        from .work import mailtriage
        try:
            mailtriage.set_judgement(m.group(1), "done" if status == "done" else "skipped")
            mail = m.group(1)
        except (OSError, ValueError, KeyError) as exc:  # the mail may be gone (pruned); the draft is closed anyway
            log.info("draft %s: mail %s not updated: %s", rel, m.group(1), exc)
    return {"ok": True, "status": status, "mail": mail}


def draft_delete(rel: str) -> dict[str, Any]:
    """Move one draft to drafts/_deleted/ (not listed any more; restore by moving the file back)."""
    path = _safe_path(rel)
    if path.parent != KINDS["drafts"][0].resolve() or path.suffix != ".md" or not path.is_file():
        raise PermissionError(f"not a draft: {rel}")
    DRAFT_TRASH.mkdir(parents=True, exist_ok=True)
    target = DRAFT_TRASH / f"{datetime.now():%Y%m%d-%H%M%S}_{path.name}"
    path.replace(target)
    return {"ok": True, "moved_to": str(target.relative_to(ROOT)).replace("\\", "/")}


ANSWER_MAX = 1000


def set_answer(rel: str, answer: str) -> dict[str, str]:
    """Record the owner's answer (はい / いいえ / free text) on an action item. Does not change its status."""
    path = _safe_path(rel)
    if path.parent != (WORKSPACE_DIR / "action_items").resolve():
        raise PermissionError(f"cannot answer {rel}")
    answer = " ".join(str(answer).split())  # one line: the front matter is line based
    if not answer:
        raise ValueError("answer is empty")
    if len(answer) > ANSWER_MAX:
        raise ValueError(f"answer is too long (max {ANSWER_MAX})")
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^(---\r?\n)(.*?)(\r?\n---)", text, re.S)
    if not m:
        raise ValueError("front matter not found")
    when = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [ln for ln in m.group(2).splitlines() if not re.match(r"(answer|answered_at):", ln)]
    lines += [f"answer: {answer}", f"answered_at: {when}"]
    path.write_text(m.group(1) + "\n".join(lines) + m.group(3) + text[m.end():], encoding="utf-8")
    return {"answer": answer, "answered_at": when}


def tail_log(lines: int = 200) -> str:
    path = LOGS_DIR / "nakama.log"
    if not path.exists():
        return ""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 128 * 1024))
        data = f.read().decode("utf-8", errors="replace")
    return "\n".join(data.splitlines()[-lines:])


# ---------- HTTP ----------

# Which API paths each tab needs, for a guest login (prefix match). Anything else is refused.
GUEST_TAB_APIS: dict[str, tuple[str, ...]] = {
    "credit": ("/api/credit/",),
    "rongo": ("/api/rongo",),
    "devreq": ("/api/devreq",),  # family requests only (devreq.for_family / update(guest=True))
    "kaji": ("/api/kaji",),  # chore whiteboard: the family uploads the photo and edits the board too
    "house": ("/api/house",),  # 家の計画: both of them read the papers and edit the ToDo / notes
    "askai": ("/api/askai",),  # 調べ物: shared Family threads, read-only (POST is refused for guests)
    "fhome": ("/api/askai",),  # Family home: the same shared threads
}

# ---------- app icon (favicon / apple-touch-icon): the owner picks a preset or uploads one image ----------
# The browser draws the PNGs (canvas) and sends 180x180 + 32x32; the server only checks signature / size and
# stores them under fixed names in workspace/ui/ (git-ignored). The two icon images are served without login so
# that iOS "add to home screen" can fetch them; nothing else is reachable that way. Changing is owner-only
# (/api/icon is not in GUEST_TAB_APIS).
ICON_DIR = WORKSPACE_DIR / "ui"
ICON_SIZES = {"180": 180, "32": 32}
ICON_ROUTES = {"/favicon.ico": "32", "/icon-32.png": "32", "/apple-touch-icon.png": "180"}
ICON_MAX_BYTES = 300 * 1024
ICON_DEFAULT_TITLE = "ダッシュボード"
_icon_lock = threading.Lock()


def _icon_meta() -> dict:
    try:
        data = json.loads((ICON_DIR / "icon.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def icon_state() -> dict:
    meta = _icon_meta()
    custom = bool(meta.get("kind")) and all((ICON_DIR / f"icon-{n}.png").is_file() for n in ICON_SIZES)
    return {"custom": custom, "kind": meta.get("kind", "") if custom else "",
            "preset": str(meta.get("preset", "")) if custom else "", "title": str(meta.get("title", "")),
            "version": str(meta.get("version", "0")), "default_title": ICON_DEFAULT_TITLE}


def _png_ok(raw: bytes, size: int) -> bool:
    return (len(raw) <= ICON_MAX_BYTES and raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR"
            and int.from_bytes(raw[16:20], "big") == size and int.from_bytes(raw[20:24], "big") == size)


def _clean_title(text) -> str:
    return re.sub(r"[\x00-\x1f<>\"'&]", "", str(text or "")).strip()[:20]


def icon_save(body: dict) -> dict:
    """Store a chosen preset / uploaded image (as ready-made PNGs) and/or the home-screen app name."""
    import binascii
    with _icon_lock:
        meta = _icon_meta()
        has_image = bool(body.get("png180") or body.get("png32"))
        if not has_image and "title" not in body:
            raise ValueError("変更内容がありません")
        if "title" in body:
            meta["title"] = _clean_title(body.get("title"))
        if has_image:
            kind = str(body.get("kind", ""))
            if kind not in ("preset", "custom"):
                raise ValueError("kind は preset か custom を指定してください")
            raws = {}
            for n, size in ICON_SIZES.items():
                try:
                    raws[n] = base64.b64decode(str(body.get(f"png{n}", "")), validate=True)
                except (binascii.Error, ValueError):
                    raise ValueError("画像データが壊れています") from None
                if not _png_ok(raws[n], size):
                    raise ValueError(f"{size}x{size} の PNG 画像（{ICON_MAX_BYTES // 1024}KB 以下）ではありません")
            ICON_DIR.mkdir(parents=True, exist_ok=True)
            for n, raw in raws.items():
                (ICON_DIR / f"icon-{n}.png").write_bytes(raw)
            meta["kind"] = kind
            meta["preset"] = re.sub(r"[^a-z0-9_-]", "", str(body.get("preset", "")).lower())[:20] if kind == "preset" else ""
            meta["version"] = str(int(time.time()))
        ICON_DIR.mkdir(parents=True, exist_ok=True)
        (ICON_DIR / "icon.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return icon_state()


def icon_reset() -> dict:
    """Back to the built-in icon (the app name is kept)."""
    with _icon_lock:
        for n in ICON_SIZES:
            (ICON_DIR / f"icon-{n}.png").unlink(missing_ok=True)
        meta = _icon_meta()
        meta.pop("kind", None)
        meta.pop("preset", None)
        meta["version"] = str(int(time.time()))
        if ICON_DIR.is_dir():
            (ICON_DIR / "icon.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return icon_state()


def _plain_png(size: int, rgb=(47, 111, 222)) -> bytes:
    """A solid-colour PNG (stdlib only), used while no icon has been chosen."""
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    rows = (b"\x00" + bytes(rgb) * size) * size
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def icon_bytes(name: str) -> bytes:
    """name is "32" or "180": the stored PNG, else a plain default."""
    if icon_state()["custom"]:
        try:
            return (ICON_DIR / f"icon-{name}.png").read_bytes()
        except OSError:
            pass
    return _plain_png(ICON_SIZES[name])


def apply_icon_head(html: str) -> str:
    """Fill the <head> placeholder; with a chosen icon the built-in SVG favicon is dropped in favour of the PNG."""
    st = icon_state()
    v = st["version"]
    title = (st["title"] or ICON_DEFAULT_TITLE).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
    links = [f'<link rel="apple-touch-icon" href="/apple-touch-icon.png?v={v}">',
             f'<meta name="apple-mobile-web-app-title" content="{title}">',
             f'<meta name="application-name" content="{title}">']
    if st["custom"]:
        html = re.sub(r'<link rel="icon" type="image/svg\+xml"[^>]*>\n?', "", html, count=1)
        links.insert(0, f'<link rel="icon" type="image/png" sizes="32x32" href="/icon-32.png?v={v}">')
    return html.replace("__NAKAMA_ICON_HEAD__", "\n".join(links))


UI_COLORS = ("blue", "pink", "green", "orange", "purple", "gray")

# ---------- login sessions (cookie) ----------
SESSION_COOKIE = "nakama_session"
VISITOR_APIS = ("/api/me/", "/api/guest/")  # all a visitor (no login, device cookie) may call
GUEST_COOKIE = "nakama_guest"  # per-device id of a visitor without a login (random, HttpOnly)
_GUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
SESSION_DAYS = 90
SESSION_FILE = LOGS_DIR / "ui-sessions.json"  # hashes only; logs/ is git-ignored
_session_lock = threading.Lock()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sessions_load() -> dict:
    try:
        data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _sessions_save(data: dict) -> None:
    SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SESSION_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(SESSION_FILE)


def session_new(role: str, password: str, name: str = "") -> str:
    """A random token for the cookie; only its hash is stored, with the role, the user name typed at login
    and (a short hash of) the password it was opened with."""
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _session_lock:
        data = {k: v for k, v in _sessions_load().items() if v.get("exp", 0) > now}
        data[_sha(token)] = {"role": role, "name": _clean_name(name), "pw": _sha(password)[:16],
                             "at": now, "exp": now + SESSION_DAYS * 86400}
        _sessions_save(data)
    return token


def _latest_session_name(role: str) -> str:
    """The user name most recently typed at login for this role (shown for someone who is not the viewer)."""
    now = time.time()
    entries = [v for v in _sessions_load().values() if v.get("role") == role and v.get("name") and v.get("exp", 0) > now]
    return max(entries, key=lambda v: v.get("at", 0))["name"] if entries else ""


def session_get(token: str) -> dict | None:
    if not token:
        return None
    entry = _sessions_load().get(_sha(token))
    return entry if entry and entry.get("exp", 0) > time.time() else None


def session_drop(token: str) -> None:
    if not token:
        return
    with _session_lock:
        data = _sessions_load()
        if data.pop(_sha(token), None) is not None:
            _sessions_save(data)


LOGIN_HTML = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>ログイン</title>
<style>
:root { --bg:#f6f7f9; --panel:#fff; --text:#1d2330; --muted:#667085; --line:#e3e6eb; --accent:#2f6fde; --bad:#c4352b; }
@media (prefers-color-scheme: dark) { :root { --bg:#12151b; --panel:#1a1e26; --text:#e6e9ef; --muted:#98a1b3; --line:#2a303c; --accent:#6b9cff; --bad:#ff6b60; } }
* { box-sizing: border-box; }
body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center; background:var(--bg); color:var(--text);
       font:15px/1.6 system-ui,-apple-system,"Segoe UI","Hiragino Sans","Yu Gothic UI",sans-serif; padding:16px; }
form { background:var(--panel); border:1px solid var(--line); border-radius:16px; padding:28px 24px; width:min(360px,100%); }
h1 { font-size:18px; margin:0 0 18px; }
label { display:block; font-size:13px; color:var(--muted); margin:12px 0 4px; }
input { width:100%; padding:10px 12px; border:1px solid var(--line); border-radius:10px; background:var(--panel); color:var(--text); font:inherit; font-size:16px; }
button { margin-top:18px; width:100%; padding:11px; border:0; border-radius:999px; background:var(--accent); color:#fff; font:inherit; font-weight:600; cursor:pointer; }
.err { color:var(--bad); font-size:13px; margin:0 0 6px; } .note { color:var(--muted); font-size:12px; margin-top:12px; }
</style></head><body>
<form method="post" action="/login">
  <h1>ログイン</h1>__ERROR__
  <label for="u">ユーザー名（画面に表示されます）</label><input id="u" name="username" autocomplete="username" value="" required>
  <label for="p">パスワード</label><input id="p" name="password" type="password" autocomplete="current-password" required autofocus>
  <button type="submit">ログイン</button>
  <div class="note">この端末では 90 日間ログインしたままになります。右上の名前からログアウトできます。</div>
  <div class="note"><a href="/guest">ログインせずゲストとして使う</a>（チャットとメモだけ。履歴はこの端末に紐づきます）</div>
</form></body></html>"""


def _clean_name(name: Any) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip()[:40]


def ui_user(role: str, name: str = "") -> dict:
    """Who a login is, for display. Name: the user name typed at login (this session, else the latest one
    for that login), else fleet.yaml `ui_users.<owner|guest>.name`, else a plain default. Colour from ui_users."""
    fleet = load_fleet()
    cfg = (getattr(fleet, "ui_users", None) or {}).get(role) or {}
    cfg = cfg if isinstance(cfg, dict) else {}
    default_name = "オーナー" if role == "owner" else "ゲスト"
    color = str(cfg.get("color") or ("blue" if role == "owner" else "pink"))
    return {"role": role, "name": _clean_name(name) or _latest_session_name(role) or _clean_name(cfg.get("name")) or default_name,
            "color": color if color in UI_COLORS else "gray"}


def family_devreq() -> bool:
    """Show the 要望 tab in Family? fleet.yaml `ui_users.owner.family_devreq` (off when unset; the guest never gets it this way)."""
    cfg = (getattr(load_fleet(), "ui_users", None) or {}).get("owner")
    return isinstance(cfg, dict) and cfg.get("family_devreq") is True


def guest_overview(tabs: list[str]) -> dict:
    """What the page needs to draw itself for a guest: no names, agents, costs or counts."""
    fleet = load_fleet()
    tz = ZoneInfo(fleet.timezone)
    return {"now": datetime.now(tz).isoformat(timespec="minutes"), "timezone": fleet.timezone, "owner": "",
            "auth": "", "has_samples": False, "budget": 0, "spent": 0, "agents": [], "counts": {},
            "queues": {}, "has_ticketing": False, "features": {t: True for t in tabs}, "guest": True,
            "deploy": deploy_state(), **spaces.info()}


class _Handler(BaseHTTPRequestHandler):
    index_html: str = ""
    token: str = ""
    allowed_hosts: set[str] = set()
    password: str = ""
    guest_password: str = ""
    guest_tabs: tuple[str, ...] = ("credit",)

    def log_message(self, fmt, *args):  # route access logs to our logger at debug level
        log.debug("ui %s - %s", self.address_string(), fmt % args)

    # --- guards ---
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in self.allowed_hosts

    def _role_for_password(self, pw: str) -> str | None:
        if self.password and hmac.compare_digest(pw.encode(), self.password.encode()):
            return "owner"
        if self.password and self.guest_password and hmac.compare_digest(pw.encode(), self.guest_password.encode()):
            return "guest"
        return None

    def _cookie_token(self) -> str:
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else ""

    def _session(self) -> dict | None:
        """The valid session of this request: only while the password it was opened with is still current."""
        entry = session_get(self._cookie_token())
        if not entry:
            return None
        current = {"owner": self.password, "guest": self.guest_password}.get(entry.get("role"), "")
        return entry if current and entry.get("pw") == _sha(current)[:16] else None

    def _role(self) -> str | None:
        """"owner", "guest" or None (not logged in), from the session cookie."""
        if not self.password:
            return "owner"  # no login configured (localhost use)
        entry = self._session()
        return entry["role"] if entry else None

    def _basic_ok(self) -> bool:
        return self._role() is not None

    def _redirect(self, location: str, cookie: str | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _login_page(self, error: bool) -> None:
        msg = '<p class="err">パスワードが違います</p>' if error else ""
        self._send(200, LOGIN_HTML.replace("__ERROR__", msg).encode("utf-8"), "text/html")

    def _form_body(self) -> dict:
        length = min(int(self.headers.get("Content-Length") or 0), 16 * 1024)
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        if "json" in (self.headers.get("Content-Type") or ""):
            try:
                data = json.loads(raw or "{}")
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def _do_login(self) -> None:
        if not self._host_ok():
            self._send(403, {"error": "host not allowed (set NAKAMA_UI_ALLOW_HOSTS)"})
            return
        if not self.password:
            self._redirect("/")
            return
        form = self._form_body()
        pw = str(form.get("password", ""))
        role = self._role_for_password(pw)
        if role is None:
            time.sleep(1)  # slow down guessing
            self._redirect("/login?e=1")
            return
        token = session_new(role, pw, str(form.get("username", "")))
        self._redirect("/", f"{SESSION_COOKIE}={token}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Lax")

    def _do_logout(self) -> None:
        session_drop(self._cookie_token())
        self._redirect("/login", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")

    def _me(self) -> dict:
        entry = self._session() if self.password else None
        return ui_user(self._role() or "owner", (entry or {}).get("name", ""))

    def _visitor_id(self) -> str:
        """The device id of a visitor (/guest, no login): from the cookie only, and only if it has the shape we issue."""
        try:
            morsel = SimpleCookie(self.headers.get("Cookie", "")).get(GUEST_COOKIE)
        except CookieError:
            return ""
        return morsel.value if morsel and _GUEST_ID_RE.match(morsel.value) else ""

    def _guest_cookie(self, gid: str) -> str:
        return f"{GUEST_COOKIE}={gid}; Path=/; Max-Age={365 * 86400}; HttpOnly; SameSite=Lax"

    def _uid(self) -> str:
        """The user id that owns chat logs and notes, decided here from who is asking (never from the request):
        "owner" (owner password), "family" (the family/guest-password login: the same on every device),
        or "g-<device id>" (a visitor without a login: one user per device, from its own cookie)."""
        role = self._role()
        if role == "owner":
            return "owner"
        if role == "guest":
            return "family"
        vid = self._visitor_id()
        if not vid:
            raise PermissionError("no user")
        return "g-" + vid

    def _serve_visitor_page(self) -> None:
        """/guest: no login. Issues this device its own id (cookie) and serves the page with only the three buttons."""
        if not self._host_ok():
            self._send(403, {"error": "host not allowed (set NAKAMA_UI_ALLOW_HOSTS)"})
            return
        if not self.password or self._role():
            self._redirect("/")
            return
        gid = self._visitor_id()
        new = not gid
        gid = gid or secrets.token_urlsafe(32)
        html = self.index_html.replace("__NAKAMA_TOKEN__", self.token).replace("__NAKAMA_GUEST_TABS__", "")
        html = html.replace("__NAKAMA_VISITOR__", "1").replace("__NAKAMA_GUEST_ID__", gid)
        raw = apply_icon_head(html).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if new:
            self.send_header("Set-Cookie", self._guest_cookie(gid))
        self.end_headers()
        self.wfile.write(raw)

    def _visitor_restore(self, body: dict) -> None:
        """The page's localStorage copy of the device id, offered when the cookie was lost: accepted only if it has
        the issued shape and a store for it exists (so no one can make up an id)."""
        gid = str(body.get("id", ""))
        if not _GUEST_ID_RE.match(gid) or not userstore.exists("g-" + gid):
            self._send(404, {"error": "unknown"})
            return
        raw = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", self._guest_cookie(gid))
        self.end_headers()
        self.wfile.write(raw)

    def _me_get(self, path: str) -> bool:
        uid = self._uid()
        if path == "/api/me/chat":
            self._dispatch(lambda: guestchat.history(uid))
        elif path == "/api/me/memo":
            self._dispatch(lambda: guestchat.notes(uid))
        else:
            return False
        return True

    def _me_post(self, path: str, body: dict) -> bool:
        uid = self._uid()
        if path == "/api/me/chat/send":
            self._dispatch(lambda: guestchat.send(uid, body.get("text", ""), self.client_address[0]))
        elif path == "/api/me/chat/delete":
            self._dispatch(lambda: guestchat.delete_messages(uid, str(body.get("id", "")), body.get("all") is True))
        elif path == "/api/me/memo/save":
            self._dispatch(lambda: guestchat.save_note(uid, body.get("text", ""), str(body.get("id", ""))))
        elif path == "/api/me/memo/delete":
            self._dispatch(lambda: guestchat.delete_note(uid, str(body.get("id", ""))))
        else:
            return False
        return True

    def _approvers(self) -> list[dict]:
        """Who must approve a credit month: the owner, plus the guest when a guest login exists."""
        return [ui_user("owner")] + ([ui_user("guest")] if self.password and self.guest_password else [])

    def _readers(self) -> list[dict]:
        """Whose reading the 論語 tab shows side by side: the owner, plus the guest when a guest login exists."""
        return self._approvers()

    def _guest_allowed(self, path: str) -> bool:
        if path == "/api/overview" or path.startswith("/api/me/"):  # /api/me/*: the caller's own chat and notes
            return True
        if path in ("/api/devreq/attach", "/api/devreq/image"):
            return False  # screenshots are the owner's only
        return any(path.startswith(prefix) for t in self.guest_tabs for prefix in GUEST_TAB_APIS.get(t, ()))

    def _guard(self, api: bool, path: str = "") -> bool:
        if not self._host_ok():
            self._send(403, {"error": "host not allowed (set NAKAMA_UI_ALLOW_HOSTS)"})
            return False
        role = self._role()
        if role is None and api and path.startswith(VISITOR_APIS) and self._visitor_id():
            # a visitor (device cookie, no login) reaches only its own chat / notes
            if not hmac.compare_digest(self.headers.get("X-Nakama-Token", ""), self.token):
                self._send(403, {"error": "bad token (reload the page)"})
                return False
            return True
        if role is None:
            if api:
                self._send(401, {"error": "login required"})
            else:
                self._redirect("/login")
            return False
        if api and not hmac.compare_digest(self.headers.get("X-Nakama-Token", ""), self.token):
            # a tab left open across a restart still polls (with the old token): it is open, so count it
            _mark_ui_seen()
            self._send(403, {"error": "bad token (reload the page)"})
            return False
        if api and role == "guest" and not self._guest_allowed(path):
            self._send(403, {"error": "forbidden for this login"})
            return False
        if api:
            _mark_ui_seen()
        return True

    # --- responses ---
    def _send(self, code: int, body, content_type: str = "application/json", headers: dict | None = None) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _json_body(self, limit: int = 1024 * 1024) -> dict:
        # 1 MB is plenty for a pasted month-long Teams thread while still bounding memory.
        length = min(int(self.headers.get("Content-Length") or 0), limit)
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return {}

    def _kaji_post(self, path: str, body: dict) -> None:
        from .family import kaji
        ws, me = str(body.get("week", "")), self._me()
        if path == "/api/kaji/new":
            self._dispatch(lambda: kaji.new_week(ws, me, str(body.get("carry") or "rest")))
        elif path == "/api/kaji/save":
            self._dispatch(lambda: kaji.save_week(ws, dict(body.get("board") or {}), str(body.get("base", "")), me))
        elif path == "/api/kaji/photo":
            self._dispatch(lambda: kaji.save_photo(ws, str(body.get("data", "")), me))
        elif path == "/api/kaji/read":
            self._dispatch(lambda: kaji.start_read(ws, me))
        elif path == "/api/kaji/undo":
            self._dispatch(lambda: kaji.undo_read(ws, me))
        elif path == "/api/kaji/delete":
            if self._role() == "guest":  # deleting a whole week (and its photo) is the owner's call
                self._send(403, {"error": "forbidden: 週の削除はオーナーだけができます"})
                return
            self._dispatch(lambda: kaji.delete_week(ws, me))
        else:
            self._send(404, {"error": "not found"})

    def _dispatch(self, fn) -> None:
        try:
            self._send(200, fn())
        except (ValueError, KeyError, chat.ChatError, NoteError, VaultError, WbsError, DeckError, ScriptError) as exc:
            self._send(400, {"error": str(exc)})
        except PermissionError as exc:
            self._send(403, {"error": f"forbidden: {exc}"})
        except FileNotFoundError as exc:
            self._send(404, {"error": f"not found: {exc}"})
        except ConfigError as exc:
            self._send(500, {"error": f"config error: {exc}"})
        except Exception as exc:  # noqa: BLE001 - never kill the server thread
            log.exception("ui handler failed")
            self._send(500, {"error": f"internal error: {exc}"})

    # --- routes ---
    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/login":
            if not self._host_ok():
                self._send(403, {"error": "host not allowed (set NAKAMA_UI_ALLOW_HOSTS)"})
            elif not self.password or self._role():
                self._redirect("/")
            else:
                self._login_page(q.get("e") == "1")
            return
        if url.path == "/guest":
            self._serve_visitor_page()
            return
        if url.path in ("/", "/index.html"):
            if not self._guard(api=False):
                return
            guest = ",".join(self.guest_tabs) if self._role() == "guest" else ""
            html = self.index_html.replace("__NAKAMA_TOKEN__", self.token).replace("__NAKAMA_GUEST_TABS__", guest)
            html = html.replace("__NAKAMA_VISITOR__", "").replace("__NAKAMA_GUEST_ID__", "")
            html = apply_icon_head(html)
            self._send(200, html.encode("utf-8"), "text/html")
            return
        if url.path in ICON_ROUTES:  # no login: iOS fetches home-screen icons without the session cookie
            if not self._host_ok():
                self._send(403, {"error": "host not allowed (set NAKAMA_UI_ALLOW_HOSTS)"})
                return
            raw = icon_bytes(ICON_ROUTES[url.path])
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)
            return
        if not url.path.startswith("/api/"):
            self._send(404, {"error": "not found"})
            return
        if not self._guard(api=True, path=url.path):
            return
        if url.path == "/api/icon":  # owner only: a guest is refused by _guard (not in GUEST_TAB_APIS)
            self._dispatch(icon_state)
            return
        if url.path.startswith("/api/me/") and self._me_get(url.path):
            return
        if url.path == "/api/overview" and self._role() == "guest":
            self._dispatch(lambda: guest_overview(list(self.guest_tabs)) | {"me": self._me(), "people": self._approvers()})
            return

        def list_kind():
            if q.get("kind") not in KINDS:
                raise ValueError(f"bad kind: {q.get('kind')}")
            return _list_kind(q["kind"], q.get("samples", "1") != "0", q.get("alerts", "1") != "0")

        if url.path == "/api/overview":
            self._dispatch(lambda: overview(q.get("samples", "1") != "0") | {"me": self._me(), "people": self._approvers()})
        elif url.path == "/api/list":
            self._dispatch(list_kind)
        elif url.path == "/api/file":
            def read():
                path = _safe_path(q["path"])
                if path.stat().st_size > MAX_FILE_BYTES:
                    raise ValueError("file too large to show")
                return {"path": q["path"], "content": path.read_text(encoding="utf-8", errors="replace"),
                        "editable_status": sorted(_editable(path))}
            self._dispatch(read)
        elif url.path == "/api/meeting-prompts":
            self._dispatch(meeting_prompts_list)
        elif url.path == "/api/guide":
            self._dispatch(lambda: {"content": GUIDE_MD.read_text(encoding="utf-8"), "references": reference_pdfs()})
        elif url.path == "/api/reference":
            # q128: raw PDF bytes for the embedded preview (fetched with the token, shown via a blob URL)
            try:
                path = _reference_path(q.get("name", ""))
            except (FileNotFoundError, PermissionError) as exc:
                self._send(404, {"error": f"not found: {exc}"})
                return
            self._send(200, path.read_bytes(), "application/pdf")
        elif url.path == "/api/attendance/calendar":
            self._dispatch(lambda: attendance_calendar(int(q.get("days", 14)), int(q.get("offset", 0)), q.get("past") == "all", int(q.get("ahead", 61))))
        elif url.path == "/api/kihyo":
            self._dispatch(kihyo_overview)
        elif url.path == "/api/kihyo/notefmt":  # 備考の整形: proposals for the open cards' descriptions
            from .work import notefmt
            self._dispatch(notefmt.summary)
        elif url.path == "/api/kihyo/log":
            self._dispatch(lambda: kihyo_log(q.get("name", "")))
        elif url.path == "/api/chats":
            self._dispatch(lambda: {"chats": chat.list_chats()})
        elif url.path == "/api/chats/events":
            self._dispatch(lambda: {"events": chat.events(q.get("chat", ""), int(q.get("after", 0))),
                                    "running": _chat_running(q.get("chat", ""))})
        elif url.path == "/api/memo/image":  # a memo photo, fetched with the token and shown via a blob URL
            from . import memos
            try:
                path = memos.image_path(q.get("name", ""))
            except FileNotFoundError:
                self._send(404, {"error": "not found"})
                return
            self._send(200, path.read_bytes(), memos.MIME[path.suffix[1:]])
        elif url.path == "/api/memo/detail":
            self._dispatch(lambda: memo_detail(q.get("memo", "")))
        elif url.path == "/api/kihyo/job":
            self._dispatch(lambda: manual_job(q.get("job", "")))
        elif url.path == "/api/costs":
            self._dispatch(lambda: costs_summary(str(q.get("month", ""))[:7]))
        elif url.path == "/api/schedule":
            self._dispatch(schedule_today)
        elif url.path == "/api/notifications":
            self._dispatch(lambda: notifications(q.get("acked") == "1", q.get("samples", "1") != "0"))
        elif url.path == "/api/routines":
            self._dispatch(lambda: routine_month(q.get("month", ""), q.get("all") != "1"))
        elif url.path == "/api/holidays":
            from . import bizdays
            self._dispatch(lambda: {"holidays": [{"date": d, **v, "kind": bizdays.holiday_kind(d)} for d, v in sorted(bizdays.holidays().items())
                                                 if d >= q.get("from", "0000")]})
        elif url.path == "/api/notes":
            from . import routines
            self._dispatch(lambda: {"notes": routines.notes(q.get("key", ""))})
        elif url.path.startswith("/api/workplan"):
            from .work import workplan
            sub = url.path[len("/api/workplan"):]
            if sub == "":
                self._dispatch(lambda: workplan.summary(str(q.get("month", ""))[:7]))
            elif sub == "/plan":
                self._dispatch(lambda: workplan.propose_plan(str(q.get("date", ""))[:10] or date.today().isoformat()))
            elif sub == "/actuals":
                self._dispatch(lambda: workplan.propose_actuals(str(q.get("date", ""))[:10] or date.today().isoformat()))
            elif sub == "/suggest":
                self._dispatch(lambda: {"items": workplan.suggest(str(q.get("q", ""))[:200])})
            else:
                self._send(404, {"error": "not found"})
        elif url.path == "/api/routines/playbook":
            from . import playbooks
            self._dispatch(lambda: playbooks.view(q.get("id", ""), q.get("month", "")))
        elif url.path == "/api/mail":  # one imported mail: summary / judgement / draft / learned rules
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.detail(str(q.get("id", ""))[:12]))
        elif url.path == "/api/mail/monitor":  # alert mail: kinds x hours, bursts, past memos
            from .work import mailtriage
            if q.get("unit") == "day":  # one slot per day, `days` back
                self._dispatch(lambda: mailtriage.monitor_board(hours=max(2, min(60, int(q.get("days") or 14))), unit="day"))
            else:
                self._dispatch(lambda: mailtriage.monitor_board(hours=max(6, min(72, int(q.get("hours") or 24)))))
        elif url.path == "/api/outlook":  # Outlook import: settings + last run (Work only)
            from .work import outlookmail
            self._dispatch(lambda: outlookmail.status() | {"work": spaces.has("work")})
        elif url.path == "/api/teams":  # Teams import: settings, folder check, last run, the setup guide (Work only)
            from .work import teamsmsg
            self._dispatch(lambda: teamsmsg.status() | {"work": spaces.has("work")})
        elif url.path == "/api/intake":  # 仕事を投げる: recent throws (newest first) and whether the folder root is set
            from .work import intake
            def _intake_view():
                try:
                    base, err = str(intake.root()), ""
                except intake.IntakeError as exc:
                    base, err = "", str(exc)
                intake.recover_stale()  # 段取り中 left by a restart: done (folder found) or 中断
                items = intake.load()[-15:][::-1]
                from .work import wbs
                for it in items:  # link to the WBS tab
                    if it.get("wbs_file"):
                        it["wbs_id"] = wbs.file_id(Path(it["wbs_file"]))
                return {"items": items, "root": base, "error": err}
            self._dispatch(_intake_view)
        elif url.path == "/api/improve":  # 改善ループ: the cycles, the loop's settings and the usage of the period
            from . import improve, usage
            def _improve_view():
                d = improve.load()
                return {"cycles": d["cycles"][-10:][::-1], "interval_days": d["interval_days"], "enabled": improve.enabled(),
                        "running": improve.running(), "due": improve.due(), "usage": usage.stats(int(d["interval_days"]))}
            self._dispatch(_improve_view)
        elif url.path == "/api/askai":  # q170: a space's threads (a guest sees shared Family ones only)
            from . import askai
            self._dispatch(lambda: askai.listing(q.get("space", ""), guest=self._role() == "guest"))
        elif url.path == "/api/runs/trace":  # 思考の流れ: an agent's latest (or a chosen) run as events
            from . import traces
            agent = q.get("agent", "")

            def run_flow():
                runs = traces.recent(agent)
                if not runs:
                    return {"agent": agent, "runs": [], "events": [], "running": False}
                f = q.get("file") or runs[0]["file"]
                r = traces.flow(f)
                r["running"] = r["running"] and f == runs[0]["file"] and _is_running(agent)  # a crashed run is not "running"
                return r | {"agent": agent, "runs": runs}
            self._dispatch(run_flow)
        elif url.path == "/api/memoreview":  # q174: the skill and recent review sessions
            from .work import memoreview
            self._dispatch(memoreview.listing)
        elif url.path == "/api/memoreview/session":
            from .work import memoreview
            self._dispatch(lambda: memoreview.get(q.get("id", "")))
        elif url.path == "/api/agents":  # owner only: not in GUEST_TAB_APIS, so _guard refuses a guest
            from . import agentdesk
            self._dispatch(agentdesk.listing)
        elif url.path == "/api/agents/detail":
            from . import agentdesk
            self._dispatch(lambda: agentdesk.detail(q.get("name", "")))
        elif url.path == "/api/shops":  # owner only (personal data)
            from . import shops
            self._dispatch(shops.listing)
        elif url.path == "/api/askai/thread":
            from . import askai
            self._dispatch(lambda: askai.get(q.get("id", ""), guest=self._role() == "guest"))
        elif url.path == "/api/askai/file":  # a file the model made (fetched with the token, shown via a blob URL)
            from . import askai, askai_out
            try:
                path = askai.file_path(q.get("id", ""), q.get("name", ""), guest=self._role() == "guest")
            except (FileNotFoundError, ValueError):
                self._send(404, {"error": "not found"})
                return
            except PermissionError:
                self._send(403, {"error": "forbidden"})
                return
            self._send(200, path.read_bytes(), askai_out.MIME[path.suffix[1:]])
        elif url.path == "/api/tasks/hidden":
            self._dispatch(hidden_tasks)
        elif url.path == "/api/tasks/all":
            self._dispatch(lambda: unified_tasks(q.get("done") == "1", q.get("month", "")))
        elif url.path == "/api/note/raw":
            from . import todo_note
            self._dispatch(todo_note.read_raw)
        elif url.path == "/api/devreq":
            from . import devreq
            guest = self._role() == "guest"
            from . import devimpl, devtriage  # not cronja: a local import makes it local to all of do_GET (/api/cron/help)
            devimpl.ingest()  # the devbox's finished work shows up on the next look
            devimpl.check_prs()  # merged PRs -> 完了 (GitHub public API, at most every 10 minutes)
            if not guest:
                from . import mcp_survey
                mcp_survey.save()  # the MCP survey memo lands on its request (owner only; no-op once saved)
            self._dispatch(lambda: {"requests": devreq.with_turns(devreq.for_family() if guest else devreq.load()),
                                    "implement": {} if guest else devimpl.status()
                                    | {"schedule_ja": cronja.describe(devimpl.schedule())},
                                    "statuses": devreq.STATUSES, "guest": guest, "repo": build_info()["repo"],
                                    "triage": devtriage.state() | {"schedule_ja": cronja.describe(devtriage.schedule()),
                                                                                   "next": devtriage.next_run()}})
        elif url.path == "/api/devreq/image":  # owner only (_guard); fetched with the token, shown via a blob URL
            from . import devreq
            try:
                path = devreq.attachment_path(q.get("name", ""))
            except FileNotFoundError:
                self._send(404, {"error": "not found"})
                return
            from urllib.parse import quote
            info = devreq.file_info(path.name)
            mime = devreq.ATTACH_MIME.get(path.suffix[1:])
            disp = "inline" if mime else "attachment"  # only images / PDF are shown in the browser; the rest downloads
            self._send(200, path.read_bytes(), mime or "application/octet-stream",
                       {"Content-Disposition": f"{disp}; filename=\"{path.name}\"; filename*=UTF-8''{quote(info['orig'])}"})
        elif url.path == "/api/cron/help":
            self._dispatch(lambda: {"help": cronja.HELP})
        elif url.path == "/api/deckprep":
            from .work import deckprep
            self._dispatch(deckprep.status)
        elif url.path == "/api/deckprep/board":  # one row per meeting date: prep / day / follow-up steps left
            from .work import meetsteps
            self._dispatch(meetsteps.board)
        elif url.path == "/api/timesheet":
            from .work import timesheet
            self._dispatch(lambda: timesheet.overview(str(q.get("month", ""))[:7]))
        elif url.path == "/api/study":  # 勉強部屋: the study folder (read only)
            from .work import study
            room = str(q.get("room", "0"))
            self._dispatch(lambda: study.overview(int(room) if room.isdigit() else 0))
        elif url.path == "/api/payroll":  # 給与計算: formulas from the local config/payroll.yaml
            from .work import payroll
            self._dispatch(lambda: payroll.overview(str(q.get("month", ""))[:7], str(q.get("basis", ""))[:10]))
        elif url.path == "/api/overtime":
            from .work import overtime
            self._dispatch(lambda: overtime.month_summary(_month_or_current(q.get("month", ""))))
        elif url.path == "/api/memo/history":
            self._dispatch(memo_history)
        elif url.path == "/api/rongo":
            from .personal import rongo
            who = self._role() or "owner"
            self._dispatch(lambda: rongo.status(q.get("id", ""), user=who, people=self._readers()))
        elif url.path == "/api/sysmon":  # owner only (not in GUEST_TAB_APIS); 404 while sysmon is off
            from . import sysmon
            self._dispatch(sysmon.view)
        elif url.path == "/api/mtg":  # owner only (not in GUEST_TAB_APIS); 404 while the MTG tab is off
            from .personal import mtg
            self._dispatch(mtg.view)
        elif url.path == "/api/morning":  # owner only (not in GUEST_TAB_APIS): asa's 今朝のサマリー
            from .personal import morning
            self._dispatch(morning.view)
        elif url.path == "/api/private-mcp":  # owner only: not in GUEST_TAB_APIS, so _guard refuses a guest
            from .personal import private_mcp
            self._dispatch(private_mcp.status)
        elif url.path == "/api/mobile":  # owner only (not in GUEST_TAB_APIS)
            from . import mobile
            self._dispatch(mobile.view)
        elif url.path == "/api/credit/months":
            from .family import credit
            self._dispatch(credit.months)
        elif url.path == "/api/kaji":
            from .family import kaji
            self._dispatch(kaji.overview)
        elif url.path == "/api/kaji/week":
            from .family import kaji
            self._dispatch(lambda: kaji.week_view(q.get("week", "")))
        elif url.path == "/api/slidereq":
            self._dispatch(slidereq_list)
        elif url.path == "/api/slidereq/file":
            try:
                raw, mime = slidereq_file(q.get("job", ""), q.get("name", ""))
            except (ValueError, FileNotFoundError) as exc:
                self._send(404, {"error": str(exc)})
                return
            self._send(200, raw, mime)
        elif url.path == "/api/slidereq/slides":
            from .helpers import slides
            self._dispatch(lambda: {"slides": [dict(zip(("no", "layout", "title"), line.split("\t", 2)))
                                               for line in slides.list_slides(q.get("deck", "")).splitlines()]})
        elif url.path == "/api/house":
            from .family import house
            self._dispatch(house.view)
        elif url.path == "/api/house/file":  # a paper from the read-only folder; fetched with the token (blob URL)
            from .family import house
            try:
                raw, mime, name, inline = house.doc_bytes(q.get("path", ""))
            except (ValueError, PermissionError, FileNotFoundError) as exc:
                self._send(404, {"error": str(exc)})
                return
            from urllib.parse import quote
            disp = "inline" if inline else "attachment"  # PDF / images are shown in the page; the rest downloads
            self._send(200, raw, mime, {"Content-Disposition": f"{disp}; filename*=UTF-8''{quote(name)}"})
        elif url.path == "/api/kaji/photo":
            from .family import kaji
            try:
                raw, mime = kaji.photo_bytes(q.get("week", ""))
            except (ValueError, PermissionError, FileNotFoundError) as exc:
                self._send(404, {"error": str(exc)})
                return
            self._send(200, raw, mime)
        elif url.path == "/api/credit/month":
            from .family import credit
            self._dispatch(lambda: credit.month_view(q.get("month", ""), self._approvers()))
        elif url.path == "/api/credit/export":
            from .family import credit
            self._dispatch(lambda: credit.export_csv(q.get("month", "")))
        elif url.path == "/api/docs/suggest":
            from . import procdocs
            self._dispatch(lambda: {"docs": procdocs.suggest(q.get("name", "")), "roots": [str(r) for r in procdocs.roots()]})
        elif url.path == "/api/routines/schedule_preview":
            from . import routines
            self._dispatch(lambda: routines.schedule_preview(q.get("text", ""), _month_or_current(q.get("month", ""))))
        elif url.path == "/api/docs/browse":
            from . import procdocs
            self._dispatch(lambda: procdocs.browse(q.get("path", "")))
        elif url.path == "/api/docs/preview":
            from . import procdocs
            self._dispatch(lambda: procdocs.preview(q.get("path", "")))
        elif url.path == "/api/docs/file":
            from . import procdocs
            try:
                raw, mime = procdocs.file_bytes(q.get("path", ""))
            except (ValueError, FileNotFoundError) as exc:
                self._send(404, {"error": str(exc)})
                return
            self._send(200, raw, mime)
        elif url.path == "/api/routines/history":
            from . import routines
            self._dispatch(lambda: {"history": routines.history(q.get("id", ""), 6, _month_or_current(q.get("month", "")))})
        elif url.path == "/api/wbs":
            from .work import wbs
            self._dispatch(lambda: {"files": _ttl(("wbs-index",), 60, lambda: wbs.index(date.today()))})
        elif url.path == "/api/wbs/file":
            from .work import wbs
            self._dispatch(lambda: wbs.view(wbs.by_id(q.get("id", ""))) | {"aliases": wbs.owner_aliases(), "sync_minutes": wbs.sync_minutes(),
                                                                         "memo": wbs.read_memo(q.get("id", ""))})
        elif url.path == "/api/wbs/chat":  # the work folder's Claude Code: sessions, the chosen one's lines, 作業メモ.md
            from .work import folderchat
            self._dispatch(lambda: folderchat.view(str(q.get("id", ""))[:40], str(q.get("sid", ""))[:60]))
        elif url.path == "/api/wbs/mtime":
            # cheap change check for live views: the page re-reads the WBS only when the Excel was saved again
            from .work import wbs
            self._dispatch(lambda: {"mtime": wbs.by_id(q.get("id", "")).stat().st_mtime})
        elif url.path == "/api/wbs/overview":
            from .work import wbs
            self._dispatch(lambda: wbs.overview(date.today()))
        elif url.path == "/api/decks":
            from .work import decks
            self._dispatch(lambda: {"meetings": decks.overview(), "reviews": decks.reviews(), "running": _is_running("tensaku")})
        elif url.path == "/api/agenda":
            from .work import agenda, decks
            self._dispatch(lambda: {"items": agenda.load(), "suggestions": agenda.suggestions(),
                                    "meetings": [m["name"] for m in decks.meetings()]})
        elif url.path == "/api/brief":
            self._dispatch(latest_brief)
        elif url.path == "/api/reminders":
            from . import reminders
            self._dispatch(lambda: {"reminders": reminders.load()})
        elif url.path == "/api/projects":
            from . import projects
            self._dispatch(lambda: {"projects": projects.load()})
        elif url.path == "/api/vault":
            from . import vault
            self._dispatch(lambda: vault.configure() | {"root_ok": vault.root() is not None})
        elif url.path == "/api/vault/list":
            from . import vault
            self._dispatch(lambda: vault.listing(q.get("rel", ""), self.headers.get("X-Vault-Token", "")))
        elif url.path == "/api/vault/file":
            from . import vault
            self._dispatch(lambda: vault.read(q.get("rel", ""), self.headers.get("X-Vault-Token", "")))
        elif url.path == "/api/notifications/handled":
            self._dispatch(recent_handled)
        elif url.path == "/api/scripts":
            from . import scripts
            self._dispatch(lambda: {"scripts": scripts.listing()})
        elif url.path == "/api/scripts/result":
            from . import scripts
            self._dispatch(lambda: scripts.result(q.get("id", "")))
        elif url.path == "/api/completed":
            self._dispatch(completed_index)
        elif url.path == "/api/sources":
            self._dispatch(data_sources)
        elif url.path == "/api/tasks":
            self._dispatch(lambda: my_tasks(q.get("done") == "1"))
        elif url.path == "/api/mcp":  # owner only: not in GUEST_TAB_APIS, so _guard refuses a guest
            from . import mcp_gui
            self._dispatch(mcp_gui.overview)
        elif url.path == "/api/settings":
            self._dispatch(settings_files)
        elif url.path == "/api/settings/file":
            self._dispatch(lambda: read_setting(q.get("path", "")))
        elif url.path == "/api/log":
            self._dispatch(lambda: {"log": tail_log()})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/login":
            self._do_login()
            return
        if url.path == "/logout":
            self._do_logout()
            return
        if not self._guard(api=True, path=url.path):
            return
        # a chore-board photo (already shrunk by the browser) is the one larger upload; base64 adds a third
        if url.path == "/api/devreq/attach" and int(self.headers.get("Content-Length") or 0) > 12 * 1024 * 1024:
            self._send(413, {"error": "ファイルが大きすぎます（1 件 8 MB まで）"})
            return
        body = self._json_body(12 * 1024 * 1024 if url.path in ("/api/kaji/photo", "/api/devreq/attach", "/api/timesheet/import") else 28 * 1024 * 1024 if url.path == "/api/intake/throw" else 1024 * 1024)
        if url.path == "/api/guest/restore" and not self._role():
            self._visitor_restore(body)
            return
        if url.path.startswith("/api/me/") and self._me_post(url.path, body):
            return
        if url.path == "/api/run":
            self._dispatch(lambda: {"message": start_run(str(body.get("agent", "")))})
        elif url.path == "/api/request":
            self._dispatch(lambda: {"path": create_request(str(body.get("text", "")))})
        elif url.path == "/api/attendance/mine":
            self._dispatch(lambda: {"path": add_my_attendance(
                str(body.get("date", "")), str(body.get("kind", "")),
                str(body.get("hours", "")), str(body.get("memo", "")))})
        elif url.path == "/api/attendance/paste":
            self._dispatch(lambda: {"path": save_paste(str(body.get("source", "")), str(body.get("text", "")))})
        elif url.path == "/api/kihyo/notefmt/propose":
            from .work import notefmt
            self._dispatch(notefmt.start)
        elif url.path == "/api/kihyo/notefmt/edit":
            from .work import notefmt
            self._dispatch(lambda: notefmt.edit(str(body.get("id", "")), list(body.get("lines") or []), bool(body.get("pick"))))
        elif url.path == "/api/kihyo/notefmt/send":  # writes into the ticket folder: Power Automate acts on it
            from .work import notefmt
            self._dispatch(notefmt.send)
        elif url.path == "/api/kihyo/manual":
            self._dispatch(lambda: start_manual_job(str(body.get("mode", "")), str(body.get("text", "")), str(body.get("cycle", ""))))
        elif url.path == "/api/kihyo/approve":
            self._dispatch(lambda: approve_manual_job(str(body.get("job", "")), list(body.get("tasks") or []),
                                                      list(body.get("closes") or []), body.get("confirm")))
        elif url.path == "/api/chats/new":
            self._dispatch(lambda: chat.new_chat(str(body.get("model") or chat.MODELS[0])))
        elif url.path == "/api/scripts/run":
            from . import scripts
            self._dispatch(lambda: scripts.run(str(body.get("id", ""))))
        elif url.path == "/api/notifications/react":
            self._dispatch(lambda: add_reaction(body))
        elif url.path == "/api/scripts/plans":
            from . import scripts
            self._dispatch(lambda: scripts.save_plans(str(body.get("id", "")), body.get("values") or {}))
        elif url.path == "/api/chats/actions":
            self._dispatch(lambda: chat.set_actions(str(body.get("chat", "")), body.get("on") is True))
        elif url.path == "/api/chats/send":
            self._dispatch(lambda: send_chat(str(body.get("chat", "")), str(body.get("text", ""))))
        elif url.path == "/api/tasks/star":
            self._dispatch(lambda: star_task(body))
        elif url.path == "/api/tasks/done":
            self._dispatch(lambda: complete_task(body))
        elif url.path == "/api/tasks/assign":
            self._dispatch(lambda: assign_task(body))
        elif url.path == "/api/tasks/delete":
            self._dispatch(lambda: delete_task(body))
        elif url.path == "/api/devreq/add":
            from . import devreq
            me = self._me()
            guest = me["role"] == "guest"
            files = [] if guest or not isinstance(body.get("attachments"), list) else body["attachments"]
            self._dispatch(lambda: devreq.add(str(body.get("text", "")), note="" if guest else str(body.get("note", "")),
                                              by=me["role"], by_name=me["name"], family=bool(body.get("family")),
                                              attachments=files))
        elif url.path == "/api/devreq/attach":  # owner only (_guard): one base64 image -> its stored name
            from . import devreq
            self._dispatch(lambda: {"name": devreq.save_attachment(str(body.get("data", "")), str(body.get("filename", "")))})
        elif url.path == "/api/devreq/implement":
            from . import devimpl
            if self._role() == "guest":
                self._send(403, {"error": "forbidden for this login"})
            else:
                self._dispatch(lambda: devimpl.enqueue([str(body["id"])] if body.get("id") else None))
        elif url.path == "/api/devreq/implement_bulk":
            from . import devimpl
            if self._role() == "guest":
                self._send(403, {"error": "forbidden for this login"})
            else:
                self._dispatch(devimpl.enqueue_bulk)
        elif url.path == "/api/devreq/triage":
            from . import devtriage
            if self._role() == "guest":
                self._send(403, {"error": "forbidden for this login"})
            else:
                self._dispatch(lambda: devtriage.start([str(body["id"])] if body.get("id") else None))
        elif url.path == "/api/devreq/turn":  # owner only: answers to the latest question turn
            from . import devreq
            if self._role() == "guest":
                self._send(403, {"error": "forbidden for this login"})
            else:
                self._dispatch(lambda: devreq.answer_turn(str(body.get("id", "")), int(body.get("n", 0)),
                                                          [str(a) for a in (body.get("answers") or [])]))
        elif url.path == "/api/devreq/update":
            from . import devreq
            self._dispatch(lambda: devreq.update(str(body.get("id", "")), body.get("status"), body.get("note"),
                                                 body.get("change"), body.get("usage"), body.get("instruction"),
                                                 None if body.get("family") is None else bool(body.get("family")),
                                                 guest=self._role() == "guest", pr=body.get("pr")))
        elif url.path == "/api/profile":
            self._dispatch(lambda: save_profile(str(body.get("name", "")), str(body.get("signature", ""))))
        elif url.path == "/api/run_all":
            self._dispatch(start_run_all)
        elif url.path == "/api/timesheet/import":  # blocking: Claude reads the screenshot (20-60 s)
            from .work import timesheet
            self._dispatch(lambda: timesheet.import_image(str(body.get("image", "")), str(body.get("type") or "image/jpeg")))
        elif url.path == "/api/deckprep/prepare":  # blocking: PowerPoint edits the deck (20-90 s)
            from .work import deckprep
            _ttl_cache.pop(("deckprep", datetime.now().date().isoformat()), None)
            self._dispatch(lambda: deckprep.prepare(str(body.get("id", "")), on=str(body.get("on") or "")))
        elif url.path == "/api/deckprep/todo":  # blocking: Claude + PowerPoint on this week's deck
            from .work import deckprep
            self._dispatch(lambda: deckprep.update_todo(str(body.get("id", ""))))
        elif url.path == "/api/deckprep/agenda":  # blocking: PowerPoint, this month's agenda layout
            from .work import deckprep
            self._dispatch(lambda: deckprep.update_agenda(str(body.get("id", ""))))
        elif url.path == "/api/deckprep/houpa":  # blocking: PowerPoint, the "check the other meeting's deck" page
            from .work import deckprep
            self._dispatch(lambda: deckprep.add_houpa_check(str(body.get("id", ""))))
        elif url.path == "/api/deckprep/unbadge":  # blocking: PowerPoint removes the badges
            from .work import deckprep
            self._dispatch(lambda: deckprep.remove_badges(str(body.get("id", ""))))
        elif url.path == "/api/deckprep/step":
            from .work import meetsteps
            self._dispatch(lambda: meetsteps.check(str(body.get("id", "")), str(body.get("date", "")),
                                                   int(body.get("index", -1)), bool(body.get("done"))))
        elif url.path == "/api/deckprep/off":
            from .work import meetsteps
            self._dispatch(lambda: meetsteps.set_off(str(body.get("id", "")), str(body.get("date", "")), bool(body.get("off"))))
        elif url.path == "/api/deckprep/check":
            from .work import deckprep
            self._dispatch(lambda: deckprep.check(str(body.get("id", "")), int(body.get("index", -1)), bool(body.get("done"))))
        elif url.path == "/api/timesheet/read":  # blocking (1-2 min): the configured reader signs in and reads one period
            from .work import timesheet
            self._dispatch(lambda: timesheet.import_from_reader(str(body.get("period") or "")[:10]))
        elif url.path == "/api/timesheet/undo":
            from .work import timesheet
            self._dispatch(timesheet.undo_last)
        elif url.path == "/api/timesheet/export":
            from .work import timesheet
            self._dispatch(timesheet.export_xlsx)
        elif url.path == "/api/overtime/add":
            from .work import overtime
            self._dispatch(lambda: overtime.add(str(body.get("date", "")), str(body.get("start", "")),
                                                str(body.get("end", "")), str(body.get("reason", ""))))
        elif url.path == "/api/overtime/delete":
            from .work import overtime
            self._dispatch(lambda: (overtime.delete(str(body.get("date", "")), str(body.get("start", ""))) or {"ok": True}))
        elif url.path == "/api/notify/test":
            from .notify import notify_all
            self._dispatch(lambda: notify_all(load_fleet().notify, "ダッシュボードからのテスト通知です。", "テスト通知"))
        elif url.path == "/api/tasks/due":
            self._dispatch(lambda: set_task_due(body))
        elif url.path == "/api/wbs/update":
            from .work import wbs
            def wbs_update():
                r = wbs.stage(str(body.get("id", "")), str(body.get("sheet", "")), int(body.get("row", 0)),
                              str(body.get("field", "")), str(body.get("value", "")), str(body.get("reason", "")),
                              expected_no=str(body.get("no", "")))
                for k in (("wbs-index",), ("wbs-mine",)):  # the task list must show the change right away
                    _ttl_cache.pop(k, None)
                return r
            self._dispatch(wbs_update)
        elif url.path == "/api/wbs/chat/send":  # one message to Claude Code in the work folder (a child process answers)
            from .work import folderchat
            self._dispatch(lambda: folderchat.send(str(body.get("id", ""))[:40], str(body.get("text", "")), str(body.get("sid", ""))[:60]))
        elif url.path == "/api/wbs/chat/answer":  # 実行する / やめる for a command Claude wants to run
            from .work import folderchat
            self._dispatch(lambda: folderchat.answer(str(body.get("id", ""))[:40], str(body.get("ask", ""))[:40],
                                                     bool(body.get("allow")), str(body.get("note", ""))))
        elif url.path == "/api/wbs/chat/memo":  # 作業メモ.md written from the WBS page
            from .work import folderchat
            self._dispatch(lambda: folderchat.save_memo(str(body.get("id", ""))[:40], str(body.get("text", ""))[:200000]))
        elif url.path == "/api/wbs/memo":
            from .work import wbs
            self._dispatch(lambda: wbs.add_memo(str(body.get("id", "")), str(body.get("text", "")), str(body.get("who", ""))))
        elif url.path == "/api/wbs/open":
            # open a discovered WBS (or its folder) on this PC: only paths found by discovery, never arbitrary ones
            from .work import wbs
            def wbs_open():
                path = wbs.by_id(str(body.get("id", "")))
                target = path.parent if body.get("what") == "folder" else path
                if not hasattr(os, "startfile"):
                    raise ValueError("この OS ではファイルを開けません")
                os.startfile(str(target))  # noqa: S606 - local desktop app, path comes from discovery
                return {"ok": True, "opened": str(target)}
            self._dispatch(wbs_open)
        elif url.path == "/api/outlook/fetch":  # 「Outlook から取り込む」 (read only)
            from .work import outlookmail
            def outlook_fetch():
                if not spaces.has("work"):
                    raise ValueError("Outlook の取り込みは Work だけです")
                if not outlookmail.settings()["enabled"]:
                    raise ValueError("fleet.yaml の outlook.enabled が true になっていません")
                r = outlookmail.fetch()
                from .work import mailtriage
                mailtriage.triage_async()  # Claude reads them in the background (a few seconds per mail)
                return r
            self._dispatch(outlook_fetch)
        elif url.path == "/api/teams/fetch":  # 「Teams を今すぐ取り込む」 (reads the Power Automate folder)
            from .work import teamsmsg
            def teams_fetch():
                if not spaces.has("work"):
                    raise ValueError("Teams の取り込みは Work だけです")
                r = teamsmsg.fetch()
                if r["added"]:
                    from .work import mailtriage
                    mailtriage.triage_async()
                return r
            self._dispatch(teams_fetch)
        elif url.path == "/api/intake/retry":  # 中断した「仕事を投げる」をやり直す
            from .work import intake
            self._dispatch(lambda: intake.retry(str(body.get("id", ""))[:20]))
        elif url.path == "/api/mail/judge":  # 返信不要 / 返信が必要 / 返信した / もう一度判定
            from .work import mailtriage
            def mail_judge():
                r = mailtriage.set_judgement(str(body.get("id", ""))[:12], str(body.get("status", "")))
                if body.get("status") == "triage":
                    mailtriage.triage_async()
                return r
            self._dispatch(mail_judge)
        elif url.path == "/api/mail/read-folder":  # このフォルダを全部読んだに (Outlook too, in the background)
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.read_folder(str(body.get("folder", ""))[:300]))
        elif url.path == "/api/mail/report":  # 報告の文面案を作り直す (outlook.report_assist mails)
            from .work import mailtriage
            def mail_report():
                mid = str(body.get("id", ""))[:12]
                if mailtriage.report_draft(mid) is None:
                    raise ValueError("このメールは報告の文面案の対象ではありません（fleet.yaml outlook.report_assist）")
                return mailtriage.detail(mid)
            self._dispatch(mail_report)
        elif url.path == "/api/mail/escalate":  # ⚡ エスカレを作る (one Claude call)
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.escalate(str(body.get("id", ""))[:12]))
        elif url.path == "/api/mail/escalation":  # the owner's call on an escalation: タスクにする / タスクにしない
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.decide_escalation(str(body.get("id", ""))[:12], str(body.get("decision", "")),
                                                               str(body.get("title", ""))[:200], str(body.get("due", ""))[:10]))
        elif url.path == "/api/mail/monitor/hide":  # alert board: hide / show a tag (e.g. SYS-IF) or one kind
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.set_hidden(str(body.get("tag", ""))[:60], str(body.get("kind", ""))[:300], body.get("hide", True) is not False))
        elif url.path == "/api/mail/monitor/purge":  # alert board: bulk-delete old alerts (dry_run counts first)
            from .work import mailtriage
            tags = body.get("tags")
            tags = [str(t)[:60] for t in tags][:100] if isinstance(tags, list) else None
            kinds = body.get("kinds")
            kinds = [str(k)[:300] for k in kinds][:100] if isinstance(kinds, list) else None
            days = body.get("days")
            self._dispatch(lambda: mailtriage.purge_alerts(max(0, min(3650, int(30 if days in (None, "") else days))), tags,
                                                          bool(body.get("untagged")), max(0, int(body.get("limit") or 0)),
                                                          body.get("dry_run", True) is not False, kinds=kinds,
                                                          keyword=str(body.get("keyword") or "")[:100]))
        elif url.path == "/api/mail/monitor/tag":  # alert board: the owner's own tag on kinds whose name contains `match`
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.tag_rule(str(body.get("tag", "")), str(body.get("match", "")), bool(body.get("remove"))))
        elif url.path == "/api/mail/monitor/memo":  # alert board: a judgement memo on a kind / one error text of it
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.kind_memo(str(body.get("kind", ""))[:300], str(body.get("text", ""))[:1000], str(body.get("variant", ""))[:500]))
        elif url.path == "/api/mail/memo":  # memo on a mail -> kept + 御用聞き shares it with every agent
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.save_memo(str(body.get("id", ""))[:12], str(body.get("text", ""))[:4000]))
        elif url.path == "/api/mail/draft":  # the owner's edited reply (the edit is feedback)
            from .work import mailtriage
            self._dispatch(lambda: mailtriage.save_draft(str(body.get("id", ""))[:12], str(body.get("text", ""))[:20000]))
        elif url.path == "/api/mail/outlook":  # open the mail / a reply window in Outlook (never sends)
            from .work import outlookmail
            self._dispatch(lambda: outlookmail.open_in_outlook(str(body.get("id", ""))[:12], bool(body.get("reply")),
                                                              str(body.get("text", ""))[:20000]))
        elif url.path == "/api/reload":  # 「🔄 最新を読み込む」 on any tab that reads Excel / Markdown
            self._dispatch(lambda: reload_tab(str(body.get("tab", ""))[:40]))
        elif url.path == "/api/wbs/reload":  # 「最新の Excel を読み込む」
            from .work import wbs
            def wbs_reload():
                r = wbs.reload(str(body.get("id", "")))
                for k in (("wbs-index",), ("wbs-mine",)):
                    _ttl_cache.pop(k, None)
                return r
            self._dispatch(wbs_reload)
        elif url.path in ("/api/wbs/flush", "/api/wbs/discard"):
            from .work import wbs
            def wbs_flush():
                r = wbs.flush(str(body.get("id", ""))) if url.path.endswith("flush") else wbs.discard(str(body.get("pid", "")))
                for k in (("wbs-index",), ("wbs-mine",)):
                    _ttl_cache.pop(k, None)
                return r
            self._dispatch(wbs_flush)
        elif url.path == "/api/slidereq/start":
            self._dispatch(lambda: slidereq_start(body))
        elif url.path == "/api/decks/job":
            self._dispatch(lambda: deck_job(str(body.get("kind", "")), str(body.get("meeting", "")), str(body.get("path", ""))))
        elif url.path == "/api/decks/template":
            from .work import decks
            self._dispatch(lambda: {"path": decks.save_template(str(body.get("meeting", "")))})
        elif url.path == "/api/agenda/add":
            from .work import agenda
            self._dispatch(lambda: agenda.add(str(body.get("meeting", "")), str(body.get("topic", "")), str(body.get("owner", "")),
                                              str(body.get("next_action", "")), str(body.get("due", "")), str(body.get("status") or "carry")))
        elif url.path == "/api/agenda/update":
            from .work import agenda
            self._dispatch(lambda: agenda.update(str(body.get("id", "")), body.get("status"), str(body.get("note", "")),
                                                 body.get("next_action"), body.get("owner"), body.get("due")))
        elif url.path == "/api/agenda/suggestion":
            from .work import agenda
            self._dispatch(lambda: {"item": agenda.handle_suggestion(str(body.get("file", "")), int(body.get("index", -1)), bool(body.get("accept")))})
        elif url.path == "/api/brief/run":
            def run_brief():
                if _is_running("asa"):
                    raise ValueError("Asa は実行中です")
                with _spawn_lock:
                    _spawned["asa"] = spawn_agent("asa", force=True, extra_args=["--extra", brief_material()])
                return {"started": True}
            self._dispatch(run_brief)
        elif url.path == "/api/reminders/add":
            from . import reminders
            self._dispatch(lambda: reminders.add(str(body.get("date", "")), str(body.get("title", "")), str(body.get("link", "")),
                                                 str(body.get("note", "")), int(body.get("lead_days", 1)), str(body.get("category") or "")))
        elif url.path == "/api/reminders/update":
            from . import reminders
            self._dispatch(lambda: reminders.update(str(body.get("id", "")),
                                                    *(None if body.get(k) is None else str(body[k]) for k in ("title", "date", "link"))))
        elif url.path == "/api/reminders/snooze":
            from . import reminders
            self._dispatch(lambda: reminders.snooze(str(body.get("id", "")), datetime.now(ZoneInfo(load_fleet().timezone)).date()))
        elif url.path == "/api/reminders/done":
            from . import reminders
            self._dispatch(lambda: reminders.set_done(str(body.get("id", "")), body.get("done", True) is not False))
        elif url.path == "/api/projects/save":
            from . import projects
            self._dispatch(lambda: {"projects": projects.upsert(str(body.get("name", "")),
                                                               [str(f) for f in body.get("folders") or []], str(body.get("note", "")))})
        elif url.path == "/api/projects/delete":
            from . import projects
            self._dispatch(lambda: {"projects": projects.delete(str(body.get("name", "")))})
        elif url.path == "/api/vault/config":
            from . import vault
            claude = body.get("claude")
            self._dispatch(lambda: vault.configure(body.get("root"), body.get("folder"), body.get("mode"),
                                                   None if claude is None else bool(claude),
                                                   token=self.headers.get("X-Vault-Token", "")))
        elif url.path == "/api/vault/password":
            from . import vault
            self._dispatch(lambda: (vault.set_password(str(body.get("new", "")), str(body.get("current", ""))) or {"ok": True}))
        elif url.path == "/api/vault/unlock":
            from . import vault
            self._dispatch(lambda: {"token": vault.unlock(str(body.get("password", "")))})
        elif url.path == "/api/vault/save":
            from . import vault
            self._dispatch(lambda: vault.write(str(body.get("rel", "")), str(body.get("text", "")), float(body.get("mtime") or 0),
                                               self.headers.get("X-Vault-Token", "")))
        elif url.path == "/api/meeting-prompts/save":
            self._dispatch(lambda: save_meeting_prompt(int(body.get("idx", -1)), str(body.get("text", "")), float(body.get("mtime") or 0)))
        elif url.path == "/api/note/save":
            from . import todo_note
            self._dispatch(lambda: todo_note.save_raw(str(body.get("text", "")), float(body.get("mtime") or 0), str(body.get("version") or "")))
        elif url.path == "/api/note/addchild":
            self._dispatch(lambda: add_note_child(body))
        elif url.path == "/api/note/add":
            self._dispatch(lambda: add_note_task(str(body.get("text", "")), bool(body.get("star"))))
        elif url.path == "/api/assist":
            self._dispatch(lambda: assist_prompt(str(body.get("kind", "")), dict(body.get("ref") or {})))
        elif url.path == "/api/routines/assignee":
            from . import routines
            self._dispatch(lambda: routines.set_assignee(str(body.get("id", "")), str(body.get("assignee", "")),
                                                         str(body.get("month") or "")))
        elif url.path == "/api/routines/schedule":
            from . import routines
            self._dispatch(lambda: routines.set_schedule(str(body.get("id", "")), str(body.get("text", ""))))
        elif url.path == "/api/workplan/settings":
            from .work import workplan
            self._dispatch(lambda: workplan.save_settings(str(body.get("path", "")), str(body.get("member", ""))))
        elif url.path == "/api/workplan/reload":
            from .work import workplan
            self._dispatch(lambda: {"ok": bool(workplan.load(force=True))})
        elif url.path == "/api/workplan/apply_actuals":
            from .work import workplan
            self._dispatch(lambda: workplan.apply_actuals(str(body.get("date", ""))[:10], dict(body.get("values") or {})))
        elif url.path in ("/api/memoreview/ask", "/api/memoreview/delete"):  # owner only (not in GUEST_TAB_APIS)
            from .work import memoreview
            if url.path.endswith("/ask"):
                self._dispatch(lambda: memoreview.ask(str(body.get("text", "")), str(body.get("id", "")), str(body.get("file", ""))))
            else:
                self._dispatch(lambda: memoreview.delete(str(body.get("id", ""))))
        elif url.path == "/api/tasks/status":
            self._dispatch(lambda: set_task_status(body))
        elif url.path == "/api/tasks/unhide":
            self._dispatch(lambda: unhide_task(str(body.get("key", ""))))
        elif url.path.startswith("/api/askai/"):  # q170: asking / saving / sharing is the owner's
            from . import askai
            sub, tid = url.path[len("/api/askai/"):], str(body.get("id", ""))
            if self._role() == "guest":
                self._send(403, {"error": "forbidden for this login"})
            elif sub == "ask":
                self._dispatch(lambda: askai.ask(str(body.get("space", "")), str(body.get("text", "")), tid,
                                                 model=str(body.get("model", "")), style=str(body.get("style", ""))))
            elif sub == "update":
                self._dispatch(lambda: askai.update(tid, saved=body.get("saved"), shared=body.get("shared"),
                                                    title=None if body.get("title") is None else str(body["title"])))
            elif sub == "delete":
                self._dispatch(lambda: askai.delete(tid))
            else:
                self._send(404, {"error": "not found"})
        elif url.path.startswith(("/api/agents/", "/api/shops/")):  # owner only (the guest is refused here and by _guard)
            from . import agentdesk, shops
            if self._role() == "guest":
                self._send(403, {"error": "forbidden for this login"})
            elif url.path == "/api/agents/ask":
                self._dispatch(lambda: agentdesk.ask(str(body.get("name", "")), str(body.get("text", "")),
                                                     str(body.get("id", "")), str(body.get("model", ""))))
            elif url.path == "/api/agents/enable":  # writes enabled: into fleet.yaml (validated, old version backed up)
                def enable():
                    name, on = str(body.get("name", "")), bool(body.get("enabled"))
                    save_setting("config/fleet.yaml", agentdesk.enable_text(name, on, str(body.get("space", ""))))
                    return {"message": f"{name} を{'有効' if on else '停止'}にしました（スケジュールは 1 分以内に反映）"}
                self._dispatch(enable)
            elif url.path == "/api/agents/note":
                self._dispatch(lambda: agent_note(dict(body)))
            elif url.path == "/api/shops/add":
                self._dispatch(lambda: shops.add(dict(body)))
            elif url.path == "/api/shops/update":
                self._dispatch(lambda: shops.update(str(body.get("id", "")), dict(body)))
            elif url.path == "/api/shops/delete":
                self._dispatch(lambda: shops.delete(str(body.get("id", ""))))
            else:
                self._send(404, {"error": "not found"})
        elif url.path == "/api/intake/throw":
            from .work import intake
            self._dispatch(lambda: intake.throw(str(body.get("text", "")), images=body.get("images") if isinstance(body.get("images"), list) else None))
        elif url.path == "/api/intake/append":
            from .work import intake
            self._dispatch(lambda: intake.append(str(body.get("id", "")), str(body.get("text", ""))))
        elif url.path == "/api/intake/open":
            from .work import intake
            self._dispatch(lambda: intake.open_folder(str(body.get("id", "")), str(body.get("app", "vscode"))))
        elif url.path == "/api/usage":  # one tab visit (owner only: guests are refused before this)
            from . import usage
            self._dispatch(lambda: {"ok": usage.record(str(body.get("tab", "")), str(body.get("space", "")))})
        elif url.path == "/api/improve/run":
            from . import improve
            self._dispatch(improve.start)
        elif url.path == "/api/improve/feedback":
            from . import improve
            self._dispatch(lambda: improve.feedback(str(body.get("id", "")), dict(body.get("items") or {}),
                                                    dict(body.get("loop") or {})))
        elif url.path == "/api/workplan/header_ok":
            from .work import workplan
            self._dispatch(workplan.confirm_header)
        elif url.path == "/api/workplan/apply_gaps":
            from .work import workplan
            self._dispatch(lambda: workplan.apply_gaps(str(body.get("month", ""))[:7]))
        elif url.path == "/api/workplan/append_plan":
            from .work import workplan
            self._dispatch(lambda: workplan.append_plan(str(body.get("date", ""))[:10], list(body.get("rows") or []),
                                                            extra=bool(body.get("extra"))))
        elif url.path == "/api/routines/playbook/step":
            from . import playbooks
            self._dispatch(lambda: playbooks.set_step(str(body.get("id", "")), str(body.get("month", "")),
                                                      str(body.get("step", "")),
                                                      None if body.get("status") is None else str(body["status"]),
                                                      body.get("note") if isinstance(body.get("note"), str) else None))
        elif url.path == "/api/routines/playbook/handover":
            from . import playbooks
            if body.get("item"):
                self._dispatch(lambda: playbooks.close_handover(str(body.get("id", "")), str(body.get("month", "")),
                                                                str(body["item"]), body.get("reopen") is True,
                                                                str(body.get("result") or "")))
            else:
                self._dispatch(lambda: playbooks.add_handover(str(body.get("id", "")), str(body.get("month", "")),
                                                              str(body.get("text", ""))))
        elif url.path == "/api/routines/docs":
            from . import routines
            self._dispatch(lambda: {"docs": routines.set_docs(str(body.get("id", "")), str(body.get("path", "")),
                                                             body.get("add", True) is not False)})
        elif url.path == "/api/docs/reveal":
            from . import procdocs
            self._dispatch(lambda: procdocs.reveal(str(body.get("path", ""))))
        elif url.path == "/api/routines/status":
            from . import routines
            self._dispatch(lambda: routines.set_progress(str(body.get("id", "")), str(body.get("month", "")), str(body.get("status", "")),
                                                         str(body.get("occurrence") or "")))
        elif url.path == "/api/notes/add":
            from . import routines
            self._dispatch(lambda: routines.add_note(str(body.get("key", "")), str(body.get("text", "")), str(body.get("title", ""))))
        elif url.path == "/api/holidays/save":
            from . import bizdays
            self._dispatch(lambda: {"total": bizdays.upsert_holiday(str(body.get("date", "")), str(body.get("name", "")), str(body.get("note", "")))})
        elif url.path == "/api/holidays/delete":
            from . import bizdays
            self._dispatch(lambda: {"total": bizdays.delete_holiday(str(body.get("date", "")))})
        elif url.path == "/api/holidays/import":
            from . import bizdays
            self._dispatch(bizdays.import_cao_csv)
        elif url.path == "/api/mobile/layout":
            from . import mobile
            self._dispatch(lambda: mobile.set_layout(body.get("order"), body.get("priority")))
        elif url.path == "/api/mobile/credit_done":
            from . import mobile
            self._dispatch(mobile.credit_done)
        elif url.path == "/api/mobile/credit_snooze":
            from . import mobile
            self._dispatch(lambda: mobile.credit_snooze(datetime.now(ZoneInfo(load_fleet().timezone)).date()))
        elif url.path == "/api/rongo/read":
            from .personal import rongo
            who = self._role() or "owner"
            self._dispatch(lambda: rongo.mark_read(str(body.get("id", "")), bool(body.get("read", True)), user=who)
                           | {"readers": rongo.status(user=who, people=self._readers())["readers"]})
        elif url.path == "/api/rongo/fav":
            from .personal import rongo
            who = self._role() or "owner"
            self._dispatch(lambda: rongo.set_fav(str(body.get("id", "")), bool(body.get("fav", True)), user=who))
        elif url.path == "/api/rongo/generate":
            from .personal import rongo
            self._dispatch(lambda: rongo.start_generation(str(body.get("id", ""))))
        elif url.path == "/api/morning/run":  # owner only: make today's summary now (background)
            from .personal import morning
            self._dispatch(morning.start)
        elif url.path == "/api/morning/check":  # owner only: one agent's 毎朝のチェック now, as a question thread
            from .personal import morning
            self._dispatch(lambda: morning.check_now(str(body.get("name", ""))))
        elif url.path.startswith("/api/house/"):
            from .family import house
            me = self._me()
            if url.path == "/api/house/todo":
                self._dispatch(lambda: house.save_todo(body, me))
            elif url.path == "/api/house/organize":  # Claude reads only the ticked papers; nothing is saved
                self._dispatch(lambda: house.organize(body.get("paths"), me))
            elif url.path == "/api/house/todo/bulk":
                self._dispatch(lambda: house.add_todos(body.get("items"), me))
            elif url.path == "/api/house/todo/delete":
                self._dispatch(lambda: house.delete_todo(str(body.get("id", "")), me))
            elif url.path == "/api/house/note":
                self._dispatch(lambda: house.add_note(str(body.get("text", "")), str(body.get("doc", "")), me))
            elif url.path == "/api/house/note/delete":
                self._dispatch(lambda: house.delete_note(str(body.get("id", "")), me))
            else:
                self._send(404, {"error": "not found"})
        elif url.path.startswith("/api/kaji/"):
            self._kaji_post(url.path, body)
        elif url.path == "/api/credit/import":
            from .family import credit
            self._dispatch(lambda: credit.import_csv(str(body.get("filename", "")), str(body.get("data", "")),
                                                     str(body.get("month", "") or "")))
        elif url.path == "/api/credit/update":
            from .family import credit
            self._dispatch(lambda: credit.update_rows(str(body.get("month", "")), list(body.get("ids") or []),
                                                      dict(body.get("change") or {}), self._approvers()))
        elif url.path == "/api/credit/note":
            from .family import credit
            self._dispatch(lambda: credit.set_note(str(body.get("key", "")), str(body.get("text", "")), self._me()))
        elif url.path == "/api/credit/meta":
            from .family import credit
            meta = {k: body[k] for k in ("balance", "billed") if k in body}
            self._dispatch(lambda: credit.set_meta(str(body.get("month", "")), **meta, required=self._approvers()))
        elif url.path == "/api/credit/close":
            from .family import credit
            self._dispatch(lambda: credit.close(str(body.get("month", "")), bool(body.get("closed")),
                                                required=self._approvers()))
        elif url.path == "/api/credit/approve":
            from .family import credit
            self._dispatch(lambda: credit.approve(str(body.get("month", "")), self._me(), bool(body.get("approved", True)),
                                                  required=self._approvers()))
        elif url.path == "/api/credit/transfer":
            from .family import credit
            if self._role() == "guest":  # owner-only: the family has no way to tick these
                self._send(403, {"error": "forbidden for this login"})
                return
            self._dispatch(lambda: credit.set_transfer(str(body.get("month", "")), str(body.get("key", "")),
                                                       str(body.get("side", "")), bool(body.get("checked")),
                                                       required=self._approvers()))
        elif url.path == "/api/credit/delete":
            from .family import credit
            self._dispatch(lambda: credit.delete_month(str(body.get("month", ""))))
        elif url.path == "/api/memo/apply":
            self._dispatch(lambda: apply_memo_item(str(body.get("memo", "")), int(body.get("index", -1)), str(body.get("action", ""))))
        elif url.path == "/api/memo":
            self._dispatch(lambda: {"path": save_memo(str(body.get("text", "")), list(body.get("images") or [])[:6])})
        elif url.path in ("/api/memo/append", "/api/memo/proofread", "/api/memo/replace", "/api/memo/archive", "/api/memo/delete"):
            from . import memos  # 追記 / AI 添削 (nothing saved) / 添削を採用 / アーカイブ / 削除 (to workspace/memos/trash)
            stem = str(body.get("memo", ""))[:15]
            self._dispatch({
                "/api/memo/append": lambda: memos.append(stem, str(body.get("text", "")), list(body.get("images") or [])[:6]),
                "/api/memo/proofread": lambda: memos.proofread(str(body.get("text", ""))),
                "/api/memo/replace": lambda: memos.replace_body(stem, str(body.get("text", ""))),
                "/api/memo/archive": lambda: memos.archive(stem, bool(body.get("on", True))),
                "/api/memo/delete": lambda: memos.delete(stem),
            }[url.path])
        elif url.path == "/api/notifications/ack":
            self._dispatch(lambda: {"acked": ack_notifications(list(body.get("ids") or []))})
        elif url.path == "/api/study/status":  # 勉強部屋: ⬜ / 🟦 / ✅ in the plan's 状態 cell
            from .work import study
            self._dispatch(lambda: study.set_status(int(body.get("room") or 0), str(body.get("file", "")),
                                                    str(body.get("id", "")), str(body.get("status", ""))))
        elif url.path == "/api/icon":
            self._dispatch(lambda: icon_save(body))
        elif url.path == "/api/icon/reset":
            self._dispatch(icon_reset)
        elif url.path == "/api/mcp/toggle":  # owner only; ids outside the fixed catalog -> 400
            from . import mcp_gui
            self._dispatch(lambda: mcp_gui.set_enabled(body.get("env"), body.get("id"), body.get("enabled")))
        elif url.path == "/api/settings/save":
            self._dispatch(lambda: {"message": save_setting(str(body.get("path", "")), str(body.get("content", "")))})
        elif url.path == "/api/answer":  # owner only (not in GUEST_TAB_APIS)
            self._dispatch(lambda: set_answer(str(body.get("path", "")), str(body.get("answer", ""))))
        elif url.path == "/api/status":
            def update():
                if "/mail/drafts/" in str(body.get("path", "")).replace("\\", "/"):
                    return draft_close(str(body.get("path", "")), str(body.get("status", "")))
                set_status(str(body.get("path", "")), str(body.get("status", "")))
                return {"ok": True}
            self._dispatch(update)
        elif url.path == "/api/drafts/delete":  # 下書き削除 (moved to drafts/_deleted/)
            self._dispatch(lambda: draft_delete(str(body.get("path", ""))))
        else:
            self._send(404, {"error": "not found"})


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind the same port silently and steal requests
    # (an old process keeps answering with old code). Fail loudly instead.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def make_server(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    extra = {h.strip().lower() for h in os.environ.get("NAKAMA_UI_ALLOW_HOSTS", "").split(",") if h.strip()}
    handler = type("NakamaHandler", (_Handler,), {
        # Read the page once so the HTML always matches this process's API (restart to update).
        "index_html": INDEX_HTML.read_text(encoding="utf-8"),
        "token": secrets.token_urlsafe(24),
        "allowed_hosts": {"localhost", "127.0.0.1", "::1"} | extra,
        "password": os.environ.get("NAKAMA_UI_PASSWORD", ""),
        "guest_password": os.environ.get("NAKAMA_UI_GUEST_PASSWORD", ""),
        "guest_tabs": tuple(t for t in (x.strip() for x in os.environ.get("NAKAMA_UI_GUEST_TABS", "credit").split(","))
                            if t in GUEST_TAB_APIS) or ("credit",),
    })
    if host not in ("127.0.0.1", "localhost", "::1") and not handler.password:
        log.warning("UI listens on %s without NAKAMA_UI_PASSWORD; anyone allowed by Host can open it", host)
    if handler.guest_password and not handler.password:
        log.warning("NAKAMA_UI_GUEST_PASSWORD is ignored: set NAKAMA_UI_PASSWORD too (otherwise there is no login)")
    if handler.guest_password and handler.guest_password == handler.password:
        log.warning("NAKAMA_UI_GUEST_PASSWORD equals NAKAMA_UI_PASSWORD; that login gets full access")
    return _Server((host, port), handler)


def _warm_wbs() -> None:
    """q118: keep the WBS file discovery warm so the WBS tab opens in well under a second."""
    from .work import wbs

    while True:
        try:
            wbs.discover(refresh=True)  # re-walk in the background; users always hit the cache
            wbs.index(date.today())
        except Exception:  # noqa: BLE001 - warming is best effort
            log.exception("WBS warm-up failed")
        time.sleep(wbs.DISCOVER_TTL - 60)


# An open dashboard tab polls the API, and after a restart it reconnects by itself, so
# opening the browser again would only add a duplicate tab. We remember the last API hit.
UI_SEEN_FILE = WORKSPACE_DIR / ".ui_last_seen"
UI_SEEN_WINDOW = 15 * 60   # seconds: a tab seen this recently is assumed to still be open
_ui_seen_at = 0.0


def _mark_ui_seen() -> None:
    global _ui_seen_at
    now = time.time()
    if now - _ui_seen_at < 30:  # touch the file at most every 30 s
        return
    _ui_seen_at = now
    try:
        UI_SEEN_FILE.touch()
    except OSError:
        log.debug("could not touch %s", UI_SEEN_FILE, exc_info=True)


def _tab_recently_open() -> bool:
    try:
        return time.time() - UI_SEEN_FILE.stat().st_mtime < UI_SEEN_WINDOW
    except OSError:
        return False


def serve_ui(host: str = "127.0.0.1", port: int = 8765, background: bool = False,
             open_browser: bool = False) -> ThreadingHTTPServer:
    server = make_server(host, port)  # the socket is bound here, so the browser can connect right away
    url = f"http://localhost:{port}/"
    log.info("Nakama UI: %s", url)
    threading.Thread(target=_warm_wbs, daemon=True).start()
    try:
        from . import sysmon

        sysmon.start()  # NAS metrics sampler (does nothing unless fleet.yaml sysmon.enabled)
    except Exception:  # noqa: BLE001 - never stop the dashboard for this
        log.exception("sysmon could not start")
    userstore.start_daily_purge()  # family chat / notes older than 90 days: at start and then daily
    if open_browser and _tab_recently_open():
        log.info("a dashboard tab was active %ss ago; not opening another one", int(time.time() - UI_SEEN_FILE.stat().st_mtime))
    elif open_browser:
        import webbrowser

        try:
            if not webbrowser.open(url):
                log.warning("no browser available; open %s manually", url)
        except webbrowser.Error as exc:
            log.warning("could not open browser (%s); open %s manually", exc, url)
    def warm() -> None:  # read the synced ticket folder once so the first page load is fast
        try:
            my_tasks()
        except Exception:  # noqa: BLE001 - warming is best effort
            log.debug("cache warm-up failed", exc_info=True)
        try:  # procedure documents: index the folder and find each routine's candidates up front
            from . import procdocs, routines

            if procdocs.roots():
                for r in routines.load_routines():
                    if r.get("active") and not r.get("docs"):
                        procdocs.suggest_cached(r["name"])
        except Exception:  # noqa: BLE001
            log.debug("procedure docs warm-up failed", exc_info=True)

    threading.Thread(target=warm, name="nakama-warm", daemon=True).start()
    if background:
        threading.Thread(target=server.serve_forever, name="nakama-ui", daemon=True).start()
    else:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            log.info("UI stopped")
    return server
