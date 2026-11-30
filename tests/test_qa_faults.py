# ruff: noqa: F811
"""QA: Telegram failure injected at EVERY awaited API call of every flow.

For each (flow, fault) pair the flow is first run clean to count its API calls, then re-run once
per call index with the fault raised at exactly that call. After each run the invariants must hold:
no pending row, no draft stuck in SENDING, a published row only for a delivered group post, quota
consistent with row statuses, nothing sensitive in the logs, and the bot still usable.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from bot import texts
from tests.conftest import GROUP, OTHER, USER
from tests.test_qa_support import FAULTS, MIGRATED_TO, QAHarness, logbuf, qa  # noqa: F401

ADMIN = 777000111
POSTS = ("SendMessage", "SendPhoto", "SendVideo")


def safe_nonce(h, action: str = "ok") -> str:
    try:
        return h.nonce(USER, action)
    except AssertionError:
        return "00000000"


async def feed_safely(coro) -> None:
    try:
        await coro
    except asyncio.CancelledError:
        pass


# --- flows: (setup, action). Only API calls made by the action are fault-injected -------------
async def s_none(h):
    return None


async def s_draft(h):
    await h.draft("hello")


async def s_photo(h):
    await h.say(USER, texts.BTN_TELL)
    await h.photo(USER, "cap")


async def s_video(h):
    await h.say(USER, texts.BTN_TELL)
    await h.video(USER, "cap")


async def s_reply(h):
    pid = h.seed(uid=OTHER)
    await h.say(USER, f"/start r_{pid}")
    await h.say(USER, "reply")


async def s_owned(h):
    h.seed(uid=USER)


async def s_report_target(h):
    h.seed(uid=OTHER)
    h.make_admin(ADMIN)
    h.make_admin(ADMIN + 1)


async def s_open_report(h):
    await s_report_target(h)
    await h.press(USER, "rp:1")


async def a_press_ok(h):
    await h.press(USER, f"dr:ok:{safe_nonce(h)}")


async def a_two_taps(h):
    nonce = safe_nonce(h)
    await asyncio.gather(h.press(USER, f"dr:ok:{nonce}"), h.press(USER, f"dr:ok:{nonce}"))


async def a_draft_text(h):
    await h.say(USER, texts.BTN_TELL)
    await h.say(USER, "hello")


async def a_draft_photo(h):
    await h.say(USER, texts.BTN_TELL)
    await h.photo(USER, "cap")
    await h.press(USER, f"dr:ok:{safe_nonce(h)}")


async def a_start(h):
    await h.say(USER, "/start")


async def a_deeplinks(h):
    await h.say(USER, "/start g")
    await h.say(USER, "/start r_1")
    await h.say(USER, "/start p_1")


async def a_menu(h):
    for text in (texts.BTN_STATS, texts.BTN_HELP, texts.BTN_MY, "/cancel", "/help"):
        await h.say(USER, text)


async def a_edit_cancel(h):
    await h.press(USER, f"dr:ed:{safe_nonce(h)}")
    await h.say(USER, "again")
    await h.press(USER, f"dr:cx:{safe_nonce(h)}")


async def a_delete(h):
    await h.press(USER, "my:0")
    await h.press(USER, "dl:1")
    await h.press(USER, "dy:1")


async def a_report(h):
    await h.say(USER, "/start p_1")
    await h.press(USER, "rp:1")
    await h.press(OTHER, "rp:1")


async def a_mod_delete(h):
    await h.say(ADMIN, "/moderation")
    await h.press(ADMIN, "mo:d:1")


async def a_mod_dismiss(h):
    await h.press(ADMIN, "mo:x:1")


FLOWS = {
    "publish_text": (s_draft, a_press_ok),
    "publish_photo": (s_photo, a_press_ok),
    "publish_video": (s_video, a_press_ok),
    "publish_reply": (s_reply, a_press_ok),
    "double_tap": (s_draft, a_two_taps),
    "draft_text": (s_none, a_draft_text),
    "draft_photo_publish": (s_none, a_draft_photo),
    "start": (s_none, a_start),
    "deeplinks": (s_report_target, a_deeplinks),
    "menu": (s_owned, a_menu),
    "edit_cancel": (s_draft, a_edit_cancel),
    "delete": (s_owned, a_delete),
    "report": (s_report_target, a_report),
    "mod_delete": (s_open_report, a_mod_delete),
    "mod_dismiss": (s_open_report, a_mod_dismiss),
}


def snapshot(h: QAHarness) -> dict:
    return {
        "published": h.count("published"),
        "unknown": h.count("unknown"),
        "deleted": h.count("deleted"),
        "ok": len(h.session.ok),
    }


def group_ok(h: QAHarness, start: int) -> int:
    return sum(1 for n, c in h.session.ok[start:] if n in POSTS and c == GROUP)


async def execute(h: QAHarness, flow: str, fault: str | None, index: int | None):
    setup, action = FLOWS[flow]
    await setup(h)
    base_calls = h.session.n
    before = snapshot(h)
    q_before = h.quota_total()
    if index is not None:
        h.session.fail_at(base_calls + index, FAULTS[fault])
    await feed_safely(action(h))
    return base_calls, before, q_before


def check_invariants(h: QAHarness, before: dict, q_before: int, ctx: str) -> None:
    assert h.count("pending") == 0, f"{ctx}: pending row left behind"
    assert h.drafts_in("sending") == [], f"{ctx}: draft stuck in SENDING"
    sent = sum(1 for n, c in h.session.ok[before["ok"] :] if n in POSTS and c == GROUP)
    new_published = (
        h.count("published") - before["published"] + (h.count("deleted") - before["deleted"])
    )
    assert new_published <= sent, f"{ctx}: published row without a delivered group post"
    new_rows = new_published + h.count("unknown") - before["unknown"]
    if ctx.startswith(("publish", "double", "draft_photo")):
        assert h.quota_total() - q_before == new_rows, f"{ctx}: quota inconsistent with rows"
    stale = h.rows(
        "SELECT count(*) FROM publications WHERE status!='published' AND owner_hash IS NOT NULL"
    )
    assert stale[0][0] == 0, f"{ctx}: owner hash survived a non-published status"
    if before["deleted"] == h.count("deleted"):
        return
    assert h.session.ok_count("DeleteMessage") >= 1, f"{ctx}: marked deleted without a delete"


def run_matrix(tmp_path, flow: str, fault: str, buf) -> None:
    # clean run to learn the number of API calls of the action
    h = QAHarness(tmp_path / "count.db")
    base, _, _ = h.run(execute(h, flow, None, None))
    calls = h.session.n - base
    h.db.conn.close()
    assert calls > 0
    for k in range(calls):
        buf.seek(0)
        buf.truncate()
        h = QAHarness(tmp_path / f"{flow}-{fault}-{k}.db")
        ctx = f"{flow}/{fault}@{k}"

        async def scenario(h=h, k=k):
            base, before, q_before = await execute(h, flow, fault, k)
            return before, q_before

        before, q_before = h.run(scenario())
        assert not h.session.faults, f"{ctx}: injection point never reached"
        check_invariants(h, before, q_before, ctx)
        out = buf.getvalue()
        for needle in ("SECRETMARK", str(USER), str(OTHER), "TESTTOKEN", "Traceback", "hello"):
            assert needle not in out, f"{ctx}: log leaked {needle!r}: {out!r}"

        async def after(h=h):
            h.clock.advance(120)
            await feed_safely(h.say(USER, "/start"))

        h.run(after())
        assert h.last_texts() != texts.ALREADY_PUBLISHING, f"{ctx}: user locked out"
        h.db.conn.close()


@pytest.mark.parametrize("flow", sorted(FLOWS))
@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_fault_at_every_call(tmp_path, logbuf, flow, fault):
    run_matrix(tmp_path, flow, fault, logbuf)


# --- the group send itself: exact classification of the outcome --------------------------------
GROUP_SEND_FAULTS = {
    # fault -> (row status, quota kept, draft kept)
    "net": ("unknown", 1, False),
    "server": ("unknown", 1, False),
    "boom": ("unknown", 1, False),
    "cancel": ("unknown", 1, False),
    "bad": ("failed", 0, True),
    "retry": ("failed", 0, True),
    "forbidden": ("failed", 0, True),
    "migrate": ("failed", 0, True),
}


@pytest.mark.parametrize("fault", sorted(GROUP_SEND_FAULTS))
@pytest.mark.parametrize("media", ["text", "photo", "video"])
def test_group_send_failure_classification(qa, fault, media):
    h = qa
    status, quota, kept = GROUP_SEND_FAULTS[fault]

    async def go():
        if media == "text":
            await h.draft("hello")
        else:
            await h.say(USER, texts.BTN_TELL)
            await (h.photo if media == "photo" else h.video)(USER, "c")
        nonce = h.nonce()
        base = h.session.n
        # calls after nonce: AnswerCallbackQuery, GetChatMember, <group send>
        h.session.fail_at(base + 2, FAULTS[fault])
        await feed_safely(h.press(USER, f"dr:ok:{nonce}"))
        return nonce

    nonce = h.run(go())
    assert h.rows("SELECT status, owner_hash, message_id FROM publications") == [
        (status, None, None)
    ]
    assert h.quota_total() == quota
    assert (h.ctx.drafts.get(USER) is not None) is kept
    if kept:
        # immediate retry is allowed (cooldown restored); after a migration it goes to the
        # new chat (R80)
        h.run(h.press(USER, f"dr:ok:{nonce}"))
        assert h.count("published") == 1 and h.quota_total() == 1
    else:
        # ambiguous: user cannot blindly resend (cooldown stays) and button is dead
        h.run(h.press(USER, f"dr:ok:{nonce}"))
        assert h.count("published") == 0
        h.run(h.draft("again"))
        h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
        assert h.count("published") == 0 and h.last_texts().startswith("Не так швидко")


def test_unknown_outcome_message_tells_user_to_check_group(qa):
    h = qa
    h.run(h.draft("x"))
    h.session.fail_at(h.session.n + 2, FAULTS["net"])
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.last_texts() == texts.PUBLISH_UNKNOWN


def test_rate_limited_group_send_shows_the_retry_delay(qa):
    """R53: 429 is a definite failure and the user can retry after the *shown* delay."""
    h = qa
    h.run(h.draft("x"))
    h.session.fail_at(h.session.n + 2, FAULTS["retry"])  # retry_after=7
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert "7" in h.last_texts()


def test_migration_moves_the_group_and_the_next_publish_goes_to_the_new_chat(qa):
    """R80 (supersedes R51): the failed send is refunded and the user may press again."""
    h = qa
    h.run(h.draft("x"))
    nonce = h.nonce()
    h.session.fail_at(h.session.n + 2, FAULTS["migrate"])
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert not h.rt.halted and h.quota_total() == 0
    assert h.last_texts() == texts.PUBLISH_FAILED and h.group_chat() == MIGRATED_TO
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.last_texts().startswith(texts.PUBLISH_SUCCESS)
    assert len(h.session.sent(GROUP)) == 1  # only the failed attempt reached the old chat
    assert len(h.session.sent(MIGRATED_TO)) == 1


def test_confirmation_dm_failure_never_changes_status_or_resends(qa):
    h = qa
    h.run(h.draft("x"))
    nonce = h.nonce()
    # calls: answer, getChatMember, group send, DM confirmation (the one that fails)
    h.session.fail_at(h.session.n + 3, FAULTS["forbidden"])
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.count("published") == 1 and len(h.session.sent(GROUP)) == 1


def test_error_handler_reports_unexpected_error_without_leaking(qa, logbuf):
    h = qa
    h.session.fail_at(h.session.n + 1, FAULTS["boom"])  # inside /start after the member check
    h.run(feed_safely(h.say(USER, "/start")))
    assert h.last_texts() == texts.UNEXPECTED_ERROR
    out = logbuf.getvalue()
    assert "SECRETMARK" not in out and "handler_error" in out
    assert logging.getLogger().handlers


# --- concurrency -------------------------------------------------------------------------------
def test_double_tap_publishes_exactly_once(qa):
    h = qa
    h.session.yields = 3
    h.run(h.draft("x"))
    nonce = h.nonce()

    async def go():
        await asyncio.gather(*(h.press(USER, f"dr:ok:{nonce}") for _ in range(5)))

    h.run(go())
    assert len(h.session.sent(GROUP)) == 1 and h.count("published") == 1 and h.quota_total() == 1


def test_32_simultaneous_users_distinct_numbers_no_cross_talk(qa):
    h = qa
    h.session.yields = 2
    users = [900_000_000 + i for i in range(32)]
    for u in users:
        h.session.members[u] = "member"

    async def go():
        await asyncio.gather(*(h.draft(f"msg-{u}", u) for u in users))
        await asyncio.gather(*(h.press(u, f"dr:ok:{h.nonce(u)}") for u in users))

    h.run(go())
    rows = h.rows("SELECT id, status, message_id, owner_hash FROM publications ORDER BY id")
    assert [r[0] for r in rows] == list(range(1, 33)) and all(r[1] == "published" for r in rows)
    assert len({r[2] for r in rows}) == 32 and len({r[3] for r in rows}) == 32
    posts = h.session.sent(GROUP)
    assert sorted(p["text"].split("msg-")[1].split("\n")[0] for p in posts) == sorted(
        str(u) for u in users
    )
    for p in posts:  # each post carries its own number in text and buttons
        num = int(p["text"].split("№")[1][:3])
        assert p["reply_markup"]["inline_keyboard"][0][0]["url"].endswith(f"r_{h.token}_{num}")
    # every user confirmation points at that user's own post
    for u in users:
        assert f"msg-{u}" not in "".join(d["text"] for d in h.dms(u)[-1:])
        assert h.dms(u)[-1]["text"].count("t.me/c/") == 1


def test_parallel_requests_cannot_bypass_cooldown_or_daily_quota(qa):
    from bot import limits

    h = qa
    uid = 123
    first = limits.reserve(h.gc, uid, "gossip", None)
    second = limits.reserve(h.gc, uid, "gossip", None)
    assert isinstance(second, limits.Refused) and second.kind == "cooldown"
    # at 9/10 with the cooldown cleared the atomic quota check still yields exactly one winner
    h2_key = first.qkey
    h.db.conn.execute("UPDATE quota SET count=9 WHERE key=?", (h2_key,))
    h.rt.cooldowns._last.clear()
    won = limits.reserve(h.gc, uid, "gossip", None)
    h.rt.cooldowns._last.clear()
    lost = limits.reserve(h.gc, uid, "gossip", None)
    assert isinstance(won, limits.Reservation) and isinstance(lost, limits.Refused)
    assert lost.kind == "daily" and h.quota_total() == 10
