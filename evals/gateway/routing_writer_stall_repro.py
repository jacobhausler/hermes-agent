"""Reproduce-measure the est-05sao routing-writer stall on a live-shaped state.db.

Two measurements, both in an isolated HERMES_HOME (never the live state.db):

1. Intrinsic cost of a whole-index rewrite — ``SQLiteRoutingRepository.replace_routing_entries``
   called the way ``gateway.session._persist_routing_data`` calls it (full DELETE per scope +
   INSERT of every entry).  Sizes: today's served routing table (1818 rows in one scope) and the
   2026-11-26..28 incident shape (24078 legacy sessions.json routes in one rewrite), on a fixture
   with live table sizes (7416 sessions, 459349 messages, 56145 state_meta rows).
2. Cost under a foreign SQLite write lock — a second connection holds BEGIN IMMEDIATE for N
   seconds while the rewrite runs on the calling thread, and a second thread issues a single-row
   routing upsert at the same time.  This is the 2026-11/12 shape reported in errors.log
   (SQLiteRoutingRepository.replace_routing_entries holding the state.db writer mutex for 22.4 s
   and 125.4 s while Nomad's health probe failed).

Run with the repo's own interpreter:  python evals/gateway/routing_writer_stall_repro.py [repo]
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()
sys.path.insert(0, str(REPO))

LIVE_SESSIONS, LIVE_MESSAGES, LIVE_META = 7416, 459349, 56145
TODAY_ROUTES, INCIDENT_ROUTES = 1818, 24078


def _isolated_home(tmp: str):
    for key in list(os.environ):
        if key.startswith("HERMES_"):
            os.environ.pop(key, None)
    os.environ.update(HOME=tmp, HERMES_HOME=tmp, HERMES_RUNTIME_DIR=tmp)
    import hermes_constants

    hermes_constants.get_hermes_home = lambda: Path(tmp)
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    return SessionStore(sessions_dir=Path(tmp) / "sessions", config=GatewayConfig())


def _seed(db: str, scope: str, sessions: int, messages: int, meta: int, routes: int) -> None:
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    with conn:
        if sessions:
            conn.executemany(
                "INSERT OR IGNORE INTO sessions (id, source, started_at, session_key, chat_id, profile_name) "
                "VALUES (?, 'local', ?, ?, ?, 'default')",
                [(f"s{i}", 1700000000.0 + i, f"agent:main:local:dm:local-{i}", f"c{i}") for i in range(sessions)])
        if messages:
            conn.executemany(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'user', 'x', ?)",
                [(f"s{i % sessions}", 1700000000.0 + i) for i in range(messages)])
        if meta:
            conn.executemany(
                "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
                [(f"filler.key.{i}", '{"v": %d}' % i) for i in range(meta)])
        if routes:
            conn.executemany(
                "INSERT OR REPLACE INTO gateway_routing (scope, session_key, entry_json, updated_at) "
                "VALUES (?, ?, ?, ?)",
                [(scope, f"agent:main:local:dm:local-{i}", json.dumps({"session_id": f"s{i}"}), 1700000000.0)
                 for i in range(routes)])
    conn.close()


def _entries(n: int) -> dict[str, str]:
    return {f"agent:main:local:dm:local-{i}": json.dumps({"session_id": f"s{i}"}) for i in range(n)}


def _foreign_hold(db: str, seconds: float, ready: threading.Event, done: threading.Event) -> None:
    conn = sqlite3.connect(db, isolation_level=None, timeout=30)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT OR REPLACE INTO state_meta (key, value) VALUES ('foreign.hold', '1')")
    ready.set()
    time.sleep(seconds)
    conn.execute("COMMIT")
    conn.close()
    done.set()


def _queued_write(store, scope: str, delay: float, out: dict) -> None:
    time.sleep(delay)
    t0 = time.perf_counter()
    err = ""
    try:
        store.persistence.routing.upsert_routing_entry(
            "agent:main:local:dm:local-queued", json.dumps({"session_id": "s0"}), routing_scope=scope)
    except Exception as exc:  # noqa: BLE001 - evidence output
        err = type(exc).__name__
    out["latency_s"] = time.perf_counter() - t0
    out["error"] = err


async def _measure_contention(store, scope: str, db: str, warnings: list[str]) -> list[dict]:
    rows = []
    for hold in (3.0, 10.0, 25.0):
        ready, done = threading.Event(), threading.Event()
        holder = threading.Thread(target=_foreign_hold, args=(db, hold, ready, done), daemon=True)
        holder.start()
        ready.wait(5)
        queued: dict = {}
        waiter = threading.Thread(target=_queued_write, args=(store, scope, 0.2, queued), daemon=True)
        waiter.start()
        tick_before = time.monotonic()
        err = ""
        try:
            store.persistence.routing.replace_routing_entries(_entries(TODAY_ROUTES), routing_scope=scope)
        except Exception as exc:  # noqa: BLE001 - evidence output
            err = type(exc).__name__
            warnings.append(f"replace at hold={hold}: {exc}")
        blocked = time.perf_counter() - tick_before
        loop_gap = time.monotonic() - tick_before  # synchronous call: the loop ran nothing meanwhile
        if not done.is_set():
            holder.join(timeout=hold + 5)
        waiter.join(timeout=40)
        rows.append({
            "foreign_hold_s": hold, "replace_blocked_s": round(blocked, 2), "loop_gap_s": round(loop_gap, 2),
            "replace_error": err, "queued_upsert_latency_s": round(queued.get("latency_s", -1), 2),
            "queued_upsert_error": queued.get("error", ""),
        })
    return rows


def main() -> dict:
    tmp = tempfile.mkdtemp(prefix="routing-stall-")
    warnings: list[str] = []
    try:
        store = _isolated_home(tmp)
        db = os.path.join(tmp, "state.db")
        scope = str((Path(tmp) / "sessions").resolve())
        _seed(db, scope, LIVE_SESSIONS, LIVE_MESSAGES, LIVE_META, TODAY_ROUTES)
        fixture = {"size_bytes": os.path.getsize(db), "sessions": LIVE_SESSIONS, "messages": LIVE_MESSAGES,
                   "state_meta": LIVE_META}

        def rewrite(n: int, reps: int = 3) -> list[float]:
            data = _entries(n)
            out = []
            for _ in range(reps):
                t0 = time.perf_counter()
                store.persistence.routing.replace_routing_entries(data, routing_scope=scope)
                out.append(round(time.perf_counter() - t0, 2))
            return out

        cost = {"today_1818_rows_s": rewrite(TODAY_ROUTES), "incident_24078_rows_s": rewrite(INCIDENT_ROUTES)}
        contention = asyncio.run(_measure_contention(store, scope, db, warnings))
        if store.close_all_db_handles:
            store.close_all_db_handles()
        return {"fixture": fixture, "rewrite_cost": cost, "contention": contention, "warnings": warnings}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    print(json.dumps(main(), indent=2))
