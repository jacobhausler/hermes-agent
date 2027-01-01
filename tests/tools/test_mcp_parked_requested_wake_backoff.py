"""A failed wake requested by a tool call must not lengthen the parked self-probe.

``_park`` used to bump ``_parked_probe_failures`` on every revival attempt, including
an ``outcome == "reconnect"`` wake requested by a tool call that finds the server
parked (``_wake_if_disconnected``). Each count doubles ``_next_park_probe_timeout``
(300 s -> 600 s -> 1200 s -> ... capped at 3600 s), so routine calls during a short
outage pushed the unattended revival from 5 to 20 or 60 minutes although the app was
already back. Only a self-probe that finds the server still down is evidence the
outage persists; requested wakes stay out of the backoff.
"""

import asyncio

import pytest


def _park_task(monkeypatch, outcomes):
    """MCPServerTask whose parked wait yields ``outcomes`` in order."""
    from tools import mcp_tool
    from tools.mcp_tool import MCPServerTask

    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_INTERVAL", 300)
    monkeypatch.setattr(mcp_tool, "_PARKED_PROBE_BACKOFF_MAX", 3600)

    task = MCPServerTask("srv")
    task._registered_tool_names = ["srv__tool"]
    task._deregister_tools = lambda: None
    monkeypatch.setattr(task, "_still_configured_enabled", lambda: True)
    seen_timeouts = []

    async def _wait(timeout=None):
        seen_timeouts.append(timeout)
        return outcomes.pop(0)

    task._wait_for_reconnect_or_shutdown = _wait
    return task, seen_timeouts


@pytest.mark.no_isolate
def test_failed_requested_wake_leaves_next_self_probe_at_interval(monkeypatch):
    """A tool-call-requested wake (outcome "reconnect") that fails must not count."""
    task, seen = _park_task(
        monkeypatch, ["reconnect", "reconnect", "reconnect", "shutdown"]
    )

    async def _scenario():
        # Three failed requested wakes, as when a job keeps calling a parked server.
        for _ in range(3):
            assert await task._park("connection lost") is False
            assert task._parked_probe_failures == 0
            assert task._next_park_probe_timeout() == 300
        assert await task._park("connection lost") is True

    asyncio.run(_scenario())
    assert seen == [300, 300, 300, 300], (
        f"a failed requested wake lengthened the next self-probe: {seen}"
    )


@pytest.mark.no_isolate
def test_failed_self_probes_still_back_off_to_cap(monkeypatch):
    """Failed self-probes still double the wait, capped at one hour."""
    task, seen = _park_task(
        monkeypatch, ["self-probe"] * 6 + ["shutdown"]
    )

    async def _scenario():
        for expected_failures in range(1, 7):
            assert await task._park("connection lost") is False
            assert task._parked_probe_failures == expected_failures
        assert task._next_park_probe_timeout() == 3600
        assert await task._park("connection lost") is True

    asyncio.run(_scenario())
    assert seen[:6] == [300, 600, 1200, 2400, 3600, 3600], seen
