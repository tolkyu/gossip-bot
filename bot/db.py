"""SQLite storage (D2, D7, D16-D18, schema 4). Synchronous: never ``await`` inside ``tx()``.

``GroupDB`` is the only code with tenant SQL: every statement on a tenant table names
``group_id`` in its WHERE clause or INSERT column list (R85, B7). ``Database`` owns the
connection, the migration and cross-group maintenance.
"""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from bot import logs

SCHEMA_VERSION = 4
BACKUP_MAX_AGE = 14 * 86400  # B4: our own .bak-v* files are deleted once this old
_DAY = "day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"
_DAY_COL = f"day TEXT NOT NULL CHECK ({_DAY})"
SCHEMA_V1 = f"""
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
# Release 1.1 (R68): ADD COLUMN with a constant default is the only CHECK-bearing change SQLite
# allows in place; the CHECKs are verified against existing rows.
MIGRATION_1_2 = (
    "ALTER TABLE publications ADD COLUMN format TEXT NOT NULL DEFAULT 'gossip' "
    "CHECK (format IN ('gossip', 'confession', 'poll') AND (kind = 'gossip' OR format = 'gossip'))",
    "ALTER TABLE publications ADD COLUMN delete_at INTEGER "
    "CHECK (delete_at IS NULL OR (delete_at > 0 AND status IN ('pending', 'published')))",
    "CREATE INDEX publications_due ON publications (delete_at) WHERE delete_at IS NOT NULL",
)
# Release 1.2 (R76): last run per bot job (period key) and per-job "enabled since" baselines.
MIGRATION_2_3 = (
    "CREATE TABLE bot_runs ("
    "job TEXT PRIMARY KEY CHECK (length(job) BETWEEN 1 AND 32), "
    "period TEXT NOT NULL CHECK (length(period) BETWEEN 1 AND 32)"
    ") STRICT, WITHOUT ROWID",
)
# Release 2.0 (R85-R88): one row per group; tenant tables carry group_id. docs/MULTITENANT.md s1.
SCHEMA_V4 = f"""
CREATE TABLE groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id INTEGER NOT NULL UNIQUE CHECK (chat_id < 0),
  token TEXT NOT NULL UNIQUE CHECK (length(token) = 20 AND token NOT GLOB '*[^0-9a-f]*'),
  scope TEXT NOT NULL UNIQUE CHECK (length(scope) BETWEEN 1 AND 24),
  title TEXT NOT NULL DEFAULT '' CHECK (length(title) <= 64),
  status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'inactive')),
  legacy INTEGER NOT NULL DEFAULT 0 CHECK (legacy IN (0, 1)),
  next_number INTEGER NOT NULL DEFAULT 1 CHECK (next_number >= 1),
  registered TEXT NOT NULL CHECK (registered GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  changed_at INTEGER NOT NULL CHECK (changed_at >= 0),
  welcome INTEGER NOT NULL DEFAULT 0 CHECK (welcome IN (0, 1, 2)),
  welcome_at INTEGER
) STRICT;
CREATE UNIQUE INDEX groups_legacy ON groups (legacy) WHERE legacy = 1;
CREATE TABLE members (
  key TEXT PRIMARY KEY CHECK (length(key) = 64),
  group_id INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
CREATE INDEX members_group ON members (group_id);
CREATE TABLE publications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL REFERENCES groups (id),
  number INTEGER NOT NULL CHECK (number >= 1),
  chat_id INTEGER NOT NULL CHECK (chat_id < 0),
  kind TEXT NOT NULL CHECK (kind IN ('gossip', 'reply')),
  parent_id INTEGER,
  message_id INTEGER CHECK (message_id > 0),
  owner_hash TEXT CHECK (owner_hash IS NULL OR length(owner_hash) = 64),
  status TEXT NOT NULL CHECK (status IN ('pending', 'published', 'failed', 'unknown', 'deleted')),
  {_DAY_COL},
  format TEXT NOT NULL DEFAULT 'gossip' CHECK (format IN ('gossip', 'confession', 'poll')),
  delete_at INTEGER,
  UNIQUE (group_id, number),
  UNIQUE (group_id, id),
  FOREIGN KEY (group_id, parent_id) REFERENCES publications (group_id, id),
  CHECK ((kind = 'gossip') = (parent_id IS NULL) AND (kind = 'gossip' OR format = 'gossip')),
  CHECK (status <> 'published' OR (owner_hash IS NOT NULL AND message_id IS NOT NULL)),
  CHECK (status NOT IN ('failed', 'unknown', 'deleted') OR owner_hash IS NULL),
  CHECK (status NOT IN ('pending', 'failed', 'unknown') OR message_id IS NULL),
  CHECK (delete_at IS NULL OR (delete_at > 0 AND status IN ('pending', 'published')))
) STRICT;
CREATE UNIQUE INDEX publications_msg ON publications (chat_id, message_id)
  WHERE message_id IS NOT NULL;
CREATE INDEX publications_stats ON publications (group_id, kind, day) WHERE status = 'published';
CREATE INDEX publications_pending ON publications (id) WHERE status = 'pending';
CREATE INDEX publications_due ON publications (delete_at) WHERE delete_at IS NOT NULL;
CREATE TABLE reports (
  group_id INTEGER NOT NULL,
  pub_id INTEGER NOT NULL,
  reporter_hash TEXT NOT NULL CHECK (length(reporter_hash) = 64),
  status TEXT NOT NULL CHECK (status IN ('open', 'dismissed')),
  PRIMARY KEY (pub_id, reporter_hash),
  FOREIGN KEY (group_id, pub_id) REFERENCES publications (group_id, id)
) STRICT, WITHOUT ROWID;
CREATE INDEX reports_open ON reports (pub_id) WHERE status = 'open';
CREATE TABLE quota (
  key TEXT PRIMARY KEY CHECK (length(key) = 64),
  group_id INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE,
  {_DAY_COL},
  count INTEGER NOT NULL CHECK (count >= 0)
) STRICT, WITHOUT ROWID;
CREATE INDEX quota_day ON quota (day);
CREATE TABLE bot_runs (
  group_id INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE,
  job TEXT NOT NULL CHECK (length(job) BETWEEN 1 AND 32),
  period TEXT NOT NULL CHECK (length(period) BETWEEN 1 AND 32),
  PRIMARY KEY (group_id, job)
) STRICT, WITHOUT ROWID;
"""
OLD_INDEXES = (
    "publications_msg",
    "publications_stats",
    "publications_pending",
    "publications_due",
    "quota_day",
    "reports_open",
)
OLD_TABLES = ("reports", "publications", "quota", "bot_runs")
# Names of the migration steps inside the transaction, in order (tests inject a failure after each).
MIGRATION_STEPS = (
    "legacy_steps",
    "pending",
    "sequence_read",
    "rename",
    "schema",
    "groups",
    "publications",
    "reports",
    "numbers",
    "sequence_write",
    "quota",
    "bot_runs",
    "drop_old",
    "foreign_keys",
    "version",
)
_BACKUP_NAME = re.compile(r"\.bak-v[0-9]+(\.[2-5])?")
BACKUP_SLOTS = 5  # .bak-vN, .bak-vN.2 ... .bak-vN.5 (a killed migration may leave one behind)


def _after_step(name: str) -> None:
    """Hook called after every migration step; tests replace it to inject failures."""


class SchemaError(Exception):
    """Database file has an unsupported schema version."""


class BackupError(Exception):
    """The pre-migration backup could not be written or already exists (R88)."""


def purge_backups(path: str, now: float, max_age: float = BACKUP_MAX_AGE) -> int:
    """Delete our own ``<db>.bak-v*`` files older than ``max_age`` by mtime (B4)."""
    if path == ":memory:":
        return 0
    full = os.path.abspath(path)
    folder, base = os.path.split(full)
    removed = 0
    for name in os.listdir(folder):
        if not name.startswith(base) or not _BACKUP_NAME.fullmatch(name[len(base) :]):
            continue
        target = os.path.join(folder, name)
        try:
            if os.path.islink(target) or not os.path.isfile(target):
                continue
            if now - os.path.getmtime(target) >= max_age:
                os.remove(target)
                removed += 1
                logs.event("backup_deleted")
        except OSError as exc:
            logs.event("backup_delete_failed", exc=type(exc).__name__)
    return removed


def _local_day(now: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(now, tz).date().isoformat()


def migrate_3_to_4(conn: sqlite3.Connection, legacy_chat: int | None, today: str, now: int) -> None:
    """Schema 3 -> 4 inside the caller's transaction (docs/MULTITENANT.md s2, step 4)."""
    conn.execute(
        "UPDATE publications SET status='unknown', owner_hash=NULL, delete_at=NULL "
        "WHERE status='pending'"
    )
    _after_step("pending")
    chats = [
        r[0]
        for r in conn.execute(
            "SELECT chat_id FROM publications GROUP BY chat_id ORDER BY MIN(id)"
        ).fetchall()
    ]
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='publications'").fetchone()
    old_seq = row[0] if row else 0
    _after_step("sequence_read")
    for table in OLD_TABLES:
        conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
    for index in OLD_INDEXES:
        conn.execute(f"DROP INDEX {index}")
    _after_step("rename")
    for stmt in SCHEMA_V4.split(";\n"):
        if stmt.strip():
            conn.execute(stmt)
    _after_step("schema")
    if legacy_chat is not None and legacy_chat not in chats:
        chats.append(legacy_chat)
    legacy = legacy_chat if legacy_chat is not None else (chats[0] if len(chats) == 1 else None)
    for chat in chats:
        conn.execute(
            "INSERT INTO groups (chat_id, token, scope, status, legacy, registered, changed_at, "
            "welcome) VALUES (?, ?, ?, 'pending', ?, ?, ?, 0)",
            (chat, secrets.token_hex(10), str(chat), int(chat == legacy), today, now),
        )
    _after_step("groups")
    conn.execute(
        "INSERT INTO publications (id, group_id, number, chat_id, kind, parent_id, message_id, "
        "owner_hash, status, day, format, delete_at) "
        "SELECT o.id, g.id, o.id, o.chat_id, o.kind, o.parent_id, o.message_id, o.owner_hash, "
        "o.status, o.day, o.format, o.delete_at "
        "FROM publications_old o JOIN groups g ON g.chat_id = o.chat_id ORDER BY o.id"
    )
    _after_step("publications")
    conn.execute(
        "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
        "SELECT p.group_id, r.pub_id, r.reporter_hash, r.status "
        "FROM reports_old r JOIN publications p ON p.id = r.pub_id"
    )
    _after_step("reports")
    conn.execute(
        "UPDATE groups SET next_number = COALESCE("
        "(SELECT MAX(number) FROM publications p WHERE p.group_id = groups.id), 0) + 1"
    )
    _after_step("numbers")
    updated = conn.execute(
        "UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name='publications'", (old_seq,)
    ).rowcount
    if not updated and old_seq:
        conn.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES ('publications', ?)", (old_seq,)
        )
    _after_step("sequence_write")
    target = conn.execute("SELECT id FROM groups WHERE legacy = 1").fetchone()
    if target is not None:
        conn.execute(
            "INSERT INTO quota (key, group_id, day, count) "
            "SELECT key, ?, day, count FROM quota_old",
            (target[0],),
        )
    _after_step("quota")
    if target is not None:
        conn.execute(
            "INSERT INTO bot_runs (group_id, job, period) SELECT ?, job, period FROM bot_runs_old",
            (target[0],),
        )
    _after_step("bot_runs")
    for table in OLD_TABLES:
        conn.execute(f"DROP TABLE {table}_old")
    _after_step("drop_old")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise sqlite3.IntegrityError("foreign_key_check")
    _after_step("foreign_keys")
    conn.execute("PRAGMA user_version=4")
    _after_step("version")


class Database:
    def __init__(
        self,
        path: str,
        legacy_chat: int | None = None,
        now: Callable[[], float] = time.time,
        tz: ZoneInfo | None = None,
    ) -> None:
        self.path = path
        self._legacy_chat = legacy_chat
        self._now = now
        self._tz = tz or ZoneInfo("Europe/Kyiv")
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, mode=0o700, exist_ok=True)
        if path != ":memory:" and not os.path.exists(path):
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        self.conn = sqlite3.connect(path, isolation_level=None)
        try:
            self._configure()
            self._init_schema()
            purge_backups(path, self._now())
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
                for stmt in SCHEMA_V4.split(";\n"):
                    if stmt.strip():
                        self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version in (1, 2, 3) and tables > 0:
            self._upgrade(version)
        elif version != SCHEMA_VERSION:
            raise SchemaError

    # --- migration 1/2/3 -> 4 (R88) --------------------------------------
    def _backup(self, old: int) -> str | None:
        """Consistent copy next to the file; never overwrites; None for :memory:.

        Uses the first free of ``.bak-vN``, ``.bak-vN.2`` ... ``.bak-vN.5``; all taken: refuse.
        """
        if self.path == ":memory:":
            return None
        base = f"{self.path}.bak-v{old}"
        for slot in range(1, BACKUP_SLOTS + 1):
            target = base if slot == 1 else f"{base}.{slot}"
            try:
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except OSError:
                if os.path.lexists(target):
                    continue  # taken (file, directory or link): never touch it
                raise BackupError from None
            break
        else:
            raise BackupError
        os.close(fd)
        try:
            self.conn.execute("VACUUM INTO ?", (target,))
        except BaseException:
            os.remove(target)
            raise
        return target

    def _upgrade(self, old: int) -> None:
        backup = self._backup(old)
        now = int(self._now())
        today = _local_day(now, self._tz)
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with self.tx():
                if old == 1:
                    self._migrate_1_2()
                if old <= 2:
                    self._migrate_2_3()
                _after_step("legacy_steps")
                migrate_3_to_4(self.conn, self._legacy_chat, today, now)
        except BaseException:
            if backup is not None:
                os.remove(backup)  # ours: the original is intact, the copy is only a copy
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")
            if self.conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise sqlite3.OperationalError("foreign_keys")
        self.checkpoint()

    def _migrate_1_2(self) -> None:
        """Run inside the caller's transaction: user_version rolls back with the DDL (R68)."""
        for stmt in MIGRATION_1_2:
            self.conn.execute(stmt)
        self.conn.execute("PRAGMA user_version=2")

    def _migrate_2_3(self) -> None:
        """Same rules as 1 -> 2: inside the caller's transaction, version rolls back with DDL."""
        for stmt in MIGRATION_2_3:
            self.conn.execute(stmt)
        self.conn.execute("PRAGMA user_version=3")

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
        """pending -> unknown after a crash or restart (also the first write: takes the lock).

        Cross-group by design: every group's pending rows are ambiguous after a restart.
        """
        with self.tx():
            cur = self.conn.execute(
                "UPDATE publications SET status='unknown', owner_hash=NULL, delete_at=NULL "
                "WHERE status='pending'"
            )
        self.checkpoint()
        return cur.rowcount

    def purge(self, today: str) -> int:
        """Quota rows of past days, all groups (D17)."""
        with self.tx():
            cur = self.conn.execute("DELETE FROM quota WHERE day < ?", (today,))
        if cur.rowcount:
            self.checkpoint()
        return cur.rowcount

    def close(self) -> None:
        try:
            self.checkpoint()
        finally:
            self.conn.close()


@dataclass(frozen=True)
class Reserved:
    number: int
    chat_id: int
    parent_message_id: int | None
    purged: bool


@dataclass(frozen=True)
class OwnedRow:
    number: int
    day: str
    message_id: int
    owner_hash: str
    kind: str
    format: str
    delete_at: int | None
    chat_id: int


class GroupDB:
    """All tenant SQL of one group. No method takes a group argument: it is fixed here (R85).

    Publications are addressed by their public ``number``; the internal ``id`` never leaves.
    Where a row is looked up for acting on it, the row's ``chat_id`` must equal the group's
    current ``chat_id`` (D33), enforced by the join on ``groups``.
    """

    def __init__(self, db: Database, group_id: int) -> None:
        self._db = db
        self.group_id = group_id

    def checkpoint(self) -> None:
        self._db.checkpoint()

    # --- publishing ------------------------------------------------------
    def reserve(
        self,
        *,
        kind: str,
        parent_number: int | None,
        day: str,
        fmt: str,
        delete_at: int | None,
        qkey: str,
        daily_limit: int,
        owner_of: Callable[[int], str],
    ) -> Reserved | str:
        """One transaction: parent check, quota, number, pending row. Refusal: "parent"|"daily"."""
        gid = self.group_id
        with self._db.tx() as conn:
            chat = conn.execute("SELECT chat_id FROM groups WHERE id=?", (gid,)).fetchone()
            if chat is None:
                return "parent"
            parent_id = parent_mid = None
            if kind == "reply":
                parent = conn.execute(
                    "SELECT id, message_id FROM publications "
                    "WHERE group_id=? AND number=? AND chat_id=? AND status='published'",
                    (gid, parent_number, chat[0]),
                ).fetchone()
                if parent is None:
                    return "parent"
                parent_id, parent_mid = parent
            row = conn.execute(
                "SELECT count FROM quota WHERE key=? AND group_id=?", (qkey, gid)
            ).fetchone()
            if (row[0] if row else 0) >= daily_limit:
                return "daily"
            conn.execute(
                "INSERT INTO quota (key, group_id, day, count) VALUES (?, ?, ?, 1) "
                "ON CONFLICT (key) DO UPDATE SET count = count + 1",
                (qkey, gid, day),
            )
            number = conn.execute(
                "UPDATE groups SET next_number = next_number + 1 WHERE id=? "
                "RETURNING next_number - 1",
                (gid,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO publications (group_id, number, chat_id, kind, parent_id, owner_hash, "
                "status, day, format, delete_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (gid, number, chat[0], kind, parent_id, owner_of(number), day, fmt, delete_at),
            )
            purged = conn.execute(
                "DELETE FROM quota WHERE group_id=? AND day < ?", (gid, day)
            ).rowcount
        return Reserved(number, chat[0], parent_mid, purged > 0)

    def finalize_published(self, number: int, message_id: int) -> None:
        with self._db.tx() as conn:
            conn.execute(
                "UPDATE publications SET status='published', message_id=? "
                "WHERE group_id=? AND number=? AND status='pending'",
                (message_id, self.group_id, number),
            )

    def finalize_unknown(self, number: int) -> None:
        with self._db.tx() as conn:
            conn.execute(
                "UPDATE publications SET status='unknown', owner_hash=NULL, delete_at=NULL "
                "WHERE group_id=? AND number=? AND status='pending'",
                (self.group_id, number),
            )
        self._db.checkpoint()

    def finalize_failed(self, number: int, qkey: str) -> None:
        """Definite failure: mark failed, refund one quota unit."""
        gid = self.group_id
        with self._db.tx() as conn:
            conn.execute(
                "UPDATE publications SET status='failed', owner_hash=NULL, delete_at=NULL "
                "WHERE group_id=? AND number=? AND status='pending'",
                (gid, number),
            )
            conn.execute(
                "UPDATE quota SET count = count - 1 WHERE key=? AND group_id=? AND count > 0",
                (qkey, gid),
            )
            conn.execute("DELETE FROM quota WHERE key=? AND group_id=? AND count = 0", (qkey, gid))
        self._db.checkpoint()

    # --- lookups ---------------------------------------------------------
    def get_pub(self, number: int) -> tuple[str, int | None] | None:
        """(status, message_id) of a publication sent to the group's current chat, else None."""
        row = self._db.conn.execute(
            "SELECT p.status, p.message_id FROM publications p "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.number=?",
            (self.group_id, number),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def owned_rows(self) -> list[OwnedRow]:
        """Published rows of the group (current chat only), newest first, with owner hash."""
        rows = self._db.conn.execute(
            "SELECT p.number, p.day, p.message_id, p.owner_hash, p.kind, p.format, p.delete_at, "
            "p.chat_id FROM publications p "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.status='published' ORDER BY p.number DESC",
            (self.group_id,),
        ).fetchall()
        return [OwnedRow(*r) for r in rows]

    def owned_published(self, number: int) -> tuple[int, str] | None:
        """(message_id, owner_hash) of a published row of the current chat, else None."""
        row = self._db.conn.execute(
            "SELECT p.message_id, p.owner_hash FROM publications p "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.number=? AND p.status='published'",
            (self.group_id, number),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def mark_deleted(
        self, number: int, statuses: tuple[str, ...], owner: str | None = None
    ) -> bool:
        """Status-guarded deletion; closes the publication's reports. True if it changed."""
        sql = (
            "UPDATE publications SET status='deleted', owner_hash=NULL, delete_at=NULL "
            "WHERE group_id=? AND number=? AND status IN (?, ?)"
        )
        args: list[object] = [self.group_id, number, statuses[0], statuses[-1]]
        if owner is not None:
            sql += " AND owner_hash=?"
            args.append(owner)
        with self._db.tx() as conn:
            rows = conn.execute(sql + " RETURNING id", args).fetchall()
            if rows:
                conn.execute(
                    "DELETE FROM reports WHERE group_id=? AND pub_id=?", (self.group_id, rows[0][0])
                )
        if rows:
            self._db.checkpoint()
        return bool(rows)

    # --- statistics and digest ------------------------------------------
    def stats(self, today: str, week_start: str) -> tuple[int, int, int, int]:
        """(gossip today, gossip this week, gossip total, replies total), published only."""
        row = self._db.conn.execute(
            "SELECT "
            "COALESCE(SUM(p.kind='gossip' AND p.day=?1), 0), "
            "COALESCE(SUM(p.kind='gossip' AND p.day>=?2 AND p.day<=?1), 0), "
            "COALESCE(SUM(p.kind='gossip'), 0), "
            "COALESCE(SUM(p.kind='reply'), 0) "
            "FROM publications p JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=?3 AND p.status='published'",
            (today, week_start, self.group_id),
        ).fetchone()
        return (row[0], row[1], row[2], row[3])

    def format_totals(self) -> tuple[int, int]:
        """(confessions, polls) published in total (R69)."""
        row = self._db.conn.execute(
            "SELECT COALESCE(SUM(p.format='confession'), 0), COALESCE(SUM(p.format='poll'), 0) "
            "FROM publications p JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.status='published'",
            (self.group_id,),
        ).fetchone()
        return (row[0], row[1])

    def week_counts(self, start: str, end: str) -> tuple[int, int, int, int]:
        """(gossip, confessions, polls, replies) published between two days inclusive (R70)."""
        row = self._db.conn.execute(
            "SELECT COALESCE(SUM(p.kind='gossip' AND p.format='gossip'), 0), "
            "COALESCE(SUM(p.format='confession'), 0), COALESCE(SUM(p.format='poll'), 0), "
            "COALESCE(SUM(p.kind='reply'), 0) FROM publications p "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.status='published' AND p.day>=? AND p.day<=?",
            (self.group_id, start, end),
        ).fetchone()
        return (row[0], row[1], row[2], row[3])

    def week_links(self, start: str, end: str, limit: int) -> list[tuple[int, int]]:
        """(number, message_id) of the newest published, non-disappearing posts of the period."""
        rows = self._db.conn.execute(
            "SELECT p.number, p.message_id FROM publications p "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.status='published' AND p.day>=? AND p.day<=? "
            "AND p.delete_at IS NULL ORDER BY p.number DESC LIMIT ?",
            (self.group_id, start, end, limit),
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def due(self, now: int, limit: int) -> list[tuple[int, int]]:
        """(number, message_id) of published rows whose delete_at has passed, oldest first."""
        rows = self._db.conn.execute(
            "SELECT p.number, p.message_id FROM publications p "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.status='published' "
            "AND p.delete_at IS NOT NULL AND p.delete_at <= ? "
            "ORDER BY p.delete_at, p.number LIMIT ?",
            (self.group_id, now, limit),
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    # --- bot jobs (R73) --------------------------------------------------
    def get_run(self, job: str) -> str | None:
        row = self._db.conn.execute(
            "SELECT period FROM bot_runs WHERE group_id=? AND job=?", (self.group_id, job)
        ).fetchone()
        return row[0] if row else None

    def put_run_if_absent(self, job: str, period: str) -> None:
        with self._db.tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO bot_runs (group_id, job, period) VALUES (?, ?, ?)",
                (self.group_id, job, period),
            )

    def drop_run(self, job: str) -> None:
        with self._db.tx() as conn:
            conn.execute("DELETE FROM bot_runs WHERE group_id=? AND job=?", (self.group_id, job))

    def claim_run(self, job: str, period: str, needs: str | None = None) -> bool:
        """Atomically record a bot-job run BEFORE it is sent (R73); True only for the winner.

        ``needs`` names a job whose recorded period must equal ``period`` (closing after opening).
        """
        gid = self.group_id
        with self._db.tx() as conn:
            if needs is not None:
                row = conn.execute(
                    "SELECT period FROM bot_runs WHERE group_id=? AND job=?", (gid, needs)
                ).fetchone()
                if row is None or row[0] != period:
                    return False
            cur = conn.execute(
                "INSERT INTO bot_runs (group_id, job, period) VALUES (?1, ?2, ?3) "
                "ON CONFLICT (group_id, job) DO UPDATE SET period=excluded.period "
                "WHERE bot_runs.period < excluded.period",
                (gid, job, period),
            )
            return cur.rowcount > 0

    # --- reports (D11) ---------------------------------------------------
    def add_report(
        self, number: int, rhash: str, rqkey: str, day: str, daily_limit: int
    ) -> tuple[str, bool, str, int | None]:
        """(outcome, was_first, pub status, message_id); outcome added|already|limit|gone."""
        gid = self.group_id
        with self._db.tx() as conn:
            pub = conn.execute(
                "SELECT p.id, p.status, p.message_id FROM publications p "
                "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
                "WHERE p.group_id=? AND p.number=?",
                (gid, number),
            ).fetchone()
            if pub is None or pub[1] not in ("published", "unknown"):
                return ("gone", False, "", None)
            pid = pub[0]
            if conn.execute(
                "SELECT 1 FROM reports WHERE group_id=? AND pub_id=? AND reporter_hash=?",
                (gid, pid, rhash),
            ).fetchone():
                return ("already", False, pub[1], pub[2])
            row = conn.execute(
                "SELECT count FROM quota WHERE key=? AND group_id=?", (rqkey, gid)
            ).fetchone()
            if (row[0] if row else 0) >= daily_limit:
                return ("limit", False, pub[1], pub[2])
            was_first = (
                conn.execute(
                    "SELECT 1 FROM reports WHERE group_id=? AND pub_id=? AND status='open'",
                    (gid, pid),
                ).fetchone()
                is None
            )
            conn.execute(
                "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
                "VALUES (?, ?, ?, 'open')",
                (gid, pid, rhash),
            )
            conn.execute(
                "INSERT INTO quota (key, group_id, day, count) VALUES (?, ?, ?, 1) "
                "ON CONFLICT (key) DO UPDATE SET count = count + 1",
                (rqkey, gid, day),
            )
        return ("added", was_first, pub[1], pub[2])

    def open_reports(self, cap: int) -> list[tuple[int, int, str, int | None]]:
        """(number, report count, status, message_id), oldest first, capped."""
        rows = self._db.conn.execute(
            "SELECT p.number, COUNT(*), p.status, p.message_id FROM reports r "
            "JOIN publications p ON p.id = r.pub_id AND p.group_id = r.group_id "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE r.group_id=? AND r.status='open' "
            "GROUP BY p.number ORDER BY p.number LIMIT ?",
            (self.group_id, cap),
        ).fetchall()
        return [(r[0], r[1], r[2], r[3]) for r in rows]

    def open_count(self) -> int:
        """Number of publications that still have open reports (uncapped)."""
        row = self._db.conn.execute(
            "SELECT COUNT(DISTINCT r.pub_id) FROM reports r "
            "JOIN publications p ON p.id = r.pub_id AND p.group_id = r.group_id "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE r.group_id=? AND r.status='open'",
            (self.group_id,),
        ).fetchone()
        return int(row[0])

    def has_open(self, number: int) -> tuple[str, int | None] | None:
        """(status, message_id) of a publication that still has open reports."""
        row = self._db.conn.execute(
            "SELECT p.status, p.message_id FROM publications p "
            "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
            "WHERE p.group_id=? AND p.number=? AND EXISTS ("
            "SELECT 1 FROM reports r WHERE r.group_id=p.group_id AND r.pub_id=p.id "
            "AND r.status='open')",
            (self.group_id, number),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def dismiss(self, number: int) -> bool:
        with self._db.tx() as conn:
            return (
                conn.execute(
                    "UPDATE reports SET status='dismissed' WHERE group_id=? AND status='open' "
                    "AND pub_id=(SELECT id FROM publications WHERE group_id=? AND number=?)",
                    (self.group_id, self.group_id, number),
                ).rowcount
                > 0
            )
