"""Finite request ceilings are admission policy, not session configuration."""
import pytest
from pydantic import ValidationError

from gateway.session_finite import admit_finite, execute_finite_admission
from persistence.core.errors import AuthorityRefusal
from tui_gateway.contracts.canonical_sessions import CanonicalSubmitParams


def test_finite_request_ceiling_accepts_zero_and_refuses_malformed_input():
    fields = {"session_id": "example", "submission_id": "example-turn", "text": "work", "finite": True}
    parsed = CanonicalSubmitParams.model_validate(fields | {"max_provider_requests": 0})
    params = parsed.model_dump(exclude_unset=True)
    assert admit_finite(params) == {"finite": True, "max_provider_requests": 0}
    assert admit_finite(fields) == {"finite": True}
    for value in (True, "1", 1.5):
        with pytest.raises(ValidationError):
            CanonicalSubmitParams.model_validate(fields | {"max_provider_requests": value})
    for overrides in ({"max_provider_requests": -1}, {"max_provider_requests": 1, "finite": False}):
        with pytest.raises(AuthorityRefusal, match="invalid_params"):
            admit_finite(fields | overrides)


@pytest.mark.asyncio
async def test_claim_spends_one_permit_without_leaking_into_the_next_claim(monkeypatch):
    from agent.provider_request_ceiling import ProviderRequestCeilingReached
    from gateway.session_finite import provider_request_ceiling_for_turn

    async def execute(_owner, _ref, row):
        ceiling = provider_request_ceiling_for_turn()
        if row["admission_id"] == "capped":
            ceiling.reserve("stream")
            with pytest.raises(ProviderRequestCeilingReached, match="provider_request_ceiling_exceeded"):
                ceiling.reserve("nonstream")
            assert ceiling.issued == 1
        else:
            assert ceiling is None

    monkeypatch.setattr("gateway.session_ingress.execute_admission", execute)
    await execute_finite_admission(None, None, {"admission_id": "capped", "payload": {"finite": True, "max_provider_requests": 1}})
    await execute_finite_admission(None, None, {"admission_id": "uncapped", "payload": {"finite": True}})
    assert provider_request_ceiling_for_turn() is None
