"""The durable FTS off-switch (``sessions.fts_enabled: false``): a writer open drops both FTS
families and their sync triggers, later opens never recreate them, canonical message appends still
land (no dangling-trigger INSERT block), search answers by the LIKE fallback, and turning the
switch back on rebuilds the index from canonical rows."""

import sqlite3

from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema import retry_deferred_fts_recovery
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.search import search_messages
from persistence.sqlite.conversation._store.sessions import create_session


def _fts_objects(db_path):
    """Every schema object whose name matches the acceptance shape ``messages_fts%``."""
    conn = sqlite3.connect(str(db_path))
    try:
        return [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'messages_fts%'").fetchall()]
    finally:
        conn.close()


def _set_fts_enabled(value: bool) -> None:
    """Write ``sessions.fts_enabled`` into the isolated test home's config.yaml."""
    (get_hermes_home() / "config.yaml").write_text(
        f"sessions:\n  fts_enabled: {'true' if value else 'false'}\n", encoding="utf-8")


def test_off_switch_at_open_creates_no_fts_objects_and_search_uses_like(tmp_path):
    """A seat that never had FTS (fresh store) with the switch false gets no FTS objects at all."""
    _set_fts_enabled(False)
    db = StoreHolder(db_path=tmp_path / "test_state.db")
    try:
        create_session(db, session_id="s1", source="cli")
        append_message(db, "s1", role="user", content="off switch needle")
        assert _fts_objects(db.db_path) == []
        assert db._fts_enabled is False
        hits = search_messages(db, "needle")
        assert [(h["session_id"], h["id"]) for h in hits] == [("s1", hits[0]["id"])]
    finally:
        db.close()


def test_off_switch_drops_an_existing_index_at_the_next_writer_open(tmp_path):
    """The acceptance shape: an index built while the switch was on is gone after ONE writer open
    with the switch set, and the gateway can still append messages afterwards."""
    db_path = tmp_path / "seat_state.db"
    with_index = StoreHolder(db_path=db_path)
    try:
        create_session(with_index, session_id="s1", source="cli")
        append_message(with_index, "s1", role="user", content="indexed before the switch")
        assert _fts_objects(db_path)  # base + trigram families exist while the switch is on
        assert search_messages(with_index, "indexed")
    finally:
        with_index.close()

    _set_fts_enabled(False)
    off = StoreHolder(db_path=db_path)
    try:
        assert _fts_objects(db_path) == []
        # No dangling sync trigger blocks canonical writes.
        append_message(off, "s1", role="user", content="appended while off")
        rows = off._read_all(
            "SELECT content FROM messages WHERE session_id = 's1' ORDER BY id")
        assert [r["content"] for r in rows] == ["indexed before the switch", "appended while off"]
        # Search degrades to the LIKE fallback and still finds rows from both sides.
        hits = search_messages(off, "appended")
        assert len(hits) == 1 and hits[0]["session_id"] == "s1"
        assert len(search_messages(off, "indexed")) == 1
    finally:
        off.close()


def test_off_switch_read_only_search_uses_like_fallback(tmp_path):
    """A read-only search handle must answer from canonical rows after the off-switch drops FTS."""
    db_path = tmp_path / "seat_state.db"
    with_index = StoreHolder(db_path=db_path)
    try:
        create_session(with_index, session_id="s1", source="cli")
        append_message(with_index, "s1", role="user", content="read only needle")
    finally:
        with_index.close()

    _set_fts_enabled(False)
    off = StoreHolder(db_path=db_path)
    try:
        assert _fts_objects(db_path) == []
        assert len(search_messages(off, "needle")) == 1
    finally:
        off.close()

    reader = StoreHolder(db_path=db_path, read_only=True)
    try:
        assert reader._fts_enabled is False
        assert reader._fts_stale is True
        hits = search_messages(reader, "needle")
        assert len(hits) == 1 and hits[0]["session_id"] == "s1"
    finally:
        reader.close()


def test_off_switch_holds_across_reopens_and_retry_never_rebuilds(tmp_path):
    """A reopened writer stays off, and the housekeeping retry hook does not resurrect the index."""
    db_path = tmp_path / "seat_state.db"
    _set_fts_enabled(False)
    for i in range(2):
        holder = StoreHolder(db_path=db_path)
        try:
            if i == 0:
                create_session(holder, session_id="s1", source="cli")
            append_message(holder, "s1", role="user", content=f"turn {i} needle")
            assert retry_deferred_fts_recovery(holder) is False
            assert _fts_objects(db_path) == []
        finally:
            holder.close()


def test_reenabling_the_switch_rebuilds_from_canonical_messages(tmp_path):
    """Turning the switch back on rebuilds both families from canonical rows; nothing was lost."""
    db_path = tmp_path / "seat_state.db"
    _set_fts_enabled(False)
    off = StoreHolder(db_path=db_path)
    try:
        create_session(off, session_id="s1", source="cli")
        append_message(off, "s1", role="user", content="survives the switch")
        assert _fts_objects(db_path) == []
    finally:
        off.close()

    _set_fts_enabled(True)
    on = StoreHolder(db_path=db_path)
    try:
        names = set(_fts_objects(db_path))
        assert {"messages_fts", "messages_fts_trigram"} <= names
        assert on._fts_enabled is True
        assert len(search_messages(on, "survives")) == 1
    finally:
        on.close()


def test_open_handle_searches_by_like_after_another_open_drops_the_index(tmp_path):
    """A gateway that opened the store before the switch keeps it open while a CLI open drops the index: its
    appends still land and its searches answer from canonical rows, not empty."""
    db_path = tmp_path / "seat_state.db"
    held = StoreHolder(db_path=db_path)
    try:
        create_session(held, session_id="s1", source="cli")
        append_message(held, "s1", role="user", content="needle before the drop")
        _set_fts_enabled(False)
        StoreHolder(db_path=db_path).close()
        assert _fts_objects(db_path) == []
        append_message(held, "s1", role="user", content="needle after the drop")
        assert len(search_messages(held, "needle")) == 2
    finally:
        held.close()


def test_each_store_follows_its_own_profiles_switch_whichever_home_is_active():
    """One gateway holds every served profile's store and its housekeeping tick runs in the launch home: the config
    beside each store decides, at open and on the deferred-rebuild retry."""
    root = get_hermes_home()
    alpha = root / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    (root / "config.yaml").write_text("sessions:\n  fts_enabled: true\n", encoding="utf-8")
    (alpha / "config.yaml").write_text("sessions:\n  fts_enabled: false\n", encoding="utf-8")
    for active in (root, alpha):
        token = set_hermes_home_override(str(active))
        try:
            with StoreHolder(db_path=alpha / "state.db") as off, StoreHolder(db_path=root / "state.db") as on:
                assert off._fts_enabled is False
                assert retry_deferred_fts_recovery(off) is False
                assert _fts_objects(alpha / "state.db") == []
                assert on._fts_enabled is True
                assert "messages_fts" in _fts_objects(root / "state.db")
        finally:
            reset_hermes_home_override(token)
