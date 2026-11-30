"""Release 1.1 (R63-R69) through the real Dispatcher: formats, polls, disappearing posts."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramMigrateToChat, TelegramRetryAfter
from aiogram.methods import DeleteMessage, SendPoll

from bot import drafts, groups, handlers, logs, texts
from bot.content import utf16_len
from tests.conftest import GROUP, OTHER, USER, Harness

DEL = DeleteMessage(chat_id=1, message_id=1)
POLL = SendPoll(chat_id=1, question="q", options=["a", "b"])
NOT_FOUND = TelegramBadRequest(method=DEL, message="Bad Request: message to delete not found")
CANT_DELETE = TelegramBadRequest(method=DEL, message="Bad Request: message can't be deleted")


@pytest.fixture(autouse=True)
def restore_logging():
    yield
    logging.getLogger().handlers.clear()


async def wait_for(cond, tries=500):
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never met")


def group_polls(h):
    return h.session.sent(GROUP, method="SendPoll")


def deletions(h):
    return h.session.sent(GROUP, method="DeleteMessage")


def row(h, pub_id):
    return h.rows(
        "SELECT status, format, kind, delete_at, owner_hash FROM publications WHERE id=?", pub_id
    )[0]


def keyboard_rows(payload):
    return (payload.get("reply_markup") or {}).get("inline_keyboard", [])


def alerts(h):
    return [p.get("text") for p in h.session.sent(method="AnswerCallbackQuery")]


def current_nonce(h, uid=USER):
    """Nonce of the newest preview keyboard, whether sent or edited in place."""
    for name, payload in reversed(h.session.calls):
        if name not in ("SendMessage", "EditMessageReplyMarkup") or payload.get("chat_id") != uid:
            continue
        for kb_row in keyboard_rows(payload):
            for button in kb_row:
                if button.get("callback_data", "").startswith("dr:ok:"):
                    return button["callback_data"].rsplit(":", 1)[1]
    raise AssertionError("no preview buttons")


async def enter(h, command, text, uid=USER):
    await h.say(uid, command)
    await h.say(uid, text)


async def publish_now(h, uid=USER):
    await h.press(uid, f"dr:ok:{current_nonce(h, uid)}")


class running:
    """Start the dispatcher's startup hooks (the worker) and always shut them down."""

    def __init__(self, h: Harness, interval: float = 0.01) -> None:
        self.h = h
        h.ctx.ttl_interval = interval

    async def __aenter__(self):
        await self.h.dp.emit_startup(bot=self.h.bot)
        return self.h

    async def __aexit__(self, *exc):
        await self.h.dp.emit_shutdown()


# --- R63 / R64 confession -----------------------------------------------------------------
@pytest.mark.parametrize("start", ["/confess", texts.BTN_CONFESS])
def test_confession_flow_frame_and_row(h, start):
    async def go():
        await enter(h, start, "Це я з'їв(ла) торт")
        await publish_now(h)

    h.run(go())
    (post,) = h.group_posts()
    assert post["text"].startswith("🕯 Сповідь №001\n\nЦе я з'їв(ла) торт\n\n")
    assert post["text"].endswith("XOXO, Пліткарка 💋")
    assert (
        not any(intro in post["text"] for intro in texts.INTROS) and "Плітка №" not in post["text"]
    )
    assert row(h, 1)[:3] == ("published", "confession", "gossip")
    assert keyboard_rows(post)[0][0]["url"].endswith(f"r_{h.token}_1")
    assert h.last_texts().startswith(texts.CONFESSION_SUCCESS)


def test_confession_prompt_preview_and_media(h):
    async def go():
        await h.say(USER, "/confess")
        await h.photo(USER, "підпис")
        await publish_now(h)

    h.run(go())
    (photo,) = h.session.sent(GROUP, method="SendPhoto")
    assert photo["caption"].startswith("🕯 Сповідь №001\n\nпідпис")
    previews = [p for p in h.dms() if p["text"].startswith(texts.PREVIEW_CONFESSION_HEADER)]
    assert len(previews) == 1


def test_confession_counts_against_the_same_quota_and_cooldown(h):
    h.run(enter(h, "/confess", "раз"))
    h.run(publish_now(h))
    h.run(enter(h, texts.BTN_TELL, "два"))
    h.run(publish_now(h))
    assert texts.COOLDOWN.split("{")[0] in h.last_texts()
    assert len(h.group_posts()) == 1


# --- R65 poll ---------------------------------------------------------------------------
def poll_text(question="Куди йдемо?", *options):
    return "\n".join([question, *(options or ("Кіно", "Піца"))])


def test_poll_preview_is_text_and_publish_is_one_anonymous_poll(h):
    async def go():
        await enter(h, "/poll", "  Куди йдемо?\n\nКіно \n  Піца\r\nБоулінг\n")

    h.run(go())
    assert not group_polls(h) and not h.session.sent(USER, method="SendPoll")
    preview = h.dms()[-2]["text"]
    assert preview == "🗳 Опитування №…\nКуди йдемо?\n\n• Кіно\n• Піца\n• Боулінг"
    assert h.last_texts().startswith(texts.PREVIEW_POLL_HEADER)
    h.run(publish_now(h))
    (poll,) = group_polls(h)
    assert poll["chat_id"] == GROUP
    assert poll["question"] == "🗳 Опитування №001\nКуди йдемо?"
    assert [o["text"] for o in poll["options"]] == ["Кіно", "Піца", "Боулінг"]
    assert poll["is_anonymous"] is True and poll["type"] == "regular"
    assert poll["allows_multiple_answers"] is False
    banned = ("parse_mode", "question_parse_mode", "question_entities", "explanation")
    assert not any(k in poll for k in banned)
    assert all(set(o) == {"text"} for o in poll["options"])
    assert not h.session.sent(GROUP)  # no companion message
    assert keyboard_rows(poll)[0][0]["url"].endswith(f"r_{h.token}_1")
    assert row(h, 1)[:3] == ("published", "poll", "gossip")
    assert h.last_texts().startswith(texts.POLL_SUCCESS)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Тільки питання", texts.POLL_OPTION_COUNT.format(lo=2, hi=10, actual=0)),
        ("Питання\nОдин", texts.POLL_OPTION_COUNT.format(lo=2, hi=10, actual=1)),
        (
            "Питання\n" + "\n".join(f"в{i}" for i in range(11)),
            texts.POLL_OPTION_COUNT.format(lo=2, hi=10, actual=11),
        ),
        ("Питання\nТак\nтак", texts.POLL_DUPLICATE),
        ("Питання\nСтрасть\nСТРАСТЬ", texts.POLL_DUPLICATE),
        ("😀" * 101 + "\nа\nб", texts.POLL_QUESTION_LONG.format(actual=202, limit=200)),
        ("п\n" + "😀" * 51 + "\nб", texts.POLL_OPTION_LONG.format(actual=102, limit=100)),
        ("   \n \n", texts.EMPTY_CONTENT),
    ],
)
def test_poll_rejections_keep_asking(h, text, expected):
    async def go():
        await h.say(USER, texts.BTN_POLL)
        await h.say(USER, text)

    h.run(go())
    assert h.last_texts() == expected
    assert h.ctx.drafts.get(USER).state == drafts.ASK
    assert not h.group_posts() and not group_polls(h)


def test_poll_limits_are_utf16_and_accept_the_boundary(h):
    question = "😀" * 100  # exactly 200 UTF-16 units
    option = "😀" * 50  # exactly 100
    assert utf16_len(question) == 200 and utf16_len(option) == 100

    async def go():
        await enter(h, "/poll", f"{question}\n{option}\n{'🙂' * 50}")
        await publish_now(h)

    h.run(go())
    (poll,) = group_polls(h)
    assert poll["question"].endswith(question) and len(poll["options"]) == 2


def test_poll_with_twelve_digit_id_and_longest_ttl_fits_telegram_limit(h):
    h.set_sequence(10**11)
    question = "😀" * 100

    async def go():
        await enter(h, "/poll", f"{question}\n{'😀' * 50}\n{'🙂' * 50}")
        for _ in range(3):
            await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await publish_now(h)

    h.run(go())
    (poll,) = group_polls(h)
    assert poll["question"].startswith("🗳 Опитування №100000000001\n")
    assert poll["question"].endswith("⏳ Має зникнути через ≈24 год")
    assert utf16_len(poll["question"]) <= 300
    assert len(poll["question"]) < 300 and row(h, 100000000001)[3] is not None


def test_poll_rejects_media_forward_native_poll_and_commands_are_not_options(h):
    native = {
        "poll": {
            "id": "1",
            "question": "q",
            "options": [
                {"text": "a", "voter_count": 0, "persistent_id": "1"},
                {"text": "b", "voter_count": 0, "persistent_id": "2"},
            ],
            "allows_revoting": False,
            "members_only": False,
            "total_voter_count": 0,
            "is_closed": False,
            "is_anonymous": True,
            "type": "regular",
            "allows_multiple_answers": False,
        }
    }
    forward = {"forward_origin": {"type": "hidden_user", "date": 1, "sender_user_name": "x"}}

    async def go():
        await h.say(USER, texts.BTN_POLL)
        await h.photo(USER, "питання\nа\nб")
        assert h.last_texts() == texts.POLL_UNSUPPORTED
        await h.video(USER, "питання\nа\nб")
        assert h.last_texts() == texts.POLL_UNSUPPORTED
        await h.feed({"message": h._msg(USER, USER, "private", **native)})
        assert h.last_texts() == texts.POLL_UNSUPPORTED
        await h.say(USER, poll_text(), **forward)
        assert h.last_texts() == texts.POLL_UNSUPPORTED
        assert h.ctx.drafts.get(USER).state == drafts.ASK

    h.run(go())
    assert not group_polls(h)


def test_poll_ambiguous_send_is_unknown_and_never_retried(h):
    h.session.script("SendPoll", RuntimeError("socket"), chat_id=GROUP)

    async def go():
        await enter(h, "/poll", poll_text())
        for _ in range(2):
            await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await publish_now(h)

    h.run(go())
    status, fmt, _, delete_at, owner = row(h, 1)
    assert (status, fmt, delete_at, owner) == ("unknown", "poll", None, None)
    assert h.last_texts() == texts.PUBLISH_UNKNOWN + texts.PUBLISH_UNKNOWN_TTL
    assert len(group_polls(h)) == 1 and h.ctx.drafts.get(USER) is None
    assert h.rows("SELECT count FROM quota")[0][0] == 1  # quota stays consumed


def test_poll_definite_failure_refunds_and_keeps_the_draft(h):
    h.session.script("SendPoll", TelegramBadRequest(method=POLL, message="Bad Request: no"))

    async def go():
        await enter(h, "/poll", poll_text())
        await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await publish_now(h)

    h.run(go())
    assert row(h, 1)[0] == "failed" and row(h, 1)[3:] == (None, None)
    assert h.last_texts() == texts.PUBLISH_FAILED and not h.rows("SELECT * FROM quota")
    d = h.ctx.drafts.get(USER)
    assert d.state == drafts.PREVIEW and d.ttl == 1 and d.format == "poll"
    h.run(publish_now(h))  # same draft, same format: second try goes out
    assert len(group_polls(h)) == 2 and row(h, 2)[:2] == ("published", "poll")


def test_gossip_draft_takes_poll_shaped_text_as_plain_gossip(h):
    async def go():
        await h.say(USER, "/gossip")
        await h.say(USER, poll_text())  # a gossip draft takes the three lines as plain text
        await publish_now(h)

    h.run(go())
    assert not group_polls(h) and h.group_posts()[0]["text"].count("Кіно") == 1


# --- replies, reports, deletion across formats -------------------------------------------
@pytest.mark.parametrize("fmt", ["confession", "poll"])
def test_reply_to_confession_or_poll_is_a_gossip_format_reply(h, fmt):
    parent = h.seed(fmt=fmt)

    async def go():
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, "відповідь")
        await publish_now(h)

    h.run(go())
    (post,) = h.group_posts()
    assert post["text"].startswith(f"💬 Анонімна відповідь №002 на №{parent:03d}")
    assert post["reply_parameters"]["message_id"] == 5000 + parent
    assert row(h, 2)[:3] == ("published", "gossip", "reply")


def test_reply_flow_offers_the_ttl_row_and_publishes_the_line(h):
    parent = h.seed()

    async def go():
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, "відповідь")
        assert len(keyboard_rows(h.dms()[-1])) == 2
        await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await publish_now(h)

    h.run(go())
    (post,) = h.group_posts()
    assert post["text"].endswith("\n\n⏳ Має зникнути через ≈1 год")
    assert row(h, 2)[3] == math.ceil((h.clock.wall + 3600) / 600) * 600


def test_report_and_user_delete_of_a_poll_and_confession(h):
    h.make_admin(OTHER)
    poll = h.seed(fmt="poll", delete_at=h.clock.wall + 3600)
    conf = h.seed(fmt="confession", delete_at=h.clock.wall + 3600)

    async def go():
        await h.say(OTHER, f"/start p_{poll}")
        await h.press(OTHER, f"rp:{poll}")
        await h.press(USER, f"dl:{conf}")
        await h.press(USER, f"dy:{conf}")

    h.run(go())
    assert h.rows("SELECT pub_id FROM reports") == [(poll,)]
    assert [d["message_id"] for d in deletions(h)] == [5000 + conf]
    assert row(h, conf)[0] == "deleted" and row(h, conf)[3:] == (None, None)
    h.run(h.press(OTHER, f"mo:d:{poll}"))
    assert [d["message_id"] for d in deletions(h)] == [5000 + conf, 5000 + poll]
    assert row(h, poll)[0] == "deleted" and row(h, poll)[3:] == (None, None)
    assert h.rows("SELECT * FROM reports") == []


# --- R66 disappearing button -------------------------------------------------------------
def test_ttl_button_cycles_edits_in_place_and_rotates_the_nonce(h):
    h.run(h.draft())
    sent = len(h.dms())
    assert keyboard_rows(h.dms()[-1])[1][0]["text"] == "⏳ Не зникає"
    seen = []
    old = current_nonce(h)
    for label in ("1 год", "6 год", "24 год", "Не зникає"):
        h.run(h.press(USER, f"dr:tt:{current_nonce(h)}"))
        edit = h.session.sent(USER, method="EditMessageReplyMarkup")[-1]
        rows = keyboard_rows(edit)
        assert rows[1][0]["text"] == f"⏳ {label}"
        assert [b["callback_data"].split(":")[1] for b in rows[0]] == ["ok", "ed", "cx"]
        assert rows[1][0]["callback_data"].startswith("dr:tt:")
        seen.append(rows[1][0]["callback_data"].rsplit(":", 1)[1])
    assert len(set(seen + [old])) == 5  # every press rotated the nonce
    assert len(h.dms()) == sent  # nothing but the keyboard changed
    assert [d.ttl for d in [h.ctx.drafts.get(USER)]] == [0]
    # the stale nonces are refused without changing anything
    h.run(h.press(USER, f"dr:tt:{old}"))
    h.run(h.press(USER, f"dr:ok:{seen[0]}"))
    assert alerts(h)[-2:] == [texts.STALE_BUTTON_ALERT] * 2
    assert h.ctx.drafts.get(USER).ttl == 0 and h.ctx.drafts.get(USER).state == drafts.PREVIEW
    assert not h.group_posts()


def test_ttl_button_stale_expired_malformed_and_foreign(h):
    h.run(h.draft())
    nonce = current_nonce(h)
    h.run(h.press(USER, "dr:tt:zzzzzzzz"))
    h.run(h.press(USER, "dr:tt:abc"))
    h.run(h.press(USER, f"dr:tt:{nonce}", from_uid=OTHER))  # another user has no draft
    assert alerts(h)[-3:] == [
        texts.STALE_BUTTON_ALERT,
        texts.STALE_BUTTON_ALERT,
        texts.DRAFT_EXPIRED_ALERT,
    ]
    assert h.ctx.drafts.get(USER).ttl == 0 and h.ctx.drafts.get(USER).nonce == nonce
    h.clock.advance(901)  # draft expired
    h.run(h.press(USER, f"dr:tt:{nonce}"))
    assert alerts(h)[-1] == texts.DRAFT_EXPIRED_ALERT


def test_ttl_button_after_cancel_and_after_edit_prompt_is_stale(h):
    h.run(h.draft())
    nonce = current_nonce(h)
    h.run(h.press(USER, f"dr:ed:{nonce}"))  # back to ASK
    h.run(h.press(USER, f"dr:tt:{nonce}"))
    assert alerts(h)[-1] == texts.STALE_BUTTON_ALERT
    assert not h.session.sent(USER, method="EditMessageReplyMarkup")


def test_ttl_button_is_refused_while_sending(h):
    gate = asyncio.Event()
    h.session.script("SendMessage", gate, chat_id=GROUP)

    async def go():
        await h.draft()
        nonce = current_nonce(h)
        task = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        await wait_for(lambda: h.group_posts())
        await h.press(USER, f"dr:tt:{nonce}")
        assert alerts(h)[-1] == texts.ALREADY_PUBLISHING_ALERT
        gate.set()
        await task

    h.run(go())
    assert not h.session.sent(USER, method="EditMessageReplyMarkup")
    assert row(h, 1)[3] is None and h.group_posts()[0]["text"].count("⏳") == 0


def test_ttl_survives_editing_the_content_and_applies_to_the_new_one(h):
    async def go():
        await h.draft("первинний")
        await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await h.press(USER, f"dr:tt:{current_nonce(h)}")  # 6 h
        await h.press(USER, f"dr:ed:{current_nonce(h)}")
        await h.say(USER, "новий")
        assert keyboard_rows(h.dms()[-1])[1][0]["text"] == "⏳ 6 год"
        await publish_now(h)

    h.run(go())
    (post,) = h.group_posts()
    assert "новий" in post["text"] and post["text"].endswith("\n\n⏳ Має зникнути через ≈6 год")
    assert texts.TTL_NOTE.format(label="6 год") in h.last_texts()


def test_ttl_edit_failure_resends_the_keyboard_with_the_new_nonce(h):
    h.session.script(
        "EditMessageReplyMarkup",
        TelegramBadRequest(method=POLL, message="Bad Request: message is not modified"),
    )
    h.run(h.draft())
    h.run(h.press(USER, f"dr:tt:{current_nonce(h)}"))
    assert h.last_texts() == texts.TTL_RESENT
    assert keyboard_rows(h.dms()[-1])[1][0]["text"] == "⏳ 1 год"
    h.run(publish_now(h))
    assert len(h.group_posts()) == 1 and row(h, 1)[3] is not None


def test_published_text_and_delete_at_follow_the_reserve_time(h):
    async def go():
        await h.draft("текст")
        await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await h.press(USER, f"dr:tt:{current_nonce(h)}")  # 24 h
        h.clock.advance(307)  # preview open for a while: delete_at counts from the reserve
        await publish_now(h)

    h.run(go())
    (post,) = h.group_posts()
    assert post["text"].endswith("\n\nXOXO, Пліткарка 💋\n\n⏳ Має зникнути через ≈24 год")
    want = math.ceil((h.clock.wall + 24 * 3600) / 600) * 600
    assert row(h, 1)[3] == want and want % 600 == 0 and want - h.clock.wall - 86400 < 600


def test_default_never_leaves_delete_at_null_and_no_line(h):
    h.run(h.publish("звичайна"))
    assert row(h, 1)[3] is None and "⏳" not in h.group_posts()[0]["text"]
    assert h.last_texts().count("⏳") == 0


@pytest.mark.parametrize("outcome", ["failed", "unknown"])
def test_delete_at_is_null_on_failed_and_unknown(h, outcome):
    exc = (
        TelegramBadRequest(method=DEL, message="Bad Request: x")
        if outcome == "failed"
        else RuntimeError("socket")
    )
    h.session.script("SendMessage", exc, chat_id=GROUP)

    async def go():
        await h.draft()
        await h.press(USER, f"dr:tt:{current_nonce(h)}")
        await publish_now(h)

    h.run(go())
    assert row(h, 1)[0] == outcome and row(h, 1)[3] is None
    if outcome == "unknown":
        assert h.last_texts().endswith(texts.PUBLISH_UNKNOWN_TTL.strip())


def test_pending_rows_lose_delete_at_on_restart_recovery(h):
    pending = h.seed(status="pending", delete_at=h.clock.wall + 3600)
    assert row(h, pending)[3] is not None
    h.restart()
    assert row(h, pending)[0] == "unknown" and row(h, pending)[3:] == (None, None)


# --- R67 worker --------------------------------------------------------------------------
def test_worker_deletes_due_rows_only_and_cleans_up(h):
    now = h.clock.wall
    due = h.seed(delete_at=now - 5)
    later = h.seed(delete_at=now + 3600)
    plain = h.seed()
    h.insert_report(due, "b" * 64)

    async def go():
        async with running(h):
            await wait_for(lambda: deletions(h))
            await asyncio.sleep(0.1)

    h.run(go())
    assert [d["message_id"] for d in deletions(h)] == [5000 + due]
    assert row(h, due)[0] == "deleted" and row(h, due)[3:] == (None, None)
    assert h.rows("SELECT * FROM reports") == []
    assert row(h, later)[0] == "published" and row(h, later)[3] == now + 3600
    assert row(h, plain)[0] == "published"
    assert h.ctx.ttl_task is None


def test_worker_deletes_when_the_clock_reaches_delete_at(h):
    pub = h.seed(delete_at=h.clock.wall + 600)

    async def go():
        async with running(h):
            await asyncio.sleep(0.1)
            assert not deletions(h)
            h.clock.advance(600)
            await wait_for(lambda: deletions(h))

    h.run(go())
    assert row(h, pub)[0] == "deleted"


def test_worker_resumes_after_restart_and_deletes_soon_after_startup(h):
    pub = h.seed(delete_at=h.clock.wall - 1)
    keep = h.seed(delete_at=h.clock.wall + 7200)
    h.restart()
    assert row(h, pub)[0] == "published"  # restart alone changes nothing

    async def go():
        async with running(h, interval=3600):  # the first tick runs at startup
            await wait_for(lambda: deletions(h))

    h.run(go())
    assert row(h, pub)[0] == "deleted" and row(h, keep)[0] == "published"


def test_worker_not_found_means_deleted(h):
    pub = h.seed(delete_at=h.clock.wall - 1)
    h.session.script("DeleteMessage", NOT_FOUND)

    async def go():
        async with running(h):
            await wait_for(lambda: row(h, pub)[0] == "deleted")

    h.run(go())
    assert len(deletions(h)) == 1 and not h.rt.ttl_backoff


@pytest.mark.parametrize("exc", [CANT_DELETE, RuntimeError("socket")], ids=["failed", "unclear"])
def test_worker_backs_off_in_memory_and_retries_with_growth(h, exc):
    pub = h.seed(delete_at=h.clock.wall - 1)
    for _ in range(3):
        h.session.script("DeleteMessage", exc)

    async def go():
        async with running(h):
            await wait_for(lambda: len(deletions(h)) == 1)
            await asyncio.sleep(0.15)
            assert len(deletions(h)) == 1  # backing off: many ticks, no new attempt
            assert row(h, pub)[0] == "published" and h.rt.ttl_backoff[pub][1] == 120.0
            h.clock.advance(121)
            await wait_for(lambda: len(deletions(h)) == 2)
            assert h.rt.ttl_backoff[pub][1] == 240.0
            h.clock.advance(241)
            await wait_for(lambda: len(deletions(h)) == 3)
            assert h.rt.ttl_backoff[pub][1] == 480.0
            h.clock.advance(481)
            await wait_for(lambda: row(h, pub)[0] == "deleted")  # fourth try: default ok

    h.run(go())
    assert len(deletions(h)) == 4 and not h.rt.ttl_backoff


def test_worker_backoff_is_capped_at_one_hour(h):
    pub = h.seed(delete_at=h.clock.wall - 1)
    h.rt.ttl_backoff[pub] = (0.0, 3000.0)
    h.session.script("DeleteMessage", CANT_DELETE)

    async def go():
        async with running(h):
            await wait_for(lambda: deletions(h))
            await wait_for(lambda: h.rt.ttl_backoff[pub][1] == 3600.0)

    h.run(go())


def test_worker_does_not_wait_behind_backed_off_rows(h):
    stuck = h.seed(delete_at=h.clock.wall - 10)
    ready = [h.seed(delete_at=h.clock.wall - 5) for _ in range(20)]
    h.rt.ttl_backoff[stuck] = (h.clock.mono + 1000, 60.0)

    async def go():
        async with running(h, interval=3600):
            await wait_for(lambda: len(deletions(h)) == 20)

    h.run(go())
    assert row(h, stuck)[0] == "published"
    assert all(row(h, i)[0] == "deleted" for i in ready)


def test_worker_cap_is_twenty_per_tick(h):
    ids = [h.seed(delete_at=h.clock.wall - 1) for _ in range(25)]

    async def go():
        async with running(h, interval=3600):
            await wait_for(lambda: len(deletions(h)) == 20)
            await asyncio.sleep(0.1)
            assert len(deletions(h)) == 20
        await handlers.ttl_tick(h.ctx, h.bot)  # the next tick takes the rest

    h.run(go())
    assert len(deletions(h)) == 25
    assert {row(h, i)[0] for i in ids} == {"deleted"}
    assert [d["message_id"] for d in deletions(h)] == [5000 + i for i in ids]  # oldest first


def test_worker_stops_when_halted_and_stops_on_migration(h):
    pubs = [h.seed(delete_at=h.clock.wall - 1) for _ in range(3)]
    h.rt.halted = True
    # D37-6: a successful live read ends the guard, so the startup reconcile must fail here
    h.session.script("GetChatMember", RuntimeError("down"), GROUP)

    async def go():
        async with running(h):
            await asyncio.sleep(0.15)
        assert not deletions(h)
        h.rt.halted = False
        h.session.script(
            "DeleteMessage",
            TelegramMigrateToChat(
                method=DEL, message="Bad Request: migrated", migrate_to_chat_id=-1009876543210
            ),
        )
        await handlers.ttl_tick(h.ctx, h.bot)

    h.run(go())
    # R80: the group moved; the rest of the batch (old message ids) is never tried (D33)
    assert h.rt.halted is False and h.group_chat() == -1009876543210
    assert len(deletions(h)) == 1
    assert {row(h, i)[0] for i in pubs} == {"published"}


def test_worker_is_cancelled_at_shutdown_without_touching_the_row(h):
    pub = h.seed(delete_at=h.clock.wall - 1)
    gate = asyncio.Event()
    h.session.script("DeleteMessage", gate)

    async def go():
        async with running(h):
            await wait_for(lambda: deletions(h))
            assert h.ctx.ttl_task is not None
        assert h.ctx.ttl_task is None and h.ctx.sweeper is None

    h.run(go())
    assert row(h, pub)[0] == "published" and row(h, pub)[3] is not None
    assert not h.rt.ttl_backoff
    h.restart()  # and the next process finishes the job

    async def again():
        async with running(h):
            await wait_for(lambda: row(h, pub)[0] == "deleted")

    h.run(again())


def test_worker_survives_exceptions_and_loses_no_row(h, monkeypatch, capsys):
    logs.setup_logging()
    pub = h.seed(delete_at=h.clock.wall - 1)
    real = groups.due_global
    calls = []

    def flaky(*args):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError(f"secret-{pub}")
        return real(*args)

    monkeypatch.setattr(groups, "due_global", flaky)

    async def go():
        async with running(h):
            await wait_for(lambda: row(h, pub)[0] == "deleted")
            assert not h.ctx.ttl_task.done()

    h.run(go())
    err = capsys.readouterr().err
    assert err.count("ttl_tick_failed exc=RuntimeError") == 2 and f"secret-{pub}" not in err


def test_worker_never_logs_ids_or_messages(h, capsys):
    logs.setup_logging()
    pub = h.seed(delete_at=h.clock.wall - 1)
    h.session.script("DeleteMessage", RuntimeError("boom-5001"))
    h.session.script("DeleteMessage", CANT_DELETE)

    async def go():
        async with running(h):
            await wait_for(lambda: len(deletions(h)) == 1)
            h.clock.advance(121)
            await wait_for(lambda: len(deletions(h)) == 2)
            h.clock.advance(241)
            await wait_for(lambda: row(h, pub)[0] == "deleted")

    h.run(go())
    err = capsys.readouterr().err
    assert "ttl_delete_retry" in err
    body = "\n".join(line.split(" ", 2)[2] for line in err.splitlines())  # without timestamps
    for secret in ("5001", "boom", str(GROUP), "message_id", "pub_id"):
        assert secret not in body
    assert str(pub) not in body.replace("=", " ").split()


def test_worker_loses_the_race_to_a_user_delete_quietly(h):
    pub = h.seed(delete_at=h.clock.wall - 1)
    h.session.script("DeleteMessage", lambda: h.db.mark_deleted(pub, ("published",)))

    async def go():
        async with running(h):
            await wait_for(lambda: deletions(h))
            await asyncio.sleep(0.05)
            assert not h.ctx.ttl_task.done()

    h.run(go())
    assert len(deletions(h)) == 1 and row(h, pub)[0] == "deleted" and not h.rt.ttl_backoff


def test_user_deleting_first_removes_the_row_from_the_worker_queue(h):
    pub = h.seed(delete_at=h.clock.wall + 100)

    async def go():
        await h.press(USER, f"dl:{pub}")
        await h.press(USER, f"dy:{pub}")
        h.clock.advance(200)
        async with running(h):
            await asyncio.sleep(0.1)

    h.run(go())
    assert len(deletions(h)) == 1  # only the user's own deletion
    assert row(h, pub)[0] == "deleted"


def test_worker_only_touches_published_rows_of_the_configured_chat(h):
    other = h.seed(chat=-100999, delete_at=h.clock.wall - 1)
    unknown = h.seed(status="unknown")

    async def go():
        async with running(h):
            await asyncio.sleep(0.1)

    h.run(go())
    assert not deletions(h) and row(h, other)[0] == "published" and row(h, unknown)[0] == "unknown"


# --- R69 stats and my list ---------------------------------------------------------------
def stats_body(today, week, total, replies, confessions, polls):
    body = texts.STATS.format(
        gossip_today=today, gossip_week=week, gossip_total=total, replies_total=replies
    )
    return body + "\n" + texts.STATS_FORMATS.format(confessions=confessions, polls=polls)


def test_stats_count_formats_separately_published_only(h):
    h.seed()
    h.seed(fmt="confession")
    h.seed(fmt="confession")
    h.seed(fmt="poll")
    h.seed(kind="reply", parent=1)
    for status in ("unknown", "failed", "deleted"):
        h.seed(status=status, fmt="poll")
    h.seed(fmt="poll", chat=-100999)
    h.run(h.say(USER, texts.BTN_STATS))
    # gossip counts every format except replies; the two new lines are the format totals
    assert h.last_texts() == stats_body(4, 4, 4, 1, 2, 1)
    assert "Зізнання: усього 2" in h.last_texts() and "Опитування: усього 1" in h.last_texts()


def test_stats_with_nothing_published(h):
    h.run(h.say(USER, "/stats"))
    assert h.last_texts() == stats_body(0, 0, 0, 0, 0, 0)


def test_my_list_shows_format_and_disappearance(h):
    when = h.clock.wall + 3 * 3600
    gossip = h.seed()
    conf = h.seed(fmt="confession")
    poll = h.seed(fmt="poll", delete_at=when)
    reply = h.seed(kind="reply", parent=gossip, delete_at=when)
    h.seed(uid=OTHER, fmt="poll", delete_at=when)
    h.run(h.say(USER, "/mygossips"))
    text = h.last_texts()
    stamp = datetime.fromtimestamp(when, h.settings.tz).strftime("%d.%m %H:%M")
    items = text.split("\n\n")[1:5]
    day = h.rows("SELECT day FROM publications WHERE id=1")[0][0]
    assert items[0].startswith(f"№{reply:03d} · {texts.MY_KIND_REPLY} · {day}")
    assert items[0].endswith(texts.MY_ITEM_TTL.format(when=stamp))
    assert items[1].startswith(f"№{poll:03d} · {texts.MY_KIND_POLL}")
    assert items[1].endswith(texts.MY_ITEM_TTL.format(when=stamp))
    assert items[2].startswith(f"№{conf:03d} · {texts.MY_KIND_CONFESSION}")
    assert "⏳" not in items[2]
    assert items[3].startswith(f"№{gossip:03d} · {texts.MY_KIND_GOSSIP}") and "⏳" not in items[3]
    assert text.count("⏳") == 2


def test_my_list_hides_disappearance_after_deletion_and_failures(h):
    pub = h.seed(delete_at=h.clock.wall + 3600)
    h.run(h.press(USER, f"dl:{pub}"))
    h.run(h.press(USER, f"dy:{pub}"))
    h.run(h.say(USER, "/mygossips"))
    assert h.last_texts() == texts.MY_EMPTY


# --- commands, menu, help ----------------------------------------------------------------
def test_new_commands_follow_the_standard_gates(h):
    h.session.members.pop(USER)
    h.run(h.say(USER, "/confess"))
    assert h.last_texts() == texts.NOT_MEMBER and h.ctx.drafts.get(USER) is None
    h.run(h.say(USER, texts.BTN_POLL))
    assert h.last_texts() == texts.NOT_MEMBER and h.ctx.drafts.get(USER) is None


def test_new_commands_discard_a_previous_draft_with_one_notice(h):
    async def go():
        await h.draft()
        await h.say(USER, "/poll")

    h.run(go())
    assert [p["text"] for p in h.dms()].count(texts.DRAFT_DISCARDED) == 1
    assert h.ctx.drafts.get(USER).format == "poll" and h.ctx.drafts.get(USER).state == drafts.ASK


def test_new_commands_are_refused_while_sending(h):
    gate = asyncio.Event()
    h.session.script("SendMessage", gate, chat_id=GROUP)

    async def go():
        await h.draft()
        task = asyncio.create_task(h.press(USER, f"dr:ok:{current_nonce(h)}"))
        await wait_for(lambda: h.group_posts())
        await h.say(USER, "/confess")
        assert h.last_texts() == texts.ALREADY_PUBLISHING
        await h.say(USER, texts.BTN_POLL)
        assert h.last_texts() == texts.ALREADY_PUBLISHING
        gate.set()
        await task

    h.run(go())


def test_deep_link_gossip_still_starts_a_gossip_draft(h):
    h.run(h.say(USER, "/start g"))
    assert h.ctx.drafts.get(USER).format == "gossip"
    assert texts.PROMPT_GOSSIP.split("\n")[0] in h.last_texts()


def test_reply_keyboard_row_has_the_new_buttons_and_texts_are_plain(h):
    h.run(h.say(USER, "/menu"))
    labels = [b["text"] for r in h.dms()[-1]["reply_markup"]["keyboard"] for b in r]
    assert texts.BTN_CONFESS in labels and texts.BTN_POLL in labels
    assert texts.BTN_CONFESS == "🕯 Зізнатися" and texts.BTN_POLL == "🗳 Опитування"
    assert dict(texts.COMMANDS)["confess"] == "Зізнатися"
    assert dict(texts.COMMANDS)["poll"] == "Анонімне опитування"
    assert [n for n, _ in texts.COMMANDS][2:5] == ["gossip", "confess", "poll"]


def test_group_delete_without_ttl_leaves_the_post_alone_and_closes_nothing_else(h):
    # a row without delete_at is invisible to the worker even when the clock moves far ahead
    pub = h.seed()
    h.clock.advance(10**6)

    async def go():
        async with running(h):
            await asyncio.sleep(0.1)

    h.run(go())
    assert not deletions(h) and row(h, pub)[0] == "published"


def test_ttl_helper_rounding():
    from bot.limits import delete_at_for

    assert delete_at_for(1_700_000_000, 0) is None
    assert delete_at_for(1_700_000_000, 1) % 600 == 0
    assert delete_at_for(1_700_000_000, 1) >= 1_700_000_000 + 3600
    assert delete_at_for(1_700_000_000, 1) - (1_700_000_000 + 3600) < 600
    assert delete_at_for(1_699_999_200, 1) == 1_700_002_800  # exact multiples stay put


def test_worker_stops_the_tick_and_waits_out_a_flood_limit(h):
    pubs = [h.seed(delete_at=h.clock.wall - 1) for _ in range(5)]
    h.session.script(
        "DeleteMessage", TelegramRetryAfter(DeleteMessage(chat_id=GROUP, message_id=1), "x", 30)
    )

    async def go():
        await handlers.ttl_tick(h.ctx, h.bot)
        assert len(deletions(h)) == 1
        await handlers.ttl_tick(h.ctx, h.bot)
        assert len(deletions(h)) == 1
        h.clock.advance(31)
        await handlers.ttl_tick(h.ctx, h.bot)
        assert [row(h, p)[0] for p in pubs[1:]] == ["deleted"] * 4
        h.clock.advance(120)
        await handlers.ttl_tick(h.ctx, h.bot)

    h.run(go())
    assert [row(h, p)[0] for p in pubs] == ["deleted"] * 5
