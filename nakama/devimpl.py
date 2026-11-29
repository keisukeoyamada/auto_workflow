"""Dashboard side of the devbox: hand 着手OK requests to the devbox container and read back its results.

Queue (shared with the devbox container, nothing else is shared): workspace/devq/
  jobs/<id>.json      written here: the request, its spec and how to run (model, budget, repository)
  running/<id>.json   the devbox is working on it
  results/<id>.json   written by the devbox: the draft PR, or why it failed; read back by ingest()
  devbox.json         the devbox's heartbeat (what it is doing now)

Status flow on the request: 着手OK (ready) -> 実装中 (working) -> レビュー待ち (review, with the PR number)
-> 完了 (done) once the PR is merged (checked on GitHub; GITHUB_READ_TOKEN when the repo is private);
or, on failure, back to 要相談 (consult) with the reason. Merging the PR is always the owner's.
Each step is also kept on the request as `impl` so the tab can show where it is.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from typing import Any

from . import devreq
from .config import WORKSPACE_DIR, load_fleet

log = logging.getLogger(__name__)

QUEUE = WORKSPACE_DIR / "devq"
DEFAULT_SCHEDULE = "20 1 * * *"  # at night: picks up everything marked 着手OK during the day
_lock = threading.Lock()


def config() -> dict[str, Any]:
    cfg = (getattr(load_fleet(), "devreq", None) or {}).get("implement") or {}
    return cfg if isinstance(cfg, dict) else {}


def enabled() -> bool:
    return bool(config().get("enabled"))


def schedule() -> str:
    return str(config().get("schedule") or DEFAULT_SCHEDULE)


def _repo_slug() -> str:
    from .ui import build_info

    repo = build_info().get("repo") or ""
    return repo.removeprefix("https://github.com/")


def _queued_ids() -> set[str]:
    return {p.stem for d in ("jobs", "running") for p in (QUEUE / d).glob("*.json")}


def enqueue(ids: list[str] | None = None) -> dict[str, Any]:
    """Queue the given (or all) 着手OK requests for the devbox. Each becomes 実装中."""
    if not enabled():
        raise PermissionError("実装（devbox）は無効です（fleet.yaml の devreq.implement.enabled）")
    cfg = config()
    slug = _repo_slug()
    with _lock:
        ingest()
        busy = _queued_ids()
        rows = [r for r in devreq.load() if r.get("status") == "ready" and r["id"] not in busy
                and (not ids or r["id"] in ids)]
        (QUEUE / "jobs").mkdir(parents=True, exist_ok=True)
        for r in rows:
            job = {"id": r["id"], "text": r.get("text", ""), "instruction": r.get("instruction", ""),
                   "triage": r.get("triage") or {}, "repo_slug": slug,
                   "model": str(cfg.get("model") or "claude-sonnet-5-5"),
                   "budget_usd": float(cfg.get("budget_usd") or 3.0), "rounds": int(cfg.get("rounds") or 3),
                   "queued": datetime.now().isoformat(timespec="seconds")}
            tmp = QUEUE / "jobs" / f"{r['id']}.tmp"
            tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(QUEUE / "jobs" / f"{r['id']}.json")
            devreq.set_impl(r["id"], {"state": "queued", "at": datetime.now().isoformat(timespec="minutes")},
                            status="working")
    return {"queued": [r["id"] for r in rows]}


BULK_SIZES = ("S", "M")  # bulk hand-over takes small/medium requests only
DEFAULT_BULK_MAX = 5
_bulk_lock = threading.Lock()


def bulk_max() -> int:
    try:
        return max(1, int(config().get("bulk_max") or DEFAULT_BULK_MAX))
    except (TypeError, ValueError):
        return DEFAULT_BULK_MAX


def bulk_candidates() -> list[dict[str, Any]]:
    """Not started (オープン), spec written, no open questions, size S/M, not already queued. Decided here, not by the page."""
    busy = _queued_ids()
    out = []
    for r in devreq.load():
        t = r.get("triage") or {}
        if (r.get("status") == "open" and str(t.get("spec") or "").strip() and not t.get("questions")
                and t.get("size") in BULK_SIZES and r["id"] not in busy):
            out.append(r)
    return out


def bulk_preview() -> dict[str, Any]:
    rows = bulk_candidates()
    return {"count": len(rows), "max": bulk_max(),
            "items": [{"id": r["id"], "text": str(r.get("text", ""))[:80]} for r in rows[:bulk_max()]]}


def enqueue_bulk() -> dict[str, Any]:
    """着手OK + hand to the devbox for every candidate (up to bulk_max). One failure never stops the rest;
    a failed request goes back to オープン so pressing again retries it. A second call while one runs is refused."""
    if not enabled():
        raise PermissionError("実装（devbox）は無効です（fleet.yaml の devreq.implement.enabled）")
    if not _bulk_lock.acquire(blocking=False):
        raise ValueError("一括実装がすでに実行中です")
    try:
        cands = bulk_candidates()
        limit = bulk_max()
        queued: list[str] = []
        failed: list[dict[str, str]] = []
        for r in cands[:limit]:
            rid = r["id"]
            try:
                devreq.update(rid, status="ready")
                if rid not in enqueue([rid])["queued"]:
                    raise ValueError("渡せませんでした")
                queued.append(rid)
            except Exception as exc:  # noqa: BLE001 - keep going with the others
                log.warning("bulk implement %s: %s", rid, exc)
                try:
                    devreq.update(rid, status="open")
                except Exception:  # noqa: BLE001
                    pass
                failed.append({"id": rid, "error": str(exc)[:200]})
        return {"queued": queued, "failed": failed, "deferred": [r["id"] for r in cands[limit:]]}
    finally:
        _bulk_lock.release()


def ingest() -> list[str]:
    """Apply the devbox's finished results to the requests (PR number, release note, status)."""
    done = []
    folder = QUEUE / "results"
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        try:
            res = json.loads(path.read_text(encoding="utf-8"))
            rid = str(res.get("id") or path.stem)
            at = str(res.get("at") or datetime.now().isoformat(timespec="minutes"))
            if res.get("ok"):
                pr = res.get("pr") or {}
                devreq.update(rid, pr=str(pr.get("url") or ""), change=res.get("change") or None,
                              usage=res.get("usage") or None,
                              note=f"devbox が下書き PR #{pr.get('number')} を作りました。レビューしてマージしてください。")
                devreq.set_impl(rid, {"state": "pr", "number": pr.get("number"), "url": pr.get("url"),
                                      "title": res.get("title"), "at": at}, status="review")
            else:
                devreq.update(rid, note=f"devbox で実装できませんでした: {res.get('error', '')}"[:900])
                devreq.set_impl(rid, {"state": "failed", "error": str(res.get("error") or "")[:300],
                                      "detail": str(res.get("detail") or "")[:1500], "at": at}, status="consult")
            done.append(rid)
        except (OSError, ValueError) as exc:  # unknown id or a broken file: keep it aside, never loop on it
            log.warning("devbox result %s: %s", path.name, exc)
        (folder / "done").mkdir(exist_ok=True)
        path.replace(folder / "done" / f"{path.stem}-{datetime.now():%Y%m%d%H%M%S}.json")
    return done


_last_pr_check = 0.0


def github_headers() -> dict[str, str]:
    """Headers for GitHub's read API. GITHUB_READ_TOKEN (.env) is needed once the repository is private;
    a public one is read without it."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "nakama"}
    token = os.environ.get("GITHUB_READ_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def check_prs(fetch: Any = None, every: float = 600) -> list[str]:
    """レビュー待ち whose PR was merged -> 完了 (closed without merging -> 保留). At most every 10 minutes."""
    global _last_pr_check
    if time.time() - _last_pr_check < every:
        return []
    _last_pr_check = time.time()

    def _get(url: str) -> dict[str, Any]:
        req = urllib.request.Request(url, headers=github_headers())
        with urllib.request.urlopen(req, timeout=5) as res:
            return json.loads(res.read().decode())

    fetch = fetch or _get
    changed = []
    for r in devreq.load():
        impl = r.get("impl") or {}
        m = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", str(impl.get("url") or ""))
        if r.get("status") != "review" or impl.get("state") != "pr" or not m:
            continue
        try:
            pr = fetch(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}")
        except Exception as exc:  # noqa: BLE001 - offline / rate limited: try again later
            log.info("PR check skipped: %s", exc)
            break
        if pr.get("merged_at"):
            devreq.set_impl(r["id"], impl | {"state": "merged", "merged_at": pr["merged_at"]}, status="done")
            changed.append(r["id"])
        elif pr.get("state") == "closed":
            devreq.set_impl(r["id"], impl | {"state": "closed"}, status="hold")
            changed.append(r["id"])
    return changed


def status() -> dict[str, Any]:
    try:
        beat = json.loads((QUEUE / "devbox.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        beat = {}
    alive = False
    if beat.get("at"):
        try:
            alive = datetime.now() - datetime.fromisoformat(beat["at"]) < timedelta(minutes=5)
        except ValueError:
            pass
    return {"enabled": enabled(), "schedule": schedule(), "devbox": beat, "alive": alive,
            "queued": sorted(_queued_ids()), "bulk": bulk_preview()}


def run_scheduled() -> dict[str, Any]:
    if not enabled():
        return {"skipped": True}
    return enqueue()
