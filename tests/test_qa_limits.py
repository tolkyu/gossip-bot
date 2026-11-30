# ruff: noqa: F811
"""QA: Telegram limits (UTF-16), rate limiting, daily quota, day boundaries, stats, config."""

from __future__ import annotations

import asyncio
import random
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from bot import content, limits, texts
from bot.__main__ import amain
from bot.config import ConfigError, load_settings
from bot.content import Content, Reject, parse_message, render, utf16_len
from tests.conftest import ENV, GROUP, OTHER, USER
from tests.test_qa_support import qa  # noqa: F401

KYIV = ZoneInfo("Europe/Kyiv")


def epoch(y, mo, d, hh=0, mm=0, ss=0, tz=KYIV) -> int:
    return int(datetime(y, mo, d, hh, mm, ss, tzinfo=tz).timestamp())


class Msg:
    def __init__(self, **kw):
        self.forward_origin = self.media_group_id = self.animation = None
        self.text = self.photo = self.video = self.caption = None
        self.has_media_spoiler = False
        self.__dict__.update(kw)


# ---------------------------------------------------------------- UTF-16 limits
@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("a" * 3500, True),
        ("a" * 3501, False),
        ("😀" * 1750, True),
        ("😀" * 1751, False),
        ("a" * 3499 + "😀", False),
        ("a" * 3498 + "😀", True),
        ("  " + "я" * 3500 + "\n ", True),
        ("é" * 3500, True),
        ("e\u0301" * 1750, True),
        ("e\u0301" * 1751, False),
    ],
)
def test_text_limit_counts_utf16_units(text, ok):
    result = parse_message(Msg(text=text))
    assert isinstance(result, Content) is ok
    if not ok:
        assert isinstance(result, Reject)
        assert str(utf16_len(text.strip())) in result.reason and "3500" in result.reason


@pytest.mark.parametrize(
    ("caption", "ok"),
    [("a" * 800, True), ("a" * 801, False), ("😀" * 400, True), ("😀" * 401, False)],
)
def test_caption_limit_counts_utf16_units(caption, ok):
    photo = [Msg(width=1, height=1, file_id="f")]
    result = parse_message(Msg(photo=photo, caption=caption))
    assert isinstance(result, Content) is ok
    if not ok:
        assert "800" in result.reason


def test_rendered_post_always_fits_real_telegram_limits():
    """Frame + user text must stay <= 4096 (message) / 1024 (caption) UTF-16 units, even with the
    widest intro, an emoji-only body and 12-digit public numbers."""
    widest = max(texts.INTROS, key=utf16_len)
    for number in (1, 999, 1000, 10**6, 10**12 - 1):
        for parent in (None, 10**12 - 1):
            text_body = "😀" * (content.TEXT_LIMIT // 2)
            cap_body = "😀" * (content.CAPTION_LIMIT // 2)
            for body, limit in ((text_body, 4096), (cap_body, 1024)):
                out = render(Content("text", body), widest, number, parent)
                assert utf16_len(out) <= limit, (number, parent, utf16_len(out), limit)


def test_text_at_the_limit_is_actually_published_by_the_bot(qa):
    h = qa
    h.run(h.draft("😀" * 1750))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    post = h.session.sent(GROUP)[0]
    assert h.count("published") == 1 and utf16_len(post["text"]) <= 4096


def test_caption_at_the_limit_is_actually_published_by_the_bot(qa):
    h = qa
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.photo(USER, "😀" * 400))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    post = h.session.sent(GROUP, "SendPhoto")[0]
    assert utf16_len(post["caption"]) <= 1024 and h.count("published") == 1


def test_preview_and_help_texts_fit_telegram_message_limit():
    for part in texts.HELP_PARTS:
        assert utf16_len(part) <= 4096
    preview = "\n\n".join(
        [texts.PREVIEW_REPLY_HEADER, texts.PLAIN_LINKS_WARNING, texts.IDENTIFY_WARNING, texts.RULES]
    )
    assert utf16_len(preview) <= 4096


def test_callback_data_within_64_bytes_for_largest_ids():
    from bot.handlers import preview_keyboard

    assert len(preview_keyboard("f" * 8).inline_keyboard[0][0].callback_data) <= 64
    for prefix in ("dl", "dy", "dn", "rp", "rn", "mo:d", "mo:x", "my"):
        assert len(f"{prefix}:{'9' * 12}".encode()) <= 64


# ---------------------------------------------------------------- cooldown / daily quota
def test_cooldown_seconds_boundaries_and_clock_skew():
    c = limits.Cooldowns()
    assert c.remaining(1, 100.0, 60) == 0
    c.stamp(1, 100.0)
    assert c.remaining(1, 100.0, 60) == 60
    assert c.remaining(1, 100.5, 60) == 60  # ceil: never shows 59.5 as 59
    assert c.remaining(1, 159.0, 60) == 1
    assert c.remaining(1, 159.001, 60) == 1
    assert c.remaining(1, 160.0, 60) == 0
    assert c.remaining(1, 50.0, 60) == 60  # monotonic going backwards must not unlock
    c.prune(1000.0, 60)
    assert c.remaining(1, 1000.0, 60) == 0


def test_cooldown_after_publish_unknown_and_failure(qa):
    h = qa
    h.run(h.publish("a"))
    h.run(h.publish("b"))
    assert h.last_texts().startswith("Не так швидко") and "60" in h.last_texts()
    h.clock.advance(59)
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert "1" in h.last_texts() and h.count("published") == 1
    h.clock.advance(1)
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.count("published") == 2 and len(h.session.sent(GROUP)) == 2


def test_replies_share_cooldown_and_daily_limit(qa):
    h = qa
    parent = h.seed(uid=OTHER)
    h.run(h.publish("a"))
    h.run(h.say(USER, f"/start r_{parent}"))
    h.run(h.say(USER, "r"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.last_texts().startswith("Не так швидко") and h.quota_total() == 1


def test_daily_limit_exact_and_next_day_reset(qa):
    h = qa
    h.clock.wall = epoch(2026, 6, 10, 12)
    for i in range(10):
        h.run(h.publish(f"m{i}"))
        h.clock.advance(61)
    h.run(h.publish("eleventh"))
    assert h.last_texts() == texts.DAILY_LIMIT.format(limit=10) and h.count("published") == 10
    assert h.quota_total() == 10
    h.clock.wall = epoch(2026, 6, 11, 0, 0, 5)
    h.clock.mono += 61
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    assert h.count("published") == 11
    assert h.rows("SELECT DISTINCT day FROM quota") == [("2026-06-11",)]  # old day purged


def test_midnight_does_not_bypass_cooldown(qa):
    h = qa
    h.clock.wall = epoch(2026, 6, 10, 23, 59, 50)
    h.run(h.publish("a"))
    h.clock.advance(20)  # 00:00:10 next Kyiv day, quota key changed but cooldown holds
    assert limits.local_day(h.clock.wall, KYIV) == "2026-06-11"
    h.run(h.publish("b"))
    assert h.count("published") == 1 and "Не так швидко" in h.last_texts()


def test_definite_failure_refunds_quota_and_cooldown_unknown_does_not(qa):
    h = qa
    first = limits.reserve(h.gc, USER, "gossip", None)
    limits.finalize_failed(h.gc, first)
    assert h.quota_total() == 0 and h.rt.cooldowns.remaining(USER, h.clock.mono, 60) == 0
    second = limits.reserve(h.gc, USER, "gossip", None)
    limits.finalize_unknown(h.gc, second)
    assert h.quota_total() == 1 and h.rt.cooldowns.remaining(USER, h.clock.mono, 60) == 60


def test_refund_when_a_newer_stamp_exists_keeps_the_newer_cooldown(qa):
    h = qa
    a = limits.reserve(h.gc, USER, "gossip", None)
    h.clock.advance(61)
    h.rt.cooldowns.stamp(USER, h.clock.mono)
    limits.finalize_failed(h.gc, a)
    assert h.rt.cooldowns.remaining(USER, h.clock.mono, 60) == 60


# ---------------------------------------------------------------- day boundaries / DST / stats
@pytest.mark.parametrize(
    ("utc", "day"),
    [
        ((2026, 3, 28, 21, 59, 59), "2026-03-28"),  # 23:59:59 +02:00
        ((2026, 3, 28, 22, 0, 0), "2026-03-29"),  # 00:00 +02:00, DST day (23h long)
        ((2026, 3, 29, 20, 59, 59), "2026-03-29"),  # 23:59:59 +03:00
        ((2026, 3, 29, 21, 0, 0), "2026-03-30"),
        ((2026, 10, 24, 20, 59, 59), "2026-10-24"),
        ((2026, 10, 24, 21, 0, 0), "2026-10-25"),  # fall-back day (25h long)
        ((2026, 10, 25, 21, 59, 59), "2026-10-25"),  # 23:59:59 +02:00
        ((2026, 10, 25, 22, 0, 0), "2026-10-26"),
    ],
)
def test_local_day_across_dst_transitions(utc, day):
    ts = int(datetime(*utc, tzinfo=ZoneInfo("UTC")).timestamp())
    assert limits.local_day(ts, KYIV) == day


def test_quota_resets_exactly_at_local_midnight_on_dst_days(qa):
    h = qa
    h.session.members[OTHER] = "member"
    for wall, day in (
        (epoch(2026, 3, 29, 0, 0, 0), "2026-03-29"),
        (epoch(2026, 10, 25, 0, 0, 0), "2026-10-25"),
    ):
        h.rt.cooldowns._last.clear()
        h.clock.wall = wall - 1
        before = limits.reserve(h.gc, OTHER, "gossip", None)
        h.clock.wall = wall
        h.rt.cooldowns._last.clear()
        after = limits.reserve(h.gc, OTHER, "gossip", None)
        assert before.qkey != after.qkey
        assert h.rows("SELECT day FROM publications WHERE id=?", after.pub_id) == [(day,)]


def test_stats_monday_week_start_and_midnight_boundaries(qa):
    h = qa
    # week of Mon 2026-03-23 .. Sun 2026-03-29 and Mon 03-30
    days = {
        "2026-03-22": 2,  # Sunday before: out of this week
        "2026-03-23": 1,  # Monday: in
        "2026-03-29": 3,  # Sunday: in (and DST day)
        "2026-03-30": 4,  # Monday
    }
    for day, n in days.items():
        for _ in range(n):
            h.seed(uid=USER, day=day)
    h.seed(uid=USER, kind="reply", parent=1, day="2026-03-30")
    h.seed(uid=USER, status="deleted", day="2026-03-30")
    h.seed(uid=USER, status="unknown", day="2026-03-30")
    h.seed(uid=USER, status="failed", day="2026-03-30")

    def stats_at(ts: int) -> str:
        h.clock.wall = ts
        h.run(h.say(USER, texts.BTN_STATS))
        return h.last_texts()

    def want(today, week, total, replies=1):
        body = texts.STATS.format(
            gossip_today=today, gossip_week=week, gossip_total=total, replies_total=replies
        )
        return body + "\n" + texts.STATS_FORMATS.format(confessions=0, polls=0)  # R69

    assert stats_at(epoch(2026, 3, 29, 23, 59, 59)) == want(3, 4, 10)
    assert stats_at(epoch(2026, 3, 30, 0, 0, 0)) == want(4, 4, 10)
    assert stats_at(epoch(2026, 3, 30, 12)) == want(4, 4, 10)
    assert stats_at(epoch(2026, 3, 22, 12)) == want(2, 2, 10)  # Sunday: week began 03-16


# ---------------------------------------------------------------- config validation
def env(**kw):
    out = dict(ENV)
    out.update(kw)
    return {k: v for k, v in out.items() if v is not None}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BOT_TOKEN", None),
        ("BOT_TOKEN", ""),
        ("BOT_TOKEN", "  "),
        ("BOT_TOKEN", "nocolon"),
        ("BOT_TOKEN", "abc:def"),
        ("BOT_TOKEN", "12:ab"),
        ("BOT_TOKEN", "123:ab cd"),
        ("GROUP_CHAT_ID", "0"),
        ("GROUP_CHAT_ID", "123"),
        ("GROUP_CHAT_ID", "-0"),
        ("GROUP_CHAT_ID", "-1.5"),
        ("GROUP_CHAT_ID", "-1e3"),
        ("GROUP_CHAT_ID", "abc"),
        ("GROUP_CHAT_ID", "- 1"),
        ("GROUP_CHAT_ID", "-"),
        ("GROUP_CHAT_ID", "+5"),
        ("ANONYMITY_SECRET", None),
        ("ANONYMITY_SECRET", ""),
        ("ANONYMITY_SECRET", "a" * 31),
        ("ANONYMITY_SECRET", "a" * 64),
        ("ANONYMITY_SECRET", "ab" * 20),
        ("ANONYMITY_SECRET", "0123456789" * 3 + "0"),
        ("DATABASE_PATH", None),
        ("DATABASE_PATH", ""),
        ("DATABASE_PATH", "   "),
        ("RATE_LIMIT_SECONDS", "0"),
        ("RATE_LIMIT_SECONDS", "-5"),
        ("RATE_LIMIT_SECONDS", "1.5"),
        ("RATE_LIMIT_SECONDS", "abc"),
        ("RATE_LIMIT_SECONDS", "1e2"),
        ("RATE_LIMIT_SECONDS", "9999999999"),
        ("RATE_LIMIT_SECONDS", "+5"),
        ("DAILY_MESSAGE_LIMIT", "0"),
        ("DAILY_MESSAGE_LIMIT", "-1"),
        ("DAILY_MESSAGE_LIMIT", "x"),
        ("DAILY_MESSAGE_LIMIT", "10 0"),
        ("TIMEZONE", "Mars/Olympus"),
        ("TIMEZONE", "../etc/passwd"),
        ("TIMEZONE", "Europe"),
        ("TIMEZONE", "UTC+3"),
        ("TIMEZONE", "europe/kyiv "[:-1] + "\x00"),
        ("TIMEZONE", "zone.tab"),
        ("TIMEZONE", "C:\\Windows"),
        ("TIMEZONE", "a" * 5000),
        ("TIMEZONE", "/etc/localtime"),
    ],
)
def test_invalid_config_aborts_naming_only_the_variable(name, value, capsys):
    with pytest.raises(ConfigError) as info:
        load_settings(env(**{name: value}))
    assert info.value.var == name and str(info.value) == name
    code = asyncio.run(amain(env(**{name: value})))
    out = capsys.readouterr()
    assert code == 2 and out.out == "" and out.err == f"config error: {name}\n"


def test_unicode_digits_are_not_valid_integers():
    """\\d matches Arabic-Indic and other Unicode digits; 'non-integer' must abort (R1)."""
    for name in ("RATE_LIMIT_SECONDS", "DAILY_MESSAGE_LIMIT"):
        with pytest.raises(ConfigError):
            load_settings(env(**{name: "٣"}))
    with pytest.raises(ConfigError):
        load_settings(env(GROUP_CHAT_ID="-١٢٣"))


def test_group_chat_id_must_fit_sqlite_integer():
    """A 20-digit id passes the regex but overflows sqlite3 at the first query."""
    with pytest.raises(ConfigError):
        load_settings(env(GROUP_CHAT_ID="-" + "9" * 20))


def test_secret_values_never_appear_in_any_config_error(capsys):
    marker = "SUPERSECRETMARKER" * 3
    for name in (
        "BOT_TOKEN",
        "GROUP_CHAT_ID",
        "RATE_LIMIT_SECONDS",
        "TIMEZONE",
        "ANONYMITY_SECRET",
    ):
        bad = marker if name != "ANONYMITY_SECRET" else "short" + marker[:20]
        try:
            load_settings(env(**{name: bad}))
        except ConfigError as exc:
            assert marker not in repr(exc) and marker not in str(exc.args)
            assert marker not in "".join(traceback.format_exception(exc))
        asyncio.run(amain(env(**{name: bad})))
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err


def test_defaults_and_valid_boundaries():
    s = load_settings(env(RATE_LIMIT_SECONDS=None, DAILY_MESSAGE_LIMIT=None, TIMEZONE=None))
    assert (s.rate_limit, s.daily_limit, s.timezone) == (60, 10, "Europe/Kyiv")
    s = load_settings(env(RATE_LIMIT_SECONDS="1", DAILY_MESSAGE_LIMIT="999999999", TIMEZONE="UTC"))
    assert (s.rate_limit, s.daily_limit) == (1, 999999999)
    assert load_settings(env(ANONYMITY_SECRET="0123456789a" + "b" * 21)).secret
    assert load_settings(env(GROUP_CHAT_ID="-5")).legacy_chat_id == -5


def test_timezone_fuzz_never_raises_anything_but_config_error():
    rnd = random.Random(7)
    alphabet = "AbZ/_.-+: \\0123\u0436\u0000%"
    for _ in range(300):
        name = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(1, 20)))
        try:
            load_settings(env(TIMEZONE=name))
        except ConfigError as exc:
            assert exc.var in {"TIMEZONE"}
