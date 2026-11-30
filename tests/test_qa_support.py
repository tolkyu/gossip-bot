# ruff: noqa: F811
"""QA helpers (no tests here): fault-injecting sessions, a wire-faithful session, log capture."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import ChatMemberBanned, User

from bot import logs
from tests.conftest import GROUP, Harness
from tests.fake_session import FakeSession, _clean

Fault = Callable[[Any], BaseException]


@dataclass
class HttpReply:
    """Raw Bot API reply pushed through the REAL aiogram ``check_response``."""

    status: int
    body: dict


class FaultSession(FakeSession):
    """FakeSession plus real suspension points, call counting and per-call fault injection."""

    def __init__(self) -> None:
        super().__init__()
        self.n = 0
        self.faults: dict[int, Fault] = {}
        self.ok: list[tuple[str, Any]] = []  # (method, chat_id) of calls that returned
        self.yields = 1

    def fail_at(self, index: int, fault: Fault) -> None:
        self.faults[index] = fault

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        idx = self.n
        self.n += 1
        for _ in range(self.yields):
            await asyncio.sleep(0)
        name = type(method).__name__
        fault = self.faults.pop(idx, None)
        if fault is not None:
            payload = _clean(method.model_dump(exclude_none=True), top=True)
            self.calls.append((name, payload))
            raise fault(method)
        result = await super().make_request(bot, method, timeout)
        self.ok.append((name, self.calls[-1][1].get("chat_id")))
        return result

    def _default(self, name: str, payload: dict[str, Any]) -> Any:
        if name == "GetChatMember" and self.members.get(payload["user_id"]) == "kicked":
            user = User(id=payload["user_id"], is_bot=False, first_name="x")
            return ChatMemberBanned(status="kicked", user=user, until_date=0)
        return super()._default(name, payload)

    def ok_count(self, name: str, chat_id: Any = None) -> int:
        return sum(1 for n, c in self.ok if n == name and (chat_id is None or c == chat_id))


class WireSession(FaultSession):
    """Serializes every request with the real ``AiohttpSession.build_form_data`` and parses
    every reply (including errors) with the real ``check_response``."""

    def __init__(self) -> None:
        super().__init__()
        self.wire: list[tuple[str, dict[str, str]]] = []
        self.http: dict[str, deque[HttpReply]] = defaultdict(deque)

    def wire_of(self, method: str, chat_id: int | None = None) -> list[dict[str, str]]:
        return [
            f
            for n, f in self.wire
            if n == method and (chat_id is None or f.get("chat_id") == str(chat_id))
        ]

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        name = type(method).__name__
        form = AiohttpSession.build_form_data(self, bot, method)
        fields = {opts["name"]: value for opts, _h, value in form._fields}
        self.wire.append((name, fields))
        queue = self.http.get(name)
        if queue:
            reply = queue.popleft()
            self.calls.append((name, _clean(method.model_dump(exclude_none=True), top=True)))
            self.check_response(bot, method, reply.status, json.dumps(reply.body))
            raise AssertionError("HttpReply must describe an error")
        result = await super().make_request(bot, method, timeout)
        body = json.dumps({"ok": True, "result": _jsonable(result)})
        return self.check_response(bot, method, 200, body).result


def _jsonable(result: Any) -> Any:
    if hasattr(result, "model_dump_json"):
        return json.loads(result.model_dump_json(exclude_none=True))
    if isinstance(result, list):
        return [_jsonable(r) for r in result]
    return result


class QAHarness(Harness):
    def __init__(self, path: Path, session_cls: type[FakeSession] = FaultSession, **ov: str):
        super().__init__(path, **ov)
        from aiogram import Bot

        self.session = session_cls()
        self.session.members = {424242424: "member", 535353535: "member"}
        self.bot = Bot("123456:TESTTOKEN", session=self.session)

    def drafts_in(self, state: str) -> list[int]:
        return [u for u, d in self.ctx.drafts._drafts.items() if d.state == state]

    def quota_total(self) -> int:
        return self.rows("SELECT COALESCE(SUM(count),0) FROM quota")[0][0]

    def count(self, status: str) -> int:
        return self.rows("SELECT count(*) FROM publications WHERE status=?", status)[0][0]


def net(method: Any) -> BaseException:
    return TelegramNetworkError(method=method, message="SECRETMARK network")


def server(method: Any) -> BaseException:
    return TelegramServerError(method=method, message="SECRETMARK 502")


def bad(method: Any) -> BaseException:
    return TelegramBadRequest(method=method, message="Bad Request: SECRETMARK nope")


def retry(method: Any) -> BaseException:
    return TelegramRetryAfter(method=method, message="SECRETMARK 429", retry_after=7)


def forbidden(method: Any) -> BaseException:
    return TelegramForbiddenError(method=method, message="Forbidden: SECRETMARK blocked")


MIGRATED_TO = -1009876543210  # a valid supergroup id: R80 moves the group row there


def migrate(method: Any) -> BaseException:
    return TelegramMigrateToChat(
        method=method, message="SECRETMARK migrated", migrate_to_chat_id=MIGRATED_TO
    )


def boom(method: Any) -> BaseException:
    return RuntimeError("SECRETMARK boom")


def cancelled(method: Any) -> BaseException:
    return asyncio.CancelledError()


FAULTS: dict[str, Fault] = {
    "net": net,
    "server": server,
    "bad": bad,
    "retry": retry,
    "forbidden": forbidden,
    "migrate": migrate,
    "boom": boom,
    "cancel": cancelled,
}


@pytest.fixture
def logbuf():
    """Capture everything the app would print, through the production handler and filter."""
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    names = ("aiogram", "aiogram.event", "aiohttp", "asyncio")
    levels = {n: logging.getLogger(n).level for n in names}
    stream = io.StringIO()
    logs.setup_logging(stream)
    yield stream
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    for n, lv in levels.items():
        logging.getLogger(n).setLevel(lv)


@pytest.fixture
def qa(tmp_path):
    harness = QAHarness(tmp_path / "qa.db")
    yield harness
    with contextlib.suppress(Exception):
        harness.db.conn.close()


@pytest.fixture
def wire(tmp_path):
    harness = QAHarness(tmp_path / "wire.db", WireSession)
    yield harness
    with contextlib.suppress(Exception):
        harness.db.conn.close()


__all__ = ["GROUP", "FAULTS", "HttpReply", "QAHarness", "FaultSession", "WireSession"]
