from __future__ import annotations

import asyncio
import contextlib
import itertools
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.types import Update

from bot import limits, texts
from bot.config import Settings, load_settings
from bot.db import Database
from bot.drafts import DraftStore
from bot.handlers import AppContext, build_dispatcher
from tests.fake_session import FakeSession

GROUP = -1001234567890
ENV = {
    "BOT_TOKEN": "123456:TESTTOKEN",
    "GROUP_CHAT_ID": str(GROUP),
    "ANONYMITY_SECRET": "0123456789abcdef0123456789abcdef0123456789abcdef",
    "DATABASE_PATH": "x.db",
    "RATE_LIMIT_SECONDS": "60",
    "DAILY_MESSAGE_LIMIT": "10",
}
USER = 424242424
OTHER = 535353535
WALL0 = 1_700_000_000


class Clock:
    def __init__(self) -> None:
        self.wall = WALL0
        self.mono = 1000.0

    def advance(self, seconds: float) -> None:
        self.wall += int(seconds)
        self.mono += seconds


class Harness:
    def __init__(self, path: Path, **overrides: str) -> None:
        self.path = path
        self.env = {**ENV, "DATABASE_PATH": str(path), **overrides}
        self.settings: Settings = load_settings(self.env)
        self.session = FakeSession()
        self.session.members = {USER: "member", OTHER: "member"}
        self.clock = Clock()
        self.update_id = itertools.count(1)
        self.mid = itertools.count(1)
        self.open()

    def open(self) -> None:
        self.db = Database(str(self.path))
        self.ctx = AppContext(
            self.settings,
            self.db,
            DraftStore(lambda: self.clock.mono),
            bot_username="gossip_test_bot",
            now=lambda: self.clock.wall,
            mono=lambda: self.clock.mono,
        )
        self.bot = Bot("123456:TESTTOKEN", session=self.session)
        self.dp = build_dispatcher(self.ctx)

    def restart(self) -> None:
        self.db.close()
        self.open()
        self.db.recover()

    async def feed(self, data: dict[str, Any]) -> None:
        update = Update.model_validate(
            {"update_id": next(self.update_id), **data}, context={"bot": self.bot}
        )
        await self.dp.feed_update(self.bot, update)

    def _msg(self, uid: int, chat_id: int, chat_type: str, **extra: Any) -> dict[str, Any]:
        return {
            "message_id": next(self.mid),
            "date": 1_700_000_000,
            "chat": {"id": chat_id, "type": chat_type},
            "from": {"id": uid, "is_bot": False, "first_name": "Marker", "username": "mark_user"},
            **extra,
        }

    async def say(self, uid: int, text: str, **extra: Any) -> None:
        await self.feed({"message": self._msg(uid, uid, "private", text=text, **extra)})

    async def say_group(self, uid: int, text: str) -> None:
        await self.feed({"message": self._msg(uid, GROUP, "supergroup", text=text)})

    async def press(self, uid: int, data: str, from_uid: int | None = None) -> None:
        sender = from_uid or uid
        await self.feed(
            {
                "callback_query": {
                    "id": "cb1",
                    "chat_instance": "ci",
                    "from": {"id": sender, "is_bot": False, "first_name": "Marker"},
                    "message": self._msg(uid, uid, "private", text="preview"),
                    "data": data,
                }
            }
        )

    # --- helpers over recorded calls -------------------------------------
    def dms(self, uid: int = USER) -> list[dict]:
        return self.session.sent(uid)

    def group_posts(self) -> list[dict]:
        return self.session.sent(GROUP)

    def last_texts(self, uid: int = USER) -> str:
        return self.dms(uid)[-1]["text"]

    def nonce(self, uid: int = USER, action: str = "ok") -> str:
        for payload in reversed(self.dms(uid)):
            markup = payload.get("reply_markup") or {}
            for row in markup.get("inline_keyboard", []):
                for button in row:
                    data = button.get("callback_data", "")
                    if data.startswith(f"dr:{action}:"):
                        return data.rsplit(":", 1)[1]
        raise AssertionError("no preview buttons")

    async def draft(self, text: str = "Привіт, світе", uid: int = USER) -> None:
        await self.say(uid, texts.BTN_TELL)
        await self.say(uid, text)

    async def publish(self, text: str = "Привіт, світе", uid: int = USER) -> None:
        await self.draft(text, uid)
        await self.press(uid, f"dr:ok:{self.nonce(uid)}")

    async def photo(self, uid: int, caption: str | None = None, **extra: Any) -> None:
        sizes = [
            {"file_id": "small", "file_unique_id": "a", "width": 90, "height": 90},
            {"file_id": "biggest", "file_unique_id": "b", "width": 1280, "height": 720},
            {"file_id": "medium", "file_unique_id": "c", "width": 320, "height": 180},
        ]
        extra = {"photo": sizes, **extra}
        if caption is not None:
            extra["caption"] = caption
        await self.feed({"message": self._msg(uid, uid, "private", **extra)})

    async def video(self, uid: int, caption: str | None = None, **extra: Any) -> None:
        vid = {"file_id": "vid1", "file_unique_id": "v", "width": 1, "height": 1, "duration": 3}
        extra = {"video": vid, **extra}
        if caption is not None:
            extra["caption"] = caption
        await self.feed({"message": self._msg(uid, uid, "private", **extra)})

    def seed(
        self,
        uid: int = USER,
        status: str = "published",
        kind: str = "gossip",
        parent: int | None = None,
        day: str | None = None,
        chat: int = GROUP,
    ) -> int:
        """Insert a publication row directly; returns its id (message_id = 5000 + id)."""
        day = day or limits.local_day(self.clock.wall, self.settings.tz)
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO publications (chat_id, kind, parent_id, status, day) "
                "VALUES (?, ?, ?, 'pending', ?)",
                (chat, kind, parent, day),
            )
            pub_id = cur.lastrowid
            owner = limits.owner_key(self.settings.secret, chat, pub_id, uid)
            if status == "published":
                conn.execute(
                    "UPDATE publications SET status='published', owner_hash=?, message_id=? "
                    "WHERE id=?",
                    (owner, 5000 + pub_id, pub_id),
                )
            elif status == "pending":
                conn.execute("UPDATE publications SET owner_hash=? WHERE id=?", (owner, pub_id))
            else:
                conn.execute(
                    "UPDATE publications SET status=?, owner_hash=NULL WHERE id=?",
                    (status, pub_id),
                )
        return pub_id

    def make_admin(self, uid: int, is_bot: bool = False) -> None:
        self.session.members[uid] = "administrator"
        self.session.admins.append((uid, is_bot))

    def status_of(self, pub_id: int) -> str:
        return self.rows("SELECT status FROM publications WHERE id=?", pub_id)[0][0]

    def rows(self, sql: str = "SELECT * FROM publications ORDER BY id", *args: Any) -> list[tuple]:
        return self.db.conn.execute(sql, args).fetchall()

    def run(self, coro: Any) -> Any:
        return asyncio.run(coro)


@pytest.fixture
def h(tmp_path: Path):
    harness = Harness(tmp_path / "t.db")
    yield harness
    with contextlib.suppress(Exception):
        harness.db.conn.close()
