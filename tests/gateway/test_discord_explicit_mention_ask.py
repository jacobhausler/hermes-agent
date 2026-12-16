"""A bot's new explicitly mentioned ask is a new ask, not answer-to-answer (#151224).

The bot loop guard's reply rule drops a bot message that answers this bot's delivered reply. An
explicit inline ``<@thisbot>`` mention is a deliberate new address: it must still enqueue, while a
plain unmentioned follow-up behind the reply stays refused.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.bot_loop_guard import BotLoopGuard, BotLoopGuardSettings
from gateway.config import PlatformConfig
from gateway.platforms.base import MessageEvent
from gateway.session import Platform, SessionSource
import plugins.platforms.discord.adapter as discord_platform
from plugins.platforms.discord.adapter import DiscordAdapter


class _FakeThread:
    def __init__(self, thread_id: int, parent):
        self.id = thread_id
        self.name = "reflections"
        self.parent = parent
        self.parent_id = parent.id
        self.guild = parent.guild
        self.topic = None

    def history(self, *, limit, before, after=None, oldest_first=None):
        async def _empty():
            return
            yield
        return _empty()


@pytest.mark.asyncio
async def test_discord_event_keeps_raw_mention_fact_after_stripping(monkeypatch):
    monkeypatch.setenv("DISCORD_REQUIRE_MENTION", "true")
    monkeypatch.setenv("DISCORD_ALLOW_BOTS", "mentions")
    monkeypatch.setenv("DISCORD_AUTO_THREAD", "false")
    monkeypatch.setenv("DISCORD_HISTORY_BACKFILL", "false")
    monkeypatch.setattr(discord_platform.discord, "Thread", _FakeThread, raising=False)
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="x"))
    bot = SimpleNamespace(id=999, bot=True)
    adapter._client = SimpleNamespace(user=bot)
    adapter._text_batch_delay_seconds = 0
    adapter.handle_message = AsyncMock()
    parent = SimpleNamespace(id=500, name="reflections", guild=SimpleNamespace(name="guild", id=1), topic=None)
    thread = _FakeThread(1001, parent)
    author = SimpleNamespace(id=42, display_name="austin", name="austin", bot=True)
    message = SimpleNamespace(
        id=2001, content="<@999> new ask", mentions=[bot], attachments=[], reference=None,
        created_at=discord_platform.dt.datetime.now(discord_platform.dt.UTC),
        channel=thread, author=author, type=discord_platform.discord.MessageType.default,
    )
    assert await adapter._dispatch_discord_message(message) is True
    event = adapter.handle_message.await_args.args[0]
    assert getattr(event, "inline_mention", False) is True
    assert event.text == "new ask"


def _clock():
    state = {"t": 1_000.0}
    return SimpleNamespace(now=lambda: state["t"], advance=lambda s: state.__setitem__("t", state["t"] + s))


@pytest.mark.asyncio
async def test_new_explicitly_mentioned_bot_ask_enqueues_after_delivered_reply(monkeypatch):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._scale_to_zero_note_real_inbound = lambda: None

    async def _passthrough(event, source):
        return event
    runner._hm_pre_gateway_dispatch_hook = _passthrough
    runner._is_user_authorized_for_source = lambda source, **kw: True
    runner._bot_loop_guard = BotLoopGuard(
        settings=lambda: BotLoopGuardSettings(max_events=1000, window_seconds=600, cooldown_seconds=600),
        clock=_clock().now,
    )
    runner._adapter_profile_for_source = lambda source: ""

    def _event(text, inline_mention):
        source = SessionSource(
            platform=Platform.DISCORD, chat_id="1559189254045962342", chat_type="thread",
            thread_id="1559189254045962342", user_id="42", is_bot=True,
        )
        event = MessageEvent(text=text, message_id=text, source=source)
        event.inline_mention = inline_mention
        return event

    first = _event("first ask", True)
    assert await runner._hm_admit_event(first) is not None
    runner._note_bot_reply(first.source)  # our reply to this bot was delivered
    # A new explicit mention from the same bot is a new ask, not an answer to our answer.
    assert await runner._hm_admit_event(_event("second ask", True)) is not None
    # An unmentioned follow-up behind the delivered reply is still dropped.
    assert await runner._hm_admit_event(_event("unaddressed answer", False)) is None
