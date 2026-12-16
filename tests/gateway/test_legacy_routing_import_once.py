"""A legacy sessions.json import is one-shot: the route it folds in for a key state.db lacks is
written to state.db's own routing table, so the next start loads it from the primary table instead
of re-importing the same key from the mirror on every boot (est-05sao: five consecutive boots each
logged 'imported 563 legacy sessions.json entries missing from state.db routing table' while the
mirror was frozen by gateway.write_sessions_json: false)."""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionEntry, SessionSource, SessionStore


def _source(user_id: str = "user-1") -> SessionSource:
    return SessionSource(
        platform=Platform.LOCAL,
        chat_id="cli",
        chat_name="CLI",
        chat_type="dm",
        user_id=user_id,
    )


def _make_store(tmp_path, monkeypatch, **config_kwargs) -> SessionStore:
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    return SessionStore(
        sessions_dir=tmp_path / "sessions",
        config=GatewayConfig(sessions_dir=tmp_path / "sessions", **config_kwargs),
    )


def _legacy_route(key: str, session_id: str) -> dict:
    now = datetime.now(UTC)
    return SessionEntry(session_key=key, session_id=session_id, created_at=now, updated_at=now).to_dict()


def _boot_and_load(tmp_path, monkeypatch, caplog) -> tuple[SessionStore, list[str]]:
    store = _make_store(tmp_path, monkeypatch, write_sessions_json=False)
    with caplog.at_level(logging.INFO, logger="gateway.session"):
        store._ensure_loaded()
    imported = [r.getMessage() for r in caplog.records if "imported" in r.getMessage()]
    return store, imported


def _durable_keys(store: SessionStore) -> set[str]:
    return set(store._routing_persistence.routing.load_routing_entries(
        routing_scope=store._routing_scope()))


def test_imported_legacy_routes_land_in_state_db_so_the_next_start_does_not_reimport_them(
        tmp_path, monkeypatch, caplog):
    first = _make_store(tmp_path, monkeypatch, write_sessions_json=False)
    first.get_or_create_session(_source("live-owner"))
    first.close_all_db_handles()

    legacy_key = "agent:main:local:dm:legacy-only-in-mirror"
    (tmp_path / "sessions" / "sessions.json").write_text(json.dumps({
        "_README": "legacy mirror",
        legacy_key: _legacy_route(legacy_key, "legacy-sid-1"),
    }))

    boot1, imported1 = _boot_and_load(tmp_path, monkeypatch, caplog)
    assert len(imported1) == 1, imported1
    assert legacy_key in boot1._entries
    assert legacy_key in _durable_keys(boot1), "the legacy import was not written to state.db"
    boot1.close_all_db_handles()

    # The mirror is gone (or rewritten): the next start must find the route in state.db.
    (tmp_path / "sessions" / "sessions.json").unlink()
    caplog.clear()
    boot2, imported2 = _boot_and_load(tmp_path, monkeypatch, caplog)
    assert imported2 == []
    assert legacy_key in boot2._entries
    boot2.close_all_db_handles()
