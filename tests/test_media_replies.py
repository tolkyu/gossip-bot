"""Part A regressions, media content and anonymous replies."""

import asyncio
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage

from bot import texts
from bot.content import CAPTION_LIMIT, Content, render, utf16_len
from bot.db import Database
from tests.conftest import GROUP, OTHER, USER

M = SendMessage(chat_id=1, text="x")


def alerts(h):
    return [p["text"] for p in h.session.sent(method="AnswerCallbackQuery") if p.get("text")]


async def wait_for(cond, tries=500):
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never met")


# --- Part A regressions -------------------------------------------------------------


def test_answer_failure_after_claim_does_not_strand_sending(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.session.script("AnswerCallbackQuery", TelegramNetworkError(M, "query too old"))
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert len(h.group_posts()) == 1 and h.ctx.drafts.get(USER) is None
    assert h.status_of(1) == "published"


def test_all_answers_are_failure_safe(h):
    async def go():
        await h.draft()
        for _ in range(3):
            h.session.script("AnswerCallbackQuery", TelegramNetworkError(M, "old"))
        await h.press(USER, "dr:ok:deadbeef")  # stale alert
        await h.press(USER, f"dr:ed:{h.nonce()}")
        assert h.ctx.drafts.get(USER).state == "ask"
        await h.press(USER, "dr:ok:" + "0" * 8)

    h.run(go())  # must not raise or log handler errors
    assert not any("UNEXPECTED" in str(p) for p in h.dms())
    assert texts.UNEXPECTED_ERROR not in [p["text"] for p in h.dms()]


def test_cancellation_while_answering_releases_draft(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        gate = asyncio.Event()
        h.session.script("AnswerCallbackQuery", gate)
        task = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        await wait_for(lambda: h.session.sent(method="AnswerCallbackQuery"))
        assert h.ctx.drafts.get(USER).state == "sending"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert h.ctx.drafts.get(USER).state == "preview"
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert len(h.group_posts()) == 1


def test_database_creates_missing_parent_dir(tmp_path: Path):
    target = tmp_path / "nested" / "data" / "bot.db"
    db = Database(str(target))
    db.close()
    assert target.exists()


def test_expired_drafts_leave_ram_on_sweep_and_periodically(h):
    async def go():
        await h.draft("secret text", USER)
        await h.draft("other secret", OTHER)
        h.ctx.drafts.get(OTHER).state = "sending"  # in-flight drafts are never swept
        h.clock.advance(901)
        assert h.ctx.drafts.sweep() == 1
        assert set(h.ctx.drafts._drafts) == {OTHER}
        await h.draft("again", USER)
        h.ctx.sweep_interval = 0.01
        await h.dp.emit_startup()
        assert h.ctx.sweeper is not None
        h.clock.advance(901)
        await wait_for(lambda: set(h.ctx.drafts._drafts) == {OTHER})  # no access needed
        await h.dp.emit_shutdown()
        assert h.ctx.sweeper is None

    h.run(go())


# --- Media --------------------------------------------------------------------------


def test_photo_uses_largest_size_and_plain_caption(h):
    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.photo(
            USER,
            "<b>cap</b> @x",
            caption_entities=[{"type": "bold", "offset": 0, "length": 3}],
        )
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    (post,) = h.session.sent(GROUP, "SendPhoto")
    assert post["photo"] == "biggest"
    assert post["caption"].startswith("💋 Плітка №001") and "<b>cap</b> @x" in post["caption"]
    assert "parse_mode" not in post and "caption_entities" not in post
    assert "has_spoiler" not in post and "reply_markup" in post
    assert not h.session.sent(GROUP)  # no text message to the group
    assert not h.session.sent(method="ForwardMessage") and not h.session.sent(method="CopyMessage")
    # the private preview is the media itself with the placeholder caption
    (preview,) = h.session.sent(USER, "SendPhoto")
    assert preview["photo"] == "biggest" and "№…" in preview["caption"]
    assert "parse_mode" not in preview and "reply_markup" not in preview


def test_photo_without_caption_keeps_frame(h):
    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.photo(USER)
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    (post,) = h.session.sent(GROUP, "SendPhoto")
    assert "XOXO, Пліткарка 💋" in post["caption"] and "\n\n\n" not in post["caption"]


def test_video_and_spoiler_preserved(h):
    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.video(USER, "clip", has_media_spoiler=True)
        await h.press(USER, f"dr:ok:{h.nonce()}")
        h.clock.advance(61)
        await h.say(USER, texts.BTN_TELL)
        await h.photo(USER, "pic", has_media_spoiler=True)
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    (video,) = h.session.sent(GROUP, "SendVideo")
    assert video["video"] == "vid1" and video["has_spoiler"] is True
    assert "parse_mode" not in video and "clip" in video["caption"]
    (photo,) = h.session.sent(GROUP, "SendPhoto")
    assert photo["has_spoiler"] is True
    assert h.session.sent(USER, "SendVideo")[0]["has_spoiler"] is True


def test_caption_limit_utf16_with_emoji(h):
    exact = "😀" * (CAPTION_LIMIT // 2)  # 800 UTF-16 units
    over = exact + "a"

    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.photo(USER, over)
        assert h.ctx.drafts.get(USER).state == "ask"
        await h.video(USER, "😀" * CAPTION_LIMIT)  # 800 emoji = 1600 units
        assert h.ctx.drafts.get(USER).state == "ask"
        await h.photo(USER, exact)
        assert h.ctx.drafts.get(USER).state == "preview"

    h.run(go())
    got = [p["text"] for p in h.dms() if "text" in p]
    assert texts.TOO_LONG_CAPTION.format(actual=801, limit=800) in got
    assert texts.TOO_LONG_CAPTION.format(actual=1600, limit=800) in got


def test_caption_frame_fits_1024_for_every_intro():
    body = Content("photo", "я" * CAPTION_LIMIT, "f")
    for intro in texts.INTROS:
        assert utf16_len(render(body, intro, 10**12)) <= 1024
    assert utf16_len(render(body, "", 10**12, parent=10**12)) <= 1024


def test_rejected_content_types(h):
    base = {"file_id": "f", "file_unique_id": "u"}
    cases = [
        {"document": base},
        {"animation": {**base, "width": 1, "height": 1, "duration": 1}, "document": base},
        {"video_note": {**base, "length": 1, "duration": 1}},
        {"voice": {**base, "duration": 1}},
        {"audio": {**base, "duration": 1}},
        {
            "sticker": {
                **base,
                "type": "regular",
                "width": 1,
                "height": 1,
                "is_animated": False,
                "is_video": False,
            }
        },
        {"forward_origin": {"type": "hidden_user", "date": 1, "sender_user_name": "n"}},
    ]

    async def go():
        await h.say(USER, texts.BTN_TELL)
        for extra in cases:
            await h.feed({"message": h._msg(USER, USER, "private", **extra)})
        await h.photo(USER, "fwd", forward_origin=cases[-1]["forward_origin"])
        await h.photo(USER, "album", media_group_id="G")
        await h.photo(USER, "album", media_group_id="G")
        await h.video(USER, "album", media_group_id="G")
        assert h.ctx.drafts.get(USER).state == "ask"

    h.run(go())
    got = [p["text"] for p in h.dms() if "text" in p]
    assert got.count(texts.UNSUPPORTED_CONTENT) == len(cases) + 1
    assert got.count(texts.ALBUM_REJECTED) == 1
    assert not h.group_posts() and not h.session.sent(GROUP, "SendPhoto")


def test_prompts_are_media_versions(h):
    h.run(h.say(USER, texts.BTN_TELL))
    assert "фото" in h.last_texts() and "800" in h.last_texts()
    assert not hasattr(texts, "NOT_READY") and not hasattr(texts, "UNSUPPORTED_TEXT_ONLY")


# --- Replies ------------------------------------------------------------------------


def test_reply_flow_and_reply_to_reply(h):
    parent = h.seed(OTHER)

    async def go():
        await h.say(USER, f"/start r_{parent}")
        assert texts.PROMPT_REPLY.format(parent=parent, text_limit=3500, caption_limit=800) in (
            h.last_texts()
        )
        await h.say(USER, "ответ")
        post, panel = h.dms()[-2:]
        assert "Анонімна відповідь №…" in post["text"] and f"на №{parent:03d}" in post["text"]
        assert texts.PREVIEW_REPLY_HEADER in panel["text"]
        await h.press(USER, f"dr:ok:{h.nonce()}")
        h.clock.advance(61)
        await h.say(OTHER, "/start r_2")
        await h.photo(OTHER, "ещё")
        await h.press(OTHER, f"dr:ok:{h.nonce(OTHER)}")

    h.run(go())
    first, second = h.group_posts()[0], h.session.sent(GROUP, "SendPhoto")[0]
    assert first["reply_parameters"] == {
        "message_id": 5000 + parent,
        "allow_sending_without_reply": False,
    }
    assert first["text"].startswith("💬 Анонімна відповідь №002 на №001")
    assert "Плітка" not in first["text"].split("\n")[0]
    urls = [b["url"] for r in first["reply_markup"]["inline_keyboard"] for b in r]
    assert urls[0].endswith("start=r_2") and urls[2].endswith("start=p_2")
    assert (
        second["reply_parameters"]["message_id"]
        == h.rows("SELECT message_id FROM publications WHERE id=2")[0][0]
    )
    assert second["caption"].startswith("💬 Анонімна відповідь №003 на №002")
    assert h.rows("SELECT kind, parent_id, status FROM publications WHERE id>1") == [
        ("reply", 1, "published"),
        ("reply", 2, "published"),
    ]
    assert texts.REPLY_SUCCESS in [p["text"] for p in h.dms(USER) if "text" in p][-1]


def test_reply_counts_toward_cooldown(h):
    parent = h.seed(OTHER)

    async def go():
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, "a")
        await h.press(USER, f"dr:ok:{h.nonce()}")
        await h.publish("gossip right after")

    h.run(go())
    assert len(h.group_posts()) == 1
    assert h.last_texts() == texts.COOLDOWN.format(seconds=60)


@pytest.mark.parametrize("status", ["failed", "deleted", "pending", "unknown"])
def test_reply_deep_link_unavailable_for_non_published(h, status):
    pub = h.seed(OTHER, status=status)
    h.run(h.say(USER, f"/start r_{pub}"))
    assert h.last_texts() == texts.LINK_UNAVAILABLE and h.ctx.drafts.get(USER) is None


def test_parent_deleted_after_preview_before_send(h):
    parent = h.seed(OTHER)

    async def go():
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, "поздно")
        h.db.mark_deleted(parent, ("published",))
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    assert h.last_texts() == texts.PARENT_GONE
    assert not h.group_posts() and h.ctx.drafts.get(USER) is None
    assert h.rows("SELECT count(*) FROM publications") == [(1,)]
    assert h.rows("SELECT count(*) FROM quota") == [(0,)]


def test_parent_missing_in_telegram_is_definite_and_marks_parent(h):
    parent = h.seed(OTHER)
    with h.db.tx() as conn:
        conn.execute(
            "INSERT INTO reports (pub_id, reporter_hash, status) VALUES (?, ?, 'open')",
            (parent, "a" * 64),
        )

    async def go():
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, "в пустоту")
        nonce = h.nonce()
        h.session.script(
            "SendMessage",
            TelegramBadRequest(M, "Bad Request: message to be replied not found"),
            GROUP,
        )
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert h.last_texts() == texts.PARENT_GONE
    assert h.status_of(parent) == "deleted" and h.status_of(2) == "failed"
    assert h.rows("SELECT count(*) FROM reports") == [(0,)]
    assert h.rows("SELECT count(*) FROM quota") == [(0,)]
    assert len(h.group_posts()) == 1 and h.ctx.drafts.get(USER) is None


def test_other_bad_request_on_reply_keeps_parent(h):
    parent = h.seed(OTHER)

    async def go():
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, "x")
        h.session.script("SendMessage", TelegramBadRequest(M, "Bad Request: chat not found"), GROUP)
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    assert h.status_of(parent) == "published" and h.last_texts() == texts.PUBLISH_FAILED
    assert h.ctx.drafts.get(USER).state == "preview"


def test_reply_to_unknown_or_wrong_chat_parent_is_refused_in_reserve(h):
    other_chat = h.seed(OTHER, chat=-1009999999999)

    async def go():
        await h.say(USER, f"/start r_{h.seed(OTHER)}")
        await h.say(USER, "x")
        h.ctx.drafts.get(USER).parent_id = other_chat  # forged state: reserve must still refuse
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    assert h.last_texts() == texts.PARENT_GONE and not h.group_posts()
