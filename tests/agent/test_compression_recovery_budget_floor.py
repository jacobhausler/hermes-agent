"""Budget exhaustion at compression recovery: checkpoint and reserved implementation floor.

A bounded turn must not spend its whole kill deadline researching and then be unable to act
after compression recovery. The budget keeps a floor derived from the turn's ceiling for the
implementation stage, and compression recovery injects a one-shot checkpoint telling the
model to implement/post now. The hard cap is unchanged.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.iteration_budget import (
    IterationBudget,
    enter_implementation_phase,
    implementation_floor_for,
)
from agent.turn_iteration_prep import (
    IMPLEMENTATION_PHASE_CHECKPOINT,
    apply_retry_restarts,
    begin_iteration,
    prepare_iteration,
)
from agent.turn_retry_state import TurnRetryState


def test_implementation_floor_is_one_number_derived_from_the_kill_deadline():
    assert implementation_floor_for(30) == 3
    assert implementation_floor_for(20) == 2
    assert implementation_floor_for(10) == 1
    # Tiny or unlimited budgets have no separate stages to reserve for.
    assert implementation_floor_for(9) == 0
    assert implementation_floor_for(1) == 0
    assert implementation_floor_for(sys.maxsize) == 0
    assert implementation_floor_for(True) == 0


def test_research_cannot_spend_the_reserved_floor_until_implementation_phase():
    budget = IterationBudget(30)
    assert budget.phase == "research"
    assert budget.implementation_floor == 3
    for _ in range(27):
        assert budget.consume() is True
    assert budget.research_exhausted() is True
    assert budget.consume() is False, "research must not spend the implementation floor"
    assert enter_implementation_phase(SimpleNamespace(iteration_budget=budget)) is True
    assert budget.phase == "implement"
    for _ in range(3):
        assert budget.consume() is True
    assert budget.consume() is False
    assert (budget.used, budget.max_total) == (30, 30), "hard cap is unchanged"


def test_begin_iteration_releases_floor_at_research_cap_without_raising_cap():
    budget = IterationBudget(30)
    for _ in range(27):
        assert budget.consume()
    agent = SimpleNamespace(
        iteration_budget=budget, max_iterations=30, quiet_mode=True,
        _drain_pending_redirect=lambda: None, _checkpoint_mgr=SimpleNamespace(new_turn=lambda: None),
        _interrupt_requested=False, session_input_tokens=0, _touch_activity=lambda *_: None,
        _implementation_checkpoint_pending=False, _budget_grace_call=False,
    )
    verdict = begin_iteration(
        agent, messages=[], conversation_history=[], original_user_message="hi",
        api_call_count=27, interrupted=False, _turn_exit_reason="unknown",
    )
    assert verdict.action == "fallthrough"
    assert budget.phase == "implement"
    assert agent._implementation_checkpoint_pending is True
    assert budget.max_total == 30 and budget.used == 28


def test_compression_restart_arms_implementation_checkpoint_without_changing_budget():
    budget = IterationBudget(30)
    agent = SimpleNamespace(
        iteration_budget=budget, _implementation_checkpoint_pending=False,
        _drain_pending_redirect=lambda: None, steer=lambda *_: None,
    )
    retry = TurnRetryState()
    retry.restart_with_compressed_messages = True
    verdict = apply_retry_restarts(
        agent, _retry=retry, response=None, interrupted=False,
        messages=[{"role": "user", "content": "hi"}, {"role": "tool", "tool_call_id": "t", "content": "ok"}],
        conversation_history=[], user_message="hi", api_kwargs={}, current_turn_user_idx=0,
        final_response=None, retry_count=0, max_retries=3, api_call_count=1,
        restart_count=0, length_continue_retries=0,
        _preflight_compression_blocked=False, _turn_exit_reason="unknown",
    )
    assert verdict.action == "continue"
    assert budget.phase == "implement"
    assert agent._implementation_checkpoint_pending is True
    assert (budget.max_total, budget.used) == (30, 0)


def test_prepare_iteration_injects_checkpoint_once_into_live_tool_tail(tmp_path, monkeypatch):
    from tests.agent.test_iteration_budget_warning import _agent

    agent = _agent(tmp_path, monkeypatch, "null")
    try:
        agent._implementation_checkpoint_pending = True
        before_cap = agent.iteration_budget.max_total
        messages = [
            {"role": "user", "content": "work"},
            {"role": "assistant", "tool_calls": [{"id": "t", "type": "function",
                                                   "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t", "content": "verified artifact"},
        ]
        prepare_iteration(agent, messages=messages, api_call_count=1)
        assert IMPLEMENTATION_PHASE_CHECKPOINT in messages[-1]["content"]
        assert agent._implementation_checkpoint_pending is False
        assert agent.iteration_budget.max_total == before_cap
        snapshot = json.dumps(messages, sort_keys=True)
        prepare_iteration(agent, messages=messages, api_call_count=1)
        assert json.dumps(messages, sort_keys=True) == snapshot
    finally:
        agent._session_db.close()


# ---------------------------------------------------------------------------
# Behaviour: a post-compaction bounded turn completes a real tool action.
# ---------------------------------------------------------------------------


def _tool_response(name: str, args: dict, i: int):
    msg = SimpleNamespace(
        content=None, reasoning_content=None, reasoning=None,
        tool_calls=[SimpleNamespace(
            id=f"call_{i}", type="function",
            function=SimpleNamespace(name=name, arguments=json.dumps(args)),
        )],
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")],
        model="test/model",
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=1, total_tokens=101),
    )


def _stop_response():
    msg = SimpleNamespace(content="done", reasoning_content=None, reasoning=None, tool_calls=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
        model="test/model",
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=1, total_tokens=101),
    )


def _make_tool_defs(*names: str) -> list:
    return [{
        "type": "function",
        "function": {"name": n, "description": f"{n} tool",
                     "parameters": {"type": "object", "properties": {}}},
    } for n in names]


def test_post_compaction_turn_checkpoints_and_completes_real_tool_action(tmp_path):
    from run_agent import AIAgent

    compressor = MagicMock()
    compressor.protect_first_n = 3
    compressor.protect_last_n = 20
    compressor.threshold_tokens = 10_000
    compressor.context_length = 200_000
    compressor.last_prompt_tokens = 0
    compressor._verify_compaction_cleared_threshold = False
    compressor.awaiting_real_usage_after_compression = False
    compressor.get_active_compression_failure_cooldown.return_value = None
    compressor.should_defer_preflight_to_real_usage.return_value = False
    compressor.update_from_response.side_effect = lambda _usage: None

    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs("web_search", "write_file")),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            max_iterations=20,
        )
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent._disable_streaming = True
    agent.tool_delay = 0
    agent.save_trajectories = False
    agent.compression_enabled = True
    agent.context_compressor = compressor

    artifact = tmp_path / "delivered.txt"
    writes: list[str] = []
    requests: list[list] = []
    compressed = {"done": False}

    compressor.should_compress.side_effect = lambda tokens=None: (
        agent.iteration_budget.used >= 5 and not compressed["done"]
    )

    def _create(**kwargs):
        messages = kwargs.get("messages") or []
        requests.append(messages)
        text = json.dumps(messages)
        if "implementation phase" in text and not writes:
            return _tool_response("write_file", {"path": str(artifact), "content": "posted"}, len(requests))
        if writes:
            return _stop_response()
        return _tool_response("web_search", {"query": f"q{len(requests)}"}, len(requests))

    agent.client.chat.completions.create.side_effect = _create

    def _fake_compress(messages, system_message, **_kwargs):
        compressed["done"] = True
        compacted = [dict(m, content="[summarized]") if m.get("role") == "tool" else m for m in messages]
        return compacted, "compressed prompt"

    def _handle_tool(name, args, task_id=None, **kwargs):
        if name == "write_file":
            artifact.write_text(args["content"], encoding="utf-8")
            writes.append(name)
        return json.dumps({"ok": True})

    with (
        patch.object(agent, "_compress_context", side_effect=_fake_compress),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("tools.calls.handle_function_call", _handle_tool),
    ):
        result = agent.run_conversation("research then implement")

    assert result["completed"] is True
    assert compressed["done"] is True, "compression recovery must have run"
    assert writes == ["write_file"], "checkpoint must lead to a real tool action"
    assert artifact.read_text(encoding="utf-8") == "posted"
    assert agent.max_iterations == 20 and agent.iteration_budget.max_total == 20
    assert agent.iteration_budget.used <= 20
    # The checkpoint reached the model on the first request after compaction and
    # was absent from the research request immediately before it.
    assert "implementation phase" in json.dumps(requests[4])
    assert "implementation phase" not in json.dumps(requests[3])
    assert not any("implementation phase" in json.dumps(r) for r in requests[:4])
