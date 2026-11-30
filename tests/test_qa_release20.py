# ruff: noqa: F811
"""QA release 2.0 (T25): R77-R92 with D30-D36 (D35 binding), checked from outside.

Part 1: a seeded multi-user, multi-group fuzz with an oracle that never reads the bot's own
selection or draft state. It only uses what a person could see (DMs, group posts) plus the
membership and group status that the test itself scripted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.types import Message

from bot import chats, jobs, limits, texts
from bot.handlers import ttl_tick
from tests.conftest import GROUP
from tests.fake_session import BOT_ID, _member
from tests.multi import BASE_CHAT, Multi
from tests.test_qa_support import (
    FaultSession,
    bad,
    boom,
    cancelled,
    forbidden,
    net,
    retry,
    server,
)

U = [911000001, 911000002, 911000003, 911000004, 911000005]
TITLES = ("ГРУПА-АЛЬФА", "ГРУПА-БЕТА", "ГРУПА-ГАМА")
MEMBER_OK = {"member", "administrator", "creator", "admin_del", "admin_nodel", "restricted_in"}
ADMIN_OK = {"administrator", "creator", "admin_del", "admin_nodel"}
BOT_ACTIVE = {"creator", "admin_del"}
SEND_METHODS = ("SendMessage", "SendPhoto", "SendVideo", "SendPoll")
LINK_RE = re.compile(r"t\.me/c/(\d+)/(\d+)")
NUM_RE = re.compile(r"№(\d{3,})")


class FuzzSession(FaultSession):
    """Records which chat every message id was created in and checks every call against it."""

    def __init__(self) -> None:
        super().__init__()
        self.mid_chat: dict[int, int] = {}
        self.sent_log: list[tuple[str, int, int, str]] = []  # name, chat, mid, text
        self.bad: list[str] = []
        self.chooser: Any = None
        self.allow_unknown = False  # tests that seed rows with ids the session never issued

    def _check(self, name: str, method: Any) -> None:
        chat = getattr(method, "chat_id", None)
        mids = []
        if name in ("DeleteMessage", "EditMessageText", "EditMessageReplyMarkup"):
            mids.append(method.message_id)
        reply = getattr(method, "reply_parameters", None)
        if reply is not None:
            mids.append(reply.message_id)
        for mid in mids:
            known = self.mid_chat.get(mid)
            if (
                isinstance(chat, int)
                and chat < 0
                and known != chat
                and not (known is None and self.allow_unknown)
            ):
                self.bad.append(f"{name} chat={chat} uses message id {mid} of chat {known}")
            if known is not None and known != chat:
                self.bad.append(f"{name} chat={chat} uses message id {mid} of chat {known}")

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        name = type(method).__name__
        self._check(name, method)
        if self.chooser is not None:
            fault = self.chooser(name, method)
            if fault is not None:
                self.faults[self.n] = fault
        result = await super().make_request(bot, method, timeout)
        if isinstance(result, Message):
            self.mid_chat[result.message_id] = result.chat.id
            text = getattr(method, "text", None) or getattr(method, "caption", None)
            text = text or getattr(method, "question", "") or ""
            self.sent_log.append((name, result.chat.id, result.message_id, text))
        return result

    def _default(self, name: str, payload: dict[str, Any]) -> Any:
        if name == "GetChatAdministrators":
            cid = payload["chat_id"]
            return [
                _member(u, "administrator", False)
                for (c, u), s in self.chat_members.items()
                if c == cid and s in ADMIN_OK and u != BOT_ID
            ]
        return super()._default(name, payload)


class Fuzz:
    """One scripted world: users, three groups, and an oracle of what must (not) happen."""

    def __init__(self, tmp: Path, seed: int, faults: bool, steps: int) -> None:
        self.rng = random.Random(seed)
        self.faults = faults
        self.steps = steps
        self.h = Multi(
            tmp / f"fz{seed}.db",
            titles=TITLES,
            DIGEST_ENABLED="0",
            QUESTION_ENABLED="0",
            CONFESSION_NIGHT_ENABLED="0",
            DAILY_MESSAGE_LIMIT="1000",
        )
        h = self.h
        h.session = self.ss = FuzzSession()
        h.bot = Bot("123456:TESTTOKEN", session=self.ss)
        h.ctx.reconcile_pace = 0
        h.ctx.job_pace = 0
        h.ctx.ttl_pace = 0
        self.n = 3
        self.chat = {g: h.chat(g) for g in range(3)}
        self.scope = {g: h.groups[g].scope for g in range(3)}
        self.token = {g: h.groups[g].token for g in range(3)}
        self.title = dict(enumerate(TITLES))
        self.dead: set[int] = set()
        self.status: dict[tuple[int, int], str] = {}
        self.bot_st = {g: "creator" for g in range(3)}
        for g in range(3):
            self.ss.chat_members[(self.chat[g], BOT_ID)] = "creator"
        for u in U:
            for g in range(3):
                self.set_status(u, g, "member" if self.rng.random() < 0.7 else "left")
        self.preview: dict[int, int | None] = {u: None for u in U}
        self.posts: dict[int, tuple[int, int, int]] = {}  # mid -> (group, number, owner)
        self.numbers: dict[tuple[int, int], int] = {}  # (group, number) -> owner
        self.reports_by_member: set[tuple[int, int]] = set()
        self.attempts: dict[tuple[int, int], int] = {}
        self.successes: dict[tuple[int, int], int] = {}
        self.removed_since_welcome: dict[int, bool] = {}
        self.welcome_at: dict[int, int] = {}
        self.violations: list[str] = []
        self.actor: int | None = None
        self.kind = ""
        self.stepno = 0
        self.migrations = 0
        self.queue: list[Any] = []
        self.attempt_day: dict[int | None, str] = {}
        self.by_day: dict[tuple[int, int, str], int] = {}

    # --- scripted truth -----------------------------------------------------------------
    def set_status(self, u: int, g: int, status: str) -> None:
        self.status[(u, g)] = status
        self.ss.chat_members[(self.chat[g], u)] = status

    def is_member(self, u: int, g: int) -> bool:
        return self.chat[g] not in self.dead and self.status[(u, g)] in MEMBER_OK

    def is_admin(self, u: int, g: int) -> bool:
        return self.chat[g] not in self.dead and self.status[(u, g)] in ADMIN_OK

    def active(self, g: int) -> bool:
        return self.bot_st[g] in BOT_ACTIVE

    def gid_of_chat(self, chat: int) -> int | None:
        return next((g for g, c in self.chat.items() if c == chat), None)

    def bad(self, msg: str) -> None:
        self.violations.append(f"step {self.stepno} {self.kind} actor={self.actor}: {msg}")

    # --- actions ------------------------------------------------------------------------
    def pick_group(self) -> int:
        return self.rng.randrange(3)

    def known_post(self) -> tuple[int, int]:
        if self.numbers and self.rng.random() < 0.8:
            return self.rng.choice(sorted(self.numbers))
        return self.pick_group(), self.rng.randrange(1, 9)

    def tok(self, g: int) -> str:
        return self.token[g] if self.rng.random() < 0.95 else "f" * 20

    def macro(self) -> None:
        """A person who really wants to post: entry, text, publish (other users interleave)."""
        r, h = self.rng, self.h
        u, g = r.choice(U), self.pick_group()
        gg, n = self.known_post()

        async def entry() -> None:
            self.actor, self.kind = u, "entry"
            way = r.choice(["tell", "j", "g", "r", "confess", "tell"])
            self.preview[u] = None
            if way in ("tell", "confess"):
                await h.say(u, texts.BTN_TELL if way == "tell" else texts.BTN_CONFESS)
            elif way == "r":
                await h.start(u, f"r_{self.token[gg]}_{n}")
            else:
                await h.start(u, f"{way}_{self.token[g]}")

        async def confirm() -> None:
            self.actor, self.kind = u, "confirm"
            for payload in reversed(h.dms(u)):
                data = [b.get("callback_data", "") for row in (payload.get("reply_markup") or {})
                        .get("inline_keyboard", []) for b in row]  # fmt: skip
                pick = [d for d in data if d.startswith("sg:")]
                if pick and "Так" in json.dumps(payload, ensure_ascii=False):
                    await h.press(u, pick[0])
                break

        async def text() -> None:
            self.actor, self.kind = u, "text"
            await h.say(u, f"M{u}-{self.stepno} слово")

        async def ok() -> None:
            self.actor, self.kind = u, "ok"
            await h.press(u, f"dr:ok:{self.nonce(u, 'ok')}")

        self.queue = [entry, confirm, text, ok]

    async def act(self) -> None:
        r, h = self.rng, self.h
        if self.queue:
            await self.queue.pop(0)()
            return
        if r.random() < 0.3:
            self.macro()
            await self.queue.pop(0)()
            return
        u = r.choice(U)
        self.actor = u
        roll = r.random()
        g = self.pick_group()
        if roll < 0.20:
            kind = r.choice("jjgcg")
            self.kind = f"link-{kind}"
            await h.start(u, f"{kind}_{self.tok(g)}")
        elif roll < 0.25:
            kind = r.choice("rp")
            gg, n = self.known_post()
            self.kind = f"link-{kind}"
            await h.start(u, f"{kind}_{self.tok(gg)}_{n}")
        elif roll < 0.27:
            self.kind = "start"
            await h.start(u, r.choice(["", "g", "c", "r_3", "p_2", "zz", "j_" + "0" * 20]))
        elif roll < 0.38:
            self.kind = "menu"
            label = r.choice(
                [
                    texts.BTN_TELL,
                    texts.BTN_CONFESS,
                    texts.BTN_MY,
                    texts.BTN_GROUPS,
                    texts.BTN_STATS,
                    "/groups",
                    "/mygossips",
                    "/menu",
                    "/cancel",
                ]  # fmt: skip
            )
            if label in (texts.BTN_TELL, texts.BTN_CONFESS):
                self.preview[u] = None  # the user starts over: an older preview is moot
            await h.say(u, label)
        elif roll < 0.52:
            self.kind = "text"
            await h.say(u, f"M{u}-{self.stepno} " + r.choice(["привіт", "ґотово", "ще"]))
        elif roll < 0.68:
            self.kind = "draftbtn"
            act = r.choice(["ok", "ok", "ok", "ed", "cx", "tt"])
            nonce = self.nonce(u, act)
            if act == "ok":
                self.kind = "ok"
            if act == "cx":
                self.preview[u] = None
            await h.press(u, f"dr:{act}:{nonce}")
        elif roll < 0.73:
            self.kind = "switch"
            await h.press(u, f"sg:{self.tok(g)}")
        elif roll < 0.77:
            self.kind = "my"
            await h.press(u, f"my:{self.tok(g)}:{r.choice([0, 0, 1])}")
        elif roll < 0.83:
            gg, n = self.known_post()
            kind = r.choice(["dl", "dy", "dy", "dn"])
            self.kind = kind
            data = f"{kind}:{self.tok(gg)}:{n}" if r.random() < 0.9 else f"{kind}:{n}"
            await h.press(u, data)
        elif roll < 0.87:
            gg, n = self.known_post()
            kind = r.choice(["rp", "rp", "rn"])
            self.kind = kind
            if self.is_member(u, gg):
                self.reports_by_member.add((gg, n))
            await h.press(u, f"{kind}:{self.tok(gg)}:{n}")
        elif roll < 0.90:
            gg, n = self.known_post()
            self.kind = "mod"
            if r.random() < 0.3:
                await h.say(u, "/moderation")
            else:
                await h.press(u, f"mo:{r.choice('dx')}:{self.tok(gg)}:{n}")
        elif roll < 0.94:
            self.kind = "flap"
            self.actor = None
            who = r.choice(U)
            new = r.choice(
                [
                    "member",
                    "left",
                    "kicked",
                    "restricted_in",
                    "restricted_out",
                    "admin_del",
                    "admin_nodel",
                    "member",
                ]  # fmt: skip
            )
            self.set_status(who, g, new)
        elif roll < 0.965:
            self.kind = "botstatus"
            self.actor = None
            await self.change_bot(g)
        elif roll < 0.975:
            self.kind = "migrate"
            self.actor = None
            await self.migrate(g)
        elif roll < 0.985:
            self.kind = "restart"
            self.actor = None
            self.restart()
            await chats.startup_reconcile(h.ctx, h.bot)
        elif roll < 0.99:
            self.kind = "jobs"
            self.actor = None
            await jobs.tick(h.ctx, h.bot)
        elif roll < 0.995:
            self.kind = "ttl"
            self.actor = None
            await ttl_tick(h.ctx, h.bot)
        else:
            self.kind = "reconcile"
            self.actor = None
            await chats.reconcile_tick(h.ctx, h.bot)

    def nonce(self, u: int, action: str) -> str:
        with contextlib.suppress(AssertionError):
            return self.h.nonce(u, action)
        return "0" * 8

    async def change_bot(self, g: int) -> None:
        r, h = self.rng, self.h
        new = r.choice(["creator", "admin_del", "admin_nodel", "member", "left", "kicked"])
        old = self.bot_st[g]
        self.bot_st[g] = new
        self.ss.chat_members[(self.chat[g], BOT_ID)] = new
        if new in ("left", "kicked") and old in BOT_ACTIVE | {"admin_nodel", "member"}:
            self.removed_since_welcome[g] = True
        await self.send_bot_event(g, new)
        if r.random() < 0.3:  # duplicate and stale copies, out of order
            await self.send_bot_event(g, r.choice(["left", "creator", "member"]))
            await self.send_bot_event(g, new)
        if r.random() < 0.7:
            await chats.reconcile_tick(h.ctx, h.bot)

    async def send_bot_event(self, g: int, status: str) -> None:
        member = json.loads(_member(BOT_ID, status, True).model_dump_json(exclude_none=True))
        await self.h.feed(
            {
                "my_chat_member": {
                    "chat": {"id": self.chat[g], "type": "supergroup", "title": self.title[g]},
                    "from": {"id": 1, "is_bot": False, "first_name": "Adder"},
                    "date": 1_700_000_000,
                    "old_chat_member": member,
                    "new_chat_member": member,
                }
            }
        )

    async def migrate(self, g: int) -> None:
        r, h = self.rng, self.h
        old = self.chat[g]
        self.migrations += 1
        new = -1003000000000 - self.migrations
        for u in U:
            self.ss.chat_members[(new, u)] = self.status[(u, g)]
            self.ss.chat_members[(old, u)] = "left"
        self.ss.chat_members[(new, BOT_ID)] = self.ss.chat_members[(old, BOT_ID)]
        self.ss.chat_members[(old, BOT_ID)] = "left"
        self.ss.titles[new] = self.title[g]
        self.dead.add(old)
        self.chat[g] = new
        order = r.choice(["to", "from", "both", "from_first"])
        to_msg = {"chat": {"id": old, "type": "supergroup"}, "migrate_to_chat_id": new}
        from_msg = {"chat": {"id": new, "type": "supergroup"}, "migrate_from_chat_id": old}
        seq = {"to": [to_msg], "from": [from_msg], "both": [to_msg, from_msg],
               "from_first": [from_msg, to_msg]}[order]  # fmt: skip
        for body in seq:
            await h.feed({"message": {**h._msg(1, 0, "supergroup"), **body}})
        if r.random() < 0.5:
            await chats.reconcile_tick(h.ctx, h.bot)

    def restart(self) -> None:
        h = self.h
        h.restart()
        h.ctx.reconcile_pace = 0
        h.ctx.job_pace = 0
        h.ctx.ttl_pace = 0
        h.refresh()
        self.preview = {u: None for u in U}

    # --- audit --------------------------------------------------------------------------
    def dm_texts(self, calls: list[tuple[str, dict]]) -> list[tuple[int, str]]:
        out = []
        for name, p in calls:
            chat = p.get("chat_id")
            if isinstance(chat, int) and chat > 0 and name in (
                "SendMessage", "EditMessageText", "EditMessageReplyMarkup", "SendPhoto",
                "SendVideo", "SendPoll",
            ):  # fmt: skip
                out.append((chat, json.dumps(p, ensure_ascii=False)))
        return out

    def audit(self, start_calls: int, start_sent: int) -> None:
        ss, h = self.ss, self.h
        calls = ss.calls[start_calls:]
        u = self.actor
        group_sends = [s for s in ss.sent_log[start_sent:] if s[1] < 0]
        for _name, chat, mid, text in group_sends:
            g = self.gid_of_chat(chat)
            if text == texts.WELCOME_GROUP:
                self.audit_welcome(chat, g)
                continue
            if self.kind != "ok" or u is None:
                self.bad(f"group send by {self.kind}")
                continue
            target = self.preview[u]
            if g is None or target is None or g != target:
                self.bad(f"send to group {g}, last preview named {target}")
            if g is not None:
                if not self.is_member(u, g):
                    self.bad(f"user {u} published into {g} without being a member")
                if not self.active(g):
                    self.bad(f"send into group {g} while the bot is {self.bot_st[g]}")
            self.record_post(u, chat, mid, text)
            self.preview[u] = None
        for name, p in calls:
            if name == "DeleteMessage":
                self.audit_delete(p)
            if name in SEND_METHODS and p["chat_id"] < 0 and self.kind == "ok":
                day = limits.local_day(h.clock.wall, h.settings.tz)
                gg = self.gid_of_chat(p["chat_id"])
                self.attempt_day[gg] = max(self.attempt_day.get(gg, ""), day)
        probes = [p for n, p in calls if n == "GetChatMember" and p["user_id"] != BOT_ID]
        if len(probes) > 12:
            self.bad(f"{len(probes)} getChatMember calls in one step")
        for chat, blob in self.dm_texts(calls):
            self.audit_dm(chat, blob)
        for chat, blob in self.dm_texts(calls):  # remember the newest preview shown
            if chat in self.preview and '"dr:ok:' in blob and "Опублікую тут" in blob:
                found = [g for g, t in self.title.items() if f"Опублікую тут: «{t}»" in blob]
                if len(found) != 1:
                    self.bad(f"preview names {found}")
                else:
                    self.preview[chat] = found[0]
        for name, chat, _mid, _text in ss.sent_log[start_sent:]:
            if chat in self.dead:
                self.bad(f"{name} to the dead chat {chat}")
        for name, p in calls:
            if name in SEND_METHODS and p["chat_id"] in self.dead:
                self.bad(f"call {name} to the dead chat")

    def record_post(self, u: int, chat: int, mid: int, text: str) -> None:
        h = self.h
        row = h.db.conn.execute(
            "SELECT group_id, number, owner_hash, chat_id, status FROM publications "
            "WHERE message_id=?",
            (mid,),
        ).fetchall()
        g = self.gid_of_chat(chat)
        if len(row) != 1 or g is None:
            self.bad(f"no single row for message {mid}")
            return
        gid, number, owner, row_chat, status = row[0]
        if gid != h.gid(g) or row_chat != chat or status != "published":
            self.bad(f"row of message {mid} is in group {gid}/{row_chat}/{status}")
        want = limits.owner_key(h.settings.secret, self.scope[g], number, u)
        if owner != want:
            self.bad(f"owner hash of {g}#{number} is not the HMAC of scope+number+actor")
        if f"№{number:03d}" not in text:
            self.bad(f"post text carries another number than the row ({number})")
        if f"M{u}-" not in text:
            self.bad("post text of another user's draft")
        self.posts[mid] = (g, number, u)
        self.numbers[(g, number)] = u
        self.successes[(g, u)] = self.successes.get((g, u), 0) + 1
        day = limits.local_day(h.clock.wall, h.settings.tz)
        self.by_day[(g, u, day)] = self.by_day.get((g, u, day), 0) + 1

    def audit_welcome(self, chat: int, g: int | None) -> None:
        now = self.h.clock.wall
        if g is None or not self.active(g) or g == 0:
            self.bad(f"welcome to group {g} (active={g is not None and self.active(g)})")
            return
        last = self.welcome_at.get(g)
        if last is not None and (now - last < 86400 or not self.removed_since_welcome.get(g)):
            self.bad(f"second welcome for group {g} without a removal and 24 h")
        self.welcome_at[g] = now
        self.removed_since_welcome[g] = False

    def audit_delete(self, p: dict[str, Any]) -> None:
        mid, chat = p["message_id"], p["chat_id"]
        post = self.posts.get(mid)
        if post is None:
            self.bad(f"delete of unknown message {mid}")
            return
        g, _, owner = post
        if self.gid_of_chat(chat) != g:
            self.bad(f"delete of {mid} in the wrong chat")
        if self.kind == "dy" and self.actor != owner:
            self.bad("delete by someone who does not own the post")
        if self.kind == "mod" and not (self.actor and self.is_admin(self.actor, g)):
            self.bad("moderation delete by a non-admin of that group")
        if self.kind in ("dy", "mod") and self.actor and not self.is_member(self.actor, g):
            self.bad("delete by a non-member")
        if self.kind not in ("dy", "mod", "ttl"):
            self.bad(f"delete during {self.kind}")

    def audit_dm(self, to: int, blob: str) -> None:
        if to not in U:
            return
        for g in range(3):
            if self.is_member(to, g):
                continue
            if self.title[g] in blob or self.token[g] in blob:
                self.bad(f"DM to {to} shows group {g}, which they cannot be in")
        for chat_s, mid_s in LINK_RE.findall(blob):
            chat, mid = int(f"-100{chat_s}"), int(mid_s)
            g = self.gid_of_chat(chat)
            if self.ss.mid_chat.get(mid) != chat:
                self.bad(f"DM link t.me/c/{chat_s}/{mid} is not a message of that chat")
            if g is None or not self.is_member(to, g):
                self.bad(f"DM to {to} links into chat {chat} where they are not a member")

    # --- run and final checks -----------------------------------------------------------
    async def run(self) -> None:
        h = self.h
        if self.faults:
            self.ss.chooser = self.choose_fault
        for step in range(self.steps):
            self.stepno = step
            c0, s0 = len(self.ss.calls), len(self.ss.sent_log)
            try:
                await self.act()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self.bad(f"exception escaped the dispatcher: {type(exc).__name__}: {exc}")
            self.audit(c0, s0)
            h.clock.advance(self.rng.choice([15, 61, 61, 120, 4000]))
        self.violations += [f"session: {m}" for m in self.ss.bad]

    def choose_fault(self, name: str, method: Any) -> Any:
        if self.rng.random() > 0.05:
            return None
        chat = getattr(method, "chat_id", 0)
        kinds = [net, server, bad, retry, forbidden, boom, cancelled]
        if isinstance(chat, int) and chat < 0 and name in SEND_METHODS + ("DeleteMessage",):
            kinds.append(self.migrating_fault(chat))
        return self.rng.choice(kinds)

    def migrating_fault(self, chat: int) -> Any:
        from aiogram.exceptions import TelegramMigrateToChat

        g = self.gid_of_chat(chat)
        self.migrations += 1
        new = -1003000000000 - self.migrations

        def fault(method: Any) -> BaseException:
            if g is not None and chat not in self.dead:
                for u in U:
                    self.ss.chat_members[(new, u)] = self.status[(u, g)]
                    self.ss.chat_members[(chat, u)] = "left"
                self.ss.chat_members[(new, BOT_ID)] = self.ss.chat_members[(chat, BOT_ID)]
                self.ss.chat_members[(chat, BOT_ID)] = "left"
                self.ss.titles[new] = self.title[g]
                self.dead.add(chat)
                self.chat[g] = new
            return TelegramMigrateToChat(method=method, message="m", migrate_to_chat_id=new)

        return fault

    def final_checks(self) -> list[str]:
        h, out = self.h, []
        conn = h.db.conn
        for g in range(3):
            gid = h.gid(g)
            nums = [
                r[0]
                for r in conn.execute("SELECT number FROM publications WHERE group_id=?", (gid,))
            ]
            if len(nums) != len(set(nums)):
                out.append(f"duplicate numbers in group {g}")
            seen = {
                (n, u) for (gg, n), u in self.numbers.items() if gg == g
            }  # observed publications
            for n, _u in seen:
                row = conn.execute(
                    "SELECT owner_hash, status FROM publications WHERE group_id=? AND number=?",
                    (gid, n),
                ).fetchone()
                if row is None:
                    out.append(f"observed post {g}#{n} vanished")
            published = conn.execute(
                "SELECT COUNT(*) FROM publications WHERE group_id=? AND status='published'",
                (gid,),
            ).fetchone()[0]
            deleted = conn.execute(
                "SELECT COUNT(*) FROM publications WHERE group_id=? AND status='deleted'", (gid,)
            ).fetchone()[0]
            made = sum(v for (gg, _), v in self.successes.items() if gg == g)
            if published + deleted != made:
                out.append(f"group {g}: {published}+{deleted} rows but {made} observed sends")
            for u in U:
                day_rows = conn.execute(
                    "SELECT day, COUNT(*) FROM publications WHERE group_id=? AND status IN "
                    "('published','deleted','unknown') AND owner_hash IS NOT NULL GROUP BY day",
                    (gid,),
                ).fetchall()
                del day_rows
                days = [d for (gg, _, d) in self.by_day if gg == g]
                last = max(days) if days else None
                if last != self.attempt_day.get(g):
                    last = None  # a later reservation purged the older day (D17)
                lo = self.by_day.get((g, u, last), 0) if last else 0
                key = limits.quota_key(h.settings.secret, self.scope[g], last or "", u)
                row = conn.execute("SELECT count FROM quota WHERE key=?", (key,)).fetchone()
                total = row[0] if row else 0
                if total < lo:
                    out.append(f"quota of user {u} in group {g} is {total} < {lo} sends")
                if last and not lo and total:
                    out.append(f"quota of user {u} in group {g} counts sends it never made")
                for n, owner in ((n, o) for (gg, n), o in self.numbers.items() if gg == g):
                    row = conn.execute(
                        "SELECT owner_hash FROM publications WHERE group_id=? AND number=?",
                        (gid, n),
                    ).fetchone()
                    mine = limits.owner_key(h.settings.secret, self.scope[g], n, u)
                    if row and row[0] is not None and (row[0] == mine) != (owner == u):
                        out.append(f"ownership of {g}#{n} wrong for user {u}")
                    for other in range(3):
                        if other != g:
                            alien = limits.owner_key(h.settings.secret, self.scope[other], n, owner)
                            if row and row[0] == alien:
                                out.append("owner hash valid under another group's scope")
        cross = conn.execute(
            "SELECT COUNT(*) FROM publications c JOIN publications p ON p.id=c.parent_id "
            "WHERE c.group_id <> p.group_id"
        ).fetchone()[0]
        cross += conn.execute(
            "SELECT COUNT(*) FROM reports r JOIN publications p ON p.id=r.pub_id "
            "WHERE r.group_id <> p.group_id"
        ).fetchone()[0]
        if cross:
            out.append("a reply or report crosses groups")
        reported = {
            (r[0], r[1])
            for r in conn.execute(
                "SELECT g.id, p.number FROM reports r JOIN publications p ON p.id=r.pub_id "
                "JOIN groups g ON g.id=r.group_id"
            )
        }
        by_gid = {h.gid(g): g for g in range(3)}
        for gid, number in reported:
            if (by_gid[gid], number) not in self.reports_by_member:
                out.append(f"report row on {by_gid[gid]}#{number} but no member ever reported it")
        return out


def world(tmp: Path, name: str = "w", titles: tuple[str, ...] = TITLES, **env: str) -> Multi:
    """Multi-group harness with the fuzz session (calls recorded, message ids tracked)."""
    env = {"DIGEST_ENABLED": "0", "QUESTION_ENABLED": "0", "CONFESSION_NIGHT_ENABLED": "0", **env}
    h = Multi(tmp / f"{name}.db", titles=titles, **env)
    h.session = FuzzSession()
    h.session.members = {BOT_ID: "creator"}
    h.bot = Bot("123456:TESTTOKEN", session=h.session)
    h.ctx.reconcile_pace = h.ctx.job_pace = h.ctx.ttl_pace = 0
    for i in range(len(h.groups)):
        h.session.chat_members[(h.chat(i), BOT_ID)] = "creator"
    return h


async def bot_event(
    h: Multi, chat: int, status: str, title: str = "Нова група", ctype: str = "supergroup",
    bot_id: int = BOT_ID,
) -> None:  # fmt: skip
    """A my_chat_member update about the bot (never reads who did it: the sender is fixed)."""
    member = json.loads(_member(bot_id, status, True).model_dump_json(exclude_none=True))
    await h.feed(
        {
            "my_chat_member": {
                "chat": {"id": chat, "type": ctype, "title": title},
                "from": {"id": 1, "is_bot": False, "first_name": "Adder"},
                "date": 1_700_000_000,
                "old_chat_member": member,
                "new_chat_member": member,
            }
        }
    )


def set_bot(h: Multi, chat: int, status: str, title: str | None = None) -> None:
    h.session.chat_members[(chat, BOT_ID)] = status
    if title is not None:
        h.session.titles[chat] = title


async def run_fuzz(tmp: Path, seed: int, faults: bool, steps: int) -> Fuzz:
    fz = Fuzz(tmp, seed, faults, steps)
    try:
        await fz.run()
    finally:
        pass
    return fz


@pytest.mark.parametrize("seed", range(1, 9))
def test_fuzz_isolation_oracle(tmp_path, seed):
    fz = asyncio.run(run_fuzz(tmp_path, seed, faults=False, steps=400))
    problems = fz.violations + fz.final_checks()
    assert not problems, "\n".join(problems[:12])
    assert sum(fz.successes.values()) >= 5, "the fuzz never published: the oracle proved nothing"


@pytest.mark.parametrize("seed", range(101, 107))
def test_fuzz_isolation_oracle_with_injected_faults(tmp_path, seed):
    fz = asyncio.run(run_fuzz(tmp_path, seed, faults=True, steps=400))
    problems = fz.violations + fz.final_checks()
    assert not problems, "\n".join(problems[:12])


_ = (GROUP, BASE_CHAT, pytest)
