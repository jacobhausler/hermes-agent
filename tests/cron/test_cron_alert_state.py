"""Opt-in alert-state policy for noisy monitors (no_agent watchdog scripts).

Acceptance behavior: with ``alert_state: true`` on the job, a transient failure below N
consecutive failures stays quiet, the Nth consecutive failure sends ONE alert, continuing red
respects the existing ``cron.failure_repeat_alert_hours`` reminder window, and the first healthy
run sends one recovery line even when its stdout is the no_agent blank-run silence marker.
State rides the existing incident rail (``cron/incidents.py``) and the job's existing
``failure_streak``; no second state store.
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron import incidents
import cron.jobs as cron_jobs
import cron.scheduler as sched
from hermes_time import now as _hermes_now


def _point_db(monkeypatch, tmp_path):
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    return incidents


def _job(**overrides):
    job = {
        "id": "alert-state-job",
        "name": "watchdog",
        "no_agent": True,
        "script": "watch.py",
        "alert_state": True,
        "failure_streak": 0,
        "deliver": "slack:alerts",
        "schedule": {"kind": "interval", "minutes": 5, "display": "every 5m"},
    }
    job.update(overrides)
    return job


def _failure(job, error="HTTP 502 from upstream"):
    """One failing tick: compose the notice, then settle the delivery like the scheduler does."""
    content, _blocked, _silent, _acked, incident_id = sched._compose_run_delivery(
        job, success=False, error=error, final_response="alert body", output_file=None,
    )
    if content.strip():
        sched._mark_incident_alerted(incident_id)
    job["failure_streak"] = int(job.get("failure_streak") or 0) + 1
    return content


def _success(job, final_response=sched.SILENT_MARKER):
    """One healthy tick (blank stdout in no_agent is SILENT_MARKER)."""
    content, *_ = sched._compose_run_delivery(
        job, success=True, error=None, final_response=final_response, output_file=None,
    )
    job["failure_streak"] = 0
    return content


def test_transient_failure_stays_quiet_and_healthy_run_stays_silent(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    job = _job()

    first = _failure(job)
    assert first == "", "first transient failure must not alert"
    assert _success(job) == sched.SILENT_MARKER, "no alert meant no recovery line; blank stays silent"
    assert inc.count_incidents("resolved") == 1


def test_n_consecutive_failures_alert_once_then_respect_reminder_window(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    job = _job()

    assert _failure(job) == ""  # 1/3 — transient, quiet
    assert _failure(job) == ""  # 2/3 — still quiet
    alert = _failure(job)       # 3/3 — the one alert
    assert alert.strip() and "watchdog" in alert
    rows = inc.list_incidents()
    assert len(rows) == 1 and rows[0]["state"] == "alerted"

    assert _failure(job) == "", "continuing red inside the reminder window stays quiet"
    assert _failure(job) == ""

    # Cooldown elapsed: exactly one reminder, then quiet again.
    stale = (_hermes_now() - timedelta(hours=7)).isoformat()
    with inc._transaction() as conn:
        conn.execute("UPDATE cron_incidents SET alerted_at=?", (stale,))
    reminder = _failure(job)
    assert reminder.strip(), "one reminder after cron.failure_repeat_alert_hours"
    assert _failure(job) == "", "the reminder restarts the cooldown window"


def test_continuing_red_with_drifting_error_text_still_respects_reminder_window(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    job = _job()

    for _ in range(2):
        assert _failure(job, "upstream 502 body A") == ""
    assert _failure(job, "upstream 502 body A").strip()
    # Same outage, rotated edge error text: must not mint a fresh alert inside the window.
    assert _failure(job, "upstream 502 body B") == ""
    assert inc.count_incidents(state="alerted") == 1


def test_first_healthy_run_sends_one_recovery_line_even_with_blank_stdout(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    job = _job()
    for _ in range(3):
        _failure(job)
    assert next(iter(inc.list_incidents()))["state"] == "alerted"

    recovery = _success(job, sched.SILENT_MARKER)
    assert "recovered" in recovery.lower()
    assert "watchdog" in recovery
    assert not sched._is_cron_silence_response(recovery)
    assert inc.list_incidents(state="alerted") == []

    assert _success(job, sched.SILENT_MARKER) == sched.SILENT_MARKER, "only the first healthy run notifies"


def test_threshold_is_configurable_via_cron_alert_state_failures(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cron_jobs, "_cron_config_number",
        lambda key, default, cast: 2 if key == "alert_state_failures" else cast(default),
    )
    job = _job()

    assert _failure(job) == ""
    assert _failure(job).strip(), "alerts at the configured N=2"


def test_default_off_preserves_first_failure_alert(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    job = _job(alert_state=False)

    assert _failure(job).strip(), "without opt-in a first failure still alerts as before"


def test_alert_state_job_field_roundtrips_and_validates(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(cron_jobs, "HERMES_DIR", tmp_path)
    monkeypatch.setattr(cron_jobs, "CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr(cron_jobs, "JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr(cron_jobs, "OUTPUT_DIR", tmp_path / "cron" / "output")
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "watch.py").write_text("print('ok')\n", encoding="utf-8")

    job = cron_jobs.create_job(
        prompt=None, schedule="every 5m", script="watch.py", no_agent=True,
        deliver="local", alert_state=True,
    )
    assert job["alert_state"] is True
    assert cron_jobs.get_job(job["id"])["alert_state"] is True

    updated = cron_jobs.update_job(job["id"], {"alert_state": False})
    assert updated["alert_state"] is False
    with pytest.raises(ValueError):
        cron_jobs.update_job(job["id"], {"alert_state": "maybe"})
