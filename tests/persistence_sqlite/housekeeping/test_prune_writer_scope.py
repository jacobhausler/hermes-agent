"""Prune scans unchanged transcripts off-writer and records current archive references."""

from __future__ import annotations

import time

from persistence.housekeeping.maintenance import PruneCriteria
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence import SessionId
from persistence.sqlite._holder import StoreHolder
import session_rules.media

from persistence.sqlite.conversation._store.sessions import end_session

import pytest


@pytest.fixture
def media_root(tmp_path):
    return str(tmp_path / "media")


PREFIX = "gateway.spillover.retired.v1."


def _candidates(store):
    return sorted(value for key, value in store.admissions.retired_candidates("spillover"))


def _seed(store, sid, *contents, ended=True, old=True):
    store.sessions.create(NewSession(session_id=SessionId(sid), source="cli"))
    for content in contents:
        store.messages.append(SessionId(sid), NewMessage(role="user", content=content))
    if ended:
        end_session(store.holder(), sid, end_reason="done")
    if old:
        store.holder()._write_sql("UPDATE sessions SET started_at = ? WHERE id = ?",
                                  (time.time() - 100 * 86400, sid))


def _writer_probe(monkeypatch):
    """``(in_writer, parses)``: the flag is True only while a write transaction callback runs, and
    every ``retirement_candidates_in_text`` call records the flag value it saw."""
    state = {"in_writer": False}
    real = StoreHolder._execute_write

    def spy(self, fn, *args, **kwargs):
        inner = fn
        def wrapped(conn):
            state["in_writer"] = True
            try:
                return inner(conn)
            finally:
                state["in_writer"] = False
        return real(self, wrapped, *args, **kwargs)

    monkeypatch.setattr(StoreHolder, "_execute_write", spy)
    parses: list[bool] = []
    real_rc = session_rules.media.retirement_candidates_in_text

    def probe(*texts):
        parses.append(state["in_writer"])
        return real_rc(*texts)

    monkeypatch.setattr(session_rules.media, "retirement_candidates_in_text", probe)
    return parses


def test_prune_parses_message_bodies_before_taking_the_writer(backend, scope_a, media_root, monkeypatch):
    store = backend.open(scope_a)
    _seed(store, "pw-old-1", "saved to cache/spillover/pw-1.txt")
    _seed(store, "pw-old-2", "see cache/pruned/pw-2.json", "noise spillover only")
    _seed(store, "pw-open", "cache/spillover/pw-open.txt", ended=False)
    parses = _writer_probe(monkeypatch)
    criteria = PruneCriteria(last_active_before=(time.time() + 300))
    assert store.maintenance.prune_sessions(criteria=criteria, media_root=media_root).count == 2
    # The bodies of rows selected for deletion were parsed without holding the writer. A
    # single True here is the incident regression (body scan back inside BEGIN IMMEDIATE).
    assert parses and not any(parses)
    # CONTRACT: retirement receipts unchanged — spillover archives by basename, prune originals by
    # their ``cache/pruned/`` reference, only for the pruned sessions; the open session names nothing.
    assert _candidates(store) == ["cache/pruned/pw-2.json", "pw-1.txt"]


def test_append_after_the_scan_is_rescanned_under_the_writer(backend, scope_a, media_root):
    from persistence.sqlite.conversation._store.media import scan_spillover_candidates
    from persistence.sqlite.conversation._store.retirement import retire_prunable
    store = backend.open(scope_a)
    _seed(store, "fc-1", "cache/spillover/fc-1.txt", ended=False)
    _seed(store, "fc-2", "cache/spillover/fc-2.txt", ended=False)
    scan = scan_spillover_candidates(store.holder(), ["fc-1", "fc-2"])
    assert scan is not None
    # A flush lands AFTER the snapshot: its row would leak if the stale scan were trusted blindly.
    store.messages.append(SessionId("fc-1"), NewMessage(role="user", content="cache/spillover/late.txt"))
    quiet = store.holder()._execute_write(
        lambda conn: retire_prunable(conn, ["fc-1", "fc-2"], media_root=media_root, spillover_scan=scan))
    assert sorted(quiet) == ["fc-1", "fc-2"]
    # CONTRACT: deletion custody — the pre-scanned pointers AND the late append's pointer are all
    # recorded; the un-scanned row cost one bounded inline rescan of its own session, nothing more.
    assert _candidates(store) == ["fc-1.txt", "fc-2.txt", "late.txt"]


def test_same_row_rewrite_after_scan_preserves_retirement_custody(backend, scope_a, media_root, monkeypatch):
    from persistence.sqlite.housekeeping import maintenance

    store = backend.open(scope_a)
    sid = SessionId("rewrite-before-prune")
    _seed(store, sid)
    mid = store.messages.append(sid, NewMessage(role="user", content="before rewrite"))
    original = maintenance.scan_spillover_candidates

    def scan_then_rewrite(holder, ids):
        scan = original(holder, ids)
        assert scan is not None
        assert store.messages.set_user_message_content(sid, mid, "cache/spillover/rewritten.txt")
        return scan

    monkeypatch.setattr(maintenance, "scan_spillover_candidates", scan_then_rewrite)
    outcome = store.maintenance.prune_sessions(
        criteria=PruneCriteria(last_active_before=time.time() + 300), media_root=media_root)

    assert list(outcome.deleted_ids) == [sid]
    assert _candidates(store) == ["rewritten.txt"]


def test_broken_snapshot_falls_back_to_the_inline_scan(backend, scope_a, media_root, monkeypatch):
    store = backend.open(scope_a)
    _seed(store, "bs-1", "cache/spillover/bs-1.txt")
    parses = _writer_probe(monkeypatch)
    # Force the snapshot-consistency check to report a broken read generation (as a rolled-back
    # read transaction does): the prune must still record candidates, by scanning inline. The
    # maintenance repository binds the name at import, so that is the binding the sweep consults.
    monkeypatch.setattr(
        "persistence.sqlite.housekeeping.maintenance.scan_spillover_candidates", lambda holder, ids: None)
    criteria = PruneCriteria(last_active_before=(time.time() + 300))
    assert store.maintenance.prune_sessions(criteria=criteria, media_root=media_root).count == 1
    assert _candidates(store) == ["bs-1.txt"]
    # CONTRACT: with the scan refused (None), the body parse runs inside the transaction — the
    # pre-fix behavior stays correct, only slower.
    assert parses and all(parses)
