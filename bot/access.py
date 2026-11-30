"""Membership checks, deep-link parsing and callback validation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ChatMember

from bot import groups

if TYPE_CHECKING:
    from bot.groups import Group, GroupContext
    from bot.handlers import AppContext

TOKEN = "[0-9a-f]{20}"  # 80 random bits (R81)
START_RE = re.compile(
    rf"(j_{TOKEN}|[gc]_{TOKEN}|[rp]_{TOKEN}_[0-9]{{1,9}}|r_[0-9]{{1,12}}|g|c|p_[0-9]{{1,12}})"
)
DRAFT_CB_RE = re.compile(r"dr:(ok|ed|cx|tt):([0-9a-f]{8})")
# Group-bearing callbacks: ``<action>:<token>:<number>``; the group-less forms are the buttons of
# messages sent before 2.0 and mean the legacy group only (R81).
MY_CB_RE = re.compile(rf"my:(?:({TOKEN}):)?([0-9]{{1,4}})")
DELETE_CB_RE = re.compile(rf"(dl|dy|dn):(?:({TOKEN}):([0-9]{{1,9}})|([0-9]{{1,12}}))")
REPORT_CB_RE = re.compile(rf"(rp|rn):(?:({TOKEN}):([0-9]{{1,9}})|([0-9]{{1,12}}))")
MOD_CB_RE = re.compile(rf"mo:(d|x):(?:({TOKEN}):([0-9]{{1,9}})|([0-9]{{1,12}}))")
GROUP_CB_RE = re.compile(rf"sg:({TOKEN})")
HOME_CB_RE = re.compile(r"mn")
MEMBER_STATUSES = {"creator", "administrator", "member"}


class MembershipUnavailable(Exception):
    """getChatMember failed; callers must fail closed."""


def parse_start(payload: str | None) -> str | None:
    """Return the validated payload or None (strict regex, R23)."""
    if payload is not None and START_RE.fullmatch(payload):
        return payload
    return None


@dataclass(frozen=True)
class Link:
    kind: str  # j | g | c | r | p
    token: str | None  # None: a pre-2.0 link, which means the legacy group only
    number: int | None


def split_link(payload: str) -> Link:
    """Split a payload that ``parse_start`` accepted."""
    parts = payload.split("_")
    kind = parts[0]
    if len(parts) == 1:
        return Link(kind, None, None)
    if len(parts) == 3:
        return Link(kind, parts[1], int(parts[2]))
    if kind in ("j", "g", "c"):
        return Link(kind, parts[1], None)
    return Link(kind, None, int(parts[1]))


def split_cb(m: re.Match[str], first: int = 1) -> tuple[str, str | None, int]:
    """(action, token or None, number) of a delete/report/moderation callback match."""
    action = m.group(first)
    if m.group(first + 1) is not None:
        return action, m.group(first + 1), int(m.group(first + 2))
    return action, None, int(m.group(first + 3))


async def _member(bot: Bot, chat_id: int, uid: int) -> ChatMember | None:
    """Live getChatMember; None = definitely not in the chat, failure = unavailable."""
    try:
        return await bot.get_chat_member(chat_id, uid)
    except TelegramBadRequest as exc:
        text = str(exc.message).lower()
        if "user not found" in text or "participant" in text:
            return None
        raise MembershipUnavailable from None
    except Exception:
        raise MembershipUnavailable from None


async def membership(bot: Bot, chat_id: int, uid: int) -> bool:
    """Live membership (D9): never cached; any unexpected failure raises MembershipUnavailable."""
    member = await _member(bot, chat_id, uid)
    if member is None:
        return False
    if member.status in MEMBER_STATUSES:
        return True
    return member.status == "restricted" and bool(getattr(member, "is_member", False))


async def is_admin(bot: Bot, chat_id: int, uid: int) -> bool:
    """Live: creator or administrator of the configured group (D11)."""
    member = await _member(bot, chat_id, uid)
    return member is not None and member.status in {"creator", "administrator"}


async def admin_rights(bot: Bot, chat_id: int, uid: int) -> tuple[bool, bool]:
    """Live (is_admin, can_delete_messages); the creator can always delete."""
    member = await _member(bot, chat_id, uid)
    if member is None:
        return False, False
    if member.status == "creator":
        return True, True
    if member.status == "administrator":
        return True, bool(getattr(member, "can_delete_messages", False))
    return False, False


@dataclass(frozen=True)
class Refusal:
    """Why ``enter`` said no. ``inactive``: group missing, not active, or halted (no leak to
    non-members: it is only answered after the live check passed)."""

    kind: str  # not_member | not_admin | unavailable | inactive


async def enter(
    app: AppContext,
    bot: Bot,
    uid: int,
    group: Group | None,
    *,
    admin: bool = False,
    proven: bool = False,
) -> GroupContext | Refusal:
    """The only user-facing constructor of a GroupContext (R84, R85).

    Live membership (or admin rights), then the group row is read again, because status and chat
    id may have changed during the await: it must be active and not halted. ``proven`` skips the
    live check for a caller that has just made it itself, with no await in between (selection).
    """
    row = groups.get(app.db, group.id) if group is not None else None
    if row is None:
        return Refusal("inactive")
    if not proven:
        try:
            ok = await (is_admin if admin else membership)(bot, row.chat_id, uid)
        except MembershipUnavailable:
            return Refusal("unavailable")
        if not ok:
            return Refusal("not_admin" if admin else "not_member")
    row = groups.get(app.db, row.id)
    if row is None or row.status != "active" or app.runtime(row.id).halted:
        return Refusal("inactive")
    return groups.GroupContext.for_system(app, row)


def group_link(chat_id: int, message_id: int) -> str | None:
    """t.me/c link; only supergroup ids (-100...) have one."""
    text = str(chat_id)
    if not text.startswith("-100"):
        return None
    return f"https://t.me/c/{text[4:]}/{message_id}"
