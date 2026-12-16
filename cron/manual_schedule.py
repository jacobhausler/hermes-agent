"""Manual / wake schedule: an enabled job with no clock, run only when someone (or an event) asks.

A paused job can be run on demand too, but pause is a different state: it refuses event fires and
keeps a clock rule that resume brings back. A manual job (also spelled ``wake``) is enabled, has
no time rule and stores ``next_run_at: None`` for good: the due scan never finds it, resume never
invents an overdue run, and a run-now or a webhook/jetstream event runs it once and leaves it
waiting again. Pausing it still stops event fires, exactly as for a clocked job.
"""
from typing import Any, Optional

KIND = "manual"
WAKE_KIND = "wake"
_KINDS = frozenset({KIND, WAKE_KIND})
NEXT_RUN_TEXT = "only when you run it (no clock)"
_WORDS = frozenset({
    "manual", "manually", "on demand", "on-demand",
    "wake", "wake-only", "wake only",
})


def parse(schedule: str) -> Optional[dict[str, Any]]:
    """The stored schedule for a manual/wake phrase, else None so the caller tries clock forms."""
    if " ".join(str(schedule or "").lower().split()) not in _WORDS:
        return None
    normalized = " ".join(str(schedule or "").lower().split())
    kind = WAKE_KIND if normalized.startswith("wake") else KIND
    return {"kind": kind, "display": normalized}


def is_manual(job_or_schedule: Any) -> bool:
    """True for a manual/wake job record or schedule dict."""
    if not isinstance(job_or_schedule, dict):
        return False
    schedule = job_or_schedule.get("schedule", job_or_schedule)
    return isinstance(schedule, dict) and schedule.get("kind") in _KINDS
