"""Bounded target_busy retry/discard for the bot-mode DM background runner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import bot_mode_dm
from tools.bot_relay import TurnBusyError


def _busy(profile: str = "researcher") -> TurnBusyError:
    return TurnBusyError(profile, 1.0)


def test_busy_backoff_is_exponential_and_capped(monkeypatch):
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_BASE_SECONDS", 1.0)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_MAX_SECONDS", 4.0)
    assert [bot_mode_dm._busy_backoff_seconds(n) for n in range(1, 6)] == [1.0, 2.0, 4.0, 4.0, 4.0]


def test_run_delivery_retries_target_busy_then_succeeds(tmp_path, monkeypatch, capsys):
    dm_file = tmp_path / "dm.txt"
    dm_file.write_text("hello", encoding="utf-8")
    sleeps: list[float] = []
    monkeypatch.setattr(bot_mode_dm.time, "sleep", sleeps.append)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_ATTEMPTS", 4)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_BASE_SECONDS", 1.0)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_MAX_SECONDS", 8.0)

    calls = {"admit": 0, "wait": 0}

    def admit(home, path, author):
        calls["admit"] += 1
        if calls["admit"] < 3:
            raise _busy()
        return {"profile_home": str(tmp_path), "delivery_id": "a" * 32, "status": "queued"}

    def wait(home, delivery_id, **_kwargs):
        calls["wait"] += 1
        assert delivery_id == "a" * 32
        return 0

    monkeypatch.setattr(bot_mode_dm, "_admit_live_dm", admit)
    monkeypatch.setattr(bot_mode_dm, "_wait_live_dm", wait)

    rc = bot_mode_dm._run_delivery(
        ["hermes", "-p", "researcher"], str(dm_file), stdin_file=False, profile_home=tmp_path
    )

    assert rc == 0
    assert calls == {"admit": 3, "wait": 1}
    assert sleeps == [1.0, 2.0]
    assert capsys.readouterr().out == ""
    assert dm_file.exists()


@pytest.mark.parametrize("invoke", ["run_delivery", "delivery_main"])
def test_target_busy_exhaustion_discards_and_prints_final_notice(tmp_path, monkeypatch, capsys, invoke):
    dm_file = tmp_path / "dm.txt"
    dm_file.write_text("secret plaintext", encoding="utf-8")
    intent = Path(bot_mode_dm._live_intent_file(dm_file))
    intent.write_text("{}", encoding="utf-8")
    sleeps: list[float] = []
    monkeypatch.setattr(bot_mode_dm.time, "sleep", sleeps.append)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_BASE_SECONDS", 1.0)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_MAX_SECONDS", 2.0)

    attempts = {"n": 0}

    def always_busy(*args, **kwargs):
        attempts["n"] += 1
        raise _busy()

    if invoke == "run_delivery":
        monkeypatch.setattr(bot_mode_dm, "_admit_live_dm", always_busy)
        rc = bot_mode_dm._run_delivery(
            ["hermes", "-p", "researcher"], str(dm_file), stdin_file=False, profile_home=tmp_path
        )
    else:
        # The delivery entrypoint must retry even when the attempt raises through _run_delivery.
        monkeypatch.setattr(bot_mode_dm, "_run_delivery", always_busy)
        rc = bot_mode_dm._delivery_main(
            ["--run-delivery", "query-file", str(dm_file), "hermes", "-p", "researcher"]
        )

    assert rc == 1
    assert attempts["n"] == 3
    assert sleeps == [1.0, 2.0]
    notice = json.loads(capsys.readouterr().out)
    assert notice["reason"] == "target_busy"
    assert notice["status"] == "failed"
    assert notice["attempts"] == 3
    assert notice["discarded"] is True
    assert "NOT delivered" in notice["error"]
    assert "discard" in notice["error"].lower()
    assert notice["delivery_id"] == bot_mode_dm._dm_delivery_id(dm_file)
    assert not dm_file.exists()
    assert not intent.exists()


def test_delivery_main_retries_busy_then_returns_success(tmp_path, monkeypatch, capsys):
    dm_file = tmp_path / "dm.txt"
    dm_file.write_text("hello", encoding="utf-8")
    sleeps: list[float] = []
    monkeypatch.setattr(bot_mode_dm.time, "sleep", sleeps.append)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_ATTEMPTS", 2)
    monkeypatch.setattr(bot_mode_dm, "_BUSY_RETRY_BASE_SECONDS", 0.5)
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _busy()
        return 0

    monkeypatch.setattr(bot_mode_dm, "_run_delivery", flaky)

    rc = bot_mode_dm._delivery_main(
        ["--run-delivery", "query-file", str(dm_file), "hermes", "-p", "researcher"]
    )

    assert rc == 0
    assert calls["n"] == 2
    assert sleeps == [0.5]
    assert capsys.readouterr().out == ""
    assert dm_file.exists()


def test_non_busy_failure_is_not_retried(tmp_path, monkeypatch, capsys):
    dm_file = tmp_path / "dm.txt"
    dm_file.write_text("hello", encoding="utf-8")
    sleeps: list[float] = []
    monkeypatch.setattr(bot_mode_dm.time, "sleep", sleeps.append)
    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        raise RuntimeError("something already classified as unknown")

    monkeypatch.setattr(bot_mode_dm, "_run_delivery", boom)

    rc = bot_mode_dm._delivery_main(
        ["--run-delivery", "query-file", str(dm_file), "hermes", "-p", "researcher"]
    )

    assert rc == 1
    assert calls["n"] == 1
    assert sleeps == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["reason"] == "unknown"
    assert dm_file.exists()


def test_sync_target_busy_is_handed_to_background_retry_runner(tmp_path, monkeypatch):
    """A busy refusal before admission queues the same payload for the retrying runner."""
    import tools.terminal_tool as terminal_tool_module

    monkeypatch.setattr(bot_mode_dm, "_dm_dir", lambda: tmp_path)
    monkeypatch.setattr(bot_mode_dm, "_admit_live_dm", lambda *a, **k: (_ for _ in ()).throw(_busy()))
    spawned = []

    def fake_terminal_tool(command, **kwargs):
        spawned.append(command)
        return json.dumps({"output": "Background process started", "session_id": "proc_busy1"})

    monkeypatch.setattr(terminal_tool_module, "terminal_tool", fake_terminal_tool)

    result = json.loads(bot_mode_dm._start_delivery(
        ["hermes", "-p", "researcher"], "hello", "@researcher", stdin_file=False,
        task_id=None, agent=None, profile_home=tmp_path, wake="notify",
    ))

    assert result["status"] == "queued"
    assert result["process_id"] == "proc_busy1"
    assert len(spawned) == 1 and "--run-delivery" in spawned[0]
    assert list(tmp_path.glob("dm-*.txt")), "the background runner owns the retry payload"
