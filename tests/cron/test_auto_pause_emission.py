"""Scheduler auto-pause must leave exactly one durable pulse per condition (est-yom29).

The 2026-10-26 GRAVITY-PULSE-5M incident: a command-only ``no_agent`` job (the ``command``
key with no ``script``) was auto-paused at its first dispatch and the estate clock was
swallowed for 26h — the pause record existed (``paused_reason``, a cron incident) but
nothing emitted a durable signal a watchdog could act on. Every auto-pause transition now
writes one pulse under ``<cron dir>/auto_pause_events/<key>.json`` carrying the job id and
the refusal reason; file existence is the alert-once dedupe.
"""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime

import pytest

FIXED_NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def hermes_env(tmp_path, monkeypatch):
    """Isolate HERMES_HOME and re-import the cron store against it."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "scripts").mkdir()
    (home / "cron").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    import hermes_constants

    importlib.reload(hermes_constants)
    import cron.jobs

    importlib.reload(cron.jobs)
    import cron.scheduler

    importlib.reload(cron.scheduler)
    return home


def _command_only_no_agent_job(hermes_env):
    """The est-hf71v shape: no_agent=True authored with ``command`` and no ``script``."""
    from cron.jobs import create_job, get_job, load_jobs, save_jobs

    (hermes_env / "scripts" / "pulse.sh").write_text("echo tick\n", encoding="utf-8")
    job = create_job(prompt=None, schedule="every 5m", script="pulse.sh", no_agent=True,
                     deliver="local")
    jobs = load_jobs()
    for stored in jobs:
        if stored["id"] == job["id"]:
            stored["script"] = None
            stored["command"] = "echo tick"
    save_jobs(jobs)
    return get_job(job["id"])


def _pulse_files(hermes_env):
    return sorted((hermes_env / "cron" / "auto_pause_events").glob("*.json"))


def test_command_only_no_agent_job_emits_exactly_one_pulse(hermes_env):
    from cron import scheduler
    from cron.auto_pause_events import condition_key
    from cron.jobs import get_job

    job = _command_only_no_agent_job(hermes_env)

    success, doc, final, error = scheduler.run_job(job)

    assert success is False
    assert "no_agent=True requires a script" in error
    assert "auto-paused" in doc and "auto-paused" in final

    stored = get_job(job["id"])
    assert stored["enabled"] is False and stored["state"] == "paused"

    files = _pulse_files(hermes_env)
    assert len(files) == 1
    event = json.loads(files[0].read_text(encoding="utf-8"))
    assert event["job_id"] == job["id"]
    assert event["job_name"] == job["name"]
    assert "no_agent=True requires a script" in event["reason"]
    assert event["paused_at"] == stored["paused_at"]
    assert event["paused_reason"] == stored["paused_reason"]
    assert event["key"] == condition_key(job["id"], event["reason"])
    assert files[0].name == f"{event['key']}.json"


def test_repeat_observation_of_the_same_condition_mints_no_second_pulse(hermes_env):
    from cron import scheduler
    from cron.jobs_invariants import NO_AGENT_WITHOUT_SCRIPT_ERROR

    job = _command_only_no_agent_job(hermes_env)
    scheduler.run_job(job)
    assert len(_pulse_files(hermes_env)) == 1

    scheduler._block_and_pause_job(job["id"], job["name"], NO_AGENT_WITHOUT_SCRIPT_ERROR)
    scheduler._block_and_pause_job(job["id"], job["name"], NO_AGENT_WITHOUT_SCRIPT_ERROR)

    assert len(_pulse_files(hermes_env)) == 1


def test_half_paused_self_disable_emits_one_pulse(hermes_env, monkeypatch):
    from cron import jobs as cronjobs
    from cron.jobs import get_due_jobs, save_jobs

    monkeypatch.setattr(cronjobs, "_hermes_now", lambda: FIXED_NOW)
    job = {
        "id": "half-paused",
        "name": "half-paused",
        "prompt": "x",
        "schedule": {"kind": "cron", "expr": "* * * * *", "display": "every minute"},
        "next_run_at": FIXED_NOW.isoformat(),
        "last_run_at": None,
        "enabled": True,
        "state": "active",
        "repeat": None,
        "deliver": "local",
        "paused_at": FIXED_NOW.isoformat(),
        "paused_reason": "operator paused it",
    }
    save_jobs([job])

    assert get_due_jobs() == []
    assert get_due_jobs() == []

    files = _pulse_files(hermes_env)
    assert len(files) == 1
    event = json.loads(files[0].read_text(encoding="utf-8"))
    assert event["job_id"] == "half-paused"
    assert event["reason"] == "operator paused it"
    assert event["source"] == "self_disable_half_paused"
    assert event["paused_at"] == FIXED_NOW.isoformat()


def test_pulse_rearms_only_after_the_consumer_removed_it(hermes_env):
    from cron.auto_pause_events import emit_auto_pause_event

    first = emit_auto_pause_event("job-a", "Job A", "reason one")
    assert first is not None
    assert emit_auto_pause_event("job-a", "Job A", "reason one") is None
    other = emit_auto_pause_event("job-a", "Job A", "reason two")
    assert other is not None and other["key"] != first["key"]
    assert len(_pulse_files(hermes_env)) == 2

    # The watchdog deletes a pulse once the bead exists; a later re-pause re-arms.
    _pulse_files(hermes_env)[0].unlink()
    rearmed = emit_auto_pause_event("job-a", "Job A", "reason one")
    assert rearmed is not None
    assert len(_pulse_files(hermes_env)) == 2
