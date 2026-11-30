# ruff: noqa: F811
"""QA T12: validation of R55-R62 (commands, navigation) and the T9 fixes. Black-box through the
real dispatcher with a fault-injecting fake transport; bot/ is never edited. Mutation checks at the
end disable five new guards by monkeypatch / source rewrite and require the check to FAIL."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import json
import types

import pytest
from aiogram.types import BotCommandScopeAllGroupChats, BotFullInfo, Update

from bot import access, drafts, handlers, limits, texts
from bot.content import CAPTION_LIMIT, TEXT_LIMIT
from bot.limits import Throttle
from tests import conftest as cf
from tests.conftest import GROUP, OTHER, USER
from tests.test_qa_support import (  # noqa: F401  (fixtures)
    FAULTS,
    FaultSession,
    HttpReply,
    QAHarness,
    WireSession,
    logbuf,
)

ADMIN = 777000111


class CmdSession(FaultSession):
    """getMe returns BotFullInfo like the real API (aiogram's mention check reads
    ``active_usernames``); FakeSession's plain User would break /cmd@bot for the wrong reason."""

    def _default(self, name, payload):
        if name == "GetMe":
            return BotFullInfo.model_construct(
                id=999, is_bot=True, first_name="bot", username="gossip_test_bot"
            )
        return super()._default(name, payload)


_ids = itertools.count()


@pytest.fixture
def mk(tmp_path):
    made: list[QAHarness] = []

    def make(session_cls=CmdSession) -> QAHarness:
        h = QAHarness(tmp_path / f"q{next(_ids)}.db", session_cls)
        h.session.members[ADMIN] = "administrator"
        made.append(h)
        return h

    yield make
    for h in made:
        with contextlib.suppress(Exception):
            h.db.conn.close()


def attempt(h, coro):
    try:
        h.run(coro)
    except BaseException as exc:  # noqa: BLE001
        return exc
    return None


def user_texts(h, uid=USER):
    return [p["text"] for p in h.dms(uid)]


def answers(h):
    return [p for n, p in h.session.calls if n == "AnswerCallbackQuery"]


def methods(h, name):
    return [p for n, p in h.session.calls if n == name]


async def block_publish(h):
    """Publish tap whose group send hangs: the draft sits in SENDING."""
    await h.draft()
    ev = asyncio.Event()
    h.session.script("SendMessage", ev, GROUP)
    task = asyncio.create_task(h.press(USER, f"dr:ok:{h.nonce()}"))
    for _ in range(500):
        await asyncio.sleep(0.005)  # real time: aiogram offloads some work, yields alone race
        if h.drafts_in(drafts.SENDING):
            break
    assert h.drafts_in(drafts.SENDING)
    return ev, task


async def enter(h, state):
    if state == "ask":
        await h.say(USER, texts.BTN_TELL)
    elif state == "preview":
        await h.draft()


# ---------------------------------------------------------------- state matrix
MENU_CMDS = {
    "/menu": texts.MENU_TEXT,
    "/mygossips": None,
    "/stats": None,
    "/rules": texts.RULES_INTRO,
    "/privacy": texts.HELP_PRIVACY,
}


@pytest.mark.parametrize("state", ["none", "ask", "preview"])
@pytest.mark.parametrize("cmd", [*MENU_CMDS, "/help", "/gossip", "/start", "/cancel"])
def test_command_in_every_draft_state_one_notice(mk, state, cmd):
    h = mk()

    async def go():
        await enter(h, state)
        before = len(h.dms())
        await h.say(USER, cmd)
        return h.dms()[before:]

    new = h.run(go())
    t = [p["text"] for p in new]
    had = state != "none"
    assert not h.group_posts()
    if cmd == "/cancel":
        assert len(t) == 1, t  # exactly one answer (R59)
        assert t[0] == (texts.CANCELLED if had else texts.NOTHING_TO_CANCEL)
        assert not h.ctx.drafts.get(USER)
        return
    assert t.count(texts.DRAFT_DISCARDED) == (1 if had else 0), t  # R44 one notice
    body = t[1:] if had else t
    assert len(body) == (len(texts.HELP_PARTS) if cmd == "/help" else 1), body
    if cmd == "/gossip":
        assert h.ctx.drafts.get(USER).state == drafts.ASK
    else:
        assert h.ctx.drafts.get(USER) is None
    if cmd in MENU_CMDS and MENU_CMDS[cmd]:
        assert MENU_CMDS[cmd] in body[0]
    if cmd in ("/menu", "/start"):
        kb = new[-1]["reply_markup"]
        assert (
            kb["is_persistent"] is True and len(sum(kb["keyboard"], [])) == 7
        )  # R65/R64: six buttons, plus «Мої групи» (R83)


@pytest.mark.parametrize(
    "cmd", ["/menu", "/gossip", "/mygossips", "/stats", "/rules", "/privacy", "/help", "/start",
            "/cancel"]
)  # fmt: skip
def test_command_while_sending_refused_and_send_completes(mk, cmd):
    h = mk()

    async def go():
        ev, task = await block_publish(h)
        before = len(h.dms())
        await h.say(USER, cmd)
        mid = h.dms()[before:]
        assert [p["text"] for p in mid] == [texts.ALREADY_PUBLISHING], mid
        assert h.drafts_in(drafts.SENDING)
        ev.set()
        await task

    h.run(go())
    assert len(h.group_posts()) == 1 and h.count("published") == 1


@pytest.mark.parametrize("state", ["none", "ask", "preview", "sending"])
def test_mn_every_state(mk, state):
    h = mk()

    async def go():
        task = ev = None
        if state == "sending":
            ev, task = await block_publish(h)
        else:
            await enter(h, state)
        before = len(h.dms())
        await h.press(USER, "mn")
        new = [p["text"] for p in h.dms()[before:]]
        if ev:
            ev.set()
            await task
        return new

    new = h.run(go())
    assert len(answers(h)) == 1 + (state == "sending") * 1 or state == "sending"
    if state == "sending":
        assert new == []
        assert any(a.get("text") == texts.ALREADY_PUBLISHING_ALERT for a in answers(h))
    else:
        assert new.count(texts.DRAFT_DISCARDED) == (state != "none")
        assert new[-1] == texts.MENU_TEXT and len(new) == 1 + (state != "none")
        assert h.ctx.drafts.get(USER) is None


@pytest.mark.parametrize("data", ["mnx", "mn:1", "mn ", "mn\n", "mn1"])
def test_mn_malformed_is_stale_and_changes_nothing(mk, data):
    h = mk()

    async def go():
        await h.draft()
        before = len(h.dms())
        await h.press(USER, data)
        return h.dms()[before:]

    assert h.run(go()) == []
    assert h.ctx.drafts.get(USER).state == drafts.PREVIEW
    assert [a.get("text") for a in answers(h)] == [texts.STALE_BUTTON_ALERT]


def test_stale_mn_after_membership_lost_alerts_clears_draft_no_menu(mk):
    h = mk()

    async def go():
        await h.draft()
        h.session.members[USER] = "left"
        before = len(h.dms())
        await h.press(USER, "mn")
        return h.dms()[before:]

    assert h.run(go()) == []
    assert h.ctx.drafts.get(USER) is None
    assert [a.get("text") for a in answers(h)] == [texts.NOT_MEMBER]


def test_mn_membership_unavailable_fails_closed(mk):
    h = mk()
    h.session.script("GetChatMember", RuntimeError("SECRETMARK"))
    h.run(h.press(USER, "mn"))
    assert not h.dms() and [a.get("text") for a in answers(h)] == [texts.MEMBERSHIP_UNAVAILABLE]


def test_stale_mn_twice_second_is_harmless(mk):
    h = mk()

    async def go():
        await h.draft()
        await h.press(USER, "mn")
        before = len(h.dms())
        await h.press(USER, "mn")
        return [p["text"] for p in h.dms()[before:]]

    assert h.run(go()) == [texts.MENU_TEXT]  # no second discard notice


# ---------------------------------------------------------------- /cancel R59
@pytest.mark.parametrize("status", ["left", "kicked", "restricted_out"])
def test_cancel_non_member_clears_draft_single_answer_no_menu(mk, status):
    h = mk()

    async def go():
        await h.draft()
        h.session.members[USER] = status
        before = len(h.dms())
        await h.say(USER, "/cancel")
        return h.dms()[before:]

    new = h.run(go())
    assert [p["text"] for p in new] == [texts.NOT_MEMBER]
    assert new[0]["reply_markup"] == {"remove_keyboard": True}
    assert h.ctx.drafts.get(USER) is None


@pytest.mark.parametrize("had", [True, False])
def test_cancel_membership_unavailable(mk, had):
    h = mk()

    async def go():
        if had:
            await h.draft()
        h.session.script("GetChatMember", RuntimeError("SECRETMARK"))
        before = len(h.dms())
        await h.say(USER, "/cancel")
        return [p["text"] for p in h.dms()[before:]]

    new = h.run(go())
    assert new == [texts.CANCELLED if had else texts.MEMBERSHIP_UNAVAILABLE]
    assert h.ctx.drafts.get(USER) is None
    assert not any(a for a in h.dms() if a.get("reply_markup", {}).get("keyboard"))


# ---------------------------------------------------------------- variants
@pytest.mark.parametrize(
    "text",
    ["/stats", "/gossip@gossip_test_bot", "/gossip extra args", "/cancel now", "/menu",
     "/rules", "/privacy", "/help", "/start g", "/mygossips", "/moderation"],
)  # fmt: skip
def test_command_text_in_ask_state_is_never_content(mk, text):
    h = mk()

    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.say(USER, text)

    h.run(go())
    assert not h.group_posts()
    assert not any(texts.PREVIEW_HEADER in t for t in user_texts(h))
    d = h.ctx.drafts.get(USER)
    assert d is None or d.content is None


@pytest.mark.parametrize("text", ["/GOSSIP", "/gossip@other_bot", "/Cancel", "/gossip2"])
def test_unrecognised_command_variants_never_publish_without_confirm(mk, text):
    h = mk()

    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.say(USER, text)

    h.run(go())
    assert not h.group_posts() and h.count("published") == 0 and h.quota_total() == 0


@pytest.mark.parametrize("text", ["/GOSSIP", "/gossip@other_bot", "/gossip2"])
def test_unrecognised_command_without_draft_gets_unknown_input(mk, text):
    h = mk()
    h.run(h.say(USER, text))
    assert user_texts(h) == [texts.UNKNOWN_INPUT]


def test_gossip_with_botname_and_args_work_outside_draft(mk):
    h = mk()
    h.run(h.say(USER, "/gossip@gossip_test_bot arg"))
    assert h.ctx.drafts.get(USER).state == drafts.ASK


def test_caption_containing_command_is_content_not_command(mk):
    h = mk()

    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.photo(USER, caption="/cancel")

    h.run(go())
    d = h.ctx.drafts.get(USER)
    assert d is not None and d.state == drafts.PREVIEW and d.content.text == "/cancel"
    assert not h.group_posts()


def test_commands_in_group_chat_are_ignored(mk):
    h = mk()
    for c in ("/menu", "/stats", "/cancel", "/help", "/moderation"):
        h.run(h.say_group(USER, c))
    assert not h.session.calls


# ---------------------------------------------------------------- non-members
@pytest.mark.parametrize("cmd", ["/menu", "/gossip", "/mygossips", "/stats", "/rules",
                                 "/privacy", "/help", "/start"])  # fmt: skip
def test_non_member_every_command_refused_and_draft_dropped(mk, cmd):
    h = mk()

    async def go():
        await h.draft()
        h.session.members[USER] = "left"
        before = len(h.dms())
        await h.say(USER, cmd)
        return [p["text"] for p in h.dms()[before:]]

    assert h.run(go()) == [texts.NOT_MEMBER]
    assert h.ctx.drafts.get(USER) is None


@pytest.mark.parametrize("cmd", ["/menu", "/gossip", "/mygossips", "/stats", "/rules",
                                 "/privacy", "/help", "/start"])  # fmt: skip
def test_membership_unavailable_every_command_fails_closed(mk, cmd):
    h = mk()
    h.session.script("GetChatMember", RuntimeError("SECRETMARK"))
    h.run(h.say(USER, cmd))
    assert user_texts(h) == [texts.MEMBERSHIP_UNAVAILABLE]


# ---------------------------------------------------------------- fault injection
SCENARIOS: dict[str, tuple] = {}


def scen(name, setup, action, cancel_draft=False):
    SCENARIOS[name] = (setup, action, cancel_draft)


async def _none(h):
    return None


async def _seed_list(h):
    for _ in range(3):
        h.seed()


for _cmd in ("/menu", "/gossip", "/stats", "/rules", "/privacy", "/help", "/start", "/mygossips"):
    scen(f"{_cmd}-nodraft", _seed_list, lambda h, c=_cmd: h.say(USER, c))
    scen(f"{_cmd}-preview", lambda h: h.draft(), lambda h, c=_cmd: h.say(USER, c))
scen("cancel-ask", lambda h: h.say(USER, texts.BTN_TELL), lambda h: h.say(USER, "/cancel"), True)
scen("cancel-preview", lambda h: h.draft(), lambda h: h.say(USER, "/cancel"), True)
scen("cancel-none", _none, lambda h: h.say(USER, "/cancel"))
scen("mn-preview", lambda h: h.draft(), lambda h: h.press(USER, "mn"))
scen("mn-none", _none, lambda h: h.press(USER, "mn"))
scen("content", lambda h: h.say(USER, texts.BTN_TELL), lambda h: h.say(USER, "text body"))
scen("my-page", _seed_list, lambda h: h.press(USER, "my:0"))
scen("dl", _seed_list, lambda h: h.press(USER, "dl:1"))
scen("dy", _seed_list, lambda h: h.press(USER, "dy:1"))


def _no_secret(h):
    for name, p in h.session.calls:
        blob = json.dumps(p, ensure_ascii=False)
        assert "SECRETMARK" not in blob, (name, blob)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_fault_at_every_api_call(mk, name):
    setup, action, cancel_draft = SCENARIOS[name]
    probe = mk()
    probe.run(setup(probe))
    base = probe.session.n
    probe.run(action(probe))
    n_calls = probe.session.n - base
    assert n_calls >= 1
    for i in range(n_calls):
        for fname, fault in FAULTS.items():
            h = mk()
            h.run(setup(h))
            seen = len(h.dms())
            h.session.fail_at(h.session.n + i, fault)
            exc = attempt(h, action(h))
            ctx = f"{name} call#{i} {fname}"
            if exc is not None:
                assert fname == "cancel" and isinstance(exc, asyncio.CancelledError), (ctx, exc)
            _no_secret(h)
            assert not h.group_posts(), ctx
            assert not h.drafts_in(drafts.SENDING), ctx
            assert h.count("pending") == 0 and h.quota_total() == 0, ctx
            if cancel_draft:
                assert h.ctx.drafts.get(USER) is None, ctx  # R59: cleared before any await
                real = [p["text"] for p in h.dms()[seen:] if p["text"] != texts.UNEXPECTED_ERROR]
                assert len(real) <= 1, (ctx, real)
            # liveness: next /cancel is answered and the user is not stuck
            attempt(h, h.say(USER, "/cancel"))
            assert h.ctx.drafts.get(USER) is None, ctx


def test_fault_at_every_call_of_publish_tap_never_double_posts(mk):
    probe = mk()

    async def pre(h):
        await h.draft()
        return h.nonce()

    nonce = probe.run(pre(probe))
    base = probe.session.n
    probe.run(probe.press(USER, f"dr:ok:{nonce}"))
    total = probe.session.n - base
    for i in range(total):
        for fname, fault in FAULTS.items():
            h = mk()
            nonce = h.run(pre(h))
            h.session.fail_at(h.session.n + i, fault)
            attempt(h, h.press(USER, f"dr:ok:{nonce}"))
            ctx = f"publish call#{i} {fname}"
            _no_secret(h)
            assert len(h.group_posts()) <= 1, ctx
            assert not h.drafts_in(drafts.SENDING), ctx
            assert h.count("pending") == 0, ctx
            assert h.count("published") <= 1, ctx


def test_rate_limit_429_and_migrate_texts_reach_user(mk):
    from tests.test_qa_support import migrate, retry

    h = mk()

    async def go(h, fault):
        await h.draft()
        h.session.script("SendMessage", fault(None), GROUP)
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go(h, retry))
    assert "7" in h.last_texts() and "зачекати" in h.last_texts()
    assert h.ctx.drafts.get(USER).state == drafts.PREVIEW and h.quota_total() == 0
    h2 = mk()
    h2.run(go(h2, migrate))
    assert h2.last_texts() == texts.PUBLISH_FAILED and not h2.rt.halted  # R80: moved


def test_kind_label_reply_vs_gossip(mk):
    h = mk()
    pub = h.seed(uid=OTHER)

    async def go():
        await h.say(USER, f"/start r_{pub}")
        await h.say(USER, "відповідь")
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    assert texts.REPLY_SUCCESS in h.last_texts()
    h2 = mk()
    h2.run(h2.publish())
    assert texts.PUBLISH_SUCCESS in h2.last_texts()


def test_help_limits_filled_from_settings(mk):
    h = mk()
    h.run(h.say(USER, "/help"))
    blob = "\n".join(user_texts(h))
    assert "{" not in blob and "}" not in blob
    s = h.settings
    for v in (s.rate_limit, s.daily_limit, TEXT_LIMIT, CAPTION_LIMIT, limits.REPORT_DAILY_LIMIT):
        assert str(v) in blob
    h.run(h.say(USER, texts.BTN_HELP))
    assert len(user_texts(h)) == 2 * len(texts.HELP_PARTS)


def test_rules_and_privacy_distinct_help_keeps_all(mk):
    h = mk()
    h.run(h.say(USER, "/rules"))
    h.run(h.say(USER, "/privacy"))
    r, p = user_texts(h)
    assert r != p and texts.HELP_PRIVACY == p and texts.RULES in r
    h.run(h.say(USER, "/help"))
    full = "\n".join(user_texts(h)[2:])
    assert texts.HELP_HOW.split("\n")[0] in full and texts.HELP_PRIVACY in full


# ---------------------------------------------------------------- races
@pytest.mark.parametrize("yields", [0, 1, 2, 3])
@pytest.mark.parametrize("order", ["tap_first", "other_first"])
@pytest.mark.parametrize("other", ["/cancel", "mn", "/menu", "/gossip"])
def test_race_other_vs_publish_tap(mk, yields, order, other):
    h = mk()

    async def go():
        await h.draft()
        h.session.yields = yields
        tap = h.press(USER, f"dr:ok:{h.nonce()}")
        oth = h.press(USER, "mn") if other == "mn" else h.say(USER, other)
        pair = (tap, oth) if order == "tap_first" else (oth, tap)
        await asyncio.gather(*pair)

    h.run(go())
    posts = len(h.group_posts())
    t = user_texts(h)
    assert posts <= 1 and h.count("pending") == 0 and not h.drafts_in(drafts.SENDING)
    assert h.count("published") == posts
    if posts == 1:
        assert texts.CANCELLED not in t and texts.DRAFT_DISCARDED not in t, t
        assert h.quota_total() == 1
    else:
        assert h.quota_total() == 0
    assert t.count(texts.CANCELLED) <= 1 and t.count(texts.DRAFT_DISCARDED) <= 1


@pytest.mark.parametrize("pair", [("/gossip", "/gossip"), ("/cancel", "/gossip"),
                                  ("/menu", "/cancel"), ("/stats", "/stats"),
                                  ("/help", "/menu"), ("/cancel", "/cancel")])  # fmt: skip
@pytest.mark.parametrize("yields", [0, 1, 3])
def test_two_commands_in_parallel(mk, pair, yields):
    h = mk()

    async def go():
        await h.draft()
        h.session.yields = yields
        await asyncio.gather(h.say(USER, pair[0]), h.say(USER, pair[1]))

    h.run(go())
    assert len(h.ctx.drafts._drafts) <= 1 and not h.drafts_in(drafts.SENDING)
    assert not h.group_posts()
    t = user_texts(h)
    assert texts.UNEXPECTED_ERROR not in t
    assert t.count(texts.CANCELLED) <= 1
    assert t.count(texts.DRAFT_DISCARDED) <= (2 if pair == ("/gossip", "/gossip") else 1)


# ---------------------------------------------------------------- wire: setMyCommands
def test_wire_set_and_delete_my_commands_scopes(mk):
    from bot.__main__ import register_commands

    h = mk(WireSession)
    h.run(register_commands(h.bot))
    w = h.session.wire
    assert [n for n, _ in w] == ["DeleteMyCommands", "DeleteMyCommands", "SetMyCommands"]
    assert "scope" not in w[0][1] or json.loads(w[0][1]["scope"]) == {"type": "default"}
    assert json.loads(w[1][1]["scope"]) == {"type": "all_group_chats"}
    assert json.loads(w[2][1]["scope"]) == {"type": "all_private_chats"}
    cmds = json.loads(w[2][1]["commands"])
    assert cmds == [{"command": c, "description": d} for c, d in texts.COMMANDS]
    assert [c["command"] for c in cmds] == [
        "start",
        "menu",
        "gossip",
        "confess",
        "poll",
        "mygossips",
        "groups",
        "stats",
        "rules",
        "privacy",
        "help",
        "cancel",
    ]  # fmt: skip  (R55 as amended by R63-R65 and R83: twelve commands)
    for c in cmds:
        assert 1 <= len(c["command"]) <= 32 and 3 <= len(c["description"]) <= 256
        assert c["command"] == c["command"].lower()
    assert "language_code" not in w[2][1]


@pytest.mark.parametrize("idx", [0, 1, 2])
@pytest.mark.parametrize("fname", sorted(FAULTS))
def test_register_commands_fault_nonfatal_type_only(mk, logbuf, idx, fname):
    from bot.__main__ import register_commands

    h = mk()
    h.session.fail_at(idx, FAULTS[fname])
    exc = attempt(h, register_commands(h.bot))
    if fname == "cancel":
        assert isinstance(exc, asyncio.CancelledError)  # shutdown must not be swallowed
        return
    assert exc is None
    assert [n for n, _ in h.session.calls] == [
        "DeleteMyCommands", "DeleteMyCommands", "SetMyCommands",
    ]  # fmt: skip
    out = logbuf.getvalue()
    assert "commands_failed" in out and "SECRETMARK" not in out


def test_register_commands_http_error_replies_through_real_check_response(mk, logbuf):
    from bot.__main__ import register_commands

    h = mk(WireSession)
    h.session.http["SetMyCommands"].append(
        HttpReply(400, {"ok": False, "error_code": 400, "description": "Bad SECRETMARK"})
    )
    h.run(register_commands(h.bot))
    assert "SECRETMARK" not in logbuf.getvalue()


# ---------------------------------------------------------------- throttle (unit)
def test_throttle_burst_then_refill():
    t = Throttle()
    assert [t.allow(1, 0.0) for _ in range(25)].count(True) == 20
    assert not t.allow(1, 0.5)
    assert t.allow(1, 1.0) and not t.allow(1, 1.0)
    assert [t.allow(1, 3.0) for _ in range(3)] == [True, True, False]
    assert sum(t.allow(1, 1000.0) for _ in range(30)) == 20  # capped, no banking beyond burst


def test_throttle_denied_calls_do_not_extend_penalty():
    t = Throttle()
    for _ in range(20):
        t.allow(1, 0.0)
    for k in range(200):
        assert not t.allow(1, 0.0 + k * 0.001)
    assert t.allow(1, 1.0)  # hammering never pushed recovery beyond ~1 s


def test_throttle_users_isolated_and_clock_backwards_safe():
    t = Throttle()
    for _ in range(20):
        t.allow(1, 10.0)
    assert not t.allow(1, 10.0) and t.allow(2, 10.0)
    assert not t.allow(1, 5.0)  # backwards clock never refunds tokens


def test_throttle_normal_use_never_throttled():
    t = Throttle()
    now = 0.0
    for _ in range(5000):  # one action per second forever
        now += 1.0
        assert t.allow(7, now)
    for _ in range(20):  # a fast 20-tap flick through pages
        assert t.allow(8, now)
    now += 3.0
    assert all(t.allow(8, now + k * 0.5) for k in range(3))


def test_throttle_eviction_bounded_and_drained_bucket_is_last_to_go():
    t = Throttle(max_entries=5)
    for _ in range(25):
        t.allow(666, 0.0)  # abusive, drained
    for u in range(1, 4):
        t.allow(u, 0.0)
    for u in range(100, 140):  # churn of fresh ids
        t.allow(u, 0.0)
        assert len(t) <= 5
    assert not t.allow(666, 0.0)  # abuser was not reset by churn


def test_throttle_prune_drops_refilled_only():
    t = Throttle()
    for _ in range(20):
        t.allow(1, 0.0)
    t.allow(2, 0.0)
    t.prune(5.0)
    assert len(t) == 1  # user 2 (19/20 -> full by 1 s) gone, 1 (0 -> 5) still drained
    t.prune(100.0)
    assert len(t) == 0


def test_throttle_table_stays_bounded_under_id_flood():
    t = Throttle(max_entries=100)
    for u in range(10_000):
        t.allow(u, u * 0.001)
    assert len(t) <= 100


# ---------------------------------------------------------------- throttle (dispatcher)
def test_throttle_messages_burst_dropped_before_any_api_call(mk):
    h = mk()

    async def go():
        for _ in range(20):
            await h.say(USER, "/stats")
        n = len(h.session.calls)
        await h.say(USER, "/stats")
        assert len(h.session.calls) == n  # dropped: no getChatMember, no reply
        h.clock.advance(1)
        await h.say(USER, "/stats")
        assert len(h.session.calls) == n + 2

    h.run(go())


def test_throttle_callbacks_and_messages_share_budget(mk):
    h = mk()

    async def go():
        for i in range(20):
            await (h.say(USER, "/stats") if i % 2 else h.press(USER, "my:0"))
        n = len(h.session.calls)
        await h.press(USER, "my:0")
        await h.press(USER, "mn")
        await h.press(USER, "dr:ok:" + "0" * 8)
        await h.say(USER, "/cancel")
        assert len(h.session.calls) == n
        await h.press(OTHER, "my:0")  # other user unaffected
        assert len(h.session.calls) > n

    h.run(go())


def test_throttle_never_hits_person_browsing_normally(mk):
    h = mk()
    h.seed()

    async def go():
        for i in range(150):
            before = len(h.session.calls)
            if i % 3 == 0:
                await h.say(USER, "/mygossips")
            elif i % 3 == 1:
                await h.press(USER, "my:0")
            else:
                await h.say(USER, "/menu")
            assert len(h.session.calls) > before, i
            h.clock.advance(1.0)
        for _ in range(12):  # sudden quick burst of taps
            before = len(h.session.calls)
            await h.press(USER, "my:0")
            assert len(h.session.calls) > before

    h.run(go())


def test_group_messages_do_not_consume_private_budget(mk):
    h = mk()

    async def go():
        for _ in range(60):
            await h.say_group(USER, "/stats")
        before = len(h.session.calls)
        await h.say(USER, "/stats")
        assert len(h.session.calls) > before

    h.run(go())


def test_callback_without_message_does_not_crash_middleware(mk, logbuf):
    h = mk()
    cb = {
        "id": "x", "chat_instance": "c", "data": "mn",
        "from": {"id": USER, "is_bot": False, "first_name": "M"},
    }  # fmt: skip
    h.run(h.feed({"callback_query": cb}))
    assert "handler_error" not in logbuf.getvalue()


# ---------------------------------------------------------------- moderation
def _reported(h, status_of_admin):
    pub = h.seed(uid=USER)
    h.session.members[ADMIN] = status_of_admin
    h.session.admins.append((ADMIN, False))
    h.run(h.press(OTHER, f"rp:{pub}"))
    return pub


def _open(h, pub):
    return h.rows("SELECT status FROM reports WHERE pub_id=?", pub)


def check_no_delete_right(h):
    pub = _reported(h, "admin_nodel")
    h.run(h.press(ADMIN, f"mo:d:{pub}"))
    assert not methods(h, "DeleteMessage"), "admin without delete right deleted a post"
    assert h.status_of(pub) == "published"
    assert answers(h)[-1].get("text") == texts.MOD_NO_DELETE_RIGHT_ALERT
    assert _open(h, pub) == [("open",)]


def test_admin_without_delete_right_cannot_delete_but_can_dismiss(mk):
    h = mk()
    check_no_delete_right(h)
    pub = h.rows("SELECT id FROM publications")[0][0]
    h.run(h.press(ADMIN, f"mo:x:{pub}"))
    assert _open(h, pub) == [("dismissed",)] or "open" not in str(_open(h, pub))
    assert h.status_of(pub) == "published"


def test_admin_with_delete_right_and_creator_can_delete(mk):
    for status in ("administrator", "creator"):
        h = mk()
        pub = _reported(h, status)
        h.run(h.press(ADMIN, f"mo:d:{pub}"))
        assert len(methods(h, "DeleteMessage")) == 1 and h.status_of(pub) == "deleted"


def test_non_admin_cannot_moderate_or_list(mk):
    h = mk()
    pub = _reported(h, "member")
    for act in ("d", "x"):
        h.run(h.press(ADMIN, f"mo:{act}:{pub}"))
        assert answers(h)[-1].get("text") == texts.NOT_ADMIN
    assert not methods(h, "DeleteMessage") and h.status_of(pub) == "published"
    before = len(h.dms(ADMIN))
    h.run(h.say(ADMIN, "/moderation"))
    assert [p["text"] for p in h.dms(ADMIN)[before:]] == [texts.NOT_ADMIN]


def test_moderation_works_for_nodel_admin_and_is_not_listed(mk):
    h = mk()
    pub = _reported(h, "admin_nodel")
    before = len(h.dms(ADMIN))
    h.run(h.say(ADMIN, "/moderation"))
    assert texts.MOD_LIST_HEADER in user_texts(h, ADMIN)[before:]
    assert "moderation" not in [c for c, _ in texts.COMMANDS]
    assert pub


def test_demoted_admin_old_button_is_refused(mk):
    h = mk()
    pub = _reported(h, "administrator")
    h.session.members[ADMIN] = "member"
    h.run(h.press(ADMIN, f"mo:d:{pub}"))
    assert not methods(h, "DeleteMessage")


def test_fault_at_every_call_of_moderation_delete(mk):
    probe = mk()
    pub = _reported(probe, "administrator")
    base = probe.session.n
    probe.run(probe.press(ADMIN, f"mo:d:{pub}"))
    total = probe.session.n - base
    assert total >= 2
    for i in range(total):
        for fname, fault in FAULTS.items():
            h = mk()
            pub = _reported(h, "administrator")
            h.session.fail_at(h.session.n + i, fault)
            exc = attempt(h, h.press(ADMIN, f"mo:d:{pub}"))
            ctx = f"mo:d call#{i} {fname}"
            if exc is not None:
                assert fname == "cancel", (ctx, exc)
            _no_secret(h)
            if h.status_of(pub) == "deleted":
                assert h.session.ok_count("DeleteMessage") == 1, ctx


def test_report_fault_at_every_call_still_records_and_confirms(mk):
    probe = mk()
    pub = probe.seed(uid=USER)
    probe.session.admins.append((ADMIN, False))
    base = probe.session.n
    probe.run(probe.press(OTHER, f"rp:{pub}"))
    total = probe.session.n - base
    for i in range(total):
        for fname, fault in FAULTS.items():
            h = mk()
            pub = h.seed(uid=USER)
            h.session.admins.append((ADMIN, False))
            h.session.fail_at(h.session.n + i, fault)
            exc = attempt(h, h.press(OTHER, f"rp:{pub}"))
            ctx = f"rp call#{i} {fname}"
            if exc is not None:
                assert fname == "cancel", (ctx, exc)
            # call#0 is the membership check: failing closed means no report at all
            assert len(_open(h, pub)) == (0 if i == 0 else 1), ctx
            _no_secret(h)
            if exc is None and 0 < i < total - 1:
                # R52 order: admin notification trouble must never cost the user the confirmation
                assert texts.REPORT_SUCCESS.format(number=pub) in user_texts(h, OTHER), ctx


# ---------------------------------------------------------------- mutation checks
def check_throttle(h):
    async def go():
        for _ in range(30):
            await h.say(USER, "/stats")

    h.run(go())
    assert len(h.dms()) == 20, f"throttle let {len(h.dms())} through"


def check_cancel_sending(h):
    async def go():
        ev, task = await block_publish(h)
        await h.say(USER, "/cancel")
        assert h.drafts_in(drafts.SENDING), "/cancel removed a SENDING draft"
        assert h.last_texts() == texts.ALREADY_PUBLISHING
        ev.set()
        await task

    h.run(go())


def check_mn_membership(h):
    async def go():
        await h.draft()
        h.session.members[USER] = "left"
        before = len(h.dms())
        await h.press(USER, "mn")
        assert h.dms()[before:] == [], "mn showed the menu to a non-member"

    h.run(go())


def check_private_scope(h):
    from bot.__main__ import register_commands

    h.run(register_commands(h.bot))
    sets = [p for n, p in h.session.calls if n == "SetMyCommands"]
    assert sets[0]["scope"]["type"] == "all_private_chats"


CHECKS = {
    "throttle": check_throttle,
    "cancel": check_cancel_sending,
    "mn": check_mn_membership,
    "scope": check_private_scope,
    "delete_right": check_no_delete_right,
}


@pytest.mark.parametrize("name", sorted(CHECKS))
def test_checks_pass_on_real_code(mk, name):
    CHECKS[name](mk())


def _mutated_build_dispatcher(old: str, new: str, mp):
    src = inspect.getsource(handlers)
    assert src.count(old) == 1, "mutation anchor moved"
    mod = types.ModuleType("bot.handlers_mut")
    mod.__package__ = "bot"
    mp.setitem(__import__("sys").modules, "bot.handlers_mut", mod)
    exec(compile(src.replace(old, new), "handlers_mut", "exec"), mod.__dict__)  # noqa: S102
    return mod.build_dispatcher


def test_mutation_throttle_removed_is_caught(mk, monkeypatch):
    monkeypatch.setattr(Throttle, "allow", lambda self, uid, now: True)
    with pytest.raises(AssertionError):
        check_throttle(mk())


def test_mutation_delete_right_ignored_is_caught(mk, monkeypatch):
    real = access.admin_rights

    async def lax(bot, chat, uid):
        admin, _ = await real(bot, chat, uid)
        return admin, True

    monkeypatch.setattr(access, "admin_rights", lax)
    with pytest.raises(AssertionError):
        check_no_delete_right(mk())


def test_mutation_cancel_sending_guard_removed_is_caught(mk, monkeypatch):
    anchor = "if draft is not None and draft.state == drafts.SENDING:\n            await say(bot, chat, texts.ALREADY_PUBLISHING)  # a send"  # noqa: E501
    fake = _mutated_build_dispatcher(
        anchor,
        anchor.replace("draft is not None and draft.state == drafts.SENDING", "False"),
        monkeypatch,  # noqa: E501
    )
    monkeypatch.setattr(cf, "build_dispatcher", fake)
    with pytest.raises(AssertionError):
        check_cancel_sending(mk())


def test_mutation_mn_membership_removed_is_caught(mk, monkeypatch):
    anchor = "if await cb_member(ctx, bot, cb) is None:\n            if not _busy(ctx, uid):"
    fake = _mutated_build_dispatcher(
        anchor, "if False:\n            if not _busy(ctx, uid):", monkeypatch
    )
    monkeypatch.setattr(cf, "build_dispatcher", fake)
    with pytest.raises(AssertionError):
        check_mn_membership(mk())


def test_mutation_private_scope_replaced_is_caught(mk, monkeypatch):
    import bot.__main__ as m

    monkeypatch.setattr(m, "BotCommandScopeAllPrivateChats", BotCommandScopeAllGroupChats)
    with pytest.raises(AssertionError):
        check_private_scope(mk())


def test_update_model_import_used():  # keeps the Update import honest for ruff
    assert Update
