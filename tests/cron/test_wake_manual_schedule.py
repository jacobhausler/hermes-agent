"""Wake-only / manual cron executors: first-class runtime support.

Covers:
- schedule kinds ``manual``/``wake`` (enabled, never self-fire, claims pass),
- hot re-apply of an enable/edit into a running gateway (no half-paused wait),
- rejected or failed claims never terminalize a one-shot sentinel.
"""
from __future__ import annotations

import pytest

from cron import jobs
from tools.cronjob_tools import cronjob, execute_job_for_event


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "scripts").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    marker = tmp_path / "runs.log"
    (home / "scripts" / "count.sh").write_text(
        f"echo ran >> '{marker}'\necho ran\n", encoding="utf-8")
    return marker


def _due_ids():
    return {j["id"] for j in jobs.get_due_jobs()}


@pytest.mark.parametrize("word,kind", [
    ("manual", "manual"),
    ("manually", "manual"),
    ("on demand", "manual"),
    ("wake", "wake"),
    ("wake-only", "wake"),
])
def test_manual_wake_schedule_parses_and_never_self_fires(home, word, kind):
    job = jobs.create_job(None, word, name=f"{kind}-job", script="count.sh", no_agent=True)
    assert job["schedule"]["kind"] == kind
    assert job["enabled"] is True
    assert job["state"] == "scheduled"
    assert job["next_run_at"] is None
    assert job["id"] not in _due_ids()


def test_manual_job_runs_each_time_asked_and_stays_waiting(home):
    job = jobs.create_job(None, "manual", name="on-demand", script="count.sh", no_agent=True)
    marker = home

    for n in (1, 2):
        result = execute_job_for_event(job["id"], "event context")
        assert result["claimed"] and result["success"], result
        assert marker.read_text().count("ran") == n
        after = jobs.get_job(job["id"])
        assert after["enabled"] is True
        assert after["state"] == "scheduled"
        assert after["next_run_at"] is None
        assert after["id"] not in _due_ids()


def test_manual_job_claim_passes_without_an_occurrence_slot(home):
    """A wake route's plain store CAS claim (no manual flag) succeeds on a manual job."""
    job = jobs.create_job(None, "manual", name="plain-claim", script="count.sh", no_agent=True)
    claimed = jobs.claim_job_for_fire(job["id"], return_job=True)
    assert isinstance(claimed, dict)
    assert claimed["fire_claim"] is not None
    assert claimed["_scheduled_instant"] is None
    assert jobs.get_job(job["id"])["next_run_at"] is None


def test_pause_blocks_manual_event_and_resume_invents_no_due_run(home):
    job = jobs.create_job(None, "wake", name="wake-job", script="count.sh", no_agent=True)
    jobs.pause_job(job["id"])
    refused = execute_job_for_event(job["id"], "event context")
    assert refused["claimed"] is False and not home.exists()

    resumed = jobs.resume_job(job["id"])
    assert resumed["enabled"] is True
    assert resumed["next_run_at"] is None
    assert resumed["id"] not in _due_ids()
    assert execute_job_for_event(job["id"], "event context")["success"] is True
    assert home.read_text().count("ran") == 1


def test_enabling_a_half_paused_row_is_hot_applied_for_event_dispatch(home):
    """Edit/enable clears pause markers atomically so the next event claim passes immediately."""
    job = jobs.create_job(None, "every 1h", name="wake-route", script="count.sh", no_agent=True)
    # Simulate the legacy half-paused record left by enabling without clearing pause markers.
    records = jobs.load_jobs()
    records[0].update(enabled=True, state="paused",
                      paused_at="2026-10-18T16:30:00+00:00", paused_reason="operator hold")
    jobs.save_jobs(records)
    assert jobs.claim_job_for_fire(job["id"]) is False

    # An edit (schedule update) heals the contradiction and notifies no waiting TTL is needed.
    updated = jobs.update_job(job["id"], {"schedule": "manual"})
    assert updated["enabled"] is True
    assert updated["state"] == "scheduled"
    assert updated["paused_at"] is None
    assert updated["paused_reason"] is None
    assert jobs.is_job_runnable(updated) is True

    result = execute_job_for_event(job["id"], "event context")
    assert result["claimed"] and result["success"], result
    assert home.read_text().count("ran") == 1


def test_rejected_claim_on_oneshot_sentinel_never_terminalizes(home):
    """A paused one-shot far-future sentinel stays armed after a refused event fire."""
    job = jobs.create_job(None, "2027-01-01T00:00:00", name="sentinel",
                          script="count.sh", no_agent=True)
    slot = job["next_run_at"]
    jobs.pause_job(job["id"])

    result = execute_job_for_event(job["id"], "event context")
    assert result["claimed"] is False
    after = jobs.get_job(job["id"])
    assert (after["state"], after["enabled"]) == ("paused", False)
    assert after["next_run_at"] == slot
    assert after["repeat"] == {"times": 1, "completed": 0}
    assert not home.exists()


def test_failed_claim_on_oneshot_sentinel_never_terminalizes(home, monkeypatch):
    """A claim that raises (lock/store error) is not a run: it must not retire the sentinel."""
    job = jobs.create_job(None, "2027-01-01T00:00:00", name="sentinel-fail",
                          script="count.sh", no_agent=True)
    slot = job["next_run_at"]

    def boom(*_a, **_kw):
        raise TimeoutError("jobs lock timed out")

    monkeypatch.setattr("tools.cronjob_tools.claim_job_for_fire", boom)
    result = execute_job_for_event(job["id"], "event context")
    assert result["claimed"] is False
    assert "jobs lock timed out" in result["error"]
    after = jobs.get_job(job["id"])
    assert (after["state"], after["enabled"]) == ("scheduled", True)
    assert after["next_run_at"] == slot
    assert after["repeat"] == {"times": 1, "completed": 0}
    assert after["last_run_at"] is None


def test_refused_paused_fire_is_logged_not_swallowed(home, caplog):
    job = jobs.create_job(None, "manual", name="logged-refusal", script="count.sh", no_agent=True)
    jobs.pause_job(job["id"])
    with caplog.at_level("WARNING"):
        assert jobs.claim_job_for_fire(job["id"]) is False
    assert any("paused/disabled" in rec.getMessage() for rec in caplog.records)
