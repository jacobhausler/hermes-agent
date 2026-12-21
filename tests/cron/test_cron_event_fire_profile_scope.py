"""Event-routed cron fires after a gateway restart: deterministic Bot Chat outcomes.

An event route (e.g. jetstream ``alert-beads``) fires an existing job from the adapter's
event-job thread under the routed profile's runtime scope. During the restart/reconnect
window the loopback authority RPC can miss its 30s reply budget *after* the authority already
admitted the turn. The delivery outcome must still be recorded deterministically — a durable
receipt or an explicit non-attempt receipt with a named reason — never an empty
``unverified:``. A duplicate wake while the job is in flight must not double-run it.
"""
import json
import threading

from cron import scheduler_delivery as delivery
from cron import scheduler as sched
from cron import jobs as cron_jobs
from gateway.run import _profile_runtime_scope
from tools import bot_live_delivery as mailbox


def _profile(root, name):
    home = root / "profiles" / name
    (home / "scripts").mkdir(parents=True, exist_ok=True)
    (home / "cron").mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model:\n  default: test-model\n  provider: test\n")
    return home


def _write_queued_receipt(home, delivery_id, message, notification_category="result"):
    record = {
        "status": "queued", "delivery_id": delivery_id, "profile_home": str(home.resolve()),
        "session_id": "bot", "message": message, "admission_id": "adm-" + delivery_id[:8],
        "reply": "", "error": "", "reason": "",
    }
    if notification_category != "result":
        record["notification_category"] = notification_category
    with mailbox._locked(home) as root:
        mailbox._write(root / f"{delivery_id}.json", record)
    return record


def test_deliver_event_fire_profile_scope_after_reconnect(tmp_path, monkeypatch):
    """Deliver an event fire under the routed profile scope with the post-restart RPC timeout:

    - the authority-admitted receipt is re-read and the outcome recorded as queued (no empty
      ``unverified:`` and no duplicate admission);
    - a second wake while the first is in flight is refused deterministically (no double-run);
    - exactly one execution and one admission exist for the wake.
    """
    root = tmp_path / "hermes"
    ops_home = _profile(root, "ops")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    (tmp_path / "user").mkdir()
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: root / "profiles")
    from gateway import config as gateway_config
    monkeypatch.setattr(gateway_config, "load_gateway_config", lambda: None)
    monkeypatch.setattr(delivery._sched, "load_config", dict)

    (ops_home / "scripts" / "evt.sh").write_text("#!/bin/sh\necho 'alert snapshot'\n")
    with _profile_runtime_scope(ops_home, hydrate_secrets=False):
        with cron_jobs.use_cron_store(ops_home):
            job = cron_jobs.create_job(
                prompt=None, schedule="every 5m", name="event-probe", script="evt.sh",
                no_agent=True, deliver="bot-chat",
            )

    started = threading.Event()
    release = threading.Event()
    runs = []

    def fake_script(job, script_path, workdir=None, cancel_event=None):
        runs.append(str(script_path))
        started.set()
        assert release.wait(20), "test did not release the first run"
        return True, "alert snapshot"

    monkeypatch.setattr(sched, "_run_job_script_with_claim_heartbeat", fake_script)
    monkeypatch.setattr(mailbox, "find_canonical_live_owner", lambda home: {
        "session_id": "bot", "profile_home": str(home), "canonical": True,
        "lease_id": "authority-1", "live_session_id": "bot",
    })
    admitted = []

    def fake_deliver(home, owner, message, *, delivery_id, notification_category="result"):
        _write_queued_receipt(home, delivery_id, message, notification_category)
        admitted.append((delivery_id, message))
        # The authority admitted the turn, but its reply missed the client's 30s budget
        # (empty TimeoutError str — the observed first-90s post-restart failure).
        raise TimeoutError()

    monkeypatch.setattr(mailbox, "deliver_to_live_owner", fake_deliver)

    result_box = {}

    def first_fire():
        with _profile_runtime_scope(ops_home, hydrate_secrets=False):
            result_box["first"] = delivery_execute = __import__(
                "tools.cronjob_tools", fromlist=["execute_job_for_event"]
            ).execute_job_for_event(job["id"], "JetStream event: haus.alert.firing")

    thread = threading.Thread(target=first_fire)
    thread.start()
    try:
        assert started.wait(20), "event fire never reached the script"
        with _profile_runtime_scope(ops_home, hydrate_secrets=False):
            from tools.cronjob_tools import execute_job_for_event
            duplicate = execute_job_for_event(job["id"], "duplicate JetStream delivery")
    finally:
        release.set()
        thread.join(timeout=30)
    assert not thread.is_alive(), "event fire did not finish"
    first = result_box["first"]

    assert duplicate["success"] is False
    assert duplicate["claimed"] is False and "already being fired" in duplicate["error"]
    assert len(runs) == 1, "duplicate wake double-fired the event job"
    assert first["claimed"] is True and first["success"] is True, first
    assert len(admitted) == 1

    key, payload = admitted[0]
    assert "alert snapshot" in payload
    with _profile_runtime_scope(ops_home, hydrate_secrets=False):
        current = cron_jobs.get_job(job["id"])
        from cron.executions import list_executions
        executions = list_executions(job_id=job["id"])
        record = mailbox.read_delivery_result(ops_home, key)
    assert current["last_status"] in ("ok", "delivery_queued"), current["last_status"]
    assert current.get("last_delivery_error") is None
    assert current["last_delivery_queued"]["bot-chat:(own)"]["delivery_id"] == key
    assert record and record["status"] == "queued" and record["message"] == payload
    assert len(executions) == 1 and executions[0]["status"] == "completed"


def test_timeout_after_admission_reports_receipt_status(tmp_path, monkeypatch):
    """A TimeoutError with no message after the authority admitted the id is a queued receipt,
    not an empty ``unverified:``, and a settled receipt resolves the delivery."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mailbox, "find_canonical_live_owner", lambda home: {"session_id": "bot"})
    state = {"status": "queued"}

    def fake_deliver(home, owner, message, *, delivery_id, notification_category="result"):
        record = _write_queued_receipt(home, delivery_id, message, notification_category)
        record["status"] = state["status"]
        with mailbox._locked(home) as root:
            mailbox._write(root / f"{delivery_id}.json", record)
        raise TimeoutError()

    monkeypatch.setattr(mailbox, "deliver_to_live_owner", fake_deliver)
    job = {"id": "j1", "name": "alert-beads"}
    outcome = delivery._deliver_to_bot_chat(job, "the report", "")
    assert outcome and "queued" in outcome and "receipt" in outcome
    assert "unverified: " not in outcome
    assert job["_bot_chat_delivery_receipts"]["bot-chat:(own)"]["status"] == "queued"

    state["status"] = "settled"
    settled_job = {"id": "j1", "name": "alert-beads", "execution_id": "run-2"}
    assert delivery._deliver_to_bot_chat(settled_job, "the report", "") is None
    assert settled_job["_bot_chat_delivery_receipts"]["bot-chat:(own)"]["status"] == "settled"


def test_pre_dial_failure_parks_an_explicit_non_attempt_receipt(tmp_path, monkeypatch):
    """A definite no-send (PreDialError, empty message) parks on the durable defer lane with a
    named reason instead of being dropped as a dead-end unverified failure."""
    from unittest import mock
    from tools.bot_live_delivery import PreDialError

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mailbox, "find_canonical_live_owner", lambda home: {"session_id": "bot"})
    monkeypatch.setattr(mailbox, "deliver_to_live_owner", mock.Mock(side_effect=PreDialError("")))
    job = {"id": "j1", "name": "alert-beads", "execution_id": "run-1"}
    err = delivery._deliver_to_bot_chat(job, "out", "")
    assert err and "queued" in err and "PreDialError" in err
    assert job["_bot_chat_delivery_receipts"]["bot-chat:(own)"]["status"] == "queued"
    (path,) = list((tmp_path / "cron" / "bot_chat_pending").glob("*.json"))
    record = json.loads(path.read_text())
    assert record["status"] == "queued" and record["for_failure"] is False
    assert record["reason"].startswith("pre_dial_failure: PreDialError:")


def test_unverified_detail_names_class_even_with_empty_exception(tmp_path, monkeypatch):
    from unittest import mock

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mailbox, "find_canonical_live_owner", lambda home: {"session_id": "bot"})
    monkeypatch.setattr(mailbox, "deliver_to_live_owner", mock.Mock(side_effect=TimeoutError()))
    err = delivery._deliver_to_bot_chat(
        {"id": "j1", "name": "n", "execution_id": "run-1"}, "out", "")
    assert err and "unverified: " in err
    detail = err.split("unverified: ", 1)[1].strip()
    assert detail and "TimeoutError" in detail
