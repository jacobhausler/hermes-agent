"""``rows_in_one_step`` hands back what ``fetchall()`` does, in one statement step."""
import sqlite3

import pytest

from persistence.sqlite.conversation._store.sql_common import rows_in_one_step


@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, content TEXT, timestamp REAL, "
               "display_identity BLOB, token_count INTEGER)")
    db.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)", [
        (1, "a", "plain", 1796609456.1823554, b"\x00\xff\x10", 7),
        (2, "a", "\x00json:[{\"type\": \"text\"}]", 0.1, None, None),
        (3, "b", None, 1e-320, b"", 2 ** 60),
        (4, "a", '["looks", "like", "json"]', -1796609251.1821265, b"\x01", 0),
        (5, "a", "caf\u00e9 \U0001f600 \"quoted\" \\ \n", 3.0, None, -5),
    ])
    yield db
    db.close()


SQL = "SELECT id, content, timestamp, display_identity, token_count AS tokens FROM messages WHERE session_id IN (?, ?) ORDER BY id"


def _plain(rows):
    return [(row.keys(), tuple(row), [type(value) for value in row]) for row in rows]


def test_rows_names_types_and_order_match_fetchall(conn):
    want = conn.execute(SQL, ("a", "b")).fetchall()
    got = rows_in_one_step(conn, SQL, ("a", "b"))
    assert _plain(got) == _plain(want)
    assert [row["id"] for row in got] == [1, 2, 3, 4, 5]
    assert got[0]["tokens"] == 7 and got[0]["display_identity"] == b"\x00\xff\x10"


def test_descending_order_is_kept(conn):
    sql = SQL.replace("ORDER BY id", "ORDER BY id DESC")
    assert _plain(rows_in_one_step(conn, sql, ("a", "b"))) == _plain(conn.execute(sql, ("a", "b")).fetchall())


def test_no_rows(conn):
    assert rows_in_one_step(conn, SQL, ("missing", "also-missing")) == []


def test_a_result_over_the_string_limit_falls_back_to_fetchall(conn):
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 64)
    conn.execute("UPDATE messages SET content = 'short'")
    sql = "SELECT id, content FROM messages ORDER BY id"
    assert _plain(rows_in_one_step(conn, sql)) == _plain(conn.execute(sql).fetchall())
    assert len(rows_in_one_step(conn, sql)) == 5
