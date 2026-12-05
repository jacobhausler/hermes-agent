"""Retired media and spillover candidates recorded inside the deletion fence."""


import hashlib
import json
from dataclasses import dataclass
from typing import Mapping


PREFIX = 'gateway.media.retired.v1.'


SPILLOVER_PREFIX = 'gateway.spillover.retired.v1.'


def retire_media(conn, payload, request_id='', *, media_root):
    from session_rules.media import admission_media_references, hosted_document_references
    hosted = hosted_document_references(request_id, payload, media_root) if media_root is not None else []
    references = [*admission_media_references(payload), *hosted,
                  *payload.get('api_turn_v1', {}).get('media', [])]
    for reference in references:
        key = PREFIX + hashlib.sha256(reference['path'].encode()).hexdigest()
        conn.execute('INSERT OR IGNORE INTO state_meta(key,value) VALUES(?,?)',
                     (key, json.dumps(reference)))


@dataclass(frozen=True)
class SpilloverScan:
    """Message fingerprints and archive references from the same read snapshot."""

    fingerprints: Mapping[str, tuple[int, int, int]]
    names: Mapping[str, frozenset[str]]


def _spillover_fingerprints(conn, ids):
    from persistence.sqlite.conversation._store.sql_common import _placeholders

    # Include inactive rows: their bodies can still reference an archive. The
    # row-id high-water detects replacement, and transcript_revision detects
    # updates to content/api_content without an append. This reads no bodies.
    return {sid: (count, max_id, revision) for sid, count, max_id, revision in conn.execute(
        "SELECT s.id, COUNT(m.id), COALESCE(MAX(m.id), 0), s.transcript_revision "
        "FROM sessions AS s LEFT JOIN messages AS m ON m.session_id = s.id "
        f"WHERE s.id IN ({_placeholders(ids)}) GROUP BY s.id", ids)}


def scan_spillover_candidates(holder, session_ids):
    """Scan the message bodies for :func:`retire_spillover` outside a write transaction.

    A prune sweep used to materialize every doomed session's matching bodies (``instr()`` over
    ``content``/``api_content``) and regex-scan them while holding the SQLite writer, so an unrelated
    turn flush waited out the whole scan (live py-spy: session.prune -> retire_sessions ->
    retire_spillover under ``_execute_write``). Here the scan runs over one read snapshot, streamed
    (``fetchmany``) so a store-wide sweep stays memory-bounded, and the caller hands the result to
    :func:`retire_spillover`, which re-validates it inside the delete transaction with an index-only
    fingerprint fence. Returns ``None`` when the snapshot broke (a transient I/O error rolled it back,
    or a write landed between unpinned reads): the caller then keeps the inline scan, which is always
    correct. An empty scan is returned for no ids (nothing to scan)."""
    from persistence.sqlite.conversation._store.sql_common import _id_chunks, _placeholders
    from persistence.sqlite.conversation._store.rules import SPILLOVER_SQL_FILTER
    from session_rules.media import retirement_candidates_in_text
    ids = [str(sid) for sid in session_ids if isinstance(sid, str) and sid]
    if not ids:
        return SpilloverScan({}, {})
    fingerprints: dict[str, tuple[int, int, int]] = {}
    names: dict[str, set[str]] = {}
    with holder.transcript_read_snapshot() as snap:
        for chunk in _id_chunks(ids):
            ph = _placeholders(chunk)
            with holder._read_ctx() as conn:
                cursor = conn.execute(
                    f"SELECT session_id, content, api_content FROM messages WHERE session_id IN ({ph})"
                    f" AND {SPILLOVER_SQL_FILTER}", chunk)
                while rows := cursor.fetchmany(2000):
                    for sid, content, api_content in rows:
                        names.setdefault(sid, set()).update(
                            retirement_candidates_in_text(content, api_content))
                fingerprints.update(_spillover_fingerprints(conn, chunk))
        if not snap():  # ReadCheck is the consistency check itself (persistence.conversation.messages)
            return None
    return SpilloverScan(fingerprints, {sid: frozenset(refs) for sid, refs in names.items()})


def retire_spillover(conn, session_ids, scan=None):
    """Record the archives (spillover and prune originals) the doomed sessions' messages point at, inside
    the delete transaction (the pointers vanish with the rows), as durable candidates (#126351).

    Reuse pre-scanned names only for an unchanged transcript. A changed or
    uncovered session falls back to scanning its current bodies under the writer.
    Without *scan*, all requested sessions use that fallback."""
    from persistence.sqlite.conversation._store.sql_common import _id_chunks, _placeholders
    from persistence.sqlite.conversation._store.rules import SPILLOVER_SQL_FILTER
    from session_rules.media import retirement_candidates_in_text
    ids = list(session_ids)
    inline = ids
    if scan is not None:
        pending: list = []
        for chunk in _id_chunks(ids):
            present = _spillover_fingerprints(conn, chunk)
            inserts = []
            for sid in chunk:
                if sid not in present or present[sid] != scan.fingerprints.get(sid):
                    pending.append(sid)
                else:
                    inserts += [(SPILLOVER_PREFIX + n, json.dumps(n)) for n in scan.names.get(sid, ())]
            if inserts:
                conn.executemany('INSERT OR IGNORE INTO state_meta(key,value) VALUES(?,?)', inserts)
        inline = pending
    if not inline:
        return
    for chunk in _id_chunks(inline):
        for content, api_content in conn.execute(
                f"SELECT content, api_content FROM messages WHERE session_id IN ({_placeholders(chunk)})"
                f" AND {SPILLOVER_SQL_FILTER}", chunk).fetchall():
            conn.executemany('INSERT OR IGNORE INTO state_meta(key,value) VALUES(?,?)',
                             [(SPILLOVER_PREFIX + n, json.dumps(n)) for n in retirement_candidates_in_text(content, api_content)])
