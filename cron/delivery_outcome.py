"""Write a queued cron delivery's terminal outcome back onto the run that queued it.

An agent run hands its send to ``cron.delivery_queue`` and books ``last_status =
"delivery_queued"`` / ledger ``delivery_outcome = "queued"``. Once a gateway drain sends,
refuses, suppresses or fences the send ``unknown``, the job record and the execution
ledger must carry the real result (main's inline ``ok``/``delivered`` and
``delivery_failed``/``failed`` + ``last_delivery_error``); otherwise ``hermes cron list``
says "delivery still in progress" forever and refused sends never surface.

Both sides call :func:`settle_queued_delivery`: the drain right after it terminalizes a
row, and the run right after its own bookkeeping (a drain can finish before the run's
``mark_job_run`` lands). Every write is fenced on the execution id, so the call is
idempotent and never rewrites a later run's status.
"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# Queue terminal status -> ledger delivery_outcome. ``unknown`` (owner died mid-send, never
# retried) is surfaced as a failure: the user cannot be told the result arrived.
_LEDGER_OUTCOME = {
    "delivered": "delivered", "suppressed": "suppressed", "failed": "failed", "unknown": "failed",
}


def _delivery_lane(job: dict) -> str:
    """The job's configured output lane, normalized for a stable incident signature."""
    from cron.scheduler_delivery import _normalize_deliver_value

    lane = _normalize_deliver_value(job.get("deliver"))
    return lane


def _due_delivery_incident(job: dict) -> Optional[str]:
    """Open or refresh the job's lane-keyed delivery incident; its id when a notice is due.

    The signature is the job + output lane, not the adapter error text (receipt ids and retry
    counters vary per run and would mint a new incident each time). A notice is due when the
    incident is new or re-opened, or ``alerted`` past ``cron.failure_repeat_alert_hours``; a
    ``detected`` row whose notice never left and an operator-``closed`` one stay quiet, so a lane
    that refuses every run stays alertable without pinging once per tick.
    """
    from cron.incidents import DELIVERY_FAILURE_TYPE, get_incident, upsert_incident
    from cron.scheduler import _repeat_alert_withheld

    incident_id, is_new = upsert_incident(
        job["id"], f"output delivery to {_delivery_lane(job)} failed",
        job_name=job.get("name"), failure_type=DELIVERY_FAILURE_TYPE)
    incident = get_incident(incident_id) or {}
    if is_new or (incident.get("state") == "alerted" and not _repeat_alert_withheld(incident)):
        return incident_id
    return None


def _notice_lane(job: dict) -> Optional[str]:
    """The job's explicit failure lane, or None: the output lane just refused this job's
    message, so a notice needs a lane of its own (``failure_deliver``)."""
    from cron.scheduler_delivery import _normalize_deliver_value

    lane = str(job.get("failure_deliver") or "").strip()
    return None if not lane or _normalize_deliver_value(lane) == "local" else lane


def record_delivery_result(
    job: dict, execution_id: Optional[str], delivery_error: Optional[str], *,
    for_failure: bool = False, direct: bool = False,
) -> None:
    """React to one terminal send of a run's output.

    A clean send resolves the job's delivery incidents. A refused one opens (or refreshes) a
    lane-keyed incident, so ``hermes cron incidents`` lists it, and queues ONE notice through the
    job's ``failure_deliver`` lane behind that incident's throttle. A failed notice never
    produces another notice. Best-effort: a ledger/delivery problem never breaks the run path.
    """
    if for_failure:
        return
    try:
        if not delivery_error:
            from cron.incidents import resolve_delivery_incidents

            resolve_delivery_incidents(job["id"])
            return
        incident_id = _due_delivery_incident(job)
        lane = _notice_lane(job)
        if incident_id is None or lane is None:
            logger.info(
                "Cron delivery %s: no failure notice (no failure_deliver lane, or the incident "
                "was already raised)", execution_id)
            return
        from agent.redact import redact_sensitive_text
        from cron.scheduler_failure_copy import delivery_failed_notice

        cleaned = redact_sensitive_text(str(delivery_error), force=True, redact_url_credentials=True)
        content = delivery_failed_notice(
            job.get("name") or job["id"], job["id"], " ".join(cleaned.split())[:180])
        notice_id = f"{execution_id or job['id']}:delivery-failure"
        notice_job = dict(job, failure_deliver=lane, _failure_incident_id=incident_id)
        if direct:
            from cron import scheduler

            notice_job["execution_id"] = notice_id
            error = scheduler._deliver_result(notice_job, content, for_failure=True)
            if not error and not notice_job.get("_notification_all_targets_suppressed"):
                scheduler._mark_incident_alerted(incident_id)
        else:
            from cron.delivery_queue import enqueue

            enqueue(notice_id, notice_job, content, for_failure=True)
    except Exception:
        logger.warning("Cron delivery %s: could not record delivery result", execution_id,
                       exc_info=True)


def _settle_job_record(job_id: str, execution_id: str, delivery_error: Optional[str]) -> bool:
    """Stamp the outcome onto the job only while *execution_id* is still its current run:
    the ledger's latest attempt for the job AND the job's latest recorded completion."""
    from cron.executions import latest_execution
    from cron.jobs import _with_job, save_jobs
    from cron.jobs_error_text import sanitize_persisted_error

    # The queue row is redacted but not length-bounded; jobs.json gets the same cap as every
    # other last_delivery_error writer, and the no-op check compares the stored form.
    delivery_error = sanitize_persisted_error(delivery_error)
    latest = latest_execution(job_id)
    if latest is None or latest.get("id") != execution_id:
        return False

    def apply(jobs, _i, job):
        completions = job.get("canonical_completions") or []
        if not completions or completions[-1] != execution_id:
            return False
        previous_status = job.get("last_status")
        status = previous_status
        if status == "delivery_queued":
            status = "delivery_failed" if delivery_error else "ok"
        if status == "delivery_failed":
            last_error = delivery_error
        elif status == "ok" and previous_status == "delivery_queued":
            last_error = None
        else:
            last_error = job.get("last_error")
        if (status, delivery_error, last_error) == (
                job.get("last_status"), job.get("last_delivery_error"), job.get("last_error")):
            return True
        job["last_status"] = status
        job["last_error"] = last_error
        job["last_delivery_error"] = delivery_error
        save_jobs(jobs)
        return True

    return bool(_with_job(job_id, apply, missing=False))


def _terminal(execution_id: str) -> Optional[tuple[str, Optional[str], bool]]:
    """``(ledger_outcome, delivery_error, for_failure)`` once the queue row is terminal, else None."""
    from cron.delivery_queue import get_status

    row = get_status(str(execution_id))
    if not row or row["status"] not in _LEDGER_OUTCOME:
        return None
    delivery_error = None
    if row["status"] in ("failed", "unknown"):
        delivery_error = str(row.get("error") or f"delivery {row['status']}")
    return _LEDGER_OUTCOME[row["status"]], delivery_error, bool(row.get("for_failure"))


def settled_outcome(execution_id: str) -> Optional[str]:
    """The ledger outcome a drain already reached for *execution_id* (None while queued)."""
    terminal = _terminal(execution_id)
    return terminal[0] if terminal else None


def settle_queued_delivery(job_id: Optional[str], execution_id: Optional[str]) -> bool:
    """Apply the queue's terminal outcome for *execution_id*; False while still in flight."""
    if not job_id or not execution_id:
        return False
    terminal = _terminal(str(execution_id))
    if terminal is None:
        return False
    from cron.executions import settle_delivery_outcome

    settle_delivery_outcome(str(execution_id), terminal[0])
    applied = _settle_job_record(str(job_id), str(execution_id), terminal[1])
    if applied:
        from cron.jobs import get_job

        job = get_job(str(job_id))
        if job:
            record_delivery_result(
                job, str(execution_id), terminal[1], for_failure=terminal[2])
    return True


def settle_quietly(job_id: Optional[str], execution_id: Optional[str]) -> None:
    """Bookkeeping failure must not undo a terminal at-most-once send or fail its run."""
    try:
        settle_queued_delivery(job_id, execution_id)
    except Exception:
        logger.warning("Cron delivery %s: outcome write-back failed", execution_id, exc_info=True)
