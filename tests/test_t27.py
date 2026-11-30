"""T27: regression tests for the two T25 defects and every item of D37 (T26 triage)."""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from bot import chats, drafts, groups, handlers, jobs, selection, texts
from bot.config import ConfigError, load_settings
from bot.db import Database
from bot.groups import GroupContext
from tests.conftest import ENV
from tests.test_qa_release20 import bot_event, set_bot, world

U1, U2, U3, U4 = 921000001, 921000002, 921000003, 921000004
ROOT = Path(__file__).resolve().parent.parent
NEW = -1007770000001


def last(h, uid):
    return h.dms(uid)[-1]


def row(h, chat):
    return groups.by_chat(h.db, chat)


def leaves(h) -> list[int]:
    return [p["chat_id"] for p in h.session.sent(method="LeaveChat")]


def retry_after(seconds: int = 30) -> TelegramRetryAfter:
    return TelegramRetryAfter(
        method=SendMessage(chat_id=1, text="x"), message="Flood", retry_after=seconds
    )


# --- QA 1: an old-style link without a legacy group is alike to an unknown token -----------------
def test_qa1_old_link_without_legacy_group_for_a_member_elsewhere_is_unavailable(tmp_path):
    async def go():
        h = world(tmp_path)
        with h.db.tx() as c:
            c.execute("UPDATE groups SET legacy=0")
        h.member(U2, 1)
        selection.remember(h.ctx, h.groups[1], U2)
        for old in ("g", "c", "r_1", "p_1"):
            h.clock.advance(15)
            await h.start(U2, old)
            assert last(h, U2)["text"] == texts.LINK_UNAVAILABLE, old

    asyncio.run(go())


def test_qa1_old_link_without_legacy_group_answers_a_non_member_like_an_unknown_token(tmp_path):
    async def go():
        h = world(tmp_path)
        with h.db.tx() as c:
            c.execute("UPDATE groups SET legacy=0")
        h.member(U3)
        seen = []
        for payload in (f"r_{'e' * 20}_1", "g", "c", "r_1", "p_1"):
            h.clock.advance(15)
            mark = h.mark()
            await h.start(U3, payload)
            sent = h.session.calls[mark:]
            seen.append((last(h, U3)["text"], [n for n, _ in sent]))
        assert len({str(x) for x in seen}) == 1, seen

    asyncio.run(go())


# --- D37-1: stable short code -------------------------------------------------------------------
def test_short_code_is_the_first_four_hex_of_sha256_of_the_token(tmp_path):
    h = world(tmp_path)
    for g in h.groups:
        assert selection.short_code(g.token) == hashlib.sha256(g.token.encode()).hexdigest()[:4]
        assert f"код {selection.short_code(g.token)}" in selection.label(g, True)
        assert "код" not in selection.label(g, False)


def test_short_code_survives_a_title_change_and_a_restart(tmp_path):
    h = world(tmp_path)
    before = selection.label(h.groups[1], True)
    code = selection.short_code(h.groups[1].token)
    groups.set_title(h.db, h.gid(1), "Зовсім інша назва")
    h.restart()
    h.refresh()
    assert h.groups[1].title == "Зовсім інша назва"
    after = selection.label(h.groups[1], True)
    assert after != before and f"код {code}" in after


def test_code_is_shown_in_options_preview_and_confirmation_naming_both_groups(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1)
        codes = [selection.short_code(h.groups[i].token) for i in (0, 1)]
        await h.say(U1, texts.BTN_TELL)  # selects the legacy group
        await h.say(U1, "чернетка")
        assert f"код {codes[0]}" in last(h, U1)["text"]  # the preview
        await h.link(U1, "g", 1)
        text = last(h, U1)["text"]
        assert "ГРУПА-БЕТА" in text and f"код {codes[1]}" in text  # the target
        assert "ГРУПА-АЛЬФА" in text and f"код {codes[0]}" in text  # the current group
        h.clock.advance(15)
        await h.say(U1, texts.BTN_GROUPS)
        assert all(", код " in label for label in h.labels(last(h, U1)))

    asyncio.run(go())


def test_confirmation_does_not_name_a_current_group_the_user_has_left(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1, 2)
        selection.remember(h.ctx, h.groups[2], U1)
        await h.pick(U1, 0)
        h.clock.advance(15)
        h.set_status(U1, 0, "left")
        h.clock.advance(15)
        await h.link(U1, "g", 1)
        text = last(h, U1)["text"]
        assert f"sg:{h.tok(1)}" in h.buttons(last(h, U1))  # a confirmation, as group 2 is live
        assert "ГРУПА-АЛЬФА" not in text

    asyncio.run(go())


def test_single_group_screens_stay_without_date_or_code(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0)
        await h.say(U1, texts.BTN_TELL)
        text = last(h, U1)["text"]
        assert "«ГРУПА-АЛЬФА»" in text and "код" not in text and "додана" not in text

    asyncio.run(go())


# --- D37-2: pending purge, registration cap, REGISTRATION_OPEN ----------------------------------
def test_pending_rows_without_publications_are_purged_after_seven_days_and_left(tmp_path):
    async def go():
        h = world(tmp_path)
        now = h.clock.wall
        old = h.add_group("стара", -1005550000001, status="pending")
        used = h.add_group("з постом", -1005550000002, status="pending")
        fresh = h.add_group("свіжа", -1005550000003, status="pending")
        h.seed_in(used)
        week = 7 * 86400
        with h.db.tx() as c:
            c.execute("UPDATE groups SET changed_at=? WHERE id=?", (now - week, h.gid(old)))
            c.execute("UPDATE groups SET changed_at=? WHERE id=?", (now - week, h.gid(used)))
            c.execute("UPDATE groups SET changed_at=? WHERE id=?", (now - week + 5, h.gid(fresh)))
            c.execute("UPDATE groups SET changed_at=0 WHERE legacy=1")
        status = h.groups[0].status
        await chats.purge(h.ctx, h.bot)
        assert row(h, -1005550000001) is None
        assert row(h, -1005550000002) is not None and row(h, -1005550000003) is not None
        assert leaves(h) == [-1005550000001]
        assert groups.legacy(h.db) is not None and groups.legacy(h.db).status == status

    asyncio.run(go())


def test_a_pending_legacy_row_is_never_purged(tmp_path):
    async def go():
        h = world(tmp_path)
        with h.db.tx() as c:
            c.execute("UPDATE groups SET status='pending', changed_at=0 WHERE legacy=1")
        await chats.purge(h.ctx, h.bot)
        assert groups.legacy(h.db) is not None and leaves(h) == []

    asyncio.run(go())


def test_at_most_twenty_registrations_a_day_even_when_rows_are_purged(tmp_path):
    async def go():
        h = world(tmp_path)
        base = -1004440000000
        for i in range(1, 22):
            await bot_event(h, base - i, "member")
        new = [g for g in groups.all_groups(h.db) if base - 30 < g.chat_id <= base]
        assert len(new) == 20 and leaves(h) == [base - 21]
        assert row(h, base - 21) is None
        with h.db.tx() as c:  # a purge removes rows registered today: the allowance stays used
            c.execute("DELETE FROM groups WHERE chat_id < ? AND chat_id > ?", (base, base - 6))
        await bot_event(h, base - 30, "member")
        assert row(h, base - 30) is None and base - 30 in leaves(h)
        h.clock.wall += 86400  # the next local day starts again
        await bot_event(h, base - 31, "member")
        assert row(h, base - 31) is not None

    asyncio.run(go())


def test_registration_open_zero_leaves_unknown_chats_once_and_stores_nothing(tmp_path):
    async def go():
        h = world(tmp_path, REGISTRATION_OPEN="0")
        before = groups.count_rows(h.db)
        for _ in range(5):  # repeated updates must not repeat the leave call
            await bot_event(h, NEW, "creator")
        assert groups.count_rows(h.db) == before and row(h, NEW) is None
        assert leaves(h) == [NEW]
        # a known group keeps working
        await bot_event(h, h.chat(1), "creator")
        assert row(h, h.chat(1)).status == "active"
        assert leaves(h) == [NEW]

    asyncio.run(go())


def test_repeated_leave_is_forgotten_after_an_hour(tmp_path):
    async def go():
        h = world(tmp_path, REGISTRATION_OPEN="0")
        await bot_event(h, NEW, "creator")
        h.clock.advance(chats.LEFT_MEMORY + 1)
        await bot_event(h, NEW, "creator")
        assert leaves(h) == [NEW, NEW]

    asyncio.run(go())


def test_registration_open_is_validated_like_the_other_toggles():
    env = {**ENV}
    assert load_settings(env).registration_open is True
    assert load_settings({**env, "REGISTRATION_OPEN": "0"}).registration_open is False
    for bad in ("2", "yes", "true"):
        with pytest.raises(ConfigError) as err:
            load_settings({**env, "REGISTRATION_OPEN": bad})
        assert err.value.var == "REGISTRATION_OPEN" and bad not in str(err.value)


def test_registration_open_is_documented():
    assert re.search(r"^REGISTRATION_OPEN=1$", (ROOT / ".env.example").read_text(), re.M)
    assert "`REGISTRATION_OPEN`" in (ROOT / "README.md").read_text(encoding="utf-8")


# --- D37-3: the probe budget -------------------------------------------------------------------
def many_groups(tmp_path, n: int = 10):
    titles = ("ГРУПА-АЛЬФА",) + tuple(f"Г{i}" for i in range(1, n + 1))
    return world(tmp_path, titles=titles)


def test_one_abusive_account_with_ten_groups_cannot_stop_publishing_of_others(tmp_path):
    async def go():
        h = many_groups(tmp_path)
        for i in range(10):
            selection.remember(h.ctx, h.groups[i], U1)
        h.member(U1, *range(10))
        h.member(U2, 0)
        mark = h.mark()
        for _ in range(60):  # no time passes: the user's own throttle and the bucket bound it
            await h.say(U1, texts.BTN_GROUPS)
        assert len(h.probes(mark)) <= 30
        h.clock.advance(61)
        await h.say(U2, texts.BTN_TELL)
        await h.say(U2, "плітка від сусіда")
        await h.press(U2, f"dr:ok:{h.nonce(U2)}")
        assert len(h.posts(0)) == 1

    asyncio.run(go())


def test_an_exhausted_global_bucket_fails_closed_and_spares_single_group_users(tmp_path):
    async def go():
        h = many_groups(tmp_path)
        for i in range(3):
            selection.remember(h.ctx, h.groups[i], U1)
        h.member(U1, 0, 1, 2)
        h.member(U2, 0)
        h.member(U3, 0)
        while h.ctx.probe_bucket.allow(0, h.ctx.mono()):  # many abusive accounts drained it
            pass
        mark = h.mark()
        await h.say(U1, texts.BTN_GROUPS)  # a survey of three groups: the extra probes are refused
        assert last(h, U1)["text"] != texts.NOT_MEMBER
        assert len(h.probes(mark)) <= 1
        for uid in (U2, U3):  # ordinary single-group actions use no extra probe
            await h.say(uid, texts.BTN_TELL)
            assert texts.IDENTIFY_WARNING in last(h, uid)["text"]
            await h.say(uid, "плітка")
            await h.press(uid, f"dr:ok:{h.nonce(uid)}")
            h.clock.advance(1)
        assert len(h.posts(0)) == 2

    asyncio.run(go())


def test_exhausted_bucket_answers_the_try_later_text_and_never_not_member(tmp_path):
    async def go():
        h = many_groups(tmp_path)
        h.member(U1, 0, 1, 2)
        for i in (0, 1, 2):
            selection.remember(h.ctx, h.groups[i], U1)
        while h.ctx.probe_bucket.allow(0, h.ctx.mono()):
            pass
        mark = h.mark()
        await h.say(U1, texts.BTN_GROUPS)
        # the first probe is free and verifies one group; the others were not probed (no leak
        # either way: nothing is said about membership), and nobody is called a non-member
        assert len(h.probes(mark)) == 1
        assert last(h, U1)["text"] != texts.NOT_MEMBER
        assert h.member_rows() == 3  # no record is dropped on a refused probe

    asyncio.run(go())


def test_extra_probes_are_charged_to_the_users_throttle(tmp_path):
    async def go():
        h = many_groups(tmp_path)
        for i in range(10):
            selection.remember(h.ctx, h.groups[i], U1)
        h.member(U1, *range(10))
        before = h.ctx.throttle.capacity
        mark = h.mark()
        await h.say(U1, texts.BTN_GROUPS)
        assert len(h.probes(mark)) == 10
        # one update plus nine extra probes a round: the bucket (20) pays for two, not three
        await h.say(U1, texts.BTN_GROUPS)
        mark = h.mark()
        await h.say(U1, texts.BTN_GROUPS)
        assert len(h.probes(mark)) < 10 and before == 20.0

    asyncio.run(go())


# --- D37-4: discard() never removes a SENDING draft ----------------------------------------------
def test_discard_never_removes_a_sending_draft(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0)
        draft = h.ctx.drafts.begin(U1, "gossip", None, "gossip", h.gid(0))
        draft.state = drafts.SENDING
        await handlers.discard(h.ctx, h.bot, U1, U1)
        assert h.ctx.drafts.get(U1) is draft
        h.ctx.drafts.remove(U1)  # the store refuses too, without the owning publish
        assert h.ctx.drafts.get(U1) is draft
        h.ctx.drafts.remove(U1, draft)  # the publish itself may end it
        assert h.ctx.drafts.get(U1) is None

    asyncio.run(go())


def test_discard_still_removes_an_ordinary_draft_with_one_notice(tmp_path):
    async def go():
        h = world(tmp_path)
        h.ctx.drafts.begin(U1, "gossip", None, "gossip", h.gid(0))
        await handlers.discard(h.ctx, h.bot, U1, U1)
        assert h.ctx.drafts.get(U1) is None
        assert h.dms(U1)[-1]["text"] == texts.DRAFT_DISCARDED

    asyncio.run(go())


# --- D37-5: merge and purge keep the legacy row and flag -----------------------------------------
def test_purge_keeps_an_inactive_legacy_row(tmp_path):
    h = world(tmp_path)
    with h.db.tx() as c:
        c.execute("UPDATE groups SET status='inactive', changed_at=0 WHERE legacy=1")
        c.execute("DELETE FROM publications")
    assert groups.purge_inactive(h.db, h.clock.wall) == []
    assert groups.legacy(h.db) is not None


def test_merge_into_an_empty_legacy_row_keeps_the_flag(tmp_path):
    h = world(tmp_path)
    legacy_chat = groups.legacy(h.db).chat_id
    other = h.chat(1)
    outcome, gid = groups.migrate(h.db, other, -1001999999999, h.clock.wall)
    assert outcome == "moved"
    # the empty legacy row's chat is the migration target of another group's chat
    outcome, gid = groups.migrate(h.db, -1001999999999, legacy_chat, h.clock.wall)
    assert outcome == "merged"
    kept = groups.get(h.db, gid)
    assert kept is not None and kept.legacy and groups.legacy(h.db).id == gid


# --- D37-6: halted, welcome, RetryAfter ----------------------------------------------------------
def test_a_successful_reconcile_resets_halted(tmp_path):
    async def go():
        h = world(tmp_path)
        group = h.groups[1]
        h.ctx.runtime(group.id).halted = True
        set_bot(h, group.chat_id, "creator")
        await chats.reconcile_group(h.ctx, h.bot, group)
        assert h.ctx.runtime(group.id).halted is False

    asyncio.run(go())


def test_a_failed_reconcile_keeps_halted(tmp_path):
    async def go():
        h = world(tmp_path)
        group = h.groups[1]
        h.ctx.runtime(group.id).halted = True
        h.session.script("GetChatMember", RuntimeError("down"), group.chat_id)
        await chats.reconcile_group(h.ctx, h.bot, group)
        assert h.ctx.runtime(group.id).halted is True

    asyncio.run(go())


def armed(h):
    """An active group whose welcome is armed and settled."""
    i = h.add_group("нова", -1006660000001, status="active", welcome=True)
    h.clock.advance(120)
    group = h.groups[i]
    return GroupContext.for_system(h.ctx, group)


@pytest.mark.parametrize("state", ["halted", "flood", "moved"])
def test_welcome_is_not_sent_nor_claimed_while_the_group_is_paused(tmp_path, state):
    async def go():
        h = world(tmp_path)
        gc = armed(h)
        if state == "halted":
            gc.rt.halted = True
        elif state == "flood":
            gc.rt.flood_until = h.clock.mono + 600
        else:
            groups.transition(h.db, gc.group.id, "inactive", h.clock.wall)
        assert await jobs.send_welcome(gc, h.bot) is False
        assert h.session.sent(gc.group.chat_id) == []
        with h.db.tx() as c:
            assert (
                c.execute("SELECT welcome_at FROM groups WHERE id=?", (gc.group.id,)).fetchone()[0]
                is None
            )

    asyncio.run(go())


def test_retry_after_on_a_welcome_pauses_the_group(tmp_path):
    async def go():
        h = world(tmp_path)
        gc = armed(h)
        h.session.script("SendMessage", retry_after(45), gc.group.chat_id)
        await jobs.send_welcome(gc, h.bot)
        assert gc.rt.flood_until >= h.clock.mono + 45

    asyncio.run(go())


def test_retry_after_on_a_bot_post_pauses_the_group(tmp_path):
    async def go():
        h = world(tmp_path)
        gc = GroupContext.for_system(h.ctx, h.groups[1])
        h.session.script("SendMessage", retry_after(50), gc.group.chat_id)
        await jobs.run_job(gc, h.bot, jobs.JOBS[2], "2026-11-27")
        assert gc.rt.flood_until >= h.clock.mono + 50

    asyncio.run(go())


def test_retry_after_on_a_publication_pauses_the_group_and_the_user_sees_r53(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0)
        await h.say(U1, texts.BTN_TELL)
        await h.say(U1, "плітка")
        h.session.script("SendMessage", retry_after(33), h.chat(0))
        await h.press(U1, f"dr:ok:{h.nonce(U1)}")
        assert h.ctx.runtime(h.gid(0)).flood_until >= h.clock.mono + 33
        assert h.pubs(0) == 0
        assert last(h, U1)["text"] == texts.PUBLISH_FAILED_RETRY.format(seconds=33)  # R53

    asyncio.run(go())


def test_pending_group_with_members_survives_the_purge(tmp_path):
    db = Database(str(tmp_path / "p.db"))
    for chat in (-1001, -1002):
        groups.register(db, chat, "t", "2026-11-30", 1000)
    kept = groups.by_chat(db, -1001)
    groups.add_member(db, "a" * 64, kept.id)
    removed = groups.purge_pending(db, 1000 + groups.PENDING_PURGE_AFTER)
    assert [chat for _, chat in removed] == [-1002]
    assert groups.by_chat(db, -1001) is not None
    db.close()
