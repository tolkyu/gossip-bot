"""Scriptable Telegram transport: no network, no real token."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot
from aiogram.client.default import Default
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import (
    Chat,
    ChatMemberAdministrator,
    ChatMemberBanned,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberOwner,
    ChatMemberRestricted,
    Message,
    User,
)

BOT_ID = 999


def _clean(value: Any, top: bool = False) -> Any:
    """Top-level defaults stay visible as markers; nested model defaults are dropped."""
    if isinstance(value, Default):
        return f"<default:{value.name}>"
    if isinstance(value, dict):
        out = {k: _clean(v) for k, v in value.items()}
        return out if top else {k: v for k, v in out.items() if not _is_marker(v)}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _is_marker(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("<default:")


class FakeSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.members: dict[int, str] = {}  # uid -> status; absent = "left"
        # (chat id, uid) -> status: wins over ``members`` (several groups, R82)
        self.chat_members: dict[tuple[int, int], str] = {}
        self._script: dict[tuple[str, int | None], deque[Any]] = defaultdict(deque)
        self._next_mid = 1000
        self.admins: list[tuple[int, bool]] = []  # (uid, is_bot) for GetChatAdministrators
        self.chat_type = "supergroup"
        self.chats: dict[int, str] = {}  # chat id -> the bot's own status there (default: members)
        self.titles: dict[int, str] = {}  # chat id -> title answered by GetChat
        self.chat_types: dict[int, str] = {}  # chat id -> type answered by GetChat

    def script(self, method: str, outcome: Any, chat_id: int | None = None) -> None:
        """Queue an outcome: exception to raise, asyncio.Event gate, or a callable."""
        self._script[(method, chat_id)].append(outcome)

    def sent(self, chat_id: int | None = None, method: str = "SendMessage") -> list[dict]:
        return [
            p
            for name, p in self.calls
            if name == method and (chat_id is None or p.get("chat_id") == chat_id)
        ]

    async def close(self) -> None:
        return None

    async def stream_content(self, *args: Any, **kwargs: Any) -> AsyncGenerator[bytes, None]:
        yield b""

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None):  # noqa: ASYNC109
        name = type(method).__name__
        payload = _clean(method.model_dump(exclude_none=True), top=True)
        self.calls.append((name, payload))
        chat_id = payload.get("chat_id")
        for key in ((name, chat_id), (name, None)):
            queue = self._script.get(key)
            if queue:
                outcome = queue.popleft()
                if isinstance(outcome, tuple):  # (gate, exception): wait for the gate, then fail
                    await outcome[0].wait()
                    raise outcome[1]
                if isinstance(outcome, BaseException):
                    raise outcome
                if isinstance(outcome, asyncio.Event):
                    await outcome.wait()
                elif callable(outcome):
                    outcome()
                break
        return self._default(name, payload)

    def _default(self, name: str, payload: dict[str, Any]) -> Any:
        if name in {"SendMessage", "SendPhoto", "SendVideo", "SendPoll"}:
            self._next_mid += 1
            chat_id = payload["chat_id"]
            chat = Chat(id=chat_id, type="private" if chat_id > 0 else "supergroup")
            return Message(message_id=self._next_mid, date=datetime.now(UTC), chat=chat)
        if name == "GetChatMember":
            uid = payload["user_id"]
            if (payload["chat_id"], uid) in self.chat_members:
                return _member(uid, self.chat_members[payload["chat_id"], uid], uid == BOT_ID)
            if uid == BOT_ID and payload["chat_id"] in self.chats:
                return _member(uid, self.chats[payload["chat_id"]], True)
            return _member(uid, self.members.get(uid, "left"), uid == BOT_ID)
        if name == "GetChatAdministrators":
            return [_member(uid, "administrator", is_bot) for uid, is_bot in self.admins]
        if name == "GetMe":
            return User(id=BOT_ID, is_bot=True, first_name="bot", username="gossip_test_bot")
        if name == "GetChat":
            cid = payload["chat_id"]
            return Chat(
                id=cid, type=self.chat_types.get(cid, self.chat_type), title=self.titles.get(cid)
            )
        return True


def _member(uid: int, status: str, is_bot: bool = False) -> Any:
    user = User(id=uid, is_bot=is_bot, first_name="x")
    if status == "member":
        return ChatMemberMember(status="member", user=user)
    if status == "creator":
        return ChatMemberOwner(status="creator", user=user, is_anonymous=False)
    if status in {"administrator", "admin_del", "admin_nodel"}:
        return ChatMemberAdministrator.model_validate(_admin(user, status != "admin_nodel"))
    if status == "kicked":
        return ChatMemberBanned(status="kicked", user=user, until_date=datetime.now(UTC))
    if status == "restricted_in":
        return ChatMemberRestricted.model_validate(_restricted(user, True))
    if status == "restricted_out":
        return ChatMemberRestricted.model_validate(_restricted(user, False))
    return ChatMemberLeft(status="left", user=user)


def _admin(user: User, can_delete: bool) -> dict[str, Any]:
    data: dict[str, Any] = {"status": "administrator", "user": user.model_dump()}
    for name in ChatMemberAdministrator.model_fields:
        if name.startswith("can_") or name == "is_anonymous":
            data[name] = can_delete if name == "can_delete_messages" else False
    return data


def _restricted(user: User, is_member: bool) -> dict[str, Any]:
    perms = {
        k: False
        for k in (
            "can_send_messages",
            "can_send_audios",
            "can_send_documents",
            "can_send_photos",
            "can_send_videos",
            "can_send_video_notes",
            "can_send_voice_notes",
            "can_send_polls",
            "can_send_other_messages",
            "can_add_web_page_previews",
            "can_change_info",
            "can_invite_users",
            "can_pin_messages",
            "can_manage_topics",
            "can_react_to_messages",
            "can_edit_tag",
        )
    }
    return {
        "status": "restricted",
        "user": user.model_dump(),
        "is_member": is_member,
        "until_date": 0,
        **perms,
    }
