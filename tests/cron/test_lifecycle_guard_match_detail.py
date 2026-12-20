"""A lifecycle refusal names the branch that matched and the offending line/token.

The generic "cannot restart, stop, or uninstall the gateway" sentence left the model guessing which
token tripped the guard, so it reworded and retried the same command in a loop (#113944 follow-up).
"""

import pytest

from cron import lifecycle_guard


def test_scan_detail_names_branch_and_token():
    unsafe, refusal, detail = lifecycle_guard.scan_gateway_lifecycle_with_detail("hermes gateway restart")

    assert unsafe is True
    assert refusal is None
    assert detail is not None
    assert "line 1, in the command: branch A" in detail
    assert "`hermes gateway restart`" in detail


def test_scan_detail_is_none_when_allowed():
    assert lifecycle_guard.scan_gateway_lifecycle_with_detail("echo hello") == (False, None, None)


def test_split_label_launchctl_match_is_named():
    detail = lifecycle_guard.describe_gateway_lifecycle_match(
        'label=ai.hermes.gateway; launchctl bootout "gui/$uid/$label"'
    )

    assert detail is not None
    assert "branch B split-label launchctl" in detail
    assert "`launchctl bootout`" in detail


def test_referenced_script_match_names_the_script_and_line(tmp_path):
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\necho hi\nhermes gateway stop\n", encoding="utf-8")

    unsafe, refusal, detail = lifecycle_guard.scan_gateway_lifecycle_with_detail(f"sh {script}")

    assert unsafe is True
    assert refusal is None
    assert detail is not None
    assert "branch A" in detail
    assert f"line 3, in referenced script `{script}`" in detail


def test_interpreter_kill_match_is_named_as_branch_e():
    detail = lifecycle_guard.describe_gateway_lifecycle_match("echo ok\npkill -9 python3\n")

    assert detail is not None
    assert "branch E" in detail
    assert "line 2, in the command" in detail
    assert "`pkill -9 python3`" in detail


def test_cron_job_refusal_names_the_match():
    with pytest.raises(lifecycle_guard.GatewayLifecycleBlocked) as excinfo:
        lifecycle_guard.check_gateway_lifecycle(
            "please run:\nsystemctl --user restart hermes-gateway\n"
        )

    message = str(excinfo.value)
    assert "Matched line 2, in the cron job: branch C" in message
    assert "`systemctl --user restart hermes-gateway`" in message
