"""A caller can recover its own exact submission receipt without submitting again."""
from types import SimpleNamespace

import pytest

from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_controls import AuthorityConnection
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle


@pytest.mark.asyncio
async def test_receipt_by_input_id_is_scoped_and_survives_settlement(tmp_path):
    with storage_handle(tmp_path) as store:
        for sid in ('one', 'two'):
            seed_session(store, sid, 'test')
        epoch = store.runtime.begin_epoch(instance_id='owner')
        authority = SessionAuthority(SimpleNamespace(_draining=False), profile_id='p',
                                     instance_id='owner', epoch=epoch, persistence=store)
        for sid in ('one', 'two'):
            authority.sessions[sid] = LiveSession(None, 'route')
        owners = {name: AuthorityConnection(authority, object(), {
            'user_id': name, 'profile_id': 'p', 'instance_id': 'owner',
            'capabilities': ['session:read', 'session:submit'],
        }) for name in ('alice', 'bob')}
        alice, bob = (owners[name].actor.subject for name in ('alice', 'bob'))
        assert alice != bob

        async def receipt(who, sid, **key):
            return await owners[who].dispatch({'id': 1, 'method': 'prompt.receipt',
                                               'params': {'session_id': sid, **key}})

        own, _ = store.admissions.admit(epoch=epoch, principal_id=alice, session_id='one',
                                        request_id='same', payload={'text': 'alice one'})
        peer, _ = store.admissions.admit(epoch=epoch, principal_id=bob, session_id='one',
                                         request_id='same', payload={'text': 'bob one'})
        sibling, _ = store.admissions.admit(epoch=epoch, principal_id=alice, session_id='two',
                                            request_id='same', payload={'text': 'alice two'})
        other, _ = store.admissions.admit(epoch=epoch, principal_id=bob, session_id='two',
                                          request_id='other', payload={'text': 'private scope'})
        try:
            pending = await receipt('alice', 'one', input_id='same', include_result=True)
            assert 'result' in pending, pending
            assert pending['result']['admission_id'] == own.admission_id
            assert pending['result']['status'] == 'queued'
            assert 'result' not in pending['result']
            assert (await receipt('bob', 'one', input_id='same'))['result']['admission_id'] == peer.admission_id
            assert (await receipt('alice', 'two', input_id='same'))['result']['admission_id'] == sibling.admission_id
            assert (await receipt('alice', 'two', input_id='other'))['error']['message'] == 'not_found'
            assert (await receipt('bob', 'one', input_id='other'))['error']['message'] == 'not_found'
            assert (await receipt('alice', 'two', admission_id=other.admission_id))['error']['message'] == 'permission_denied'

            claim = store.admissions.claim(epoch=epoch, session_id='one')
            assert claim.admission_id == own.admission_id
            store.admissions.settle(epoch=epoch, admission_id=own.admission_id, generation=claim.generation,
                                    outcome='completed', result={'result': {'final_response': 'exact'}, 'usage': {}})
            by_input = await receipt('alice', 'one', input_id='same', include_result=True)
            by_admission = await receipt('alice', 'one', admission_id=own.admission_id, include_result=True)
            assert by_input['result'] == by_admission['result']
            assert by_input['result']['status'] == 'terminal'
            assert by_input['result']['result']['final_response'] == 'exact'

            for selectors in ({}, {'input_id': ''}, {'input_id': None},
                              {'input_id': 'same', 'admission_id': own.admission_id}):
                bad = await receipt('alice', 'one', **selectors)
                assert bad['error']['message'] == 'invalid_params', bad
            assert {r.admission_id for r in store.admissions.list(session_id='one', pending_only=False)} == {
                own.admission_id, peer.admission_id,
            }
        finally:
            for viewer in owners.values():
                await viewer.close()
