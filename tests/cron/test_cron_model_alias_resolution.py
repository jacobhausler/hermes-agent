"""Cron model pins resolve seat aliases like sessions and diagnose unresolved pins.

A job pinned with ``--model claude-opus`` used to reach the provider as the literal name
while ordinary sessions resolved the ``model.aliases`` / ``model_aliases:`` entry first.
The scheduler now resolves the winning name through ``resolve_startup_model_route`` (the
startup owner sessions use), and a model-not-found 404 names the unresolved pin plus the
valid configured names.
"""

from unittest.mock import patch

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@pytest.fixture
def alias_home(tmp_path, monkeypatch):
    """Tmp hermes home whose config.yaml declares string-form ``model.aliases``."""
    home = tmp_path / "hermes"
    (home / "cron").mkdir(parents=True)
    (home / "config.yaml").write_text(
        "model:\n"
        "  aliases:\n"
        "    claude-opus: anthropic/claude-opus-5-5\n"
        "    sol: openai-codex/gpt-6-sol\n"
        "    local:\n"
        "      model: qwen3-coder\n"
        "      provider: custom\n"
        "      base_url: http://127.0.0.1:11434/v1\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_MODEL", raising=False)
    monkeypatch.delenv("HERMES_INFERENCE_PROVIDER", raising=False)
    token = set_hermes_home_override(str(home))
    try:
        yield home
    finally:
        reset_hermes_home_override(token)


def _load(job_extra=None):
    import cron.scheduler as sched
    job = {"id": "j", "name": "j", "prompt": "x"}
    job.update(job_extra or {})
    return sched._load_cron_job_config(job, "j", "j")


def test_alias_pin_resolves_to_target_model_and_provider(alias_home):
    """``--model claude-opus`` routes like a session default: target model + alias provider."""
    jc = _load({"model": "claude-opus"})
    assert jc.model == "claude-opus-5-5"
    assert jc.alias_provider == "anthropic"


def test_dict_alias_pin_carries_endpoint(alias_home):
    jc = _load({"model": "local"})
    assert jc.model == "qwen3-coder"
    assert jc.alias_provider == "custom"
    assert jc.alias_base_url == "http://127.0.0.1:11434/v1"


def test_explicit_job_provider_pin_wins_over_alias_provider(alias_home):
    """The model still resolves, but an explicit per-job provider keeps its route."""
    jc = _load({"model": "claude-opus", "provider": "openrouter"})
    assert jc.model == "claude-opus-5-5"
    assert jc.alias_provider == ""


def test_unaliased_pin_passes_through_untouched(alias_home):
    """A concrete (non-alias) model name is handed on verbatim with no provider injected."""
    jc = _load({"model": "openai/gpt-5.2"})
    assert jc.model == "openai/gpt-5.2"
    assert jc.alias_provider == ""


def test_config_default_model_resolves_aliases_too(alias_home):
    """The unpinned path (config ``model.default``) goes through the same resolution."""
    (alias_home / "config.yaml").write_text(
        "model:\n"
        "  default: claude-opus\n"
        "  aliases:\n"
        "    claude-opus: anthropic/claude-opus-5-5\n"
    )
    jc = _load()
    assert jc.model == "claude-opus-5-5"
    assert jc.alias_provider == "anthropic"


def test_resolve_job_runtime_uses_alias_provider_and_endpoint(alias_home):
    """Provider precedence: per-job > cron.model_provider > alias label > persisted config."""
    import cron.scheduler as sched
    jc = sched._CronJobConfig(
        cfg={}, model="qwen3-coder", model_cfg={}, cron_default_provider="",
        alias_provider="custom", alias_base_url="http://127.0.0.1:11434/v1",
        alias_api_key="alias-key",
    )
    captured = {}

    def fake_resolve(**kw):
        captured.update(kw)
        return {"provider": "custom"}

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=fake_resolve):
        _runtime, model = sched._resolve_job_runtime({"id": "j", "prompt": "x"}, "j", jc)
    assert model == "qwen3-coder"
    assert captured["requested"] == "custom"
    assert captured["target_model"] == "qwen3-coder"
    assert captured["explicit_base_url"] == "http://127.0.0.1:11434/v1"
    assert captured["explicit_api_key"] == "alias-key"


def test_resolve_job_runtime_fleet_provider_beats_alias_label(alias_home):
    import cron.scheduler as sched
    jc = sched._CronJobConfig(
        cfg={}, model="claude-opus-5-5", model_cfg={},
        cron_default_provider="openrouter", alias_provider="anthropic",
    )
    captured = {}

    def fake_resolve(**kw):
        captured.update(kw)
        return {"provider": "openrouter"}

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=fake_resolve):
        sched._resolve_job_runtime({"id": "j", "prompt": "x"}, "j", jc)
    assert captured["requested"] == "openrouter"


def test_404_notice_names_unresolved_pin_and_valid_names(alias_home, monkeypatch):
    """A pinned model 404 explains the unresolved pin and lists configured valid names."""
    import cron.scheduler as sched

    monkeypatch.setattr(sched, "load_config", lambda: {
        "model": {
            "aliases": {"claude-opus": "anthropic/claude-opus-5-5"},
            "default": "claude-opus",
        },
    })
    monkeypatch.setattr(sched, "get_fallback_chain", lambda cfg: [])
    job = {"name": "Morning brief", "id": "ab12cd34", "model": "claude-opus-typo"}
    msg = sched._summarize_cron_failure_for_delivery(job, "Error code: 404 - model: claude-opus-typo")

    assert "unresolved cron model pin 'claude-opus-typo'" in msg
    assert "valid names:" in msg
    assert "claude-opus" in msg and "claude-opus-5-5" in msg
    assert "literal model id" in msg
    assert "`hermes cron edit ab12cd34 --model <name>`" in msg


def test_404_notice_for_unpinned_job_keeps_plain_action(monkeypatch):
    import cron.scheduler as sched

    monkeypatch.setattr(sched, "load_config", dict)
    monkeypatch.setattr(sched, "get_fallback_chain", lambda cfg: [])
    msg = sched._summarize_cron_failure_for_delivery(
        {"name": "Morning brief", "id": "ab12cd34"}, "Error code: 404 - model nope")
    assert "Pick another model with `hermes cron edit ab12cd34 --model <name>`" in msg
    assert "unresolved cron model pin" not in msg.lower()
