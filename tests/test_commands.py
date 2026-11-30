"""R55-R62: commands, navigation and the home button, via the real Dispatcher."""

from __future__ import annotations

import logging

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.methods import EditMessageText

from bot import drafts, logs, texts
from bot.__main__ import register_commands
from bot.limits import Throttle
from tests.conftest import GROUP, OTHER, USER, Harness

NAMES = [n for n, _ in texts.COMMANDS]
ACTIONS = ["start", "menu", "gossip", "mygossips", "stats", "rules", "privacy", "help"]
PAIRS = [
    ("gossip", texts.BTN_TELL),
    ("mygossips", texts.BTN_MY),
    ("stats", texts.BTN_STATS),
    ("help", texts.BTN_HELP),
]


def texts_of(h, uid=USER):
    return [p["text"] for p in h.dms(uid)]


def outgoing(h):
    return [(n, p) for n, p in h.session.calls if n != "GetMe"]


def buttons(payload):
    markup = payload.get("reply_markup") or {}
    return [b for row in markup.get("inline_keyboard", []) for b in row]


def alerts(h):
    return [p.get("text") for p in h.session.sent(method="AnswerCallbackQuery")]


def sending(h):
    h.ctx.drafts.get(USER).state = drafts.SENDING


# --- registration (R55) -------------------------------------------------------


def test_command_list_matches_requirement():
    assert NAMES == [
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
    ]
    assert dict(texts.COMMANDS)["start"] == "Запустити Пліткарку"
    assert dict(texts.COMMANDS)["privacy"] == "Анонімність та конфіденційність"
    assert dict(texts.COMMANDS)["cancel"] == "Скасувати поточну дію"


def test_registration_payload_and_scopes(h):
    h.run(register_commands(h.bot))
    names = [n for n, _ in h.session.calls]
    assert names == ["DeleteMyCommands", "DeleteMyCommands", "SetMyCommands"]
    first, second, third = (p for _, p in h.session.calls)
    assert "scope" not in first
    assert second["scope"] == {"type": "all_group_chats"}
    assert third["scope"] == {"type": "all_private_chats"}
    assert third["commands"] == [{"command": n, "description": d} for n, d in texts.COMMANDS]
    assert len(third["commands"]) == 12
    assert "moderation" not in [c["command"] for c in third["commands"]]


def test_registration_failures_are_non_fatal_and_type_only(h, capsys):
    logs.setup_logging()
    for method in ("DeleteMyCommands", "DeleteMyCommands", "SetMyCommands"):
        h.session.script(method, RuntimeError("secret-marker"))
    h.run(register_commands(h.bot))
    assert [n for n, _ in h.session.calls] == [
        "DeleteMyCommands",
        "DeleteMyCommands",
        "SetMyCommands",
    ]
    err = capsys.readouterr().err
    assert err.count("commands_failed exc=RuntimeError") == 3
    assert "secret-marker" not in err
    logging.getLogger().handlers.clear()


# --- one handler per trigger --------------------------------------------------


def test_exactly_one_handler_per_command_and_shared_with_button(h):
    handlers = h.dp.sub_routers[0].message.handlers
    by_name: dict[str, list] = {}
    for handler in handlers:
        for flt in handler.filters:
            if isinstance(flt.callback, Command):
                for name in flt.callback.commands:
                    by_name.setdefault(name, []).append(handler)
    for name in NAMES:
        assert len(by_name[name]) == 1, name
    for name, _ in PAIRS:
        callback = by_name[name][0].callback
        assert sum(1 for x in handlers if x.callback is callback) == 2, name


# --- chats ---------------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("suffix", ["", "@gossip_test_bot"])
def test_group_chats_ignored(h, name, suffix):
    h.run(h.say_group(USER, f"/{name}{suffix}"))
    assert not outgoing(h)


# --- command equals button (R56) ----------------------------------------------


@pytest.mark.parametrize(("name", "button"), PAIRS)
def test_command_equals_button(h, tmp_path, name, button):
    other = Harness(tmp_path / "other.db")
    h.run(h.say(USER, f"/{name}"))
    other.run(other.say(USER, button))
    assert outgoing(h) == outgoing(other)
    assert len(h.dms()) >= 1


@pytest.mark.parametrize("name", ["gossip", "mygossips", "stats", "rules", "privacy", "menu"])
def test_command_via_mention_works(h, name):
    h.run(h.say(USER, f"/{name}@gossip_test_bot"))
    assert len(h.dms()) == 1


def test_menu_rules_privacy_copy(h):
    h.run(h.say(USER, "/menu"))
    assert h.dms()[-1]["text"] == texts.MENU_TEXT
    assert h.dms()[-1]["reply_markup"]["is_persistent"] is True
    h.run(h.say(USER, "/rules"))
    assert texts.RULES in h.last_texts() and len(h.dms()) == 2
    h.run(h.say(USER, "/privacy"))
    assert h.last_texts() == texts.HELP_PRIVACY and len(h.dms()) == 3


def test_help_keeps_full_content(h):
    h.run(h.say(USER, "/help"))
    assert len(h.dms()) == len(texts.HELP_PARTS)


def test_start_payload_still_parsed(h):
    h.run(h.say(USER, "/start g"))
    assert texts.PROMPT_GOSSIP.split("\n")[0] in h.last_texts()
    assert h.ctx.drafts.get(USER) is not None


# --- gate (R58) ----------------------------------------------------------------


@pytest.mark.parametrize("name", ACTIONS)
def test_non_member_refused_once(h, name):
    h.session.members[USER] = "left"
    h.run(h.say(USER, f"/{name}"))
    assert texts_of(h) == [texts.NOT_MEMBER]
    assert "remove_keyboard" in h.dms()[0]["reply_markup"]


@pytest.mark.parametrize("name", ACTIONS)
def test_unavailable_refused_once(h, name):
    h.session.script("GetChatMember", RuntimeError("down"), GROUP)
    h.run(h.say(USER, f"/{name}"))
    assert texts_of(h) == [texts.MEMBERSHIP_UNAVAILABLE]


@pytest.mark.parametrize("name", ACTIONS)
def test_command_discards_ask_draft_with_one_notice(h, name):
    h.run(h.say(USER, texts.BTN_TELL))
    before = len(h.dms())
    h.run(h.say(USER, f"/{name}"))
    new = texts_of(h)[before:]
    assert new.count(texts.DRAFT_DISCARDED) == 1
    assert not any(t.startswith(texts.PREVIEW_HEADER) for t in new)
    assert (h.ctx.drafts.get(USER) is not None) == (name == "gossip")


@pytest.mark.parametrize("name", ACTIONS)
def test_command_discards_preview_draft_and_old_buttons_go_stale(h, name):
    h.run(h.draft())
    nonce = h.nonce()
    h.run(h.say(USER, f"/{name}"))
    assert texts_of(h).count(texts.DRAFT_DISCARDED) == 1
    h.run(h.press(USER, f"dr:ok:{nonce}"))
    assert h.group_posts() == []


@pytest.mark.parametrize("name", ACTIONS)
def test_command_refused_while_sending(h, name):
    h.run(h.say(USER, texts.BTN_TELL))
    sending(h)
    before = len(h.dms())
    h.run(h.say(USER, f"/{name}"))
    assert texts_of(h)[before:] == [texts.ALREADY_PUBLISHING]
    assert h.ctx.drafts.get(USER).state == drafts.SENDING


def test_command_is_not_draft_content(h):
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.say(USER, "/stats"))
    assert h.ctx.drafts.get(USER) is None
    assert h.session.sent(GROUP) == []


# --- /cancel (R59) ---------------------------------------------------------------


def test_cancel_ask_and_preview(h):
    h.run(h.say(USER, texts.BTN_TELL))
    before = len(h.dms())
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h)[before:] == [texts.CANCELLED]
    assert h.dms()[-1]["reply_markup"]["is_persistent"] is True
    assert h.ctx.drafts.get(USER) is None
    h.run(h.draft())
    before = len(h.dms())
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h)[before:] == [texts.CANCELLED]
    assert h.ctx.drafts.get(USER) is None


def test_cancel_sending_untouched(h):
    h.run(h.say(USER, texts.BTN_TELL))
    sending(h)
    before = len(h.dms())
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h)[before:] == [texts.ALREADY_PUBLISHING]
    assert h.ctx.drafts.get(USER).state == drafts.SENDING


def test_cancel_non_member_clears_draft(h):
    h.run(h.draft())
    h.session.members[USER] = "left"
    before = len(h.dms())
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h)[before:] == [texts.NOT_MEMBER]
    assert h.ctx.drafts.get(USER) is None


def test_cancel_unavailable_clears_draft_without_menu(h):
    h.run(h.draft())
    h.session.script("GetChatMember", RuntimeError("down"), GROUP)
    before = len(h.dms())
    h.run(h.say(USER, "/cancel"))
    new = h.dms()[before:]
    assert [p["text"] for p in new] == [texts.CANCELLED]
    assert "reply_markup" not in new[0]
    assert h.ctx.drafts.get(USER) is None


def test_cancel_without_draft(h):
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h) == [texts.NOTHING_TO_CANCEL]
    h.session.members[USER] = "left"
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h)[1:] == [texts.NOT_MEMBER]
    h.session.members[USER] = "member"
    h.session.script("GetChatMember", RuntimeError("down"), GROUP)
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h)[2:] == [texts.MEMBERSHIP_UNAVAILABLE]


def test_double_cancel_answers_once_each(h):
    h.run(h.draft())
    before = len(h.dms())
    h.run(h.say(USER, "/cancel"))
    h.run(h.say(USER, "/cancel"))
    assert texts_of(h)[before:] == [texts.CANCELLED, texts.NOTHING_TO_CANCEL]


# --- home button (R60) ----------------------------------------------------------


def test_home_member_no_draft(h):
    h.run(h.press(USER, "mn"))
    assert texts_of(h) == [texts.MENU_TEXT]
    assert h.dms()[0]["reply_markup"]["is_persistent"] is True
    assert alerts(h) == [None]


def test_home_discards_ask_and_preview_with_one_notice(h):
    for build in (lambda: h.say(USER, texts.BTN_TELL), lambda: h.draft()):
        h.run(build())
        before = len(h.dms())
        h.run(h.press(USER, "mn"))
        assert texts_of(h)[before:] == [texts.DRAFT_DISCARDED, texts.MENU_TEXT]
        assert h.ctx.drafts.get(USER) is None


def test_home_sending_untouched(h):
    h.run(h.say(USER, texts.BTN_TELL))
    sending(h)
    before = len(h.dms())
    h.run(h.press(USER, "mn"))
    assert len(h.dms()) == before
    assert alerts(h) == [texts.ALREADY_PUBLISHING_ALERT]
    assert h.ctx.drafts.get(USER).state == drafts.SENDING


def test_home_non_member(h):
    h.session.members[USER] = "left"
    h.run(h.press(USER, "mn"))
    assert h.dms() == [] and alerts(h) == [texts.NOT_MEMBER]


@pytest.mark.parametrize("data", ["mnx", "mn:1", "mn ", "mn\n", "MN", "mn0"])
def test_home_forged(h, data):
    h.run(h.say(USER, texts.BTN_TELL))
    before = len(h.dms())
    h.run(h.press(USER, data))
    if data.startswith("mn"):
        assert alerts(h) == [texts.STALE_BUTTON_ALERT]
    assert len(h.dms()) == before
    assert h.ctx.drafts.get(USER) is not None


def test_home_from_old_message_still_works(h):
    h.run(h.say(USER, "/stats"))
    h.clock.advance(5000)
    h.run(h.press(USER, "mn"))
    assert texts_of(h)[-1] == texts.MENU_TEXT


# --- keyboards and screens -------------------------------------------------------


def test_preview_keeps_exactly_three_buttons(h):
    h.run(h.draft())
    rows = h.dms()[-1]["reply_markup"]["inline_keyboard"]
    assert [b["text"] for b in rows[0]] == [texts.BTN_PUBLISH, texts.BTN_EDIT, texts.BTN_CANCEL]
    assert len(rows) == 2 and len(rows[1]) == 1  # R66: one extra row, the disappearing button


def test_list_pagination_and_delete_confirmation_via_commands(h):
    ids = [h.seed() for _ in range(12)]
    h.run(h.say(USER, "/mygossips"))
    first = h.dms()[-1]
    data = [b["callback_data"] for b in buttons(first)]
    assert data[:10] == [f"dl:{h.token}:{i}" for i in reversed(ids[2:])]
    assert f"my:{h.token}:1" in data and data[-1] == "mn"
    h.run(h.press(USER, "my:1"))
    page = h.session.sent(USER, method="EditMessageText")[-1]
    assert h.dms()[-1] is first  # paging edits in place, no extra message
    assert [b["callback_data"] for b in buttons(page)][-2:] == [f"my:{h.token}:0", "mn"]
    h.run(h.press(USER, f"dl:{ids[0]}"))
    confirm = h.dms()[-1]
    assert [b["callback_data"] for b in buttons(confirm)] == [
        f"dy:{h.token}:{ids[0]}",
        f"dn:{h.token}:{ids[0]}",
        "mn",
    ]
    assert h.status_of(ids[0]) == "published"
    h.run(h.press(USER, f"dy:{ids[0]}"))
    assert h.status_of(ids[0]) == "deleted"
    assert [b["callback_data"] for b in buttons(h.dms()[-1])] == ["mn"]


def test_empty_list_has_home(h):
    h.run(h.say(USER, "/mygossips"))
    assert [b["callback_data"] for b in buttons(h.dms()[-1])] == ["mn"]


def test_report_result_has_home(h):
    pub = h.seed(uid=OTHER)
    h.run(h.say(USER, f"/start p_{pub}"))
    h.run(h.press(USER, f"rp:{pub}"))
    assert h.last_texts() == texts.REPORT_SUCCESS.format(number=pub)
    assert [b["callback_data"] for b in buttons(h.dms()[-1])] == ["mn"]


# --- throttle sweep ---------------------------------------------------------------


def test_throttle_prune_drops_idle_keeps_drained():
    t = Throttle()
    t.allow(1, 0.0)
    for _ in range(25):
        t.allow(2, 0.0)
    t.prune(1.0)
    assert len(t) == 1
    t.prune(1000.0)
    assert len(t) == 0


def test_paging_sends_new_message_only_if_edit_is_impossible(h):
    for _ in range(12):
        h.seed()
    edit = EditMessageText(text="x")
    h.run(h.say(USER, "/mygossips"))
    sent = len(h.dms())
    h.session.script("EditMessageText", TelegramBadRequest(edit, "message is not modified"))
    h.run(h.press(USER, "my:0"))
    assert len(h.dms()) == sent
    h.session.script("EditMessageText", TelegramBadRequest(edit, "message can't be edited"))
    h.run(h.press(USER, "my:1"))
    assert len(h.dms()) == sent + 1
