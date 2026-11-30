"""Bot-authored group posts (R70-R76): weekly digest, question of the day, confession night.

At most once (R73): a run is claimed in the database, in the same synchronous transaction that
records it, BEFORE anything is sent; an ambiguous or failed send is never retried. These posts are
not publications (R74): no number, quota, owner or statistics. The scheduling rule is the pure
function ``due_key``; the rest is a 60 s loop like ``handlers.ttl_loop``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.exceptions import TelegramMigrateToChat, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import access, groups, logs, texts
from bot.groups import GroupContext
from bot.publish import is_definite, rights_lost
from bot.questions import QUESTIONS
from bot.ui import NO_PREVIEW

if TYPE_CHECKING:
    from bot.handlers import AppContext

JOBS_SECONDS = 60.0
JOBS_BUDGET = 20  # group sends per tick over all groups: 100 groups need 5 ticks (s9)
DIGEST_LINKS = 10
SINCE_PREFIX = "since:"
FAILED_PREFIX = "failed:"
_MAKE_UP = timedelta(minutes=60)


@dataclass(frozen=True)
class Job:
    name: str
    toggle: str  # digest | question | night: the env switch that owns this job
    at: time  # local wall-clock time on the run date
    grace: timedelta  # a missed run is made up only while now is inside [at, at + grace)
    weekday: int | None  # None: days with an even date ordinal
    key_shift: int = 0  # period key = run date minus this many days
    needs: str | None = None  # job whose claim for the same period must exist first

    def runs_on(self, day: date) -> bool:
        return (
            day.weekday() == self.weekday if self.weekday is not None else day.toordinal() % 2 == 0
        )

    def key(self, day: date) -> str:
        return (day - timedelta(days=self.key_shift)).isoformat()


JOBS = (
    Job("digest", "digest", time(20, 0), _MAKE_UP, weekday=6),
    Job("question", "question", time(12, 0), _MAKE_UP, weekday=None),
    Job("night_open", "night", time(21, 0), timedelta(hours=2), weekday=4),
    Job("night_close", "night", time(0, 0), _MAKE_UP, weekday=5, key_shift=1, needs="night_open"),
)


def due_key(job: Job, now: datetime, since: float) -> str | None:
    """Period key of the run that is due at ``now`` (aware, local), else None (R73).

    A run is due from its scheduled instant (inclusive) until ``grace`` later (exclusive) and only
    if that instant is not before ``since``, the epoch from which the job has been enabled.
    Instants, not wall-clock differences, so DST days and midnight crossings stay exact.
    """
    now_ts = now.timestamp()
    for back in (0, 1):  # the run date is today, or yesterday for a run after midnight
        day = now.date() - timedelta(days=back)
        if not job.runs_on(day):
            continue
        start = datetime.combine(day, job.at, tzinfo=now.tzinfo).timestamp()
        if since <= start <= now_ts < start + job.grace.total_seconds():
            return job.key(day)
    return None


def question_for(key: str) -> str:
    """One step per run (even ordinals are two days apart): no repeat before a full cycle."""
    return QUESTIONS[date.fromisoformat(key).toordinal() // 2 % len(QUESTIONS)]


def enabled_toggles(ctx: AppContext) -> set[str]:
    s = ctx.settings
    flags = {"digest": s.digest_enabled, "question": s.question_enabled, "night": s.night_enabled}
    return {name for name, on in flags.items() if on}


def prepare(ctx: AppContext) -> None:
    """Per process start and per active group: a job enabled for the first time gets its baseline
    (now); a disabled one loses it, so turning it on later never back-sends (R73, R75). Never
    raises."""
    try:
        for group in groups.active(ctx.db):
            prepare_group(ctx, group)
    except Exception as exc:
        logs.event("jobs_prepare_failed", exc=type(exc).__name__)


def prepare_group(ctx: AppContext, group: groups.Group) -> None:
    """Baselines of one group; also called when a group becomes active (no back-sends, R73)."""
    on = enabled_toggles(ctx)
    gdb = GroupContext.for_system(ctx, group).db
    for toggle in ("digest", "question", "night"):
        if toggle in on:
            gdb.put_run_if_absent(SINCE_PREFIX + toggle, str(ctx.now()))
        else:
            gdb.drop_run(SINCE_PREFIX + toggle)


def _url_markup(username: str, label: str, payload: str) -> InlineKeyboardMarkup | None:
    if not username:
        return None
    url = f"https://t.me/{username}?start={payload}"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, url=url)]])


def digest_text(gc: GroupContext, key: str) -> str | None:
    """Counts for Monday..key plus the newest links; None for a week without publications."""
    chat_id = gc.group.chat_id
    end = date.fromisoformat(key)
    start = (end - timedelta(days=end.weekday())).isoformat()
    gossip, confessions, polls, replies = gc.db.week_counts(start, key)
    if gossip + confessions + polls + replies == 0:
        return None
    text = texts.DIGEST.format(gossip=gossip, confessions=confessions, polls=polls, replies=replies)
    if access.group_link(chat_id, 1) is None:
        return text
    lines = []
    for number, message_id in gc.db.week_links(start, key, DIGEST_LINKS):
        link = access.group_link(chat_id, message_id)
        lines.append(texts.DIGEST_LINK.format(number=number, link=link))
    if not lines:
        return text
    return f"{text}\n\n{texts.DIGEST_LINKS_HEADER}\n" + "\n".join(lines)


def build(gc: GroupContext, job: Job, key: str) -> tuple[str, InlineKeyboardMarkup | None] | None:
    if job.name == "digest":
        text = digest_text(gc, key)
        return (text, None) if text else None
    username, token = gc.app.bot_username, gc.group.token
    if job.name == "question":
        markup = _url_markup(username, texts.BTN_TELL_GROUP, f"g_{token}")
        return texts.QUESTION_POST.format(question=question_for(key)), markup
    if job.name == "night_open":
        return texts.NIGHT_OPEN, _url_markup(username, texts.BTN_CONFESS, f"c_{token}")
    return texts.NIGHT_CLOSE, None


async def send_announcement(
    bot: Bot, chat_id: int, text: str, markup: InlineKeyboardMarkup | None
) -> int:
    """The only group send that is not a publication: plain text, no previews, URL buttons."""
    msg = await bot.send_message(
        chat_id,
        text,
        parse_mode=None,
        link_preview_options=NO_PREVIEW,
        reply_markup=markup,
    )
    return msg.message_id


async def run_job(gc: GroupContext, bot: Bot, job: Job, key: str) -> None:
    """After the claim: build and send once. No retry of any failure."""
    built = build(gc, job, key)
    if built is None:
        logs.event("bot_post_skipped", status=job.name)
        return
    try:
        await send_announcement(bot, gc.group.chat_id, *built)
    except TelegramMigrateToChat as exc:
        groups.handle_migration(gc.app, gc.group.chat_id, exc.migrate_to_chat_id)
        logs.event("bot_post_failed", status=job.name, exc="TelegramMigrateToChat")
        gc.db.claim_run(FAILED_PREFIX + job.name, key)  # definite: dependent runs must not follow
    except Exception as exc:
        logs.event("bot_post_failed", status=job.name, exc=type(exc).__name__)
        note_flood(gc, exc)
        if rights_lost(exc):
            gc.rt.dirty = True
        if is_definite(exc):  # certainly not delivered: dependent runs must not follow
            gc.db.claim_run(FAILED_PREFIX + job.name, key)
    else:
        logs.event("bot_post_sent", status=job.name)


def note_flood(gc: GroupContext, exc: Exception) -> None:
    """D37-6: Telegram rate-limited this group; its loops pause until then."""
    if isinstance(exc, TelegramRetryAfter):
        gc.rt.flood_until = gc.app.mono() + exc.retry_after


def paused(gc: GroupContext) -> bool:
    return gc.rt.halted or gc.app.mono() < gc.rt.flood_until or gc.moved()


async def pace(ctx: AppContext) -> None:
    """Between two group sends: stay below Telegram's 30 messages a second."""
    if ctx.job_pace > 0:
        await asyncio.sleep(ctx.job_pace)


async def send_welcome(gc: GroupContext, bot: Bot) -> bool:
    """R79: once per activation and at most once per 24 h, claimed before the send (s6)."""
    ctx = gc.app
    if paused(gc):  # nothing is claimed: the welcome stays armed for a later tick
        return False
    if not groups.claim_welcome(ctx.db, gc.group.id, ctx.now()):
        return False
    markup = _url_markup(ctx.bot_username, texts.BTN_WELCOME, f"j_{gc.group.token}")
    try:
        await send_announcement(bot, gc.group.chat_id, texts.WELCOME_GROUP, markup)
    except TelegramMigrateToChat as exc:
        groups.handle_migration(ctx, gc.group.chat_id, exc.migrate_to_chat_id)
        logs.event("welcome_failed", exc="TelegramMigrateToChat")
    except Exception as exc:  # never retried: a lost welcome is better than a duplicate
        logs.event("welcome_failed", exc=type(exc).__name__)
        note_flood(gc, exc)
        if rights_lost(exc):
            gc.rt.dirty = True
    else:
        logs.event("welcome_sent")
    return True


async def tick_group(
    gc: GroupContext, bot: Bot, on: set[str], now: datetime, budget: int = JOBS_BUDGET
) -> tuple[int, bool]:
    """One group's due jobs; a halted or flooded group is skipped before any claim.

    Returns (sends made, whether the group was fully looked at within the budget)."""
    ctx = gc.app
    used = 0
    for job in JOBS:
        if paused(gc):
            return used, True
        if job.toggle not in on:
            continue
        since = gc.db.get_run(SINCE_PREFIX + job.toggle)
        if since is None:
            continue
        key = due_key(job, now, float(since))
        if key is None:
            continue
        if job.needs and gc.db.get_run(FAILED_PREFIX + job.needs) == key:
            continue
        if used >= budget:
            return used, False
        if not gc.db.claim_run(job.name, key, job.needs):
            continue
        await run_job(gc, bot, job, key)
        used += 1
        await pace(ctx)
    return used, True


def rotated(found: list[groups.Group], cursor: int) -> list[groups.Group]:
    """Groups from ``cursor`` on, then the rest: a budget that runs out never starves the same
    groups twice in a row."""
    return [g for g in found if g.id >= cursor] + [g for g in found if g.id < cursor]


async def tick(ctx: AppContext, bot: Bot) -> None:
    """All active groups, at most JOBS_BUDGET sends (welcome posts included) per tick."""
    on = enabled_toggles(ctx)
    now = datetime.fromtimestamp(ctx.now(), ctx.settings.tz)
    welcome = set(groups.welcome_due(ctx.db, ctx.now()))
    budget = JOBS_BUDGET
    order = rotated(groups.active(ctx.db), ctx.jobs_cursor)
    ctx.jobs_cursor = 0
    for group in order:
        if budget <= 0:
            ctx.jobs_cursor = group.id  # resume here: nobody is starved by the ones before
            return
        gc = GroupContext.for_system(ctx, group)
        if group.id in welcome and await send_welcome(gc, bot):
            budget -= 1
            await pace(ctx)
        used, complete = await tick_group(gc, bot, on, now, budget)
        budget -= used
        if not complete:
            ctx.jobs_cursor = group.id
            return


async def loop(ctx: AppContext, bot: Bot) -> None:
    """Every jobs_interval seconds; never dies on an exception, only on cancellation."""
    while True:
        try:
            await tick(ctx, bot)
        except Exception as exc:
            logs.event("jobs_tick_failed", exc=type(exc).__name__)
        await asyncio.sleep(ctx.jobs_interval)
