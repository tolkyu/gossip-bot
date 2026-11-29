"""«Мої плітки»: ownership by per-publication HMAC recompute (D16) and own deletion (D12)."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import access, limits, publish, texts
from bot.ui import with_home

if TYPE_CHECKING:
    from bot.handlers import AppContext

PAGE = 10


def owns(ctx: AppContext, uid: int, pub_id: int, owner_hash: str | None) -> bool:
    if owner_hash is None:
        return False
    s = ctx.settings
    want = limits.owner_key(s.secret, s.group_chat_id, pub_id, uid)
    return hmac.compare_digest(owner_hash, want)


def owned_rows(ctx: AppContext, uid: int) -> list[tuple[int, str, int, str]]:
    """(id, day, message_id, kind) of the user's published rows, newest first."""
    rows = ctx.db.conn.execute(
        "SELECT id, day, message_id, owner_hash, kind FROM publications "
        "WHERE chat_id=? AND status='published' ORDER BY id DESC",
        (ctx.settings.group_chat_id,),
    ).fetchall()
    return [(r[0], r[1], r[2], r[4]) for r in rows if owns(ctx, uid, r[0], r[3])]


def page_view(ctx: AppContext, uid: int, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    rows = owned_rows(ctx, uid)
    if not rows:
        return texts.MY_EMPTY, with_home()
    pages = (len(rows) + PAGE - 1) // PAGE
    page = min(max(page, 0), pages - 1)
    chunk = rows[page * PAGE : (page + 1) * PAGE]
    lines = [texts.MY_HEADER]
    buttons: list[list[InlineKeyboardButton]] = []
    for pub_id, day, message_id, kind in chunk:
        link = access.group_link(ctx.settings.group_chat_id, message_id)
        label_kind = texts.MY_KIND_REPLY if kind == "reply" else texts.MY_KIND_GOSSIP
        lines.append(
            texts.MY_ITEM.format(number=pub_id, kind=label_kind, date=day, link=link or "")
        )
        label = f"{texts.BTN_DELETE} №{pub_id:03d}"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"dl:{pub_id}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=texts.BTN_NEWER, callback_data=f"my:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text=texts.BTN_OLDER, callback_data=f"my:{page + 1}"))
    if nav:
        buttons.append(nav)
    lines.append(texts.MY_PAGE.format(page=page + 1, pages=pages))
    return "\n\n".join(lines), with_home(InlineKeyboardMarkup(inline_keyboard=buttons))


def owned_published(ctx: AppContext, uid: int, pub_id: int) -> tuple[int, str] | None:
    """(message_id, owner_hash) if the row is published and owned by uid, else None."""
    row = ctx.db.conn.execute(
        "SELECT message_id, owner_hash FROM publications "
        "WHERE id=? AND chat_id=? AND status='published'",
        (pub_id, ctx.settings.group_chat_id),
    ).fetchone()
    if row is None or not owns(ctx, uid, pub_id, row[1]):
        return None
    return row[0], row[1]


async def execute_delete(ctx: AppContext, bot: Bot, uid: int, pub_id: int) -> str:
    """ "ok" | "gone" | "failed" | "unclear". Ownership is rechecked right before the send."""
    row = owned_published(ctx, uid, pub_id)
    if row is None:
        return "gone"
    message_id, owner = row
    outcome = await publish.delete_post(ctx, bot, message_id)
    if outcome != "ok":
        return outcome
    return "ok" if ctx.db.mark_deleted(pub_id, ("published",), owner) else "gone"
