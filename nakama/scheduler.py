"""Long-running scheduler: fires each agent on its cron schedule (the 'deployment')."""
from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from datetime import datetime, timedelta

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from . import loadguard, spaces
from .config import ConfigError, load_fleet
from .runner import run_agent
from .spawn import spawn_agent

log = logging.getLogger(__name__)


def _job(name: str) -> None:
    # Each job gets its own event loop; failures are logged, never crash the scheduler.
    free = loadguard.wait_for_memory(name)  # low RAM: wait a while for it to recover, then give up on this slot
    if free is not None and loadguard.always_runs(name):  # must not be dropped: run anyway after the wait
        log.warning("%s: free memory still %d MB after waiting; running anyway (limits.always_run_agents)", name, free)
        free = None
    if free is not None:
        log.warning("%s: skipped, free memory %d MB < %d MB (limits.min_free_memory_mb) after waiting", name, free,
                    loadguard.min_free_mb())
        return
    timeout = loadguard.timeout_seconds() or None
    try:
        extra: list[str] = []
        if name == "asa":  # the morning brief needs material only Nakama can collect (synced folders etc.)
            from .ui import brief_material

            extra = ["--extra", brief_material()]
        elif name == "nokori":  # the day's review: what got done, the hours, the memos (same reason as asa)
            from .ui import retro_material

            extra = ["--extra", retro_material()]
        if sys.platform == "win32" or extra:
            # Run in a hidden-console child so the Claude CLI doesn't pop up a terminal window.
            proc = spawn_agent(name, extra_args=extra)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                loadguard.kill_tree(proc)
                log.error("%s: stopped after %d min (limits.agent_timeout_minutes)", name, timeout // 60)
                return
            if code:
                log.error("%s: run exited with code %d (see the lines above)", name, code)
            return
        asyncio.run(asyncio.wait_for(run_agent(name), timeout))
    except asyncio.TimeoutError:
        log.error("%s: stopped after %d min (limits.agent_timeout_minutes)", name, (timeout or 0) // 60)
    except Exception:  # noqa: BLE001 - keep the daemon alive no matter what one run does
        log.exception("%s: unexpected failure", name)


def _rongo_job() -> None:
    from .personal import rongo

    result = rongo.run_generation()
    log.info("rongo: %s", result)


def _morning_job() -> None:
    from .personal import morning

    try:
        result = morning.run()
        log.info("morning: %s cost $%.3f", result["date"], result["cost_usd"])
    except Exception as exc:  # noqa: BLE001 - shown on the Personal home next time
        log.warning("morning: %s", exc)


def _triage_job() -> None:
    from . import devtriage

    log.info("devreq triage: %s", devtriage.run())


def _implement_job() -> None:
    from . import devimpl

    log.info("devreq implement: %s", devimpl.run_scheduled())


def _improve_job() -> None:
    from . import improve

    log.info("improve loop: %s", improve.run())


def _outlook_job() -> None:
    from .work import outlookmail

    from .work import mailtriage

    r = outlookmail.fetch()
    if r["added"] or r["error"]:
        log.info("outlook import: added=%d skipped=%d error=%s", len(r["added"]), r["skipped"], r["error"])
    t = mailtriage.triage()  # summary + needs-reply + draft for every waiting mail
    if t.get("done") or t.get("errors"):
        log.info("mail triage: done=%d errors=%s", len(t.get("done", [])), t.get("errors"))


def _teams_job() -> None:
    from .work import mailtriage, teamsmsg

    r = teamsmsg.fetch()
    if r["added"] or r["error"]:
        log.info("teams import: added=%d skipped=%d error=%s", len(r["added"]), r["skipped"], r["error"])
    if r["added"]:
        mailtriage.triage()


def _script_job(sid: str) -> None:
    from . import scripts

    try:
        log.info("script %s (scheduled): %s", sid, scripts.run_scheduled(sid))
    except Exception:  # noqa: BLE001 - keep the daemon alive
        log.exception("script %s (scheduled): failed", sid)


def _add_agent_jobs(scheduler: BlockingScheduler) -> None:
    fleet = load_fleet()
    grace = int(fleet.limits.get("misfire_grace_seconds") or 3600)
    from . import scripts

    for spec in scripts.registry():  # ops scripts with `schedule`: run, then the message waits in the escalation feed
        for i, expr in enumerate(spec.get("schedule") or []):
            try:
                trigger = CronTrigger.from_crontab(str(expr), timezone=fleet.timezone)
            except ValueError:
                log.error("script %s: bad schedule %r", spec["id"], expr)
                continue
            scheduler.add_job(_script_job, trigger, args=[spec["id"]], id=f"script:{spec['id']}#{i}",
                              max_instances=1, coalesce=True, misfire_grace_time=grace)
    rongo_cfg = fleet.rongo or {}
    if spaces.feature_on("rongo", rongo_cfg):  # not an agent: one short Claude call per chapter, a few chapters ahead
        from .personal.rongo import DEFAULT_SCHEDULE

        scheduler.add_job(_rongo_job, CronTrigger.from_crontab(str(rongo_cfg.get("schedule") or DEFAULT_SCHEDULE),
                                                               timezone=fleet.timezone),
                          id="rongo#daily", max_instances=1, coalesce=True, misfire_grace_time=grace)
    morning_cfg = fleet.morning or {}
    if spaces.feature_on("morning", morning_cfg):  # asa's 今朝のサマリー (Personal): a few agent questions + one summary call
        from .personal.morning import DEFAULT_SCHEDULE as MORNING_SCHEDULE

        scheduler.add_job(_morning_job, CronTrigger.from_crontab(str(morning_cfg.get("schedule") or MORNING_SCHEDULE),
                                                                 timezone=fleet.timezone),
                          id="morning#daily", max_instances=1, coalesce=True, misfire_grace_time=grace)
    triage_cfg = (fleet.devreq or {}).get("triage") or {}
    if triage_cfg.get("enabled"):  # not an agent: one Claude call per changed request, no tools
        from .devtriage import DEFAULT_SCHEDULE as TRIAGE_SCHEDULE

        scheduler.add_job(_triage_job, CronTrigger.from_crontab(str(triage_cfg.get("schedule") or TRIAGE_SCHEDULE),
                                                                timezone=fleet.timezone),
                          id="devreq#triage", max_instances=1, coalesce=True, misfire_grace_time=grace)
    from . import improve

    if improve.enabled():  # daily check; a cycle starts only when interval_days have passed since the last one
        scheduler.add_job(_improve_job, CronTrigger.from_crontab(improve.schedule(), timezone=fleet.timezone),
                          id="improve#check", max_instances=1, coalesce=True, misfire_grace_time=grace)
    from .work import outlookmail

    ol = outlookmail.settings()
    if spaces.has("work") and ol["enabled"] and ol["interval_minutes"]:  # read-only copy of new mails into the inbox
        scheduler.add_job(_outlook_job, "interval", minutes=ol["interval_minutes"], id="outlook#import",
                          max_instances=1, coalesce=True, next_run_time=datetime.now() + timedelta(minutes=1))
    if spaces.has("work"):
        from .work import teamsmsg

        tm = teamsmsg.settings()
        if tm["enabled"] and tm["interval_minutes"]:
            scheduler.add_job(_teams_job, "interval", minutes=tm["interval_minutes"], id="teams#import",
                              max_instances=1, coalesce=True, next_run_time=datetime.now() + timedelta(minutes=2))
    impl_cfg = (fleet.devreq or {}).get("implement") or {}
    if impl_cfg.get("enabled"):  # hands 着手OK requests to the devbox container (which does the work)
        from .devimpl import DEFAULT_SCHEDULE as IMPL_SCHEDULE

        scheduler.add_job(_implement_job, CronTrigger.from_crontab(str(impl_cfg.get("schedule") or IMPL_SCHEDULE),
                                                                   timezone=fleet.timezone),
                          id="devreq#implement", max_instances=1, coalesce=True, misfire_grace_time=grace)
    for name, spec in fleet.agents.items():
        if not spec.enabled:
            continue
        for i, expr in enumerate(spec.schedule):
            scheduler.add_job(
                _job,
                CronTrigger.from_crontab(expr, timezone=fleet.timezone),
                args=[name],
                id=f"{name}#{i}",
                max_instances=1,           # never overlap the same agent
                coalesce=True,             # after sleep/downtime, run once instead of N times
                misfire_grace_time=grace,  # still run if the PC woke up within the grace window
            )


def _fleet_mtime() -> float:
    try:
        return load_fleet().source.stat().st_mtime
    except (ConfigError, OSError):
        return 0.0


def _reload_if_changed(scheduler: BlockingScheduler, seen: dict) -> None:
    """Pick up fleet.yaml edits (e.g. from the settings tab) without restarting the service."""
    mtime = _fleet_mtime()
    if mtime == seen["mtime"]:
        return
    seen["mtime"] = mtime
    try:
        load_fleet()  # validate first; keep the old jobs if the new file is broken
    except ConfigError as exc:
        log.error("fleet.yaml changed but is invalid; keeping the current schedule: %s", exc)
        return
    for job in scheduler.get_jobs():
        if job.id not in (RELOAD_JOB_ID, REMIND_JOB_ID, WBS_SYNC_JOB_ID):  # fixed jobs that _add_agent_jobs does not re-add
            job.remove()
    _add_agent_jobs(scheduler)
    log.info("fleet.yaml changed: schedule reloaded (%d jobs)", len(scheduler.get_jobs()) - 1)


RELOAD_JOB_ID = "_reload_fleet"
REMIND_JOB_ID = "_reminders"
WBS_SYNC_JOB_ID = "_wbs_sync"


def _wbs_sync() -> None:
    """Copy WBS edits made in the dashboard into the Excel files (skips files that are open in Excel)."""
    from .work import wbs

    if not wbs.load_pending():
        return
    r = wbs.flush()
    log.info("wbs sync: written=%d pending=%d open=%s errors=%d", r["written"], r["pending"], r["skipped_open"], len(r["errors"]))


def _reminders() -> None:
    """Built-in reminders (no LLM): today's overtime request, sent once to Slack/Teams if configured."""
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from .config import LOGS_DIR
    from .notify import notify_all
    from .work import overtime

    fleet = load_fleet()
    now = datetime.now(ZoneInfo(fleet.timezone))
    sent_file = LOGS_DIR / "reminders.json"
    try:
        sent = json.loads(sent_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        sent = {}
    key = f"overtime-{now.date().isoformat()}"
    if spaces.has("work") and overtime.reminder_due(now) and key not in sent:
        result = notify_all(fleet.notify, "今日の残業申請を上げてください（ダッシュボードの 勤怠 > 残業 で申請文をコピーできます）", "🕕 残業申請")
        sent[key] = now.isoformat(timespec="minutes")
        sent_file.write_text(json.dumps(sent, indent=1), encoding="utf-8")
        log.info("overtime reminder sent: %s", result)


def build_scheduler() -> BlockingScheduler:
    fleet = load_fleet()
    scheduler = BlockingScheduler(timezone=fleet.timezone)
    _add_agent_jobs(scheduler)
    seen = {"mtime": _fleet_mtime()}
    scheduler.add_job(_reload_if_changed, "interval", seconds=60, args=[scheduler, seen], id=RELOAD_JOB_ID)
    scheduler.add_job(_reminders, "interval", minutes=5, id=REMIND_JOB_ID)
    from .work.wbs import sync_minutes

    if spaces.has("work") and sync_minutes():
        # first run 2 minutes after start: a restart must not push staged edits back by a whole interval
        scheduler.add_job(_wbs_sync, "interval", minutes=sync_minutes(), id=WBS_SYNC_JOB_ID,
                          next_run_time=datetime.now() + timedelta(minutes=2))
    return scheduler


def serve() -> None:
    scheduler = build_scheduler()
    for job in scheduler.get_jobs():
        if job.id in (RELOAD_JOB_ID, REMIND_JOB_ID):
            continue
        log.info("scheduled %-14s %s", job.id, job.trigger)
    log.info("Nakama scheduler started. Ctrl+C to stop.")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("scheduler stopped")
