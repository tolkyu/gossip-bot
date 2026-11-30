"""QA release 2.0 (T25): real v1/v2/v3 files, kill mid-migration, zero groups, docs, mutations."""

from __future__ import annotations

import asyncio
import contextlib
import re
import sqlite3
from pathlib import Path

import pytest

from bot import access, chats, groups, jobs, limits, selection, texts
from bot import db as dbmod
from bot.db import (
    MIGRATION_1_2,
    MIGRATION_2_3,
    SCHEMA_V1,
    BackupError,
    Database,
    GroupDB,
)
from bot.handlers import ttl_tick
from tests.conftest import ENV, GROUP, OTHER, USER, WALL0, Harness
from tests.test_qa_release20 import world

ROOT = Path(__file__).resolve().parent.parent
SECRET = ENV["ANONYMITY_SECRET"].encode()
FOREIGN = -100999888777
TZ_DAY = None


def today() -> str:
    from zoneinfo import ZoneInfo

    return limits.local_day(WALL0, ZoneInfo("Europe/Kyiv"))


def build_old(path: Path, version: int) -> None:
    """A production-shaped v1/v2/v3 file: hashes made the way releases 1.0-1.2 made them."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    for stmt in SCHEMA_V1.split(";\n"):
        if stmt.strip():
            conn.execute(stmt)
    conn.execute("PRAGMA user_version=1")
    if version >= 2:
        for stmt in MIGRATION_1_2:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version=2")
    if version >= 3:
        for stmt in MIGRATION_2_3:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version=3")
    day = today()
    rows = [  # id, kind, parent, mid, owner uid, status, chat
        (1, "gossip", None, 5001, USER, "published", GROUP),
        (2, "reply", 1, 5002, OTHER, "published", GROUP),
        (3, "gossip", None, None, OTHER, "pending", GROUP),
        (4, "gossip", None, 5004, OTHER, "published", GROUP),
        (5, "gossip", None, 7001, USER, "published", FOREIGN),
    ]
    for pid, kind, parent, mid, uid, status, chat in rows:
        owner = (
            limits.owner_key(SECRET, chat, pid, uid) if status in ("published", "pending") else None
        )
        conn.execute(
            "INSERT INTO publications (id, chat_id, kind, parent_id, message_id, owner_hash, "
            "status, day) VALUES (?,?,?,?,?,?,?,?)",
            (pid, chat, kind, parent, mid, owner, status, day),
        )
    conn.execute(
        "INSERT INTO quota VALUES (?, ?, 3)", (limits.quota_key(SECRET, GROUP, day, USER), day)
    )
    conn.execute(
        "INSERT INTO reports VALUES (1, ?, 'open')", (limits.report_key(SECRET, GROUP, 1, OTHER),)
    )
    if version >= 3:
        conn.execute("INSERT INTO bot_runs VALUES ('digest', '2026-11-23')")
    conn.close()


def dump(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


@pytest.mark.parametrize("version", [1, 2, 3])
def test_old_files_keep_ownership_links_reports_and_quota_through_the_real_flow(tmp_path, version):
    path = tmp_path / "old.db"
    build_old(path, version)
    h = Harness(path, DAILY_MESSAGE_LIMIT="3")
    legacy = groups.legacy(h.db)
    assert legacy is not None and legacy.chat_id == GROUP and legacy.scope == str(GROUP)
    chats_ = {g.chat_id: g for g in groups.all_groups(h.db)}
    assert set(chats_) == {GROUP, FOREIGN} and not chats_[FOREIGN].legacy
    assert (tmp_path / f"old.db.bak-v{version}").exists()
    backup = sqlite3.connect(tmp_path / f"old.db.bak-v{version}")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == version
    backup.close()
    rows = {r[0]: r for r in h.rows("SELECT number, status, owner_hash FROM publications")}
    assert rows[3][1] == "unknown" and rows[3][2] is None  # the in-flight row cannot be trusted

    async def go():
        async def sent_deletes():
            return [c[1] for c in h.session.calls if c[0] == "DeleteMessage"]

        # the old r_1 link: reply to post 1 in the legacy group
        await h.say(OTHER, "/start r_1")
        assert texts.IDENTIFY_WARNING in h.dms(OTHER)[-1]["text"]
        await h.say(OTHER, "відповідь")
        await h.press(OTHER, f"dr:ok:{h.nonce(OTHER)}")
        reply = h.group_posts()[-1]
        assert reply["reply_parameters"]["message_id"] == 5001 and reply["chat_id"] == GROUP
        # a stranger cannot delete post 1; its owner can with the old dl:/dy: buttons
        await h.press(OTHER, "dy:1")
        assert await sent_deletes() == []
        await h.press(USER, "dl:1")
        assert "dy:" in str(h.dms(USER)[-1]["reply_markup"])
        await h.press(USER, "dy:1")
        assert await sent_deletes() == [{"chat_id": GROUP, "message_id": 5001}]
        assert h.rows("SELECT status FROM publications WHERE id=1") == [("deleted",)]
        # old p_5-style report link on a post of the legacy group; the earlier reporter is known
        await h.say(OTHER, "/start p_4")
        assert "rp:" in str(h.dms(OTHER)[-1]["reply_markup"])
        await h.press(OTHER, "rp:4")
        await h.say(USER, "/start p_4")
        await h.press(USER, "rp:4")
        n_reports = h.rows("SELECT COUNT(*) FROM reports")[0][0]
        await h.press(USER, "rp:4")  # a second time: already reported
        assert h.rows("SELECT COUNT(*) FROM reports")[0][0] == n_reports
        # the migrated quota (3 of 3 for USER today) still bites
        await h.say(USER, texts.BTN_TELL)
        await h.say(USER, "ще")
        await h.press(USER, f"dr:ok:{h.nonce(USER)}")
        assert texts.DAILY_LIMIT.split("{")[0].strip()[:10] in h.dms(USER)[-1]["text"]
        # numbering continues after the maximum; mygossips lists only own posts
        assert h.rows("SELECT next_number FROM groups WHERE legacy=1")[0][0] >= 6
        await h.say(OTHER, "/mygossips")
        page = h.dms(OTHER)[-1]["text"]
        assert "№002" in page and "№004" in page and "№001" not in page

    asyncio.run(go())


def clean_migration_dump(tmp_path: Path, version: int) -> dict:
    path = tmp_path / f"ref{version}.db"
    build_old(path, version)
    d = Database(str(path), GROUP)
    out = state(d)
    d.close()
    return out


def state(d: Database) -> dict:
    q = d.conn.execute
    return {
        "pubs": q(
            "SELECT group_id, number, chat_id, status, owner_hash FROM publications ORDER BY id"
        ).fetchall(),
        "quota": q("SELECT group_id, day, count FROM quota").fetchall(),
        "reports": q("SELECT group_id, pub_id, status FROM reports").fetchall(),
        "next": q(
            "SELECT chat_id, next_number, legacy, scope FROM groups ORDER BY chat_id"
        ).fetchall(),
        "ver": q("PRAGMA user_version").fetchone()[0],
    }


@pytest.mark.parametrize("version", [1, 3])
def test_killed_at_every_migration_step_leaves_the_old_file_and_the_next_start_succeeds(
    tmp_path, monkeypatch, version
):
    ref = clean_migration_dump(tmp_path, version)
    steps = ["legacy_steps", *dbmod.MIGRATION_STEPS]
    for step in dict.fromkeys(steps):
        path = tmp_path / f"k_{version}_{step}.db"
        build_old(path, version)
        before = dump(path)
        with monkeypatch.context() as mp:

            def hook(name, step=step):
                if name == step:
                    raise KeyboardInterrupt  # not an Exception: a kill, not a bug

            mp.setattr(dbmod, "_after_step", hook)
            with pytest.raises(KeyboardInterrupt):
                Database(str(path), GROUP)
        assert dump(path) == before, f"file changed by a migration killed after {step}"
        leftovers = [p.name for p in tmp_path.glob(f"k_{version}_{step}.db.bak*")]
        assert leftovers == [], leftovers
        d = Database(str(path), GROUP)
        assert state(d) == ref, step
        d.close()


def test_leftover_backups_never_overwritten_and_five_taken_slots_abort_untouched(tmp_path):
    path = tmp_path / "b.db"
    build_old(path, 3)
    (tmp_path / "b.db.bak-v3").write_text("a hard-killed run left me")
    d = Database(str(path), GROUP)
    d.close()
    assert (tmp_path / "b.db.bak-v3").read_text() == "a hard-killed run left me"
    assert (tmp_path / "b.db.bak-v3.2").exists()
    path2 = tmp_path / "c.db"
    build_old(path2, 3)
    names = ["c.db.bak-v3", *[f"c.db.bak-v3.{i}" for i in range(2, 6)]]
    for name in names:
        (tmp_path / name).write_text("x")
    before = dump(path2)
    with pytest.raises(BackupError):
        Database(str(path2), GROUP)
    assert dump(path2) == before


def test_distinct_chats_become_groups_and_legacy_rules(tmp_path):
    p1 = tmp_path / "one.db"
    build_old(p1, 2)
    d = Database(str(p1), None)  # two chats and no GROUP_CHAT_ID: nobody is legacy
    assert d.conn.execute("SELECT COUNT(*) FROM groups WHERE legacy=1").fetchone()[0] == 0
    assert d.conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 2
    d.close()
    p2 = tmp_path / "two.db"
    build_old(p2, 2)
    d = Database(str(p2), -1005550001)  # GROUP_CHAT_ID without posts is added as legacy
    row = d.conn.execute("SELECT chat_id FROM groups WHERE legacy=1").fetchone()
    assert (
        row == (-1005550001,) and d.conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 3
    )
    d.close()


# --- zero groups (R89) --------------------------------------------------------------------------
def test_zero_groups_every_entry_answers_and_nothing_crashes(tmp_path):
    async def go():
        h = world(tmp_path)
        with h.db.tx() as c:
            c.execute("DELETE FROM groups")
        h.ctx.runtimes.clear()
        for what in ("/start", "/groups", texts.BTN_TELL, texts.BTN_MY, "/moderation", "/stats",
                     "hello", "/cancel"):  # fmt: skip
            n = len(h.dms(USER))
            await h.say(USER, what)
            assert len(h.dms(USER)) > n, what
        for data in ("dl:1", f"dy:{'a' * 20}:1", "sg:" + "b" * 20, "mn", "my:0", "rp:1", "mo:d:1"):
            await h.press(USER, data)
        await h.start(USER, "g")
        await h.start(USER, "j_" + "c" * 20)
        await jobs.tick(h.ctx, h.bot)
        await ttl_tick(h.ctx, h.bot)
        await chats.reconcile_tick(h.ctx, h.bot)
        await chats.startup_reconcile(h.ctx, h.bot)
        assert not any(texts.UNEXPECTED_ERROR in (p.get("text") or "") for p in h.dms(USER))
        assert [
            c for c in h.session.calls if c[1].get("chat_id", 0) < 0 and c[0].startswith("Send")
        ] == []
        assert selection.no_groups(h.ctx)

    asyncio.run(go())


def test_python_m_bot_starts_without_group_chat_id_and_polls(tmp_path):
    from tests.test_qa_smoke import Stub, run_bot

    with Stub("not_admin") as stub:
        proc = run_bot(tmp_path, stub, {"GROUP_CHAT_ID": ""}, interrupt=3)
    methods = [m for m, _ in stub.hits]
    assert proc.returncode == 0, proc.stderr
    assert "getUpdates" in methods and "getChatMember" not in methods and "getChat" not in methods
    raw = sqlite3.connect(tmp_path / "smoke.db")
    assert raw.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 0
    raw.close()
    assert "startup_failed" not in proc.stderr


# --- docs and configuration agree (R91, R92) ---------------------------------------------------
def test_readme_env_example_and_config_name_the_same_variables():
    config = (ROOT / "bot" / "config.py").read_text(encoding="utf-8")
    used = set(re.findall(r'(?:_get|_positive|_flag)\(env, "([A-Z_]+)"', config))
    used |= set(re.findall(r'env\.get\("([A-Z_]+)"', config))
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    active = set(re.findall(r"^([A-Z_]+)=", example, re.M))
    commented = set(re.findall(r"^# ([A-Z_]+)=", example, re.M))
    assert active | commented == used
    assert "GROUP_CHAT_ID" in commented and "GROUP_CHAT_ID" not in active  # optional (R88)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for name in used:
        assert f"`{name}`" in readme, name
    for needle in ("/setjoingroups", ".bak-v", "14 days", "Without Docker"):
        assert needle in readme, needle
    assert "requirements.txt" in readme and (ROOT / "requirements.txt").exists()
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith(("#", " ", "-")):
            assert "==" in line, line  # pinned


# --- do the conftest's inline to_thread callbacks hide production races? -----------------------
_REAL_TO_THREAD = asyncio.to_thread


def test_concurrent_users_with_real_worker_threads_stay_isolated(tmp_path, monkeypatch):
    """The autouse fixture runs aiogram's sync filters inline. They are pure functions of the
    update, so state cannot race there; this runs the same crowd with real threads anyway."""
    monkeypatch.setattr(asyncio, "to_thread", _REAL_TO_THREAD)

    async def go():
        h = world(tmp_path)
        users = [911000010 + i for i in range(6)]
        for i, u in enumerate(users):
            h.member(u, i % 3, (i + 1) % 3)
        h.clock.advance(61)

        async def one(i, u):
            await h.publish_in(u, i % 3, f"M{u}")

        await asyncio.gather(*(one(i, u) for i, u in enumerate(users)))
        for i, u in enumerate(users):
            target = h.chat(i % 3)
            texts_in = [p["text"] for p in h.session.sent(target)]
            assert sum(f"M{u}" in t for t in texts_in) == 1
            for g in range(3):
                if g != i % 3:
                    assert not any(f"M{u}" in p["text"] for p in h.session.sent(h.chat(g)))
        assert h.session.bad == []
        for g in range(3):
            nums = [
                r[0]
                for r in h.db.conn.execute(
                    "SELECT number FROM publications WHERE group_id=? ORDER BY number", (h.gid(g),)
                )
            ]
            assert nums == list(range(1, len(nums) + 1))

    asyncio.run(go())


# --- mutation checks: break one isolation guard, the scenario must notice -----------------------
async def sc_owner_scope(h):
    for _g in (0, 1):
        h.member(USER, 0, 1)
    h.clock.advance(61)
    await h.publish_in(USER, 0, "a")
    h.clock.advance(61)
    await h.publish_in(USER, 1, "b")
    hashes = [r[0] for r in h.db.conn.execute("SELECT owner_hash FROM publications")]
    assert len(set(hashes)) == len(hashes) == 2, "one person is correlatable across groups"


async def sc_membership(h):
    h.member(USER, 1)
    await h.link(USER, "g", 0)
    await h.say(USER, "я чужа")
    with contextlib.suppress(AssertionError):
        await h.press(USER, f"dr:ok:{h.nonce(USER)}")
    assert h.posts(0) == [] and h.pubs(0) == 0


async def sc_draft_target(h):
    h.member(USER, 0, 1)
    await h.publish_in(USER, 1, "куди")
    assert len(h.posts(1)) == 1 and h.posts(0) == []


async def sc_get_pub(h):
    h.member(USER, 0, 1)
    h.seed_in(0, uid=OTHER)
    await h.link(USER, "r", 1, 1)
    assert texts.LINK_UNAVAILABLE in h.dms(USER)[-1]["text"]


async def sc_runtime(h):
    h.member(USER, 0, 1)
    h.clock.advance(61)
    await h.publish_in(USER, 0, "a")
    await h.publish_in(USER, 1, "b")  # the cooldown of group 0 is not the cooldown of group 1
    assert h.pubs(0) == 1 and h.pubs(1) == 1


async def sc_old_chat_ids(h):
    h.member(USER, 0, 1)
    own = h.seed_in(1, uid=USER)
    new = -1003111000001
    h.session.chat_members[(new, USER)] = "member"
    h.session.chat_members[(new, 999)] = "creator"
    groups.migrate(h.db, h.chat(1), new, 5)
    await h.press(USER, f"dy:{h.tok(1)}:{own}")
    await h.press(USER, f"dl:{h.tok(1)}:{own}")
    assert [c for c in h.session.calls if c[0] == "DeleteMessage"] == []


async def sc_token_group(h):
    h.member(USER, 0, 1)
    h.clock.advance(61)
    n = h.seed_in(1, uid=USER)
    await h.press(USER, f"dy:{h.tok(1)}:{n}")
    sql = "SELECT status FROM publications WHERE group_id=?"
    assert h.db.conn.execute(sql, (h.gid(1),)).fetchone() == ("deleted",)


async def sc_admin_scope(h):
    h.member(USER, 0, 1)
    h.set_status(USER, 0, "admin_del")
    n = h.seed_in(1, uid=OTHER)
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
            "SELECT group_id, id, ?, 'open' FROM publications WHERE group_id=? AND number=?",
            ("r" * 64, h.gid(1), n),
        )
    h.set_status(USER, 1, "member")
    await h.press(USER, f"mo:x:{h.tok(1)}:{n}")
    assert h.db.conn.execute("SELECT status FROM reports").fetchone() == ("open",)


def _p(mp, target, attr, new):
    mp.setattr(target, attr, new)


def m_owner(mp):
    mp.setattr(
        groups.GroupContext, "owner_key",
        lambda self, number, uid: limits.owner_key(self.app.settings.secret, "x", number, uid),
    )  # fmt: skip


def m_member(mp):
    async def yes(bot, chat, uid):
        return True

    mp.setattr(access, "membership", yes)


def m_draft(mp):
    from bot import drafts

    real = drafts.DraftStore.begin

    def begin(self, uid, kind, parent, fmt, group_id, *a, **k):
        return real(self, uid, kind, parent, fmt, 1, *a, **k)  # always the first group row

    mp.setattr(drafts.DraftStore, "begin", begin)


def m_getpub(mp):
    def get_pub(self, number):
        r = self._db.conn.execute(
            "SELECT status, message_id FROM publications WHERE number=?", (number,)
        ).fetchone()
        return (r[0], r[1]) if r else None  # fmt: skip

    mp.setattr(GroupDB, "get_pub", get_pub)


def m_runtime(mp):
    from bot.groups import GroupRuntime
    from bot.handlers import AppContext

    shared = GroupRuntime()
    mp.setattr(AppContext, "runtime", lambda self, gid: shared)


def m_chat_guard(mp):
    def owned(self, number):
        r = self._db.conn.execute(
            "SELECT message_id, owner_hash FROM publications WHERE group_id=? AND number=? "
            "AND status='published'",
            (self.group_id, number),
        ).fetchone()
        return (r[0], r[1]) if r else None  # fmt: skip

    mp.setattr(GroupDB, "owned_published", owned)


def m_token(mp):
    from bot import handlers

    mp.setattr(handlers, "group_of", lambda ctx, token: groups.legacy(ctx.db))


def m_admin(mp):
    async def yes(bot, chat, uid):
        return True

    mp.setattr(access, "is_admin", yes)


MUTATIONS = {
    "owner scope": (sc_owner_scope, m_owner, {}),
    "membership proof": (sc_membership, m_member, {}),
    "draft target group": (sc_draft_target, m_draft, {}),
    "publication lookup by group": (sc_get_pub, m_getpub, {}),
    "per-group cooldown state": (sc_runtime, m_runtime, {}),
    "chat-equality guard after migration": (sc_old_chat_ids, m_chat_guard, {}),
    "callback token names the group": (sc_token_group, m_token, {}),
    "admin rights per group": (sc_admin_scope, m_admin, {}),
}


@pytest.mark.parametrize("name", list(MUTATIONS))
def test_isolation_guard_is_load_bearing(tmp_path, monkeypatch, name):
    scenario, mutate, env = MUTATIONS[name]

    def run(sub: str) -> None:
        async def go():
            h = world(tmp_path / sub, **env) if (tmp_path / sub).mkdir() is None else None
            await scenario(h)

        asyncio.run(go())

    run("clean")  # the scenario is right when nothing is broken
    with monkeypatch.context() as mp:
        mutate(mp)
        with pytest.raises(AssertionError):
            run("mutated")
