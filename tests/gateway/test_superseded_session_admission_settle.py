"""Admissions pending on a session its lane route has moved past settle interrupted at boot.

``/new``, ``/reset`` and a ``/resume`` switch rotate a lane route to another conversation. Durable
``queued``/``unknown`` ``session_admissions`` rows still naming the departed session can never be
admitted there: the session authority refuses them ``admission_conflict`` on every drain, and the
watch-notification requeue re-arms from them after each restart. A gateway start settles them
``terminal`` ``interrupted`` (the ``/discard`` outcome), so no drain attempts them again; a row
naming the route's live conversation — or its compression continuation — stays admissible.
Real ``SessionStore`` SQLite, two real owner epochs; no store monkeypatching.
"""
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore, build_session_key
from gateway.session_authority import initialize_session_authority


def _runner(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(_session_db=store.persistence, session_store=store, _draining=False)
    return store, runner


def _statuses(db, session_id):
    return {r.admission_id: (r.status, r.outcome)
            for r in db.admissions.list(session_id=session_id, pending_only=False)}


@pytest.mark.asyncio
async def test_startup_settles_queued_and_unknown_rows_on_a_superseded_session(tmp_path, monkeypatch):
    store, runner = _runner(tmp_path, monkeypatch)
    try:
        source = SessionSource(platform=Platform.TELEGRAM, chat_id='ch1', user_id='u1')
        key = build_session_key(source)
        old = store.get_or_create_session(source).session_id
        new = store.reset_session(key).session_id
        assert new != old
        db = store.persistence
        first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
        epoch1 = first.epoch
        lost, _ = db.admissions.admit(epoch=epoch1, principal_id='messaging:dm', session_id=old,
                                      request_id='lost-1', payload={'text': 'LOST'})
        saved, _ = db.admissions.admit(epoch=epoch1, principal_id='messaging:dm', session_id=old,
                                       request_id='saved-1', payload={'text': 'SAVED'})
        watch, _ = db.admissions.admit(epoch=epoch1, principal_id='automation:agent:main:telegram:dm:ch1',
                                       session_id=old, request_id='watch-1', payload={'text': 'WATCH'})
        live, _ = db.admissions.admit(epoch=epoch1, principal_id='messaging:dm', session_id=new,
                                      request_id='live-1', payload={'text': 'LIVE'})
        assert db.admissions.claim(epoch=epoch1, session_id=old).admission_id == lost.admission_id

        second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')

        # The departed session's lost (unknown after recover) and queued rows settle interrupted.
        assert _statuses(db, old) == {
            lost.admission_id: ('terminal', 'interrupted'),
            saved.admission_id: ('terminal', 'interrupted'),
            watch.admission_id: ('terminal', 'interrupted'),
        }
        assert not db.admissions.has_pending(session_ids=(old,), statuses=frozenset({'queued', 'started', 'unknown'}))
        # Nothing is left for a drain to refuse: the departed FIFO holds no queued head.
        assert db.admissions.claim(epoch=second.epoch, session_id=old) is None
        # Control: the row naming the live conversation the route runs is untouched and admissible.
        assert _statuses(db, new) == {live.admission_id: ('queued', None)}
        claimed = db.admissions.claim(epoch=second.epoch, session_id=new)
        assert claimed is not None and claimed.admission_id == live.admission_id
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_startup_keeps_a_queued_row_whose_route_runs_its_compression_continuation(tmp_path, monkeypatch):
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage

    store, runner = _runner(tmp_path, monkeypatch)
    try:
        source = SessionSource(platform=Platform.TELEGRAM, chat_id='ch2', user_id='u1')
        first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
        entry = store.get_or_create_session(source)
        parent, child = entry.session_id, entry.session_id + '-compressed'
        store._persistence_for_key(entry.session_key).lineage.publish_compression_child(
            parent, CompressionChild(session_id=child, source='telegram', model='offline', model_config={},
                                     system_prompt='offline'),
            [NewMessage.from_live({'role': 'user', 'content': 'retained'})], require_compression_lease=False)
        assert store.advance_compression_session(entry.session_key, parent, child)
        db = store.persistence
        row, _ = db.admissions.admit(epoch=first.epoch, principal_id='messaging:dm', session_id=parent,
                                     request_id='kept-1', payload={'text': 'KEPT'})

        second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')

        # The route names the compression continuation of the same conversation: not superseded.
        assert _statuses(db, parent) == {row.admission_id: ('queued', None)}
        claimed = db.admissions.claim(epoch=second.epoch, session_id=parent)
        assert claimed is not None and claimed.admission_id == row.admission_id
    finally:
        store.close_all_db_handles()
