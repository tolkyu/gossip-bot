"""R68, R76: schema 1 -> 2 -> 3 on a file created by the MVP schema (DDL copied verbatim below)."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from bot import db as dbmod
from bot.__main__ import amain
from bot.db import SCHEMA_VERSION, Database, SchemaError
from tests.conftest import ENV

DAY = "day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"
V1_DDL = f"""
CREATE TABLE publications (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id     INTEGER NOT NULL CHECK (chat_id < 0),
  kind        TEXT    NOT NULL CHECK (kind IN ('gossip', 'reply')),
  parent_id   INTEGER REFERENCES publications (id),
  message_id  INTEGER CHECK (message_id > 0),
  owner_hash  TEXT    CHECK (owner_hash IS NULL OR length(owner_hash) = 64),
  status      TEXT    NOT NULL
              CHECK (status IN ('pending', 'published', 'failed', 'unknown', 'deleted')),
  day         TEXT    NOT NULL CHECK ({DAY}),
  CHECK ((kind = 'gossip') = (parent_id IS NULL)),
  CHECK (status <> 'published' OR owner_hash IS NOT NULL),
  CHECK (status NOT IN ('failed', 'unknown', 'deleted') OR owner_hash IS NULL),
  CHECK (status <> 'published' OR message_id IS NOT NULL),
  CHECK (status NOT IN ('pending', 'failed', 'unknown') OR message_id IS NULL)
) STRICT;
CREATE UNIQUE INDEX publications_msg ON publications (chat_id, message_id)
  WHERE message_id IS NOT NULL;
CREATE INDEX publications_stats ON publications (kind, day) WHERE status = 'published';
CREATE INDEX publications_pending ON publications (id) WHERE status = 'pending';
CREATE TABLE quota (
  key   TEXT PRIMARY KEY CHECK (length(key) = 64),
  day   TEXT NOT NULL CHECK ({DAY}),
  count INTEGER NOT NULL CHECK (count >= 0)
) STRICT, WITHOUT ROWID;
CREATE INDEX quota_day ON quota (day);
CREATE TABLE reports (
  pub_id        INTEGER NOT NULL REFERENCES publications (id),
  reporter_hash TEXT NOT NULL CHECK (length(reporter_hash) = 64),
  status        TEXT NOT NULL CHECK (status IN ('open', 'dismissed')),
  PRIMARY KEY (pub_id, reporter_hash)
) STRICT, WITHOUT ROWID;
CREATE INDEX reports_open ON reports (pub_id) WHERE status = 'open';
"""
H = "a" * 64
GROUP = -1001234567890
OLD_ROWS = (
    "SELECT id, chat_id, kind, parent_id, message_id, owner_hash, status, day "
    "FROM publications ORDER BY id"
)


def make_v1(path) -> list[tuple]:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    for stmt in V1_DDL.split(";\n"):
        if stmt.strip():
            conn.execute(stmt)
    rows = [
        (1, "gossip", None, 11, H, "published"),
        (2, "reply", 1, 12, H, "published"),
        (3, "gossip", None, None, H, "pending"),
        (4, "gossip", None, None, None, "unknown"),
        (5, "gossip", None, None, None, "failed"),
        (6, "gossip", None, 16, None, "deleted"),
        (7, "gossip", None, None, None, "failed"),  # deleted again below: seq stays at 7
    ]
    for pub_id, kind, parent, mid, owner, status in rows:
        conn.execute(
            "INSERT INTO publications (id, chat_id, kind, parent_id, message_id, owner_hash,"
            " status, day) VALUES (?, ?, ?, ?, ?, ?, ?, '2025-01-02')",
            (pub_id, GROUP, kind, parent, mid, owner, status),
        )
    conn.execute("DELETE FROM publications WHERE id=7")
    conn.execute("INSERT INTO quota VALUES (?, '2025-01-02', 3)", (H,))
    conn.execute("INSERT INTO reports VALUES (1, ?, 'open')", (H,))
    before = conn.execute(OLD_ROWS).fetchall()
    conn.execute("PRAGMA user_version=1")
    conn.close()
    return before


def old_rows(conn) -> list[tuple]:
    return conn.execute(OLD_ROWS).fetchall()


def settled(before: list[tuple]) -> list[tuple]:
    """Rows as they must look after the 2.0 migration: pending became unknown, hash gone."""
    return [r if r[6] != "pending" else (*r[:5], None, "unknown", r[7]) for r in before]


def test_migrates_v1_file_preserving_every_row(tmp_path):
    path = tmp_path / "v1.db"
    before = make_v1(path)
    database = Database(str(path))
    conn = database.conn
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 4
    assert old_rows(conn) == settled(before)
    assert conn.execute("SELECT DISTINCT format FROM publications").fetchall() == [("gossip",)]
    assert conn.execute("SELECT DISTINCT delete_at FROM publications").fetchall() == [(None,)]
    assert conn.execute("SELECT count(*) FROM quota").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM reports").fetchone()[0] == 1
    # AUTOINCREMENT continuity: id 7 was deleted before the migration, it is not reused
    with database.tx() as c:
        cur = c.execute(
            "INSERT INTO publications (group_id, number, chat_id, kind, status, day) "
            "SELECT id, next_number, chat_id, 'gossip', 'pending', '2025-01-03' FROM groups"
        )
    assert cur.lastrowid == 8  # internal id continues; the public number continues after 6
    assert conn.execute("SELECT number FROM publications WHERE id=8").fetchone() == (7,)
    database.close()
    again = Database(str(path))  # idempotent: a v3 file opens untouched
    assert again.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    again.close()


def test_migrated_checks_are_enforced_on_new_rows(tmp_path):
    path = tmp_path / "v1.db"
    make_v1(path)
    database = Database(str(path))
    c = database.conn
    base = (
        "INSERT INTO publications (group_id, number, chat_id, kind, parent_id, status, day, "
        "format, delete_at"
    )
    gid = c.execute("SELECT id FROM groups").fetchone()[0]
    bad = [
        ("'gossip', NULL, 'pending', '2025-01-03', 'story', NULL", "format"),
        ("'reply', 1, 'pending', '2025-01-03', 'poll', NULL", "reply with a format"),
        ("'gossip', NULL, 'failed', '2025-01-03', 'gossip', 5", "failed + delete_at"),
        ("'gossip', NULL, 'unknown', '2025-01-03', 'gossip', 5", "unknown + delete_at"),
        ("'gossip', NULL, 'deleted', '2025-01-03', 'gossip', 5", "deleted + delete_at"),
        ("'gossip', NULL, 'pending', '2025-01-03', 'gossip', 0", "non-positive delete_at"),
    ]
    for values, why in bad:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            c.execute(f"{base}) VALUES ({gid}, 100, {GROUP}, {values})")  # noqa: S608
        assert why
    c.execute(
        f"{base}) VALUES ({gid}, 100, {GROUP}, 'gossip', NULL, 'pending', '2025-01-03', "
        "'poll', 1700000400)"
    )
    # a published row's delete_at cannot survive its move to a terminal status
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        c.execute("UPDATE publications SET delete_at=5 WHERE id=6")
    database.close()


def test_fresh_database_has_the_same_shape_as_a_migrated_one(tmp_path):
    make_v1(tmp_path / "v1.db")
    migrated = Database(str(tmp_path / "v1.db"))
    fresh = Database(str(tmp_path / "new.db"))

    def shape(d):
        cols = d.conn.execute("PRAGMA table_info(publications)").fetchall()
        idx = {r[1] for r in d.conn.execute("PRAGMA index_list(publications)")}
        return [(r[1], r[2], r[3], r[4]) for r in cols], idx

    assert shape(migrated) == shape(fresh)
    assert fresh.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    migrated.close()
    fresh.close()


def test_failure_mid_migration_leaves_version_1_intact(tmp_path, monkeypatch):
    path = tmp_path / "v1.db"
    before = make_v1(path)
    # the columns were added by the first two statements when this one fails
    monkeypatch.setattr(dbmod, "MIGRATION_1_2", (*dbmod.MIGRATION_1_2, "SELECT * FROM nowhere"))
    with pytest.raises(sqlite3.OperationalError):
        Database(str(path))
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
    cols = {r[1] for r in raw.execute("PRAGMA table_info(publications)")}
    assert cols == {"id", "chat_id", "kind", "parent_id", "message_id", "owner_hash", "status"} | {
        "day"
    }
    assert old_rows(raw) == before
    raw.close()
    monkeypatch.undo()
    Database(str(path)).close()  # and a later start migrates cleanly


def test_failure_mid_migration_exits_1_with_type_only(tmp_path, monkeypatch, capsys):
    path = tmp_path / "v1.db"
    make_v1(path)
    monkeypatch.setattr(dbmod, "MIGRATION_1_2", (*dbmod.MIGRATION_1_2, "SELECT * FROM nowhere"))
    code = asyncio.run(amain({**ENV, "DATABASE_PATH": str(path)}))
    err = capsys.readouterr().err
    assert code == 1 and "startup_failed exc=OperationalError" in err and "nowhere" not in err
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
    raw.close()


@pytest.mark.parametrize("version", [5, 7])
def test_other_versions_are_refused_untouched(tmp_path, version):
    path = tmp_path / "o.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (a)")
    conn.execute(f"PRAGMA user_version={version}")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaError):
        Database(str(path))
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == version
    assert [r[0] for r in raw.execute("SELECT name FROM sqlite_master")] == ["t"]
    raw.close()


def test_version_0_with_tables_and_tableless_version_1_are_refused(tmp_path):
    zero = tmp_path / "z.db"
    conn = sqlite3.connect(zero)
    conn.execute("CREATE TABLE t (a)")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaError):
        Database(str(zero))
    one = tmp_path / "e.db"
    conn = sqlite3.connect(one)
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaError):  # claims version 1 but has no MVP tables
        Database(str(one))
