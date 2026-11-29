"""Membership checks, deep-link parsing and callback validation."""

from __future__ import annotations

import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ChatMember

START_RE = re.compile(r"(r_[0-9]{1,12}|g|p_[0-9]{1,12})")
DRAFT_CB_RE = re.compile(r"dr:(ok|ed|cx):([0-9a-f]{8})")
MY_CB_RE = re.compile(r"my:([0-9]{1,4})")
DELETE_CB_RE = re.compile(r"(dl|dy|dn):([0-9]{1,12})")
REPORT_CB_RE = re.compile(r"(rp|rn):([0-9]{1,12})")
MOD_CB_RE = re.compile(r"mo:(d|x):([0-9]{1,12})")
HOME_CB_RE = re.compile(r"mn")
MEMBER_STATUSES = {"creator", "administrator", "member"}


class MembershipUnavailable(Exception):
    """getChatMember failed; callers must fail closed."""


def parse_start(payload: str | None) -> str | None:
    """Return the validated payload or None (strict regex, R23)."""
    if payload is not None and START_RE.fullmatch(payload):
        return payload
    return None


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


def group_link(chat_id: int, message_id: int) -> str | None:
    """t.me/c link; only supergroup ids (-100...) have one."""
    text = str(chat_id)
    if not text.startswith("-100"):
        return None
    return f"https://t.me/c/{text[4:]}/{message_id}"
