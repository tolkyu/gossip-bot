"""Publishing pipeline. ``send_post`` is the only code that sends publications to the group.

Bot-authored announcements (R74) are not publications: ``jobs.send_announcement`` sends those.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputPollOption,
    Message,
    ReplyParameters,
)

from bot import drafts, groups, limits, logs, texts
from bot.access import Refusal, enter
from bot.content import Content, render
from bot.ui import NO_PREVIEW

if TYPE_CHECKING:
    from bot.drafts import Draft
    from bot.groups import GroupContext

DEFINITE = (
    TelegramMigrateToChat,
    TelegramRetryAfter,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramUnauthorizedError,
    TelegramEntityTooLarge,
)


def is_definite(exc: BaseException) -> bool:
    """Telegram answered with a rejection. Anything else may have posted: ambiguous."""
    return isinstance(exc, DEFINITE)


def rights_lost(exc: BaseException) -> bool:
    """Telegram says the bot may no longer post or delete there: a live read must follow."""
    if isinstance(exc, TelegramForbiddenError):
        return True
    if not isinstance(exc, TelegramBadRequest):
        return False
    text = str(exc.message).lower()
    return "not enough rights" in text or "have no rights" in text or "chat_write_forbidden" in text


def parent_missing(exc: BaseException) -> bool:
    """Telegram says the replied-to message no longer exists."""
    if not isinstance(exc, TelegramBadRequest):
        return False
    text = str(exc.message).lower()
    return "replied" in text and "not found" in text


def group_buttons(bot_username: str, token: str, pub_id: int) -> InlineKeyboardMarkup:
    """Link buttons under a post; they carry the group token and the group's own number (R81)."""
    base = f"https://t.me/{bot_username}?start="
    rows = [
        [InlineKeyboardButton(text=texts.BTN_REPLY_ANON, url=f"{base}r_{token}_{pub_id}")],
        [
            InlineKeyboardButton(text=texts.BTN_TELL_GROUP, url=f"{base}g_{token}"),
            InlineKeyboardButton(text=texts.BTN_REPORT, url=f"{base}p_{token}_{pub_id}"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def deliver(
    bot: Bot,
    chat_id: int,
    content: Content,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
    reply_to: int | None = None,
) -> Message:
    """Plain-text/file_id send of one content item (never forward, never parse_mode)."""
    reply = (
        ReplyParameters(message_id=reply_to, allow_sending_without_reply=False)
        if reply_to
        else None
    )
    if content.kind == "poll":  # R65: plain question and options, anonymous, single answer
        return await bot.send_poll(
            chat_id,
            text,
            [InputPollOption(text=o, text_parse_mode=None) for o in content.options],
            question_parse_mode=None,
            is_anonymous=True,
            type="regular",
            allows_multiple_answers=False,
            reply_markup=markup,
            reply_parameters=reply,
        )
    if content.kind == "text":
        return await bot.send_message(
            chat_id,
            text,
            parse_mode=None,
            link_preview_options=NO_PREVIEW,
            reply_markup=markup,
            reply_parameters=reply,
        )
    assert content.file_id is not None
    spoiler = True if content.spoiler else None
    if content.kind == "photo":
        return await bot.send_photo(
            chat_id,
            content.file_id,
            caption=text,
            parse_mode=None,
            has_spoiler=spoiler,
            reply_markup=markup,
            reply_parameters=reply,
        )
    if content.kind == "video":
        return await bot.send_video(
            chat_id,
            content.file_id,
            caption=text,
            parse_mode=None,
            has_spoiler=spoiler,
            reply_markup=markup,
            reply_parameters=reply,
        )
    raise ValueError(content.kind)


async def send_post(
    bot: Bot,
    chat_id: int,
    content: Content,
    text: str,
    markup: InlineKeyboardMarkup,
    reply_to: int | None = None,
) -> int:
    """The only call that publishes to the group; returns the message id."""
    return (await deliver(bot, chat_id, content, text, markup, reply_to)).message_id


async def delete_post(gc: GroupContext, bot: Bot, message_id: int) -> str:
    """deleteMessage for owner and admin alike: "ok" | "failed" | "unclear" (D12). Never retried."""
    try:
        await bot.delete_message(gc.group.chat_id, message_id)
    except TelegramMigrateToChat as exc:
        groups.handle_migration(gc.app, gc.group.chat_id, exc.migrate_to_chat_id)
        return "failed"
    except TelegramRetryAfter as exc:
        gc.rt.flood_until = gc.app.mono() + exc.retry_after
        logs.event("delete_unclear", exc=type(exc).__name__)
        return "unclear"
    except TelegramBadRequest as exc:
        if "message to delete not found" in str(exc.message).lower():
            return "ok"
        gc.rt.dirty = gc.rt.dirty or rights_lost(exc)
        return "failed"
    except (TelegramForbiddenError, TelegramNotFound):
        gc.rt.dirty = True
        return "failed"
    except Exception as exc:
        logs.event("delete_unclear", exc=type(exc).__name__)
        return "unclear"
    return "ok"


@dataclass(frozen=True)
class Result:
    # published | not_member | unavailable | halted | cooldown | daily | parent_gone | failed
    # | unknown
    status: str
    value: int = 0  # seconds remaining or daily limit
    pub_id: int = 0
    message_id: int = 0
    kind: str = "gossip"
    format: str = "gossip"
    ttl: int = 0
    chat_id: int = 0  # chat the row was sent to (D33): links are built from it


async def confirm_publish(gc: GroupContext, bot: Bot, draft: Draft, uid: int) -> Result:
    """Run after the draft was claimed (state SENDING). Consumes or releases the draft."""
    ctx = gc.app
    kind = draft.kind
    extra = {"format": draft.format, "ttl": draft.ttl}
    if gc.rt.halted:
        draft.state = drafts.PREVIEW
        return Result("halted", kind=kind, **extra)
    try:
        entered = await enter(ctx, bot, uid, gc.group)
    except BaseException:
        draft.state = drafts.PREVIEW
        raise
    if isinstance(entered, Refusal):
        if entered.kind == "not_member":
            ctx.drafts.remove(uid, draft)
            return Result("not_member", kind=kind, **extra)
        draft.state = drafts.PREVIEW
        return Result(
            "unavailable" if entered.kind == "unavailable" else "halted", kind=kind, **extra
        )
    gc = entered
    fresh = gc.fresh()  # right before reserve: the status may have changed since entry
    if fresh is None or fresh.status != "active" or gc.rt.halted:
        draft.state = drafts.PREVIEW
        return Result("halted", kind=kind, **extra)
    try:
        res = limits.reserve(gc, uid, kind, draft.parent_id, draft.format, draft.ttl)
    except BaseException:
        draft.state = drafts.PREVIEW
        raise
    if isinstance(res, limits.Refused):
        if res.kind == "parent":
            ctx.drafts.remove(uid, draft)
            return Result("parent_gone", kind=kind, **extra)
        draft.state = drafts.PREVIEW
        return Result(res.kind, res.value, kind=kind, **extra)
    assert draft.content is not None and draft.intro is not None
    try:
        text = render(
            draft.content, draft.intro, res.pub_id, draft.parent_id, draft.format, draft.ttl
        )
        markup = group_buttons(ctx.bot_username, gc.group.token, res.pub_id)
    except BaseException:  # nothing was sent: a definite failure, release the reservation
        draft.state = drafts.PREVIEW
        limits.finalize_failed(gc, res)
        raise
    try:
        message_id = await send_post(
            bot, res.chat_id, draft.content, text, markup, res.parent_message_id
        )
    except asyncio.CancelledError:
        ctx.drafts.remove(uid, draft)
        limits.finalize_unknown(gc, res)  # synchronous: no cancellation point
        raise
    except Exception as exc:
        if is_definite(exc):
            logs.event("send_definite", exc=type(exc).__name__)
            if isinstance(exc, TelegramMigrateToChat):
                groups.handle_migration(ctx, res.chat_id, exc.migrate_to_chat_id)
            elif rights_lost(exc):
                gc.rt.dirty = True
            gone = parent_missing(exc)
            if gone:
                ctx.drafts.remove(uid, draft)
            else:
                draft.state = drafts.PREVIEW
            limits.finalize_failed(gc, res)
            if isinstance(exc, TelegramRetryAfter):
                gc.rt.flood_until = gc.app.mono() + exc.retry_after  # D37-6
                return Result("failed", int(exc.retry_after), res.pub_id, kind=kind, **extra)
            if gone and draft.parent_id is not None:
                gc.db.mark_deleted(draft.parent_id, ("published",))
                return Result("parent_gone", pub_id=res.pub_id, kind=kind, **extra)
            return Result("failed", pub_id=res.pub_id, kind=kind, **extra)
        logs.event("publish_unknown", exc=type(exc).__name__)
        ctx.drafts.remove(uid, draft)
        limits.finalize_unknown(gc, res)
        return Result("unknown", pub_id=res.pub_id, kind=kind, **extra)
    ctx.drafts.remove(uid, draft)
    limits.finalize_published(gc, res, message_id)
    return Result(
        "published",
        pub_id=res.pub_id,
        message_id=message_id,
        kind=kind,
        chat_id=res.chat_id,
        **extra,
    )


def pick_intro() -> str:
    return random.choice(texts.INTROS)
