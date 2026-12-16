"""Chat/guild final-answer hygiene: internal verifier footers and leading progress prefaces are
omitted at the gateway delivery boundary while the substantive answer and legitimate first lines
survive. CLI/local raw diagnostics keep the footer.

The agent appends the path-bearing ``File-mutation verifier`` advisory in
``agent/turn_finalizer.py``; this suite pins the gateway's ordinary send and stream final/edit
seams so neither the internal paths nor a progress-only preface reaches a chat post.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.response_filters import (
    strip_chat_final_artifacts,
    strip_file_mutation_verifier_footer,
    strip_leading_progress_preface,
)
from gateway.run import _sanitize_gateway_final_response
from gateway.run_turn import GatewayTurnMixin
from gateway.session import Platform, SessionSource
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
from tests.waiting import async_wait_until

PREFACE = "Let me check the logs."
ANSWER = "The disk is 81% full; the service is still serving traffic."
INTERNAL_PATH = "/srv/private/haus/notes.md"
FOOTER = (
    "\n\n⚠️ File-mutation verifier: 1 file edit(s) FAILED this turn despite any wording above "
    "that may suggest otherwise. Run `git status` or `read_file` to confirm what actually "
    f"landed.\n  • `{INTERNAL_PATH}` — [patch] Could not find old_string"
)


def test_file_mutation_footer_is_omitted_with_the_answer_preserved():
    raw = ANSWER + FOOTER
    cleaned = strip_file_mutation_verifier_footer(raw)
    assert cleaned == ANSWER
    assert INTERNAL_PATH not in cleaned
    assert "File-mutation verifier" not in cleaned


def test_footer_quoted_mid_answer_is_not_mistaken_for_the_trailing_advisory():
    raw = "The ⚠️ File-mutation verifier: header is documented below.\n\nBody text."
    assert strip_file_mutation_verifier_footer(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        "Let me check the logs.\n\n" + ANSWER,
        "I'll look into that.\n\n" + ANSWER,
        "On it!\n\n" + ANSWER,
        "**Let me check.**\n\n" + ANSWER,
        "Okay, let me check the logs first.\n\n" + ANSWER,
        "Let me check the logs and get back to you.\n\n" + ANSWER,
        "Let me check what happened.\n\n" + ANSWER,
        "Working on it…\n\n" + ANSWER,
        "I'll run that code now.\n\n" + ANSWER,
        "Let me search the web for that.\n\n" + ANSWER,
        "Let me run tests.\n\n" + ANSWER,
        "Let me do a quick check.\n\n" + ANSWER,
    ],
)
def test_leading_progress_preface_is_stripped(raw):
    assert strip_leading_progress_preface(raw) == ANSWER


@pytest.mark.parametrize(
    "raw",
    [
        "I'll be there at 5.\n\nBring the keys.",
        "Let me know if you need anything else.\n\nThanks.",
        "Checking the results: 42 failures.\n\nDetails below.",
        "Sure — here is the answer.\n\nMore detail.",
        "Let me check the logs. The answer is 42.",
        "Let me check the logs.",
    ],
)
def test_legitimate_first_lines_are_untouched(raw):
    assert strip_leading_progress_preface(raw) == raw


def test_chat_artifact_cleanup_combines_preface_and_footer():
    raw = PREFACE + "\n\n" + ANSWER + FOOTER
    assert strip_chat_final_artifacts(raw) == ANSWER


def test_programmatic_and_local_surfaces_keep_raw_diagnostics():
    raw = PREFACE + "\n\n" + ANSWER + FOOTER
    assert _sanitize_gateway_final_response("local", raw) == raw
    assert _sanitize_gateway_final_response("api_server", raw) == raw


class _Runner(GatewayTurnMixin):
    """Minimal turn-persistence harness for the production final-answer shaping seam."""

    async def _noop(self, *_a, **_k):
        return None

    async def _clear_restart_failure_count(self, *_a, **_k):
        return None

    def __init__(self):
        self.async_session_store = SimpleNamespace(clear_resume_pending=self._noop)

    def _silence_allowed_for_source(self, source, display_kind, reply_expected, agent_result):
        from gateway.response_filters import silence_allowed
        return silence_allowed(display_kind, reply_expected)

    async def shape(self, agent_result, source):
        return await self._hmwa_shape_agent_response(
            agent_result, source, history=[], session_entry=SimpleNamespace(session_id="s"),
            session_key=None, _quick_key=None, run_generation=0, _run_start_session_id="s",
            _platform_name="discord", _msg_start_time=0.0,
        )


def _discord_guild_source():
    return SessionSource(platform=Platform.DISCORD, chat_id="guild-channel", chat_type="group", user_id="u1")


@pytest.mark.asyncio
async def test_ordinary_discord_guild_send_omits_footer_and_preface():
    raw = PREFACE + "\n\n" + ANSWER + FOOTER
    response, silent, _messages = await _Runner().shape(
        {"final_response": raw, "api_calls": 1, "messages": []}, _discord_guild_source(),
    )
    assert silent is False
    assert response == ANSWER
    assert INTERNAL_PATH not in response
    assert "File-mutation verifier" not in response
    assert PREFACE not in response


def _stream_adapter():
    A = type("GuildStreamAdapter", (BasePlatformAdapter,), {"MAX_MESSAGE_LENGTH": 4096})
    A.__abstractmethods__ = frozenset()
    adapter = A.__new__(A)
    adapter._typing_paused = set()
    adapter._fatal_error_message = None
    adapter.send_calls = []
    adapter.edit_calls = []

    async def _send(chat_id, content, reply_to=None, metadata=None, **kw):
        adapter.send_calls.append(content)
        return SendResult(success=True, message_id=f"m{len(adapter.send_calls)}")

    async def _edit(chat_id, message_id, content, **kw):
        adapter.edit_calls.append(content)
        return SendResult(success=True, message_id=message_id)

    adapter.send = _send
    adapter.edit_message = _edit
    return adapter


@pytest.mark.asyncio
async def test_stream_final_edit_omits_footer_and_preface():
    adapter = _stream_adapter()
    consumer = GatewayStreamConsumer(
        adapter, "guild-channel",
        StreamConsumerConfig(transport="edit", chat_type="group", edit_interval=0.01,
                             buffer_threshold=1, cursor=""),
    )
    task = asyncio.create_task(consumer.run())
    consumer.on_delta(PREFACE + "\n\n" + ANSWER)
    await async_wait_until(lambda: bool(adapter.send_calls), what="stream preview sent")
    consumer.finish(PREFACE + "\n\n" + ANSWER + " Additional detail." + FOOTER)
    await task

    payloads = adapter.send_calls + adapter.edit_calls
    assert any("Additional detail." in payload for payload in payloads)
    assert all(PREFACE not in payload for payload in payloads)
    assert all(INTERNAL_PATH not in payload for payload in payloads)
    assert all("File-mutation verifier" not in payload for payload in payloads)
    assert all(ANSWER in payload for payload in payloads)
