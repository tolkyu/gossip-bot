"""Group-side events: my_chat_member, migration service messages, reconcile (R77-R80, R89-R91).

Never reads the sender of a my_chat_member update: who added the bot is not our business (R77).
A payload may only register a row or lower a status; raising a status needs a live read
(``getChatMember`` of the bot itself), done by ``reconcile_group`` (docs/MULTITENANT.md s4).
No SQL here: every statement lives in ``bot.groups``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from aiogram import Bot, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
)
from aiogram.types import ChatMemberUpdated, Message

from bot import groups, jobs, limits, logs

if TYPE_CHECKING:
    from bot.handlers import AppContext

DIRTY_PER_TICK = 5
GONE = (TelegramForbiddenError, TelegramNotFound)


def _migration_message(msg: Message) -> bool:
    """Only the two service-message fields of a group message are ever looked at."""
    return msg.chat.type in groups.GROUP_TYPES and bool(
        msg.migrate_to_chat_id or msg.migrate_from_chat_id
    )


def _registered_today(ctx: AppContext) -> int:
    """Registrations of today: the larger of the database and the in-memory count, so a purge
    (or a restart) cannot reopen the daily allowance."""
    day = _today(ctx)
    memory = ctx.reg_count if ctx.reg_day == day else 0
    return max(memory, groups.count_registered(ctx.db, day))


def _may_register(ctx: AppContext) -> bool:
    return _registered_today(ctx) < groups.MAX_REGISTRATIONS_PER_DAY


def _count_registration(ctx: AppContext) -> None:
    day = _today(ctx)
    if ctx.reg_day != day:
        ctx.reg_day, ctx.reg_count = day, 0
    ctx.reg_count += 1


def _mark_dirty(ctx: AppContext, chat_id: int) -> None:
    known = groups.by_chat(ctx.db, chat_id)
    if known is not None:
        ctx.runtime(known.id).dirty = True


def _today(ctx: AppContext) -> str:
    return limits.local_day(ctx.now(), ctx.settings.tz)


LEFT_MEMORY = 3600.0  # a chat we just left is not left again by repeated updates
LEFT_MAX = 1000


async def leave(bot: Bot, chat_id: int, ctx: AppContext | None = None) -> None:
    if ctx is not None:
        now = ctx.mono()
        for gone in [c for c, t in ctx.left.items() if now - t >= LEFT_MEMORY]:
            del ctx.left[gone]
        if chat_id in ctx.left:
            return
        if len(ctx.left) >= LEFT_MAX:
            del ctx.left[next(iter(ctx.left))]
        ctx.left[chat_id] = now
    try:
        await bot.leave_chat(chat_id)
    except Exception as exc:
        logs.event("leave_failed", exc=type(exc).__name__)


async def on_my_chat_member(event: ChatMemberUpdated, bot: Bot, ctx: AppContext) -> None:
    chat = event.chat
    if chat.type not in groups.GROUP_TYPES or not groups.valid_chat_id(chat.id):
        return  # channels and private chats are ignored (R77)
    member = event.new_chat_member
    if member.user.id != (ctx.bot_id or bot.id):
        return  # not about us: odd or forged payload
    if not ctx.chat_throttle.allow(chat.id, ctx.mono()):
        _mark_dirty(ctx, chat.id)  # dropped, but a live read will catch up
        return
    wanted = groups.want(member)
    known = groups.by_chat(ctx.db, chat.id)
    if known is None:
        if wanted == "inactive":
            return  # never stored for an unknown chat
        if not ctx.settings.registration_open or not _may_register(ctx):
            logs.event("group_registration_refused")
            await leave(bot, chat.id, ctx)  # nothing is stored for a chat we turn away
            return
        row, outcome = groups.register(
            ctx.db, chat.id, groups.clean_title(chat.title), _today(ctx), ctx.now()
        )
        if outcome == "full":
            logs.event("group_rows_full")
            await leave(bot, chat.id, ctx)
            return
        if row is not None:
            ctx.runtime(row.id).dirty = True
            if outcome == "created":
                _count_registration(ctx)
                logs.event("group_registered")
        return
    ctx.runtime(known.id).dirty = True  # every payload asks for a live read
    if wanted == "inactive":
        lowered = "inactive"
    elif known.status == "inactive":
        lowered = "pending"  # re-added: welcome armed again, a live read decides active
    elif known.status == "active" and wanted == "pending":
        lowered = "pending"  # demoted
    else:
        return  # raising needs a live read
    if groups.transition(ctx.db, known.id, lowered, ctx.now()) == lowered:
        logs.event("group_status", status=lowered)


async def on_migration_message(msg: Message, bot: Bot, ctx: AppContext) -> None:
    """Signals 1 and 2 of s5: reads ``chat.id`` and the two migrate fields only."""
    chat_id = msg.chat.id
    if not ctx.chat_throttle.allow(chat_id, ctx.mono()):
        _mark_dirty(ctx, chat_id)
        return
    if msg.migrate_to_chat_id:
        groups.handle_migration(ctx, chat_id, msg.migrate_to_chat_id)
    elif msg.migrate_from_chat_id:
        groups.handle_migration(ctx, msg.migrate_from_chat_id, chat_id)


def build_router() -> Router:
    router = Router(name="groups")
    router.my_chat_member.register(on_my_chat_member)
    router.message.register(on_migration_message, _migration_message)
    return router


# --- reconcile -----------------------------------------------------------------------------
async def _apply(ctx: AppContext, bot: Bot, group: groups.Group, wanted: str) -> None:
    now = ctx.now()
    status = groups.transition(ctx.db, group.id, wanted, now)
    if status == "capped":  # R90: 100 active groups; B5 makes room only from idle groups
        victim = groups.evictable(ctx.db, _today(ctx))
        if victim is not None:
            groups.transition(ctx.db, victim.id, "inactive", now)
            logs.event("group_evicted")
            await leave(bot, victim.chat_id, ctx)
            status = groups.transition(ctx.db, group.id, wanted, now)
        if status == "capped":
            logs.event("group_cap_reached")
            groups.transition(ctx.db, group.id, "pending", now)
    if status != group.status:
        logs.event("group_status", status=status)
        if status == "active":  # a group that becomes active never gets back-sends (R73)
            try:
                jobs.prepare_group(ctx, group)
            except Exception as exc:
                logs.event("jobs_prepare_failed", exc=type(exc).__name__)


async def reconcile_group(ctx: AppContext, bot: Bot, group: groups.Group) -> None:
    """One live read; transient errors keep ``dirty`` and change nothing (R78)."""
    rt = ctx.runtime(group.id)
    rt.dirty = False  # a payload arriving during the call sets it again and wins
    try:
        member = await bot.get_chat_member(group.chat_id, ctx.bot_id or bot.id)
        wanted = groups.want(member)
        chat = None
        if wanted != "inactive":
            try:
                chat = await bot.get_chat(group.chat_id)
            except TelegramMigrateToChat:
                raise
            except Exception as exc:  # the title is optional
                logs.event("group_title_failed", exc=type(exc).__name__)
    except TelegramMigrateToChat as exc:
        outcome = groups.handle_migration(ctx, group.chat_id, exc.migrate_to_chat_id)
        if outcome == "conflict":  # both rows stay; the old chat is gone
            groups.transition(ctx.db, group.id, "inactive", ctx.now())
            rt.halted = False
            rt.dirty = False
        return
    except GONE:
        groups.transition(ctx.db, group.id, "inactive", ctx.now())
        rt.halted = False
        return
    except TelegramBadRequest as exc:
        if "chat not found" in str(exc.message).lower():
            groups.transition(ctx.db, group.id, "inactive", ctx.now())
            rt.halted = False
            return
        rt.dirty = True
        logs.event("reconcile_failed", exc=type(exc).__name__)
        return
    except Exception as exc:
        rt.dirty = True
        logs.event("reconcile_failed", exc=type(exc).__name__)
        return
    current = groups.get(ctx.db, group.id)
    if current is None:
        return
    if current.chat_id != group.chat_id:
        rt.dirty = True  # migrated while we were waiting: the answer concerned the old chat
        return
    if chat is not None:
        if chat.type not in groups.GROUP_TYPES:
            wanted = "inactive"
        elif chat.title is not None:
            groups.set_title(ctx.db, group.id, groups.clean_title(chat.title))
    rt.halted = False  # D37-6: a successful live read ends the migration guard
    await _apply(ctx, bot, current, wanted)


async def _safe_reconcile(ctx: AppContext, bot: Bot, group: groups.Group) -> None:
    try:
        await reconcile_group(ctx, bot, group)
    except Exception as exc:
        ctx.runtime(group.id).dirty = True
        logs.event("reconcile_failed", exc=type(exc).__name__)


async def purge(ctx: AppContext, bot: Bot) -> None:
    for gid in groups.purge_inactive(ctx.db, ctx.now()):
        ctx.runtimes.pop(gid, None)
        logs.event("group_purged")
    for gid, chat_id in groups.purge_pending(ctx.db, ctx.now()):  # D37-2: leave as well
        ctx.runtimes.pop(gid, None)
        logs.event("group_purged")
        await leave(bot, chat_id, ctx)


async def startup_reconcile(ctx: AppContext, bot: Bot) -> None:
    """Every row, inactive ones too (B6), paced; nothing here is fatal (R89)."""
    await purge(ctx, bot)
    for group in groups.all_groups(ctx.db):
        await _safe_reconcile(ctx, bot, group)
        await asyncio.sleep(ctx.reconcile_pace)


async def reconcile_tick(ctx: AppContext, bot: Bot) -> None:
    """At most DIRTY_PER_TICK dirty groups per tick. The order rotates after the last group
    served, so groups whose live read keeps failing cannot starve the others."""
    await purge(ctx, bot)
    dirty = [gid for gid in sorted(ctx.runtimes) if ctx.runtimes[gid].dirty]
    cursor = ctx.reconcile_cursor
    order = [g for g in dirty if g > cursor] + [g for g in dirty if g <= cursor]
    done = 0
    for gid in order:
        if done >= DIRTY_PER_TICK:
            break
        rt = ctx.runtimes.get(gid)
        if rt is None or not rt.dirty:
            continue
        group = groups.get(ctx.db, gid)
        if group is None:
            ctx.runtimes.pop(gid, None)
            continue
        done += 1
        ctx.reconcile_cursor = gid
        await _safe_reconcile(ctx, bot, group)
        await asyncio.sleep(ctx.reconcile_pace)


async def reconcile_loop(ctx: AppContext, bot: Bot) -> None:
    """Startup reconcile, then every ``reconcile_interval`` seconds; dies only on cancellation."""
    try:
        await startup_reconcile(ctx, bot)
    except Exception as exc:
        logs.event("startup_reconcile_failed", exc=type(exc).__name__)
    while True:
        await asyncio.sleep(ctx.reconcile_interval)
        try:
            await reconcile_tick(ctx, bot)
        except Exception as exc:
            logs.event("reconcile_tick_failed", exc=type(exc).__name__)
