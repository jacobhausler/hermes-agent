"""``/api/heartbeat`` is unauthenticated-by-design with GET-or-POST parity.

Owner ruling (tailnet trust): machine liveness probes hit ``/api/heartbeat`` without dashboard
credentials and expect ``200 {"ok": true}``. The route and its shared allowlist entry must work
under both the loopback session-token gate and the OAuth cookie gate, while sibling paths stay
gated.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from hermes_cli import web_server
from hermes_cli.dashboard_auth import clear_providers, register_provider
from hermes_cli.dashboard_auth.public_paths import PUBLIC_API_PATHS
from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider


@pytest.fixture
def gated_client():
    clear_providers()
    register_provider(StubAuthProvider())
    prev = {key: getattr(web_server.app.state, key, None)
            for key in ("bound_host", "bound_port", "auth_required")}
    web_server.app.state.bound_host = "fly-app.fly.dev"
    web_server.app.state.bound_port = 443
    web_server.app.state.auth_required = True
    try:
        yield TestClient(web_server.app, base_url="https://fly-app.fly.dev")
    finally:
        clear_providers()
        for key, value in prev.items():
            setattr(web_server.app.state, key, value)


@pytest.fixture
def loopback_client():
    clear_providers()
    prev = {key: getattr(web_server.app.state, key, None)
            for key in ("bound_host", "bound_port", "auth_required")}
    web_server.app.state.bound_host = "127.0.0.1"
    web_server.app.state.bound_port = 9119
    web_server.app.state.auth_required = False
    try:
        yield TestClient(web_server.app, base_url="http://127.0.0.1:9119")
    finally:
        clear_providers()
        for key, value in prev.items():
            setattr(web_server.app.state, key, value)


def test_heartbeat_is_in_shared_public_allowlist():
    assert "/api/heartbeat" in PUBLIC_API_PATHS


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_heartbeat_is_public_under_cookie_gate(gated_client, method):
    response = gated_client.request(method, "/api/heartbeat")

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_heartbeat_is_public_under_loopback_token_gate(loopback_client, method):
    response = loopback_client.request(method, "/api/heartbeat")

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}


@pytest.mark.parametrize("client_fixture", ["gated_client", "loopback_client"])
def test_heartbeat_allowlist_is_exact_and_does_not_open_siblings(client_fixture, request):
    client = request.getfixturevalue(client_fixture)

    assert client.post("/api/heartbeat/extra").status_code == 401
    assert client.get("/api/health/idle").status_code == 401
