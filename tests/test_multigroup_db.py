"""Release 2.0 slices S1+S2 (R85-R88, D32, D33, D35 B4/B7): schema 4, migration, backup, GroupDB.

Telegram is never involved here; the databases are throwaway files in tmp_path or :memory:.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import logging
import os
import re
import sqlite3
from pathlib import Path

import pytest

from bot import db as dbmod
from bot import groups, limits, texts
from bot.db import (
    BACKUP_MAX_AGE,
    MIGRATION_1_2,
    MIGRATION_2_3,
    MIGRATION_STEPS,
    SCHEMA_V1,
    BackupError,
    Database,
    GroupDB,
    purge_backups,
)
from tests.conftest import ENV, GROUP, USER, Harness

ROOT = Path(__file__).resolve().parent.parent
SECRET = ENV["ANONYMITY_SECRET"].encode()
C1, C2, C3 = -1001111111111, -1002222222222, -1003333333333
DAY = "2026-11-20"
PENDING_HASH = "e" * 63 + "1"  # unique byte pattern: must vanish from the file
KEPT_HASH = "c" * 63 + "2"


# ---------------------------------------------------------------- helpers
def add_group(db: Database, chat: int, *, legacy: int = 0, status: str = "active") -> int:
    token = hashlib.sha256(str(chat).encode()).hexdigest()[:20]
    with db.tx() as conn:
        cur = conn.execute(
            "INSERT INTO groups (chat_id, token, scope, status, legacy, registered, changed_at) "
            "VALUES (?, ?, ?, ?, ?, '2026-11-01', 0)",
            (chat, token, str(chat), status, legacy),
        )
    assert cur.lastrowid is not None
    return cur.lastrowid


def put(db: Database, gid: int, number: int, chat: int, **kw: object) -> int:
    """Raw publication of group ``gid`` with a chosen public number; returns the internal id."""
    cols: dict[str, object] = {
        "kind": "gossip",
        "status": "published",
        "day": DAY,
        "owner_hash": f"{gid:02x}{number:02x}" * 16,
        "message_id": gid * 1000 + number,
        "parent_id": None,
        "format": "gossip",
        "delete_at": None,
    }
    cols.update(kw)
    if cols["status"] in ("unknown", "failed", "deleted"):
        cols["owner_hash"] = None
    if cols["status"] in ("pending", "unknown", "failed"):
        cols["message_id"] = None
    names = ", ".join(["group_id", "number", "chat_id", *cols])
    marks = ", ".join("?" * (len(cols) + 3))
    with db.tx() as conn:
        cur = conn.execute(
            f"INSERT INTO publications ({names}) VALUES ({marks})",  # noqa: S608
            (gid, number, chat, *cols.values()),
        )
    assert cur.lastrowid is not None
    return cur.lastrowid


def report(db: Database, gid: int, pub_id: int, who: str, status: str = "open") -> None:
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO reports (group_id, pub_id, reporter_hash, status) VALUES (?, ?, ?, ?)",
            (gid, pub_id, who * 64, status),
        )


def seed_two(db: Database) -> tuple[int, int]:
    """Two groups with identical numbers 1..4 and different everything else."""
    a, b = add_group(db, C1, legacy=1), add_group(db, C2)
    for gid, chat in ((a, C1), (b, C2)):
        one = put(db, gid, 1, chat)
        put(db, gid, 2, chat, kind="reply", parent_id=one)
        put(db, gid, 3, chat, delete_at=100, format="confession", day="2026-11-21")
        put(db, gid, 4, chat, status="unknown")
        report(db, gid, one, "a" if gid == a else "b")
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO quota (key, group_id, day, count) VALUES (?, ?, ?, 2)",
                (f"{gid:064x}", gid, DAY),
            )
            conn.execute(
                "INSERT INTO bot_runs (group_id, job, period) VALUES (?, 'digest', ?)",
                (gid, f"2026-11-2{gid}"),
            )
            conn.execute("UPDATE groups SET next_number=5 WHERE id=?", (gid,))
    return a, b


@pytest.fixture
def two() -> tuple[Database, int, int]:
    db = Database(":memory:")
    a, b = seed_two(db)
    return db, a, b


# ---------------------------------------------------------------- GroupDB isolation (B7)
def test_get_pub_owned_rows_and_owned_published_are_isolated(two):
    db, a, b = two
    ga, gb = GroupDB(db, a), GroupDB(db, b)
    assert ga.get_pub(1) == ("published", a * 1000 + 1)
    assert gb.get_pub(1) == ("published", b * 1000 + 1)
    assert ga.get_pub(4) == ("unknown", None) and gb.get_pub(99) is None
    rows_a, rows_b = ga.owned_rows(), gb.owned_rows()
    assert [r.number for r in rows_a] == [r.number for r in rows_b] == [3, 2, 1]
    assert {r.message_id for r in rows_a} == {a * 1000 + n for n in (1, 2, 3)}
    assert {r.chat_id for r in rows_a} == {C1} and {r.chat_id for r in rows_b} == {C2}
    assert ga.owned_published(1) == (a * 1000 + 1, f"{a:02x}01" * 16)
    assert gb.owned_published(1) == (b * 1000 + 1, f"{b:02x}01" * 16)
    assert ga.owned_published(4) is None


def test_stats_counts_and_digest_queries_are_isolated(two):
    db, a, b = two
    with db.tx() as conn:  # group b gets an extra gossip: totals must differ
        conn.execute("UPDATE groups SET next_number=6 WHERE id=?", (b,))
    put(db, b, 5, C2, day=DAY)
    ga, gb = GroupDB(db, a), GroupDB(db, b)
    assert ga.stats(DAY, "2026-11-16") == (1, 1, 2, 1)
    assert gb.stats(DAY, "2026-11-16") == (2, 2, 3, 1)
    assert ga.format_totals() == (1, 0) and gb.format_totals() == (1, 0)
    assert ga.week_counts("2026-11-16", "2026-11-22") == (1, 1, 0, 1)
    assert gb.week_counts("2026-11-16", "2026-11-22") == (2, 1, 0, 1)
    assert ga.week_links("2026-11-16", "2026-11-22", 10) == [(2, a * 1000 + 2), (1, a * 1000 + 1)]
    assert [n for n, _ in gb.week_links("2026-11-16", "2026-11-22", 10)] == [5, 2, 1]
    assert ga.due(10**9, 10) == [(3, a * 1000 + 3)] and gb.due(10**9, 10) == [(3, b * 1000 + 3)]
    assert ga.due(99, 10) == []


def test_mark_deleted_touches_only_its_group_and_its_reports(two):
    db, a, b = two
    ga, gb = GroupDB(db, a), GroupDB(db, b)
    assert ga.mark_deleted(1, ("published",), f"{a:02x}01" * 16)
    assert ga.get_pub(1) == ("deleted", a * 1000 + 1) and gb.get_pub(1)[0] == "published"
    assert ga.open_count() == 0 and gb.open_count() == 1  # b's report on number 1 survives
    assert not ga.mark_deleted(1, ("published",))  # status guard
    assert not gb.mark_deleted(2, ("published",), "0" * 64)  # owner guard


def test_reserve_numbering_quota_parent_and_runs_are_isolated(two):
    db, a, b = two
    ga, gb = GroupDB(db, a), GroupDB(db, b)
    put(db, b, 9, C2)  # a parent that only group b has
    kw = dict(day=DAY, fmt="gossip", delete_at=None, daily_limit=3)
    ra = ga.reserve(
        kind="gossip", parent_number=None, qkey="k" * 64, owner_of=lambda n: "1" * 64, **kw
    )
    rb = gb.reserve(
        kind="gossip", parent_number=None, qkey="k" * 64, owner_of=lambda n: "2" * 64, **kw
    )
    assert (ra.number, ra.chat_id) == (5, C1) and (rb.number, rb.chat_id) == (5, C2)
    # same quota key text in two groups never shares a counter (rows are keyed per group too)
    assert db.conn.execute("SELECT count(*) FROM quota WHERE key=?", ("k" * 64,)).fetchone()[0] == 1
    assert ga.reserve(kind="reply", parent_number=9, qkey="z" * 64, owner_of=str, **kw) == "parent"
    ok = gb.reserve(kind="reply", parent_number=9, qkey="z" * 64, owner_of=lambda n: "3" * 64, **kw)
    assert ok.parent_message_id == b * 1000 + 9
    full = dict(kw, daily_limit=1)
    assert (
        ga.reserve(kind="gossip", parent_number=None, qkey="k" * 64, owner_of=str, **full)
        == "daily"
    )
    ga.finalize_published(5, 777)
    assert ga.get_pub(5) == ("published", 777) and gb.get_pub(5) == ("pending", None)
    gb.finalize_failed(5, "k" * 64)
    assert gb.get_pub(5) == ("failed", None) and ga.get_pub(5)[0] == "published"
    assert db.conn.execute("SELECT count(*) FROM quota WHERE key=?", ("k" * 64,)).fetchone()[0] == 1
    ga.finalize_unknown(5)  # status guard: published stays published
    assert ga.get_pub(5)[0] == "published"


def test_reports_are_isolated(two):
    db, a, b = two
    ga, gb = GroupDB(db, a), GroupDB(db, b)
    assert ga.open_reports(10) == [(1, 1, "published", a * 1000 + 1)]
    assert gb.open_reports(10) == [(1, 1, "published", b * 1000 + 1)]
    assert ga.has_open(1) and ga.has_open(2) is None
    res = ga.add_report(2, "r" * 64, "q" * 64, DAY, 10)
    assert res == ("added", True, "published", a * 1000 + 2)
    assert gb.has_open(2) is None and gb.open_count() == 1 and ga.open_count() == 2
    again = ga.add_report(2, "r" * 64, "q" * 64, DAY, 10)
    assert again[0] == "already"
    # the identical reporter hash in the other group is a different row, not a duplicate
    assert gb.add_report(2, "r" * 64, "p" * 64, DAY, 10)[0] == "added"
    assert ga.add_report(4, "s" * 64, "q" * 64, DAY, 1)[0] == "limit"
    assert ga.dismiss(1) and not ga.dismiss(1) and gb.has_open(1)


def test_bot_runs_are_isolated(two):
    db, a, b = two
    ga, gb = GroupDB(db, a), GroupDB(db, b)
    assert ga.get_run("digest") == f"2026-11-2{a}" and gb.get_run("digest") == f"2026-11-2{b}"
    assert ga.claim_run("digest", "2026-12-06") and not ga.claim_run("digest", "2026-12-06")
    assert gb.claim_run("digest", "2026-12-06")  # the same period is a separate claim
    ga.put_run_if_absent("since:x", "1")
    assert gb.get_run("since:x") is None
    ga.drop_run("since:x")
    gb.put_run_if_absent("digest", "0")  # exists: no change
    assert gb.get_run("digest") == "2026-12-06"
    assert not ga.claim_run("close", "2026-12-06", needs="open")
    gb.claim_run("open", "2026-12-06")
    assert not ga.claim_run("close", "2026-12-06", needs="open")  # b's claim is not a's
    assert gb.claim_run("close", "2026-12-06", needs="open")


def test_rows_sent_to_an_old_chat_are_invisible_everywhere_d33(two):
    db, a, _ = two
    ga = GroupDB(db, a)
    with db.tx() as conn:
        conn.execute("UPDATE groups SET chat_id=? WHERE id=?", (C3, a))
    assert ga.get_pub(1) is None and ga.owned_rows() == [] and ga.owned_published(1) is None
    assert ga.stats(DAY, "2026-11-16") == (0, 0, 0, 0) and ga.format_totals() == (0, 0)
    assert ga.week_counts("2000-01-01", "2100-01-01") == (0, 0, 0, 0)
    assert ga.week_links("2000-01-01", "2100-01-01", 10) == [] and ga.due(10**9, 10) == []
    assert ga.open_reports(10) == [] and ga.open_count() == 0 and ga.has_open(1) is None
    assert ga.add_report(1, "t" * 64, "q" * 64, DAY, 10)[0] == "gone"
    assert ga.reserve(
        kind="reply", parent_number=1, day=DAY, fmt="gossip", delete_at=None, qkey="y" * 64,
        daily_limit=5, owner_of=str,
    ) == "parent"  # fmt: skip
    new = ga.reserve(
        kind="gossip", parent_number=None, day=DAY, fmt="gossip", delete_at=None, qkey="y" * 64,
        daily_limit=5, owner_of=lambda n: "9" * 64,
    )  # fmt: skip
    assert new.chat_id == C3 and new.number == 5  # numbers continue; the row follows the group


# ---------------------------------------------------------------- constraints (FK, CHECK)
@pytest.mark.parametrize(
    "sql",
    [
        # a group cannot be deleted while it owns publications
        "DELETE FROM groups WHERE id=1",
        # publication for an unknown group
        "INSERT INTO publications (group_id, number, chat_id, kind, status, day) "
        "VALUES (99, 1, -5, 'gossip', 'unknown', '2026-01-01')",
        # duplicate (group, number)
        "INSERT INTO publications (group_id, number, chat_id, kind, status, day) "
        "VALUES (1, 1, -5, 'gossip', 'unknown', '2026-01-01')",
        # reply whose parent lives in the other group (composite FK)
        "INSERT INTO publications (group_id, number, chat_id, kind, parent_id, status, day) "
        "VALUES (1, 50, -5, 'reply', (SELECT id FROM publications WHERE group_id=2 AND number=1), "
        "'unknown', '2026-01-01')",
        # report naming the other group's publication
        "INSERT INTO reports (group_id, pub_id, reporter_hash, status) VALUES "
        "(1, (SELECT id FROM publications WHERE group_id=2 AND number=1), "
        "'" + "f" * 64 + "', 'open')",
        # quota and runs for a missing group
        "INSERT INTO quota (key, group_id, day, count) VALUES ('"
        + "f" * 64
        + "', 99, '2026-01-01', 1)",
        "INSERT INTO bot_runs (group_id, job, period) VALUES (99, 'j', 'p')",
        "INSERT INTO members (key, group_id) VALUES ('" + "f" * 64 + "', 99)",
        # published without owner hash, gossip with parent, status checks
        "INSERT INTO publications (group_id, number, chat_id, kind, status, day, message_id) "
        "VALUES (1, 60, -5, 'gossip', 'published', '2026-01-01', 5)",
        "INSERT INTO publications (group_id, number, chat_id, kind, parent_id, status, day) "
        "VALUES (1, 61, -5, 'gossip', 1, 'unknown', '2026-01-01')",
        # groups: second legacy, duplicate chat, malformed token, positive chat, bad status/scope
        "INSERT INTO groups (chat_id, token, scope, status, legacy, registered, changed_at) "
        "VALUES (-7, '" + "a" * 20 + "', 'x', 'active', 1, '2026-01-01', 0)",
        "INSERT INTO groups (chat_id, token, scope, status, registered, changed_at) "
        "VALUES (-1001111111111, '" + "b" * 20 + "', 'y', 'active', '2026-01-01', 0)",
        "INSERT INTO groups (chat_id, token, scope, status, registered, changed_at) "
        "VALUES (-8, '" + "G" * 20 + "', 'z', 'active', '2026-01-01', 0)",
        "INSERT INTO groups (chat_id, token, scope, status, registered, changed_at) "
        "VALUES (8, '" + "c" * 20 + "', 'w', 'active', '2026-01-01', 0)",
        "INSERT INTO groups (chat_id, token, scope, status, registered, changed_at) "
        "VALUES (-9, '" + "d" * 20 + "', 'v', 'gone', '2026-01-01', 0)",
        "INSERT INTO groups (chat_id, token, scope, status, registered, changed_at) "
        "VALUES (-9, '" + "d" * 20 + "', '" + "s" * 25 + "', 'active', '2026-01-01', 0)",
    ],
)
def test_constraints_reject(two, sql):
    db, _, _ = two
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(sql)


def test_group_deletion_cascades_to_members_quota_and_runs_only():
    db = Database(":memory:")
    gid = add_group(db, C1)
    with db.tx() as conn:
        conn.execute("INSERT INTO members (key, group_id) VALUES (?, ?)", ("a" * 64, gid))
        conn.execute(
            "INSERT INTO quota (key, group_id, day, count) VALUES (?, ?, ?, 1)",
            ("b" * 64, gid, DAY),
        )
        conn.execute("INSERT INTO bot_runs (group_id, job, period) VALUES (?, 'j', 'p')", (gid,))
    with db.tx() as conn:
        conn.execute("DELETE FROM groups WHERE id=?", (gid,))
    for table in ("members", "quota", "bot_runs"):
        assert db.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608


# ---------------------------------------------------------------- numbers differ from ids
def second_group_with_rows(h: Harness) -> None:
    """A group that owns internal ids 1..3, so the harness group gets number 1 = internal id 4."""
    gid = add_group(h.db, C2)
    for n in (1, 2, 3):
        put(h.db, gid, n, C2)


def test_public_numbers_not_internal_ids_in_texts_links_and_callbacks(h):
    second_group_with_rows(h)
    h.run(h.publish("Привіт"))
    ((internal, number),) = h.rows("SELECT id, number FROM publications WHERE group_id=1")
    assert (internal, number) == (4, 1)
    post = h.group_posts()[0]
    assert "№001" in post["text"] and "№004" not in post["text"]
    urls = [b["url"] for row in post["reply_markup"]["inline_keyboard"] for b in row]
    base = "https://t.me/gossip_test_bot?start="
    assert urls == [f"{base}r_{h.token}_1", f"{base}g_{h.token}", f"{base}p_{h.token}_1"]
    assert "№001" in h.last_texts() and "№004" not in h.last_texts()
    h.clock.advance(61)
    # my list: number in the item and in the delete button
    h.run(h.say(USER, texts.BTN_MY))
    listing = h.dms()[-1]
    assert "№001" in listing["text"] and "№004" not in listing["text"]
    data = [b["callback_data"] for r in listing["reply_markup"]["inline_keyboard"] for b in r]
    assert f"dl:{h.token}:1" in data and f"dl:{h.token}:4" not in data
    # the internal id must not work as a number
    h.run(h.press(USER, "dl:4"))
    assert h.dms()[-1] is listing or h.dms()[-1]["text"] == listing["text"]  # nothing was asked
    h.run(h.press(USER, "dl:1"))
    assert "№001" in h.last_texts()
    assert any(
        b["callback_data"] == f"dy:{h.token}:1"
        for r in h.dms()[-1]["reply_markup"]["inline_keyboard"]
        for b in r
    )
    # reply and report links use the number
    h.run(h.say(USER, "/start r_1"))
    assert h.ctx.drafts.get(USER).parent_id == 1
    h.run(h.say(USER, "/start r_4"))  # 4 is only an internal id
    assert h.last_texts() == texts.LINK_UNAVAILABLE
    h.run(h.say(USER, "/start p_1"))
    assert "№001" in h.last_texts()
    h.run(h.press(USER, "rp:1"))
    assert h.rows("SELECT count(*) FROM reports")[0][0] == 1
    assert h.gc.db.open_reports(10)[0][0] == 1
    # delete through the number
    h.run(h.press(USER, "dy:1"))
    assert h.rows("SELECT status FROM publications WHERE group_id=1") == [("deleted",)]
    assert h.rows("SELECT status FROM publications WHERE group_id=2") == [("published",)] * 3


def test_hmacs_of_the_legacy_group_equal_the_pre_2_0_formulas(h):
    gc = h.gc
    chat = GROUP

    def mac(text: str) -> str:
        return hmac.new(SECRET, text.encode(), hashlib.sha256).hexdigest()

    assert gc.group.scope == str(chat) and gc.group.legacy
    assert gc.owner_key(7, USER) == mac(f"owner:{chat}:7:{USER}")
    assert gc.quota_key("2026-11-30", USER) == mac(f"quota:{chat}:2026-11-30:{USER}")
    assert gc.report_key(7, USER) == mac(f"report:{chat}:7:{USER}")
    assert gc.rquota_key("2026-11-30", USER) == mac(f"rquota:{chat}:2026-11-30:{USER}")
    assert limits.member_key(SECRET, gc.group.scope, USER) == mac(f"member:{chat}:{USER}")


# ---------------------------------------------------------------- migration: legacy files
def build_old(path: Path, version: int, chats: tuple[int, ...] = (C1,), seq_bump: int = 0) -> None:
    """A schema 1, 2 or 3 file with every status, a reply, reports, quota and bot_runs."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    for stmt in SCHEMA_V1.split(";\n"):
        if stmt.strip():
            conn.execute(stmt)
    if version >= 2:
        for stmt in MIGRATION_1_2:
            conn.execute(stmt)
    if version >= 3:
        for stmt in MIGRATION_2_3:
            conn.execute(stmt)
    first = chats[0]
    rows = [  # id, chat, kind, parent, message_id, owner, status
        (1, first, "gossip", None, 11, KEPT_HASH, "published"),
        (2, first, "reply", 1, 12, "d" * 64, "published"),
        (3, first, "gossip", None, None, PENDING_HASH, "pending"),
        (4, first, "gossip", None, None, None, "unknown"),
        (5, first, "gossip", None, None, None, "failed"),
        (6, first, "gossip", None, 16, None, "deleted"),
        (7, first, "gossip", None, 17, "7" * 64, "published"),
    ]
    if len(chats) > 1:
        rows.append((8, chats[1], "gossip", None, 18, "8" * 64, "published"))
        rows.append((9, chats[1], "reply", 8, 19, "9" * 64, "published"))
        rows.append((10, chats[1], "gossip", None, None, "b" * 63 + "3", "pending"))
    rows.append((11, first, "gossip", None, None, None, "failed"))
    for pid, chat, kind, parent, mid, owner, status in rows:
        conn.execute(
            "INSERT INTO publications (id, chat_id, kind, parent_id, message_id, owner_hash, "
            "status, day) VALUES (?, ?, ?, ?, ?, ?, ?, '2026-11-20')",
            (pid, chat, kind, parent, mid, owner, status),
        )
    conn.execute("DELETE FROM publications WHERE id=11")  # seq stays 11 or more
    if seq_bump:
        conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='publications'", (seq_bump,))
    conn.execute("INSERT INTO quota VALUES (?, '2026-11-20', 3)", ("q" * 64,))
    conn.execute("INSERT INTO reports VALUES (1, ?, 'open')", ("r" * 64,))
    conn.execute("INSERT INTO reports VALUES (2, ?, 'dismissed')", ("s" * 64,))
    if version >= 3:
        conn.execute("INSERT INTO bot_runs VALUES ('digest', '2026-11-15')")
        conn.execute("INSERT INTO bot_runs VALUES ('since:digest', '1700000000')")
    if version >= 2:
        conn.execute("UPDATE publications SET format='confession', delete_at=1700000600 WHERE id=7")
    conn.execute(f"PRAGMA user_version={version}")
    conn.close()


def disk_bytes(path: Path) -> bytes:
    data = b""
    for suffix in ("", "-wal"):
        p = Path(f"{path}{suffix}")
        if p.exists():
            data += p.read_bytes()
    return data


def checks(db: Database) -> None:
    assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 4


def group_rows(db: Database) -> dict[int, tuple]:
    rows = db.conn.execute(
        "SELECT chat_id, legacy, next_number, scope, status, welcome, length(token) FROM groups"
    ).fetchall()
    return {r[0]: r[1:] for r in rows}


@pytest.mark.parametrize("version", [1, 2, 3])
def test_single_chat_migration_keeps_every_row_and_number(tmp_path, version):
    path = tmp_path / "m.db"
    build_old(path, version)
    db = Database(str(path), C1)
    checks(db)
    assert group_rows(db) == {C1: (1, 8, str(C1), "pending", 0, 20)}
    rows = db.conn.execute(
        "SELECT id, number, group_id, chat_id, kind, parent_id, message_id, status "
        "FROM publications ORDER BY id"
    ).fetchall()
    assert [r[0] for r in rows] == [1, 2, 3, 4, 5, 6, 7]
    assert all(r[0] == r[1] for r in rows)  # number = old id
    statuses = [r[7] for r in rows]
    assert statuses == [
        "published",
        "published",
        "unknown",
        "unknown",
        "failed",
        "deleted",
        "published",
    ]
    assert rows[1][5] == 1  # the reply keeps its parent
    owners = dict(db.conn.execute("SELECT number, owner_hash FROM publications"))
    assert owners[1] == KEPT_HASH and owners[3] is None and owners[4] is None
    reports = db.conn.execute("SELECT pub_id, status FROM reports ORDER BY pub_id").fetchall()
    assert reports == [(1, "open"), (2, "dismissed")]
    assert db.conn.execute("SELECT key, day, count FROM quota").fetchall() == [
        ("q" * 64, "2026-11-20", 3)
    ]
    runs = db.conn.execute("SELECT job, period FROM bot_runs ORDER BY job").fetchall()
    assert runs == (
        [("digest", "2026-11-15"), ("since:digest", "1700000000")] if version == 3 else []
    )
    # AUTOINCREMENT continuity: id 11 was deleted before the migration and is not reused
    gdb = GroupDB(db, db.conn.execute("SELECT id FROM groups").fetchone()[0])
    new = gdb.reserve(
        kind="gossip", parent_number=None, day=DAY, fmt="gossip", delete_at=None,
        qkey="n" * 64, daily_limit=5, owner_of=lambda n: "1" * 64,
    )  # fmt: skip
    assert new.number == 8
    assert db.conn.execute("SELECT id FROM publications WHERE number=8").fetchone()[0] == 12
    if version >= 2:
        fmt = db.conn.execute(
            "SELECT format, delete_at FROM publications WHERE number=7"
        ).fetchone()
        assert fmt == ("confession", 1700000600)
    db.close()


@pytest.mark.parametrize("version", [1, 2, 3])
def test_pending_hash_is_gone_from_the_bytes_and_retained_hashes_stay_once(tmp_path, version):
    path = tmp_path / "m.db"
    build_old(path, version)
    assert disk_bytes(path).count(PENDING_HASH.encode()) >= 1
    Database(str(path), C1).close()
    after = disk_bytes(path)
    assert after.count(PENDING_HASH.encode()) == 0
    assert after.count(KEPT_HASH.encode()) == 1
    assert Path(f"{path}-wal").stat().st_size == 0 if Path(f"{path}-wal").exists() else True
    backup = Path(f"{path}.bak-v{version}")
    assert backup.exists() and not Path(f"{backup}-wal").exists()
    assert backup.read_bytes().count(PENDING_HASH.encode()) == 1  # the copy is a copy (disclosed)


def test_seq_is_raised_never_lowered(tmp_path):
    path = tmp_path / "m.db"
    build_old(path, 3, seq_bump=46)
    db = Database(str(path), C1)
    assert (
        db.conn.execute("SELECT seq FROM sqlite_sequence WHERE name='publications'").fetchone()[0]
        == 46
    )
    gdb = GroupDB(db, 1)
    gdb.reserve(
        kind="gossip", parent_number=None, day=DAY, fmt="gossip", delete_at=None,
        qkey="n" * 64, daily_limit=5, owner_of=lambda n: "1" * 64,
    )  # fmt: skip
    assert db.conn.execute("SELECT id, number FROM publications WHERE id>46").fetchall() == [
        (47, 8)
    ]
    db.close()


@pytest.mark.parametrize(
    ("chats", "legacy_env", "expected"),
    [
        ((C1,), C1, {C1: (1, 8)}),  # one chat, E equals it
        ((C1,), None, {C1: (1, 8)}),  # one chat, E unset: that chat is legacy
        ((C1, C2), C1, {C1: (1, 8), C2: (0, 11)}),  # E picks the legacy one
        ((C1, C2), None, {C1: (0, 8), C2: (0, 11)}),  # several, E unset: none legacy
        ((C1,), C3, {C1: (0, 8), C3: (1, 1)}),  # E without history
        ((C1, C2), C3, {C1: (0, 8), C2: (0, 11), C3: (1, 1)}),
    ],
)
def test_legacy_detection_table(tmp_path, chats, legacy_env, expected):
    path = tmp_path / "m.db"
    build_old(path, 3, chats)
    db = Database(str(path), legacy_env)
    checks(db)
    got = {chat: (row[0], row[1]) for chat, row in group_rows(db).items()}
    assert got == expected
    for chat in chats:
        scope = db.conn.execute("SELECT scope FROM groups WHERE chat_id=?", (chat,)).fetchone()[0]
        assert scope == str(chat)
    # every row sits in the group of its own chat; reply and parent share a group
    assert (
        db.conn.execute(
            "SELECT count(*) FROM publications p JOIN groups g ON g.id=p.group_id "
            "WHERE g.chat_id<>p.chat_id"
        ).fetchone()[0]
        == 0
    )
    legacy_rows = db.conn.execute("SELECT count(*) FROM groups WHERE legacy=1").fetchone()[0]
    quota = db.conn.execute("SELECT count(*) FROM quota").fetchone()[0]
    runs = db.conn.execute("SELECT count(*) FROM bot_runs").fetchone()[0]
    assert (quota, runs) == ((1, 2) if legacy_rows else (0, 0))  # dropped without a legacy group
    if len(chats) > 1:  # the second chat's pending hash is gone too
        assert disk_bytes(path).count(b"b" * 63 + b"3") == 0
    db.close()


def test_empty_file_variants(tmp_path):
    for env, expect in ((C1, {C1}), (None, set())):
        path = tmp_path / f"e{env}.db"
        conn = sqlite3.connect(path, isolation_level=None)
        for stmt in SCHEMA_V1.split(";\n"):
            if stmt.strip():
                conn.execute(stmt)
        conn.execute("PRAGMA user_version=1")
        conn.close()
        db = Database(str(path), env)
        checks(db)
        assert set(group_rows(db)) == expect
        db.close()


def test_cross_chat_parent_is_refused_and_everything_rolls_back(tmp_path):
    path = tmp_path / "m.db"
    build_old(path, 3, (C1, C2))
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("UPDATE publications SET parent_id=1 WHERE id=9")  # reply in C2 to a C1 post
    conn.close()
    before = disk_bytes(path)
    with pytest.raises(sqlite3.IntegrityError):
        Database(str(path), C1)
    assert not list(tmp_path.glob("*.bak-v*"))
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
    assert raw.execute("SELECT count(*) FROM publications").fetchone()[0] == 10
    raw.close()
    assert before  # the file existed and is still a valid v3 file


def dump_old(path: Path) -> list:
    raw = sqlite3.connect(path)
    try:
        out = [r for r in raw.execute("SELECT name, sql FROM sqlite_master ORDER BY name")]
        for table in ("publications", "quota", "reports"):
            out += raw.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()  # noqa: S608
        out.append(raw.execute("PRAGMA user_version").fetchone())
        out.append(raw.execute("SELECT * FROM sqlite_sequence").fetchall())
        return out
    finally:
        raw.close()


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("step", MIGRATION_STEPS)
def test_failure_at_every_step_rolls_back_removes_backup_and_a_retry_works(
    tmp_path, monkeypatch, version, step
):
    path = tmp_path / "m.db"
    build_old(path, version, (C1, C2))
    before = dump_old(path)

    def boom(name: str) -> None:
        if name == step:
            raise RuntimeError("injected")

    monkeypatch.setattr(dbmod, "_after_step", boom)
    with pytest.raises(RuntimeError):
        Database(str(path), C1)
    assert dump_old(path) == before  # byte-for-byte equal content, version unchanged
    assert not list(tmp_path.glob("*.bak-v*"))
    monkeypatch.undo()
    db = Database(str(path), C1)
    checks(db)
    db.close()


def test_every_step_name_is_reachable():
    src = (ROOT / "bot" / "db.py").read_text(encoding="utf-8")
    for name in MIGRATION_STEPS:
        assert f'_after_step("{name}")' in src


def test_foreign_keys_are_on_after_success_and_after_failure(tmp_path, monkeypatch):
    path = tmp_path / "m.db"
    build_old(path, 3)

    def boom(name: str) -> None:
        raise RuntimeError

    monkeypatch.setattr(dbmod, "_after_step", boom)
    with pytest.raises(RuntimeError):
        Database(str(path), C1)
    monkeypatch.undo()
    db = Database(str(path), C1)
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    db.close()


# ---------------------------------------------------------------- backup rules (section 2, B4)
def test_backup_is_a_consistent_private_copy_without_wal(tmp_path):
    path = tmp_path / "m.db"
    build_old(path, 3)
    Database(str(path), C1).close()
    backup = Path(f"{path}.bak-v3")
    raw = sqlite3.connect(backup)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
    assert raw.execute("SELECT count(*) FROM publications").fetchone()[0] == 7
    assert raw.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    raw.close()
    assert not Path(f"{backup}-wal").exists() and not Path(f"{backup}-shm").exists()
    if os.name == "posix":
        assert backup.stat().st_mode & 0o777 == 0o600


def test_leftover_backup_is_never_overwritten_and_the_next_free_slot_is_used(tmp_path):
    path = tmp_path / "m.db"
    build_old(path, 3)
    first, second = Path(f"{path}.bak-v3"), Path(f"{path}.bak-v3.2")
    first.write_bytes(b"precious")
    second.write_bytes(b"also precious")
    Database(str(path), C1).close()
    assert first.read_bytes() == b"precious" and second.read_bytes() == b"also precious"
    third = Path(f"{path}.bak-v3.3")
    raw = sqlite3.connect(third)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
    raw.close()


def test_all_five_backup_slots_taken_refuses_and_touches_nothing(tmp_path):
    path = tmp_path / "m.db"
    build_old(path, 3)
    names = [f"{path}.bak-v3"] + [f"{path}.bak-v3.{n}" for n in (2, 3, 4, 5)]
    for name in names:
        Path(name).write_bytes(b"precious")
    before = dump_old(path)
    with pytest.raises(BackupError):
        Database(str(path), C1)
    assert all(Path(n).read_bytes() == b"precious" for n in names)
    assert not Path(f"{path}.bak-v3.6").exists() and dump_old(path) == before


def test_unwritable_backup_target_aborts_before_touching_the_file(tmp_path):
    path = tmp_path / "m.db"
    build_old(path, 3)
    for name in ("", ".2", ".3", ".4", ".5"):
        Path(f"{path}.bak-v3{name}").mkdir()  # cannot be created as files
    before = dump_old(path)
    with pytest.raises(BackupError):
        Database(str(path), C1)
    assert dump_old(path) == before


def test_no_backup_for_fresh_install_current_version_or_memory(tmp_path):
    Database(str(tmp_path / "f.db"), C1).close()
    Database(str(tmp_path / "f.db"), C1).close()
    assert not list(tmp_path.glob("*.bak-v*"))
    mem = Database(":memory:")
    checks(mem)
    assert group_rows(mem) == {}
    mem.close()


def test_fresh_install_schema(tmp_path):
    db = Database(str(tmp_path / "f.db"))
    checks(db)
    tables = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables - {"sqlite_sequence"} == {
        "groups",
        "members",
        "publications",
        "reports",
        "quota",
        "bot_runs",
    }
    db.close()


def test_migrated_schema_equals_fresh_schema_for_every_table(tmp_path):
    path = tmp_path / "m.db"
    build_old(path, 3)
    migrated = Database(str(path), C1)
    fresh = Database(":memory:")
    query = "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
    assert migrated.conn.execute(query).fetchall() == fresh.conn.execute(query).fetchall()
    migrated.close()
    fresh.close()


def touch(path: Path, age_days: float, now: float) -> None:
    path.write_bytes(b"x")
    stamp = now - age_days * 86400
    os.utime(path, (stamp, stamp))


def test_backups_older_than_14_days_are_deleted_by_mtime_with_an_injected_clock(tmp_path, caplog):
    now = 1_800_000_000.0
    db_path = tmp_path / "bot.db"
    db_path.write_bytes(b"")
    old1, old3 = Path(f"{db_path}.bak-v1"), Path(f"{db_path}.bak-v3")
    young, odd = Path(f"{db_path}.bak-v2"), Path(f"{db_path}.bak-vx")
    other = tmp_path / "other.db.bak-v1"
    touch(old1, 14, now)
    touch(old3, 30, now)
    touch(young, 13.9, now)
    touch(odd, 99, now)
    touch(other, 99, now)
    with caplog.at_level(logging.INFO, logger="bot"):
        assert purge_backups(str(db_path), now) == 2
    assert not old1.exists() and not old3.exists()
    assert young.exists() and odd.exists() and other.exists() and db_path.exists()
    assert [r.getMessage() for r in caplog.records] == ["backup_deleted"] * 2
    assert BACKUP_MAX_AGE == 14 * 86400
    assert purge_backups(str(db_path), now + 2 * 86400) == 1  # the young one has aged
    assert purge_backups(":memory:", now) == 0


def test_startup_deletes_old_backups_with_the_database_clock(tmp_path):
    path = tmp_path / "bot.db"
    Database(str(path)).close()
    now = 1_800_000_000.0
    stale = Path(f"{path}.bak-v2")
    touch(stale, 15, now)
    Database(str(path), now=lambda: now).close()
    assert not stale.exists()


def test_symlinked_backup_names_are_left_alone(tmp_path):
    path = tmp_path / "bot.db"
    path.write_bytes(b"")
    target = tmp_path / "elsewhere"
    target.write_bytes(b"x")
    link = Path(f"{path}.bak-v1")
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not permitted here")  # platform capability, not a weakened check
    os.utime(target, (0, 0))
    assert purge_backups(str(path), 1e10) == 0 and target.exists()


# ---------------------------------------------------------------- B7 lints
TENANT = re.compile(r"\b(publications|reports|quota|bot_runs|members)\b")
FILTERED = re.compile(
    r"WHERE[^;]*\bgroup_id\b|INSERT\s+(?:OR\s+\w+\s+)?INTO\s+\w+\s*\([^)]*\bgroup_id\b", re.S
)


def docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def test_every_groupdb_statement_on_a_tenant_table_names_group_id_in_where_or_insert():
    tree = ast.parse((ROOT / "bot" / "db.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GroupDB")
    skip = docstrings(cls)
    seen = 0
    for node in ast.walk(cls):
        assert not isinstance(node, ast.JoinedStr), "no f-string SQL in GroupDB"
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            if TENANT.search(node.value):
                seen += 1
                assert FILTERED.search(node.value), node.value
    assert seen >= 30  # the lint really looks at the statements


def test_the_lint_pattern_rejects_unfiltered_statements():
    for bad in (
        "SELECT * FROM publications WHERE number=?",
        "DELETE FROM quota WHERE day < ?",
        "SELECT group_id FROM reports",
        "INSERT INTO quota (key, day, count) VALUES (?, ?, 1)",
    ):
        assert not FILTERED.search(bad)
    for good in (
        "SELECT * FROM publications WHERE group_id=? AND number=?",
        "INSERT INTO quota (key, group_id, day, count) VALUES (?, ?, ?, 1)",
    ):
        assert FILTERED.search(good)


def test_no_raw_database_access_outside_db_and_groups():
    pattern = re.compile(r"\.conn\b|\.execute\(|\.tx\(")
    for path in sorted((ROOT / "bot").glob("*.py")):
        if path.name in ("db.py", "groups.py"):
            continue
        text = path.read_text(encoding="utf-8")
        assert not pattern.search(text), path.name


def test_settings_group_chat_id_is_gone_from_the_application():
    for path in sorted((ROOT / "bot").glob("*.py")):
        assert "settings.group_chat_id" not in path.read_text(encoding="utf-8"), path.name
    assert not hasattr(__import__("bot.config", fromlist=["Settings"]).Settings, "group_chat_id")


def test_group_contexts_are_only_built_for_a_concrete_group_row():
    direct, factory, for_system = [], [], []
    for path in sorted((ROOT / "bot").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id == "GroupContext":
                direct.append(path.name)
            if isinstance(func, ast.Name) and func.id == "cls" and path.name == "groups.py":
                factory.append(path.name)
            if isinstance(func, ast.Attribute) and func.attr == "for_system":
                for_system.append(path.name)
    assert direct == [] and factory == ["groups.py"]  # one constructor: for_system
    # access.enter is the user-facing site; handlers and jobs build system contexts (TTL, jobs)
    assert sorted(set(for_system)) == ["access.py", "handlers.py", "jobs.py"]


def test_tenant_modules_take_a_group_context_not_the_raw_database():
    for name in ("limits", "mine", "reports", "publish"):
        text = (ROOT / "bot" / f"{name}.py").read_text(encoding="utf-8")
        assert "ctx.db" not in text and "app.db" not in text, name
    jobs_text = (ROOT / "bot" / "jobs.py").read_text(encoding="utf-8")
    # the only cross-group reads in jobs.py go through the ``groups`` module (s9)
    assert jobs_text.count("ctx.db") == len(re.findall(r"groups\.\w+\(ctx\.db", jobs_text))
    assert groups.GroupContext.__dataclass_params__.frozen  # type: ignore[attr-defined]


def test_purge_covers_the_numbered_backup_slots_and_nothing_else(tmp_path):
    now = 1_800_000_000.0
    db_path = tmp_path / "bot.db"
    db_path.write_bytes(b"")
    names = [".bak-v3.2", ".bak-v3.5", ".bak-v3.6", ".bak-v3.1", ".bak-v3.2x"]
    for suffix in names:
        touch(Path(f"{db_path}{suffix}"), 30, now)
    assert purge_backups(str(db_path), now) == 2
    left = sorted(p.name for p in tmp_path.glob("bot.db.bak-v3*"))
    assert left == sorted(f"bot.db{n}" for n in (".bak-v3.6", ".bak-v3.1", ".bak-v3.2x"))
