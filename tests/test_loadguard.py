"""Load guard: skip scheduled runs on low memory, stop runs that hang."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

from nakama import loadguard, scheduler


def _limits(monkeypatch, **limits):
    monkeypatch.setattr(loadguard, "load_fleet", lambda: SimpleNamespace(limits=limits))


def test_defaults_and_off(monkeypatch):
    _limits(monkeypatch)
    assert loadguard.min_free_mb() == 1024
    assert loadguard.timeout_seconds() == 20 * 60
    _limits(monkeypatch, min_free_memory_mb=0, agent_timeout_minutes="bad")
    assert loadguard.min_free_mb() == 0
    assert loadguard.timeout_seconds() == 20 * 60  # an unreadable value falls back to the default


def test_low_memory(monkeypatch):
    _limits(monkeypatch, min_free_memory_mb=2048)
    monkeypatch.setattr(loadguard, "free_memory_mb", lambda: 1500)
    assert loadguard.low_memory() == 1500
    monkeypatch.setattr(loadguard, "free_memory_mb", lambda: 4000)
    assert loadguard.low_memory() is None
    monkeypatch.setattr(loadguard, "free_memory_mb", lambda: None)  # unknown OS: never block
    assert loadguard.low_memory() is None


def test_free_memory_reads_something():
    free = loadguard.free_memory_mb()
    assert free is None or free > 0


def test_wait_for_memory_recovers(monkeypatch):
    _limits(monkeypatch, low_memory_wait_minutes=30)
    readings = iter([700, 800, None])  # low, low, then enough
    monkeypatch.setattr(loadguard, "low_memory", lambda: next(readings))
    slept = []
    monkeypatch.setattr(loadguard, "_sleep", slept.append)
    assert loadguard.wait_for_memory("kihyo") is None
    assert slept == [120, 120]


def test_wait_for_memory_gives_up(monkeypatch):
    _limits(monkeypatch, low_memory_wait_minutes=4)
    monkeypatch.setattr(loadguard, "low_memory", lambda: 700)
    slept = []
    monkeypatch.setattr(loadguard, "_sleep", slept.append)
    assert loadguard.wait_for_memory("kihyo") == 700
    assert slept == [120, 120]  # 4 min, then skip


def test_job_skipped_on_low_memory(monkeypatch):
    monkeypatch.setattr(loadguard, "wait_for_memory", lambda name: 900)
    monkeypatch.setattr(loadguard, "min_free_mb", lambda: 2048)
    called = []
    monkeypatch.setattr(scheduler, "spawn_agent", lambda *a, **k: called.append(a))
    scheduler._job("henji")
    assert called == []


def test_job_stopped_on_timeout(monkeypatch):
    class HangingProc:
        pid = 1

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("x", timeout)

    killed = []
    monkeypatch.setattr(loadguard, "low_memory", lambda: None)
    monkeypatch.setattr(loadguard, "timeout_seconds", lambda: 60)
    monkeypatch.setattr(loadguard, "kill_tree", killed.append)
    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    proc = HangingProc()
    monkeypatch.setattr(scheduler, "spawn_agent", lambda *a, **k: proc)
    scheduler._job("henji")
    assert killed == [proc]


def test_always_run_agent_runs_after_the_wait(monkeypatch):
    _limits(monkeypatch, always_run_agents=["kihyo"])
    monkeypatch.setattr(loadguard, "wait_for_memory", lambda name: 700)
    assert loadguard.always_runs("kihyo") and not loadguard.always_runs("henji")
    ran = []
    monkeypatch.setattr(scheduler.sys, "platform", "win32")  # take the child-process path

    def fake_spawn(name, **kwargs):
        ran.append(name)
        return SimpleNamespace(wait=lambda timeout=None: 0)
    monkeypatch.setattr(scheduler, "spawn_agent", fake_spawn)
    scheduler._job("kihyo")
    assert ran  # not skipped
