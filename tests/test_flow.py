"""Navigation, membership, draft, preview and cancel flows via the real Dispatcher."""

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetChatMember

from bot import texts
from bot.content import TEXT_LIMIT, utf16_len
from tests.conftest import GROUP, OTHER, USER

PROBE = GetChatMember(chat_id=1, user_id=1)


def alerts(h):
    return [p["text"] for p in h.session.sent(method="AnswerCallbackQuery") if p.get("text")]


def test_authorized_start_shows_six_button_menu(h):
    async def go():
        await h.say(USER, "/start")

    h.run(go())
    markup = h.dms()[-1]["reply_markup"]
    labels = [b["text"] for row in markup["keyboard"] for b in row]
    assert labels == [
        texts.BTN_TELL,
        texts.BTN_MY,
        texts.BTN_CONFESS,
        texts.BTN_POLL,
        texts.BTN_STATS,
        texts.BTN_HELP,
        texts.BTN_GROUPS,
    ]
    assert h.session.sent(method="GetChatMember")


def test_unauthorized_gets_refusal_and_no_menu(h):
    h.session.members.pop(USER)
    h.run(h.say(USER, "/start"))
    last = h.dms()[-1]
    assert last["text"] == texts.NOT_MEMBER
    assert last["reply_markup"] == {"remove_keyboard": True}
    h.run(h.say(USER, texts.BTN_TELL))
    assert h.ctx.drafts.get(USER) is None


def test_every_entry_checks_membership(h):
    async def go():
        await h.say(USER, "/start")
        await h.say(USER, texts.BTN_HELP)
        await h.say(USER, texts.BTN_TELL)
        await h.say(USER, "/start g")
        await h.say(USER, "/cancel")

    h.run(go())
    checks = h.session.sent(method="GetChatMember")
    assert len(checks) == 5 and all(c["chat_id"] == GROUP for c in checks)


def test_membership_api_failure_fails_closed(h):
    h.session.script("GetChatMember", TelegramNetworkError(PROBE, "boom"))
    h.run(h.say(USER, texts.BTN_TELL))
    assert h.last_texts() == texts.MEMBERSHIP_UNAVAILABLE
    assert h.ctx.drafts.get(USER) is None


def test_restricted_members(h):
    h.session.members[USER] = "restricted_in"
    h.session.members[OTHER] = "restricted_out"
    h.run(h.say(USER, "/start"))
    h.run(h.say(OTHER, "/start"))
    assert h.dms(USER)[-1]["text"] == texts.WELCOME
    assert h.dms(OTHER)[-1]["text"] == texts.NOT_MEMBER


def test_rules_and_identity_warning_before_first_content(h):
    h.run(h.say(USER, texts.BTN_TELL))
    prompt = h.last_texts()
    assert texts.IDENTIFY_WARNING in prompt and texts.RULES in prompt


def test_preview_is_plain_placeholder_and_warns(h):
    h.run(h.draft("Мій секрет"))
    post, panel = h.dms()[-2:]
    assert post["text"].startswith("💋 Плітка №…\n") and "Мій секрет" in post["text"]
    assert "№000" not in post["text"]
    for p in (post, panel):
        assert "parse_mode" not in p and "entities" not in p
        assert p["link_preview_options"] == {"is_disabled": True}
    for part in (texts.PREVIEW_HEADER, texts.IDENTIFY_WARNING, texts.RULES):
        assert part in panel["text"]
    assert texts.PLAIN_LINKS_WARNING in panel["text"]
    labels = [b["text"] for b in panel["reply_markup"]["inline_keyboard"][0]]
    assert labels == [texts.BTN_PUBLISH, texts.BTN_EDIT, texts.BTN_CANCEL]
    assert not h.group_posts()


def test_all_private_messages_plain(h):
    async def go():
        await h.say(USER, "/start")
        await h.say(USER, "<b>x</b> https://example.com")
        await h.draft("<i>t</i> https://example.com")
        await h.say(USER, texts.BTN_HELP)

    h.run(go())
    for p in h.dms():
        assert "parse_mode" not in p and "entities" not in p
        assert p["link_preview_options"] == {"is_disabled": True}


def test_edit_replaces_content_and_old_buttons_go_stale(h):
    async def go():
        await h.draft("первый")
        old = h.nonce()
        await h.press(USER, f"dr:ed:{old}")
        assert h.last_texts() == texts.EDIT_PROMPT
        await h.press(USER, f"dr:ok:{old}")
        await h.say(USER, "второй")
        await h.press(USER, f"dr:ok:{old}")
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    assert alerts(h) == [texts.STALE_BUTTON_ALERT] * 2
    posts = h.group_posts()
    assert len(posts) == 1 and "второй" in posts[0]["text"] and "первый" not in posts[0]["text"]


def test_new_content_in_preview_replaces_it(h):
    async def go():
        await h.draft("первый")
        old = h.nonce()
        await h.say(USER, "второй")
        await h.press(USER, f"dr:ok:{old}")

    h.run(go())
    assert alerts(h) == [texts.STALE_BUTTON_ALERT] and not h.group_posts()


def test_cancel(h):
    async def go():
        await h.draft()
        await h.press(USER, f"dr:cx:{h.nonce(action='cx')}")
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    assert h.dms()[-1]["text"] == texts.CANCELLED
    assert alerts(h) == [texts.DRAFT_EXPIRED_ALERT] and not h.group_posts()


def test_cancel_command(h):
    async def go():
        await h.say(USER, "/cancel")
        await h.draft()
        await h.say(USER, "/cancel")

    h.run(go())
    texts_sent = [p["text"] for p in h.dms()]
    assert texts.NOTHING_TO_CANCEL in texts_sent and texts_sent[-1] == texts.CANCELLED


def test_stale_malformed_and_unknown_callbacks(h):
    async def go():
        await h.draft()
        await h.press(USER, "dr:ok:deadbeef")
        await h.press(USER, "dr:ok:DEADBEEF")
        await h.press(USER, "dr:ok:")
        await h.press(USER, "dr:zz:" + "0" * 8)
        await h.press(USER, "dr:ok:" + h.nonce() + "0")

    h.run(go())
    assert alerts(h) == [texts.STALE_BUTTON_ALERT] * 5
    assert h.ctx.drafts.get(USER).state == "preview" and not h.rows()


def test_other_users_callback_cannot_touch_draft(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        await h.press(OTHER, f"dr:ok:{nonce}")
        await h.press(OTHER, f"dr:cx:{nonce}")
        await h.draft("свій", OTHER)
        await h.press(OTHER, f"dr:ok:{nonce}")
        assert h.ctx.drafts.get(USER).state == "preview"
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert alerts(h)[:3] == [
        texts.DRAFT_EXPIRED_ALERT,
        texts.DRAFT_EXPIRED_ALERT,
        texts.STALE_BUTTON_ALERT,
    ]
    assert len(h.group_posts()) == 1 and "Привіт" in h.group_posts()[0]["text"]


def test_draft_ttl(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        h.clock.advance(901)
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    assert alerts(h) == [texts.DRAFT_EXPIRED_ALERT] and not h.group_posts()


def test_group_messages_and_callbacks_ignored(h):
    async def go():
        await h.say_group(USER, "/start")
        await h.say_group(USER, texts.BTN_TELL)
        await h.say_group(USER, "gossip")

    h.run(go())
    assert h.session.calls == []


def test_menu_while_drafting_discards_draft(h):
    async def go():
        await h.draft()
        nonce = h.nonce()
        await h.say(USER, texts.BTN_HELP)
        await h.press(USER, f"dr:ok:{nonce}")

    h.run(go())
    sent = [p["text"] for p in h.dms()]
    assert texts.DRAFT_DISCARDED in sent and texts.HELP_HOW in sent
    assert alerts(h) == [texts.DRAFT_EXPIRED_ALERT] and not h.group_posts()


def test_start_while_drafting_and_deeplinks(h):
    async def go():
        await h.draft()
        await h.say(USER, "/start")
        assert h.ctx.drafts.get(USER) is None
        await h.say(USER, "/start g")
        assert h.ctx.drafts.get(USER).state == "ask"
        await h.say(USER, "/start r_5")
        await h.say(USER, "/start evil;payload")
        await h.say(USER, "/start " + "g" * 80)

    h.run(go())
    sent = [p["text"] for p in h.dms()]
    assert sent.count(texts.DEEPLINK_INVALID) == 2 and sent.count(texts.LINK_UNAVAILABLE) == 1
    assert h.ctx.drafts.get(USER).state == "ask"


def test_content_validation(h):
    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.say(USER, "   ")
        await h.say(USER, "я" * (TEXT_LIMIT + 1))
        await h.say(USER, "x", media_group_id="g1")
        await h.say(USER, "x", media_group_id="g1")
        await h.say(
            USER, "x", forward_origin={"type": "hidden_user", "date": 1, "sender_user_name": "n"}
        )
        assert h.ctx.drafts.get(USER).state == "ask"
        await h.say(USER, "😀" * TEXT_LIMIT)  # 2 UTF-16 units each
        assert h.ctx.drafts.get(USER).state == "ask"
        await h.say(USER, "😀" * (TEXT_LIMIT // 2))
        assert h.ctx.drafts.get(USER).state == "preview"

    h.run(go())
    got = [p["text"] for p in h.dms()]
    assert texts.EMPTY_CONTENT in got
    assert texts.TOO_LONG_TEXT.format(actual=TEXT_LIMIT + 1, limit=TEXT_LIMIT) in got
    assert got.count(texts.ALBUM_REJECTED) == 1
    assert got.count(texts.UNSUPPORTED_CONTENT) == 1


def test_non_text_rejected_without_state_change(h):
    async def go():
        await h.say(USER, texts.BTN_TELL)
        await h.feed(
            {
                "message": {
                    **h._msg(USER, USER, "private"),
                    "document": {"file_id": "f", "file_unique_id": "u"},
                }
            }
        )

    h.run(go())
    assert h.last_texts() == texts.UNSUPPORTED_CONTENT
    assert h.ctx.drafts.get(USER).state == "ask"


def test_unknown_input_without_draft(h):
    h.run(h.say(USER, "hello"))
    assert h.last_texts() == texts.UNKNOWN_INPUT


def test_frame_fits_telegram_limit():
    from bot.content import Content, render

    body = Content("text", "я" * TEXT_LIMIT)
    for intro in texts.INTROS:
        assert utf16_len(render(body, intro, 10**12)) <= 4096
