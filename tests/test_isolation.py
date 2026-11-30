"""Isolation of groups (R85-R87), jobs fan-out and welcome (R79, s6, s9), privacy scan.

Real Dispatcher, two and three groups, Telegram mocked.
"""

from __future__ import annotations

import asyncio
import logging
import re
import string
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetChatMember

from bot import chats, groups, handlers, jobs, selection, texts
from tests.conftest import OTHER, USER
from tests.multi import Multi

ADMIN_A = 701
ADMIN_B = 702
HEX64 = re.compile(r"[0-9a-f]{64}")
KYIV = ZoneInfo("Europe/Kyiv")


@pytest.fixture
def m(tmp_path):
    harness = Multi(tmp_path / "i.db")
    yield harness
    harness.db.conn.close()


def last(m: Multi, uid: int = USER) -> dict:
    return m.dms(uid)[-1]


def both(m: Multi, *uids: int) -> None:
    for uid in uids:
        m.member(uid, 0, 1)
        for i in (0, 1):
            selection.remember(m.ctx, m.groups[i], uid)


# ------------------------------------------------------------------- numbering, quota, cooldown
def test_numbers_statistics_and_next_numbers_are_independent(m):
    both(m, USER)

    async def go() -> None:
        await m.publish_in(USER, 0, "a1")
        m.clock.advance(61)
        await m.publish_in(USER, 1, "b1")
        m.clock.advance(61)
        await m.publish_in(USER, 1, "b2")

    m.run(go())
    numbers = m.rows(
        "SELECT g.id, p.number, p.id FROM publications p JOIN groups g ON g.id=p.group_id "
        "ORDER BY p.id"
    )
    assert [(n[1]) for n in numbers if n[0] == m.gid(0)] == [1]
    assert [(n[1]) for n in numbers if n[0] == m.gid(1)] == [1, 2]
    assert "№001" in m.posts(0)[0]["text"] and "№002" in m.posts(1)[1]["text"]
    m.run(m.say(USER, texts.BTN_STATS))
    assert "сьогодні 2" in last(m)["text"] and "«Бета»" in last(m)["text"]
    m.run(m.pick(USER, 0))
    m.run(m.say(USER, texts.BTN_STATS))
    assert "сьогодні 1" in last(m)["text"] and "«Альфа»" in last(m)["text"]


def test_daily_quota_is_per_group(tmp_path):
    h = Multi(tmp_path / "q.db", DAILY_MESSAGE_LIMIT="1", RATE_LIMIT_SECONDS="1")
    both(h, USER)

    async def go() -> None:
        await h.publish_in(USER, 0, "a")
        h.clock.advance(5)
        await h.publish_in(USER, 1, "b")  # a second group has its own allowance
        h.clock.advance(5)
        await h.publish_in(USER, 0, "again")

    h.run(go())
    assert h.pubs(0) == 1 and h.pubs(1) == 1
    assert (
        last(h)["text"].endswith(texts.DAILY_LIMIT.format(limit=1))
        or texts.DAILY_LIMIT.format(limit=1) in last(h)["text"]
    )
    h.db.conn.close()


def test_cooldown_is_per_group(m):
    both(m, USER)

    async def go() -> None:
        await m.publish_in(USER, 0, "a")
        await m.publish_in(USER, 1, "b")  # no waiting: another group's cooldown
        await m.publish_in(USER, 0, "again")  # the first group's cooldown is still running

    m.run(go())
    assert m.pubs(0) == 1 and m.pubs(1) == 1
    assert texts.COOLDOWN.split("{")[0] in last(m)["text"]


def test_ownership_hashes_differ_between_groups_for_the_same_user_and_number(m):
    both(m, USER)

    async def go() -> None:
        await m.publish_in(USER, 0, "a")
        m.clock.advance(61)
        await m.publish_in(USER, 1, "b")

    m.run(go())
    hashes = [r[0] for r in m.rows("SELECT owner_hash FROM publications ORDER BY id")]
    assert len(hashes) == 2 and hashes[0] != hashes[1]  # both are number 1 of their group


def test_my_list_and_delete_see_only_their_own_group(m):
    both(m, USER, OTHER)

    async def go() -> None:
        await m.publish_in(USER, 0, "a")
        await m.publish_in(OTHER, 1, "b")  # number 1 of group B belongs to OTHER
        await m.press(USER, f"dl:{m.tok(1)}:1")  # USER tries to delete OTHER's number 1 in B
        await m.press(USER, f"dy:{m.tok(1)}:1")

    m.run(go())
    assert m.pubs(1) == 1 and not m.session.sent(None, "DeleteMessage")
    assert m.alerts().count(texts.DELETE_NOT_FOUND_ALERT) == 2
    m.run(m.press(USER, f"dl:{m.tok(0)}:1"))
    assert f"dy:{m.tok(0)}:1" in m.buttons(last(m))


def test_a_reply_target_must_exist_in_the_named_group(m):
    both(m, USER)

    async def go() -> None:
        await m.publish_in(USER, 0, "a")
        m.clock.advance(61)
        await m.link(USER, "r", 1, 1)  # number 1 exists only in group 0

    m.run(go())
    assert last(m)["text"] == texts.LINK_UNAVAILABLE
    assert m.ctx.drafts.get(USER) is None


def test_a_reply_goes_to_its_own_group_and_the_parent_cannot_cross(m):
    both(m, USER, OTHER)

    async def go() -> None:
        await m.publish_in(USER, 1, "root")
        await m.link(OTHER, "r", 1, 1)
        await m.press_if_confirm(OTHER, 1)
        await m.say(OTHER, "відповідь")
        await m.press(OTHER, f"dr:ok:{m.nonce(OTHER)}")

    m.run(go())
    reply = m.posts(1)[1]
    (root_mid,) = m.rows(
        "SELECT message_id FROM publications WHERE group_id=? AND number=1", m.gid(1)
    )[0]
    assert reply["reply_parameters"]["message_id"] == root_mid
    assert m.pubs(1) == 2 and m.pubs(0) == 0 and not m.posts(0)
    row = m.rows(
        "SELECT p.group_id, q.group_id FROM publications p JOIN publications q "
        "ON q.id = p.parent_id"
    )
    assert row == [(m.gid(1), m.gid(1))]


def test_reports_are_per_group_and_admins_of_the_other_group_hear_nothing(m):
    both(m, USER, OTHER)
    m.member(ADMIN_A, 0, status="administrator")
    m.member(ADMIN_B, 1, status="administrator")
    m.session.admins = [(ADMIN_A, False)]

    async def go() -> None:
        await m.publish_in(OTHER, 0, "a")
        await m.press(USER, f"rp:{m.tok(1)}:1")  # nothing with number 1 in B
        await m.press(USER, f"rp:{m.tok(0)}:1")

    m.run(go())
    assert m.rows("SELECT g.id FROM reports r JOIN groups g ON g.id=r.group_id") == [(m.gid(0),)]
    assert m.dms(ADMIN_A) and not m.dms(ADMIN_B)
    assert m.session.sent(None, "GetChatAdministrators")[0]["chat_id"] == m.chat(0)
    assert f"mo:d:{m.tok(0)}:1" in m.buttons(m.dms(ADMIN_A)[0])
    assert m.dms(ADMIN_A)[0]["text"].startswith("Група: «Альфа»")


def test_a_report_limit_is_per_group(m):
    both(m, USER, OTHER)

    async def go() -> None:
        for _ in range(10):
            m.seed_in(0, uid=OTHER)
        m.seed_in(1, uid=OTHER)
        for n in range(1, 11):
            await m.press(USER, f"rp:{m.tok(0)}:{n}")
        await m.press(USER, f"rp:{m.tok(1)}:1")  # a second group has its own allowance

    m.run(go())
    assert m.rows("SELECT COUNT(*) FROM reports WHERE group_id=?", m.gid(1)) == [(1,)]


# ---------------------------------------------------------------------------------- moderation
def test_an_admin_of_one_group_cannot_moderate_in_another(m):
    m.member(ADMIN_A, 0, status="administrator")
    m.member(OTHER, 0, 1)
    number = m.seed_in(1, uid=OTHER)
    with m.db.tx() as conn:
        conn.execute(
            "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
            "SELECT group_id, id, ?, 'open' FROM publications WHERE group_id=? AND number=?",
            ("a" * 64, m.gid(1), number),
        )

    async def go() -> None:
        await m.press(ADMIN_A, f"mo:d:{m.tok(1)}:{number}")
        await m.press(ADMIN_A, f"mo:x:{m.tok(1)}:{number}")
        await m.say(ADMIN_A, "/moderation")

    m.run(go())
    assert m.alerts()[:2] == [texts.NOT_ADMIN, texts.NOT_ADMIN]
    assert last(m, ADMIN_A)["text"] == texts.MOD_EMPTY
    assert not m.session.sent(None, "DeleteMessage")
    assert m.rows("SELECT status FROM reports") == [("open",)]


def test_moderation_lists_each_group_where_the_user_is_admin_with_its_own_buttons(m):
    m.member(ADMIN_A, 0, 1, status="administrator")
    for i in (0, 1):
        number = m.seed_in(i, uid=OTHER)
        with m.db.tx() as conn:
            conn.execute(
                "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
                "SELECT group_id, id, ?, 'open' FROM publications WHERE group_id=? AND number=?",
                (f"{i}" * 64, m.gid(i), number),
            )
    selection.remember(m.ctx, m.groups[1], ADMIN_A)
    m.run(m.say(ADMIN_A, "/moderation"))
    texts_sent = [p["text"] for p in m.dms(ADMIN_A)]
    assert any("Альфа" in t and t.startswith("🚩 Відкриті скарги") for t in texts_sent)
    assert any("Бета" in t and t.startswith("🚩 Відкриті скарги") for t in texts_sent)
    data = [b for p in m.dms(ADMIN_A) for b in m.buttons(p)]
    assert f"mo:x:{m.tok(0)}:1" in data and f"mo:x:{m.tok(1)}:1" in data


def test_a_demoted_admin_loses_the_buttons_at_once(m):
    m.member(ADMIN_A, 0, status="administrator")
    number = m.seed_in(0, uid=OTHER)
    with m.db.tx() as conn:
        conn.execute(
            "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
            "SELECT group_id, id, ?, 'open' FROM publications WHERE group_id=? AND number=?",
            ("b" * 64, m.gid(0), number),
        )
    m.set_status(ADMIN_A, 0, "member")
    m.run(m.press(ADMIN_A, f"mo:x:{m.tok(0)}:{number}"))
    assert m.alerts()[-1] == texts.NOT_ADMIN
    assert m.rows("SELECT status FROM reports") == [("open",)]


# ------------------------------------------------------------------- every callback replayed
REPLAYS = ("dl", "dy", "dn", "rp", "rn", "my", "mo:d", "mo:x", "sg")


@pytest.mark.parametrize("kind", REPLAYS)
def test_a_callback_of_another_group_is_refused_without_a_trace(m, kind):
    m.member(USER, 0)  # a member of A only
    number = m.seed_in(1, uid=OTHER)
    before_pubs = m.rows("SELECT id, status FROM publications ORDER BY id")
    data = {
        "my": f"my:{m.tok(1)}:0",
        "sg": f"sg:{m.tok(1)}",
    }.get(kind, f"{kind}:{m.tok(1)}:{number}")
    m.run(m.press(USER, data))
    if kind == "dn" or kind == "rn":
        assert (
            last(m)["text"] == texts.DELETE_CANCELLED
        )  # a "no" needs no proof and changes nothing
    else:
        expected = texts.NOT_ADMIN if kind.startswith("mo") else texts.NOT_MEMBER
        assert m.alerts()[-1] == expected
    assert m.rows("SELECT id, status FROM publications ORDER BY id") == before_pubs
    assert m.rows("SELECT COUNT(*) FROM reports") == [(0,)]
    assert not m.session.sent(None, "DeleteMessage")
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) in (None, m.gid(0))


@pytest.mark.parametrize("kind", REPLAYS)
def test_a_callback_with_an_unknown_token_looks_like_a_foreign_one(m, kind):
    m.member(USER, 0)
    number = m.seed_in(1, uid=OTHER)
    ghost = "9" * 20

    def data(token: str) -> str:
        return {"my": f"my:{token}:0", "sg": f"sg:{token}"}.get(kind, f"{kind}:{token}:{number}")

    seen = []
    for token in (m.tok(1), ghost):
        before = m.mark()
        m.run(m.press(USER, data(token)))
        names = [n for n, _ in m.session.calls[before:]]
        sent = [
            {k: v for k, v in p.items() if k not in ("chat_id", "user_id", "text")}
            for n, p in m.session.calls[before:]
            if n != "GetChatMember"
        ]
        seen.append((names, sent, m.alerts()[-1]))
    assert seen[0] == seen[1]


def test_a_publish_button_of_a_draft_cannot_be_used_by_someone_else(m):
    both(m, USER, OTHER)
    m.run(m.say(USER, "/menu"))
    m.run(m.pick(USER, 0))
    m.run(m.draft("x"))
    nonce = m.nonce()
    m.run(m.press(USER, f"dr:ok:{nonce}", from_uid=OTHER))  # the draft belongs to USER
    assert m.pubs(0) == 0 and m.pubs(1) == 0


# --------------------------------------------------------------------------------- ex-member
def test_a_user_who_left_the_group_cannot_publish_what_was_prepared(m):
    both(m, USER)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 1)
        await m.draft("x")
        m.set_status(USER, 1, "left")
        await m.press(USER, f"dr:ok:{m.nonce()}")

    m.run(go())
    assert m.pubs(1) == 0 and not m.posts(1)
    assert texts.NOT_MEMBER in [p["text"] for p in m.dms()]


# ------------------------------------------------------------------------------ welcome (R79)
def welcomes(m: Multi, i: int) -> list[dict]:
    return [p for p in m.posts(i) if p["text"] == texts.WELCOME_GROUP]


def fresh_group(m: Multi, title: str = "Нова") -> int:
    i = m.add_group(title, status="pending", welcome=True)
    groups.transition(m.db, m.gid(i), "active", m.clock.wall)
    return i


def test_welcome_is_sent_once_after_the_settling_delay_with_the_token_button(m):
    i = fresh_group(m)
    m.run(jobs.tick(m.ctx, m.bot))
    assert welcomes(m, i) == []  # not yet: 60 s must pass
    m.clock.advance(61)
    m.run(jobs.tick(m.ctx, m.bot))
    (post,) = welcomes(m, i)
    assert m.buttons(post) == [f"https://t.me/gossip_test_bot?start=j_{m.tok(i)}"]
    m.clock.advance(120)
    m.run(jobs.tick(m.ctx, m.bot))
    assert len(welcomes(m, i)) == 1


def test_concurrent_ticks_claim_the_welcome_once(m):
    i = fresh_group(m)
    m.clock.advance(61)

    async def go() -> None:
        await asyncio.gather(*(jobs.tick(m.ctx, m.bot) for _ in range(5)))

    m.run(go())
    assert len(welcomes(m, i)) == 1


def test_a_rearmed_welcome_waits_for_the_24_hour_window(m):
    i = fresh_group(m)
    m.clock.advance(61)
    m.run(jobs.tick(m.ctx, m.bot))
    assert len(welcomes(m, i)) == 1
    groups.transition(m.db, m.gid(i), "inactive", m.clock.wall)
    m.clock.advance(10)
    groups.transition(m.db, m.gid(i), "pending", m.clock.wall)
    groups.transition(m.db, m.gid(i), "active", m.clock.wall)
    m.clock.advance(3600)
    m.run(jobs.tick(m.ctx, m.bot))
    assert len(welcomes(m, i)) == 1  # inside 24 h: waits
    m.clock.advance(86400)
    m.run(jobs.tick(m.ctx, m.bot))
    assert len(welcomes(m, i)) == 2


def test_the_legacy_group_never_gets_a_welcome(m):
    groups.transition(m.db, m.gid(0), "inactive", m.clock.wall)
    groups.transition(m.db, m.gid(0), "active", m.clock.wall)
    assert m.rows("SELECT welcome FROM groups WHERE id=?", m.gid(0)) == [(2,)]
    m.clock.advance(3600)
    m.run(jobs.tick(m.ctx, m.bot))
    assert welcomes(m, 0) == []
    assert not groups.claim_welcome(m.db, m.gid(0), m.clock.wall)


def test_a_failed_welcome_is_not_retried_and_a_group_without_rights_waits(m):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    i = fresh_group(m)
    m.session.script(
        "SendMessage", TelegramForbiddenError(SendMessage(chat_id=1, text="x"), "no"), m.chat(i)
    )
    m.clock.advance(61)
    m.run(jobs.tick(m.ctx, m.bot))
    m.clock.advance(61)
    m.run(jobs.tick(m.ctx, m.bot))
    assert len(m.session.sent(m.chat(i))) == 1  # one attempt, never repeated
    assert m.ctx.runtime(m.gid(i)).dirty  # rights are re-read


# ------------------------------------------------------------------- fan-out, pacing, budgets
def even_noon() -> tuple[int, int]:
    day = datetime(2026, 12, 2, tzinfo=KYIV)
    noon = datetime(2026, 12, 2, 12, 0, tzinfo=KYIV)
    assert day.toordinal() % 2 == 0
    return int(datetime(2026, 12, 2, 11, 0, tzinfo=KYIV).timestamp()), int(noon.timestamp())


def test_a_hundred_groups_get_their_question_within_five_paced_ticks(m, monkeypatch):
    for n in range(99 - len(m.groups) + 1):
        m.add_group(f"Г{n}", status="active")
    assert len(groups.active(m.db)) == 100
    before, noon = even_noon()
    m.clock.wall = before
    jobs.prepare(m.ctx)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(jobs.asyncio, "sleep", fake_sleep)
    m.ctx.job_pace = 0.05
    m.clock.wall = noon
    per_tick = []
    for _ in range(6):
        sent_before = len(m.session.sent(None))
        m.run(jobs.tick(m.ctx, m.bot))
        per_tick.append(len(m.session.sent(None)) - sent_before)
        m.clock.wall += 1
    assert per_tick == [20, 20, 20, 20, 20, 0]  # 20 sends per tick, nothing lost, no repeats
    assert sleeps == [0.05] * 100  # every send is paced
    for i in range(len(m.groups)):
        assert len(m.posts(i)) == 1, i


def test_the_budget_rotates_so_the_last_groups_are_not_starved(m, monkeypatch):
    for n in range(40):
        m.add_group(f"Г{n}", status="active")
    before, noon = even_noon()
    m.clock.wall = before
    jobs.prepare(m.ctx)
    m.ctx.job_pace = 0
    m.clock.wall = noon
    m.run(jobs.tick(m.ctx, m.bot))
    first = {i for i in range(len(m.groups)) if m.posts(i)}
    assert len(first) == 20 and 0 in first
    m.run(jobs.tick(m.ctx, m.bot))
    second = {i for i in range(len(m.groups)) if m.posts(i)} - first
    assert len(second) == 20 and not first & second
    assert m.ctx.jobs_cursor == m.groups[40].id  # the next tick resumes where this one stopped
    m.run(jobs.tick(m.ctx, m.bot))
    assert all(len(m.posts(i)) == 1 for i in range(len(m.groups)))
    assert m.ctx.jobs_cursor == 0  # the pass is complete


def test_a_flooded_group_is_skipped_without_losing_its_window(m):
    before, noon = even_noon()
    m.clock.wall = before
    jobs.prepare(m.ctx)
    m.ctx.job_pace = 0
    m.clock.wall = noon
    rt = m.ctx.runtime(m.gid(0))
    rt.flood_until = m.clock.mono + 30
    m.run(jobs.tick(m.ctx, m.bot))
    assert not m.posts(0) and len(m.posts(1)) == 1
    m.clock.advance(31)
    m.run(jobs.tick(m.ctx, m.bot))
    assert len(m.posts(0)) == 1  # still inside the grace window


def test_each_group_has_its_own_job_state_and_links(m):
    before, noon = even_noon()
    m.clock.wall = before
    jobs.prepare(m.ctx)
    m.ctx.job_pace = 0
    m.clock.wall = noon
    m.run(jobs.tick(m.ctx, m.bot))
    for i in (0, 1, 2):
        (post,) = m.posts(i)
        assert m.buttons(post) == [f"https://t.me/gossip_test_bot?start=g_{m.tok(i)}"]
    assert m.rows("SELECT COUNT(*) FROM bot_runs WHERE job='question'") == [(3,)]


def test_a_new_group_never_gets_back_sends(m):
    before, noon = even_noon()
    m.clock.wall = before
    jobs.prepare(m.ctx)
    m.clock.wall = noon + 600
    i = fresh_group(m)
    chats_ctx = m.ctx
    groups_row = groups.get(m.db, m.gid(i))
    chats_ctx.runtime(groups_row.id).dirty = True
    jobs.prepare_group(m.ctx, groups_row)
    m.ctx.job_pace = 0
    m.run(jobs.tick(m.ctx, m.bot))
    assert not [p for p in m.posts(i) if "Питання" in p["text"]]


# ----------------------------------------------------------------------- TTL (global ordering)
def test_ttl_deletes_oldest_first_over_all_groups_within_one_budget(m):
    m.ctx.ttl_pace = 0
    base = m.clock.wall - 10_000
    order = []
    for n in range(30):
        i = (0, 1, 2)[n % 3]
        number = m.seed_in(i, delete_at=base + n)
        order.append((m.chat(i), m.groups[i].id * 100_000 + number))
    m.run(handlers.ttl_tick(m.ctx, m.bot))
    deleted = [(p["chat_id"], p["message_id"]) for p in m.session.sent(None, "DeleteMessage")]
    assert deleted == order[: handlers.TTL_BATCH]  # global ordering, 20 per tick
    m.run(handlers.ttl_tick(m.ctx, m.bot))
    assert len(m.session.sent(None, "DeleteMessage")) == 30


def test_ttl_pacing_between_deletions(m, monkeypatch):
    sleeps = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(handlers.asyncio, "sleep", fake_sleep)
    for n in range(5):
        m.seed_in(n % 2, delete_at=m.clock.wall - 100 + n)
    m.run(handlers.ttl_tick(m.ctx, m.bot))
    assert sleeps == [handlers.TTL_PACE] * 5 and handlers.TTL_PACE >= 1 / 30


def test_a_halted_or_flooded_group_does_not_block_the_others_ttl(m):
    m.ctx.ttl_pace = 0
    a = [m.seed_in(0, delete_at=m.clock.wall - 500 + n) for n in range(25)]
    b = m.seed_in(1, delete_at=m.clock.wall - 1)
    m.ctx.runtime(m.gid(0)).halted = True
    m.run(handlers.ttl_tick(m.ctx, m.bot))
    deleted = {p["chat_id"] for p in m.session.sent(None, "DeleteMessage")}
    assert deleted == {m.chat(1)} and len(a) == 25 and b == 1


def test_a_group_that_is_not_active_has_no_ttl_deletions(m):
    m.ctx.ttl_pace = 0
    m.seed_in(1, delete_at=m.clock.wall - 5)
    groups.transition(m.db, m.gid(1), "pending", m.clock.wall)
    m.run(handlers.ttl_tick(m.ctx, m.bot))
    assert not m.session.sent(None, "DeleteMessage")


# ------------------------------------------------------------------------- reconcile rotation
def test_permanently_failing_dirty_groups_cannot_starve_the_others(m):
    for n in range(9):
        m.add_group(f"Г{n}", status="pending")
    m.ctx.reconcile_pace = 0
    error = TelegramNetworkError(GetChatMember(chat_id=1, user_id=1), "down")
    failing = [g.chat_id for g in m.groups[:5]]
    for chat in failing:
        for _ in range(20):
            m.session.script("GetChatMember", error, chat)
    for g in m.groups:
        m.ctx.runtime(g.id).dirty = True
    m.session.chats.update({g.chat_id: "creator" for g in m.groups})
    for _ in range(3):
        m.run(chats.reconcile_tick(m.ctx, m.bot))
    healthy = m.groups[5:]
    assert all(not m.ctx.runtime(g.id).dirty for g in healthy)
    assert all(groups.get(m.db, g.id).status == "active" for g in healthy)
    assert all(m.ctx.runtime(g.id).dirty for g in m.groups[:5])  # still waiting for Telegram


# --------------------------------------------------------------------------- privacy scan
SCOPE_LEAK = re.compile(r"scope|hmac:|owner:|quota:|member:", re.I)


def walk(value: object):
    if isinstance(value, dict):
        for k, v in value.items():
            if k not in ("chat_id", "user_id"):  # the addressee is not content
                yield str(k)
                yield from walk(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from walk(v)
    else:
        yield str(value)


def test_privacy_scan_across_groups(m, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    both(m, USER, OTHER)
    m.member(ADMIN_A, 0, 1, status="administrator")
    m.session.admins = [(ADMIN_A, False)]

    async def go() -> None:
        await m.publish_in(USER, 0, "сек-a")
        m.clock.advance(61)
        await m.publish_in(USER, 1, "сек-b")
        m.clock.advance(61)
        await m.publish_in(USER, 1, "сек-c")
        await m.press(OTHER, f"rp:{m.tok(1)}:2")
        await m.say(USER, "/groups")
        await m.say(USER, texts.BTN_MY)
        await m.say(ADMIN_A, "/moderation")
        await m.press(USER, f"dl:{m.tok(1)}:2")
        await m.press(USER, f"dy:{m.tok(1)}:2")

    m.run(go())
    blob = "\n".join(walk([p for _, p in m.session.calls]))
    scopes = [g.scope for g in m.groups if not g.legacy]
    internal = [f"№{g.id * 10:03d}" for g in m.groups]
    for secret in (*scopes, str(USER), str(OTHER), *internal, m.settings.secret.hex()):
        assert secret not in blob, secret
    assert not HEX64.search(blob)
    assert not SCOPE_LEAK.search(blob)
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (*scopes, str(USER), str(OTHER), m.tok(0), m.tok(1), "Альфа", "Бета"):
        assert secret not in log_text, secret
    m.db.close()
    raw = b"".join(p.read_bytes() for p in m.path.parent.glob("i.db*"))
    for number in (USER, OTHER, ADMIN_A):
        assert str(number).encode() not in raw
    for word in ("сек-a", "сек-b", "сек-c"):
        assert word.encode() not in raw  # no content


def test_internal_group_ids_never_appear_where_numbers_do(m):
    both(m, USER)

    async def go() -> None:
        for n in range(3):
            await m.publish_in(USER, 0, f"a{n}")
            m.clock.advance(61)
        await m.publish_in(USER, 1, "b")

    m.run(go())
    ((internal, number),) = m.rows("SELECT id, number FROM publications WHERE group_id=?", m.gid(1))
    assert internal == 4 and number == 1
    shown = " ".join(walk([p for n, p in m.session.calls if n != "GetChatMember"]))
    assert f"dl:{m.tok(1)}:4" not in shown and "№004" not in shown
    assert f"r_{m.tok(1)}_4" not in shown


def test_no_template_exposes_ids_scope_or_hashes():
    fields: set[str] = set()
    for name in dir(texts):
        value = getattr(texts, name)
        if isinstance(value, str):
            fields |= {f for _, f, _, _ in string.Formatter().parse(value) if f}
    assert not fields & {"scope", "hash", "group_id", "chat_id", "uid", "id", "token", "key"}


def test_group_context_flows_never_fall_back_to_the_selection_for_tokens(m):
    """A callback names its group: with another group selected, a token still wins."""
    both(m, USER)
    number = m.seed_in(0, uid=USER)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 1)
        await m.press(USER, f"dl:{m.tok(0)}:{number}")

    m.run(go())
    assert f"dy:{m.tok(0)}:{number}" in m.buttons(last(m))
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(1)  # the selection is untouched
