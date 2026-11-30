"""Shared Telegram UI helpers: plain-text sends, menu, failure-safe callback answers."""

from __future__ import annotations

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from bot import logs, texts

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
Markup = InlineKeyboardMarkup | ReplyKeyboardMarkup | ReplyKeyboardRemove


def menu_keyboard() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=texts.BTN_TELL), KeyboardButton(text=texts.BTN_MY)],
        [KeyboardButton(text=texts.BTN_CONFESS), KeyboardButton(text=texts.BTN_POLL)],
        [KeyboardButton(text=texts.BTN_STATS), KeyboardButton(text=texts.BTN_HELP)],
        [KeyboardButton(text=texts.BTN_GROUPS)],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def with_home(markup: InlineKeyboardMarkup | None = None) -> InlineKeyboardMarkup:
    """Append the «🏠 Головне меню» row (callback ``mn``) to an inline keyboard (R60)."""
    rows = [list(r) for r in markup.inline_keyboard] if markup else []
    rows.append([InlineKeyboardButton(text=texts.BTN_HOME, callback_data="mn")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def say(bot: Bot, chat_id: int, text: str, markup: Markup | None = None) -> None:
    """Every private message: plain text, no link previews, no entities."""
    await bot.send_message(
        chat_id,
        text,
        parse_mode=None,
        link_preview_options=NO_PREVIEW,
        reply_markup=markup,
    )


async def safe_answer(cb: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
    """Answer a callback; failure (old query, network) never breaks the flow."""
    try:
        await cb.answer(text, show_alert=alert)
    except Exception as exc:
        logs.event("answer_failed", exc=type(exc).__name__)


async def edit_or_say(bot: Bot, cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """Update the message in place (paging); send a new one only if it cannot be edited."""
    assert cb.message is not None
    chat_id = cb.message.chat.id
    try:
        await bot.edit_message_text(
            text,
            chat_id=chat_id,
            message_id=cb.message.message_id,
            parse_mode=None,
            link_preview_options=NO_PREVIEW,
            reply_markup=markup,
        )
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc.message).lower():
            await say(bot, chat_id, text, markup)
