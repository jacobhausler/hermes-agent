"""Same-host dials of the gateway's session socket do not offer permessage-deflate, and the gateway
process runs with a short interpreter switch interval.

The gateway sends one WebSocket frame per streamed token of every running session. With the extension
negotiated, each frame costs its event loop three GIL releases (deflate, flush, socket send) instead
of one, and beside agent threads the loop waits a switch interval after each.
"""
import ast
import asyncio
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

# Every module that opens a WebSocket to the gateway's own listener from the gateway's host.
LOCAL_GATEWAY_DIALS = (
    "hermes_cli/web_server_session_relay.py",
    "hermes_cli/gateway_client.py",
    "gateway/session_a2a.py",
    "tui_gateway/owner_forward.py",
    "hermes_cli/web_server_display_relay.py",
)


def _connect_calls(path: Path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "connect":
            yield node


@pytest.mark.parametrize("module", LOCAL_GATEWAY_DIALS)
def test_a_local_gateway_dial_offers_no_compression(module):
    calls = list(_connect_calls(REPO / module))
    assert calls, f"{module} no longer dials with websockets.connect; move it out of LOCAL_GATEWAY_DIALS"
    for call in calls:
        offered = {kw.arg: kw.value for kw in call.keywords}.get("compression")
        assert isinstance(offered, ast.Constant) and offered.value is None, (
            f"{module}:{call.lineno} dials the gateway offering permessage-deflate")


def test_a_dial_without_the_offer_gets_uncompressed_frames_from_a_compressing_server():
    """The server side keeps compression for peers that ask (remote browsers); declining is the
    client's choice, per connection."""
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    async def scenario():
        async def handler(ws):
            await ws.send("x" * 4096)

        async with serve(handler, "127.0.0.1", 0, compression="deflate") as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}", proxy=None, compression=None) as plain:
                assert plain.response.headers.get("Sec-WebSocket-Extensions") is None
                assert await plain.recv() == "x" * 4096
            async with connect(f"ws://127.0.0.1:{port}", proxy=None) as offered:
                assert "permessage-deflate" in offered.response.headers.get("Sec-WebSocket-Extensions", "")

    asyncio.run(scenario())


def test_the_gateway_entry_points_set_the_serving_switch_interval():
    from gateway import run

    previous = sys.getswitchinterval()
    try:
        run.use_gateway_switch_interval()
        assert sys.getswitchinterval() == pytest.approx(run.GATEWAY_SWITCH_INTERVAL_S)
        assert run.GATEWAY_SWITCH_INTERVAL_S <= 0.0005
    finally:
        sys.setswitchinterval(previous)
    # Both process entry points call it before the loop starts.
    for module, runner in (("gateway/run.py", "main"), ("hermes_cli/gateway.py", "run_gateway")):
        tree = ast.parse((REPO / module).read_text())
        body = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == runner)
        names = [n.func.id for n in ast.walk(body) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
        assert "use_gateway_switch_interval" in names, f"{module}:{runner} starts the loop at the default interval"
