"""QA release 2.0 (T25): registration, status machine, welcome, migration signals, caps, fan-out."""

from __future__ import annotations

import asyncio

import pytest
from aiogram.exceptions import TelegramMigrateToChat

from bot import chats, groups, jobs, texts
from bot.db import GroupDB
from tests.fake_session import BOT_ID
from tests.test_qa_release20 import bot_event, set_bot, world

NEW = -1004000000001
U1, U2, U3 = 911000001, 911000002, 911000003


def row(h, chat):
    return groups.by_chat(h.db, chat)


def welcomes(h, chat):
    return [p for p in h.session.sent(chat) if p.get("text") == texts.WELCOME_GROUP]


async def settle(h, seconds=61):
    h.clock.advance(seconds)
    await chats.reconcile_tick(h.ctx, h.bot)
    await jobs.tick(h.ctx, h.bot)


# --- R77 registration -----------------------------------------------------------------------
def test_registration_activation_duplicates_and_welcome_once(tmp_path):
    async def go():
        h = world(tmp_path)
        set_bot(h, NEW, "creator", "Нова")
        for _ in range(3):
            await bot_event(h, NEW, "creator", "Нова")
        await asyncio.gather(*[bot_event(h, NEW, "creator", "Нова") for _ in range(20)])
        rows = [g for g in groups.all_groups(h.db) if g.chat_id == NEW]
        assert len(rows) == 1 and rows[0].status == "pending" and rows[0].title == "Нова"
        assert len(rows[0].token) == 20 and rows[0].scope != str(NEW)  # R81, R87: random
        await settle(h, 0)
        assert row(h, NEW).status == "active"
        assert welcomes(h, NEW) == []  # armed, but settled for 60 s first (s6)
        for _ in range(4):
            await settle(h)
        sent = welcomes(h, NEW)
        assert len(sent) == 1
        url = sent[0]["reply_markup"]["inline_keyboard"][0][0]["url"]
        assert url.endswith(f"?start=j_{row(h, NEW).token}")
        return h

    asyncio.run(go())


def test_non_groups_and_foreign_payloads_register_nothing(tmp_path):
    async def go():
        h = world(tmp_path)
        before = len(groups.all_groups(h.db))
        await bot_event(h, -1005000000001, "creator", ctype="channel")
        await bot_event(h, 777, "creator", ctype="private")
        await bot_event(h, -1005000000002, "left")  # never stored for an unknown chat
        await bot_event(h, -1005000000003, "creator", bot_id=12345)  # not about us
        await bot_event(h, 5, "creator", ctype="supergroup")  # positive id: invalid
        assert len(groups.all_groups(h.db)) == before
        assert h.session.sent(method="LeaveChat") == []

    asyncio.run(go())


def test_title_is_sanitised_single_line_64_chars(tmp_path):
    async def go():
        h = world(tmp_path)
        raw = "A‮B\n\tC​D" + "я" * 100
        await bot_event(h, NEW, "creator", raw)
        title = row(h, NEW).title
        assert len(title) <= 64 and "\n" not in title and "‮" not in title
        assert "​" not in title and title.startswith("AB C")

    asyncio.run(go())


def test_removal_keeps_data_and_stops_everything_then_reactivation_welcome_24h(tmp_path):
    async def go():
        h = world(tmp_path)
        await bot_event(h, NEW, "creator", "Нова")
        set_bot(h, NEW, "creator")
        h.session.chat_members[(NEW, U1)] = "member"
        for _ in range(3):
            await settle(h)
        assert len(welcomes(h, NEW)) == 1
        t0 = h.clock.wall
        # data of the group: a published row and a member record
        h.refresh()
        gi = [g.chat_id for g in h.groups].index(NEW)
        h.seed_in(gi, uid=U1)
        # removal: inactive, rows stay, nothing is accepted or sent
        set_bot(h, NEW, "left")
        await bot_event(h, NEW, "left")
        assert row(h, NEW).status == "inactive" and h.pubs(gi) == 1
        h.session.chat_members[(h.chat(0), U1)] = "member"
        await h.link(U1, "j", gi)
        assert texts.BOT_UNAVAILABLE in h.dms(U1)[-1]["text"]
        calls = len(h.session.calls)
        await settle(h)
        assert [
            c
            for c in h.session.calls[calls:]
            if c[0] != "GetChatMember" and c[1].get("chat_id") == NEW
        ] == []  # a live read of the bot is fine
        # re-added within 24 h: pending first (live read decides), welcome armed again
        set_bot(h, NEW, "creator")
        await bot_event(h, NEW, "creator")
        assert row(h, NEW).status == "pending"
        for _ in range(3):
            await settle(h)
        assert row(h, NEW).status == "active" and h.pubs(gi) == 1
        assert len(welcomes(h, NEW)) == 1, "a second welcome inside 24 h"
        h.clock.wall = t0 + 86400 + 120
        await settle(h)
        assert len(welcomes(h, NEW)) == 2
        for _ in range(3):  # demotion and promotion are not a removal: no third welcome
            set_bot(h, NEW, "member")
            await bot_event(h, NEW, "member")
            await settle(h)
            set_bot(h, NEW, "creator")
            await bot_event(h, NEW, "creator")
            await settle(h, 90000)
        assert len(welcomes(h, NEW)) == 2

    asyncio.run(go())


def test_out_of_order_and_stale_my_chat_member_never_raise_a_status(tmp_path):
    async def go():
        h = world(tmp_path)
        await bot_event(h, NEW, "creator")
        set_bot(h, NEW, "creator")
        await settle(h, 0)
        assert row(h, NEW).status == "active"
        # truth: removed. A delayed "creator" payload arrives after the "left" one.
        set_bot(h, NEW, "left")
        await bot_event(h, NEW, "left")
        await bot_event(h, NEW, "creator")  # stale: at most pending, never active
        assert row(h, NEW).status in ("inactive", "pending")
        await settle(h)
        assert row(h, NEW).status == "inactive"
        # truth: back as admin; the stale "left" arrives last
        set_bot(h, NEW, "admin_del")
        await bot_event(h, NEW, "admin_del")
        await bot_event(h, NEW, "left")
        await settle(h, 0)
        await settle(h)
        assert row(h, NEW).status == "active"
        # administrator without the delete right is pending, never active
        set_bot(h, NEW, "admin_nodel")
        await bot_event(h, NEW, "admin_nodel")
        assert row(h, NEW).status == "pending"
        await settle(h)
        assert row(h, NEW).status == "pending"

    asyncio.run(go())


def test_legacy_group_never_gets_a_welcome_even_after_removal(tmp_path):
    async def go():
        h = world(tmp_path)
        leg = h.chat(0)
        set_bot(h, leg, "left")
        await bot_event(h, leg, "left")
        assert row(h, leg).status == "inactive"
        set_bot(h, leg, "creator")
        await bot_event(h, leg, "creator")
        for _ in range(4):
            await settle(h)
        assert row(h, leg).status == "active" and welcomes(h, leg) == []

    asyncio.run(go())


def test_welcome_respects_flood_and_halt_state_of_its_group(tmp_path):
    """A welcome post is a group send like any job: not while Telegram rate-limits that group."""

    async def go():
        h = world(tmp_path)
        await bot_event(h, NEW, "creator")
        set_bot(h, NEW, "creator")
        await settle(h, 0)
        gid = row(h, NEW).id
        h.ctx.runtime(gid).flood_until = h.clock.mono + 3600
        await settle(h)
        assert welcomes(h, NEW) == [], "welcome sent into a flood-limited group"

    asyncio.run(go())


# --- R80 supergroup migration, every signal order, every draft state ---------------------------
ORDERS = ["to", "from", "to_from", "from_to", "reconcile", "exc"]
STATES = ["idle", "ask", "preview", "sending"]


async def migrate_signal(h, g, new, order):
    old = h.chat(g)
    to_msg = {"chat": {"id": old, "type": "supergroup"}, "migrate_to_chat_id": new}
    from_msg = {"chat": {"id": new, "type": "supergroup"}, "migrate_from_chat_id": old}
    seq = {"to": [to_msg], "from": [from_msg], "to_from": [to_msg, from_msg],
           "from_to": [from_msg, to_msg], "reconcile": [], "exc": []}[order]  # fmt: skip
    for body in seq:
        await h.feed({"message": {**h._msg(1, 0, "supergroup"), **body}})
    if order == "reconcile":
        h.session.script("GetChatMember", TelegramMigrateToChat(
            method=None, message="m", migrate_to_chat_id=new), old)  # fmt: skip
        await chats.reconcile_group(h.ctx, h.bot, groups.get(h.db, h.gid(g)))


def move_world(h, g, new, keep_old=False):
    ss, old = h.session, h.chat(g)
    for (c, u), st in list(ss.chat_members.items()):
        if c == old:
            ss.chat_members[(new, u)] = st
            if not keep_old:
                ss.chat_members[(c, u)] = "left"
    ss.titles[new] = h.groups[g].title


@pytest.mark.parametrize("g", [0, 1])
@pytest.mark.parametrize(
    ("order", "state"),
    [(o, s) for o in ORDERS for s in STATES if o != "exc" or s in ("preview", "sending")],
)
def test_supergroup_migration_orders_by_draft_state(tmp_path, order, state, g):
    new = -1003777000001

    async def go():
        h = world(tmp_path)
        u, v = U1, U2
        for w in (u, v):
            h.member(w, 0, 1, 2)
        h.clock.advance(61)
        await h.publish_in(v, g, "староруч")  # somebody else's post, old chat
        pre_v = h.pubs(g)
        h.clock.advance(61)
        await h.publish_in(u, g, "моє")  # own post in the old chat
        old = h.chat(g)
        own_old = h.db.conn.execute(
            "SELECT number, message_id FROM publications WHERE group_id=? AND chat_id=? "
            "ORDER BY number DESC", (h.gid(g), old)).fetchone()  # fmt: skip
        n_old = own_old[0]
        h.clock.advance(61)
        await h.link(u, "g", g)
        await h.press_if_confirm(u, g)
        if state in ("preview", "sending"):
            await h.say(u, "тексТ")
        gate = asyncio.Event()
        task = None
        if state == "sending":
            h.session.script("SendMessage", gate, old)
            task = asyncio.create_task(h.press(u, f"dr:ok:{h.nonce(u)}"))
            for _ in range(10):
                await asyncio.sleep(0)
        if order == "exc":
            h.session.script("SendMessage", TelegramMigrateToChat(
                method=None, message="m", migrate_to_chat_id=new), old)  # fmt: skip
        move_world(h, g, new, keep_old=order == "exc")
        if order != "exc":
            await migrate_signal(h, g, new, order)
        if task is not None:
            gate.set()
            await task
        if order != "exc":
            row_ = groups.get(h.db, h.gid(g))
            assert row_.chat_id == new and row_.id == h.gid(g)
        n_groups = len(groups.all_groups(h.db))
        sends_old = len(h.session.sent(old))
        # finish the draft (or start a fresh one) and publish
        h.clock.advance(61)
        if state == "sending" or order == "exc":
            await h.link(u, "g", g)
            await h.press_if_confirm(u, g)
            await h.say(u, "після")
        elif state == "ask":
            await h.say(u, "після")
        elif state == "idle":
            await h.link(u, "g", g)
            await h.press_if_confirm(u, g)
            await h.say(u, "після")
        await h.press(u, f"dr:ok:{h.nonce(u)}")
        if order == "exc":  # the refund lets the user press again at once
            h.clock.advance(61)
            await h.press(u, f"dr:ok:{h.nonce(u)}")
        assert len(groups.all_groups(h.db)) == n_groups
        assert groups.get(h.db, h.gid(g)).chat_id == new
        if order != "exc":
            assert len(h.session.sent(old)) == sends_old, "a send reached the old chat"
        fresh = h.session.sent(new)
        want = "тексТ" if state == "preview" and order != "exc" else "після"
        assert len(fresh) == 1 and want in fresh[0]["text"], fresh
        # numbering continues, own old post can no longer be managed, replies to it neither
        new_row = h.db.conn.execute(
            "SELECT number, message_id, chat_id FROM publications WHERE group_id=? AND chat_id=?",
            (h.gid(g), new)).fetchone()  # fmt: skip
        assert new_row is not None and new_row[0] > n_old and new_row[2] == new
        calls = len(h.session.calls)
        await h.press(u, f"dl:{h.tok(g)}:{n_old}")
        await h.press(u, f"dy:{h.tok(g)}:{n_old}")
        await h.link(v, "r", g, pre_v)
        assert [c for c in h.session.calls[calls:] if c[0] == "DeleteMessage"] == []
        assert not any(c[0] == "SendMessage" and c[1]["chat_id"] in (old, new)
                       for c in h.session.calls[calls:])  # fmt: skip
        assert h.session.bad == []
        # a post made after the move is manageable
        await h.press(u, f"dy:{h.tok(g)}:{new_row[0]}")
        deleted = [c[1] for c in h.session.calls if c[0] == "DeleteMessage"]
        assert deleted and deleted[-1] == {"chat_id": new, "message_id": new_row[1]}
        assert h.session.bad == []

    asyncio.run(go())


def test_migration_into_a_chat_that_already_has_data_is_a_conflict_not_a_merge(tmp_path):
    async def go():
        h = world(tmp_path)
        h.seed_in(1)
        h.seed_in(2)
        outcome = groups.migrate(h.db, h.chat(1), h.chat(2), 5)
        assert outcome[0] == "conflict"
        assert row(h, h.chat(1)).id == h.gid(1) and row(h, h.chat(2)).id == h.gid(2)
        assert groups.migrate(h.db, h.chat(1), h.chat(1), 5)[0] == "invalid"
        assert groups.migrate(h.db, h.chat(1), -5, 5)[0] == "invalid"  # not a -100 id
        assert groups.migrate(h.db, -1009, -1008, 5)[0] == "noop"
        # an empty row of the target is merged away
        ghost = -1003555000001
        await bot_event(h, ghost, "member")
        out = groups.migrate(h.db, h.chat(1), ghost, 6)
        assert out[0] == "merged" and row(h, ghost).id == h.gid(1)

    asyncio.run(go())


def test_forged_migration_message_from_a_plain_group_member_cannot_hijack(tmp_path):
    """Only service fields of group messages count, and only for a chat we already hold."""

    async def go():
        h = world(tmp_path)
        before = [(g.id, g.chat_id) for g in groups.all_groups(h.db)]
        unknown = -1003999000001
        await h.feed({"message": {**h._msg(5, unknown, "supergroup"),
                                  "migrate_to_chat_id": h.chat(1)}})  # fmt: skip
        await h.feed({"message": {**h._msg(5, h.chat(2), "supergroup"), "text": "migrate"}})
        assert [(g.id, g.chat_id) for g in groups.all_groups(h.db)] == before
        assert h.session.sent(h.chat(2)) == [] and h.dms(5) == []

    asyncio.run(go())


# --- R90 caps and B5 eviction ---------------------------------------------------------------------
def test_cap_100_active_groups_and_eviction_of_idle_groups(tmp_path, monkeypatch):
    monkeypatch.setattr(groups, "MAX_REGISTRATIONS_PER_DAY", 10_000)  # D37-2: not under test

    async def go():
        h = world(tmp_path)
        base = -1006000000000
        for i in range(1, 101):
            set_bot(h, base - i, "creator")
            await bot_event(h, base - i, "creator", f"G{i}")
        h.clock.advance(3)
        for _ in range(30):
            await chats.reconcile_tick(h.ctx, h.bot)
            h.clock.advance(1)
        assert groups.count_active(h.db) == 100  # the three of the harness count too
        pending = [g for g in groups.all_groups(h.db) if g.status == "pending"]
        assert len(pending) >= 3
        # nothing is old enough to evict: the extra ones stay pending, nobody is dropped
        assert h.session.sent(method="LeaveChat") == []
        # a week later the idle ones may make room (B5), never the legacy or a used group
        h.clock.wall += 8 * 86400
        with h.db.tx() as c:  # D37-2: week-old pending rows are purged; keep these fresh
            c.execute("UPDATE groups SET changed_at=? WHERE status='pending'", (h.clock.wall,))
        for g in groups.active(h.db):
            h.ctx.runtime(g.id).dirty = False
        pend = pending[0]
        h.ctx.runtime(pend.id).dirty = True
        await chats.reconcile_tick(h.ctx, h.bot)
        left = [c[1]["chat_id"] for c in h.session.calls if c[0] == "LeaveChat"]
        assert len(left) == 1 and left[0] not in (h.chat(0), h.chat(1), h.chat(2))
        assert row(h, pend.chat_id).status == "active"
        assert groups.count_active(h.db) <= 100 and row(h, h.chat(0)).status == "active"

    asyncio.run(go())


def test_row_cap_500_leaves_and_stores_nothing(tmp_path):
    async def go():
        h = world(tmp_path)
        base = -1007000000000
        for i in range(1, 499):
            groups.register(h.db, base - i, "x", "2026-11-30", 1)
        assert groups.count_rows(h.db) == 500
        await bot_event(h, base - 9999, "creator", "лишній")
        assert groups.by_chat(h.db, base - 9999) is None and groups.count_rows(h.db) == 500
        leaves = [c[1]["chat_id"] for c in h.session.calls if c[0] == "LeaveChat"]
        assert leaves == [base - 9999]

    asyncio.run(go())


def test_group_updates_are_throttled_per_chat(tmp_path):
    async def go():
        h = world(tmp_path)
        await bot_event(h, NEW, "creator")
        set_bot(h, NEW, "creator")
        await settle(h, 0)
        assert row(h, NEW).status == "active"
        for _ in range(8):  # same instant: only the first five are processed
            await bot_event(h, NEW, "creator")
        await bot_event(h, NEW, "left")
        assert row(h, NEW).status == "active"  # dropped, but a live read will catch up
        assert h.ctx.runtime(row(h, NEW).id).dirty

    asyncio.run(go())


# --- fan-out of jobs: budget, rotation, isolation of runs -----------------------------------------
def test_welcome_fan_out_budget_rotation_and_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(groups, "MAX_REGISTRATIONS_PER_DAY", 10_000)  # D37-2: not under test

    async def go():
        h = world(tmp_path)
        base = -1008000000000
        for i in range(1, 31):
            set_bot(h, base - i, "creator")
            await bot_event(h, base - i, "creator", f"G{i}")
        await chats.reconcile_tick(h.ctx, h.bot)  # five per tick
        for _ in range(8):
            await chats.reconcile_tick(h.ctx, h.bot)
        assert groups.count_active(h.db) == 33
        h.clock.advance(61)
        before = len(h.session.calls)
        await jobs.tick(h.ctx, h.bot)
        first = [c for c in h.session.calls[before:] if c[0] == "SendMessage"]
        assert 1 <= len(first) <= jobs.JOBS_BUDGET  # one tick never exceeds the budget
        await jobs.tick(h.ctx, h.bot)
        await jobs.tick(h.ctx, h.bot)
        per_chat: dict[int, int] = {}
        for c in h.session.calls:
            if c[0] == "SendMessage" and c[1].get("text") == texts.WELCOME_GROUP:
                per_chat[c[1]["chat_id"]] = per_chat.get(c[1]["chat_id"], 0) + 1
        assert len(per_chat) == 30 and set(per_chat.values()) == {1}
        # one group's run record never claims another's
        a, b = h.groups[1], h.groups[2]
        ga, gb = GroupDB(h.db, a.id), GroupDB(h.db, b.id)
        assert ga.claim_run("digest", "2026-11-30", None) is True
        assert ga.claim_run("digest", "2026-11-30", None) is False
        assert gb.claim_run("digest", "2026-11-30", None) is True

    asyncio.run(go())


def test_bot_is_the_only_writer_of_group_state_unknown_tokens_never_create_rows(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1, 2)
        before = (len(groups.all_groups(h.db)), 0)
        for payload in ("j_" + "a" * 20, "g_" + "b" * 20, "c_" + "0" * 20, "r_" + "c" * 20 + "_4"):
            await h.start(U1, payload)
        assert len(groups.all_groups(h.db)) == before[0]
        assert h.member_rows() <= 3  # only records proven by live membership, one per group

    asyncio.run(go())


_ = BOT_ID
