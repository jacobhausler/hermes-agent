"""ACP v0.9 has no per-session destroy: the last viewer leaving an idle ACP session is its end (#118216).

Real authority + SQLite. Without an ``ended_at`` writer on the gateway path, source='acp' rows stay
open forever and the ended-session guard keeps prune/archive away from them.
"""
from types import SimpleNamespace
import threading
import time

import pytest
from tests.fixtures.storage_read import session_row

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


@pytest.mark.asyncio
async def test_last_viewer_or_shutdown_ends_only_idle_acp_sessions(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.run_runtime import settle_gateway_runtime
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import Submission
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': [], 'acp': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id='fixture', instance_id='owner')
    db = authority.persistence

    def viewer():
        return AuthorityConnection(authority, object(), {'user_id': 'human', 'profile_id': 'fixture'})

    owner = viewer().actor

    def create(source, request_id):
        ref = create_local_session(authority, owner, {'request_id': request_id, 'source': source,
                                                      'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': []})
        return ref, db.bindings.receipt(ref.session_id).entry['session_id']

    def ended(target):
        row = session_row(db, target)
        return row['ended_at'] is not None, row['end_reason']

    async def resume(connection, ref):
        reply = await connection.dispatch({'id': 1, 'method': 'session.resume',
                                           'params': {'session_id': ref.session_id}})
        assert 'result' in reply, reply

    try:
        acp, acp_row = create('acp', 'editor')
        gui, gui_row = create('gui', 'desktop')
        busy, busy_row = create('acp', 'busy-editor')
        _unseen, unseen_row = create('acp', 'unseen-editor')
        first, second = viewer(), viewer()
        for connection in (first, second):
            await resume(connection, acp)
            await resume(connection, gui)
        await resume(first, busy)
        authority._schedule = lambda ref: None
        await authority.submit(first.actor, Submission('queued', busy, {'text': 'later'}, 'queue'))

        await first.close()
        assert ended(acp_row) == (False, None), 'another viewer still holds the ACP session'
        assert ended(busy_row) == (False, None), 'a queued admission keeps the ACP session open'
        await second.close()
        assert ended(acp_row) == (True, 'acp_disconnect')
        assert ended(gui_row) == (False, None), 'only ACP sessions end on disconnect'
        assert ended(busy_row) == (False, None)

        # Gateway shutdown ends the ACP sessions nobody is viewing (never attached this run included).
        await settle_gateway_runtime(runner)
        assert ended(unseen_row) == (True, 'acp_disconnect')
        assert ended(busy_row) == (False, None) and ended(gui_row) == (False, None)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_acp_session_left_mid_turn_ends_once_its_fifo_drains(tmp_path, monkeypatch):
    """The last viewer leaving during a turn cannot end the session; the drain going idle must."""
    import asyncio
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import Submission
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session

    release, started = asyncio.Event(), asyncio.Event()

    async def execute(authority, ref, row):  # the model turn; drain + settlement stay real
        started.set()
        await release.wait()
        return 'done'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'acp': [], 'gui': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id='fixture', instance_id='owner')
    try:
        rows = {}
        for source in ('acp', 'gui'):
            viewer = AuthorityConnection(authority, object(), {'user_id': 'human', 'profile_id': 'fixture'})
            ref = create_local_session(authority, viewer.actor, {'request_id': source, 'source': source,
                                       'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': []})
            target = authority.persistence.bindings.receipt(ref.session_id).entry['session_id']
            reply = await viewer.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': ref.session_id}})
            assert 'result' in reply, reply
            started.clear()
            await authority.submit(viewer.actor, Submission(source + '-turn', ref, {'text': 'work'}, 'queue'))
            await asyncio.wait_for(started.wait(), 10)  # the turn is running, not merely queued
            await viewer.close()
            assert session_row(authority.persistence, target)['ended_at'] is None, 'running work keeps the session open'
            rows[source] = ref, target
        release.set()
        for ref, _ in rows.values():
            await authority.sessions[ref.session_id].task
        acp_row = session_row(authority.persistence, rows['acp'][1])
        assert (acp_row['ended_at'] is not None, acp_row['end_reason']) == (True, 'acp_disconnect')
        assert session_row(authority.persistence, rows['gui'][1])['ended_at'] is None, 'only ACP sessions end on idle'
    finally:
        store.close_all_db_handles()


def test_end_idle_acp_sessions_stops_between_sessions_when_cancelled(monkeypatch):
    """A shutdown lease expiry stops the idle-ACP pass at the next session / before any read."""
    from gateway import session_acp_lifecycle as life

    cancel, ended = threading.Event(), []

    def end_one(authority, session_id):
        ended.append(session_id)
        cancel.set()
        return True

    monkeypatch.setattr(life, 'authority_persistence', lambda authority: SimpleNamespace(
        bindings=SimpleNamespace(local_session_ids=lambda: ['s1', 's2', 's3'])))
    monkeypatch.setattr(life, 'end_idle_acp_session', end_one)
    assert life.end_idle_acp_sessions(object(), cancel=cancel) == 1
    assert ended == ['s1'], 'the pass kept ending sessions after cancel was set'
    cancel.set()
    assert life.end_idle_acp_sessions(object(), cancel=cancel) == 0
    assert ended == ['s1'], 'a cancelled pass reached the store'


@pytest.mark.asyncio
async def test_shutdown_acp_end_is_bounded_when_local_receipt_blocks(tmp_path, monkeypatch):
    """The settle used to call end_idle_acp_sessions synchronously: a receipt read queued behind a
    held writer lock wedged stop until the shutdown watchdog killed the process (est-05sao)."""
    import asyncio
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.run_runtime import STOP_TAIL_RESERVE_SECONDS, settle_gateway_runtime
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
    from persistence.sqlite.authority import _local

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'acp': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    revoked, stopped = [], []

    async def stop_api(handle):
        stopped.append(handle)

    monkeypatch.setattr('gateway.run_api.stop_gateway_api', stop_api)
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None,
                             session_ticket_store=SimpleNamespace(revoke=lambda: revoked.append(True)),
                             session_api=SimpleNamespace())
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id='fixture', instance_id='owner')
    blocked, release, done = threading.Event(), threading.Event(), threading.Event()
    original = _local.local_receipt

    def blocking(holder, session_id):
        blocked.set()
        try:
            release.wait(10)
            return original(holder, session_id)
        finally:
            done.set()

    try:
        viewer = AuthorityConnection(authority, object(), {'user_id': 'human', 'profile_id': 'fixture'})
        ref = create_local_session(authority, viewer.actor, {
            'request_id': 'blocked', 'source': 'acp', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': []})
        target = authority.persistence.bindings.receipt(ref.session_id).entry['session_id']
        monkeypatch.setattr(_local, 'local_receipt', blocking)
        started = time.monotonic()
        await asyncio.wait_for(
            settle_gateway_runtime(runner, budget=STOP_TAIL_RESERVE_SECONDS + 0.25), 5)
        elapsed = time.monotonic() - started
        assert blocked.is_set(), 'the shutdown ACP pass never reached the blocked receipt read'
        assert elapsed < 2.0, f'settle waited {elapsed:.2f}s on a blocked ACP end'
        assert revoked == [True] and stopped == [runner.session_api], 'teardown stalled behind the ACP end'
        assert session_row(authority.persistence, target)['ended_at'] is None, 'blocked ACP work did not end the row'
    finally:
        release.set()
        done.wait(5)
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_settle_skips_acp_end_when_the_settle_lease_is_exhausted(monkeypatch):
    """After the authority wait spends the settle window (the 05:04 drain), the ACP pass is skipped
    with the tail reserve intact and the remaining stop steps still run."""
    import asyncio
    from gateway import run_runtime

    revoked, stopped = [], []

    async def stop_api(handle):
        stopped.append(handle)

    monkeypatch.setattr('gateway.run_api.stop_gateway_api', stop_api)
    called = []
    monkeypatch.setattr('gateway.session_acp_lifecycle.end_idle_acp_sessions',
                        lambda authority, **kwargs: called.append(authority))
    authority = SimpleNamespace(profile_id='p', sessions={}, _managed_workers={}, pending_stops={}, adopted={})
    runner = SimpleNamespace(session_authority=authority, session_ticket_store=SimpleNamespace(
                                 revoke=lambda: revoked.append(True)), session_api=SimpleNamespace())
    authority.runner = runner
    awaits = asyncio.Event()

    async def late_turn():
        await awaits.wait()

    turn = asyncio.create_task(late_turn())
    authority.sessions['s'] = SimpleNamespace(
        task=turn, route='r', event_stream=SimpleNamespace(execution={'execution_generation': 1}))
    monkeypatch.setattr(run_runtime, 'TURN_SETTLE_SECONDS', 0.15)
    try:
        started = time.monotonic()
        await asyncio.wait_for(
            run_runtime.settle_gateway_runtime(runner, budget=run_runtime.STOP_TAIL_RESERVE_SECONDS + 0.15), 5)
        assert time.monotonic() - started < 2.0
        assert called == [], 'ACP end ran after the settle lease was spent'
        assert revoked == [True] and stopped == [runner.session_api]
    finally:
        awaits.set()
        await asyncio.gather(turn, return_exceptions=True)
