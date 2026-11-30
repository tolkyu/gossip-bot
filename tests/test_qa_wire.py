# ruff: noqa: F811
"""QA: FakeSession fidelity. Requests go through the REAL AiohttpSession.build_form_data and
replies through the REAL BaseSession.check_response, so serialization and error mapping are
exercised exactly as aiogram does on the wire (no network)."""

from __future__ import annotations

import json

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties

from bot import texts
from tests.conftest import GROUP, OTHER, USER
from tests.test_qa_support import HttpReply, wire  # noqa: F401

ADMIN = 777000111
SENDS = ("SendMessage", "SendPhoto", "SendVideo")


def err(status: int, description: str, **params) -> HttpReply:
    body = {"ok": False, "error_code": status, "description": description}
    if params:
        body["parameters"] = params
    return HttpReply(status, body)


# ---------------------------------------------------------------- serialization
def test_wire_payload_never_carries_parse_mode_or_entities_even_with_html_default(wire):
    h = wire
    h.bot = Bot(
        "123456:TESTTOKEN",
        session=h.session,
        default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=False),
    )
    h.make_admin(ADMIN)
    h.run(h.say(USER, "/start"))
    h.run(h.publish("<b>bold</b> *x* [l](http://e.x) @u"))
    h.clock.advance(61)
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.photo(USER, "<i>c</i>", has_media_spoiler=True))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    h.clock.advance(61)
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.video(USER, "v"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    h.clock.advance(61)
    h.run(h.say(OTHER, "/start r_1"))
    h.run(h.say(OTHER, "reply"))
    h.run(h.press(OTHER, f"dr:ok:{h.nonce(OTHER)}"))
    h.run(h.press(OTHER, "rp:1"))
    h.run(h.say(USER, texts.BTN_MY))
    h.run(h.say(ADMIN, "/moderation"))
    h.run(h.press(ADMIN, "mo:x:1"))
    assert any(n == "SendPhoto" for n, _ in h.session.wire)
    for name, fields in h.session.wire:
        for banned in ("parse_mode", "entities", "caption_entities", "protect_content"):
            assert banned not in fields, f"{name} serialized {banned}"
        if "reply_parameters" in fields:
            assert "quote_parse_mode" in fields["reply_parameters"]  # Default("parse_mode") leak
        if name in SENDS:
            assert "link_preview_options" in fields or name != "SendMessage"
            if name == "SendMessage":
                assert json.loads(fields["link_preview_options"]) == {"is_disabled": True}
    group_posts = [(n, f) for n, f in h.session.wire if n in SENDS and f["chat_id"] == str(GROUP)]
    assert [n for n, _ in group_posts] == ["SendMessage", "SendPhoto", "SendVideo", "SendMessage"]
    assert "has_spoiler" in group_posts[1][1] and group_posts[1][1]["has_spoiler"] == "true"
    assert "has_spoiler" not in group_posts[2][1]
    reply = group_posts[3][1]
    reply_params = json.loads(reply["reply_parameters"])
    assert reply_params["allow_sending_without_reply"] is False
    assert (
        reply_params["message_id"] == h.rows("SELECT message_id FROM publications WHERE id=1")[0][0]
    )
    assert "reply_parameters" not in group_posts[0][1]
    assert group_posts[0][1]["text"].count("<b>bold</b>") == 1  # literal, not rendered


def test_production_bot_defaults_are_parse_mode_none_so_reply_quote_mode_is_not_sent(wire):
    """ReplyParameters.quote_parse_mode falls back to the Bot default: it must be None in prod."""
    from bot.__main__ import make_bot

    h = wire
    assert make_bot(h.settings).default.parse_mode is None
    h.bot = Bot(
        "123456:TESTTOKEN", session=h.session, default=DefaultBotProperties(parse_mode=None)
    )
    parent = h.seed(uid=OTHER)
    h.run(h.say(USER, f"/start r_{parent}"))
    h.run(h.say(USER, "r"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    sent = h.session.wire_of("SendMessage", GROUP)[0]
    assert "quote_parse_mode" not in sent["reply_parameters"]


def test_wire_buttons_are_urls_or_short_callback_data(wire):
    h = wire
    h.run(h.publish("x"))
    for _name, fields in h.session.wire:
        markup = fields.get("reply_markup")
        if not markup:
            continue
        data = json.loads(markup)
        for row in data.get("inline_keyboard", []):
            for button in row:
                assert ("url" in button) != ("callback_data" in button)
                assert len(button.get("callback_data", "").encode()) <= 64


def test_real_response_parsing_roundtrip_published_row(wire):
    h = wire
    h.run(h.publish("x"))
    mid = h.rows("SELECT message_id FROM publications")[0][0]
    assert isinstance(mid, int) and mid > 1000 and h.count("published") == 1


# ---------------------------------------------------------------- real error mapping, publish
PUBLISH_CASES = [
    ("429", err(429, "Too Many Requests: retry after 5", retry_after=5), "failed"),
    ("400", err(400, "Bad Request: chat not found"), "failed"),
    ("400-long", err(400, "Bad Request: message is too long"), "failed"),
    ("403", err(403, "Forbidden: bot was kicked from the supergroup chat"), "failed"),
    ("404", err(404, "Not Found"), "failed"),
    ("401", err(401, "Unauthorized"), "failed"),
    ("413", err(413, "Request Entity Too Large"), "failed"),
    (
        "migrate",
        err(400, "Bad Request: group chat was upgraded", migrate_to_chat_id=-100555),
        "failed",
    ),
    ("500", err(500, "Internal Server Error"), "unknown"),
    ("502", err(502, "Bad Gateway"), "unknown"),
    ("504", err(504, "Gateway Timeout"), "unknown"),
    ("409", err(409, "Conflict: terminated by other getUpdates request"), "unknown"),
]


@pytest.mark.parametrize(
    ("label", "reply", "status"), PUBLISH_CASES, ids=[c[0] for c in PUBLISH_CASES]
)
def test_publish_error_mapping_through_real_check_response(wire, label, reply, status):
    h = wire
    h.run(h.draft("x"))
    nonce = h.nonce()
    h.session.http["SendMessage"].append(reply)
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.rows("SELECT status, owner_hash FROM publications") == [(status, None)]
    assert h.count("pending") == 0
    assert h.quota_total() == (1 if status == "unknown" else 0)
    assert h.drafts_in("sending") == []
    assert (h.ctx.drafts.get(USER) is None) == (status == "unknown")


@pytest.mark.parametrize("body", ["<html>502 Bad Gateway</html>", "", "{", '{"ok": true}'])
@pytest.mark.parametrize("status", [200, 502])
def test_undecodable_group_reply_is_ambiguous_unknown(wire, body, status):
    h = wire
    h.run(h.draft("x"))
    nonce = h.nonce()
    original = h.session.check_response

    def poisoned(bot, method, code, content):
        if type(method).__name__ == "SendMessage" and method.chat_id == GROUP:
            return original(bot, method, status, body)
        return original(bot, method, code, content)

    h.session.check_response = poisoned
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.rows("SELECT status, owner_hash FROM publications") == [("unknown", None)]
    assert h.last_texts() == texts.PUBLISH_UNKNOWN


def test_reply_target_missing_real_message_text_marks_parent_deleted(wire):
    h = wire
    parent = h.seed(uid=OTHER)
    h.run(h.say(USER, f"/start r_{parent}"))
    h.run(h.say(USER, "r"))
    h.session.http["SendMessage"].append(err(400, "Bad Request: message to be replied not found"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.status_of(parent) == "deleted" and h.last_texts() == texts.PARENT_GONE
    assert h.quota_total() == 0


# ---------------------------------------------------------------- real error mapping, membership
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (err(400, "Bad Request: user not found"), texts.NOT_MEMBER),
        (err(400, "Bad Request: PARTICIPANT_ID_INVALID"), texts.NOT_MEMBER),
        (err(400, "Bad Request: chat not found"), texts.MEMBERSHIP_UNAVAILABLE),
        (err(400, "Bad Request: member list is inaccessible"), texts.MEMBERSHIP_UNAVAILABLE),
        (
            err(403, "Forbidden: bot is not a member of the supergroup chat"),
            texts.MEMBERSHIP_UNAVAILABLE,
        ),
        (err(429, "Too Many Requests", retry_after=3), texts.MEMBERSHIP_UNAVAILABLE),
        (err(500, "Internal Server Error"), texts.MEMBERSHIP_UNAVAILABLE),
        (err(502, "Bad Gateway"), texts.MEMBERSHIP_UNAVAILABLE),
    ],
)
def test_membership_error_mapping_is_fail_closed(wire, reply, expected):
    h = wire
    h.session.http["GetChatMember"].append(reply)
    h.run(h.say(USER, "/start"))
    last = h.dms()[-1]
    assert last["text"] == expected and "keyboard" not in (last.get("reply_markup") or {})


# ---------------------------------------------------------------- real error mapping, delete
@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (err(400, "Bad Request: message to delete not found"), "deleted"),
        (err(400, "Bad Request: message can't be deleted"), "published"),
        (err(400, "Bad Request: message can't be deleted for everyone"), "published"),
        (err(403, "Forbidden: bot is not a member of the supergroup chat"), "published"),
        (err(429, "Too Many Requests", retry_after=3), "published"),
        (err(502, "Bad Gateway"), "published"),
        (err(400, "Bad Request: group chat was upgraded", migrate_to_chat_id=-100555), "published"),
    ],
)
def test_delete_error_mapping_through_real_check_response(wire, reply, status):
    h = wire
    pid = h.seed(uid=USER)
    h.session.http["DeleteMessage"].append(reply)
    h.run(h.press(USER, f"dy:{pid}"))
    assert h.status_of(pid) == status
    assert h.last_texts() != texts.UNEXPECTED_ERROR


def test_migration_during_delete_moves_the_group_and_publishing_continues(wire):
    h = wire
    pid = h.seed(uid=USER)
    h.session.http["DeleteMessage"].append(
        err(400, "Bad Request: group chat was upgraded", migrate_to_chat_id=-100555)
    )
    h.run(h.press(USER, f"dy:{pid}"))
    assert not h.rt.halted and h.group_chat() == -100555  # R80
    h.run(h.draft("x"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.session.sent(GROUP) == [] and len(h.session.sent(-100555)) == 1


def test_fake_session_and_wire_session_agree_on_group_post_content(wire, tmp_path):
    """The recorded FakeSession view and the real serialized view describe the same post."""
    h = wire
    h.run(h.publish("same text"))
    fake = h.session.sent(GROUP)[0]
    real = h.session.wire_of("SendMessage", GROUP)[0]
    assert fake["text"] == real["text"] and str(fake["chat_id"]) == real["chat_id"]
    assert json.loads(real["reply_markup"]) == fake["reply_markup"]
