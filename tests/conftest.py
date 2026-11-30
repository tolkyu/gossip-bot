from __future__ import annotations

import asyncio
import contextlib
import itertools
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.types import Update

from bot import groups, limits, texts
from bot.config import Settings, load_settings
from bot.db import Database, GroupDB
from bot.drafts import DraftStore
from bot.groups import GroupContext, GroupRuntime
from bot.handlers import AppContext, build_dispatcher
from tests.fake_session import BOT_ID, FakeSession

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


class HarnessDatabase(Database):
    """Database whose group-level methods (get_run, mark_deleted, ...) act on the harness group.

    Lets tests keep writing ``h.db.get_run(job)``; production code never sees this class.
    """

    group_id: int

    def __getattr__(self, name: str) -> Any:
        if name == "group_id" or name.startswith("__"):
            raise AttributeError(name)
        return getattr(GroupDB(self, self.group_id), name)


class Harness:
    def __init__(self, path: Path, **overrides: str) -> None:
        self.path = path
        self.env = {**ENV, "DATABASE_PATH": str(path), **overrides}
        self.settings: Settings = load_settings(self.env)
        self.session = FakeSession()
        self.session.members = {USER: "member", OTHER: "member", BOT_ID: "creator"}
        self.clock = Clock()
        self.update_id = itertools.count(1)
        self.mid = itertools.count(1)
        self.open()

    def open(self) -> None:
        self.db = HarnessDatabase(str(self.path), self.settings.legacy_chat_id, tz=self.settings.tz)
        today = limits.local_day(self.clock.wall, self.settings.tz)
        self.group = groups.ensure_legacy(
            self.db, self.settings.legacy_chat_id, today, self.clock.wall
        )
        groups.set_status(self.db, self.group.id, "active", self.clock.wall)
        self.db.group_id = self.group.id
        self.ctx = AppContext(
            self.settings,
            self.db,
            DraftStore(lambda: self.clock.mono),
            bot_username="gossip_test_bot",
            bot_id=BOT_ID,
            now=lambda: self.clock.wall,
            mono=lambda: self.clock.mono,
        )
        self.bot = Bot("123456:TESTTOKEN", session=self.session)
        self.dp = build_dispatcher(self.ctx)

    @property
    def rt(self) -> GroupRuntime:
        """Runtime state of the harness (legacy) group."""
        return self.ctx.runtime(self.group.id)

    @property
    def token(self) -> str:
        """Public token of the harness (legacy) group: it appears in new links and buttons."""
        return self.group.token

    @property
    def gc(self) -> GroupContext:
        """Fresh context of the harness (legacy) group."""
        return self.ctx.single()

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
        fmt: str = "gossip",
        delete_at: int | None = None,
    ) -> int:
        """Insert a publication row directly; returns its id (message_id = 5000 + id)."""
        day = day or limits.local_day(self.clock.wall, self.settings.tz)
        gid = self.group.id
        with self.db.tx() as conn:
            parent_id = None
            if parent is not None:
                parent_id = conn.execute(
                    "SELECT id FROM publications WHERE group_id=? AND number=?", (gid, parent)
                ).fetchone()[0]
            number = conn.execute(
                "UPDATE groups SET next_number = next_number + 1 WHERE id=? "
                "RETURNING next_number - 1",
                (gid,),
            ).fetchone()[0]
            owner = limits.owner_key(self.settings.secret, self.group.scope, number, uid)
            values = (gid, number, chat, kind, parent_id, day, fmt)
            conn.execute(
                "INSERT INTO publications (group_id, number, chat_id, kind, parent_id, status, "
                "day, format) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                values,
            )
            where = (gid, number)
            if status == "published":
                conn.execute(
                    "UPDATE publications SET status='published', owner_hash=?, message_id=?, "
                    "delete_at=? WHERE group_id=? AND number=?",
                    (owner, 5000 + number, delete_at, *where),
                )
            elif status == "pending":
                conn.execute(
                    "UPDATE publications SET owner_hash=?, delete_at=? "
                    "WHERE group_id=? AND number=?",
                    (owner, delete_at, *where),
                )
            else:
                conn.execute(
                    "UPDATE publications SET status=?, owner_hash=NULL "
                    "WHERE group_id=? AND number=?",
                    (status, *where),
                )
        return number

    def insert_pub(self, **columns: Any) -> int:
        """Raw publication row of the harness group; ``number`` defaults to the next one.

        Returns the number. For tests that need exact column control (R85 helper for raw INSERTs).
        """
        gid = self.group.id
        with self.db.tx() as conn:
            if "number" not in columns:
                columns["number"] = conn.execute(
                    "UPDATE groups SET next_number = next_number + 1 WHERE id=? "
                    "RETURNING next_number - 1",
                    (gid,),
                ).fetchone()[0]
            columns.setdefault("chat_id", GROUP)
            columns.setdefault("kind", "gossip")
            columns.setdefault("status", "pending")
            columns.setdefault("day", limits.local_day(self.clock.wall, self.settings.tz))
            names = ", ".join(["group_id", *columns])
            marks = ", ".join("?" for _ in range(len(columns) + 1))
            conn.execute(
                f"INSERT INTO publications ({names}) VALUES ({marks})",  # noqa: S608
                (gid, *columns.values()),
            )
            number = columns["number"]
        return int(number)

    def insert_report(self, number: int, reporter_hash: str, status: str = "open") -> None:
        """Raw report row for the publication with this number (harness group)."""
        gid = self.group.id
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO reports (group_id, pub_id, reporter_hash, status) "
                "SELECT ?, id, ?, ? FROM publications WHERE group_id=? AND number=?",
                (gid, reporter_hash, status, gid, number),
            )

    def insert_many(self, rows: list[dict[str, Any]]) -> None:
        """Bulk raw publication rows (all with the same keys); numbers must be given."""
        gid = self.group.id
        names = ", ".join(["group_id", *rows[0]])
        marks = ", ".join("?" for _ in range(len(rows[0]) + 1))
        with self.db.tx() as conn:
            conn.executemany(
                f"INSERT INTO publications ({names}) VALUES ({marks})",  # noqa: S608
                [(gid, *r.values()) for r in rows],
            )

    def group_chat(self) -> int:
        """Current chat id of the harness group row."""
        return int(
            self.db.conn.execute(
                "SELECT chat_id FROM groups WHERE id=?", (self.group.id,)
            ).fetchone()[0]
        )

    def set_group_chat(self, chat_id: int) -> None:
        """Point the harness group at another chat (rows sent to the old chat fall under D33)."""
        with self.db.tx() as conn:
            conn.execute("UPDATE groups SET chat_id=? WHERE id=?", (chat_id, self.group.id))

    def set_sequence(self, seq: int) -> None:
        """Make the next row get internal id and number seq + 1 (harness group)."""
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES ('publications', ?)", (seq,)
            )
            conn.execute("UPDATE groups SET next_number=? WHERE id=?", (seq + 1, self.group.id))

    def make_admin(self, uid: int, is_bot: bool = False) -> None:
        self.session.members[uid] = "administrator"
        self.session.admins.append((uid, is_bot))

    def status_of(self, pub_id: int) -> str:
        return self.rows("SELECT status FROM publications WHERE id=?", pub_id)[0][0]

    def rows(self, sql: str = "", *args: Any) -> list[tuple]:
        """Publications in the pre-2.0 column shape (id, chat_id, kind, parent, message_id,
        owner_hash, status, day, format, delete_at) unless a query is given."""
        sql = sql or (
            "SELECT p.number, p.chat_id, p.kind, "
            "(SELECT q.number FROM publications q WHERE q.id = p.parent_id), p.message_id, "
            "p.owner_hash, p.status, p.day, p.format, p.delete_at "
            "FROM publications p ORDER BY p.id"
        )
        return self.db.conn.execute(sql, args).fetchall()

    def run(self, coro: Any) -> Any:
        return asyncio.run(coro)


@pytest.fixture(autouse=True)
def inline_sync_callbacks(monkeypatch: pytest.MonkeyPatch):
    """aiogram runs sync filters in a worker thread, so tests that count event-loop yields raced
    against thread start-up. Run them inline: same results, deterministic scheduling."""

    async def inline(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr("aiogram.dispatcher.event.handler.asyncio.to_thread", inline)


@pytest.fixture
def h(tmp_path: Path):
    harness = Harness(tmp_path / "t.db")
    yield harness
    with contextlib.suppress(Exception):
        harness.db.conn.close()
