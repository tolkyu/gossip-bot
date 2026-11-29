"""SQLite storage (D2, D7, D16-D18). Synchronous on purpose: never ``await`` inside ``tx()``."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

SCHEMA_VERSION = 1
_DAY = "day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"
SCHEMA = f"""
CREATE TABLE publications (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id     INTEGER NOT NULL CHECK (chat_id < 0),
  kind        TEXT    NOT NULL CHECK (kind IN ('gossip', 'reply')),
  parent_id   INTEGER REFERENCES publications (id),
  message_id  INTEGER CHECK (message_id > 0),
  owner_hash  TEXT    CHECK (owner_hash IS NULL OR length(owner_hash) = 64),
  status      TEXT    NOT NULL
              CHECK (status IN ('pending', 'published', 'failed', 'unknown', 'deleted')),
  day         TEXT    NOT NULL CHECK ({_DAY}),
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
  day   TEXT NOT NULL CHECK ({_DAY}),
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


class SchemaError(Exception):
    """Database file has an unsupported schema version."""


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, mode=0o700, exist_ok=True)
        if path != ":memory:" and not os.path.exists(path):
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        self.conn = sqlite3.connect(path, isolation_level=None)
        try:
            self._configure()
            self._init_schema()
        except BaseException:
            self.conn.close()
            raise

    def _configure(self) -> None:
        for pragma in (
            "locking_mode=EXCLUSIVE",
            "journal_mode=WAL",
            "synchronous=FULL",
            "secure_delete=ON",
            "foreign_keys=ON",
            "busy_timeout=2000",
            "journal_size_limit=0",
        ):
            self.conn.execute(f"PRAGMA {pragma}")

    def _init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        tables = self.conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
        if version == 0 and tables == 0:
            with self.tx():
                for stmt in SCHEMA.split(";\n"):
                    if stmt.strip():
                        self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise SchemaError

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def checkpoint(self) -> None:
        """Truncate the WAL so nulled hashes and purged rows leave no remnants (D18)."""
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    def recover(self) -> int:
        """pending -> unknown after a crash or restart (also the first write: takes the lock)."""
        with self.tx():
            cur = self.conn.execute(
                "UPDATE publications SET status='unknown', owner_hash=NULL WHERE status='pending'"
            )
        self.checkpoint()
        return cur.rowcount

    def purge(self, today: str) -> int:
        with self.tx():
            cur = self.conn.execute("DELETE FROM quota WHERE day < ?", (today,))
        if cur.rowcount:
            self.checkpoint()
        return cur.rowcount

    def get_pub(self, pub_id: int, chat_id: int) -> tuple[str, int | None] | None:
        """(status, message_id) of a publication in the configured chat, else None."""
        row = self.conn.execute(
            "SELECT status, message_id FROM publications WHERE id=? AND chat_id=?",
            (pub_id, chat_id),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def mark_deleted(
        self, pub_id: int, statuses: tuple[str, ...], owner: str | None = None
    ) -> bool:
        """Status-guarded deletion; closes the publication's reports. True if it changed."""
        sql = (
            "UPDATE publications SET status='deleted', owner_hash=NULL "
            "WHERE id=? AND status IN (?, ?)"
        )
        args: list[object] = [pub_id, statuses[0], statuses[-1]]
        if owner is not None:
            sql += " AND owner_hash=?"
            args.append(owner)
        with self.tx() as conn:
            changed = conn.execute(sql, args).rowcount > 0
            if changed:
                conn.execute("DELETE FROM reports WHERE pub_id=?", (pub_id,))
        if changed:
            self.checkpoint()
        return changed

    def stats(self, chat_id: int, today: str, week_start: str) -> tuple[int, int, int, int]:
        """(gossip today, gossip this week, gossip total, replies total), published only."""
        row = self.conn.execute(
            "SELECT "
            "COALESCE(SUM(kind='gossip' AND day=?1), 0), "
            "COALESCE(SUM(kind='gossip' AND day>=?2 AND day<=?1), 0), "
            "COALESCE(SUM(kind='gossip'), 0), "
            "COALESCE(SUM(kind='reply'), 0) "
            "FROM publications WHERE status='published' AND chat_id=?3",
            (today, week_start, chat_id),
        ).fetchone()
        return (row[0], row[1], row[2], row[3])

    def close(self) -> None:
        try:
            self.checkpoint()
        finally:
            self.conn.close()
