"""Release 1.2 (R70-R76): digest, question of the day, confession night, schema 3."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import logging
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage

from bot import access, drafts, jobs, logs, texts
from bot import db as dbmod
from bot.config import ConfigError, load_settings
from bot.db import Database, GroupDB
from bot.questions import QUESTIONS
from tests.conftest import ENV, GROUP, USER, Harness
from tests.test_migration import make_v1, old_rows, settled

KYIV = ZoneInfo("Europe/Kyiv")
SEND = SendMessage(chat_id=1, text="x")
DIGEST, QUESTION, OPEN, CLOSE = jobs.JOBS
FRI, SAT, SUN = (2026, 12, 4), (2026, 12, 5), (2026, 12, 6)


@pytest.fixture(autouse=True)
def restore_logging():
    yield
    logging.getLogger().handlers.clear()


def at(day: tuple[int, int, int], hh: int = 0, mm: int = 0, ss: int = 0) -> int:
    return int(datetime(*day, hh, mm, ss, tzinfo=KYIV).timestamp())


def local(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, KYIV)


def start(h: Harness, ts: int) -> None:
    h.clock.wall = ts
    jobs.prepare(h.ctx)


def tick(h: Harness, ts: int) -> None:
    h.clock.wall = ts
    h.run(jobs.tick(h.ctx, h.bot))


def posts(h: Harness) -> list[dict]:
    return h.session.sent(h.settings.legacy_chat_id)


def buttons(payload: dict) -> list[dict]:
    rows = (payload.get("reply_markup") or {}).get("inline_keyboard", [])
    return [b for row in rows for b in row]


def even_day(after: date) -> date:
    return after if after.toordinal() % 2 == 0 else after + timedelta(days=1)


# --- pure scheduling (R70-R73) ---------------------------------------------------------------
def test_digest_is_due_only_on_sunday_inside_its_window():
    sunday = at(SUN, 20)
    assert jobs.due_key(DIGEST, local(sunday), 0) == "2026-12-06"
    assert jobs.due_key(DIGEST, local(sunday - 1), 0) is None
    assert jobs.due_key(DIGEST, local(sunday + 3599), 0) == "2026-12-06"
    assert jobs.due_key(DIGEST, local(sunday + 3600), 0) is None
    assert jobs.due_key(DIGEST, local(at(SAT, 20)), 0) is None


def test_opening_window_ends_at_23_and_closing_crosses_midnight():
    assert jobs.due_key(OPEN, local(at(FRI, 21)), 0) == "2026-12-04"
    assert jobs.due_key(OPEN, local(at(FRI, 20, 59, 59)), 0) is None
    assert jobs.due_key(OPEN, local(at(FRI, 22, 59, 59)), 0) == "2026-12-04"
    assert jobs.due_key(OPEN, local(at(FRI, 23)), 0) is None
    assert jobs.due_key(CLOSE, local(at(FRI, 23, 59, 59)), 0) is None
    assert jobs.due_key(CLOSE, local(at(SAT, 0)), 0) == "2026-12-04"  # keyed by the Friday
    assert jobs.due_key(CLOSE, local(at(SAT, 0, 59, 59)), 0) == "2026-12-04"
    assert jobs.due_key(CLOSE, local(at(SAT, 1)), 0) is None


def test_a_run_before_the_baseline_is_never_due():
    sunday = at(SUN, 20)
    assert jobs.due_key(DIGEST, local(sunday + 600), sunday + 1) is None
    assert jobs.due_key(DIGEST, local(sunday + 600), sunday) == "2026-12-06"


def test_question_runs_on_even_ordinals_only():
    days = [date(2026, 12, 1) + timedelta(days=i) for i in range(10)]
    hits = [d for d in days if jobs.due_key(QUESTION, local(at((d.year, d.month, d.day), 12)), 0)]
    assert hits == [d for d in days if d.toordinal() % 2 == 0] and len(hits) == 5
    assert (
        jobs.due_key(QUESTION, local(at((hits[0].year, hits[0].month, hits[0].day), 11)), 0) is None
    )


def test_question_cycle_has_no_early_repeat_over_more_than_120_days():
    keys = []
    for i in range(300):
        d = date(2026, 12, 1) + timedelta(days=i)
        key = jobs.due_key(QUESTION, local(at((d.year, d.month, d.day), 12)), 0)
        if key:
            keys.append(key)
    asked = [jobs.question_for(k) for k in keys]
    n = len(QUESTIONS)
    assert len(keys) == 150 and len(asked) > 120
    for i in range(len(asked) - n + 1):
        assert len(set(asked[i : i + n])) == n  # any full cycle shows every question once
    assert asked[0] == asked[n] and set(asked) == set(QUESTIONS)


@pytest.mark.parametrize("day", [(2026, 3, 29), (2026, 10, 25)])
def test_digest_on_dst_days_keeps_its_wall_clock_time(day):
    assert jobs.due_key(DIGEST, local(at(day, 20)), 0) == f"{day[0]}-{day[1]:02d}-{day[2]}"
    assert jobs.due_key(DIGEST, local(at(day, 19, 59)), 0) is None
    assert jobs.due_key(DIGEST, local(at(day, 20) + 3600), 0) is None


def test_gap_and_fold_hours_use_real_instants():
    job = dataclasses.replace(DIGEST, at=time(3, 30))
    gap = datetime(2026, 3, 29, 4, 30, tzinfo=KYIV)  # 03:30 never existed on that day
    assert jobs.due_key(job, gap, 0) == "2026-03-29"
    assert jobs.due_key(job, gap - timedelta(minutes=30), 0) is None
    assert jobs.due_key(job, gap + timedelta(minutes=60), 0) is None
    first = datetime(2026, 10, 25, 3, 30, tzinfo=KYIV, fold=0)
    second = datetime(2026, 10, 25, 3, 30, tzinfo=KYIV, fold=1)  # one real hour later
    assert jobs.due_key(job, first, 0) == "2026-10-25"
    assert jobs.due_key(job, second, 0) is None


# --- config (R75) ------------------------------------------------------------------------------
def test_toggles_default_on_and_are_validated():
    s = load_settings(ENV)
    assert (s.digest_enabled, s.question_enabled, s.night_enabled) == (True, True, True)
    off = load_settings({**ENV, "DIGEST_ENABLED": "0", "CONFESSION_NIGHT_ENABLED": "0"})
    assert (off.digest_enabled, off.question_enabled, off.night_enabled) == (False, True, False)
    assert load_settings({**ENV, "QUESTION_ENABLED": " "}).question_enabled is True
    for name in ("DIGEST_ENABLED", "QUESTION_ENABLED", "CONFESSION_NIGHT_ENABLED"):
        for bad in ("yes", "2", "true", "01"):
            with pytest.raises(ConfigError) as err:
                load_settings({**ENV, name: bad})
            assert err.value.var == name and bad not in str(err.value)


# --- the night, the question, the wire format -------------------------------------------------
def test_night_opens_and_closes_once_with_a_confession_button(h):
    start(h, at(FRI, 20, 30))
    tick(h, at(FRI, 21))
    assert len(posts(h)) == 1
    opening = posts(h)[0]
    assert opening["text"] == texts.NIGHT_OPEN and texts.RULES in opening["text"]
    assert [b.get("url") for b in buttons(opening)] == [
        f"https://t.me/gossip_test_bot?start=c_{h.token}"
    ]
    assert all("callback_data" not in b for b in buttons(opening))
    tick(h, at(FRI, 21, 1))
    tick(h, at(SAT, 0))
    assert [p["text"] for p in posts(h)] == [texts.NIGHT_OPEN, texts.NIGHT_CLOSE]
    assert not buttons(posts(h)[1])
    tick(h, at(SAT, 0, 30))
    assert len(posts(h)) == 2 and h.db.get_run("night_close") == "2026-12-04"


def test_wire_payload_is_plain_text_without_previews_or_parse_mode(h):
    start(h, at(FRI, 20))
    tick(h, at(FRI, 21))
    p = posts(h)[0]
    assert "parse_mode" not in p and "entities" not in p
    assert p["link_preview_options"] == {"is_disabled": True}
    assert h.session.sent(method="ForwardMessage") == []


def test_question_post_carries_only_the_reply_button(h):
    day = even_day(date(2026, 12, 1))
    d = (day.year, day.month, day.day)
    start(h, at(d, 11))
    tick(h, at(d, 12))
    (post,) = posts(h)
    key = day.isoformat()
    assert post["text"] == texts.QUESTION_POST.format(question=jobs.question_for(key))
    assert [(b["text"], b["url"]) for b in buttons(post)] == [
        (texts.BTN_TELL_GROUP, f"https://t.me/gossip_test_bot?start=g_{h.token}")
    ]
    assert "parse_mode" not in post
    tick(h, at(d, 12, 5))
    assert len(posts(h)) == 1
    odd = day + timedelta(days=1)
    tick(h, at((odd.year, odd.month, odd.day), 12))
    assert len(posts(h)) == 1


def test_no_user_data_in_group_posts_or_logs(h):
    stream = io.StringIO()
    logs.setup_logging(stream)
    h.seed(uid=USER, day="2026-12-02")
    h.session.script("SendMessage", RuntimeError(f"boom {USER}"), GROUP)
    start(h, at(FRI, 20))
    tick(h, at(FRI, 21))
    tick(h, at(SUN, 20))
    blob = "\n".join(p["text"] for p in posts(h)) + stream.getvalue()
    assert str(USER) not in blob and not re.search(r"[0-9a-f]{64}", blob)
    assert "bot_post_failed exc=RuntimeError status=night_open" in stream.getvalue()


# --- R73: first start, restart, atomic claims -------------------------------------------------
def test_first_start_never_sends_a_run_that_passed_before_it(h):
    start(h, at(FRI, 21, 30))
    assert h.db.get_run("since:night") == str(at(FRI, 21, 30))
    tick(h, at(FRI, 21, 31))
    tick(h, at(SAT, 0))  # the closing needs the opening
    assert posts(h) == [] and h.db.get_run("night_open") is None


def test_restart_inside_the_window_makes_up_the_missed_run_once(h):
    start(h, at(FRI, 20))
    tick(h, at(FRI, 20, 30))
    h.clock.wall = at(FRI, 21, 20)
    h.restart()
    jobs.prepare(h.ctx)
    assert h.db.get_run("since:night") == str(at(FRI, 20))  # baseline survives restarts
    tick(h, at(FRI, 21, 20))
    tick(h, at(FRI, 21, 21))
    assert [p["text"] for p in posts(h)] == [texts.NIGHT_OPEN]


def test_restart_after_the_window_skips_the_run(h):
    start(h, at(FRI, 20))
    h.restart()
    jobs.prepare(h.ctx)
    tick(h, at(FRI, 23))
    assert posts(h) == []


def test_restart_between_claim_and_send_never_sends(h):
    start(h, at(FRI, 20))
    assert h.db.claim_run("night_open", "2026-12-04")  # the process died right after this
    h.restart()
    jobs.prepare(h.ctx)
    tick(h, at(FRI, 21, 10))
    assert posts(h) == []
    tick(h, at(SAT, 0))  # and the closing still follows the recorded opening
    assert [p["text"] for p in posts(h)] == [texts.NIGHT_CLOSE]


def test_concurrent_ticks_send_once(h):
    start(h, at(FRI, 20))
    h.clock.wall = at(FRI, 21)

    async def go():
        await asyncio.gather(*(jobs.tick(h.ctx, h.bot) for _ in range(5)))

    h.run(go())
    assert len(posts(h)) == 1


def test_claims_are_monotonic_and_closing_needs_the_same_night(h):
    db = h.db
    assert db.claim_run("digest", "2026-12-06") and not db.claim_run("digest", "2026-12-06")
    assert not db.claim_run("digest", "2026-11-29")
    assert db.claim_run("digest", "2026-12-13")
    assert not db.claim_run("night_close", "2026-12-04", "night_open")
    db.claim_run("night_open", "2026-11-27")
    assert not db.claim_run("night_close", "2026-12-04", "night_open")
    db.claim_run("night_open", "2026-12-04")
    assert db.claim_run("night_close", "2026-12-04", "night_open")
    assert not db.claim_run("night_close", "2026-12-04", "night_open")


@pytest.mark.parametrize(
    "exc",
    [
        TelegramBadRequest(method=SEND, message="Bad Request: nope"),
        TelegramForbiddenError(method=SEND, message="Forbidden: kicked"),
        TelegramRetryAfter(method=SEND, message="Too Many Requests", retry_after=5),
        TelegramNetworkError(method=SEND, message="net"),
        RuntimeError("boom"),
        TimeoutError(),
    ],
    ids=lambda e: type(e).__name__,
)
def test_no_failure_is_ever_retried(h, exc):
    start(h, at(FRI, 20))
    h.session.script("SendMessage", exc, GROUP)
    tick(h, at(FRI, 21))
    tick(h, at(FRI, 21, 1))
    tick(h, at(FRI, 22))
    assert len(posts(h)) == 1  # only the failed attempt
    assert h.db.get_run("night_open") == "2026-12-04" and not h.rt.halted


def test_migration_to_another_chat_moves_the_group_and_skips_the_dependent_post(h):
    start(h, at(FRI, 20))
    h.session.script(
        "SendMessage",
        TelegramMigrateToChat(method=SEND, message="migrated", migrate_to_chat_id=-1009876543210),
        GROUP,
    )
    tick(h, at(FRI, 21))
    assert not h.rt.halted and h.group_chat() == -1009876543210
    tick(h, at(SAT, 0))  # the open post failed definitely: the close must not follow
    assert len(posts(h)) == 1


def test_halted_claims_and_sends_nothing(h):
    start(h, at(FRI, 20))
    h.rt.halted = True
    tick(h, at(FRI, 21))
    assert posts(h) == [] and h.db.get_run("night_open") is None
    h.rt.halted = False
    tick(h, at(FRI, 21, 5))
    assert len(posts(h)) == 1


def test_a_failed_claim_sends_nothing(h, monkeypatch):
    start(h, at(FRI, 20))

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk")

    monkeypatch.setattr(GroupDB, "claim_run", broken)
    with pytest.raises(sqlite3.OperationalError):
        tick(h, at(FRI, 21))
    assert posts(h) == []


def test_claim_rolls_back_when_the_transaction_fails(h, monkeypatch):
    real = h.db.conn

    class Failing:
        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO bot_runs"):
                raise sqlite3.OperationalError("full")
            return real.execute(sql, *args)

    monkeypatch.setattr(h.db, "conn", Failing())
    with pytest.raises(sqlite3.OperationalError):
        h.db.claim_run("digest", "2026-12-06")
    monkeypatch.undo()
    assert h.db.get_run("digest") is None
    assert real.in_transaction is False


# --- R75: toggles ------------------------------------------------------------------------------
def test_disabled_jobs_claim_and_send_nothing_and_never_back_send(h):
    off = dataclasses.replace(
        h.settings, digest_enabled=False, question_enabled=False, night_enabled=False
    )
    h.ctx.settings = off
    h.seed(day="2026-12-02")
    start(h, at(FRI, 20))
    tick(h, at(FRI, 21))
    tick(h, at(SAT, 0))
    tick(h, at(SUN, 20))
    assert posts(h) == [] and h.rows("SELECT * FROM bot_runs") == []
    h.ctx.settings = h.settings  # switched on after the Friday opening, at 21:30
    start(h, at(FRI, 21, 30))
    tick(h, at(FRI, 21, 31))
    tick(h, at(SAT, 0))
    assert posts(h) == []
    tick(h, at(SUN, 20))  # the next run in the future is sent
    assert len(posts(h)) == 1


def test_each_toggle_is_independent(h):
    h.ctx.settings = dataclasses.replace(h.settings, night_enabled=False)
    d = even_day(date(2026, 12, 1))
    day = (d.year, d.month, d.day)
    start(h, at(day, 11))
    tick(h, at(day, 12))
    assert len(posts(h)) == 1 and posts(h)[0]["text"].startswith("Питання")
    assert h.db.get_run("since:night") is None and h.db.get_run("since:question")


def test_switching_a_job_off_drops_its_baseline(h):
    start(h, at(FRI, 20))
    assert h.db.get_run("since:digest")
    h.ctx.settings = dataclasses.replace(h.settings, digest_enabled=False)
    jobs.prepare(h.ctx)
    assert h.db.get_run("since:digest") is None and h.db.get_run("since:night")


def test_without_a_baseline_nothing_runs(h):
    h.clock.wall = at(FRI, 21)
    tick(h, at(FRI, 21))
    assert posts(h) == [] and h.db.get_run("night_open") is None


# --- R70: digest -------------------------------------------------------------------------------
def digest_posts(h):
    return [p for p in posts(h) if p["text"].startswith("Тижневий")]


def test_digest_counts_formats_week_boundary_and_exclusions(h):
    g = h.seed(day="2026-11-30")  # Monday of the week
    h.seed(day="2026-12-06", fmt="confession")
    h.seed(day="2026-12-03", fmt="poll")
    h.seed(kind="reply", parent=g, day="2026-12-04")
    h.seed(day="2026-11-29")  # previous Sunday
    h.seed(day="2026-12-07")  # after the run
    for status in ("unknown", "deleted", "failed", "pending"):
        h.seed(status=status, day="2026-12-02")
    start(h, at(SUN, 19))
    tick(h, at(SUN, 20))
    (post,) = digest_posts(h)
    assert texts.DIGEST.format(gossip=1, confessions=1, polls=1, replies=1) in post["text"]
    assert not buttons(post) and "parse_mode" not in post
    assert h.db.get_run("digest") == "2026-12-06"
    tick(h, at(SUN, 20, 10))
    assert len(digest_posts(h)) == 1


def test_digest_lists_at_most_ten_newest_links(h):
    ids = [h.seed(day="2026-12-02") for _ in range(12)]
    start(h, at(SUN, 19))
    tick(h, at(SUN, 20))
    text = digest_posts(h)[0]["text"]
    links = re.findall(r"https://t\.me/c/1234567890/(\d+)", text)
    assert links == [str(5000 + i) for i in reversed(ids[2:])]
    assert texts.DIGEST_LINKS_HEADER in text and "Плітки: 12" in text


def test_digest_links_skip_disappearing_and_dead_rows_but_count_published(h):
    keep = h.seed(day="2026-12-02")
    ttl = h.seed(day="2026-12-02", delete_at=at(SUN, 22))
    h.seed(status="unknown", day="2026-12-02")
    h.seed(status="deleted", day="2026-12-02")
    start(h, at(SUN, 19))
    tick(h, at(SUN, 20))
    text = digest_posts(h)[0]["text"]
    assert f"/{5000 + keep}" in text and f"/{5000 + ttl}" not in text
    assert "Плітки: 2" in text and text.count("https://") == 1


def test_digest_with_only_disappearing_posts_has_counts_and_no_link_block(h):
    h.seed(day="2026-12-02", delete_at=at(SUN, 22))
    start(h, at(SUN, 19))
    tick(h, at(SUN, 20))
    text = digest_posts(h)[0]["text"]
    assert "Плітки: 1" in text and "https://" not in text and texts.DIGEST_LINKS_HEADER not in text


def test_digest_has_no_links_outside_a_supergroup(tmp_path):
    h = Harness(tmp_path / "g.db", GROUP_CHAT_ID="-555")
    h.seed(chat=-555, day="2026-12-02")
    assert access.group_link(-555, 1) is None
    start(h, at(SUN, 19))
    tick(h, at(SUN, 20))
    (post,) = posts(h)
    assert "Плітки: 1" in post["text"] and "https://" not in post["text"]


def test_empty_week_sends_nothing_but_is_recorded(h):
    h.seed(day="2026-11-20")  # an older week only
    start(h, at(SUN, 19))
    tick(h, at(SUN, 20))
    assert posts(h) == [] and h.db.get_run("digest") == "2026-12-06"
    h.seed(day="2026-12-05")  # too late for this run
    tick(h, at(SUN, 20, 30))
    assert posts(h) == []


@pytest.mark.parametrize("day", [(2026, 3, 29), (2026, 10, 25)])
def test_digest_is_sent_on_dst_sundays(h, day):
    monday = date(*day) - timedelta(days=6)
    h.seed(day=(monday + timedelta(days=2)).isoformat())
    start(h, at(day, 19))
    tick(h, at(day, 19, 59))
    assert posts(h) == []
    tick(h, at(day, 20))
    assert len(digest_posts(h)) == 1


def test_week_counts_and_links_queries_are_scoped_to_the_chat(h):
    h.seed(chat=-1009999999999, day="2026-12-02")
    assert h.db.week_counts("2026-11-30", "2026-12-06") == (0, 0, 0, 0)
    assert h.db.week_links("2026-11-30", "2026-12-06", 10) == []


# --- loop lifecycle ----------------------------------------------------------------------------
def test_loop_survives_errors_and_is_cancelled_at_shutdown(h, monkeypatch):
    calls = []

    async def flaky(ctx, bot):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("secret-marker")

    monkeypatch.setattr(jobs, "tick", flaky)
    stream = io.StringIO()
    logs.setup_logging(stream)
    h.ctx.jobs_interval = 0.01

    async def go():
        await h.dp.emit_startup(bot=h.bot)
        assert h.ctx.jobs_task is not None
        for _ in range(300):
            if len(calls) >= 3:
                break
            await asyncio.sleep(0.01)
        assert not h.ctx.jobs_task.done()
        await h.dp.emit_shutdown()

    h.run(go())
    assert len(calls) >= 3 and h.ctx.jobs_task is None
    assert "jobs_tick_failed exc=RuntimeError" in stream.getvalue()
    assert "secret-marker" not in stream.getvalue()


def test_startup_records_baselines_for_enabled_jobs(h):
    async def go():
        await h.dp.emit_startup(bot=h.bot)
        await h.dp.emit_shutdown()

    h.run(go())
    assert {r[0] for r in h.rows("SELECT job FROM bot_runs")} == {
        "since:digest",
        "since:question",
        "since:night",
    }


# --- deep link ?start=c ------------------------------------------------------------------------
def test_start_c_opens_a_confession_draft(h):
    h.run(h.say(USER, "/start c"))
    draft = h.ctx.drafts.get(USER)
    assert draft.format == "confession" and draft.state == drafts.ASK and draft.kind == "gossip"
    assert texts.PROMPT_CONFESS.split("{")[0] in h.last_texts()


def test_start_c_discards_an_existing_draft_first(h):
    h.run(h.draft("one"))
    old = h.ctx.drafts.get(USER)
    assert old.state == drafts.PREVIEW
    h.run(h.say(USER, "/start c"))
    new = h.ctx.drafts.get(USER)
    assert new is not old and new.format == "confession" and new.state == drafts.ASK
    assert texts.DRAFT_DISCARDED in [d["text"] for d in h.dms()]


def test_start_c_over_an_ask_draft(h):
    h.run(h.say(USER, texts.BTN_POLL))
    h.run(h.say(USER, "/start c"))
    assert h.ctx.drafts.get(USER).format == "confession"


def test_start_c_while_sending_is_refused_and_keeps_the_draft(h):
    h.run(h.draft("one"))
    draft = h.ctx.drafts.get(USER)
    draft.state = drafts.SENDING
    h.run(h.say(USER, "/start c"))
    assert h.ctx.drafts.get(USER) is draft and draft.format == "gossip"
    assert h.last_texts() == texts.ALREADY_PUBLISHING


def test_start_c_for_a_non_member_is_refused(h):
    outsider = 777000111
    h.run(h.say(outsider, "/start c"))
    assert h.ctx.drafts.get(outsider) is None
    assert h.last_texts(outsider) == texts.NOT_MEMBER


def test_start_c_for_a_leaver_drops_their_draft(h):
    h.run(h.draft("one"))
    h.session.members.pop(USER)
    h.run(h.say(USER, "/start c"))
    assert h.ctx.drafts.get(USER) is None and h.last_texts() == texts.NOT_MEMBER


def test_start_c_when_membership_is_unavailable_fails_closed(h):
    h.session.script("GetChatMember", TelegramNetworkError(SEND, "net"))
    h.run(h.say(USER, "/start c"))
    assert h.ctx.drafts.get(USER) is None and h.last_texts() == texts.MEMBERSHIP_UNAVAILABLE


@pytest.mark.parametrize("payload", ["c_1", "C", "cc", "c ", "c;", "g_c", "c\n1"])
def test_start_with_a_malformed_c_payload_is_invalid(payload):
    assert access.parse_start(payload) is None


def test_confession_from_the_deep_link_publishes_as_a_confession(h):
    h.run(h.say(USER, "/start c"))
    h.run(h.say(USER, "Ось таке"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    (post,) = posts(h)
    assert post["text"].startswith("🕯 Сповідь №")
    assert h.rows("SELECT format FROM publications") == [("confession",)]


# --- R76: schema 3 -----------------------------------------------------------------------------
def table_names(path) -> set[str]:
    raw = sqlite3.connect(path)
    try:
        return {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        raw.close()


def test_fresh_database_is_current_version_with_the_runs_table(tmp_path):
    d = Database(str(tmp_path / "n.db"))
    assert d.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    cols = [(r[1], r[2]) for r in d.conn.execute("PRAGMA table_info(bot_runs)")]
    assert cols == [("group_id", "INTEGER"), ("job", "TEXT"), ("period", "TEXT")]
    d.close()


def test_migration_1_to_3_keeps_rows_and_starts_with_an_empty_runs_table(tmp_path):
    path = tmp_path / "v1.db"
    before = make_v1(path)
    d = Database(str(path))
    assert d.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    assert old_rows(d.conn) == settled(before)
    assert d.conn.execute("SELECT count(*) FROM bot_runs").fetchone()[0] == 0
    d.close()


def make_v2(path) -> list[tuple]:
    rows = make_v1(path)
    raw = sqlite3.connect(path, isolation_level=None)
    for stmt in dbmod.MIGRATION_1_2:
        raw.execute(stmt)
    raw.execute("PRAGMA user_version=2")
    raw.close()
    return rows


def test_migration_2_to_3_keeps_everything(tmp_path):
    path = tmp_path / "v2.db"
    before = make_v2(path)
    d = Database(str(path))
    assert d.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    assert old_rows(d.conn) == settled(before)
    d.close()
    again = Database(str(path))  # idempotent
    assert again.conn.execute("PRAGMA user_version").fetchone()[0] == 4
    again.close()


@pytest.mark.parametrize("version", [1, 2])
def test_failed_migration_to_3_rolls_back_to_the_old_version(tmp_path, monkeypatch, version):
    path = tmp_path / "m.db"
    before = make_v1(path) if version == 1 else make_v2(path)
    monkeypatch.setattr(dbmod, "MIGRATION_2_3", (*dbmod.MIGRATION_2_3, "SELECT * FROM nowhere"))
    with pytest.raises(sqlite3.OperationalError):
        Database(str(path))
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == version
    assert "bot_runs" not in {r[0] for r in raw.execute("SELECT name FROM sqlite_master")}
    assert raw.execute("SELECT count(*) FROM publications").fetchone()[0] == len(before)
    raw.close()
    monkeypatch.undo()
    Database(str(path)).close()


def test_version_5_is_refused(tmp_path):
    path = tmp_path / "f.db"
    d = Database(str(path))
    d.conn.execute("PRAGMA user_version=5")
    d.close()
    with pytest.raises(dbmod.SchemaError):
        Database(str(path))
    assert "bot_runs" in table_names(path)


def test_runs_table_constraints(h):
    for job, period in (("", "x"), ("j" * 33, "x"), ("j", ""), ("j", "p" * 33)):
        with pytest.raises(sqlite3.IntegrityError):
            h.db.conn.execute("INSERT INTO bot_runs VALUES (?, ?, ?)", (h.group.id, job, period))


def test_flood_pause_does_not_burn_a_claim(h):
    day = even_day(date(2026, 3, 2))
    noon = at((day.year, day.month, day.day), 12)
    start(h, noon - 3600)
    h.rt.flood_until = h.clock.mono + 30
    tick(h, noon)
    assert not posts(h) and h.db.get_run("question") is None
    h.rt.flood_until = 0.0
    tick(h, noon + 60)
    assert len(posts(h)) == 1 and h.db.get_run("question") == day.isoformat()
