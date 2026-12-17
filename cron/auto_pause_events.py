"""Durable auto-pause pulses: every scheduler-initiated pause leaves ONE event file.

The scheduler pauses a job when it is unrunnable (``NO_AGENT_WITHOUT_SCRIPT`` or
``EMPTY_PAYLOAD``) and self-disables an enabled+paused contradiction. That transition used
to live only in the job record (``paused_reason``) and on the job's own delivery target, so
a lane whose delivery was silent — or that nobody read — died silently: GRAVITY-PULSE-5M
auto-paused 2026-10-26 and the estate clock was swallowed for 26h before a delta noticed
(est-hf71v / est-yom29).

Each auto-pause transition now writes a JSON pulse to
``<cron dir>/auto_pause_events/<key>.json`` where ``key = sha256(job_id + reason)[:24]``.
File existence is the alert-once dedupe: a repeated observation of the same condition
cannot mint a second pulse, and a later re-pause of the same job with the same reason
emits again only after the consumer removed the pulse (one open bead per condition — the
consumer dedupes at the effect on the ``auto-pause-key`` marker). Writes are atomic (temp
file + ``os.link``) so a crash cannot leave a half-written event or a false "already
emitted".

Core stays Beads-agnostic: a watchdog consumes the pulses, files exactly ONE open bead per
key, and deletes the file once the bead exists. ``python -m cron.auto_pause_events
--selfcheck`` is the bounded runnable check of the emitting path: a throwaway
command-only no_agent job in a throwaway HERMES_HOME must produce exactly one pulse
carrying its job id and refusal reason.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Optional

from hermes_time import now as _hermes_now

logger = logging.getLogger(__name__)

EVENT_DIR_NAME = "auto_pause_events"
EVENT_KIND = "cron.auto_paused"
EVENT_SCHEMA = 1
KEY_CHARS = 24

_SELFCHECK_ENV = "HERMES_AUTO_PAUSE_SELFCHECK"


def condition_key(job_id: str, reason: str) -> str:
    """Stable per-condition key: one auto-pause condition = one job id + one reason."""
    digest = hashlib.sha256(f"{job_id}\0{reason}".encode()).hexdigest()
    return digest[:KEY_CHARS]


def events_dir() -> Path:
    """Pulse directory of the ACTIVE cron store (profile-scoped, not process-global)."""
    from cron.jobs import get_cron_dir

    return get_cron_dir() / EVENT_DIR_NAME


def emit_auto_pause_event(
    job_id: str,
    job_name: str,
    reason: str,
    *,
    paused_reason: Optional[str] = None,
    paused_at: Optional[str] = None,
    source: str = "scheduler",
) -> Optional[dict[str, Any]]:
    """Write the one pulse file for ``(job_id, reason)``. Returns the record, or None when the
    same condition was already emitted (alert-once). Raises OSError on an unwritable store —
    callers treat the emission as best-effort and log loudly."""
    job_id = str(job_id or "").strip()
    reason = str(reason or "").strip() or "unknown"
    if not job_id:
        raise ValueError("auto-pause pulse requires a job id")
    key = condition_key(job_id, reason)
    directory = events_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    final = directory / f"{key}.json"
    if final.exists():
        return None
    record = {
        "schema": EVENT_SCHEMA,
        "kind": EVENT_KIND,
        "key": key,
        "job_id": job_id,
        "job_name": str(job_name or job_id),
        "reason": reason,
        "paused_reason": paused_reason or f"Auto-paused by scheduler: {reason}",
        "paused_at": paused_at,
        "emitted_at": _hermes_now().isoformat(),
        "source": source,
    }
    tmp = directory / f".{key}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, final)
        except FileExistsError:
            return None
        return record
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def list_auto_pause_events() -> list[dict[str, Any]]:
    """Read every pulse file of the active cron store, oldest first (consumer-side helper)."""
    directory = events_dir()
    if not directory.is_dir():
        return []
    events: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            events.append(json.loads(path.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError):
            logger.warning("unreadable auto-pause pulse %s", path)
    return sorted(events, key=lambda e: str(e.get("emitted_at") or ""))


# --------------------------------------------------------------------------- selfcheck --

def _selfcheck_child() -> int:
    """Inside a throwaway HERMES_HOME: a command-only no_agent job must pulse exactly once."""
    from cron import scheduler
    from cron.jobs import get_job, load_jobs, save_jobs
    from cron.jobs_invariants import NO_AGENT_WITHOUT_SCRIPT_ERROR

    job = _plant_command_only_no_agent_job(save_jobs, load_jobs)
    success, doc, _final, error = scheduler.run_job(job)
    if success or "no_agent=True requires a script" not in str(error):
        print(f"SELFCHECK FAIL: unexpected run result success={success} error={error!r}")
        return 1
    if "auto-paused" not in doc:
        print("SELFCHECK FAIL: run doc does not report the auto-pause")
        return 1
    stored = get_job(job["id"])
    if not stored or stored.get("state") != "paused" or stored.get("enabled"):
        print(f"SELFCHECK FAIL: job not paused: {stored!r}")
        return 1
    events = list_auto_pause_events()
    if len(events) != 1:
        print(f"SELFCHECK FAIL: expected 1 pulse, found {len(events)}")
        return 1
    event = events[0]
    if event.get("job_id") != job["id"] or event.get("reason") != NO_AGENT_WITHOUT_SCRIPT_ERROR:
        print(f"SELFCHECK FAIL: pulse payload wrong: {event!r}")
        return 1
    # A repeated observation of the same condition must not mint a second pulse.
    scheduler._block_and_pause_job(job["id"], job.get("name") or job["id"],
                                   NO_AGENT_WITHOUT_SCRIPT_ERROR)
    again = list_auto_pause_events()
    if len(again) != 1:
        print(f"SELFCHECK FAIL: repeat observation minted {len(again)} pulses")
        return 1
    print(
        "SELFCHECK OK cron auto-pause emission: 1 pulse "
        f"job={event['job_id']} key={event['key']} reason={event['reason']}"
    )
    return 0


def _plant_command_only_no_agent_job(save_jobs, load_jobs) -> dict[str, Any]:
    """The est-hf71v shape: no_agent job authored with ``command`` and no ``script`` key."""
    from cron.jobs import create_job, get_job

    scripts = Path(os.environ["HERMES_HOME"]) / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "noop.sh").write_text("#!/bin/sh\necho tick\n", encoding="utf-8")
    job = create_job(prompt=None, schedule="every 5m", script="noop.sh",
                     no_agent=True, deliver="local")
    jobs = load_jobs()
    for stored in jobs:
        if stored["id"] == job["id"]:
            stored["script"] = None
            stored["command"] = "echo tick"
    save_jobs(jobs)
    planted = get_job(job["id"])
    if planted is None:
        raise RuntimeError("planted command-only no_agent job disappeared from the store")
    return planted


def _selfcheck_parent() -> int:
    from hermes_cli._startup_fast import project_root_str

    repo_root = Path(project_root_str())
    with tempfile.TemporaryDirectory(prefix="autopause-selfcheck-") as tmp:
        home = Path(tmp) / "home"
        (home / "cron").mkdir(parents=True)
        (home / "scripts").mkdir()
        env = dict(os.environ, **{
            "HERMES_HOME": str(home),
            _SELFCHECK_ENV: "1",
            "PYTHONPATH": str(repo_root) + os.pathsep + os.environ.get("PYTHONPATH", ""),
        })
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "cron.auto_pause_events", "--selfcheck"],
                cwd=str(repo_root), env=env, capture_output=True, text=True, timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"SELFCHECK FAIL: could not launch child: {exc}")
            return 2
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        return proc.returncode


def main(argv: list[str]) -> int:
    if "--selfcheck" not in argv:
        print("usage: python -m cron.auto_pause_events --selfcheck", file=sys.stderr)
        return 2
    if os.environ.get(_SELFCHECK_ENV):
        return _selfcheck_child()
    return _selfcheck_parent()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
