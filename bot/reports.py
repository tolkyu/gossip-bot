"""Reports and moderation (D11, D20, D21). Never reads or shows owner_hash or any identity."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import access, limits, logs, texts
from bot.ui import say, with_home

if TYPE_CHECKING:
    from bot.handlers import AppContext

MOD_CAP = 10


@dataclass(frozen=True)
class ReportResult:
    status: str  # added | already | limit | gone
    was_first: bool = False
    pub_status: str = ""
    message_id: int | None = None


def add_report(ctx: AppContext, uid: int, pub_id: int) -> ReportResult:
    s = ctx.settings
    day = limits.local_day(ctx.now(), s.tz)
    rhash = limits.report_key(s.secret, s.group_chat_id, pub_id, uid)
    rqkey = limits.rquota_key(s.secret, s.group_chat_id, day, uid)
    with ctx.db.tx() as conn:
        pub = conn.execute(
            "SELECT status, message_id FROM publications WHERE id=? AND chat_id=?",
            (pub_id, s.group_chat_id),
        ).fetchone()
        if pub is None or pub[0] not in ("published", "unknown"):
            return ReportResult("gone")
        if conn.execute(
            "SELECT 1 FROM reports WHERE pub_id=? AND reporter_hash=?", (pub_id, rhash)
        ).fetchone():
            return ReportResult("already")
        row = conn.execute("SELECT count FROM quota WHERE key=?", (rqkey,)).fetchone()
        if (row[0] if row else 0) >= limits.REPORT_DAILY_LIMIT:
            return ReportResult("limit")
        was_first = (
            conn.execute(
                "SELECT 1 FROM reports WHERE pub_id=? AND status='open'", (pub_id,)
            ).fetchone()
            is None
        )
        conn.execute(
            "INSERT INTO reports (pub_id, reporter_hash, status) VALUES (?, ?, 'open')",
            (pub_id, rhash),
        )
        conn.execute(
            "INSERT INTO quota (key, day, count) VALUES (?, ?, 1) "
            "ON CONFLICT (key) DO UPDATE SET count = count + 1",
            (rqkey, day),
        )
    return ReportResult("added", was_first, pub[0], pub[1])


def moderation_view(
    ctx: AppContext, pub_id: int, status: str, message_id: int | None
) -> tuple[str, InlineKeyboardMarkup]:
    link = access.group_link(ctx.settings.group_chat_id, message_id) if message_id else None
    if link and status == "published":
        text = texts.ADMIN_NOTIFY.format(number=pub_id, link=link)
    else:
        text = texts.ADMIN_NOTIFY_NO_LINK.format(number=pub_id)
    row = []
    if status == "published" and message_id:
        row.append(InlineKeyboardButton(text=texts.BTN_MOD_DELETE, callback_data=f"mo:d:{pub_id}"))
    row.append(InlineKeyboardButton(text=texts.BTN_MOD_DISMISS, callback_data=f"mo:x:{pub_id}"))
    return text, with_home(InlineKeyboardMarkup(inline_keyboard=[row]))


async def notify_admins(ctx: AppContext, bot: Bot, res: ReportResult, pub_id: int) -> None:
    """DM every current human admin; any failure is skipped (R36)."""
    try:
        admins = await bot.get_chat_administrators(ctx.settings.group_chat_id)
    except Exception as exc:
        logs.event("admin_list_failed", exc=type(exc).__name__)
        return
    text, markup = moderation_view(ctx, pub_id, res.pub_status, res.message_id)
    for admin in admins:
        if admin.user.is_bot:
            continue
        try:
            await say(bot, admin.user.id, text, markup)
        except Exception as exc:
            logs.event("admin_dm_failed", exc=type(exc).__name__)


def open_reports(ctx: AppContext) -> list[tuple[int, int, str, int | None]]:
    """(pub_id, report count, status, message_id), oldest first, capped."""
    rows = ctx.db.conn.execute(
        "SELECT r.pub_id, COUNT(*), p.status, p.message_id FROM reports r "
        "JOIN publications p ON p.id = r.pub_id WHERE r.status='open' AND p.chat_id=? "
        "GROUP BY r.pub_id ORDER BY r.pub_id LIMIT ?",
        (ctx.settings.group_chat_id, MOD_CAP),
    ).fetchall()
    return [(r[0], r[1], r[2], r[3]) for r in rows]


def open_count(ctx: AppContext) -> int:
    """Number of publications that still have open reports (uncapped)."""
    row = ctx.db.conn.execute(
        "SELECT COUNT(DISTINCT r.pub_id) FROM reports r "
        "JOIN publications p ON p.id = r.pub_id WHERE r.status='open' AND p.chat_id=?",
        (ctx.settings.group_chat_id,),
    ).fetchone()
    return int(row[0])


def has_open(ctx: AppContext, pub_id: int) -> tuple[str, int | None] | None:
    """(status, message_id) of a publication that still has open reports."""
    row = ctx.db.conn.execute(
        "SELECT p.status, p.message_id FROM publications p WHERE p.id=? AND p.chat_id=? "
        "AND EXISTS (SELECT 1 FROM reports r WHERE r.pub_id=p.id AND r.status='open')",
        (pub_id, ctx.settings.group_chat_id),
    ).fetchone()
    return (row[0], row[1]) if row else None


def dismiss(ctx: AppContext, pub_id: int) -> bool:
    with ctx.db.tx() as conn:
        return (
            conn.execute(
                "UPDATE reports SET status='dismissed' WHERE pub_id=? AND status='open'",
                (pub_id,),
            ).rowcount
            > 0
        )
