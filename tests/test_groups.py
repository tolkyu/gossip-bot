"""T24a: group registration, status machine, reconcile, caps, supergroup migration (R77-R80,
R89-R91). Everything runs through the real Dispatcher with a scripted FakeSession."""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import GetChat, GetChatMember
from aiogram.types import Update

from bot import access, chats, groups, handlers, texts
from bot.config import load_settings
from bot.db import Database
from bot.drafts import DraftStore
from bot.handlers import AppContext, build_dispatcher
from bot.limits import Throttle
from tests.conftest import ENV, GROUP, USER, Clock
from tests.fake_session import BOT_ID, FakeSession, _member

ROOT = Path(__file__).resolve().parent.parent
A, B, C, D, E = -1001000000001, -1001000000002, -1001000000003, -1001000000004, -1001000000005
NEW = -1009999999991
NEW2 = -1009999999992
ADDER = {"id": 777001, "is_bot": False, "first_name": "AdderMarker", "username": "adder_marker"}
GM = TelegramMigrateToChat  # shorthand used in scripted faults


def quota_total(h) -> int:
    return h.rows("SELECT COALESCE(SUM(count), 0) FROM quota")[0][0]


def err(cls: type, text: str = "x", **kw: Any) -> BaseException:
    return cls(method=GetChatMember(chat_id=1, user_id=1), message=text, **kw)


class G:
    """A bot with an empty (or prepared) groups table; no legacy group unless asked for."""

    def __init__(self, tmp_path: Path, name: str = "g.db", wide_throttle: bool = True) -> None:
        env = {k: v for k, v in ENV.items() if k != "GROUP_CHAT_ID"}
        self.path = tmp_path / name
        self.settings = load_settings({**env, "DATABASE_PATH": str(self.path)})
        self.session = FakeSession()
        self.session.members = {BOT_ID: "left", USER: "member"}
        self.clock = Clock()
        self.db = Database(str(self.path), tz=self.settings.tz)
        self.ctx = AppContext(
            self.settings,
            self.db,
            DraftStore(lambda: self.clock.mono),
            bot_username="gossip_test_bot",
            bot_id=BOT_ID,
            now=lambda: self.clock.wall,
            mono=lambda: self.clock.mono,
            reconcile_pace=0,
        )
        if wide_throttle:
            self.ctx.chat_throttle = Throttle(capacity=10_000, refill=1000.0, max_entries=1000)
        self.bot = Bot("123456:TESTTOKEN", session=self.session)
        self.dp = build_dispatcher(self.ctx)
        self.ids = itertools.count(1)

    def run(self, coro: Any) -> Any:
        return asyncio.run(coro)

    async def feed(self, data: dict[str, Any]) -> None:
        update = Update.model_validate(
            {"update_id": next(self.ids), **data}, context={"bot": self.bot}
        )
        await self.dp.feed_update(self.bot, update)

    def mcm_data(
        self, chat: int, status: str, ctype: str = "supergroup", title: str | None = "Тест"
    ) -> dict[str, Any]:
        new = _member(BOT_ID, status, True).model_dump(exclude_none=True)
        old = _member(BOT_ID, "left", True).model_dump(exclude_none=True)
        chat_obj: dict[str, Any] = {"id": chat, "type": ctype}
        if title is not None:
            chat_obj["title"] = title
        return {
            "my_chat_member": {
                "chat": chat_obj,
                "from": ADDER,
                "date": self.clock.wall,
                "old_chat_member": old,
                "new_chat_member": new,
            }
        }

    async def mcm(self, chat: int, status: str, **kw: Any) -> None:
        await self.feed(self.mcm_data(chat, status, **kw))

    async def service(self, chat: int, ctype: str = "supergroup", **fields: Any) -> None:
        msg = {
            "message_id": next(self.ids),
            "date": self.clock.wall,
            "chat": {"id": chat, "type": ctype},
            "from": ADDER,
            **fields,
        }
        await self.feed({"message": msg})

    # --- raw access for assertions ---------------------------------------------------------
    def row(self, chat: int) -> dict[str, Any] | None:
        cur = self.db.conn.execute("SELECT * FROM groups WHERE chat_id=?", (chat,))
        found = cur.fetchone()
        if found is None:
            return None
        return dict(zip([d[0] for d in cur.description], found, strict=True))

    def count(self) -> int:
        return groups.count_rows(self.db)

    def add(
        self,
        chat: int,
        status: str = "pending",
        registered: str = "2023-01-01",
        legacy: int = 0,
        welcome: int = 0,
        changed_at: int | None = None,
    ) -> int:
        if changed_at is None:  # a fresh pending row is not yet old enough to be purged (D37-2)
            changed_at = self.clock.wall if status == "pending" else 0
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO groups (chat_id, token, scope, status, legacy, registered, "
                "changed_at, welcome) VALUES (?, lower(hex(randomblob(10))), "
                "lower(hex(randomblob(10))), ?, ?, ?, ?, ?)",
                (chat, status, legacy, registered, changed_at, welcome),
            )
            return int(cur.lastrowid or 0)

    def add_pub(self, gid: int, chat: int) -> None:
        with self.db.tx() as conn:
            number = conn.execute(
                "UPDATE groups SET next_number = next_number + 1 WHERE id=? "
                "RETURNING next_number - 1",
                (gid,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO publications (group_id, number, chat_id, kind, status, day) "
                "VALUES (?, ?, ?, 'gossip', 'unknown', '2023-01-01')",
                (gid, number, chat),
            )

    def add_member(self, gid: int) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO members (key, group_id) VALUES (lower(hex(randomblob(32))), ?)",
                (gid,),
            )

    def group(self, chat: int) -> groups.Group:
        found = groups.by_chat(self.db, chat)
        assert found is not None
        return found

    def calls(self, name: str) -> list[dict[str, Any]]:
        return self.session.sent(None, name)


@pytest.fixture
def g(tmp_path: Path):
    bot = G(tmp_path)
    yield bot
    bot.db.conn.close()


# ----------------------------------------------------------------------- the status function
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("left", "inactive"),
        ("kicked", "inactive"),
        ("creator", "active"),
        ("administrator", "active"),
        ("admin_del", "active"),
        ("admin_nodel", "pending"),
        ("member", "pending"),
        ("restricted_in", "pending"),
        ("restricted_out", "pending"),
    ],
)
def test_want_maps_every_chat_member_status(status, expected):
    assert groups.want(_member(BOT_ID, status, True)) == expected


# ------------------------------------------------------------------------------ transitions
def test_none_to_pending_registers_the_row_with_the_welcome_armed(g):
    g.run(g.mcm(A, "member", title="  Наші‮ друзі\n"))
    row = g.row(A)
    assert row is not None
    assert (row["status"], row["welcome"], row["legacy"]) == ("pending", 1, 0)
    assert row["title"] == "Наші друзі" and row["registered"] == "2023-11-15"
    assert re.fullmatch(r"[0-9a-f]{20}", row["token"]) and re.fullmatch(
        r"[0-9a-f]{20}", row["scope"]
    )
    assert row["scope"] != str(A) and row["next_number"] == 1
    assert g.ctx.runtime(row["id"]).dirty  # a payload never raises: a live read follows


def test_a_payload_claiming_admin_registers_pending_only_until_the_live_read(g):
    g.session.chats[A] = "admin_del"
    g.run(g.mcm(A, "admin_del"))
    assert g.row(A)["status"] == "pending"
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    row = g.row(A)
    assert (row["status"], row["welcome"]) == ("active", 2)
    assert not g.ctx.runtime(row["id"]).dirty


def test_pending_to_active_to_pending_to_active_keeps_the_welcome_flags_right(g):
    g.session.chats[A] = "admin_del"
    g.run(g.mcm(A, "member"))
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("active", 2)
    g.run(g.mcm(A, "admin_nodel"))  # demoted: lowered at once, welcome re-armed (nothing sent)
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("pending", 1)
    g.run(chats.reconcile_tick(g.ctx, g.bot))  # the live read still says admin: restored
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("active", 2)


def test_demotion_with_the_welcome_already_claimed_does_not_rearm_it(g):
    gid = g.add(A, "active", welcome=0)
    g.run(g.mcm(A, "member"))
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("pending", 0)
    assert gid == g.row(A)["id"]


@pytest.mark.parametrize("gone", ["left", "kicked"])
def test_any_to_inactive_clears_the_welcome_and_keeps_every_record(g, gone):
    gid = g.add(A, "active", welcome=2)
    g.add_pub(gid, A)
    g.add_member(gid)
    g.run(g.mcm(A, gone))
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("inactive", 0)
    n_pub = g.db.conn.execute("SELECT COUNT(*) FROM publications").fetchone()[0]
    n_mem = g.db.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    assert (n_pub, n_mem) == (1, 1)  # R91


def test_inactive_to_pending_when_readded_arms_the_welcome_again(g):
    g.add(A, "inactive")
    g.run(g.mcm(A, "member"))
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("pending", 1)


def test_inactive_found_active_by_a_live_read_is_welcomed_once_more(g):
    g.add(A, "inactive", welcome=0)
    g.session.chats[A] = "creator"
    g.run(g.mcm(A, "creator"))
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("active", 2)


@pytest.mark.parametrize("gone", ["left", "kicked"])
def test_removal_of_an_unknown_chat_stores_nothing(g, gone):
    g.run(g.mcm(A, gone))
    assert g.count() == 0 and not g.ctx.runtimes


def test_every_payload_asks_for_a_live_read_even_a_noop_one(g):
    gid = g.add(A, "active")
    g.run(g.mcm(A, "creator"))
    assert g.row(A)["status"] == "active" and g.ctx.runtime(gid).dirty


# ---------------------------------------------------------- duplicates, order, concurrency
def test_the_same_update_many_times_and_concurrently_creates_one_row(g):
    async def go() -> None:
        await asyncio.gather(*(g.mcm(A, "member") for _ in range(25)))
        for _ in range(5):
            await g.mcm(A, "member")

    g.run(go())
    assert g.count() == 1 and g.row(A)["status"] == "pending"


def test_concurrent_updates_for_many_chats_each_create_exactly_one_row(g, monkeypatch):
    monkeypatch.setattr(groups, "MAX_REGISTRATIONS_PER_DAY", 10_000)  # D37-2: not under test
    chat_ids = [-1002000000000 - i for i in range(30)]

    async def go() -> None:
        await asyncio.gather(*(g.mcm(c, "member") for c in chat_ids for _ in range(3)))

    g.run(go())
    assert g.count() == 30
    assert {r[0] for r in g.db.conn.execute("SELECT token FROM groups")}.__len__() == 30


def test_stale_left_after_a_readd_lowers_the_row_and_the_live_read_restores_it(g):
    g.session.chats[A] = "admin_del"
    g.run(g.mcm(A, "member"))
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "active"
    g.run(g.mcm(A, "left"))  # arrives late
    assert g.row(A)["status"] == "inactive"
    assert g.ctx.runtime(g.row(A)["id"]).dirty
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "active"


def test_stale_member_after_a_real_removal_is_corrected_by_the_live_read(g):
    gid = g.add(A, "inactive")
    g.session.chats[A] = "left"
    g.run(g.mcm(A, "administrator"))
    assert g.row(A)["status"] == "pending"
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("inactive", 0)
    assert not g.ctx.runtime(gid).dirty


@pytest.mark.parametrize("order", list(itertools.permutations(["member", "creator", "left"])))
def test_three_updates_in_any_order_converge_to_the_live_state(g, order):
    g.session.chats[A] = "creator"
    for status in order:
        g.run(g.mcm(A, status))
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.count() <= 1
    row = g.row(A)
    if row is None:  # "left" came first for an unknown chat: nothing was stored, the rest did
        pytest.fail("a later update must register")
    assert row["status"] == "active"


# ------------------------------------------------------------------------------- throttle
def test_per_chat_throttle_drops_the_flood_and_a_live_read_catches_up(tmp_path):
    g = G(tmp_path, wide_throttle=False)
    g.session.chats[A] = "creator"
    g.run(g.mcm(A, "member"))  # registers (1 of 5 tokens)
    for _ in range(10):
        g.run(g.mcm(A, "left"))
    assert g.row(A)["status"] == "inactive"
    # the budget is spent: this one is dropped, only the dirty flag is set
    g.ctx.runtime(g.row(A)["id"]).dirty = False
    g.run(g.mcm(A, "member"))
    assert g.row(A)["status"] == "inactive" and g.ctx.runtime(g.row(A)["id"]).dirty
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "active"
    g.clock.advance(100)
    g.run(g.mcm(A, "member"))  # refilled
    g.db.conn.close()


def test_throttled_updates_of_unknown_chats_store_nothing_and_the_table_is_bounded(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(groups, "MAX_REGISTRATIONS_PER_DAY", 10_000)  # D37-2: not under test
    g = G(tmp_path, wide_throttle=False)
    g.ctx.chat_throttle = Throttle(capacity=1, refill=0.0, max_entries=50)
    for i in range(200):
        g.run(g.mcm(-1003000000000 - (i % 100), "member"))
    assert g.count() == 100 and len(g.ctx.chat_throttle) <= 50
    g.run(g.mcm(-1003000000000, "member"))
    assert g.count() == 100
    g.db.conn.close()


def test_the_default_chat_throttle_is_five_burst_and_ten_seconds_per_token(tmp_path):
    g = G(tmp_path, wide_throttle=False)
    t = g.ctx.chat_throttle
    assert (t.capacity, t.refill, t.max_entries) == (5.0, 0.1, 1000)
    g.db.conn.close()


# ---------------------------------------------------------------- ignored and forged payloads
@pytest.mark.parametrize("ctype", ["channel", "private"])
def test_channels_and_private_chats_are_ignored(g, ctype):
    chat = A if ctype == "channel" else 4242
    g.run(g.mcm(chat, "administrator", ctype=ctype))
    assert g.count() == 0 and not g.session.calls


@pytest.mark.parametrize("chat", [1, 0, -(10**14), 10**12])
def test_odd_chat_ids_are_ignored(g, chat):
    g.run(g.mcm(chat, "member"))
    assert g.count() == 0


def test_a_payload_about_somebody_else_is_ignored(g):
    data = g.mcm_data(A, "member")
    data["my_chat_member"]["new_chat_member"]["user"]["id"] = 31337
    g.run(g.feed(data))
    assert g.count() == 0


def test_a_group_may_have_a_missing_or_hostile_title(g):
    g.run(g.mcm(A, "member", title=None))
    g.run(g.mcm(B, "member", title="‮​\x00\x1b[31m" + "ы" * 200))
    assert g.row(A)["title"] == ""
    assert g.row(B)["title"] == "[31m" + "ы" * 60 and len(g.row(B)["title"]) == 64


def test_clean_title_rules():
    assert groups.clean_title(None) == "" and groups.clean_title("   ") == ""
    assert groups.clean_title("a  b\t\nc") == "a b c"
    assert groups.clean_title("a⁦b⁩‏") == "ab"
    assert groups.clean_title("x" * 100) == "x" * 64


# ------------------------------------------------------------------------------------ caps
def test_row_cap_makes_the_bot_leave_and_store_nothing(g, monkeypatch):
    monkeypatch.setattr(groups, "MAX_ROWS", 3)
    for chat in (A, B, C, D):
        g.run(g.mcm(chat, "member"))
    assert g.count() == 3 and g.row(D) is None
    assert [c["chat_id"] for c in g.calls("LeaveChat")] == [D]
    g.run(g.mcm(A, "member"))  # a known chat is never refused by the cap
    assert g.count() == 3 and len(g.calls("LeaveChat")) == 1


def test_leave_chat_failure_is_swallowed(g, monkeypatch):
    monkeypatch.setattr(groups, "MAX_ROWS", 0)
    g.session.script("LeaveChat", err(TelegramForbiddenError, "kicked"))
    g.run(g.mcm(A, "member"))
    assert g.count() == 0 and len(g.calls("LeaveChat")) == 1


def test_active_cap_keeps_the_new_group_pending_when_nobody_can_be_evicted(g, monkeypatch):
    monkeypatch.setattr(groups, "MAX_ACTIVE", 2)
    for chat in (A, B):
        g.add(chat, "active", registered="2023-11-14")  # too young to evict
    g.add(C, "active", registered="2023-01-01", legacy=1)  # legacy is never evicted
    g.session.chats[D] = "creator"
    g.run(g.mcm(D, "member"))
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(D)["status"] == "pending"
    assert groups.count_active(g.db) == 3 and not g.calls("LeaveChat")


def test_eviction_of_an_idle_old_group_makes_room_and_the_bot_leaves_it(g, monkeypatch):
    monkeypatch.setattr(groups, "MAX_ACTIVE", 2)
    old = g.add(A, "active", registered="2023-11-01")
    keep = g.add(B, "active", registered="2023-11-01")
    g.add_member(keep)  # has members: never evicted
    g.session.chats[D] = "creator"
    g.run(g.mcm(D, "member"))
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "inactive" and g.row(A)["id"] == old
    assert g.row(D)["status"] == "active" and g.row(B)["status"] == "active"
    assert [c["chat_id"] for c in g.calls("LeaveChat")] == [A]


@pytest.mark.parametrize("blocker", ["publication", "member", "legacy", "young"])
def test_eviction_skips_groups_with_history_members_legacy_or_age_below_seven_days(g, blocker):
    reg = "2023-11-10" if blocker == "young" else "2023-11-01"  # now = 2023-11-14
    gid = g.add(A, "active", registered=reg, legacy=int(blocker == "legacy"))
    if blocker == "publication":
        g.add_pub(gid, A)
    if blocker == "member":
        g.add_member(gid)
    assert groups.evictable(g.db, "2023-11-14") is None


def test_eviction_picks_the_oldest_row_and_exactly_seven_days_qualifies(g):
    g.add(A, "active", registered="2023-11-07")
    g.add(B, "active", registered="2023-11-01")
    assert groups.evictable(g.db, "2023-11-14").chat_id == A  # lowest id among the eligible
    assert groups.evictable(g.db, "2023-11-13") is not None
    assert groups.evictable(g.db, "2023-11-12").chat_id == B


def test_the_default_caps_are_the_decided_ones():
    assert (groups.MAX_ACTIVE, groups.MAX_ROWS, groups.PURGE_AFTER) == (100, 500, 30 * 86400)


# --------------------------------------------------------------------------- reconcile
def test_reconcile_network_errors_change_nothing_and_stay_dirty(g):
    gid = g.add(A, "active")
    g.ctx.runtime(gid).dirty = True
    for fault in (
        ConnectionError("x"),
        err(TelegramNetworkError, "net"),
        err(TelegramRetryAfter, "slow", retry_after=3),
        err(TelegramBadRequest, "Bad Request: something else"),
        RuntimeError("boom"),
    ):
        g.session.script("GetChatMember", fault, A)
        g.run(chats.reconcile_tick(g.ctx, g.bot))
        assert g.row(A)["status"] == "active" and g.ctx.runtime(gid).dirty, repr(fault)


@pytest.mark.parametrize(
    "fault",
    [
        err(TelegramForbiddenError, "Forbidden: bot was kicked"),
        err(TelegramBadRequest, "chat not found"),
    ],
)
def test_reconcile_forbidden_or_chat_not_found_means_inactive(g, fault):
    gid = g.add(A, "active", welcome=2)
    g.ctx.runtime(gid).dirty = True
    g.session.script("GetChatMember", fault, A)
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert (g.row(A)["status"], g.row(A)["welcome"]) == ("inactive", 0)
    assert not g.ctx.runtime(gid).dirty


def test_reconcile_applies_the_live_status_unconditionally_and_refreshes_the_title(g):
    gid = g.add(A, "pending")
    g.ctx.runtime(gid).dirty = True
    g.session.chats[A] = "admin_del"
    g.session.titles[A] = "  Нова‮ назва\n"
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "active" and g.row(A)["title"] == "Нова назва"
    g.session.chats[A] = "admin_nodel"
    g.ctx.runtime(gid).dirty = True
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "pending"


def test_a_failing_title_lookup_does_not_block_the_status(g):
    gid = g.add(A, "pending")
    g.ctx.runtime(gid).dirty = True
    g.session.chats[A] = "creator"
    g.session.script("GetChat", err(TelegramForbiddenError, "no"), A)
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "active" and g.row(A)["title"] == ""


@pytest.mark.parametrize("ctype", ["channel", "private"])
def test_a_row_whose_chat_is_not_a_group_goes_inactive(g, ctype):
    gid = g.add(A, "pending")
    g.ctx.runtime(gid).dirty = True
    g.session.chats[A] = "creator"
    g.session.chat_types[A] = ctype
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "inactive"


def test_at_most_five_dirty_groups_per_tick_lowest_id_first(g):
    ids = [g.add(-1004000000000 - i, "pending") for i in range(8)]
    for gid in ids:
        g.ctx.runtime(gid).dirty = True
        g.session.chats[-1004000000000 - (gid - ids[0])] = "creator"
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    asked = [c["chat_id"] for c in g.calls("GetChatMember")]
    assert asked == [-1004000000000 - i for i in range(5)]
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert groups.count_active(g.db) == 8


def test_a_payload_during_the_live_read_wins_and_keeps_the_group_dirty(g):
    gid = g.add(A, "pending")
    g.ctx.runtime(gid).dirty = True
    g.session.chats[A] = "creator"
    gate = asyncio.Event()
    g.session.script("GetChatMember", gate, A)

    async def go() -> None:
        task = asyncio.create_task(chats.reconcile_tick(g.ctx, g.bot))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await g.mcm(A, "member")  # arrives while the call is in flight
        gate.set()
        await task

    g.run(go())
    assert g.row(A)["status"] == "active" and g.ctx.runtime(gid).dirty


def test_reconcile_of_a_group_deleted_meanwhile_drops_its_runtime(g):
    gid = g.add(A, "pending")
    g.ctx.runtime(gid).dirty = True
    with g.db.tx() as conn:
        conn.execute("DELETE FROM groups WHERE id=?", (gid,))
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert gid not in g.ctx.runtimes and not g.session.calls


def test_startup_reconcile_covers_every_row_including_inactive_and_survives_errors(g):
    g.add(A, "pending", legacy=1)
    g.add(B, "inactive", registered="2023-11-14", changed_at=g.clock.wall)
    g.add(C, "active")
    g.add(D, "active")
    g.session.chats.update({A: "creator", B: "creator", C: "left"})
    g.session.script("GetChatMember", RuntimeError("boom"), D)
    g.run(chats.startup_reconcile(g.ctx, g.bot))
    asked = [c["chat_id"] for c in g.calls("GetChatMember")]
    assert asked == [A, B, C, D]  # legacy first, then by id; nothing fatal
    status = {c: g.row(c)["status"] for c in (A, B, C, D)}
    assert status == {A: "active", B: "active", C: "inactive", D: "active"}
    assert g.ctx.runtime(g.row(D)["id"]).dirty  # retried by the loop


def test_startup_with_zero_groups_is_fine(g):
    g.run(chats.startup_reconcile(g.ctx, g.bot))
    assert not g.session.calls and g.count() == 0


def test_the_loop_runs_the_startup_reconcile_then_ticks_and_stops_on_cancel(g):
    gid = g.add(A, "pending")
    g.session.chats[A] = "creator"
    g.ctx.reconcile_interval = 0.01

    async def go() -> None:
        await g.dp.emit_startup(bot=g.bot)
        for _ in range(200):
            if g.row(A)["status"] == "active":
                break
            await asyncio.sleep(0.01)
        g.session.chats[A] = "member"
        g.ctx.runtime(gid).dirty = True
        for _ in range(200):
            if g.row(A)["status"] == "pending":
                break
            await asyncio.sleep(0.01)
        await g.dp.emit_shutdown()

    g.run(go())
    assert g.row(A)["status"] == "pending" and g.ctx.reconcile_task is None


# ---------------------------------------------------------------------------------- purge
def test_empty_inactive_rows_are_purged_after_thirty_days_with_their_runtime(g):
    now = g.clock.wall
    old = g.add(A, "inactive", changed_at=now - 30 * 86400)
    g.add_member(old)
    young = g.add(B, "inactive", changed_at=now - 30 * 86400 + 1)
    kept = g.add(C, "inactive", changed_at=now - 90 * 86400)
    g.add_pub(kept, C)
    live = g.add(D, "pending", changed_at=now)
    g.ctx.runtime(old).dirty = True
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A) is None and g.row(B) and g.row(C) and g.row(D)
    assert g.db.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0
    assert old not in g.ctx.runtimes
    assert {young, kept, live} <= {r[0] for r in g.db.conn.execute("SELECT id FROM groups")}


# ------------------------------------------------------------------------------- migration
def _seed_two_signals(g: G, signal: str, origin: groups.Group) -> Any:
    if signal == "old":  # service message in the old chat
        return g.service(A, "group", migrate_to_chat_id=NEW)
    if signal == "new":  # service message in the new chat
        return g.service(NEW, "supergroup", migrate_from_chat_id=A)

    async def api() -> None:  # TelegramMigrateToChat from an API call about the old chat
        g.session.script(
            "GetChatMember", GM(method=GetChat(chat_id=A), message="m", migrate_to_chat_id=NEW), A
        )
        await chats.reconcile_group(g.ctx, g.bot, origin)

    return api()


@pytest.mark.parametrize("signal", ["old", "new", "api"])
def test_each_migration_signal_alone_moves_the_row(g, signal):
    gid = g.add(A, "active", welcome=0)
    g.run(_seed_two_signals(g, signal, g.group(A)))
    assert g.count() == 1
    row = g.row(NEW)
    assert row is not None and row["id"] == gid and row["status"] == "active"
    assert g.row(A) is None and g.ctx.runtime(gid).dirty  # rights unknown: a live read follows


@pytest.mark.parametrize("order", list(itertools.permutations(["old", "new", "api"])))
def test_the_three_signals_in_any_order_move_the_row_exactly_once(g, order):
    gid = g.add(A, "active", legacy=1)
    g.add_pub(gid, A)
    scope = g.db.conn.execute("SELECT scope, token FROM groups").fetchone()
    origin = g.group(A)

    async def go() -> None:
        for signal in order:
            await _seed_two_signals(g, signal, origin)

    g.run(go())
    assert g.count() == 1 and g.row(NEW)["id"] == gid
    assert g.db.conn.execute("SELECT scope, token FROM groups").fetchone() == scope
    assert g.db.conn.execute("SELECT chat_id FROM publications").fetchone() == (A,)  # D33


def test_signals_arriving_concurrently_are_idempotent(g):
    gid = g.add(A, "active")

    async def go() -> None:
        await asyncio.gather(
            g.service(A, "group", migrate_to_chat_id=NEW),
            g.service(NEW, "supergroup", migrate_from_chat_id=A),
            g.service(A, "group", migrate_to_chat_id=NEW),
        )

    g.run(go())
    assert g.count() == 1 and g.row(NEW)["id"] == gid


@pytest.mark.parametrize("before", [True, False])
def test_my_chat_member_of_the_new_chat_around_the_migration_never_duplicates(g, before):
    gid = g.add(A, "active")

    async def go() -> None:
        if before:
            await g.mcm(NEW, "member")
        await g.service(A, "group", migrate_to_chat_id=NEW)
        if not before:
            await g.mcm(NEW, "member")

    g.run(go())
    assert g.count() == 1 and g.row(NEW)["id"] == gid
    # a plain-member payload after the move lowers the row (a live read raises it again)
    assert g.row(NEW)["status"] == ("active" if before else "pending")


def test_an_empty_row_of_the_new_chat_is_merged_away_with_its_members_and_welcome(g):
    gid = g.add(A, "active")
    empty = g.add(NEW, "pending", welcome=1)
    g.add_member(empty)
    g.ctx.runtime(empty).dirty = True
    g.run(g.service(A, "group", migrate_to_chat_id=NEW))
    assert g.count() == 1 and g.row(NEW)["id"] == gid
    assert g.db.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0
    g.run(chats.reconcile_tick(g.ctx, g.bot))  # the dead runtime is dropped
    assert empty not in g.ctx.runtimes


def test_a_new_row_with_data_is_a_conflict_both_rows_stay_and_the_old_one_goes_inactive(g):
    old = g.add(A, "active")
    new = g.add(NEW, "active")
    g.add_pub(new, NEW)
    g.run(g.service(A, "group", migrate_to_chat_id=NEW))
    assert g.count() == 2 and g.row(A)["id"] == old and g.row(NEW)["id"] == new
    assert g.ctx.runtime(old).halted and g.ctx.runtime(old).dirty  # brief per-group guard
    g.session.script(
        "GetChatMember", GM(method=GetChat(chat_id=A), message="m", migrate_to_chat_id=NEW), A
    )
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    assert g.row(A)["status"] == "inactive" and not g.ctx.runtime(old).halted
    assert g.row(NEW)["status"] == "active"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (A, A),
        (A, -555),  # no -100 prefix
        (A, 5),
        (B, NEW),  # no row for old: nothing to move
        (A, -(10**14)),
    ],
)
def test_invalid_or_unknown_migrations_change_nothing(g, old, new):
    g.add(A, "active")
    assert groups.migrate(g.db, old, new, 1)[0] in {"invalid", "noop"}
    assert g.row(A) is not None and g.count() == 1


def test_a_migration_message_from_a_private_chat_or_with_both_fields_is_not_trusted(g):
    g.add(A, "active")
    g.run(g.service(4242, "private", migrate_to_chat_id=NEW))
    assert g.row(A) is not None and g.row(NEW) is None
    g.run(g.service(NEW2, "supergroup", migrate_from_chat_id=B))  # B is not a row
    assert g.count() == 1


def test_other_group_messages_are_never_read_or_answered(g):
    g.add(A, "active")
    g.run(g.service(A, "supergroup", text="/start secret chatter"))
    g.run(g.service(A, "supergroup", text="hello", entities=[]))
    assert not g.session.calls and g.row(A)["status"] == "active"


def test_group_migration_is_throttled_per_chat_and_still_converges(tmp_path):
    g = G(tmp_path, wide_throttle=False)
    g.ctx.chat_throttle = Throttle(capacity=1, refill=0.0, max_entries=10)
    gid = g.add(A, "active")
    g.run(g.service(A, "group", text="a"))  # not a signal: not even counted
    g.run(g.service(A, "group", migrate_to_chat_id=NEW))
    assert g.row(NEW)["id"] == gid
    g.db.conn.close()


# ------------------------------------- the single legacy group with a draft in flight (R80)
def migration_service(h, chat: int, **fields: Any) -> dict[str, Any]:
    return {"message": h._msg(USER, chat, "supergroup", **fields)}


def test_draft_in_preview_during_migration_is_published_to_the_new_chat(h):
    async def go() -> None:
        await h.draft()
        nonce = h.nonce()
        await h.feed(migration_service(h, GROUP, migrate_to_chat_id=NEW))
        assert h.group_chat() == NEW and not h.rt.halted
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert h.group_posts() == [] and len(h.session.sent(NEW)) == 1
    assert h.rows("SELECT chat_id, status FROM publications") == [(NEW, "published")]


def test_draft_in_sending_state_when_the_send_hits_the_old_chat_is_refunded_and_retryable(h):
    gate = asyncio.Event()

    async def go() -> None:
        await h.draft()
        nonce = h.nonce()
        fault = TelegramMigrateToChat(
            method=GetChat(chat_id=1), message="migrated", migrate_to_chat_id=NEW
        )
        h.session.script("SendMessage", (gate, fault), GROUP)
        task = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert h.ctx.drafts.get(USER).state == "sending"
        await h.feed(migration_service(h, NEW, migrate_from_chat_id=GROUP))
        gate.set()
        await task
        assert h.ctx.drafts.get(USER).state == "preview"  # D5: back to preview
        assert h.rows("SELECT status, owner_hash FROM publications") == [("failed", None)]
        assert quota_total(h) == 0 and h.last_texts() == texts.PUBLISH_FAILED
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert h.group_chat() == NEW and len(h.session.sent(NEW)) == 1


def test_draft_in_sending_state_when_the_send_wins_keeps_its_old_chat_and_falls_under_d33(h):
    gate = asyncio.Event()

    async def go() -> None:
        await h.draft()
        nonce = h.nonce()
        h.session.script("SendMessage", gate, GROUP)
        task = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        for _ in range(20):
            await asyncio.sleep(0)
        await h.feed(migration_service(h, GROUP, migrate_to_chat_id=NEW))
        gate.set()
        await task

    h.run(go())
    (row,) = h.rows("SELECT chat_id, status FROM publications")
    assert row == (GROUP, "published")
    assert h.gc.db.get_pub(1) is None and h.gc.db.owned_rows() == []  # unreachable (D33)


def test_after_migration_old_message_ids_get_zero_api_calls(h):
    old_owned = h.seed(uid=USER)
    old_ttl = h.seed(uid=USER, delete_at=h.clock.wall + 600)
    parent = h.seed(uid=OTHER_USER)

    async def go() -> None:
        await h.feed(migration_service(h, GROUP, migrate_to_chat_id=NEW))
        before = len(h.session.calls)
        await h.press(USER, f"dl:{old_owned}")
        await h.press(USER, f"dy:{old_owned}")
        await h.press(USER, f"rp:{parent}")
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, f"/start p_{parent}")
        h.clock.advance(3600)
        await handlers.ttl_tick(h.ctx, h.bot)
        await h.say(USER, texts.BTN_MY)
        assert h.session.calls[before:]  # only DMs and alerts
        h.calls_after = h.session.calls[before:]

    h.run(go())
    names = {name for name, _ in h.calls_after}
    assert names <= {"SendMessage", "AnswerCallbackQuery", "GetChatMember"}
    assert not [
        p for n, p in h.calls_after if n != "GetChatMember" and p.get("chat_id") in (GROUP, NEW)
    ]
    assert not h.session.sent(None, "DeleteMessage")
    assert h.status_of(old_owned) == "published" and h.status_of(old_ttl) == "published"
    assert texts.DELETE_NOT_FOUND_ALERT in [
        p.get("text") for p in h.session.sent(None, "AnswerCallbackQuery")
    ]


def test_ttl_worker_stops_a_batch_in_flight_when_the_group_migrates(h):
    ids = [h.seed(uid=USER, delete_at=h.clock.wall - 1) for _ in range(3)]
    h.session.script(
        "DeleteMessage",
        TelegramMigrateToChat(
            method=GetChat(chat_id=1), message="migrated", migrate_to_chat_id=NEW
        ),
    )
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert len(h.session.sent(None, "DeleteMessage")) == 1 and h.group_chat() == NEW
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert len(h.session.sent(None, "DeleteMessage")) == 1
    assert {h.status_of(i) for i in ids} == {"published"}


# ------------------------------------------------------------------------- access.enter
OTHER_USER = 535353535


def entered(h, status: str, **kw: Any) -> Any:
    with h.db.tx() as conn:
        conn.execute("UPDATE groups SET status=? WHERE id=?", (status, h.group.id))
    return h.run(
        access.enter(h.ctx, h.bot, kw.get("uid", USER), h.group, admin=kw.get("admin", False))
    )


def test_enter_gives_a_context_only_to_a_live_member_of_an_active_group(h):
    gc = entered(h, "active")
    assert gc.group.id == h.group.id and gc.group.status == "active"
    assert [c["user_id"] for c in h.session.sent(None, "GetChatMember")] == [USER]


@pytest.mark.parametrize("status", ["pending", "inactive"])
def test_enter_refuses_a_member_of_a_group_that_is_not_active(h, status):
    assert entered(h, status) == access.Refusal("inactive")


def test_a_non_member_learns_nothing_about_the_group_status(h):
    h.session.members.pop(USER)
    assert entered(h, "inactive") == access.Refusal("not_member")


def test_enter_refuses_a_halted_group_and_a_missing_group(h):
    h.rt.halted = True
    assert entered(h, "active") == access.Refusal("inactive")
    assert h.run(access.enter(h.ctx, h.bot, USER, None)) == access.Refusal("inactive")


def test_enter_fails_closed_on_an_api_error_and_checks_admin_rights_live(h):
    h.session.script("GetChatMember", RuntimeError("x"), GROUP)
    assert entered(h, "active") == access.Refusal("unavailable")
    assert entered(h, "active", admin=True) == access.Refusal("not_admin")
    h.make_admin(USER)
    assert entered(h, "active", admin=True).group.id == h.group.id


def test_enter_reads_the_status_again_after_the_membership_call(h):
    gate = asyncio.Event()
    h.session.script("GetChatMember", gate, GROUP)

    async def go() -> Any:
        task = asyncio.create_task(access.enter(h.ctx, h.bot, USER, h.group))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        with h.db.tx() as conn:
            conn.execute("UPDATE groups SET status='pending' WHERE id=?", (h.group.id,))
        gate.set()
        return await task

    assert h.run(go()) == access.Refusal("inactive")


def test_enter_follows_the_row_to_the_new_chat_after_a_migration(h):
    h.set_group_chat(NEW)
    assert h.run(access.enter(h.ctx, h.bot, USER, h.group)).group.chat_id == NEW
    assert h.session.sent(None, "GetChatMember")[0]["chat_id"] == NEW


def test_publishing_rechecks_the_group_status_after_the_membership_await(h):
    gate = asyncio.Event()

    async def go() -> None:
        await h.draft()
        nonce = h.nonce()
        h.session.script("GetChatMember", gate, GROUP)
        task = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        for _ in range(20):
            await asyncio.sleep(0)
        with h.db.tx() as conn:
            conn.execute("UPDATE groups SET status='pending' WHERE id=?", (h.group.id,))
        gate.set()
        await task

    h.run(go())
    assert h.group_posts() == [] and h.rows("SELECT * FROM publications") == []
    assert h.ctx.drafts.get(USER).state == "preview"
    assert h.last_texts() == texts.BOT_UNAVAILABLE and quota_total(h) == 0


@pytest.mark.parametrize("status", ["pending", "inactive"])
def test_every_entry_point_answers_unavailable_for_a_group_that_is_not_active(h, status):
    with h.db.tx() as conn:
        conn.execute("UPDATE groups SET status=? WHERE id=?", (status, h.group.id))
    for text in ("/start", "/menu", "/stats", texts.BTN_TELL, texts.BTN_MY, "hi"):
        h.run(h.say(USER, text))
        assert h.last_texts() == texts.BOT_UNAVAILABLE, text
    h.make_admin(USER)  # an admin of a group that is not active is refused as well
    h.run(h.say(USER, "/moderation"))
    assert h.last_texts() == texts.BOT_UNAVAILABLE
    assert not h.group_posts()


def test_forbidden_on_a_group_send_marks_the_group_for_a_live_read(h):
    async def go() -> None:
        await h.draft()
        h.session.script(
            "SendMessage",
            TelegramBadRequest(
                method=GetChat(chat_id=1), message="Bad Request: not enough rights to send"
            ),
            GROUP,
        )
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.rt.dirty = False
    h.run(go())
    assert h.rt.dirty and h.last_texts() == texts.PUBLISH_FAILED


# --------------------------------------------------------------------------- zero groups
def test_with_zero_groups_every_private_entry_is_unavailable_and_calls_nothing(g):
    for text in ("/start", "/menu", "/help", "/stats", "/moderation", texts.BTN_TELL, "hi"):
        g.run(g.feed({"message": _private(g, text)}))
        assert g.session.sent(USER)[-1]["text"] == texts.BOT_UNAVAILABLE, text
    assert not g.session.sent(None, "GetChatMember")


def _private(g: G, text: str) -> dict[str, Any]:
    return {
        "message_id": next(g.ids),
        "date": g.clock.wall,
        "chat": {"id": USER, "type": "private"},
        "from": {"id": USER, "is_bot": False, "first_name": "Marker"},
        "text": text,
    }


def test_users_connect_to_a_registered_group_by_its_link_not_by_assumption(g):
    """R82: no legacy group and no record: nothing is assumed, a member opens the group's link
    (j_<token>) first; a second group stays unknown to the user until its own link is opened."""
    g.add(A, "active")
    g.session.members[USER] = "member"
    g.run(g.feed({"message": _private(g, "/menu")}))
    assert g.session.sent(USER)[-1]["text"] == texts.NOT_MEMBER
    g.run(g.feed({"message": _private(g, f"/start j_{g.row(A)['token']}")}))
    g.run(g.feed({"message": _private(g, "/menu")}))
    assert g.session.sent(USER)[-1]["text"] == texts.MENU_TEXT
    g.add(B, "active")
    g.run(g.feed({"message": _private(g, "/menu")}))
    assert g.session.sent(USER)[-1]["text"] == texts.MENU_TEXT  # B is not a candidate yet


# --------------------------------------------------------------------------------- privacy
def test_who_added_the_bot_never_reaches_the_database_or_the_logs(tmp_path, caplog):
    g = G(tmp_path)
    g.session.chats[A] = "creator"
    with caplog.at_level(logging.DEBUG):
        g.run(g.mcm(A, "member", title="Група"))
        g.run(g.mcm(B, "administrator"))
        g.run(g.mcm(A, "left"))
        g.run(g.mcm(A, "member"))
        g.run(chats.reconcile_tick(g.ctx, g.bot))
        g.run(g.service(A, "supergroup", migrate_to_chat_id=NEW))
    g.db.close()
    blob = b"".join(p.read_bytes() for p in tmp_path.glob("g.db*"))
    for marker in (b"AdderMarker", b"adder_marker", b"777001"):
        assert marker not in blob
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for marker in ("AdderMarker", "adder_marker", "777001"):
        assert marker not in logged
    assert "Група".encode() in blob  # only the cleaned title is kept


def test_nothing_that_handles_my_chat_member_reads_from_user_or_runs_sql():
    for name in ("chats.py", "groups.py"):
        text = (ROOT / "bot" / name).read_text(encoding="utf-8")
        assert "from_user" not in text, name
    chats_text = (ROOT / "bot" / "chats.py").read_text(encoding="utf-8")
    assert not re.search(r"\.conn\b|\.execute\(|\.tx\(", chats_text)  # SQL lives in groups.py


def test_handlers_never_build_a_user_facing_context_without_enter():
    text = (ROOT / "bot" / "handlers.py").read_text(encoding="utf-8")
    assert ".single()" not in text.replace("def single(", "")
    # ttl tick, the tests-only single(), and the draft's group (publish enters again)
    assert text.count("GroupContext.for_system(") == 3


def test_a_group_that_becomes_active_gets_job_baselines_without_losing_existing_ones(g):
    gid = g.add(A, "pending")
    g.add(B, "pending")
    g.session.chats.update({A: "creator", B: "creator"})
    with g.db.tx() as conn:
        conn.execute(
            "INSERT INTO bot_runs (group_id, job, period) "
            "SELECT id, 'since:digest', '123' FROM groups WHERE chat_id=?",
            (B,),
        )
    g.ctx.runtime(gid).dirty = True
    g.ctx.runtime(g.row(B)["id"]).dirty = True
    g.run(chats.reconcile_tick(g.ctx, g.bot))
    runs = dict(
        g.db.conn.execute(
            "SELECT job || '/' || group_id, period FROM bot_runs ORDER BY 1"
        ).fetchall()
    )
    assert {f"since:{t}/{gid}" for t in ("digest", "question", "night")} <= set(runs)
    assert runs[f"since:digest/{g.row(B)['id']}"] == "123"  # an existing baseline stays
