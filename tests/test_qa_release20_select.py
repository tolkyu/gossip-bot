"""QA release 2.0 (T25): selection rules of D35 B1, link matrix, fault matrix, restart."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from bot import chats, groups, jobs, selection, texts
from tests.conftest import GROUP
from tests.test_qa_release20 import bot_event, set_bot, world
from tests.test_qa_support import FAULTS

U1, U2, U3, U4 = 911000001, 911000002, 911000003, 911000004


def last(h, uid):
    return h.dms(uid)[-1]


def prompted(h, uid):
    return texts.IDENTIFY_WARNING in last(h, uid).get("text", "")


def asked(h, uid):
    return last(h, uid).get("text") == texts.GROUPS_ASK


# --- D35 B1, rule by rule -------------------------------------------------------------------------
def test_b1_legacy_is_always_a_candidate_and_nothing_else_is_probed(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1)  # also in Бета, but never connected
        mark = h.mark()
        await h.say(U1, texts.BTN_TELL)
        assert prompted(h, U1) and "ГРУПА-АЛЬФА" in last(h, U1)["text"]
        assert set(h.probes(mark)) == {h.chat(0)}  # group 1 is not enumerated

    asyncio.run(go())


def test_b1_deep_link_never_switches_silently_and_the_button_confirms(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1)
        await h.say(U1, texts.BTN_TELL)  # selection: legacy
        await h.say(U1, "чернетка")
        assert h.nonce(U1)
        await h.link(U1, "g", 1)
        msg = last(h, U1)
        assert "ГРУПА-БЕТА" in msg["text"] and f"sg:{h.tok(1)}" in h.buttons(msg)
        assert not prompted(h, U1) and h.pubs(1) == 0
        # the draft of group 0 is untouched: publishing still goes to group 0
        h.clock.advance(61)
        await h.press(U1, f"dr:ok:{h.nonce(U1)}")
        assert len(h.posts(0)) == 1 and h.posts(1) == []
        h.clock.advance(61)
        await h.link(U1, "g", 1)
        await h.press(U1, f"sg:{h.tok(1)}")
        assert prompted(h, U1) and "ГРУПА-БЕТА" in last(h, U1)["text"]
        await h.press(U1, f"sg:{h.tok(1)}")  # the pending link is single-use
        assert not prompted(h, U1) and texts.GROUP_SELECTED.split("{")[0] in last(h, U1)["text"]

    asyncio.run(go())


def test_b1_confirmation_with_a_live_draft_discards_it_once_and_expires(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1)
        await h.say(U1, texts.BTN_TELL)
        await h.say(U1, "стара")
        old_nonce = h.nonce(U1)
        await h.link(U1, "g", 1)
        await h.press(U1, f"sg:{h.tok(1)}")
        shown = [p["text"] for p in h.dms(U1)[-3:]]
        assert sum(texts.DRAFT_DISCARDED in t for t in shown) == 1
        await h.press(U1, f"dr:ok:{old_nonce}")  # the old preview is dead
        assert h.posts(0) == [] and h.posts(1) == []
        # a pending link expires after 15 minutes
        await h.link(U1, "j", 0)
        h.clock.advance(901)
        await h.press(U1, f"sg:{h.tok(0)}")
        assert not prompted(h, U1)

    asyncio.run(go())


def test_b1_only_candidate_without_other_choices_is_selected_and_named(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 1)
        await h.link(U1, "g", 1)
        assert prompted(h, U1) and "ГРУПА-БЕТА" in last(h, U1)["text"]

    asyncio.run(go())


def test_b1_lost_selection_asks_even_with_one_verified_group_left(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1)
        await h.link(U1, "j", 1)
        await h.press(U1, f"sg:{h.tok(1)}")
        h.member(U1, 0)  # leaves Бета: the only verified group left is the legacy one
        await h.say(U1, texts.BTN_TELL)
        assert asked(h, U1) and not prompted(h, U1)
        assert h.buttons(last(h, U1)) == [f"sg:{h.tok(0)}"]
        await h.press(U1, f"sg:{h.tok(0)}")
        await h.say(U1, texts.BTN_TELL)
        assert prompted(h, U1)

    asyncio.run(go())


def test_b1_two_verified_groups_ask_and_show_titles_with_dates(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1, 2)
        for i in (1, 2):
            await h.link(U1, "j", i)
        await h.say(U1, "/start")
        await h.say(U1, texts.BTN_TELL)
        assert asked(h, U1) or prompted(h, U1)
        await h.say(U1, texts.BTN_GROUPS)
        labels = h.labels(last(h, U1))
        assert len(labels) == 3 and all("додана 30.11.2026" in x for x in labels)
        await h.press(U1, f"sg:{h.tok(2)}")
        await h.say(U1, texts.BTN_TELL)
        await h.say(U1, "привіт")
        h.nonce(U1)  # never raises: there is a preview, and it names title and date
        assert "Опублікую тут: «ГРУПА-ГАМА» (додана 30.11.2026, код " in last(h, U1)["text"]

    asyncio.run(go())


def test_preview_names_title_and_date_even_for_a_single_group(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0)
        await h.say(U1, texts.BTN_TELL)
        await h.say(U1, "один")
        assert "Опублікую тут: «ГРУПА-АЛЬФА» (додана" in last(h, U1)["text"]

    asyncio.run(go())


def test_sessions_are_lost_on_restart_records_are_kept(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1)
        await h.link(U1, "j", 1)
        await h.press(U1, f"sg:{h.tok(1)}")
        rows = h.member_rows()
        assert rows >= 1
        h.restart()
        h.refresh()
        assert len(h.ctx.sessions) == 0 and h.member_rows() == rows
        await h.say(U1, texts.BTN_TELL)
        assert asked(h, U1)  # two verified groups, no selection in this process

    asyncio.run(go())


def test_probe_cap_ten_candidates_per_action(tmp_path):
    async def go():
        titles = tuple(f"ГРУПА-{i:02d}" for i in range(14))
        h = world(tmp_path, titles=titles)
        h.member(U1, *range(14))
        for g in h.groups:
            selection.remember(h.ctx, g, U1)
        for text in (texts.BTN_GROUPS, texts.BTN_TELL, "/moderation", texts.BTN_STATS):
            mark = h.mark()
            await h.say(U1, text)
            assert len(h.probes(mark)) <= 10, text
        await h.say(U1, texts.BTN_GROUPS)
        assert len(h.buttons(last(h, U1))) <= 10

    asyncio.run(go())


def test_lost_membership_drops_the_record_and_the_group_never_shows_again(tmp_path):
    async def go():
        h = world(tmp_path)
        h.member(U1, 0, 1)
        await h.link(U1, "j", 1)
        await h.press(U1, f"sg:{h.tok(1)}")
        rows = h.member_rows()
        h.member(U1, 0)
        await h.say(U1, texts.BTN_GROUPS)
        assert h.member_rows() == rows - 1
        assert all("БЕТА" not in p.get("text", "") for p in h.dms(U1)[-1:])
        assert f"sg:{h.tok(1)}" not in h.buttons(last(h, U1))

    asyncio.run(go())


# --- link matrix: actor x target, with indistinguishable refusals ---------------------------------
def signature(h, uid, mark):
    msgs = h.dms(uid)
    return (msgs[-1].get("text"), bool(msgs[-1].get("reply_markup")), len(h.probes(mark)) > 0)


async def open_as(h, uid, payload):
    h.clock.advance(15)  # stay under the per-user throttle
    mark = h.mark()
    n = len(h.dms(uid))
    await h.start(uid, payload)
    assert len(h.dms(uid)) > n, payload
    return signature(h, uid, mark)


KINDS = ("j", "g", "c", "r", "p")


def test_link_matrix_non_members_cannot_tell_unknown_foreign_inactive_or_missing(tmp_path):
    async def go():
        h = world(tmp_path)
        h.seed_in(1, uid=U4)  # a real post #1 in Бета
        h.member(U1, 0, 1)  # M: member of 0 and 1
        h.member(U2)  # N: member of nothing
        h.member(U3, 0, 1)  # X: ex-member, record present, then leaves
        await h.link(U3, "j", 1)
        h.member(U3)
        h.set_status(U3, 1, "left")
        unknown = "f" * 20
        with h.db.tx() as c:
            c.execute("UPDATE groups SET status='inactive' WHERE id=?", (h.gid(2),))
        for uid in (U2, U3):
            seen = set()
            for kind in KINDS:
                num = "" if kind in "jgc" else "_1"
                sigs = {
                    (target, await open_as(h, uid, f"{kind}_{tok}{num}"))
                    for target, tok in (
                        ("real", h.tok(1)),
                        ("unknown", unknown),
                        ("inactive", h.tok(2)),
                        ("legacy", h.tok(0)),
                    )  # fmt: skip
                }
                texts_ = {s[1][0] for s in sigs}
                assert texts_ == {texts.NOT_MEMBER}, (uid, kind, sigs)
                seen |= {s[1][1:] for s in sigs}
                if kind in "rp":  # a missing number looks like an existing one
                    assert await open_as(h, uid, f"{kind}_{h.tok(1)}_999") == await open_as(
                        h, uid, f"{kind}_{h.tok(1)}_1"
                    )
            assert len(seen) == 1, f"probe or markup pattern tells targets apart: {seen}"
        # the member sees the difference only for what he may know
        for kind in "gcjrp":
            num = "" if kind in "jgc" else "_1"
            await h.start(U1, f"{kind}_{h.tok(1)}{num}")
            assert last(h, U1)["text"] != texts.NOT_MEMBER, kind
        assert (await open_as(h, U1, f"r_{h.tok(1)}_999"))[0] == texts.LINK_UNAVAILABLE
        assert (await open_as(h, U1, f"j_{unknown}"))[0] == texts.NOT_MEMBER
        assert (await open_as(h, U1, f"j_{h.tok(2)}"))[0] == texts.NOT_MEMBER

    asyncio.run(go())


def test_old_style_links_mean_the_legacy_group_only(tmp_path):
    async def go():
        h = world(tmp_path)
        h.seed_in(0, uid=U4)
        h.member(U1, 0)
        h.member(U2, 1)  # member of Бета only
        h.member(U3)
        for kind in ("g", "c", "r_1", "p_1"):
            await h.start(U1, kind)
            assert last(h, U1)["text"] != texts.NOT_MEMBER, kind
            for stranger in (U2, U3):
                await h.start(stranger, kind)
                assert last(h, stranger)["text"] == texts.NOT_MEMBER, (stranger, kind)

    asyncio.run(go())


def test_without_a_legacy_group_old_links_answer_a_stranger_like_an_unknown_token(tmp_path):
    """R81: unknown token, foreign group and missing publication are alike to a non-member."""

    async def go():
        h = world(tmp_path)
        with h.db.tx() as c:
            c.execute("UPDATE groups SET legacy=0")
        h.member(U2)
        h.member(U3)
        ref = await open_as(h, U2, f"r_{'e' * 20}_1")
        for old in ("g", "c", "r_1", "p_1"):
            assert await open_as(h, U3, old) == ref, old

    asyncio.run(go())


# --- fault matrix over the new flows ---------------------------------------------------------
def setup_two(tmp, name, **kw):
    h = world(tmp / name, **kw)
    h.session.allow_unknown = True
    h.member(U1, 0, 1)
    h.member(U2, 0, 1)
    h.set_status(U2, 1, "admin_del")
    return h


async def flow_link_other(h):
    await h.say(U1, texts.BTN_TELL)
    await h.link(U1, "g", 1)


async def flow_confirm(h):
    await h.press(U1, f"sg:{h.tok(1)}")


async def flow_groups(h):
    await h.say(U1, texts.BTN_GROUPS)


async def flow_publish(h):
    await h.press(U1, f"dr:ok:{h.nonce(U1)}")


async def flow_report(h):
    await h.press(U1, f"rp:{h.tok(1)}:1")


async def flow_moderate(h):
    await h.press(U2, f"mo:d:{h.tok(1)}:1")


async def flow_reconcile(h):
    await bot_event(h, -1004100000001, "creator", "Нова")
    await chats.reconcile_tick(h.ctx, h.bot)
    h.clock.advance(61)
    await jobs.tick(h.ctx, h.bot)


async def flow_startup(h):
    await chats.startup_reconcile(h.ctx, h.bot)


async def pre_link(h):
    await h.link(U1, "j", 1)


async def pre_preview(h):
    await h.link(U1, "j", 1)
    await h.press(U1, f"sg:{h.tok(1)}")
    await h.say(U1, texts.BTN_TELL)
    await h.say(U1, "текст")


async def pre_seed(h):
    h.seed_in(1, uid=U3)
    with h.db.tx() as c:
        c.execute(
            "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
            "SELECT group_id, id, ?, 'open' FROM publications WHERE group_id=?",
            ("q" * 64, h.gid(1)),
        )


async def pre_none(h):
    return None


FLOWS = {
    "link to another group": (pre_none, flow_link_other),
    "confirm button": (pre_link, flow_confirm),
    "groups list": (pre_none, flow_groups),
    "publish": (pre_preview, flow_publish),
    "report": (pre_seed, flow_report),
    "moderation delete": (pre_seed, flow_moderate),
    "register, reconcile, welcome": (pre_none, flow_reconcile),
    "startup reconcile": (pre_none, flow_startup),
}
ALLOWED_CHATS = {
    "link to another group": set(),
    "confirm button": set(),
    "groups list": set(),
    "publish": {1},
    "report": set(),
    "moderation delete": {1},
    "register, reconcile, welcome": set(),
    "startup reconcile": set(),
}


def invariants(h, flow, uid_checked=U1):
    bad = list(h.session.bad)
    if h.db.conn.execute("PRAGMA foreign_key_check").fetchall():
        bad.append("foreign key violation")
    allowed = {h.groups[i].chat_id for i in ALLOWED_CHATS[flow]} | {-1004100000001}
    for name, p in h.session.calls:
        chat = p.get("chat_id")
        if isinstance(chat, int) and chat < 0 and name.startswith(("Send", "Delete")):
            if chat not in allowed and name != "SendMessage":
                bad.append(f"{name} into {chat}")
            if name == "SendMessage" and chat not in allowed:
                bad.append(f"send into {chat}")
    # a connection record exists only for a group the user really is in (never for group 2)
    rows = h.db.conn.execute("SELECT group_id FROM members").fetchall()
    if any(r[0] == h.gid(2) for r in rows):
        bad.append("record for a group nobody is in")
    for d in list(h.ctx.drafts._drafts.values()):
        if d.state == "sending":
            bad.append("draft stuck in SENDING")
    return bad


@pytest.mark.parametrize("flow", list(FLOWS))
def test_every_api_call_of_the_new_flows_survives_each_of_the_eight_faults(tmp_path, flow):
    pre, action = FLOWS[flow]

    async def run(name, fault_at=None, kind=None):
        h = setup_two(tmp_path, name)
        await pre(h)
        h.clock.advance(61)
        base = h.session.n
        if kind is not None:
            h.session.fail_at(base + fault_at, FAULTS[kind])
        try:
            await action(h)
        except asyncio.CancelledError:
            assert kind == "cancel"
        calls = h.session.n - base
        bad = invariants(h, flow)
        assert not bad, (flow, kind, fault_at, bad)
        # the user is not stuck: a fault-free action still answers
        h.session.faults.clear()
        h.clock.advance(61)
        n = len(h.dms(U1))
        await h.say(U1, "/start")
        assert len(h.dms(U1)) > n, (flow, kind, fault_at)
        return calls

    total = asyncio.run(run("dry"))
    assert total >= 1
    for i in range(total):
        for kind in FAULTS:
            asyncio.run(run(f"f{i}{kind}", i, kind))


def test_cancelled_publish_never_leaves_the_user_stuck_or_double_posts(tmp_path):
    async def go():
        h = setup_two(tmp_path, "c")
        await pre_preview(h)
        h.clock.advance(61)
        h.session.fail_at(h.session.n + 3, FAULTS["cancel"])
        with contextlib.suppress(asyncio.CancelledError):
            await flow_publish(h)
        h.clock.advance(61)
        await h.say(U1, "/start")
        assert len(h.posts(1)) <= 1 and h.posts(0) == []

    asyncio.run(go())


_ = (GROUP, groups, set_bot)
