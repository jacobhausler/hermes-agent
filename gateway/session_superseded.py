"""Admissions left pending on a session its lane route has moved past settle interrupted at boot.

``/new``, ``/reset`` and a ``/resume`` switch rotate a lane's route (``gateway_routing`` /
``sessions.json``) to another conversation. Durable ``session_admissions`` rows still naming the
departed session can never be admitted there again: the session authority refuses them
``admission_conflict`` on every drain tick, and the wake watch-notification requeue re-arms from
them after each restart. This startup pass settles
those rows ``terminal`` ``interrupted`` — the same outcome as ``/discard`` — so the next drain
pass makes zero further attempts against them. A row whose session is the route's live
conversation, or its compression continuation, stays admissible (never settled here).
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def _lineage_root(store, session_id):
    return (store.lineage.lineage(session_id) or (session_id,))[0]


def _route_moved_on(store, session_store, session_id) -> bool:
    """True when *session_id*'s lane route now names another conversation than its own lineage."""
    row = store.sessions.get(session_id)
    key = row.session_key if row is not None else None
    if not key:
        return False
    routed = session_store.peek_session_id(key)
    if not routed or routed == session_id:
        return False
    return _lineage_root(store, routed) != _lineage_root(store, session_id)


def settle_superseded_admissions(store, session_store, epoch) -> int:
    """Boot recovery, after ``admissions.recover`` and the unattended-unknown settle and before
    any FIFO is scheduled: every ``queued`` or ``unknown`` admission still targeting a session
    whose lane route names another conversation settles terminal ``interrupted``. Synchronous;
    runs off the owner loop. *store* is the profile's storage interface handle."""
    from gateway.session_ingress_media import release_admission_media
    from persistence.core.errors import AuthorityRefusal
    settled = 0
    targets = store.admissions.pending_targets(statuses=frozenset({'queued', 'unknown'}))
    for session_id in sorted(targets):
        if not _route_moved_on(store, session_store, session_id):
            continue
        for row in store.admissions.list(session_id=session_id):
            try:
                if row.status == 'unknown':
                    store.admissions.resolve_unknown(epoch=epoch, admission_id=row.admission_id,
                                                     generation=row.generation)
                elif row.status == 'queued':
                    store.admissions.abandon_queued(epoch=epoch, admission_id=row.admission_id)
                else:
                    continue
            except AuthorityRefusal as exc:
                logger.warning('Superseded admission %s left unsettled: %s', row.admission_id, exc.reason)
                continue
            release_admission_media(store, row.admission_id)
            settled += 1
            logger.info('Superseded admission %s on session %s settled interrupted (route moved on)',
                        row.admission_id, session_id)
    return settled
