"""«Мої плітки»: ownership by per-publication HMAC recompute (D16) and own deletion (D12)."""

from __future__ import annotations

import hmac
from datetime import datetime
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import access, publish, texts
from bot.ui import with_home

if TYPE_CHECKING:
    from bot.groups import GroupContext

PAGE = 10


def owns(gc: GroupContext, uid: int, number: int, owner_hash: str | None) -> bool:
    if owner_hash is None:
        return False
    return hmac.compare_digest(owner_hash, gc.owner_key(number, uid))


def owned_rows(gc: GroupContext, uid: int) -> list[tuple[int, str, int, str, str, int | None, int]]:
    """(number, day, message_id, kind, format, delete_at, chat_id), newest first."""
    return [
        (r.number, r.day, r.message_id, r.kind, r.format, r.delete_at, r.chat_id)
        for r in gc.db.owned_rows()
        if owns(gc, uid, r.number, r.owner_hash)
    ]


def page_view(
    gc: GroupContext, uid: int, page: int, head: str = ""
) -> tuple[str, InlineKeyboardMarkup | None]:
    """One page of the user's list in this group; ``head`` names the group (2+ candidates)."""
    token = gc.group.token
    rows = owned_rows(gc, uid)
    if not rows:
        return head + texts.MY_EMPTY, with_home()
    pages = (len(rows) + PAGE - 1) // PAGE
    page = min(max(page, 0), pages - 1)
    chunk = rows[page * PAGE : (page + 1) * PAGE]
    lines = [head + texts.MY_HEADER]
    buttons: list[list[InlineKeyboardButton]] = []
    kinds = {
        "confession": texts.MY_KIND_CONFESSION,
        "poll": texts.MY_KIND_POLL,
        "gossip": texts.MY_KIND_GOSSIP,
    }
    for pub_id, day, message_id, kind, fmt, delete_at, chat_id in chunk:
        link = access.group_link(chat_id, message_id)
        label_kind = texts.MY_KIND_REPLY if kind == "reply" else kinds[fmt]
        item = texts.MY_ITEM.format(number=pub_id, kind=label_kind, date=day, link=link or "")
        if delete_at:
            when = datetime.fromtimestamp(delete_at, gc.app.settings.tz).strftime("%d.%m %H:%M")
            item += "\n" + texts.MY_ITEM_TTL.format(when=when)
        lines.append(item)
        label = f"{texts.BTN_DELETE} №{pub_id:03d}"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"dl:{token}:{pub_id}")])
    nav = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(text=texts.BTN_NEWER, callback_data=f"my:{token}:{page - 1}")
        )
    if page < pages - 1:
        nav.append(
            InlineKeyboardButton(text=texts.BTN_OLDER, callback_data=f"my:{token}:{page + 1}")
        )
    if nav:
        buttons.append(nav)
    lines.append(texts.MY_PAGE.format(page=page + 1, pages=pages))
    return "\n\n".join(lines), with_home(InlineKeyboardMarkup(inline_keyboard=buttons))


def owned_published(gc: GroupContext, uid: int, number: int) -> tuple[int, str] | None:
    """(message_id, owner_hash) if the row is published and owned by uid, else None."""
    row = gc.db.owned_published(number)
    if row is None or not owns(gc, uid, number, row[1]):
        return None
    return row


async def execute_delete(gc: GroupContext, bot: Bot, uid: int, number: int) -> str:
    """ "ok" | "gone" | "failed" | "unclear". Ownership is rechecked right before the send."""
    row = owned_published(gc, uid, number)
    if row is None:
        return "gone"
    message_id, owner = row
    outcome = await publish.delete_post(gc, bot, message_id)
    if outcome != "ok":
        return outcome
    return "ok" if gc.db.mark_deleted(number, ("published",), owner) else "gone"
