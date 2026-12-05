"""The quiet turn report preserves typed failures for the caller."""
import os

from hermes_cli.quiet_single_query import read_turn_report, write_turn_report


def test_report_preserves_the_turn_owners_reason(tmp_path):
    path = str(tmp_path / "turn.json")
    write_turn_report(path, exit_code=1, error="provider request refused",
                      turn_exit_reason="provider_request_ceiling_exceeded")
    record = read_turn_report(path, os.getpid())
    assert record is not None
    assert record["exit_code"] == 1
    assert record["turn_exit_reason"] == "provider_request_ceiling_exceeded"


def test_report_without_a_reason_keeps_the_previous_shape(tmp_path):
    path = str(tmp_path / "turn.json")
    write_turn_report(path, exit_code=0, reply="done")
    assert read_turn_report(path, os.getpid()) == {
        "pid": os.getpid(), "exit_code": 0, "error": "", "reply": "done",
    }
