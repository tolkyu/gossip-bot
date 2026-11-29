"""Publishing pipeline. ``send_post`` is the only code that sends publications to the group."""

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
    Message,
    ReplyParameters,
)

from bot import drafts, limits, logs, texts
from bot.access import MembershipUnavailable, membership
from bot.content import Content, render
from bot.ui import NO_PREVIEW

if TYPE_CHECKING:
    from bot.drafts import Draft
    from bot.handlers import AppContext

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


def parent_missing(exc: BaseException) -> bool:
    """Telegram says the replied-to message no longer exists."""
    if not isinstance(exc, TelegramBadRequest):
        return False
    text = str(exc.message).lower()
    return "replied" in text and "not found" in text


def group_buttons(bot_username: str, pub_id: int) -> InlineKeyboardMarkup:
    base = f"https://t.me/{bot_username}?start="
    rows = [
        [InlineKeyboardButton(text=texts.BTN_REPLY_ANON, url=f"{base}r_{pub_id}")],
        [
            InlineKeyboardButton(text=texts.BTN_TELL_GROUP, url=f"{base}g"),
            InlineKeyboardButton(text=texts.BTN_REPORT, url=f"{base}p_{pub_id}"),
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


async def delete_post(ctx: AppContext, bot: Bot, message_id: int) -> str:
    """deleteMessage for owner and admin alike: "ok" | "failed" | "unclear" (D12). Never retried."""
    try:
        await bot.delete_message(ctx.settings.group_chat_id, message_id)
    except TelegramMigrateToChat:
        ctx.halted = True
        return "failed"
    except TelegramBadRequest as exc:
        if "message to delete not found" in str(exc.message).lower():
            return "ok"
        return "failed"
    except (TelegramForbiddenError, TelegramNotFound):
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


async def confirm_publish(ctx: AppContext, bot: Bot, draft: Draft, uid: int) -> Result:
    """Run after the draft was claimed (state SENDING). Consumes or releases the draft."""
    s = ctx.settings
    kind = draft.kind
    if ctx.halted:
        draft.state = drafts.PREVIEW
        return Result("halted", kind=kind)
    try:
        member = await membership(bot, s.group_chat_id, uid)
    except MembershipUnavailable:
        draft.state = drafts.PREVIEW
        return Result("unavailable", kind=kind)
    except BaseException:
        draft.state = drafts.PREVIEW
        raise
    if not member:
        ctx.drafts.remove(uid, draft)
        return Result("not_member", kind=kind)
    try:
        res = limits.reserve(ctx, uid, kind, draft.parent_id)
    except BaseException:
        draft.state = drafts.PREVIEW
        raise
    if isinstance(res, limits.Refused):
        if res.kind == "parent":
            ctx.drafts.remove(uid, draft)
            return Result("parent_gone", kind=kind)
        draft.state = drafts.PREVIEW
        return Result(res.kind, res.value, kind=kind)
    assert draft.content is not None and draft.intro is not None
    try:
        text = render(draft.content, draft.intro, res.pub_id, draft.parent_id)
        markup = group_buttons(ctx.bot_username, res.pub_id)
    except BaseException:  # nothing was sent: a definite failure, release the reservation
        draft.state = drafts.PREVIEW
        limits.finalize_failed(ctx, res)
        raise
    try:
        message_id = await send_post(
            bot, s.group_chat_id, draft.content, text, markup, res.parent_message_id
        )
    except asyncio.CancelledError:
        ctx.drafts.remove(uid, draft)
        limits.finalize_unknown(ctx, res)  # synchronous: no cancellation point
        raise
    except Exception as exc:
        if is_definite(exc):
            logs.event("send_definite", exc=type(exc).__name__)
            if isinstance(exc, TelegramMigrateToChat):
                ctx.halted = True
            gone = parent_missing(exc)
            if gone:
                ctx.drafts.remove(uid, draft)
            else:
                draft.state = drafts.PREVIEW
            limits.finalize_failed(ctx, res)
            if isinstance(exc, TelegramMigrateToChat):
                return Result("halted", kind=kind)
            if isinstance(exc, TelegramRetryAfter):
                return Result("failed", int(exc.retry_after), res.pub_id, kind=kind)
            if gone and draft.parent_id is not None:
                ctx.db.mark_deleted(draft.parent_id, ("published",))
                return Result("parent_gone", pub_id=res.pub_id, kind=kind)
            return Result("failed", pub_id=res.pub_id, kind=kind)
        logs.event("publish_unknown", exc=type(exc).__name__)
        ctx.drafts.remove(uid, draft)
        limits.finalize_unknown(ctx, res)
        return Result("unknown", pub_id=res.pub_id, kind=kind)
    ctx.drafts.remove(uid, draft)
    limits.finalize_published(ctx, res, message_id)
    return Result("published", pub_id=res.pub_id, message_id=message_id, kind=kind)


def pick_intro() -> str:
    return random.choice(texts.INTROS)
