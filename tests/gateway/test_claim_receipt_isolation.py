"""A blocked receipt read for one local admission must not stop its peer."""
import asyncio
import threading

import pytest

from gateway import session_local_recovery
from gateway.session_contract import Submission
from gateway.session_local import create_local_session
from tests.gateway.test_offloop_write_retirement_join import _owner


@pytest.mark.asyncio
@pytest.mark.parametrize('retire_after_peers', (False, True), ids=('continue', 'retire'))
async def test_peers_finish_while_local_claim_receipt_read_is_held(tmp_path, monkeypatch, retire_after_peers):
    store, authority, owner = _owner(tmp_path, monkeypatch)
    db = store.persistence
    assert db is not None
    peers = [f'peer-{i}' for i in range(7)]
    refs = {
        name: create_local_session(authority, owner.actor, dict(
            request_id=name, source='cli', cwd=str(tmp_path), model='frozen', toolsets=[]))
        for name in ('held', *peers)
    }
    schedule = authority._schedule
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    receipts = {
        name: await authority.submit(owner.actor, Submission(name, ref, {'text': name}, 'queue'))
        for name, ref in refs.items()
    }
    monkeypatch.setattr(authority, '_schedule', schedule)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    read_receipt = session_local_recovery.owned_receipt

    def gated_read(auth, sid):
        if sid == refs['held'].session_id:
            entered.set()
            release.wait(5)
            finished.set()
        return read_receipt(auth, sid)

    monkeypatch.setattr(session_local_recovery, 'owned_receipt', gated_read)
    try:
        schedule(refs['held'])
        assert await asyncio.to_thread(entered.wait, 10)
        for name in peers:
            schedule(refs[name])
        await asyncio.wait_for(asyncio.gather(*(authority.sessions[refs[name].session_id].task for name in peers)), 10)
        for name in peers:
            peer = db.admissions.get(admission_id=receipts[name].admission_id)
            assert peer is not None
            assert (peer.status, peer.outcome) == ('terminal', 'completed')
        assert not finished.is_set(), 'the blocked receipt read held up an unrelated local claim'
        waiting = db.admissions.get(admission_id=receipts['held'].admission_id)
        assert waiting is not None
        assert waiting.status == 'queued'
        if retire_after_peers:
            authority.retiring = True
        release.set()
        await asyncio.wait_for(authority.sessions[refs['held'].session_id].task, 10)
        held = db.admissions.get(admission_id=receipts['held'].admission_id)
        assert held is not None
        if retire_after_peers:
            assert held.status == 'queued'
        else:
            assert (held.status, held.outcome) == ('terminal', 'completed')
    finally:
        release.set()
        tasks = [authority.sessions[ref.session_id].task for ref in refs.values()
                 if authority.sessions[ref.session_id].task is not None]
        await asyncio.gather(*tasks, *getattr(authority, '_mutation_tasks', ()), return_exceptions=True)
        store.close_all_db_handles()
