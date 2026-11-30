# ruff: noqa: F811
"""QA, release 1.1 (R63-R69), written against the requirements, not against the developer tests.

Covers: poll parsing, the real wire payload of sendPoll, Telegram length limits with the TTL
line, TTL button races, fault injection at every API call, the disappearing-post worker
(starvation, races, restart, clock), delete_at hygiene (also on disk), schema migration,
reports/replies/ownership/statistics for every format and five monkeypatch mutation checks.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
import textwrap
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

from bot import content, drafts, handlers, limits, texts
from bot.__main__ import amain
from bot.content import Content, Reject, parse_poll, render, utf16_len
from bot.db import MIGRATION_1_2, SCHEMA_V1, Database, SchemaError
from tests.conftest import ENV, GROUP, OTHER, USER, WALL0
from tests.test_qa_faults import feed_safely
from tests.test_qa_support import (  # noqa: F401
    FAULTS,
    FaultSession,
    QAHarness,
    logbuf,
    qa,
    wire,
)

ROOT = Path(__file__).resolve().parent.parent
ADMIN = 777000111
BIG = 999_999_999_999  # twelve digits
KYIV = ZoneInfo("Europe/Kyiv")
NL = chr(10)
ZWSP = chr(0x200B)
CANT_DELETE = "Bad Request: message can't be deleted"
NOT_FOUND = "Bad Request: message to delete not found"


# ------------------------------------------------------------------------------ helpers
def msg(text=None, **kw):
    return SimpleNamespace(text=text, forward_origin=None, poll=None, **kw)


def epoch(y, mo, d, hh=0, mm=0, tz=KYIV) -> int:
    return int(datetime(y, mo, d, hh, mm, tzinfo=tz).timestamp())


def reason(result) -> str:
    assert isinstance(result, Reject), result
    return result.reason


def fresh_nonce(h, uid=USER, action="ok") -> str:
    d = h.ctx.drafts.get(uid)
    return d.nonce if d else "0" * 8


def alerts(h):
    return [p.get("text") for p in h.session.sent(method="AnswerCallbackQuery")]


def bot_calls(h, name, chat=None):
    return h.session.sent(chat, method=name)


def row(h, pub_id):
    return h.rows(
        "SELECT status, format, kind, delete_at, owner_hash FROM publications WHERE id=?", pub_id
    )[0]


def pubs(h):
    return h.rows("SELECT id, status, format, kind, delete_at, owner_hash FROM publications")


async def preview(h, cmd="/gossip", text="привіт", uid=USER):
    await h.say(uid, cmd)
    await h.say(uid, text)


async def tt(h, times=1, uid=USER):
    for _ in range(times):
        await h.press(uid, f"dr:tt:{fresh_nonce(h, uid)}")


async def ok(h, uid=USER):
    await h.press(uid, f"dr:ok:{fresh_nonce(h, uid)}")


def group_texts(h):
    return [p["text"] for p in h.group_posts()]


class SelectiveSession(FaultSession):
    """DeleteMessage fails (definite, not found excluded) for message ids in ``failing``."""

    def __init__(self) -> None:
        super().__init__()
        self.failing: set[int] = set()
        self.attempts: dict[int, int] = defaultdict(int)

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        if type(method).__name__ == "DeleteMessage":
            self.attempts[method.message_id] += 1
            if method.message_id in self.failing:
                self.calls.append(("DeleteMessage", {"chat_id": method.chat_id}))
                raise TelegramBadRequest(method=method, message=CANT_DELETE)
        return await super().make_request(bot, method, timeout)


def bad_exc(m, text=CANT_DELETE):
    return TelegramBadRequest(method=m, message=text)


# ============================================================ poll parsing (R65)
def test_poll_crlf_blank_whitespace_and_nbsp_lines_are_skipped():
    raw = "\r\n  Куди йдемо?  \r\n\r\n\t\r\n Кіно\r\n \r\nТеатр \r\n\r\n"
    c = parse_poll(msg(raw))
    assert isinstance(c, Content) and c.kind == "poll"
    assert c.text == "Куди йдемо?" and c.options == ("Кіно", "Театр")


@pytest.mark.parametrize("n", [0, 1, 11, 12, 30])
def test_poll_option_count_outside_2_to_10_is_rejected_with_actual_number(n):
    text = "Питання\n" + "\n".join(f"варіант {i}" for i in range(n))
    assert str(n) in reason(parse_poll(msg(text)))


@pytest.mark.parametrize("n", [2, 10])
def test_poll_option_count_boundaries_accepted(n):
    text = "Питання\n" + "\n".join(f"варіант {i}" for i in range(n))
    assert len(parse_poll(msg(text)).options) == n


@pytest.mark.parametrize("blank", ["", " ", "\n\n", "\r\n \t \r\n", "  "])
def test_poll_blank_message_is_empty_content(blank):
    assert reason(parse_poll(msg(blank))) == texts.EMPTY_CONTENT


@pytest.mark.parametrize(
    ("question", "options", "good"),
    [
        ("😀" * 100, ["a", "b"], True),
        ("😀" * 101, ["a", "b"], False),
        ("a" * 200, ["a", "b"], True),
        ("a" * 201, ["a", "b"], False),
        ("👨‍👩‍👧‍👦" * 18, ["a", "b"], True),  # 11 UTF-16 units each: 198
        ("👨‍👩‍👧‍👦" * 19, ["a", "b"], False),  # 209
        ("q", ["😀" * 50, "b"], True),
        ("q", ["😀" * 51, "b"], False),
        ("q", ["я" * 100, "b"], True),
        ("q", ["я" * 101, "b"], False),
        ("q", ["a", "𝒜" * 51], False),  # astral math letter: 2 units
    ],
)
def test_poll_limits_are_utf16_at_the_exact_boundary(question, options, good):
    result = parse_poll(msg("\n".join([question, *options])))
    assert isinstance(result, Content) is good, result
    if good:  # prefix + ttl line + twelve digit id still inside Telegram's 300 (R65, R66)
        for ttl in (0, 1, 6, 24):
            assert utf16_len(render(result, "", BIG, None, "gossip", ttl)) <= 300
            assert all(utf16_len(o) <= 100 for o in result.options)


@pytest.mark.parametrize(
    "a, b",
    [("Так", "так"), ("ß", "SS"), ("Да", "ДА"), ("a", "a "), ("ǅ", "ǆ"), ("Σ", "ς")],
)
def test_poll_duplicate_options_are_casefolded_and_stripped(a, b):
    assert reason(parse_poll(msg(f"q\n{a}\n{b}\nзовсім інше"))) == texts.POLL_DUPLICATE


def test_poll_question_equal_to_an_option_is_not_a_duplicate():
    assert parse_poll(msg("Так\nТак\nНі")).options == ("Так", "Ні")


@pytest.mark.parametrize("bad_kind", ["forward_origin", "poll"])
def test_poll_forwarded_or_native_poll_is_rejected_even_with_text(bad_kind):
    m = msg("q\na\nb")
    setattr(m, bad_kind, object())
    assert reason(parse_poll(m)) == texts.POLL_UNSUPPORTED


def test_poll_photo_or_caption_only_message_is_rejected():
    assert reason(parse_poll(msg(None, caption="q\na\nb"))) == texts.POLL_UNSUPPORTED


def test_poll_invisible_only_lines_must_not_become_question_or_options():
    """DEFECT (low): U+200B/U+2060/U+FEFF survive str.strip(), so an invisible line is accepted
    as a poll option or question; Telegram rejects an empty option and the send then fails."""
    for ghost in ("​", "⁠", "﻿", "​​"):
        assert isinstance(parse_poll(msg(f"q\n{ghost}\nb")), Reject), repr(ghost)
        assert isinstance(parse_poll(msg(f"{ghost}\na\nb")), Reject), repr(ghost)


def test_poll_visually_identical_options_are_duplicates():
    """DEFECT (low): casefold alone lets NFD/NFC and zero-width variants through."""
    zero_width = "q" + NL + "da" + NL + "da" + ZWSP
    nfd = "q" + NL + "\u00e9" + NL + "e\u0301"
    assert isinstance(parse_poll(msg(zero_width)), Reject)
    assert isinstance(parse_poll(msg(nfd)), Reject)


def test_poll_commands_and_menu_labels_as_lines(h):
    async def go():
        await h.say(USER, "/poll")
        await h.say(USER, f"Q\n{texts.BTN_TELL}\n/cancel\n/help")  # not at the start: options
        assert h.ctx.drafts.get(USER).state == drafts.PREVIEW
        assert texts.DRAFT_DISCARDED not in [p["text"] for p in h.dms()]
        await ok(h)

    h.run(go())
    polls = bot_calls(h, "SendPoll", GROUP)
    assert [o["text"] for o in polls[0]["options"]] == [texts.BTN_TELL, "/cancel", "/help"]
    assert not bot_calls(h, "SendMessage", GROUP)


def test_poll_draft_first_line_command_or_menu_label_acts_as_navigation(h):
    async def go():
        await h.say(USER, "/poll")
        await h.say(USER, "/cancel\nA\nB")
        assert h.ctx.drafts.get(USER) is None
        await h.say(USER, "/poll")
        before = len(h.dms())
        await h.say(USER, texts.BTN_POLL)  # menu label alone restarts, one discard notice
        sent = [p["text"] for p in h.dms()[before:]]
        assert sent.count(texts.DRAFT_DISCARDED) == 1
        assert h.ctx.drafts.get(USER).state == drafts.ASK
        await h.say(USER, f"{texts.BTN_TELL}\nA\nB")  # label + lines is just a question
        assert h.ctx.drafts.get(USER).content.text == texts.BTN_TELL

    h.run(go())
    assert not h.session.sent(GROUP, method="SendPoll") and not h.group_posts()


# ============================================================ wire payload (R65)
def test_sendpoll_wire_payload_is_plain_anonymous_single_answer_even_with_html_default(wire):
    h = wire
    h.bot = Bot(
        "123456:TESTTOKEN",
        session=h.session,
        default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=False),
    )

    async def go():
        await preview(h, "/poll", "<b>Q</b> *x* @name\nA <i>\nB & [l](http://x)\nhttps://t.me/x")
        await tt(h, 2)
        await ok(h)

    h.run(go())
    (f,) = h.session.wire_of("SendPoll")
    assert f["chat_id"] == str(GROUP)
    assert f["question"] == "🗳 Опитування №001\n<b>Q</b> *x* @name\n⏳ Має зникнути через ≈6 год"
    opts = json.loads(f["options"])
    assert opts == [{"text": "A <i>"}, {"text": "B & [l](http://x)"}, {"text": "https://t.me/x"}]
    assert (f["is_anonymous"], f["type"], f["allows_multiple_answers"]) == (
        "true",
        "regular",
        "false",
    )
    banned = ("question_parse_mode", "question_entities", "explanation", "open_period")
    banned += ("close_date", "correct_option_id", "protect_content", "reply_parameters")
    assert not [k for k in banned if k in f], f
    kb = json.loads(f["reply_markup"])["inline_keyboard"]
    assert all("url" in b for r in kb for b in r)
    assert not [w for w in h.session.wire_of("SendPoll") if w["chat_id"] != str(GROUP)]
    assert h.session.wire_of("SendMessage", USER)  # preview and keyboard went as text


def test_ttl_keyboard_edit_on_the_wire(wire):
    h = wire
    h.run(preview(h))
    h.run(tt(h))
    (f,) = h.session.wire_of("EditMessageReplyMarkup")
    kb = json.loads(f["reply_markup"])["inline_keyboard"]
    assert [b["text"] for b in kb[1]] == ["⏳ 1 год"] and len(kb[0]) == 3
    assert "inline_message_id" not in f
    assert all(len(b["callback_data"].encode()) <= 64 for r in kb for b in r)


# ============================================================ lengths with the TTL line
@pytest.mark.parametrize("ttl", [0, 1, 6, 24])
def test_every_format_fits_telegram_limits_with_ttl_and_twelve_digit_ids(ttl):
    cap = "😀" * 400  # 800 UTF-16 units = CAPTION_LIMIT
    txt = "😀" * 1750  # 3500 units = TEXT_LIMIT
    for intro in texts.INTROS:
        for body, limit in ((cap, 1024), (txt, 4096), ("", 1024)):
            kind = "photo" if limit == 1024 else "text"
            for fmt, parent in (("gossip", None), ("confession", None), ("gossip", BIG)):
                c = Content(kind, body, "f")
                out = render(c, intro, BIG, parent, fmt, ttl)
                assert utf16_len(out) <= limit, (fmt, parent, ttl, utf16_len(out))
                assert out.count("⏳") == (1 if ttl else 0)
                if ttl:
                    assert out.endswith(texts.TTL_LINE.format(label=texts.TTL_LABELS[ttl]))
    poll = Content("poll", "😀" * 100, options=("a", "b"))
    out = render(poll, "", BIG, None, "poll", ttl)
    assert utf16_len(out) <= 300 and out.count("\n") == (2 if ttl else 1)


@pytest.mark.parametrize("start", ["/gossip", "/confess"])
def test_published_photo_caption_and_text_at_the_limit_with_ttl_line(qa, start):
    h = qa

    async def go():
        await h.say(USER, start)
        await h.photo(USER, "😀" * 400)
        await tt(h, 3)
        await ok(h)
        h.clock.advance(61)
        await h.say(USER, start)
        await h.say(USER, "😀" * 1750)
        await tt(h, 3)
        await ok(h)

    h.run(go())
    (photo,) = bot_calls(h, "SendPhoto", GROUP)
    (text,) = bot_calls(h, "SendMessage", GROUP)
    assert utf16_len(photo["caption"]) <= 1024 and photo["caption"].endswith(
        "⏳ Має зникнути через ≈24 год"
    )
    assert utf16_len(text["text"]) <= 4096 and text["text"].endswith(
        "⏳ Має зникнути через ≈24 год"
    )


def test_media_only_confession_has_frame_and_ttl_line_without_blank_gaps(qa):
    h = qa

    async def go():
        await h.say(USER, "/confess")
        await h.photo(USER)
        await tt(h)
        await ok(h)

    h.run(go())
    cap = bot_calls(h, "SendPhoto", GROUP)[0]["caption"]
    assert cap.startswith("🕯 Сповідь №001") and "\n\n\n" not in cap and "{" not in cap
    assert cap.endswith("\n\n⏳ Має зникнути через ≈1 год")


# ============================================================ preview keyboard and TTL races (R66)
@pytest.mark.parametrize("cmd", ["/gossip", "/confess", "/poll"])
def test_preview_keyboard_has_three_buttons_plus_one_cycling_row(qa, cmd):
    h = qa
    text = "Q\nA\nB" if cmd == "/poll" else "x"
    h.run(preview(h, cmd, text))
    kb = h.dms()[-1]["reply_markup"]["inline_keyboard"]
    assert [len(r) for r in kb] == [3, 1]
    assert [b["text"] for b in kb[0]] == [texts.BTN_PUBLISH, texts.BTN_EDIT, texts.BTN_CANCEL]
    seen = [kb[1][0]["text"]]
    nonces = {fresh_nonce(h)}
    for _ in range(4):
        h.run(tt(h))
        seen.append(h.session.sent(method="EditMessageReplyMarkup")[-1]["reply_markup"]
                    ["inline_keyboard"][1][0]["text"])  # fmt: skip
        nonces.add(fresh_nonce(h))
    assert seen == ["⏳ Не зникає", "⏳ 1 год", "⏳ 6 год", "⏳ 24 год", "⏳ Не зникає"]
    assert len(nonces) == 5  # every press rotates the nonce


def test_ttl_four_presses_return_to_never_and_publish_without_deadline(qa):
    h = qa

    async def go():
        await preview(h)
        await tt(h, 4)
        await ok(h)

    h.run(go())
    assert "⏳" not in group_texts(h)[0]
    assert row(h, 1)[3] is None


def test_ttl_stale_and_replayed_nonce_never_changes_the_draft(qa):
    h = qa

    async def go():
        await preview(h)
        old = fresh_nonce(h)
        await h.press(USER, f"dr:tt:{old}")
        n_alerts = len(alerts(h))
        await h.press(USER, f"dr:tt:{old}")  # replay
        await h.press(USER, f"dr:ok:{old}")  # publish with the pre-press nonce
        await h.press(USER, f"dr:cx:{old}")
        await h.press(USER, f"dr:ed:{old}")
        assert alerts(h)[n_alerts:] == [texts.STALE_BUTTON_ALERT] * 4
        assert h.ctx.drafts.get(USER).ttl == 1 and h.ctx.drafts.get(USER).state == drafts.PREVIEW
        await ok(h)

    h.run(go())
    assert len(h.group_posts()) == 1 and group_texts(h)[0].endswith("⏳ Має зникнути через ≈1 год")
    assert row(h, 1)[3] == limits.delete_at_for(WALL0, 1)


def test_ttl_survives_edit_and_is_applied_to_the_new_content(qa):
    h = qa

    async def go():
        await preview(h)
        await tt(h, 2)
        await h.press(USER, f"dr:ed:{fresh_nonce(h)}")
        await h.press(USER, f"dr:tt:{fresh_nonce(h)}")  # ASK state: stale
        assert h.ctx.drafts.get(USER).ttl == 6
        await h.say(USER, "нове")
        kb = h.dms()[-1]["reply_markup"]["inline_keyboard"]
        assert kb[1][0]["text"] == "⏳ 6 год"
        await ok(h)

    h.run(go())
    assert "нове" in group_texts(h)[0] and group_texts(h)[0].endswith("6 год")


@pytest.mark.parametrize("order", ["ok_first", "tt_first"])
def test_ttl_press_racing_publish_is_consistent(qa, order):
    h = qa

    async def go():
        await preview(h)
        n = fresh_nonce(h)
        a, b = h.press(USER, f"dr:ok:{n}"), h.press(USER, f"dr:tt:{n}")
        await asyncio.gather(*((a, b) if order == "ok_first" else (b, a)))

    h.run(go())
    if order == "ok_first":  # claimed synchronously: the tt press is refused, nothing leaks
        assert len(h.group_posts()) == 1 and "⏳" not in group_texts(h)[0]
        assert row(h, 1)[3] is None
        # tt is refused (SENDING) or finds the consumed draft, depending on scheduling
        assert set(alerts(h)) & {texts.ALREADY_PUBLISHING_ALERT, texts.DRAFT_EXPIRED_ALERT}
    else:  # nonce rotated first: the old ok is stale and no post exists
        assert not h.group_posts() and h.count("published") == 0
        assert h.ctx.drafts.get(USER).ttl == 1 and texts.STALE_BUTTON_ALERT in alerts(h)
    assert texts.UNEXPECTED_ERROR not in [p["text"] for p in h.dms()]


@pytest.mark.parametrize("first", ["cx", "ed"])
@pytest.mark.parametrize("tt_first", [True, False])
def test_ttl_press_racing_cancel_or_edit_does_not_crash(qa, first, tt_first):
    h = qa

    async def go():
        await preview(h)
        n = fresh_nonce(h)
        a, b = h.press(USER, f"dr:{first}:{n}"), h.press(USER, f"dr:tt:{n}")
        await asyncio.gather(*((b, a) if tt_first else (a, b)))

    h.run(go())
    assert not h.group_posts() and h.count("pending") == 0
    assert texts.UNEXPECTED_ERROR not in [p["text"] for p in h.dms()]
    d = h.ctx.drafts.get(USER)
    if first == "cx" and not tt_first:
        assert d is None
    else:  # the cancel/edit press carried a nonce the tt press had already rotated: stale
        assert d is not None and d.state != drafts.SENDING


def test_ttl_press_while_the_send_is_blocked_is_refused_and_row_matches_text(qa):
    h = qa
    gate = asyncio.Event()
    h.session.script("SendMessage", gate, chat_id=GROUP)

    async def go():
        await preview(h)
        n = fresh_nonce(h)
        task = asyncio.create_task(h.press(USER, f"dr:ok:{n}"))
        for _ in range(50):
            await asyncio.sleep(0)
        await h.press(USER, f"dr:tt:{n}")
        await h.press(USER, f"dr:tt:{h.ctx.drafts.get(USER).nonce}")
        gate.set()
        await task

    h.run(go())
    assert texts.ALREADY_PUBLISHING_ALERT in alerts(h)
    assert row(h, 1)[3] is None and "⏳" not in group_texts(h)[0]


def test_reply_preview_also_has_the_ttl_row_and_publishes_the_deadline(qa):
    h = qa
    parent = h.seed(uid=OTHER, fmt="poll")

    async def go():
        await h.say(USER, f"/start r_{parent}")
        await h.say(USER, "відповідь")
        assert len(h.dms()[-1]["reply_markup"]["inline_keyboard"]) == 2
        await tt(h, 3)
        await ok(h)

    h.run(go())
    r = h.rows("SELECT format, kind, parent_id, delete_at FROM publications WHERE id=2")[0]
    assert r[:3] == ("gossip", "reply", parent) and r[3] == limits.delete_at_for(WALL0, 24)
    assert group_texts(h)[0].endswith("⏳ Має зникнути через ≈24 год")


# ============================================================ fault injection (8 kinds)
FLOWS = ("poll", "confession_photo", "reply")


async def run_flow(h, flow):
    if flow == "poll":
        await feed_safely(preview(h, "/poll", "Q?\nA\nB"))
    elif flow == "confession_photo":
        await feed_safely(h.say(USER, "/confess"))
        await feed_safely(h.photo(USER, "cap"))
    else:
        await feed_safely(h.say(USER, "/start r_1"))
        await feed_safely(h.say(USER, "answer"))
    await feed_safely(h.press(USER, f"dr:tt:{fresh_nonce(h)}"))
    await feed_safely(h.press(USER, f"dr:tt:{fresh_nonce(h)}"))
    await feed_safely(h.press(USER, f"dr:ok:{fresh_nonce(h)}"))


def new_flow_harness(path, flow):
    h = QAHarness(path)
    if flow == "reply":
        h.seed(uid=OTHER)
    return h


def flow_invariants(h, where):
    assert h.count("pending") == 0, where
    assert h.drafts_in("sending") == [], where
    for _id, status, fmt, kind, delete_at, owner in pubs(h):
        if status != "published":
            assert delete_at is None and owner is None, (where, status)
        if delete_at is not None:
            assert delete_at % 600 == 0 and delete_at > 0, where
        assert kind == "gossip" or fmt == "gossip", where
    posts = sum(h.session.ok_count(n, GROUP) for n in ("SendMessage", "SendPoll", "SendPhoto"))
    seeded = h.rows("SELECT count(*) FROM publications WHERE message_id=5001")[0][0]
    mine_rows = h.count("published") + h.count("unknown") - seeded
    assert posts <= 1, f"{where}: duplicate group post"
    assert mine_rows <= 1 and h.quota_total() == mine_rows, f"{where}: quota/rows inconsistent"
    for p in h.dms():
        assert "SECRETMARK" not in str(p), where


@pytest.mark.parametrize("fault", list(FAULTS))
@pytest.mark.parametrize("flow", FLOWS)
def test_new_flows_survive_a_fault_at_every_api_call(tmp_path, logbuf, flow, fault):
    clean = new_flow_harness(tmp_path / "clean.db", flow)
    base = clean.session.n
    clean.run(run_flow(clean, flow))
    calls = clean.session.n - base
    assert calls >= 6 and clean.count("published") >= 1
    clean.db.conn.close()
    for k in range(calls):
        logbuf.seek(0)
        logbuf.truncate()
        h = new_flow_harness(tmp_path / f"{flow}-{fault}-{k}.db", flow)
        h.session.fail_at(h.session.n + k, FAULTS[fault])
        h.run(run_flow(h, flow))
        flow_invariants(h, f"{flow}/{fault}@{k}")
        assert "SECRETMARK" not in logbuf.getvalue(), f"{flow}/{fault}@{k}: leaked into log"
        h.db.conn.close()


# ============================================================ worker (R67)
def seed_due(h, n, **kw):
    return [h.seed(delete_at=h.clock.wall - 5 - i, **kw) for i in range(n)]


def run_ticks(h, ticks, step=60):
    async def go():
        for _ in range(ticks):
            h.clock.advance(step)
            await handlers.ttl_tick(h.ctx, h.bot)

    h.run(go())


def test_worker_failing_backlog_never_starves_healthy_rows_forever(tmp_path):
    h = QAHarness(tmp_path / "w.db", SelectiveSession)
    ids = seed_due(h, 100)
    healthy = [h.seed(delete_at=h.clock.wall - 1) for _ in range(5)]
    h.session.failing = {5000 + i for i in ids}
    run_ticks(h, 40)
    assert {row(h, i)[0] for i in healthy} == {"deleted"}
    assert {row(h, i)[0] for i in ids} == {"published"}


def test_worker_healthy_rows_behind_twenty_failing_ones_wait_at_most_two_ticks(tmp_path):
    """DEFECT (low): backoff expiry (60 s) equals the tick interval, so the 20 failing rows
    are retried again on tick 2 and fill the whole batch; healthy rows wait until tick 3."""
    h = QAHarness(tmp_path / "w.db", SelectiveSession)
    bad = seed_due(h, 20)
    healthy = [h.seed(delete_at=h.clock.wall - 1) for _ in range(5)]
    h.session.failing = {5000 + i for i in bad}
    run_ticks(h, 2)
    assert {row(h, i)[0] for i in healthy} == {"deleted"}


def test_worker_makes_no_calls_while_everything_is_backed_off(tmp_path):
    h = QAHarness(tmp_path / "w.db", SelectiveSession)
    ids = seed_due(h, 25)
    h.session.failing = {5000 + i for i in ids}
    run_ticks(h, 1, step=0)
    assert sum(h.session.attempts.values()) == 20
    run_ticks(h, 1, step=1)
    run_ticks(h, 1, step=30)  # still inside the 60 s backoff: only the five fresh rows get a turn
    assert sum(h.session.attempts.values()) == 25
    assert h.session.attempts[5000 + ids[0]] == 1


def test_worker_cap_is_twenty_attempts_per_tick_even_with_mixed_results(tmp_path):
    h = QAHarness(tmp_path / "w.db", SelectiveSession)
    ids = seed_due(h, 60)
    h.session.failing = {5000 + i for i in ids[::2]}
    run_ticks(h, 1, step=0)
    assert sum(h.session.attempts.values()) == 20


def test_worker_vs_owner_delete_race_in_flight(h):
    pub = h.seed(uid=USER, delete_at=h.clock.wall - 1)
    gate = asyncio.Event()
    h.session.script("DeleteMessage", gate, chat_id=GROUP)
    h.session.script("DeleteMessage", bad_exc(None, NOT_FOUND), chat_id=GROUP)

    async def go():
        worker = asyncio.create_task(handlers.ttl_tick(h.ctx, h.bot))
        for _ in range(100):
            await asyncio.sleep(0)
        assert len(bot_calls(h, "DeleteMessage")) == 1
        await h.press(USER, f"dy:{pub}")
        assert row(h, pub)[0] == "deleted"
        gate.set()
        await worker

    h.run(go())
    assert len(bot_calls(h, "DeleteMessage")) == 2
    assert row(h, pub)[0] == "deleted" and row(h, pub)[3:] == (None, None)
    assert texts.UNEXPECTED_ERROR not in [p["text"] for p in h.dms()]
    assert texts.DELETE_SUCCESS.format(number=pub) in [p["text"] for p in h.dms()]
    assert not h.rt.ttl_backoff


def test_worker_wins_then_stale_user_confirm_is_gone_without_another_delete(h):
    pub = h.seed(uid=USER, delete_at=h.clock.wall - 1)
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    h.run(h.press(USER, f"dy:{pub}"))
    assert len(bot_calls(h, "DeleteMessage")) == 1
    assert texts.DELETE_NOT_FOUND_ALERT in alerts(h)


def test_worker_vs_admin_moderation_delete_race_in_flight(h):
    h.make_admin(ADMIN)
    pub = h.seed(uid=OTHER, delete_at=h.clock.wall - 1)
    h.run(h.press(USER, f"rp:{pub}"))
    gate = asyncio.Event()
    h.session.script("DeleteMessage", gate, chat_id=GROUP)

    async def go():
        worker = asyncio.create_task(handlers.ttl_tick(h.ctx, h.bot))
        for _ in range(100):
            await asyncio.sleep(0)
        await h.press(ADMIN, f"mo:d:{pub}")
        gate.set()
        await worker

    h.run(go())
    assert row(h, pub)[0] == "deleted" and h.rows("SELECT * FROM reports") == []
    assert texts.UNEXPECTED_ERROR not in [p["text"] for p in h.dms(ADMIN)]


def test_restart_with_due_posts_and_pending_deadline(h):
    due = seed_due(h, 3)
    future = h.seed(delete_at=h.clock.wall + 7200)
    pend = h.seed(status="pending", delete_at=h.clock.wall - 100)
    h.rt.ttl_backoff[due[0]] = (h.clock.mono + 9999, 3600.0)
    h.restart()
    assert row(h, pend)[0] == "unknown" and row(h, pend)[3:] == (None, None)
    assert h.rt.ttl_backoff == {}  # backoff is in memory only: the new process tries at once
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert {row(h, i)[0] for i in due} == {"deleted"}
    assert row(h, future)[0] == "published" and row(h, future)[3] == h.clock.wall + 7200
    assert {d["message_id"] for d in bot_calls(h, "DeleteMessage")} == {5000 + i for i in due}


def test_worker_started_by_dispatcher_startup_runs_immediately_and_stops_at_shutdown(h):
    pub = h.seed(delete_at=h.clock.wall - 1)
    h.ctx.ttl_interval = 3600

    async def go():
        await h.dp.emit_startup(bot=h.bot)
        for _ in range(200):
            await asyncio.sleep(0.01)
            if row(h, pub)[0] == "deleted":
                break
        await h.dp.emit_shutdown()

    h.run(go())
    assert row(h, pub)[0] == "deleted" and h.ctx.ttl_task is None and h.ctx.sweeper is None


def test_clock_jumps_back_and_forward(h):
    a, b = h.seed(delete_at=h.clock.wall + 3600), h.seed(delete_at=h.clock.wall + 7200)
    h.clock.wall -= 5 * 3600  # NTP step backwards
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert not bot_calls(h, "DeleteMessage")
    h.clock.wall += 40 * 86400  # month forward: both due, oldest first
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert [d["message_id"] for d in bot_calls(h, "DeleteMessage")] == [5000 + a, 5000 + b]


def test_nothing_is_deleted_a_second_early_or_when_halted(h):
    pub = h.seed(delete_at=h.clock.wall + 10)
    h.clock.wall += 9
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert not bot_calls(h, "DeleteMessage")
    h.clock.wall += 1
    h.rt.halted = True
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert not bot_calls(h, "DeleteMessage")
    h.rt.halted = False
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert row(h, pub)[0] == "deleted"


@pytest.mark.parametrize("fault", list(FAULTS))
def test_worker_survives_a_fault_at_every_delete_call(tmp_path, logbuf, fault):
    def build(path):
        h = QAHarness(path)
        ids = seed_due(h, 3)
        h.insert_report(ids[0], "c" * 64)
        return h, ids

    async def ticks(h):
        for _ in range(4):
            h.clock.advance(4000)
            await feed_safely(handlers.ttl_tick(h.ctx, h.bot))

    for k in range(3):
        logbuf.seek(0)
        logbuf.truncate()
        h, ids = build(tmp_path / f"{fault}{k}.db")
        h.session.fail_at(k, FAULTS[fault])
        h.run(ticks(h))
        halted = h.group_chat() != GROUP  # R80: a migrated chat leaves its rows behind
        for i in ids:
            status, _f, _k, delete_at, owner = row(h, i)
            if status == "deleted":
                assert delete_at is None and owner is None
            else:
                assert status == "published" and delete_at is not None
                assert halted or fault == "none"  # only a migrated chat may leave rows behind
        assert halted == (fault == "migrate") and not h.rt.halted
        if not halted:
            assert {row(h, i)[0] for i in ids} == {"deleted"}, f"{fault}@{k}: retry lost a row"
            assert h.rows("SELECT * FROM reports") == []
        assert not set(h.rt.ttl_backoff) - set(ids)
        assert "SECRETMARK" not in logbuf.getvalue()
        h.db.conn.close()


# ============================================================ clocks, DST, rounding (R67)
@pytest.mark.parametrize("ttl", [1, 6, 24])
def test_delete_at_rounds_up_to_ten_minutes_and_exact_multiples_stay(ttl):
    for now in (0, 1, 599, 600, 601, WALL0, WALL0 + 599, WALL0 + 600, 1_900_000_001):
        got = limits.delete_at_for(now, ttl)
        want = now + ttl * 3600
        assert got % 600 == 0 and want <= got < want + 600, (now, ttl, got)
    assert limits.delete_at_for(WALL0, 0) is None and limits.delete_at_for(WALL0, -1) is None


@pytest.mark.parametrize(
    ("day", "shown"),
    [((2026, 3, 28), "29.03 13:00"), ((2026, 10, 24), "25.10 11:00")],
    ids=["spring-forward", "fall-back"],
)
def test_24h_deadline_across_dst_is_24_real_hours_and_shown_in_local_time(qa, day, shown):
    h = qa
    h.clock.wall = epoch(*day, 12, 0)

    async def go():
        await preview(h)
        await tt(h, 3)
        await ok(h)
        await h.say(USER, texts.BTN_MY)

    h.run(go())
    assert row(h, 1)[3] - epoch(*day, 12, 0) == 86400
    assert f"⏳ Зникне: {shown}" in h.dms()[-1]["text"]


# ============================================================ delete_at hygiene (also on disk)
D = 1_516_240_800  # distinctive: 0x5A5A5A..., multiple of 600
NEEDLE = D.to_bytes(4, "big")


def on_disk(path: Path) -> bytes:
    blob = b""
    for suffix in ("", "-wal"):
        p = Path(str(path) + suffix)
        if p.exists():
            blob += p.read_bytes()
    return blob


def path_owner_delete(h):
    pub = h.seed(uid=USER, delete_at=D)
    h.run(h.press(USER, f"dy:{pub}"))
    return pub


def path_admin_delete(h):
    h.make_admin(ADMIN)
    pub = h.seed(uid=OTHER, delete_at=D)
    h.run(h.press(USER, f"rp:{pub}"))
    h.run(h.press(ADMIN, f"mo:d:{pub}"))
    return pub


def path_worker(h):
    pub = h.seed(uid=USER, delete_at=D)
    h.clock.wall = D + 1
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    return pub


def path_failed(h):
    h.clock.wall = D - 3600
    h.session.script("SendMessage", bad_exc(None, "Bad Request: nope"), chat_id=GROUP)
    h.run(preview(h))
    h.run(tt(h))
    h.run(ok(h))
    return 1


def path_unknown(h):
    h.clock.wall = D - 3600
    h.session.script("SendMessage", TelegramNetworkError(method=None, message="net"), GROUP)
    h.run(preview(h))
    h.run(tt(h))
    h.run(ok(h))
    return 1


def path_recover(h):
    pub = h.seed(status="pending", delete_at=D)
    h.restart()
    return pub


@pytest.mark.parametrize(
    ("path_fn", "status"),
    [
        (path_owner_delete, "deleted"),
        (path_admin_delete, "deleted"),
        (path_worker, "deleted"),
        (path_failed, "failed"),
        (path_unknown, "unknown"),
        (path_recover, "unknown"),
    ],
    ids=lambda v: getattr(v, "__name__", v),
)
def test_delete_at_is_null_and_absent_from_disk_in_every_terminal_state(tmp_path, path_fn, status):
    h = QAHarness(tmp_path / "d.db")
    pub = path_fn(h)
    s, _f, _k, delete_at, owner = row(h, pub)
    assert (s, delete_at, owner) == (status, None, None)
    h.db.close()
    assert NEEDLE not in on_disk(tmp_path / "d.db"), "deadline bytes survive on disk"


def test_positive_control_published_deadline_is_on_disk(tmp_path):
    h = QAHarness(tmp_path / "d.db")
    h.seed(delete_at=D)
    h.db.close()
    assert NEEDLE in on_disk(tmp_path / "d.db")


def test_db_check_constraints_refuse_a_deadline_on_a_terminal_row(h):
    pub = h.seed(delete_at=D)
    for status in ("deleted", "failed", "unknown"):
        with pytest.raises(sqlite3.IntegrityError):
            h.db.conn.execute("UPDATE publications SET status=? WHERE id=?", (status, pub))
    with pytest.raises(sqlite3.IntegrityError):
        h.db.conn.execute("UPDATE publications SET delete_at=0 WHERE id=?", (pub,))
    with pytest.raises(sqlite3.IntegrityError):
        h.db.conn.execute("UPDATE publications SET format='quiz' WHERE id=?", (pub,))
    r = h.seed(kind="reply", parent=pub)
    with pytest.raises(sqlite3.IntegrityError):
        h.db.conn.execute("UPDATE publications SET format='poll' WHERE id=?", (r,))


# ============================================================ migration 1 -> 2 (R68)
V1_SELECT = (
    "SELECT id, chat_id, kind, parent_id, message_id, owner_hash, status, day "
    "FROM publications ORDER BY id"
)


def build_v1(path: Path) -> list[tuple]:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    for stmt in SCHEMA_V1.split(";\n"):
        if stmt.strip():
            conn.execute(stmt)
    conn.execute("PRAGMA user_version=1")
    rows = []
    for i, (status, kind) in enumerate(
        [("published", "gossip")] * 30
        + [("published", "reply")] * 5
        + [("deleted", "gossip")] * 4
        + [("unknown", "gossip")] * 2
        + [("failed", "gossip")] * 2
        + [("pending", "gossip")]
    ):
        parent = 1 if kind == "reply" else None
        owner = ("a" * 63 + str(i % 10)) if status in ("published", "pending") else None
        mid = 100 + i if status == "published" else None
        conn.execute(
            "INSERT INTO publications (chat_id, kind, parent_id, message_id, owner_hash, status,"
            " day) VALUES (?,?,?,?,?,?,?)",
            (-100123, kind, parent, mid, owner, status, f"2026-11-{1 + i % 28:02d}"),
        )
    conn.execute("INSERT INTO quota VALUES (?, '2026-11-29', 3)", ("k" * 64,))
    conn.execute("INSERT INTO reports VALUES (1, ?, 'open')", ("d" * 64,))
    conn.execute("DELETE FROM publications WHERE id=40")  # a gap: AUTOINCREMENT must continue
    rows = conn.execute(V1_SELECT).fetchall()
    conn.close()
    return rows


def raw(path: Path, sql: str):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_migration_1_to_2_preserves_every_row_and_adds_defaults(tmp_path):
    path = tmp_path / "v1.db"
    before = build_v1(path)
    db = Database(str(path))
    after = db.conn.execute(
        "SELECT id, chat_id, kind, parent_id, message_id, owner_hash, status, day, "
        "format, delete_at FROM publications ORDER BY id"
    ).fetchall()
    # a pending row cannot survive the 2.0 migration: unknown, hash dropped (R88)
    assert [r[:8] for r in after] == [
        r if r[6] != "pending" else (*r[:5], None, "unknown", r[7]) for r in before
    ]
    assert {(r[8], r[9]) for r in after} == {("gossip", None)}
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    assert db.conn.execute("SELECT count(*) FROM reports").fetchone()[0] == 1
    assert db.conn.execute("SELECT key, day, count FROM quota").fetchall() == [
        ("k" * 64, "2026-11-29", 3)
    ]
    idx = {r[1] for r in db.conn.execute("PRAGMA index_list(publications)")}
    assert "publications_due" in idx
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO publications "
            "(group_id, number, chat_id, kind, status, day, format, delete_at, owner_hash, "
            "message_id) SELECT id, next_number, chat_id, 'gossip', 'published', '2026-11-29', "
            "'poll', 600, '" + "b" * 64 + "', 9999 FROM groups"
        )
    assert (
        db.conn.execute("SELECT max(id) FROM publications").fetchone()[0] == 45
    )  # 44 rows seeded, continues after the gap
    assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()
    assert Database(str(path)).conn.execute("PRAGMA user_version").fetchone()[0] == 4  # idempotent


def test_migration_failure_in_the_middle_leaves_version_1_intact(tmp_path, monkeypatch):
    path = tmp_path / "v1.db"
    before = build_v1(path)
    broken = (*MIGRATION_1_2[:2], "CREATE INDEX publications_due ON nonexistent (x)")
    monkeypatch.setattr("bot.db.MIGRATION_1_2", broken)
    with pytest.raises(sqlite3.Error):
        Database(str(path))
    assert raw(path, "PRAGMA user_version") == [(1,)]
    cols = [r[1] for r in raw(path, "PRAGMA table_info(publications)")]
    assert "format" not in cols and "delete_at" not in cols
    assert raw(path, V1_SELECT) == before
    monkeypatch.undo()
    Database(str(path)).close()  # a later correct start finishes the job
    assert raw(path, "PRAGMA user_version") == [(4,)]


def test_migration_failure_exits_one_without_leaking_the_path(tmp_path, monkeypatch, capsys):
    path = tmp_path / "v1.db"
    build_v1(path)
    monkeypatch.setattr("bot.db.MIGRATION_1_2", (*MIGRATION_1_2[:1], "NOT SQL"))
    code = asyncio.run(amain({**ENV, "DATABASE_PATH": str(path)}))
    assert code == 1 and raw(path, "PRAGMA user_version") == [(1,)]
    out = capsys.readouterr()
    assert str(tmp_path) not in out.out + out.err and "NOT SQL" not in out.out + out.err


def test_migration_process_killed_mid_transaction_keeps_version_1(tmp_path):
    path = tmp_path / "v1.db"
    before = build_v1(path)
    script = textwrap.dedent(
        """
        import os, sys
        sys.path.insert(0, sys.argv[2])
        from bot import db
        real = db.Database._migrate_1_2
        def die(self):
            self.conn.execute(db.MIGRATION_1_2[0])
            self.conn.execute(db.MIGRATION_1_2[1])
            os._exit(7)
        db.Database._migrate_1_2 = die
        db.Database(sys.argv[1])
        """
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script, str(path), str(ROOT)], capture_output=True, timeout=60
    )
    assert proc.returncode == 7, proc.stderr[-300:]
    assert raw(path, "PRAGMA user_version") == [(1,)]
    assert "delete_at" not in [r[1] for r in raw(path, "PRAGMA table_info(publications)")]
    assert raw(path, V1_SELECT) == before
    db = Database(str(path))
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    db.close()


@pytest.mark.parametrize("version", [0, 5, 99])
def test_other_schema_versions_are_refused_and_left_untouched(tmp_path, version):
    path = tmp_path / "v.db"
    build_v1(path)
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version={version}")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaError):
        Database(str(path))
    assert raw(path, "PRAGMA user_version") == [(version,)]
    assert "format" not in [r[1] for r in raw(path, "PRAGMA table_info(publications)")]


def test_fresh_database_is_current_version_with_the_same_shape_as_a_migrated_one(tmp_path):
    fresh, migrated = tmp_path / "f.db", tmp_path / "m.db"
    Database(str(fresh)).close()
    build_v1(migrated)
    Database(str(migrated)).close()

    def shape(p):
        info = [r[1:4] for r in raw(p, "PRAGMA table_info(publications)")]
        return sorted(info), sorted(r[1] for r in raw(p, "PRAGMA index_list(publications)"))

    assert shape(fresh) == shape(migrated)


# ============================================================ formats: reports, replies, ownership
FORMATS = ["gossip", "confession", "poll"]


@pytest.mark.parametrize("fmt", FORMATS)
def test_report_moderate_and_remove_for_every_format(qa, fmt):
    h = qa
    h.make_admin(ADMIN)
    pub = h.seed(uid=OTHER, fmt=fmt)

    async def go():
        await h.say(USER, f"/start p_{pub}")
        await h.press(USER, f"rp:{pub}")
        await h.press(USER, f"rp:{pub}")  # duplicate
        await h.say(ADMIN, "/moderation")
        await h.press(ADMIN, f"mo:d:{pub}")

    h.run(go())
    assert texts.REPORT_ALREADY_ALERT in alerts(h)
    assert len(bot_calls(h, "DeleteMessage", GROUP)) == 1
    assert row(h, pub)[0] == "deleted" and h.rows("SELECT * FROM reports") == []
    assert any(f"{pub:03d}" in p["text"] for p in h.dms(ADMIN))


@pytest.mark.parametrize("fmt", FORMATS)
def test_reply_to_every_format_is_a_gossip_format_reply(qa, fmt):
    h = qa
    pub = h.seed(uid=OTHER, fmt=fmt)

    async def go():
        await h.say(USER, f"/start r_{pub}")
        d = h.ctx.drafts.get(USER)
        assert d.format == "gossip" and d.parent_id == pub
        assert any(f"№{pub:03d}" in p["text"] for p in h.dms())  # reply prompt names the parent
        await h.say(USER, "відповідь")
        await ok(h)

    h.run(go())
    (post,) = bot_calls(h, "SendMessage", GROUP)
    assert post["reply_parameters"]["message_id"] == 5000 + pub
    assert post["text"].startswith(f"💬 Анонімна відповідь №{pub + 1:03d} на №{pub:03d}")
    assert row(h, pub + 1)[1:3] == ("gossip", "reply")


@pytest.mark.parametrize("fmt", FORMATS)
def test_ownership_is_per_user_for_every_format_and_listing_names_the_format(qa, fmt):
    h = qa
    pub = h.seed(uid=USER, fmt=fmt, delete_at=h.clock.wall + 3600)
    label = {"gossip": texts.MY_KIND_GOSSIP, "confession": texts.MY_KIND_CONFESSION}.get(
        fmt, texts.MY_KIND_POLL
    )

    async def go():
        await h.say(OTHER, texts.BTN_MY)
        await h.press(OTHER, f"dl:{pub}")
        await h.press(OTHER, f"dy:{pub}")
        await h.say(USER, texts.BTN_MY)

    h.run(go())
    assert alerts(h).count(texts.DELETE_NOT_FOUND_ALERT) == 2
    assert not bot_calls(h, "DeleteMessage") and row(h, pub)[0] == "published"
    assert f"№{pub} · {label}" in h.dms(USER)[-1]["text"] or label in h.dms(USER)[-1]["text"]
    assert "⏳ Зникне:" in h.dms(USER)[-1]["text"] and "⏳ Зникне:" not in str(h.dms(OTHER))
    h.run(h.press(USER, f"dy:{pub}"))
    assert row(h, pub)[0] == "deleted"


def test_unknown_poll_is_reportable_not_repliable_and_cannot_disappear(qa):
    h = qa
    h.session.script("SendMessage", TelegramNetworkError(method=None, message="net"), GROUP)

    async def go():
        await preview(h, "/poll", "Q\nA\nB")
        await tt(h, 2)
        await ok(h)

    h.run(go())
    # the poll was sent with sendPoll, so the scripted SendMessage failure does not apply
    assert h.count("published") == 1
    h.session.script("SendPoll", TelegramNetworkError(method=None, message="net"), GROUP)
    h.clock.advance(61)

    async def go2():
        await preview(h, "/poll", "Q2\nA\nB")
        await tt(h, 2)
        await ok(h)
        await h.say(USER, "/start p_2")
        await h.say(OTHER, "/start r_2")

    h.run(go2())
    assert row(h, 2)[0] == "unknown" and row(h, 2)[3:] == (None, None)
    assert len(bot_calls(h, "SendPoll", GROUP)) == 2  # never retried
    dm = [p["text"] for p in h.dms()]
    assert texts.PUBLISH_UNKNOWN + texts.PUBLISH_UNKNOWN_TTL in dm
    assert texts.REPORT_CONFIRM.format(number=2) in dm
    assert texts.LINK_UNAVAILABLE in [p["text"] for p in h.dms(OTHER)]
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert not bot_calls(h, "DeleteMessage")


def test_statistics_count_every_format_and_only_published_in_this_chat(qa):
    h = qa
    g = h.seed(uid=USER)
    c = h.seed(uid=USER, fmt="confession")
    h.seed(uid=USER, fmt="poll")
    h.seed(uid=OTHER, kind="reply", parent=g)
    h.seed(uid=OTHER, kind="reply", parent=c)
    for s in ("deleted", "failed", "unknown", "pending"):
        h.seed(uid=USER, status=s, fmt="confession")
        h.seed(uid=USER, status=s, fmt="poll")
    h.seed(uid=USER, fmt="poll", chat=-100999)
    h.seed(uid=USER, fmt="confession", chat=-100999)
    h.run(h.say(USER, texts.BTN_STATS))
    want = texts.STATS.format(gossip_today=3, gossip_week=3, gossip_total=3, replies_total=2)
    assert h.last_texts() == want + "\n" + texts.STATS_FORMATS.format(confessions=1, polls=1)
    h.run(h.press(USER, f"dy:{g}"))  # deleting a gossip lowers its number only
    h.run(h.say(USER, "/stats"))
    assert h.last_texts().startswith(texts.STATS.format(
        gossip_today=2, gossip_week=2, gossip_total=2, replies_total=2))  # fmt: skip


# ============================================================ paging, edit_or_say, throttle
def seed_many(h, n=12):
    return [h.seed(uid=USER, delete_at=h.clock.wall + 3600 if i % 2 else None) for i in range(n)]


def test_my_list_pages_by_edit_in_place_without_a_new_message(qa):
    h = qa
    seed_many(h)
    h.run(h.say(USER, texts.BTN_MY))
    before = len(h.dms())
    h.run(h.press(USER, "my:1"))
    edits = bot_calls(h, "EditMessageText", USER)
    assert len(h.dms()) == before and len(edits) == 1
    assert "parse_mode" not in edits[0] or edits[0]["parse_mode"] is None
    h.run(h.press(USER, "my:0"))
    assert len(bot_calls(h, "EditMessageText", USER)) == 2 and len(h.dms()) == before


@pytest.mark.parametrize(
    ("message", "resend"),
    [
        ("Bad Request: message is not modified: specified new message content", False),
        ("Bad Request: MESSAGE IS NOT MODIFIED", False),
        ("Bad Request: message can't be edited", True),
        ("Bad Request: message to edit not found", True),
        ("Bad Request: there is no text in the message to edit", True),
    ],
)
def test_edit_or_say_bad_request_variants(qa, message, resend):
    h = qa
    seed_many(h)
    h.run(h.say(USER, texts.BTN_MY))
    before = len(h.dms())
    h.session.script("EditMessageText", bad_exc(None, message))
    h.run(h.press(USER, "my:1"))
    assert len(h.dms()) - before == (1 if resend else 0)
    if resend:
        assert "2 / 2" in h.dms()[-1]["text"] or h.dms()[-1]["text"].endswith(
            texts.MY_PAGE.format(page=2, pages=2)
        )
    assert texts.UNEXPECTED_ERROR not in [p["text"] for p in h.dms()]


@pytest.mark.parametrize("fault", list(FAULTS))
def test_edit_or_say_fault_at_every_api_call_of_paging(tmp_path, logbuf, fault):
    for k in range(4):  # GetChatMember, AnswerCallbackQuery, EditMessageText, resend
        logbuf.seek(0)
        logbuf.truncate()
        h = QAHarness(tmp_path / f"{fault}{k}.db")
        seed_many(h)
        h.run(h.say(USER, texts.BTN_MY))
        base, shown = h.session.n, len(h.dms())
        h.session.fail_at(base + k, FAULTS[fault])
        h.session.script("EditMessageText", bad_exc(None, "Bad Request: message can't be edited"))
        h.run(feed_safely(h.press(USER, "my:1")))
        new = [p["text"] for p in h.dms()[shown:]]
        pages = [t for t in new if t.endswith(texts.MY_PAGE.format(page=2, pages=2))]
        assert len(pages) <= 1 and len(new) <= 2, (fault, k, new)
        assert all("SECRETMARK" not in t for t in new) and "SECRETMARK" not in logbuf.getvalue()
        h.run(feed_safely(h.press(USER, "my:0")))  # still alive
        assert h.session.sent(USER, method="EditMessageText")
        h.db.conn.close()


def test_edit_failure_with_network_error_does_not_duplicate_the_page(qa):
    h = qa
    seed_many(h)
    h.run(h.say(USER, texts.BTN_MY))
    before = len(h.dms())
    h.session.script("EditMessageText", TelegramNetworkError(method=None, message="net"))
    h.run(h.press(USER, "my:1"))
    new = [p["text"] for p in h.dms()[before:]]
    assert new in ([], [texts.UNEXPECTED_ERROR])


def inaccessible(uid, data):
    return {
        "callback_query": {
            "id": "cb-x",
            "chat_instance": "ci",
            "from": {"id": uid, "is_bot": False, "first_name": "M"},
            "message": {"message_id": 7, "date": 0, "chat": {"id": uid, "type": "private"}},
            "data": data,
        }
    }


def messageless(uid, data):
    cb = inaccessible(uid, data)
    del cb["callback_query"]["message"]
    cb["callback_query"]["inline_message_id"] = "abc"
    return cb


def test_messageless_callbacks_are_ignored_without_calls_or_errors_and_dont_burn_the_bucket(qa):
    h = qa

    async def go():
        for _ in range(60):
            await h.feed(messageless(USER, "my:0"))
            await h.feed(messageless(USER, "dr:ok:aaaaaaaa"))
        assert h.session.n == 0
        await h.say(USER, "/start")

    h.run(go())
    assert any(p["text"] == texts.WELCOME for p in h.dms())


def test_inaccessible_message_callbacks_work_and_are_throttled_per_user(qa):
    h = qa
    seed_many(h)

    async def go():
        await h.feed(inaccessible(USER, "my:1"))
        for _ in range(60):
            await h.feed(inaccessible(USER, "dr:ok:aaaaaaaa"))
        await h.feed(inaccessible(OTHER, "dr:ok:aaaaaaaa"))

    h.run(go())
    assert len(bot_calls(h, "EditMessageText", USER)) == 1
    answers = [c for c in h.session.calls if c[0] == "AnswerCallbackQuery"]
    assert len(answers) <= 22  # bucket of 20 for USER, plus OTHER's single press
    assert texts.UNEXPECTED_ERROR not in str(h.dms())


# ============================================================ mutation checks (monkeypatch)
def check_utf16_limits(tmp_path):
    assert isinstance(parse_poll(msg("😀" * 101 + "\na\nb")), Reject)
    assert isinstance(parse_poll(msg("q\n" + "😀" * 51 + "\nb")), Reject)


def check_mark_deleted_clears_deadline(tmp_path):
    h = QAHarness(tmp_path / "m.db")
    pub = h.seed(uid=USER, delete_at=D)
    h.run(h.press(USER, f"dy:{pub}"))
    assert row(h, pub)[0] == "deleted" and row(h, pub)[3] is None
    h.db.close()
    assert NEEDLE not in on_disk(tmp_path / "m.db")


def check_batch_cap(tmp_path):
    h = QAHarness(tmp_path / "m.db")
    seed_due(h, 25)
    h.run(handlers.ttl_tick(h.ctx, h.bot))
    assert len(bot_calls(h, "DeleteMessage")) == 20


def check_nonce_rotates_on_ttl(tmp_path):
    h = QAHarness(tmp_path / "m.db")
    h.run(preview(h))
    old = fresh_nonce(h)
    h.run(h.press(USER, f"dr:tt:{old}"))
    h.run(h.press(USER, f"dr:ok:{old}"))
    assert not h.group_posts() and h.ctx.drafts.get(USER).nonce != old


def check_deadline_rounds_up(tmp_path):
    assert limits.delete_at_for(WALL0 + 1, 1) % 600 == 0
    assert limits.delete_at_for(WALL0 + 1, 1) >= WALL0 + 1 + 3600


def check_poll_is_anonymous_on_the_wire(tmp_path):
    h = QAHarness(tmp_path / "m.db")
    h.run(preview(h, "/poll", "Q\nA\nB"))
    h.run(ok(h))
    (p,) = bot_calls(h, "SendPoll", GROUP)
    assert p["is_anonymous"] is True and p["allows_multiple_answers"] is False


def _no_clear(self, pub_id, statuses, owner=None):
    sql = "UPDATE publications SET status='deleted', owner_hash=NULL WHERE id=? AND status=?"
    with self.tx() as conn:
        n = conn.execute(sql, (pub_id, statuses[0])).rowcount
        conn.execute("DELETE FROM reports WHERE pub_id=?", (pub_id,))
    self.checkpoint()
    return n > 0


def _no_rotate(self, draft):
    draft.ttl = drafts.TTL_STEPS[(drafts.TTL_STEPS.index(draft.ttl) + 1) % 4]


_real_send_poll = Bot.send_poll


async def _non_anonymous(self, *a, **kw):
    kw["is_anonymous"] = False
    return await _real_send_poll(self, *a, **kw)


MUTANTS = {
    "utf16_as_chars": (check_utf16_limits, lambda mp: mp.setattr(content, "utf16_len", len)),
    "deadline_kept_on_delete": (
        check_mark_deleted_clears_deadline,
        lambda mp: mp.setattr("bot.db.GroupDB.mark_deleted", _no_clear),
    ),
    "no_batch_cap": (check_batch_cap, lambda mp: mp.setattr(handlers, "TTL_BATCH", 10**6)),
    "ttl_keeps_nonce": (
        check_nonce_rotates_on_ttl,
        lambda mp: mp.setattr(drafts.DraftStore, "cycle_ttl", _no_rotate),
    ),
    "floor_rounding": (
        check_deadline_rounds_up,
        lambda mp: mp.setattr(
            limits, "delete_at_for", lambda now, h: (now + h * 3600) // 600 * 600
        ),
    ),
    "poll_not_anonymous": (
        check_poll_is_anonymous_on_the_wire,
        lambda mp: mp.setattr(Bot, "send_poll", _non_anonymous),
    ),
}


@pytest.mark.parametrize("name", list(MUTANTS))
def test_guard_holds_on_the_real_code_and_the_mutant_is_killed(tmp_path, monkeypatch, name):
    check, mutate = MUTANTS[name]
    for sub in ("real", "mutant"):
        (tmp_path / sub).mkdir()
    check(tmp_path / "real")
    with monkeypatch.context() as mp:
        mutate(mp)
        with pytest.raises((AssertionError, sqlite3.Error)):
            check(tmp_path / "mutant")
