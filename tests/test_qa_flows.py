# ruff: noqa: F811
"""QA: end-to-end behaviour against REQUIREMENTS.md / DECISIONS.md (D16-D22 override)."""

from __future__ import annotations

import re

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import GetMe

from bot import texts
from tests.conftest import GROUP, OTHER, USER
from tests.test_qa_support import logbuf, qa  # noqa: F401

ADMIN = 777000111
HEX64 = re.compile(r"[0-9a-f]{64}")


def api_error(kind: type, message: str):
    return kind(method=GetMe(), message=message)


def has_menu(payloads: list[dict]) -> bool:
    return any("keyboard" in (p.get("reply_markup") or {}) for p in payloads)


def group_sends(h) -> list[tuple[str, dict]]:
    return [
        (n, p)
        for n, p in h.session.calls
        if n in {"SendMessage", "SendPhoto", "SendVideo"} and p.get("chat_id") == GROUP
    ]


def total_group_calls(h) -> int:
    return len(group_sends(h))


def count_reports(h) -> int:
    return h.rows("SELECT count(*) FROM reports")[0][0]


def last_alert(h) -> dict:
    return h.session.sent(method="AnswerCallbackQuery")[-1]


# ---------------------------------------------------------------- authorized publication
def test_authorized_text_publication_end_to_end(qa):
    h = qa
    h.run(h.say(USER, "/start"))
    assert has_menu(h.dms())
    h.run(h.publish("Привіт <b>світе</b> @someone https://x.y [a](b)"))
    ((name, post),) = group_sends(h)
    assert name == "SendMessage"
    body = post["text"]
    assert body.startswith("💋 Плітка №001\n\n")
    assert "Привіт <b>світе</b> @someone https://x.y [a](b)" in body
    assert body.endswith("Ви знаєте, що любите мене.\n\nXOXO, Пліткарка 💋")
    assert "parse_mode" not in post and "entities" not in post
    assert post["link_preview_options"] == {"is_disabled": True}
    urls = [b["url"] for row in post["reply_markup"]["inline_keyboard"] for b in row]
    base = "https://t.me/gossip_test_bot?start="
    assert urls == [f"{base}r_{h.token}_1", f"{base}g_{h.token}", f"{base}p_{h.token}_1"]
    row = h.rows()[0]
    assert row[5] and HEX64.fullmatch(row[5]) and row[6] == "published" and row[4] is not None
    assert "t.me/c/1234567890/" in h.last_texts()


def test_numbers_shared_never_reused_and_zero_padded(qa):
    h = qa
    h.run(h.publish("a"))
    h.clock.advance(61)
    assert h.seed() == 2
    h.clock.advance(61)
    h.run(h.publish("b"))
    assert "№003" in group_sends(h)[-1][1]["text"]


def test_wide_numbers_beyond_999(qa):
    h = qa
    h.set_sequence(1233)
    h.run(h.publish("a"))
    assert "№1234" in group_sends(h)[0][1]["text"]


# ---------------------------------------------------------------- unauthorized access
@pytest.mark.parametrize("status", ["left", "kicked", "restricted_out"])
def test_non_member_every_entry_is_refused_without_menu(qa, status):
    h = qa
    h.session.members[USER] = status
    pid = h.seed(uid=OTHER)
    entries = ["/start", "/start g", f"/start r_{pid}", f"/start p_{pid}", "/help", "/cancel"]
    entries += [texts.BTN_TELL, texts.BTN_MY, texts.BTN_STATS, texts.BTN_HELP, "random"]
    for text in entries:
        h.run(h.say(USER, text))
    for data in ("my:0", f"dl:{pid}", f"dy:{pid}", f"rp:{pid}"):
        h.run(h.press(USER, data))
    dms = h.dms()
    assert dms and all(p["text"] == texts.NOT_MEMBER for p in dms)
    assert not has_menu(dms)
    assert total_group_calls(h) == 0
    assert h.session.sent(method="DeleteMessage") == []
    assert count_reports(h) == 0
    assert h.drafts_in("preview") == []


def test_restricted_member_allowed_and_getchatmember_called_each_entry(qa):
    h = qa
    h.session.members[USER] = "restricted_in"
    for _ in range(3):
        h.run(h.say(USER, "/start"))
    assert len(h.session.sent(method="GetChatMember")) == 3
    assert has_menu(h.dms())


def test_membership_fail_closed_and_not_confused_with_refusal(qa):
    h = qa
    h.session.script("GetChatMember", api_error(TelegramNetworkError, "boom"))
    h.run(h.say(USER, "/start"))
    assert h.last_texts() == texts.MEMBERSHIP_UNAVAILABLE and not has_menu(h.dms())
    h.session.script("GetChatMember", api_error(TelegramBadRequest, "Bad Request: chat not found"))
    h.run(h.say(USER, "/start"))
    assert h.last_texts() == texts.MEMBERSHIP_UNAVAILABLE
    h.session.script("GetChatMember", api_error(TelegramBadRequest, "Bad Request: user not found"))
    h.run(h.say(USER, "/start"))
    assert h.last_texts() == texts.NOT_MEMBER


@pytest.mark.parametrize("chat_type", ["supergroup", "group", "channel"])
def test_group_and_channel_updates_ignored(qa, chat_type):
    h = qa
    h.run(h.feed({"message": h._msg(USER, GROUP, chat_type, text="/start")}))
    cb = {
        "id": "g",
        "chat_instance": "c",
        "from": {"id": USER, "is_bot": False, "first_name": "m"},
        "message": h._msg(USER, GROUP, chat_type, text="x"),
        "data": "dr:ok:deadbeef",
    }
    h.run(h.feed({"callback_query": cb}))
    h.run(h.say_group(USER, texts.BTN_TELL))
    assert h.session.calls == []


def test_bot_senders_ignored(qa):
    h = qa
    msg = h._msg(USER, USER, "private", text="/start")
    msg["from"]["is_bot"] = True
    h.run(h.feed({"message": msg}))
    assert h.session.calls == []


def test_admin_buttons_refused_for_plain_member_and_for_ex_admin(qa):
    h = qa
    pid = h.seed(uid=OTHER)
    h.make_admin(ADMIN)
    h.run(h.press(USER, f"rp:{pid}"))
    assert count_reports(h) == 1
    for data in (f"mo:d:{pid}", f"mo:x:{pid}"):
        h.run(h.press(USER, data))
        assert h.session.sent(method="DeleteMessage") == []
    h.run(h.say(USER, "/moderation"))
    assert h.last_texts() == texts.NOT_ADMIN
    h.session.members[ADMIN] = "member"  # lost admin before moderating
    h.run(h.press(ADMIN, f"mo:d:{pid}"))
    assert h.status_of(pid) == "published" and h.session.sent(method="DeleteMessage") == []
    assert all(a.get("show_alert") for a in h.session.sent(method="AnswerCallbackQuery")[-3:])
    assert count_reports(h) == 1


# ---------------------------------------------------------------- membership change
def test_membership_lost_before_publish_consumes_nothing(qa):
    h = qa
    h.run(h.draft("secret"))
    nonce = h.nonce()
    h.session.members[USER] = "kicked"
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.last_texts() == texts.NOT_MEMBER and not has_menu(h.dms()[-1:])
    assert total_group_calls(h) == 0 and h.rows("SELECT count(*) FROM publications")[0][0] == 0
    assert h.quota_total() == 0
    assert h.ctx.drafts.get(USER) is None
    h.session.members[USER] = "member"
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert total_group_calls(h) == 0


def test_membership_unavailable_at_publish_keeps_draft_and_quota(qa):
    h = qa
    h.run(h.draft("secret"))
    nonce = h.nonce()
    h.session.script("GetChatMember", api_error(TelegramNetworkError, "x"))
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.last_texts() == texts.MEMBERSHIP_UNAVAILABLE
    assert h.quota_total() == 0 and h.ctx.drafts.get(USER).state == "preview"
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert total_group_calls(h) == 1


def test_membership_lost_before_reply_publish(qa):
    h = qa
    pid = h.seed(uid=OTHER)
    h.run(h.say(USER, f"/start r_{pid}"))
    h.run(h.say(USER, "answer"))
    nonce = h.nonce()
    h.session.members[USER] = "left"
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert total_group_calls(h) == 0 and h.quota_total() == 0


def test_lost_member_cannot_list_or_delete(qa):
    h = qa
    h.run(h.publish("mine"))
    h.session.members[USER] = "left"
    h.run(h.press(USER, "my:0"))
    h.run(h.press(USER, "dl:1"))
    h.run(h.press(USER, "dy:1"))
    assert h.status_of(1) == "published" and h.session.sent(method="DeleteMessage") == []


# ---------------------------------------------------------------- content types / preview
def test_photo_with_caption_publish_uses_largest_file_and_spoiler(qa):
    h = qa
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.photo(USER, "<i>cap</i>", has_media_spoiler=True))
    preview = h.session.sent(USER, "SendPhoto")[0]
    assert preview["photo"] == "biggest" and "№…" in preview["caption"]
    assert "parse_mode" not in preview and "caption_entities" not in preview
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    ((name, post),) = group_sends(h)
    assert name == "SendPhoto" and post["photo"] == "biggest" and post["has_spoiler"] is True
    assert "<i>cap</i>" in post["caption"] and "№001" in post["caption"]
    assert "parse_mode" not in post and "caption_entities" not in post
    assert len(post["reply_markup"]["inline_keyboard"][1]) == 2


def test_video_without_caption_still_framed_and_never_forwarded(qa):
    h = qa
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.video(USER))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    ((name, post),) = group_sends(h)
    assert name == "SendVideo" and post["video"] == "vid1"
    assert "XOXO, Пліткарка 💋" in post["caption"] and "\n\n\n" not in post["caption"]
    assert not any(n in {"ForwardMessage", "CopyMessage"} for n, _ in h.session.calls)


def test_text_entities_are_discarded(qa):
    h = qa
    h.run(h.say(USER, texts.BTN_TELL))
    user = {"id": 5, "is_bot": False, "first_name": "z"}
    ents = [
        {"type": "bold", "offset": 0, "length": 3},
        {"type": "text_mention", "offset": 4, "length": 3, "user": user},
        {"type": "text_link", "offset": 8, "length": 2, "url": "https://evil.example"},
    ]
    h.run(h.say(USER, "abc def gh", entities=ents))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    post = group_sends(h)[0][1]
    assert "entities" not in post and "evil.example" not in str(post)


def _unsupported(kind: str) -> dict:
    sticker = {
        "file_id": "s", "file_unique_id": "s", "type": "regular", "width": 1, "height": 1,
        "is_animated": False, "is_video": False,
    }  # fmt: skip
    anim = {"file_id": "a", "file_unique_id": "a", "width": 1, "height": 1, "duration": 1}
    poll = {
        "id": "1", "question": "q", "total_voter_count": 0, "is_closed": False,
        "is_anonymous": True, "type": "regular", "allows_multiple_answers": False,
        "allows_revoting": False, "members_only": False,
        "options": [
            {"persistent_id": "0", "text": "a", "voter_count": 0},
            {"persistent_id": "1", "text": "b", "voter_count": 0},
        ],
    }  # fmt: skip
    fwd = {"type": "hidden_user", "date": 1, "sender_user_name": "z"}
    return {
        "sticker": {"sticker": sticker},
        "voice": {"voice": {"file_id": "v", "file_unique_id": "v", "duration": 1}},
        "document": {"document": {"file_id": "d", "file_unique_id": "d"}, "caption": "x"},
        "animation": {"animation": anim},
        "poll": {"poll": poll},
        "contact": {"contact": {"phone_number": "1", "first_name": "x"}},
        "location": {"location": {"latitude": 1.0, "longitude": 1.0}},
        "forward": {"text": "fw", "forward_origin": fwd},
        "empty": {"text": ""},
        "ws": {"text": " \n\t "},
    }[kind]


@pytest.mark.parametrize(
    "kind",
    ["sticker", "voice", "document", "animation", "poll", "contact", "location", "forward"]
    + ["empty", "ws"],
)
def test_unsupported_input_rejected_and_draft_unchanged(qa, kind):
    h = qa
    h.run(h.draft("keep me"))
    nonce = h.nonce()
    before = len(h.dms())
    h.run(h.feed({"message": h._msg(USER, USER, "private", **_unsupported(kind))}))
    assert len(h.dms()) == before + 1 and "dr:" not in str(h.dms()[-1].get("reply_markup"))
    assert h.ctx.drafts.get(USER).nonce == nonce
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert "keep me" in group_sends(h)[0][1]["text"]


def test_album_rejected_once(qa):
    h = qa
    h.run(h.say(USER, texts.BTN_TELL))
    n = len(h.dms())
    for _ in range(3):
        h.run(h.photo(USER, media_group_id="alb1"))
    assert len(h.dms()) == n + 1 and h.dms()[-1]["text"] == texts.ALBUM_REJECTED
    h.run(h.photo(USER, media_group_id="alb2"))
    assert len(h.dms()) == n + 2


def test_text_equal_to_menu_button_is_a_menu_action_but_caption_is_content(qa):
    h = qa
    h.run(h.draft("first"))
    h.run(h.say(USER, texts.BTN_TELL))
    assert texts.DRAFT_DISCARDED in [p["text"] for p in h.dms()]
    h.run(h.photo(USER, texts.BTN_TELL))
    assert h.ctx.drafts.get(USER).content.text == texts.BTN_TELL
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert texts.BTN_TELL in group_sends(h)[0][1]["caption"]


@pytest.mark.parametrize("cmd", ["/start", "/help", "/cancel", "/unknown", "/start junk"])
def test_slash_text_in_draft_never_crashes_or_publishes(qa, cmd):
    h = qa
    h.run(h.draft("x"))
    h.run(h.say(USER, cmd))
    assert total_group_calls(h) == 0
    assert h.last_texts() != texts.UNEXPECTED_ERROR


def test_cancel_edit_and_stale_buttons(qa):
    h = qa
    h.run(h.draft("one"))
    old = h.nonce()
    h.run(h.press(USER, f"dr:ed:{old}"))
    assert h.last_texts() == texts.EDIT_PROMPT
    h.run(h.press(USER, f"dr:ok:{old}"))  # stale: nothing may be published
    assert total_group_calls(h) == 0
    h.run(h.say(USER, "two"))
    new = h.nonce()
    assert new != old
    h.run(h.press(USER, f"dr:ok:{old}"))
    assert total_group_calls(h) == 0
    h.run(h.press(USER, f"dr:cx:{new}"))
    assert h.ctx.drafts.get(USER) is None and has_menu(h.dms()[-1:])
    h.run(h.press(USER, f"dr:ok:{new}"))
    assert total_group_calls(h) == 0
    h.run(h.say(USER, "/cancel"))
    assert h.last_texts() == texts.NOTHING_TO_CANCEL


@pytest.mark.parametrize(
    "data",
    ["dr:ok:", "dr:ok:XYZ", "dr:ok:DEADBEEF", "dr:zz:deadbeef", "dr:ok:deadbeef0"]
    + ["dr:ok:deadbee\n", "dr:ok:deadbeef:1", "dr:", "dr"],
)
def test_malformed_draft_callbacks_change_nothing(qa, data):
    h = qa
    h.run(h.draft("x"))
    h.run(h.press(USER, data))
    assert total_group_calls(h) == 0 and h.ctx.drafts.get(USER).state == "preview"


def test_foreign_user_cannot_use_my_nonce(qa):
    h = qa
    h.run(h.draft("x"))
    h.run(h.press(OTHER, f"dr:ok:{h.nonce()}"))
    assert total_group_calls(h) == 0 and h.ctx.drafts.get(USER).state == "preview"


def test_draft_expiry_uses_monotonic_clock_not_wall_clock(qa):
    h = qa
    h.run(h.draft("x"))
    nonce = h.nonce()
    h.clock.wall += 10 * 86400  # wall jump must not matter
    h.clock.mono += 899
    assert h.ctx.drafts.get(USER) is not None
    h.clock.mono += 1
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert total_group_calls(h) == 0
    assert last_alert(h)["text"] == texts.DRAFT_EXPIRED_ALERT


# ---------------------------------------------------------------- deep links
@pytest.mark.parametrize(
    "payload",
    ["r_", "r_abc", "r_1;x", "R_1", "p_1234567890123", "x", "../..", "r_１", "r_٣", "g g"]
    + ["r_1 2", "r_99999999999999999999", "a" * 4000, "p_-1", "r_1_2", "%72_1"],
)
def test_invalid_deep_links_show_message_and_menu_and_no_draft(qa, payload):
    h = qa
    assert h.seed(uid=OTHER) == 1
    h.run(h.say(USER, f"/start {payload}"))
    last = h.dms()[-1]
    assert last["text"] == texts.DEEPLINK_INVALID and "keyboard" in last["reply_markup"]
    assert h.ctx.drafts.get(USER) is None


def test_deep_link_valid_format_but_unavailable_rows(qa):
    h = qa
    rows = {s: h.seed(uid=OTHER, status=s) for s in ("unknown", "failed", "deleted", "pending")}
    foreign = h.seed(uid=OTHER, chat=-100999)
    for pid in (*rows.values(), foreign, 987654):
        h.run(h.say(USER, f"/start r_{pid}"))
        assert h.last_texts() == texts.LINK_UNAVAILABLE
        assert h.ctx.drafts.get(USER) is None
    h.run(h.say(USER, f"/start p_{rows['unknown']}"))
    assert "rp:" in str(h.dms()[-1]["reply_markup"])  # unknown is reportable
    for s in ("failed", "deleted", "pending"):
        h.run(h.say(USER, f"/start p_{rows[s]}"))
        assert h.last_texts() == texts.LINK_UNAVAILABLE
    h.run(h.say(USER, f"/start p_{foreign}"))
    assert h.last_texts() == texts.LINK_UNAVAILABLE


def test_g_link_discards_existing_draft_and_starts_new(qa):
    h = qa
    h.run(h.draft("old"))
    old = h.nonce()
    h.run(h.say(USER, "/start g"))
    assert texts.DRAFT_DISCARDED in [p["text"] for p in h.dms()]
    assert h.ctx.drafts.get(USER).state == "ask"
    h.run(h.press(USER, f"dr:ok:{old}"))
    assert total_group_calls(h) == 0


# ---------------------------------------------------------------- replies
def test_reply_publication_frame_threading_and_numbers(qa):
    h = qa
    parent = h.seed(uid=OTHER)
    h.run(h.say(USER, f"/start r_{parent}"))
    assert "№001" in h.last_texts()
    h.run(h.say(USER, "відповідь"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    ((_, post),) = group_sends(h)
    assert post["text"] == "💬 Анонімна відповідь №002 на №001\n\nвідповідь"
    assert post["reply_parameters"]["message_id"] == 5001
    assert post["reply_parameters"].get("allow_sending_without_reply") in (False, None)
    assert "Плітка" not in post["text"] and len(post["reply_markup"]["inline_keyboard"]) == 2
    rows = h.rows("SELECT kind, parent_id, status FROM publications WHERE id=2")
    assert rows == [("reply", 1, "published")]
    h.clock.advance(61)
    h.run(h.say(USER, "/start r_2"))
    h.run(h.say(USER, "x"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.rows("SELECT parent_id FROM publications WHERE id=3") == [(2,)]


def test_reply_parent_deleted_between_preview_and_publish(qa):
    h = qa
    parent = h.seed(uid=OTHER)
    h.run(h.say(USER, f"/start r_{parent}"))
    h.run(h.say(USER, "late"))
    nonce = h.nonce()
    h.ctx.db.mark_deleted(parent, ("published",))
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.last_texts() == texts.PARENT_GONE
    assert total_group_calls(h) == 0 and h.quota_total() == 0
    assert h.ctx.drafts.get(USER) is None


@pytest.mark.parametrize(
    "message",
    ["Bad Request: message to be replied not found"],
)
def test_reply_target_missing_in_telegram_is_definite_and_marks_parent_deleted(qa, message):
    h = qa
    parent = h.seed(uid=OTHER)
    h.run(h.say(USER, f"/start r_{parent}"))
    h.run(h.say(USER, "late"))
    h.session.script("SendMessage", api_error(TelegramBadRequest, message), chat_id=GROUP)
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.last_texts() == texts.PARENT_GONE
    assert h.status_of(parent) == "deleted" and h.quota_total() == 0
    assert h.count("published") == 0 and h.count("pending") == 0


# ---------------------------------------------------------------- ownership and listing
def test_my_list_shows_only_own_newest_first_paged_without_text(qa):
    h = qa
    mine = [h.seed(uid=USER) for _ in range(23)]
    for _ in range(3):
        h.seed(uid=OTHER)
    h.seed(uid=USER, status="unknown")
    h.seed(uid=USER, status="failed")
    h.run(h.publish("TEXTMARK"))
    h.run(h.say(USER, texts.BTN_MY))
    first = h.dms()[-1]
    assert "TEXTMARK" not in first["text"]
    assert first["text"].count("t.me/c/") == 10
    ids = [int(x) for x in re.findall(r"dl:[0-9a-f]{20}:(\d+)", str(first["reply_markup"]))]
    assert ids == sorted(ids, reverse=True) and set(ids) <= {*mine, 29}
    assert len(ids) == 10 and ids[0] == 29 and f"my:{h.token}:1" in str(first["reply_markup"])
    h.run(h.press(USER, "my:2"))
    assert h.session.sent(USER, method="EditMessageText")[-1]["text"].count("t.me/c/") == 4
    h.run(h.press(USER, "my:9999"))
    assert "Сторінка 3 з 3" in h.session.sent(USER, method="EditMessageText")[-1]["text"]
    h.run(h.say(OTHER, texts.BTN_MY))
    assert str(h.dms(OTHER)[-1]["reply_markup"]).count("dl:") == 3
    h.session.members[535] = "member"
    h.run(h.say(535, texts.BTN_MY))
    assert h.dms(535)[-1]["text"] == texts.MY_EMPTY


def test_other_user_cannot_delete_foreign_publication(qa):
    h = qa
    pid = h.seed(uid=USER)
    for data in (f"dl:{pid}", f"dy:{pid}"):
        h.run(h.press(OTHER, data))
    assert h.status_of(pid) == "published" and h.session.sent(method="DeleteMessage") == []


# ---------------------------------------------------------------- user deletion
def test_owner_deletion_flow_nulls_hash_closes_reports_keeps_quota(qa):
    h = qa
    h.run(h.publish("mine"))
    h.run(h.press(OTHER, "rp:1"))
    assert count_reports(h) == 1
    quota_before = h.quota_total()
    h.run(h.press(USER, "dl:1"))
    assert f"dy:{h.token}:1" in str(h.dms()[-1]["reply_markup"])
    assert h.session.sent(method="DeleteMessage") == []
    mid = h.rows("SELECT message_id FROM publications")[0][0]
    h.run(h.press(USER, "dy:1"))
    dele = h.session.sent(method="DeleteMessage")
    assert [(d["chat_id"], d["message_id"]) for d in dele] == [(GROUP, mid)]
    assert h.rows("SELECT status, owner_hash FROM publications") == [("deleted", None)]
    assert count_reports(h) == 0 and h.quota_total() == quota_before
    h.run(h.say(USER, texts.BTN_MY))
    assert h.dms()[-1]["text"] == texts.MY_EMPTY
    h.run(h.press(USER, "dy:1"))
    assert len(h.session.sent(method="DeleteMessage")) == 1


@pytest.mark.parametrize(
    ("exc", "expect_status", "expect_text"),
    [
        (
            api_error(TelegramBadRequest, "Bad Request: message to delete not found"),
            "deleted",
            texts.DELETE_SUCCESS,
        ),
        (
            api_error(TelegramBadRequest, "Bad Request: message can't be deleted"),
            "published",
            texts.DELETE_FAILED,
        ),
        (
            api_error(TelegramBadRequest, "Bad Request: message can't be deleted for everyone"),
            "published",
            texts.DELETE_FAILED,
        ),
        (api_error(TelegramNetworkError, "timeout"), "published", texts.DELETE_UNCLEAR),
    ],
)
def test_delete_outcomes(qa, exc, expect_status, expect_text):
    h = qa
    pid = h.seed(uid=USER)
    h.session.script("DeleteMessage", exc)
    h.run(h.press(USER, f"dy:{pid}"))
    assert h.status_of(pid) == expect_status
    assert h.last_texts() == expect_text.format(number=pid)
    owner = h.rows("SELECT owner_hash FROM publications")[0][0]
    assert (owner is None) == (expect_status == "deleted")


def test_deleting_gossip_keeps_replies_manageable(qa):
    h = qa
    g = h.seed(uid=OTHER)
    r = h.seed(uid=USER, kind="reply", parent=g)
    h.ctx.db.mark_deleted(g, ("published",))
    assert h.status_of(r) == "published"
    h.run(h.press(USER, f"dy:{r}"))
    assert h.status_of(r) == "deleted"


# ---------------------------------------------------------------- reports and moderation
def test_report_flow_notifies_human_admins_once_without_identity(qa):
    h = qa
    pid = h.seed(uid=OTHER)
    h.make_admin(ADMIN)
    h.make_admin(ADMIN + 1)
    h.make_admin(ADMIN + 2, is_bot=True)
    h.session.script("SendMessage", api_error(TelegramNetworkError, "never"), chat_id=ADMIN)
    h.run(h.say(USER, f"/start p_{pid}"))
    h.run(h.press(USER, f"rp:{pid}"))
    assert h.dms(ADMIN + 1) and not h.dms(ADMIN + 2)
    blob = str(h.dms(ADMIN + 1)[0])
    assert str(USER) not in blob and str(OTHER) not in blob and not HEX64.search(blob)
    assert f"mo:d:{h.token}:{pid}" in blob and f"mo:x:{h.token}:{pid}" in blob
    h.run(h.press(USER, f"rp:{pid}"))
    assert last_alert(h)["text"] == texts.REPORT_ALREADY_ALERT
    h.run(h.press(OTHER, f"rp:{pid}"))
    assert len(h.dms(ADMIN + 1)) == 1  # second reporter: no re-notification
    h.run(h.say(ADMIN + 1, "/moderation"))
    assert "Скарг: 2" in h.dms(ADMIN + 1)[-1]["text"]


def test_report_notification_survives_failed_confirmation_dm(qa):
    """The reporter's confirmation DM failing must not swallow the admin notification."""
    h = qa
    pid = h.seed(uid=OTHER)
    h.make_admin(ADMIN)
    h.session.script("SendMessage", api_error(TelegramNetworkError, "blip"), chat_id=USER)
    h.run(h.press(USER, f"rp:{pid}"))
    assert count_reports(h) == 1
    assert h.dms(ADMIN), "admins never learn about a report whose confirmation DM failed"


def test_admin_delete_dismiss_and_no_rereport(qa):
    h = qa
    a, b = h.seed(uid=OTHER), h.seed(uid=OTHER)
    h.make_admin(ADMIN)
    for pid in (a, b):
        h.run(h.press(USER, f"rp:{pid}"))
    h.run(h.press(ADMIN, f"mo:x:{a}"))
    assert h.status_of(a) == "published"
    h.run(h.press(USER, f"rp:{a}"))  # same reporter cannot re-report after dismissal
    assert last_alert(h)["text"] == texts.REPORT_ALREADY_ALERT
    h.run(h.press(ADMIN, f"mo:d:{b}"))
    assert h.status_of(b) == "deleted"
    assert h.rows("SELECT count(*) FROM reports WHERE pub_id=?", b)[0][0] == 0
    h.run(h.press(ADMIN, f"mo:d:{b}"))  # second tap: nothing to do
    assert len(h.session.sent(method="DeleteMessage")) == 1
    h.run(h.press(USER, f"rp:{b}"))
    assert h.last_texts() == texts.REPORT_UNAVAILABLE


def test_unknown_publication_reportable_dismiss_only_and_no_delete(qa):
    h = qa
    pid = h.seed(uid=OTHER, status="unknown")
    h.make_admin(ADMIN)
    h.run(h.press(USER, f"rp:{pid}"))
    note = str(h.dms(ADMIN)[0]["reply_markup"])
    assert "mo:x:" in note and "mo:d:" not in note
    h.run(h.press(ADMIN, f"mo:d:{pid}"))  # crafted
    assert h.session.sent(method="DeleteMessage") == [] and h.status_of(pid) == "unknown"


def test_moderation_delete_not_found_is_success_and_failure_keeps_row(qa):
    h = qa
    a, b = h.seed(uid=OTHER), h.seed(uid=OTHER)
    h.make_admin(ADMIN)
    for pid in (a, b):
        h.run(h.press(USER, f"rp:{pid}"))
    gone = api_error(TelegramBadRequest, "Bad Request: message to delete not found")
    h.session.script("DeleteMessage", gone)
    h.session.script("DeleteMessage", api_error(TelegramNetworkError, "t"))
    h.run(h.press(ADMIN, f"mo:d:{a}"))
    h.run(h.press(ADMIN, f"mo:d:{b}"))
    assert (h.status_of(a), h.status_of(b)) == ("deleted", "published")


def test_report_daily_limit_and_own_post_report(qa):
    h = qa
    pids = [h.seed(uid=USER) for _ in range(12)]
    h.make_admin(ADMIN)
    for pid in pids:
        h.run(h.press(USER, f"rp:{pid}"))
    assert count_reports(h) == 10
    assert texts.REPORT_LIMIT.format(limit=10) == h.last_texts()
    h.clock.advance(86400)
    h.run(h.press(USER, f"rp:{pids[11]}"))
    assert count_reports(h) == 11


@pytest.mark.parametrize(
    "data",
    ["rp:", "rp:abc", "rp:-1", "rp:1234567890123", "mo:d:", "mo:q:1", "dl:", "dy:1x", "my:"]
    + ["my:-1", "my:12345", "dn", "zz:1"],
)
def test_malformed_callbacks_are_alerts_and_change_nothing(qa, data):
    h = qa
    h.seed(uid=USER)
    h.make_admin(ADMIN)
    before = h.rows("SELECT * FROM publications")
    h.run(h.press(USER, data))
    h.run(h.press(ADMIN, data))
    assert h.rows("SELECT * FROM publications") == before and count_reports(h) == 0


def test_stats_are_aggregate_published_only(qa):
    h = qa
    h.seed(uid=USER)
    h.seed(uid=OTHER, kind="reply", parent=1)
    for s in ("unknown", "failed", "deleted"):
        h.seed(uid=USER, status=s)
    h.seed(uid=USER, chat=-100999)
    h.run(h.say(USER, texts.BTN_STATS))
    want = texts.STATS.format(gossip_today=1, gossip_week=1, gossip_total=1, replies_total=1)
    want += "\n" + texts.STATS_FORMATS.format(confessions=0, polls=0)  # R69 extra totals
    assert h.last_texts() == want
