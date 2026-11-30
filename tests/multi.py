"""Harness with several groups for the selection and isolation tests (R82-R85).

The first group is the legacy one (the harness group); the others are registered through the
real ``groups`` API and activated. Membership is per chat: ``member(uid, 0, 2)`` makes the user a
member of groups 0 and 2 only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bot import groups
from tests.conftest import Harness
from tests.fake_session import BOT_ID

BASE_CHAT = -1002000000000


class Multi(Harness):
    def __init__(
        self, path: Path, titles: tuple[str, ...] = ("Альфа", "Бета", "Гама"), **env: str
    ) -> None:
        super().__init__(path, **env)
        self.session.members = {BOT_ID: "creator"}
        self.titles = titles
        self.groups: list[groups.Group] = [self.group]
        self._set_title(self.group.id, titles[0])
        for n, title in enumerate(titles[1:], start=1):
            self.add_group(title, BASE_CHAT - n)
        self.refresh()

    def _set_title(self, gid: int, title: str) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE groups SET title=?, registered='2026-11-30' WHERE id=?", (title, gid)
            )

    def add_group(
        self, title: str, chat: int | None = None, status: str = "active", welcome: bool = False
    ) -> int:
        chat = chat if chat is not None else BASE_CHAT - len(self.groups)
        today = "2026-11-30"
        row, _ = groups.register(self.db, chat, title, today, self.clock.wall)
        assert row is not None
        if status != "pending":
            groups.transition(self.db, row.id, status, self.clock.wall)
        if not welcome:  # most tests are not about the welcome post
            with self.db.tx() as conn:
                conn.execute("UPDATE groups SET welcome=0 WHERE id=?", (row.id,))
        self.refresh()
        return len(self.groups) - 1

    def refresh(self) -> None:
        self.groups = [g for g in groups.all_groups(self.db)]
        self.groups.sort(key=lambda g: g.id)

    # --- addressing -------------------------------------------------------------------------
    def chat(self, i: int) -> int:
        return self.groups[i].chat_id

    def tok(self, i: int) -> str:
        return self.groups[i].token

    def gid(self, i: int) -> int:
        return self.groups[i].id

    # --- membership -------------------------------------------------------------------------
    def member(self, uid: int, *indexes: int, status: str = "member") -> None:
        for i, g in enumerate(self.groups):
            self.session.chat_members[(g.chat_id, uid)] = status if i in indexes else "left"

    def set_status(self, uid: int, i: int, status: str) -> None:
        self.session.chat_members[(self.chat(i), uid)] = status

    # --- actions ----------------------------------------------------------------------------
    async def start(self, uid: int, payload: str = "") -> None:
        await self.say(uid, f"/start {payload}".strip())

    async def link(self, uid: int, kind: str, i: int, number: int | None = None) -> None:
        tail = f"_{number}" if number is not None else ""
        await self.start(uid, f"{kind}_{self.tok(i)}{tail}")

    async def pick(self, uid: int, i: int) -> None:
        await self.press(uid, f"sg:{self.tok(i)}")

    async def publish_in(self, uid: int, i: int, text: str = "Привіт") -> None:
        """Select group ``i`` through its link, write a gossip and publish it."""
        await self.link(uid, "j", i)
        await self.press_if_confirm(uid, i)
        await self.draft(text, uid)
        await self.press(uid, f"dr:ok:{self.nonce(uid)}")

    async def press_if_confirm(self, uid: int, i: int) -> None:
        for payload in reversed(self.dms(uid)):
            for row in (payload.get("reply_markup") or {}).get("inline_keyboard", []):
                for button in row:
                    if button.get("callback_data") == f"sg:{self.tok(i)}":
                        await self.pick(uid, i)
                        return
            break

    # --- observations -----------------------------------------------------------------------
    def buttons(self, payload: dict[str, Any]) -> list[str]:
        markup = payload.get("reply_markup") or {}
        return [
            b.get("callback_data") or b.get("url") or b["text"]
            for row in markup.get("inline_keyboard", [])
            for b in row
        ]

    def labels(self, payload: dict[str, Any]) -> list[str]:
        markup = payload.get("reply_markup") or {}
        return [b["text"] for row in markup.get("inline_keyboard", []) for b in row]

    def pubs(self, i: int, status: str = "published") -> int:
        return int(
            self.db.conn.execute(
                "SELECT COUNT(*) FROM publications WHERE group_id=? AND status=?",
                (self.gid(i), status),
            ).fetchone()[0]
        )

    def posts(self, i: int) -> list[dict]:
        return self.session.sent(self.chat(i))

    def alerts(self) -> list[str | None]:
        return [p.get("text") for p in self.session.sent(method="AnswerCallbackQuery")]

    def probes(self, since: int = 0) -> list[int]:
        """Chat ids of the getChatMember calls about users (not about the bot) since a mark."""
        return [
            p["chat_id"]
            for n, p in self.session.calls[since:]
            if n == "GetChatMember" and p["user_id"] != BOT_ID
        ]

    def mark(self) -> int:
        return len(self.session.calls)

    def member_rows(self) -> int:
        return int(self.db.conn.execute("SELECT COUNT(*) FROM members").fetchone()[0])

    def seed_in(
        self,
        i: int,
        uid: int = 424242424,
        status: str = "published",
        kind: str = "gossip",
        delete_at: int | None = None,
        chat: int | None = None,
    ) -> int:
        """Raw publication row of group ``i``; returns its public number (message id 5000+n)."""
        from bot import limits

        group = self.groups[i]
        day = limits.local_day(self.clock.wall, self.settings.tz)
        with self.db.tx() as conn:
            number = conn.execute(
                "UPDATE groups SET next_number = next_number + 1 WHERE id=? "
                "RETURNING next_number - 1",
                (group.id,),
            ).fetchone()[0]
            owner = limits.owner_key(self.settings.secret, group.scope, number, uid)
            conn.execute(
                "INSERT INTO publications (group_id, number, chat_id, kind, status, day, "
                "owner_hash, message_id, delete_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    group.id,
                    number,
                    chat if chat is not None else group.chat_id,
                    kind,
                    status,
                    day,
                    owner if status == "published" else None,
                    group.id * 100_000 + number if status == "published" else None,
                    delete_at if status == "published" else None,
                ),
            )
        return int(number)
