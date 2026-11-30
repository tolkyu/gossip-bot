"""Group rows and the per-group context (R85-R87). Cross-group SQL on ``groups`` lives here.

``GroupContext`` is what every handler, limit, list, report, publish and job works with; it can
only be built for one concrete ``Group`` row, and its ``db`` is a ``GroupDB`` bound to that row.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING

from bot import limits, logs
from bot.db import Database, GroupDB

if TYPE_CHECKING:
    from aiogram.types import ChatMember

    from bot.handlers import AppContext

MAX_ACTIVE = 100  # R90
MAX_ROWS = 500  # D35: beyond it the bot leaves and stores nothing
PURGE_AFTER = 30 * 86400  # D35: empty inactive rows
PENDING_PURGE_AFTER = 7 * 86400  # D37-2: pending rows that never became useful
MAX_REGISTRATIONS_PER_DAY = 20  # D37-2
EVICT_AGE_DAYS = 7  # D35 B5
TITLE_MAX = 64
GROUP_TYPES = ("group", "supergroup")
SUPERGROUP_PREFIX = "-100"
MIN_CHAT_ID = -(10**13)


@dataclass(frozen=True, slots=True)
class Group:
    id: int
    chat_id: int
    token: str
    scope: str
    title: str
    status: str
    legacy: bool
    registered: str


class GroupRuntime:
    """In-memory state of one group (R85): nothing here survives a restart."""

    def __init__(self) -> None:
        self.halted = False
        self.flood_until = 0.0  # monotonic; Telegram rate-limited this group until then
        self.cooldowns = limits.Cooldowns()
        self.ttl_backoff: dict[int, tuple[float, float]] = {}  # number -> (due, delay)
        self.dirty = False  # a my_chat_member update or a failed call asks for a live read


@dataclass(frozen=True)
class GroupContext:
    app: AppContext
    group: Group
    db: GroupDB
    rt: GroupRuntime = field(compare=False)

    @classmethod
    def for_system(cls, app: AppContext, group: Group) -> GroupContext:
        """Context for code that acts on its own (jobs, TTL, single-group handlers)."""
        return cls(app, group, GroupDB(app.db, group.id), app.runtime(group.id))

    def fresh(self) -> Group | None:
        """The group row as it is now (status and chat id may have changed since entry)."""
        return get(self.app.db, self.group.id)

    def moved(self) -> bool:
        """True once the row left this context's chat or stopped being active (migration,
        removal, demotion): system loops must stop acting on the old chat id (D33)."""
        row = self.fresh()
        return row is None or row.chat_id != self.group.chat_id or row.status != "active"

    # Keys bound to this group's scope (R87).
    def owner_key(self, number: int, uid: int) -> str:
        return limits.owner_key(self.app.settings.secret, self.group.scope, number, uid)

    def quota_key(self, day: str, uid: int) -> str:
        return limits.quota_key(self.app.settings.secret, self.group.scope, day, uid)

    def report_key(self, number: int, uid: int) -> str:
        return limits.report_key(self.app.settings.secret, self.group.scope, number, uid)

    def rquota_key(self, day: str, uid: int) -> str:
        return limits.rquota_key(self.app.settings.secret, self.group.scope, day, uid)


def _group(row: sqlite3.Row | tuple | None) -> Group | None:
    if row is None:
        return None
    return Group(row[0], row[1], row[2], row[3], row[4], row[5], bool(row[6]), row[7])


def get(db: Database, group_id: int) -> Group | None:
    row = db.conn.execute(
        "SELECT id, chat_id, token, scope, title, status, legacy, registered "
        "FROM groups WHERE id=?",
        (group_id,),
    ).fetchone()
    return _group(row)


def by_chat(db: Database, chat_id: int) -> Group | None:
    row = db.conn.execute(
        "SELECT id, chat_id, token, scope, title, status, legacy, registered "
        "FROM groups WHERE chat_id=?",
        (chat_id,),
    ).fetchone()
    return _group(row)


def legacy(db: Database) -> Group | None:
    row = db.conn.execute(
        "SELECT id, chat_id, token, scope, title, status, legacy, registered "
        "FROM groups WHERE legacy=1"
    ).fetchone()
    return _group(row)


def active(db: Database) -> list[Group]:
    rows = db.conn.execute(
        "SELECT id, chat_id, token, scope, title, status, legacy, registered "
        "FROM groups WHERE status='active' ORDER BY id"
    ).fetchall()
    return [g for g in map(_group, rows) if g is not None]


def by_token(db: Database, token: str) -> Group | None:
    row = db.conn.execute(
        "SELECT id, chat_id, token, scope, title, status, legacy, registered "
        "FROM groups WHERE token=?",
        (token,),
    ).fetchone()
    return _group(row)


def primary(db: Database, chat_id: int | None) -> Group | None:
    """The one group in use before S3: the legacy row, else the row of GROUP_CHAT_ID."""
    found = legacy(db)
    if found is None and chat_id is not None:
        found = by_chat(db, chat_id)
    return found


def ensure_legacy(db: Database, chat_id: int, today: str, now: int) -> Group:
    """Startup: make sure the group of GROUP_CHAT_ID exists (R88); ignored once a row exists."""
    found = primary(db, chat_id)
    if found is not None:
        return found
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO groups (chat_id, token, scope, status, legacy, registered, changed_at) "
            "VALUES (?, ?, ?, 'pending', 1, ?, ?)",
            (chat_id, secrets.token_hex(10), str(chat_id), today, now),
        )
    created = by_chat(db, chat_id)
    assert created is not None
    return created


def set_status(db: Database, group_id: int, status: str, now: int) -> None:
    with db.tx() as conn:
        conn.execute(
            "UPDATE groups SET status=?, changed_at=? WHERE id=? AND status<>?",
            (status, now, group_id, status),
        )


# --- registration and the status machine (R77, R78, R89-R91) -------------------------------
def valid_chat_id(chat_id: int) -> bool:
    return MIN_CHAT_ID <= chat_id < 0


def clean_title(raw: str | None) -> str:
    """Untrusted text (R84): plain, one line, no control or bidi characters, 64 characters."""
    out: list[str] = []
    for ch in raw or "":
        cat = unicodedata.category(ch)
        if cat == "Zs" or ch in "\t\n\r\x0b\x0c":
            out.append(" ")
        elif cat[0] in "CZ":  # Cc Cf (bidi, zero width) Cs Co Cn Zl Zp
            continue
        else:
            out.append(ch)
    return " ".join("".join(out).split())[:TITLE_MAX].strip()


def want(member: ChatMember) -> str:
    """Status a ChatMember of the bot asks for (docs/MULTITENANT.md s4)."""
    status = member.status
    if status in ("left", "kicked"):
        return "inactive"
    if status == "creator":
        return "active"
    if status == "administrator":
        return "active" if getattr(member, "can_delete_messages", False) else "pending"
    return "pending"


def count_rows(db: Database) -> int:
    return int(db.conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0])


def count_registered(db: Database, day: str) -> int:
    row = db.conn.execute("SELECT COUNT(*) FROM groups WHERE registered=?", (day,))
    return int(row.fetchone()[0])


def count_active(db: Database) -> int:
    return int(db.conn.execute("SELECT COUNT(*) FROM groups WHERE status='active'").fetchone()[0])


def register(
    db: Database, chat_id: int, title: str, today: str, now: int
) -> tuple[Group | None, str]:
    """Row for an unknown chat as ``pending`` with the welcome armed. Outcome: created | exists |
    full (row cap, nothing stored). Repeated or concurrent calls never duplicate (UNIQUE)."""
    with db.tx() as conn:
        if conn.execute("SELECT 1 FROM groups WHERE chat_id=?", (chat_id,)).fetchone():
            outcome = "exists"
        elif conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0] >= MAX_ROWS:
            outcome = "full"
        else:
            conn.execute(
                "INSERT INTO groups (chat_id, token, scope, title, status, legacy, registered, "
                "changed_at, welcome) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, 1) "
                "ON CONFLICT (chat_id) DO NOTHING",
                (chat_id, secrets.token_hex(10), secrets.token_hex(10), title, today, now),
            )
            outcome = "created"
    return (by_chat(db, chat_id) if outcome != "full" else None), outcome


def transition(
    db: Database, group_id: int, wanted: str, now: int, max_active: int | None = None
) -> str:
    """Move a row to ``wanted`` with the welcome rules of s4/s6; returns the resulting status.

    Activation beyond ``max_active`` is refused and returns ``capped`` (row unchanged).
    """
    with db.tx() as conn:
        row = conn.execute("SELECT status FROM groups WHERE id=?", (group_id,)).fetchone()
        if row is None:
            return "gone"
        old = row[0]
        if old == wanted:
            return old
        if wanted == "active":
            if count_active(db) >= (MAX_ACTIVE if max_active is None else max_active):
                return "capped"
            welcome = "CASE WHEN status='inactive' OR welcome=1 THEN 2 ELSE welcome END"
        elif wanted == "pending":
            welcome = "1" if old == "inactive" else "CASE WHEN welcome=2 THEN 1 ELSE welcome END"
        else:
            welcome = "0"
        conn.execute(
            f"UPDATE groups SET status=?, changed_at=?, welcome={welcome} WHERE id=?",  # noqa: S608
            (wanted, now, group_id),
        )
    return wanted


def set_title(db: Database, group_id: int, title: str) -> None:
    with db.tx() as conn:
        conn.execute("UPDATE groups SET title=? WHERE id=? AND title<>?", (title, group_id, title))


def evictable(db: Database, today: str) -> Group | None:
    """B5: an active, non-legacy group without publications or members, at least 7 days old."""
    cutoff = (date.fromisoformat(today) - timedelta(days=EVICT_AGE_DAYS)).isoformat()
    row = db.conn.execute(
        "SELECT id, chat_id, token, scope, title, status, legacy, registered FROM groups g "
        "WHERE status='active' AND legacy=0 AND registered <= ? "
        "AND NOT EXISTS (SELECT 1 FROM publications p WHERE p.group_id = g.id) "
        "AND NOT EXISTS (SELECT 1 FROM members m WHERE m.group_id = g.id) "
        "ORDER BY id LIMIT 1",
        (cutoff,),
    ).fetchone()
    return _group(row)


def purge_inactive(db: Database, now: int) -> list[int]:
    """D35: delete inactive rows without any publication after 30 days (members, quota and runs
    cascade). Returns the removed group ids."""
    with db.tx() as conn:
        rows = conn.execute(
            "DELETE FROM groups WHERE status='inactive' AND legacy=0 AND changed_at <= ? "
            "AND NOT EXISTS (SELECT 1 FROM publications p WHERE p.group_id = groups.id) "
            "RETURNING id",
            (now - PURGE_AFTER,),
        ).fetchall()
    if rows:
        db.checkpoint()
    return [r[0] for r in rows]


def purge_pending(db: Database, now: int) -> list[tuple[int, int]]:
    """D37-2: delete pending, non-legacy rows without publications or members that have not changed
    for 7 days. Returns (group id, chat id) pairs: the caller leaves those chats."""
    with db.tx() as conn:
        rows = conn.execute(
            "DELETE FROM groups WHERE status='pending' AND legacy=0 AND changed_at <= ? "
            "AND NOT EXISTS (SELECT 1 FROM publications p WHERE p.group_id = groups.id) "
            "AND NOT EXISTS (SELECT 1 FROM members m WHERE m.group_id = groups.id) "
            "RETURNING id, chat_id",
            (now - PENDING_PURGE_AFTER,),
        ).fetchall()
    if rows:
        db.checkpoint()
    return [(r[0], r[1]) for r in rows]


def all_groups(db: Database) -> list[Group]:
    """Every row, legacy first (startup reconcile order)."""
    rows = db.conn.execute(
        "SELECT id, chat_id, token, scope, title, status, legacy, registered "
        "FROM groups ORDER BY legacy DESC, id"
    ).fetchall()
    return [g for g in map(_group, rows) if g is not None]


# --- supergroup migration (R80) -----------------------------------------------------------
def migrate(db: Database, old: int, new: int, now: int) -> tuple[str, int | None]:
    """Idempotent: move the row of chat ``old`` to ``new``, merging an empty row of ``new``.

    Returns (outcome, group id): moved | merged | noop | invalid | conflict. Only the shape of
    both ids is validated here; Telegram alone creates the three signals (s5).
    """
    if (
        old == new
        or not valid_chat_id(old)
        or not valid_chat_id(new)
        or not str(new).startswith(SUPERGROUP_PREFIX)
    ):
        return "invalid", None
    merged = False
    try:
        with db.tx() as conn:
            row = conn.execute("SELECT id FROM groups WHERE chat_id=?", (old,)).fetchone()
            if row is None:
                return "noop", None
            clash = conn.execute("SELECT id, legacy FROM groups WHERE chat_id=?", (new,)).fetchone()
            if clash is not None:
                conn.execute("DELETE FROM groups WHERE id=?", (clash[0],))  # FK refuses data
                merged = True
            # D37-5: the legacy flag survives a merge, whichever row carried it
            conn.execute(
                "UPDATE groups SET chat_id=?, changed_at=?, legacy=MAX(legacy, ?) WHERE id=?",
                (new, now, int(bool(clash and clash[1])), row[0]),
            )
    except sqlite3.IntegrityError:
        row = db.conn.execute("SELECT id FROM groups WHERE chat_id=?", (old,)).fetchone()
        return "conflict", row[0] if row else None
    return ("merged" if merged else "moved"), row[0]


def handle_migration(app: AppContext, old: int, new: int) -> str:
    """Apply one migration signal and update the in-memory state of the group (s5)."""
    outcome, gid = migrate(app.db, old, new, app.now())
    if gid is not None:
        rt = app.runtime(gid)
        rt.dirty = True  # rights in the new chat are unknown: a live read decides
        rt.halted = outcome == "conflict"  # brief guard until the old row is reconciled
        logs.event("group_migrate_conflict" if outcome == "conflict" else "group_migrated")
    return outcome


# --- connections (R82, D31): HMAC records, written only after a live proof ---------------------
def member_groups(db: Database, keys: list[str]) -> dict[str, int]:
    """key -> group id for the keys that have a record."""
    found: dict[str, int] = {}
    for start in range(0, len(keys), 200):
        chunk = keys[start : start + 200]
        marks = ", ".join("?" for _ in chunk)
        rows = db.conn.execute(
            f"SELECT key, group_id FROM members WHERE key IN ({marks})",  # noqa: S608
            chunk,
        ).fetchall()
        found.update((r[0], r[1]) for r in rows)
    return found


def add_member(db: Database, key: str, group_id: int) -> None:
    with db.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO members (key, group_id) SELECT ?, id FROM groups WHERE id=?",
            (key, group_id),
        )


def drop_member(db: Database, key: str) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM members WHERE key=?", (key,))


# --- jobs fan-out (R85, s6, s9) -----------------------------------------------------------------
WELCOME_DELAY = 60
WELCOME_WINDOW = 86400


def due_global(
    db: Database, now: int, limit: int, skip: tuple[int, ...] = ()
) -> list[tuple[int, int, int, int]]:
    """(group id, number, message_id, chat id) of due disappearing posts of active groups,
    oldest first over all groups (global ordering); ``skip`` names halted or flooded groups."""
    rows = db.conn.execute(
        "SELECT g.id, p.number, p.message_id, g.chat_id FROM publications p "
        "JOIN groups g ON g.id = p.group_id AND g.chat_id = p.chat_id "
        "WHERE g.status='active' AND p.status='published' "
        "AND p.delete_at IS NOT NULL AND p.delete_at <= ? "
        "AND g.id NOT IN (SELECT value FROM json_each(?)) "
        "ORDER BY p.delete_at, g.id, p.number LIMIT ?",
        (now, json.dumps([int(g) for g in skip]), limit),
    ).fetchall()
    return [(r[0], r[1], r[2], r[3]) for r in rows]


def welcome_due(db: Database, now: int) -> list[int]:
    """Active, non-legacy groups whose welcome is armed and settled for 60 s."""
    rows = db.conn.execute(
        "SELECT id FROM groups WHERE status='active' AND legacy=0 AND welcome=2 "
        "AND changed_at <= ? ORDER BY id",
        (now - WELCOME_DELAY,),
    ).fetchall()
    return [r[0] for r in rows]


def claim_welcome(db: Database, group_id: int, now: int) -> bool:
    """At most once per 24 h and never for the legacy group; True only for the winner."""
    with db.tx() as conn:
        return (
            conn.execute(
                "UPDATE groups SET welcome=0, welcome_at=:n WHERE id=:g AND status='active' "
                "AND legacy=0 AND welcome=2 AND changed_at <= :n - :d "
                "AND (welcome_at IS NULL OR welcome_at <= :n - :w)",
                {"n": now, "g": group_id, "d": WELCOME_DELAY, "w": WELCOME_WINDOW},
            ).rowcount
            == 1
        )
