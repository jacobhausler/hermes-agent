"""_summarize_cron_failure_for_delivery must not mislabel local state.db writer contention
as a model/fallback failure, and cron incidents must not group it as ``timeout``.

Field-reported regression (keeper-watch job 6241fc053308, 2026-11-25 UTC, slots 14:30/15:30):
the run died with ``WriterMutexTimeout: database is locked (in-process state.db writer mutex
exceeded write patience)``. The class name ends in "Timeout", so the text-based provider
classifier produced "the AI model service did not respond in time. No backup provider
succeeded either." — blaming a model route that was never the limiter — and the incident was
grouped as ``timeout``. Storage contention is now matched before provider classification and
the actual error text is retained in the notice. The cause of the contention itself is a
separate question; the notice must at least name the right system.
"""

from cron import incidents, scheduler
from cron.scheduler import _summarize_cron_failure_for_delivery
from cron.scheduler_failure_copy import is_storage_contention

IN_PROCESS_LOCK = (
    "WriterMutexTimeout: database is locked (in-process state.db writer mutex "
    "exceeded write patience)"
)
CROSS_PROCESS_LOCK = (
    "sqlite3.OperationalError: database is locked (another Hermes process held the "
    "state.db write lock for over 60s — likely a long maintenance operation such as "
    "VACUUM, a large WAL checkpoint, or an older pre-update process; the database "
    "itself is healthy)"
)


def test_state_db_writer_mutex_is_not_reported_as_provider_timeout():
    job = {"name": "keeper-watch", "id": "6241fc053308"}
    msg = _summarize_cron_failure_for_delivery(job, IN_PROCESS_LOCK)
    assert "did not respond in time" not in msg
    assert "backup provider" not in msg.lower()
    assert "storage contention" in msg.lower()
    assert "database is locked" in msg  # the actual error is retained, not replaced
    assert "keeper-watch" in msg


def test_cross_process_state_db_lock_also_avoids_the_provider_blame():
    job = {"name": "keeper-watch", "id": "6241fc053308"}
    msg = _summarize_cron_failure_for_delivery(job, CROSS_PROCESS_LOCK)
    assert "did not respond in time" not in msg
    assert "storage contention" in msg.lower()
    assert "state.db write lock" in msg


def test_no_agent_job_gets_the_storage_notice_too():
    # The lock is hit on the persistence path, not the model path — script jobs are affected
    # identically and must not fall through to the generic notice without naming contention.
    job = {"name": "census", "id": "45990255b4c2", "no_agent": True}
    msg = _summarize_cron_failure_for_delivery(job, IN_PROCESS_LOCK)
    assert "storage contention" in msg.lower()
    assert "database is locked" in msg


def test_genuine_provider_timeout_still_gets_provider_guidance(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: {"fallback_providers": []})
    monkeypatch.setattr(scheduler, "get_fallback_chain", lambda cfg: [])
    job = {"name": "CI Autofix Poller", "id": "f7fe78574bda"}
    msg = _summarize_cron_failure_for_delivery(job, "ReadTimeout: The read operation timed out")
    assert "did not respond in time" in msg
    assert "storage contention" not in msg.lower()


def test_provider_prose_that_merely_says_busy_is_not_storage_contention():
    assert not is_storage_contention('HTTP 503: "server busy, please retry"')
    assert not is_storage_contention("ReadTimeout: The read operation timed out")


def test_incidents_group_state_db_lock_as_storage_not_timeout():
    assert incidents._classify_failure_type(IN_PROCESS_LOCK) == "storage"
    assert incidents._classify_failure_type(CROSS_PROCESS_LOCK) == "storage"
    assert incidents._classify_failure_type("ReadTimeout: timed out") == "timeout"
