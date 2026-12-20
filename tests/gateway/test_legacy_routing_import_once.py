"""A legacy sessions.json import is one-shot: the route it folds in for a key state.db lacks is
written to state.db's own routing table, so the next start loads it from the primary table instead
of re-importing the same key from the mirror on every boot (est-05sao: consecutive boots each logged
'imported 564 legacy sessions.json entries missing from state.db routing table' while the mirror was
frozen by gateway.write_sessions_json: false)."""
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


def _legacy_route(key: str, session_id: str) -> dict:
    now = datetime.now(UTC)
    return SessionEntry(session_key=key, session_id=session_id, created_at=now, updated_at=now).to_dict()


def _boot(tmp_path, caplog) -> tuple[SessionStore, list[str]]:
    store = SessionStore(tmp_path / "sessions", GatewayConfig(write_sessions_json=False))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="gateway.session"):
        store._ensure_loaded()
    imported = [r.getMessage() for r in caplog.records
                if "legacy sessions.json" in r.getMessage() and "imported" in r.getMessage()]
    return store, imported


def _durable_keys(store: SessionStore) -> set[str]:
    return set(store._routing_persistence.routing.load_routing_entries(
        routing_scope=store._routing_scope()))


def test_imported_legacy_routes_land_in_state_db_so_the_next_start_does_not_reimport_them(
        tmp_path, caplog):
    from persistence_assembly import open_persistence, profile_scope

    with open_persistence(profile_scope()):
        first = SessionStore(tmp_path / "sessions", GatewayConfig(write_sessions_json=False))
        first.get_or_create_session(_source("live-owner"))
        first.close_all_db_handles()

        legacy_key = "agent:main:local:dm:legacy-only-in-mirror"
        (tmp_path / "sessions" / "sessions.json").write_text(json.dumps({
            "_README": "legacy mirror",
            legacy_key: _legacy_route(legacy_key, "legacy-sid-1"),
        }), encoding="utf-8")

        boot1, imported1 = _boot(tmp_path, caplog)
        assert len(imported1) == 1, imported1
        assert legacy_key in boot1._entries
        assert legacy_key in _durable_keys(boot1), "the legacy import was not written to state.db"
        boot1.close_all_db_handles()

        # The mirror is gone (or rewritten): the next start must find the route in state.db.
        (tmp_path / "sessions" / "sessions.json").unlink()
        boot2, imported2 = _boot(tmp_path, caplog)
        assert imported2 == []
        assert legacy_key in boot2._entries
        boot2.close_all_db_handles()


def test_imported_routes_are_written_when_a_same_boot_full_save_does_not_reach_state_db(
        tmp_path, caplog, monkeypatch):
    """A cold load that also prunes a stale route takes the whole-index-save branch. That save is not
    guaranteed to reach state.db (fenced or failed write); the imported keys must still be persisted,
    or the next start re-imports them from the mirror again (est-05sao live boot 06:54Z imported 937
    keys and wrote none)."""
    from persistence_assembly import open_persistence, profile_scope

    with open_persistence(profile_scope()) as db:
        first = SessionStore(tmp_path / "sessions", GatewayConfig(write_sessions_json=False))
        first.get_or_create_session(_source("live-owner"))
        ended = first.get_or_create_session(_source("ended-owner"))
        first.close_all_db_handles()
        db.sessions.end(ended.session_id, "session_reset")

        legacy_key = "agent:main:local:dm:legacy-only-in-mirror"
        (tmp_path / "sessions" / "sessions.json").write_text(json.dumps({
            "_README": "legacy mirror",
            legacy_key: _legacy_route(legacy_key, "legacy-sid-1"),
        }), encoding="utf-8")

        # The full-index save this boot takes does not land in state.db.
        monkeypatch.setattr(SessionStore, "_persist_routing_data", lambda self, data, generation: False)

        boot, _imported = _boot(tmp_path, caplog)
        assert ended.session_key not in boot._entries, "the ended route should have been pruned"
        assert legacy_key in boot._entries
        assert legacy_key in _durable_keys(boot), "the legacy import was not written to state.db"
        boot.close_all_db_handles()
