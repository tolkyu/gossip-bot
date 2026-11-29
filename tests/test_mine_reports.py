"""My list, deletion, reports, moderation, stats and deep-link validation."""

import asyncio
import json
import re
from datetime import UTC, datetime

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
)
from aiogram.methods import DeleteMessage, SendMessage

from bot import access, limits, texts
from tests.conftest import GROUP, OTHER, USER

M = SendMessage(chat_id=1, text="x")
D = DeleteMessage(chat_id=1, message_id=1)
ADMIN, ADMIN2 = 777000001, 777000002


def alerts(h):
    return [p["text"] for p in h.session.sent(method="AnswerCallbackQuery") if p.get("text")]


def deletions(h):
    return h.session.sent(method="DeleteMessage")


def callbacks(payload):
    return [
        b["callback_data"]
        for row in (payload.get("reply_markup") or {}).get("inline_keyboard", [])
        for b in row
        if "callback_data" in b
    ]


# --- My list ------------------------------------------------------------------------


def test_my_list_pages_and_ownership(h):
    mine = [h.seed(USER) for _ in range(12)]
    h.seed(OTHER)
    h.seed(USER, status="deleted")
    h.seed(USER, status="unknown")

    async def go():
        await h.say(USER, texts.BTN_MY)
        first = h.dms()[-1]
        assert callbacks(first)[:10] == [f"dl:{i}" for i in reversed(mine[2:])]
        assert "my:1" in callbacks(first)
        assert texts.MY_PAGE.format(page=1, pages=2) in first["text"]
        await h.press(USER, "my:1")
        second = h.session.sent(USER, method="EditMessageText")[-1]
        assert callbacks(second)[:2] == [f"dl:{mine[1]}", f"dl:{mine[0]}"]
        assert "my:0" in callbacks(second) and "my:2" not in callbacks(second)
        await h.press(USER, "my:99")  # clamped, no crash
        await h.say(OTHER, texts.BTN_MY)

    h.run(go())
    assert "https://t.me/c/1234567890/" in h.dms()[0]["text"]
    assert h.dms(OTHER)[-1]["text"].count("№") == 1


def test_my_empty_and_non_member(h):
    h.run(h.say(USER, texts.BTN_MY))
    assert h.last_texts() == texts.MY_EMPTY
    h.session.members.pop(USER)
    h.run(h.press(USER, "my:0"))
    assert alerts(h)[-1] == texts.NOT_MEMBER


def test_delete_own_success_and_reports_closed(h):
    pub = h.seed(USER)
    with h.db.tx() as conn:
        conn.execute("INSERT INTO reports VALUES (?, ?, 'open')", (pub, "b" * 64))

    async def go():
        await h.press(USER, f"dl:{pub}")
        assert h.last_texts() == texts.DELETE_CONFIRM.format(number=pub)
        await h.press(USER, f"dy:{pub}")

    h.run(go())
    assert deletions(h) == [{"chat_id": GROUP, "message_id": 5000 + pub}]
    assert h.rows("SELECT status, owner_hash FROM publications WHERE id=?", pub) == [
        ("deleted", None)
    ]
    assert h.rows("SELECT count(*) FROM reports") == [(0,)]
    assert h.last_texts() == texts.DELETE_SUCCESS.format(number=pub)


def test_forged_delete_callbacks_of_other_user(h):
    pub = h.seed(USER)

    async def go():
        await h.press(OTHER, f"dl:{pub}")
        await h.press(OTHER, f"dy:{pub}")
        await h.press(OTHER, "dy:424242")  # nonexistent: identical answer
        await h.press(OTHER, "dy:abc")

    h.run(go())
    assert alerts(h) == [texts.DELETE_NOT_FOUND_ALERT] * 3 + [texts.STALE_BUTTON_ALERT]
    assert not deletions(h) and h.status_of(pub) == "published"


@pytest.mark.parametrize(
    ("exc", "text", "status"),
    [
        (None, texts.DELETE_SUCCESS, "deleted"),
        (
            TelegramBadRequest(D, "Bad Request: message to delete not found"),
            texts.DELETE_SUCCESS,
            "deleted",
        ),
        (
            TelegramBadRequest(D, "Bad Request: message can't be deleted"),
            texts.DELETE_FAILED,
            "published",
        ),
        (TelegramForbiddenError(D, "forbidden"), texts.DELETE_FAILED, "published"),
        (TelegramNetworkError(D, "timeout"), texts.DELETE_UNCLEAR, "published"),
        (RuntimeError("weird"), texts.DELETE_UNCLEAR, "published"),
    ],
)
def test_delete_outcomes_never_retried(h, exc, text, status):
    pub = h.seed(USER)
    if exc is not None:
        h.session.script("DeleteMessage", exc)
    h.run(h.press(USER, f"dy:{pub}"))
    assert len(deletions(h)) == 1
    assert h.last_texts() == text.format(number=pub) and h.status_of(pub) == status


def test_delete_membership_lost_or_unreachable(h):
    pub = h.seed(USER)

    async def go():
        h.session.script("GetChatMember", TelegramNetworkError(M, "down"))
        await h.press(USER, f"dy:{pub}")
        h.session.members.pop(USER)
        await h.press(USER, f"dy:{pub}")

    h.run(go())
    assert alerts(h) == [texts.MEMBERSHIP_UNAVAILABLE, texts.NOT_MEMBER]
    assert not deletions(h) and h.status_of(pub) == "published"


def test_delete_ownership_rechecked_after_row_changes(h):
    pub = h.seed(USER)

    async def go():
        await h.press(USER, f"dl:{pub}")
        h.db.mark_deleted(pub, ("published",))  # e.g. an admin removed it meanwhile
        await h.press(USER, f"dy:{pub}")

    h.run(go())
    assert not deletions(h) and alerts(h) == [texts.DELETE_NOT_FOUND_ALERT]


def test_delete_race_with_concurrent_admin_delete_is_clean(h):
    pub = h.seed(USER)
    h.make_admin(ADMIN)
    with h.db.tx() as conn:
        conn.execute("INSERT INTO reports VALUES (?, ?, 'open')", (pub, "c" * 64))

    async def go():
        gate = asyncio.Event()
        h.session.script("DeleteMessage", gate)
        t = asyncio.create_task(h.press(USER, f"dy:{pub}"))
        for _ in range(500):
            if deletions(h):
                break
            await asyncio.sleep(0.01)
        await h.press(ADMIN, f"mo:d:{pub}")
        gate.set()
        await t

    h.run(go())
    assert h.status_of(pub) == "deleted"
    assert h.rows("SELECT owner_hash FROM publications WHERE id=?", pub) == [(None,)]


def test_restart_then_delete_own(h):
    async def go():
        await h.publish("persist")

    h.run(go())
    h.restart()

    async def after():
        await h.say(USER, texts.BTN_MY)
        assert callbacks(h.dms()[-1])[0] == "dl:1"
        await h.press(USER, "dy:1")

    h.run(after())
    assert h.status_of(1) == "deleted" and len(deletions(h)) == 1


# --- Reports and moderation ---------------------------------------------------------


def hashes_and_ids(h):
    found = {str(USER), str(OTHER)}
    for (value,) in h.rows("SELECT owner_hash FROM publications WHERE owner_hash IS NOT NULL"):
        found.add(value)
    for (value,) in h.rows("SELECT reporter_hash FROM reports"):
        found.add(value)
    return found


def test_report_flow_notifies_admins_once_without_identity(h):
    pub = h.seed(USER)
    h.make_admin(ADMIN)
    h.make_admin(ADMIN2)
    h.session.admins.append((888, True))  # a bot admin is skipped

    async def go():
        await h.say(OTHER, f"/start p_{pub}")
        assert h.last_texts(OTHER) == texts.REPORT_CONFIRM.format(number=pub)
        assert callbacks(h.dms(OTHER)[-1]) == [f"rp:{pub}", f"rn:{pub}", "mn"]
        await h.press(OTHER, f"rp:{pub}")
        assert h.last_texts(OTHER) == texts.REPORT_SUCCESS.format(number=pub)
        await h.press(USER, f"rp:{pub}")  # second report: counted, no new notification
        await h.press(OTHER, f"rp:{pub}")  # duplicate

    h.run(go())
    assert alerts(h) == [texts.REPORT_ALREADY_ALERT]
    assert h.rows("SELECT count(*) FROM reports WHERE status='open'") == [(2,)]
    for admin in (ADMIN, ADMIN2):
        (dm,) = h.dms(admin)
        assert callbacks(dm) == [f"mo:d:{pub}", f"mo:x:{pub}", "mn"]
        assert f"https://t.me/c/1234567890/{5000 + pub}" in dm["text"]
        blob = json.dumps(dm, ensure_ascii=False)
        assert not re.search(r"[0-9a-f]{64}", blob)
        for needle in (str(USER), str(OTHER)):
            assert needle not in blob
    assert not h.dms(888)


def test_report_on_unknown_row_has_no_link_and_only_dismiss(h):
    pub = h.seed(USER, status="unknown")
    h.make_admin(ADMIN)

    async def go():
        await h.say(OTHER, f"/start p_{pub}")
        await h.press(OTHER, f"rp:{pub}")
        await h.press(ADMIN, f"mo:d:{pub}")  # forged delete on unknown must fail
        await h.press(ADMIN, f"mo:x:{pub}")

    h.run(go())
    (dm,) = [p for p in h.dms(ADMIN) if "reply_markup" in p][:1]
    assert callbacks(dm) == [f"mo:x:{pub}", "mn"] and "t.me" not in dm["text"]
    assert alerts(h) == [texts.MOD_FAILED_ALERT]
    assert not deletions(h)
    assert h.rows("SELECT status FROM reports") == [("dismissed",)]


@pytest.mark.parametrize("status", ["failed", "deleted", "pending"])
def test_report_unavailable_for_non_reportable_rows(h, status):
    pub = h.seed(USER, status=status)
    other_chat = h.seed(USER, chat=-1009999999999)

    async def go():
        for target in (pub, other_chat, 31337):
            await h.say(OTHER, f"/start p_{target}")
            await h.press(OTHER, f"rp:{target}")  # forged confirm

    h.run(go())
    sent = [p["text"] for p in h.dms(OTHER) if "text" in p]
    assert sent.count(texts.LINK_UNAVAILABLE) == 3 and sent.count(texts.REPORT_UNAVAILABLE) == 3
    assert h.rows("SELECT count(*) FROM reports") == [(0,)]


def test_report_daily_limit_per_user(h):
    pubs = [h.seed(USER) for _ in range(11)]

    async def go():
        for pub in pubs:
            await h.press(OTHER, f"rp:{pub}")
        assert h.rows("SELECT count(*) FROM reports") == [(10,)]
        h.clock.advance(86_400)  # next Kyiv day: the refused report may go through
        await h.press(OTHER, f"rp:{pubs[-1]}")

    h.run(go())
    sent = [p["text"] for p in h.dms(OTHER)]
    assert sent.count(texts.REPORT_LIMIT.format(limit=10)) == 1
    assert h.rows("SELECT count(*) FROM reports") == [(11,)]
    assert sent[-1] == texts.REPORT_SUCCESS.format(number=pubs[-1])


def test_dismissed_reporter_cannot_rereport(h):
    pub = h.seed(USER)
    h.make_admin(ADMIN)

    async def go():
        await h.press(OTHER, f"rp:{pub}")
        await h.press(ADMIN, f"mo:x:{pub}")
        await h.press(OTHER, f"rp:{pub}")
        await h.press(ADMIN, f"mo:x:{pub}")  # nothing open any more

    h.run(go())
    assert alerts(h) == [texts.REPORT_ALREADY_ALERT, texts.MOD_DONE]
    assert h.rows("SELECT status FROM reports") == [("dismissed",)]


def test_admin_unreachable_does_not_block_report_or_other_admins(h):
    pub = h.seed(USER)
    h.make_admin(ADMIN)
    h.make_admin(ADMIN2)

    async def go():
        h.session.script("SendMessage", TelegramForbiddenError(M, "blocked"), ADMIN)
        await h.press(OTHER, f"rp:{pub}")

    h.run(go())
    assert h.last_texts(OTHER) == texts.REPORT_SUCCESS.format(number=pub)
    assert h.dms(ADMIN2) and h.rows("SELECT count(*) FROM reports") == [(1,)]
    h2 = h  # admin list failure is swallowed too
    h2.session.script("GetChatAdministrators", TelegramNetworkError(M, "x"))
    other = h.seed(USER)
    h.run(h.press(OTHER, f"rp:{other}"))
    assert h.last_texts(OTHER) == texts.REPORT_SUCCESS.format(number=other)


def test_moderation_authz_and_actions(h):
    pub = h.seed(USER)
    h.make_admin(ADMIN)
    with h.db.tx() as conn:
        conn.execute("INSERT INTO reports VALUES (?, ?, 'open')", (pub, "d" * 64))
        conn.execute("INSERT INTO reports VALUES (?, ?, 'open')", (pub, "e" * 64))

    async def go():
        await h.say(OTHER, "/moderation")
        await h.press(OTHER, f"mo:d:{pub}")
        await h.press(OTHER, f"mo:x:{pub}")
        h.session.members[ADMIN] = "member"  # demoted
        await h.press(ADMIN, f"mo:d:{pub}")
        await h.say(ADMIN, "/moderation")
        h.session.members[ADMIN] = "administrator"
        h.session.script("GetChatMember", TelegramNetworkError(M, "x"))
        await h.press(ADMIN, f"mo:d:{pub}")
        await h.say(ADMIN, "/moderation")
        listing = h.dms(ADMIN)[-1]
        assert texts.MOD_COUNT.format(count=2) in listing["text"]
        assert callbacks(listing) == [f"mo:d:{pub}", f"mo:x:{pub}", "mn"]
        await h.press(ADMIN, f"mo:d:{pub}")

    h.run(go())
    assert alerts(h) == [
        texts.NOT_ADMIN,
        texts.NOT_ADMIN,
        texts.NOT_ADMIN,
        texts.MEMBERSHIP_UNAVAILABLE,
    ]
    assert h.dms(OTHER)[0]["text"] == texts.NOT_ADMIN
    assert deletions(h) == [{"chat_id": GROUP, "message_id": 5000 + pub}]
    assert h.status_of(pub) == "deleted" and h.rows("SELECT count(*) FROM reports") == [(0,)]
    assert h.last_texts(ADMIN) == texts.MOD_DELETED.format(number=pub)
    h.run(h.say(ADMIN, "/moderation"))
    assert h.last_texts(ADMIN) == texts.MOD_EMPTY


@pytest.mark.parametrize(
    ("exc", "ok"),
    [
        (TelegramBadRequest(D, "Bad Request: message to delete not found"), True),
        (TelegramBadRequest(D, "Bad Request: message can't be deleted"), False),
        (TelegramNetworkError(D, "timeout"), False),
    ],
)
def test_admin_and_user_delete_behave_identically(h, exc, ok):
    mine, theirs = h.seed(USER), h.seed(USER)
    h.make_admin(ADMIN)
    for pub in (mine, theirs):
        with h.db.tx() as conn:
            conn.execute("INSERT INTO reports VALUES (?, ?, 'open')", (pub, "f" * 64))

    async def go():
        h.session.script("DeleteMessage", exc)
        await h.press(USER, f"dy:{mine}")
        h.session.script("DeleteMessage", exc)
        await h.press(ADMIN, f"mo:d:{theirs}")

    h.run(go())
    user_call, admin_call = deletions(h)
    assert user_call["chat_id"] == admin_call["chat_id"] == GROUP
    assert set(user_call) == set(admin_call) == {"chat_id", "message_id"}
    want = "deleted" if ok else "published"
    assert h.status_of(mine) == h.status_of(theirs) == want
    assert (h.rows("SELECT count(*) FROM reports")[0][0] == 0) == ok


# --- Stats --------------------------------------------------------------------------


def test_stats_boundaries_use_kyiv_day_and_monday_week(h):
    # WALL0 is 2023-11-14 22:13 UTC = 2023-11-15 00:13 Kyiv (Wednesday); week starts 11-13
    for day in ("2023-11-15", "2023-11-14", "2023-11-13", "2023-11-12", "2023-11-06"):
        h.seed(USER, day=day)
    h.seed(USER, kind="reply", parent=1, day="2023-11-15")
    h.seed(USER, kind="reply", parent=1, day="2023-11-01")
    for status in ("deleted", "unknown", "failed", "pending"):
        h.seed(USER, status=status, day="2023-11-15")
    h.seed(USER, chat=-1009999999999, day="2023-11-15")
    h.run(h.say(USER, texts.BTN_STATS))
    assert h.last_texts() == texts.STATS.format(
        gossip_today=1, gossip_week=3, gossip_total=5, replies_total=2
    )


def test_stats_on_sunday_and_monday(h):
    for day in ("2023-11-20", "2023-11-19", "2023-11-14"):
        h.seed(USER, day=day)
    sunday = int(datetime(2023, 11, 19, 12, tzinfo=UTC).timestamp())
    h.clock.wall = sunday
    h.run(h.say(USER, texts.BTN_STATS))
    # Sunday 11-19: week began Monday 11-13; the row dated 11-20 is in the future
    assert h.last_texts() == texts.STATS.format(
        gossip_today=1, gossip_week=2, gossip_total=3, replies_total=0
    )
    h.clock.wall = int(datetime(2023, 11, 20, 12, tzinfo=UTC).timestamp())
    h.run(h.say(USER, texts.BTN_STATS))
    assert h.last_texts() == texts.STATS.format(
        gossip_today=1, gossip_week=1, gossip_total=3, replies_total=0
    )


def test_stats_requires_membership_and_discards_draft(h):
    async def go():
        await h.draft()
        await h.say(USER, texts.BTN_STATS)

    h.run(go())
    assert texts.DRAFT_DISCARDED in [p["text"] for p in h.dms()]
    h.session.members.pop(USER)
    h.run(h.say(USER, texts.BTN_STATS))
    assert h.last_texts() == texts.NOT_MEMBER


# --- Deep links ---------------------------------------------------------------------

FUZZ = [
    "r_",
    "r_-1",
    "r_٣",  # Arabic-Indic digit three: \d would match it
    "r_１２",  # fullwidth digits
    "p_٣",
    "r_1 2",
    "r_1;DROP",
    "r_" + "9" * 13,
    "p_" + "9" * 40,
    "R_1",
    "g_",
    "gg",
    "x",
    "r__1",
    "r_0x10",
    "r_1e3",
]


def test_parse_start_strict():
    for bad in FUZZ + ["g\n", "r_1\n", "", None]:
        assert access.parse_start(bad) is None, bad
    for good in ("g", "r_1", "p_999999999999", "r_000"):
        assert access.parse_start(good) == good


def test_fuzzed_deep_links_are_invalid_and_harmless(h):
    async def go():
        for payload in FUZZ:
            await h.say(USER, f"/start {payload}")

    h.run(go())
    sent = [p["text"] for p in h.dms() if "text" in p]
    assert len(sent) == len(FUZZ) and set(sent) == {texts.DEEPLINK_INVALID}
    assert h.ctx.drafts.get(USER) is None and not h.rows()


def test_unavailable_targets_are_indistinguishable(h):
    ids = {
        "missing": 31337,
        "huge": 999999999999,
        "failed": h.seed(USER, status="failed"),
        "deleted": h.seed(USER, status="deleted"),
        "pending": h.seed(USER, status="pending"),
        "other_chat": h.seed(USER, chat=-1009999999999),
    }

    async def go():
        for pub in ids.values():
            await h.say(OTHER, f"/start r_{pub}")
            await h.say(OTHER, f"/start p_{pub}")

    h.run(go())
    sent = [p["text"] for p in h.dms(OTHER) if "text" in p]
    assert len(sent) == 12 and set(sent) == {texts.LINK_UNAVAILABLE}
    assert h.ctx.drafts.get(OTHER) is None


def test_group_limits_module_constants():
    assert limits.REPORT_DAILY_LIMIT == 10
