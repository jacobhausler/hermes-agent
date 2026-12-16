"""Delivery failures surface their refusal reason and stay alertable when repeated."""
from __future__ import annotations

import json
from unittest import mock

import pytest


def test_delivery_failed_mirrors_refusal_reason_into_last_error(tmp_path, monkeypatch):
    """A delivery_failed leg is not silent: last_error names the refusal, and a later
    clean run clears it back to ok/None."""
    from cron import jobs

    with jobs.use_cron_store(tmp_path):
        job = jobs.create_job(prompt="Digest", schedule="every 1h", deliver="bot-chat")
        refusal = "bot-chat delivery to profile '(own)' unverified: GatewayRPCError: admission_conflict"
        jobs.mark_job_run(job["id"], True, delivery_error=refusal)
        saved = jobs.get_job(job["id"])
        assert saved["last_status"] == "delivery_failed"
        assert saved["last_error"] == refusal
        assert saved["last_delivery_error"] == refusal
        assert saved["failure_streak"] == 0

        jobs.mark_job_run(job["id"], True)
        healed = jobs.get_job(job["id"])
        assert healed["last_status"] == "ok"
        assert healed["last_error"] is None
        assert healed["last_delivery_error"] is None


def test_bot_chat_admission_conflict_names_the_refusal_class(tmp_path, monkeypatch):
    """A refused owner delivery reports the exception class and reason code, not a bare colon."""
    from cron import scheduler_delivery as delivery
    from hermes_cli.gateway_client import GatewayRPCError
    from tools import bot_live_delivery as mailbox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mailbox, "find_canonical_live_owner", lambda home: {"session_id": "local-bot"})
    monkeypatch.setattr(
        mailbox, "deliver_to_live_owner",
        mock.Mock(side_effect=GatewayRPCError("admission_conflict")))

    err = delivery._deliver_to_bot_chat(
        {"id": "digest", "name": "Digest", "execution_id": "run-1"}, "report", "")
    assert err is not None
    assert "GatewayRPCError" in err and "admission_conflict" in err


def test_refused_pin_receipt_records_the_refusal_class(tmp_path):
    from gateway.session_bot_mailbox import _refuse_pin
    from tools.bot_live_delivery import read_delivery_result

    key = "a" * 32
    home = tmp_path
    mailbox_dir = home / "runtime" / "bot_live_delivery"
    mailbox_dir.mkdir(parents=True)
    record = {
        "delivery_id": key, "id": key, "status": "ambiguous",
        "profile_home": str(home), "session_id": "bot-session", "principal_id": "uid:1",
        "message": "report",
    }
    (mailbox_dir / f"{key}.json").write_text(json.dumps(record))

    _refuse_pin(home, key, "admission_conflict")

    receipt = read_delivery_result(home, key)
    assert receipt["status"] == "failed" and receipt["refused"] is True
    assert "admission_conflict" in receipt["error"]
    assert receipt["reason"] == "agent_blocked"


def test_repeated_delivery_failure_is_one_alertable_incident_then_resolves(tmp_path, monkeypatch):
    """Repeated delivery_failed runs share one lane-keyed incident and one notice per cooldown;
    a clean send resolves it, and the next refusal is news again."""
    from cron import incidents, scheduler
    from cron.delivery_outcome import record_delivery_result

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    notices = []
    monkeypatch.setattr(
        scheduler, "_deliver_result",
        lambda job, content, **kw: notices.append(content) or None)

    job = {
        "id": "botchat-digest", "name": "Digest", "deliver": "bot-chat",
        "failure_deliver": "slack:alerts",
    }
    refusal = "bot-chat delivery to profile '(own)' unverified: admission_conflict"

    record_delivery_result(job, "exec-1", refusal, direct=True)
    record_delivery_result(job, "exec-2", refusal, direct=True)
    rows = incidents.list_incidents()
    assert len(rows) == 1
    assert rows[0]["failure_type"] == "delivery_failed"
    assert rows[0]["state"] == "alerted"
    assert len(notices) == 1 and "delivering its result failed" in notices[0]
    assert "admission_conflict" in notices[0]

    # A successful run alone does not clear the delivery incident; a clean send does.
    incidents.close_incidents_for_recovered_job(job["id"])
    assert incidents.list_incidents()[0]["state"] == "alerted"
    record_delivery_result(job, "exec-3", None, direct=True)
    assert incidents.list_incidents()[0]["state"] == "resolved"

    # After recovery, the same lane refusing again alerts once more.
    record_delivery_result(job, "exec-4", refusal, direct=True)
    assert len(notices) == 2
