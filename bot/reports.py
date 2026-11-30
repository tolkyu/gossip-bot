"""Reports and moderation (D11, D20, D21). Never reads or shows owner_hash or any identity."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import access, limits, logs, selection, texts
from bot.ui import say, with_home

if TYPE_CHECKING:
    from bot.groups import GroupContext

MOD_CAP = 10


@dataclass(frozen=True)
class ReportResult:
    status: str  # added | already | limit | gone
    was_first: bool = False
    pub_status: str = ""
    message_id: int | None = None


def add_report(gc: GroupContext, uid: int, number: int) -> ReportResult:
    s = gc.app.settings
    day = limits.local_day(gc.app.now(), s.tz)
    outcome, was_first, status, message_id = gc.db.add_report(
        number,
        gc.report_key(number, uid),
        gc.rquota_key(day, uid),
        day,
        limits.REPORT_DAILY_LIMIT,
    )
    if outcome == "added":
        return ReportResult("added", was_first, status, message_id)
    return ReportResult(outcome)


def moderation_view(
    gc: GroupContext, pub_id: int, status: str, message_id: int | None
) -> tuple[str, InlineKeyboardMarkup]:
    link = access.group_link(gc.group.chat_id, message_id) if message_id else None
    if link and status == "published":
        text = texts.ADMIN_NOTIFY.format(number=pub_id, link=link)
    else:
        text = texts.ADMIN_NOTIFY_NO_LINK.format(number=pub_id)
    row = []
    if status == "published" and message_id:
        row.append(
            InlineKeyboardButton(
                text=texts.BTN_MOD_DELETE, callback_data=f"mo:d:{gc.group.token}:{pub_id}"
            )
        )
    row.append(
        InlineKeyboardButton(
            text=texts.BTN_MOD_DISMISS, callback_data=f"mo:x:{gc.group.token}:{pub_id}"
        )
    )
    return text, with_home(InlineKeyboardMarkup(inline_keyboard=[row]))


async def notify_admins(gc: GroupContext, bot: Bot, res: ReportResult, pub_id: int) -> None:
    """DM every current human admin; any failure is skipped (R36)."""
    try:
        admins = await bot.get_chat_administrators(gc.group.chat_id)
    except Exception as exc:
        logs.event("admin_list_failed", exc=type(exc).__name__)
        return
    text, markup = moderation_view(gc, pub_id, res.pub_status, res.message_id)
    for admin in admins:
        if admin.user.is_bot:
            continue
        try:
            head = selection.head_admin(gc.app, gc.group, admin.user.id)
            await say(bot, admin.user.id, head + text, markup)
        except Exception as exc:
            logs.event("admin_dm_failed", exc=type(exc).__name__)


def open_reports(gc: GroupContext) -> list[tuple[int, int, str, int | None]]:
    """(number, report count, status, message_id), oldest first, capped."""
    return gc.db.open_reports(MOD_CAP)


def open_count(gc: GroupContext) -> int:
    """Number of publications that still have open reports (uncapped)."""
    return gc.db.open_count()


def has_open(gc: GroupContext, pub_id: int) -> tuple[str, int | None] | None:
    """(status, message_id) of a publication that still has open reports."""
    return gc.db.has_open(pub_id)


def dismiss(gc: GroupContext, pub_id: int) -> bool:
    return gc.db.dismiss(pub_id)
