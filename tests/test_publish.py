"""Publication, limits, failures, cancellation, restart and privacy."""

import asyncio
import io
import json
import logging
import os

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendMessage

from bot import limits, logs, publish, texts
from bot.drafts import SENDING, Draft
from tests.conftest import GROUP, OTHER, USER, Harness

M = SendMessage(chat_id=1, text="x")


def gated(h):
    gate = asyncio.Event()
    h.session.script("SendMessage", gate, chat_id=GROUP)
    return gate


async def sending(h):
    """Spin until the group send has started."""
    for _ in range(500):  # aiogram runs sync filters in threads: poll in real time
        if h.group_posts():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("send never started")


def alerts(h):
    return [p["text"] for p in h.session.sent(method="AnswerCallbackQuery") if p.get("text")]


def st(h):
    return [r[0] for r in h.rows("SELECT status FROM publications ORDER BY id")]


def test_publish_text_happy_path(h):
    h.run(h.publish("Секрет дня"))
    (post,) = h.group_posts()
    assert post["text"].startswith("💋 Плітка №001\n") and "Секрет дня" in post["text"]
    assert "XOXO, Пліткарка 💋" in post["text"]
    assert "parse_mode" not in post and "entities" not in post
    assert post["link_preview_options"] == {"is_disabled": True}
    urls = [b["url"] for row in post["reply_markup"]["inline_keyboard"] for b in row]
    assert urls == [
        "https://t.me/gossip_test_bot?start=r_1",
        "https://t.me/gossip_test_bot?start=g",
        "https://t.me/gossip_test_bot?start=p_1",
    ]
    ((status, message_id, owner),) = h.rows(
        "SELECT status, message_id, owner_hash FROM publications"
    )
    assert status == "published" and message_id and len(owner) == 64
    assert "https://t.me/c/1234567890/" in h.last_texts()
    assert texts.PUBLISH_SUCCESS in h.last_texts()
    assert h.ctx.drafts.get(USER) is None
    assert "reply_parameters" not in post


def test_numbers_are_shared_and_distinct_per_user(h):
    async def go():
        await h.publish("a", USER)
        await h.publish("b", OTHER)

    h.run(go())
    assert [r[0] for r in h.rows()] == [1, 2]
    owners = [r[0] for r in h.rows("SELECT owner_hash FROM publications")]
    assert len(set(owners)) == 2
    assert "№001" in h.group_posts()[0]["text"] and "№002" in h.group_posts()[1]["text"]


def test_owner_hash_is_per_publication(h):
    async def go():
        await h.publish("a")
        h.clock.advance(61)
        await h.publish("b")

    h.run(go())
    a, b = (r[0] for r in h.rows("SELECT owner_hash FROM publications ORDER BY id"))
    s = h.settings
    assert a == limits.owner_key(s.secret, GROUP, 1, USER)
    assert b == limits.owner_key(s.secret, GROUP, 2, USER) and a != b


def test_html_and_entities_are_plain_text(h):
    text = "<b>bold</b> *star* [x](http://evil.test) @someone https://example.com"
    ents = [
        {"type": "bold", "offset": 0, "length": 3},
        {"type": "text_link", "offset": 20, "length": 3, "url": "http://evil.test"},
        {
            "type": "text_mention",
            "offset": 4,
            "length": 2,
            "user": {"id": 7, "is_bot": False, "first_name": "Q"},
        },
    ]

    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.say(USER, text, entities=ents)
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    (post,) = h.group_posts()
    assert text in post["text"]
    assert "entities" not in post and "parse_mode" not in post
    assert "http://evil.test" in post["text"] and "reply_markup" in post


def test_membership_lost_before_publish(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.session.members.pop(USER)
        await h.press(USER, f"dr:ok:{nonce}")
        h.session.members[USER] = "member"
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert not h.group_posts() and not h.rows()
    assert h.dms()[-1]["text"] == texts.NOT_MEMBER
    assert alerts(h) == [texts.DRAFT_EXPIRED_ALERT]


def test_membership_failure_at_confirm_keeps_draft_and_quota(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.session.script("GetChatMember", TelegramNetworkError(M, "down"))
        await h.press(USER, f"dr:ok:{nonce}")
        assert h.last_texts() == texts.MEMBERSHIP_UNAVAILABLE
        assert not h.rows() and h.ctx.drafts.get(USER).state == "preview"
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert len(h.group_posts()) == 1


def test_double_confirm_concurrently_publishes_once(h):
    async def go():
        await h.draft()
        gate = gated(h)
        nonce = h.nonce()
        t1 = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        await sending(h)
        await asyncio.gather(h.press(USER, f"dr:ok:{nonce}"), h.press(USER, f"dr:ok:{nonce}"))
        gate.set()
        await t1

    h.run(go())
    assert len(h.group_posts()) == 1 and len(h.rows()) == 1
    assert alerts(h) == [texts.ALREADY_PUBLISHING_ALERT] * 2


def test_two_simultaneous_first_taps_publish_once(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        await asyncio.gather(*(h.press(USER, f"dr:ok:{nonce}") for _ in range(3)))

    h.run(go())
    assert len(h.group_posts()) == 1 and len(h.rows()) == 1


def test_menu_edit_cancel_refused_while_sending(h):
    async def go():
        await h.draft()
        gate = gated(h)
        nonce = h.nonce()
        t = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        await sending(h)
        await h.say(USER, texts.BTN_HELP)
        await h.say(USER, "/start")
        await h.say(USER, "/cancel")
        await h.say(USER, "late text")
        await h.press(USER, f"dr:ed:{nonce}")
        await h.press(USER, f"dr:cx:{nonce}")
        assert h.ctx.drafts.get(USER).state == SENDING
        gate.set()
        await t

    h.run(go())
    busy = [p["text"] for p in h.dms()].count(texts.ALREADY_PUBLISHING)
    assert busy == 4 and len(h.group_posts()) == 1
    assert st(h) == ["published"]


def test_concurrent_publishes_at_quota_edge(tmp_path):
    h = Harness(tmp_path / "q.db", DAILY_MESSAGE_LIMIT="3", RATE_LIMIT_SECONDS="1")
    ticks = iter(range(10_000, 100_000, 5))
    h.ctx.mono = lambda: float(next(ticks))  # cooldown never interferes

    async def go():
        for _ in range(2):
            await h.publish()
        drafts = []
        for _ in range(2):
            d = Draft(USER, "gossip", None, SENDING, "0" * 8, 1e12)
            d.content, d.intro = publish.Content("text", "t"), "i"
            drafts.append(d)
        return await asyncio.gather(
            *(publish.confirm_publish(h.ctx, h.bot, d, USER) for d in drafts)
        )

    results = h.run(go())
    assert sorted(r.status for r in results) == ["daily", "published"]
    assert st(h) == ["published"] * 3
    assert h.rows("SELECT count FROM quota") == [(3,)]


def test_cooldown_then_allowed(h):
    async def go():
        await h.publish("one")
        await h.draft("two")
        await h.press(USER, f"dr:ok:{h.nonce()}")
        assert h.ctx.drafts.get(USER).state == "preview"
        assert texts.COOLDOWN.format(seconds=60) == h.last_texts()
        h.clock.advance(30)
        await h.press(USER, f"dr:ok:{h.nonce()}")
        assert texts.COOLDOWN.format(seconds=30) == h.last_texts()
        h.clock.advance(30)
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    assert len(h.group_posts()) == 2 and len(h.rows()) == 2


def test_daily_limit_and_next_day(tmp_path):
    h = Harness(tmp_path / "d.db", DAILY_MESSAGE_LIMIT="2", RATE_LIMIT_SECONDS="1")

    async def go():
        for i in range(2):
            await h.publish(f"p{i}")
            h.clock.advance(5)
        await h.draft("third")
        await h.press(USER, f"dr:ok:{h.nonce()}")
        assert h.last_texts() == texts.DAILY_LIMIT.format(limit=2)
        h.clock.advance(86_400)
        await h.publish("fourth")

    h.run(go())
    assert len(h.group_posts()) == 3
    assert h.rows("SELECT count FROM quota") == [(1,)]  # yesterday's row purged


def test_definite_failure_refunds_and_keeps_draft(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.session.script("SendMessage", TelegramRetryAfter(M, "slow", 7), chat_id=GROUP)
        await h.press(USER, f"dr:ok:{nonce}")
        assert h.last_texts() == texts.PUBLISH_FAILED_RETRY.format(seconds=7)
        assert h.rows("SELECT status, owner_hash, message_id FROM publications") == [
            ("failed", None, None)
        ]
        assert h.rows("SELECT count(*) FROM quota") == [(0,)]
        assert h.ctx.drafts.get(USER).state == "preview"
        await h.press(USER, f"dr:ok:{nonce}")  # no cooldown left behind

    h.run(go())
    assert st(h) == ["failed", "published"]
    assert h.rows("SELECT count FROM quota") == [(1,)]
    assert len(h.group_posts()) == 2


def test_bad_request_is_definite(h):
    h.session.script("SendMessage", TelegramBadRequest(M, "chat not found"), chat_id=GROUP)
    h.run(h.publish())
    assert st(h) == ["failed"]


@pytest.mark.parametrize(
    "exc",
    [
        TelegramNetworkError(M, "timeout"),
        TelegramServerError(M, "502"),
        RuntimeError("decode"),
    ],
)
def test_ambiguous_failure_is_unknown_never_retried(h, exc):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.session.script("SendMessage", exc, chat_id=GROUP)
        await h.press(USER, f"dr:ok:{nonce}")
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert len(h.group_posts()) == 1  # exactly one attempt
    assert h.rows("SELECT status, owner_hash, message_id FROM publications") == [
        ("unknown", None, None)
    ]
    assert h.rows("SELECT count FROM quota") == [(1,)]
    assert texts.PUBLISH_UNKNOWN in [p["text"] for p in h.dms()]
    assert h.ctx.drafts.get(USER) is None
    assert alerts(h) == [texts.DRAFT_EXPIRED_ALERT]
    # cooldown stays consumed
    h.run(h.draft("again"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert len(h.group_posts()) == 1


def test_cancellation_mid_send_finalizes_unknown_synchronously(h):
    async def go():
        await h.draft()
        gated(h)
        task = asyncio.create_task(h.press(USER, f"dr:ok:{h.nonce()}"))
        await sending(h)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # no further event-loop turn happened: state is already final
        return h.rows("SELECT status, owner_hash FROM publications"), h.ctx.drafts.get(USER)

    rows, draft = h.run(go())
    assert rows == [("unknown", None)] and draft is None
    assert h.rows("SELECT count FROM quota") == [(1,)]


def test_migrate_is_definite_and_halts(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.session.script(
            "SendMessage", TelegramMigrateToChat(M, "migrated", -100999), chat_id=GROUP
        )
        await h.press(USER, f"dr:ok:{nonce}")
        assert h.ctx.halted and h.last_texts() == texts.BOT_UNAVAILABLE
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert h.last_texts() == texts.BOT_UNAVAILABLE
    assert len(h.group_posts()) == 1
    assert st(h) == ["failed"] and h.rows("SELECT count(*) FROM quota") == [(0,)]


def test_dm_failure_after_publish_keeps_status(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.session.script("SendMessage", TelegramNetworkError(M, "dm"), chat_id=USER)
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert st(h) == ["published"] and len(h.group_posts()) == 1


def test_restart_recovery_and_persistence(h):
    async def go():
        await h.publish("persist me")
        h.clock.advance(61)
        await h.draft("in flight")
        nonce = h.nonce()
        h.ctx.drafts.get(USER)  # draft exists only in memory
        # simulate a crash between reserve and send
        limits.reserve(h.ctx, USER, "gossip", None)
        return nonce

    nonce = h.run(go())
    assert st(h) == ["published", "pending"]
    h.restart()
    assert st(h) == ["published", "unknown"]
    assert h.rows("SELECT owner_hash FROM publications WHERE id=2") == [(None,)]
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert alerts(h)[-1] == texts.DRAFT_EXPIRED_ALERT
    # cooldown is in memory only: a restart resets it
    h.run(h.publish("after restart"))
    assert st(h)[-1] == "published"


def test_group_payload_and_db_bytes_contain_no_identity(h):
    async def go():
        await h.publish("one", USER)
        await h.publish("two", OTHER)
        h.clock.advance(61)
        h.session.script("SendMessage", TelegramBadRequest(M, "x"), chat_id=GROUP)
        await h.publish("three", USER)  # definite failure nulls a hash

    h.run(go())
    needles = [str(USER), str(OTHER), "Marker", "mark_user", "first_name"]
    blob = json.dumps(h.group_posts(), ensure_ascii=False)
    for n in needles:
        assert n not in blob
    wal = str(h.path) + "-wal"
    data = b""
    for path in (str(h.path), wal):
        if os.path.exists(path):
            try:
                with open(path, "rb") as fh:
                    data += fh.read()
            except OSError:
                pass
    h.db.close()
    for path in (str(h.path), wal):
        if os.path.exists(path):
            with open(path, "rb") as fh:
                data += fh.read()
    assert len(data) > 0
    for n in needles + ["Привіт", "one", "two"]:
        assert n.encode() not in data and n.encode("utf-16-le") not in data
    assert not os.path.exists(wal) or os.path.getsize(wal) == 0


def test_cooldowns_restore_semantics():
    cd = limits.Cooldowns()
    assert cd.stamp(1, 10.0) is None
    prev = cd.stamp(1, 80.0)
    assert prev == 10.0
    cd.restore(1, 80.0, prev)
    assert cd.remaining(1, 20.0, 60) == 50
    cd.stamp(1, 90.0)
    cd.restore(1, 80.0, 10.0)  # stale restore must not clobber a newer stamp
    assert cd.remaining(1, 91.0, 60) == 59
    cd.prune(1000.0, 60)
    assert cd.remaining(1, 1000.0, 60) == 0


def test_log_privacy_with_marker(h):
    marker = "ZZMARKERZZ"
    stream = io.StringIO()
    handler = logs.setup_logging(stream)
    try:

        async def go():
            await h.draft(f"gossip {marker}")
            nonce = h.nonce()
            h.session.script("SendMessage", RuntimeError(marker), chat_id=GROUP)
            await h.press(USER, f"dr:ok:{nonce}")
            h.session.script("SendMessage", TelegramBadRequest(M, marker), chat_id=GROUP)
            await h.publish(f"again {marker}", OTHER)
            h.session.script("SendMessage", RuntimeError(marker), chat_id=USER)
            await h.say(USER, f"/start {marker}")  # handler error path
            logging.getLogger("aiogram.event").warning("Update %s %s", marker, USER)
            try:
                raise ValueError(marker)
            except ValueError:
                logging.getLogger("aiohttp.client").error("failed %s", marker, exc_info=True)
            logging.getLogger("asyncio").error("Task %s", marker)

        h.run(go())
    finally:
        logging.getLogger().removeHandler(handler)
    out = stream.getvalue()
    assert marker not in out and str(USER) not in out and str(OTHER) not in out
    assert "publish_unknown exc=RuntimeError" in out
    assert "send_definite exc=TelegramBadRequest" in out
    assert "aiohttp.client ERROR ValueError" in out
    assert "Traceback" not in out


def test_startup_event_whitelist():
    stream = io.StringIO()
    handler = logs.setup_logging(stream)
    try:
        logs.event("x", exc="A b\nc", status=3, secret="nope", count=True)
    finally:
        logging.getLogger().removeHandler(handler)
    out = stream.getvalue()
    assert "exc=Abc" in out and "status=3" in out and "nope" not in out and "count" not in out


def test_schema_pragmas_and_constraints(h):
    conn = h.db.conn
    assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"publications", "quota", "reports"} <= tables
    with pytest.raises(Exception, match="CHECK"):
        conn.execute(
            "INSERT INTO publications (chat_id, kind, status, day, owner_hash) "
            "VALUES (-1, 'gossip', 'unknown', '2025-01-01', ?)",
            ("a" * 64,),
        )
