# ruff: noqa: F811
"""QA: smoke-run ``python -m bot`` against a LOCAL stub Bot API (loopback only).

The child process gets a sitecustomize that (a) forces every AiohttpSession to the stub's
127.0.0.1 base URL and (b) blocks any aiohttp request to another host, recording a marker file if
it ever fires. The real Telegram API is never contacted and no real token is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

from aiohttp import web

from tests.conftest import ENV, GROUP
from tests.fake_session import BOT_ID, _member

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "123456:FAKETOKENFORQAONLY"

SITECUSTOMIZE = """
import os, threading, _thread
import aiohttp, yarl
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer

_port = os.environ["GOSSIP_STUB_PORT"]
_orig_init = AiohttpSession.__init__

def _init(self, *a, **kw):
    kw["api"] = TelegramAPIServer.from_base("http://127.0.0.1:" + _port)
    _orig_init(self, *a, **kw)

AiohttpSession.__init__ = _init
_orig_request = aiohttp.ClientSession._request

async def _guard(self, method, str_or_url, **kw):
    if yarl.URL(str(str_or_url)).host != "127.0.0.1":
        open(os.environ["GOSSIP_GUARD_FILE"], "w").write("blocked")
        raise RuntimeError("blocked")
    return await _orig_request(self, method, str_or_url, **kw)

aiohttp.ClientSession._request = _guard
if os.environ.get("GOSSIP_INTERRUPT_AFTER"):
    t = threading.Timer(float(os.environ["GOSSIP_INTERRUPT_AFTER"]), _thread.interrupt_main)
    t.daemon = True
    t.start()
"""


class Stub:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.hits: list[tuple[str, dict]] = []
        self.port = 0
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._stop: asyncio.Future | None = None

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve())

    async def _serve(self) -> None:
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", self._handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self._stop = self._loop.create_future()
        self._ready.set()
        await self._stop
        await runner.cleanup()

    async def _handle(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        token = request.match_info["token"]
        form = {k: v for k, v in (await request.post()).items()}
        self.hits.append((method, form))
        if self.mode == "unauthorized" and method == "getMe":
            body = {"ok": False, "error_code": 401, "description": f"Unauthorized {token}"}
            return web.json_response(body, status=401)
        if method == "getMe":
            flags = (
                "can_join_groups can_read_all_group_messages supports_guest_queries "
                "supports_inline_queries needs_inline_query_location can_connect_to_business "
                "has_main_web_app has_topics_enabled allows_users_to_create_topics "
                "has_topic_sidebar can_manage_bots supports_join_request_queries"
            ).split()
            user = {"id": BOT_ID, "is_bot": True, "first_name": "b", "username": "stub_bot"}
            user.update({k: False for k in flags})
            return web.json_response({"ok": True, "result": user})
        if method == "getChat":
            gifts = {k: False for k in ("unlimited_gifts", "limited_gifts", "unique_gifts")}
            gifts.update(premium_subscription=False, gifts_from_channels=False)
            chat = {
                "id": GROUP, "type": "supergroup", "title": "g", "accent_color_id": 1,
                "max_reaction_count": 1, "accepted_gift_types": gifts,
            }  # fmt: skip
            return web.json_response({"ok": True, "result": chat})
        if method == "getChatMember":
            status = "member" if self.mode == "not_admin" else "administrator"
            result = json.loads(_member(BOT_ID, status).model_dump_json(exclude_none=True))
            return web.json_response({"ok": True, "result": result})
        if method == "getUpdates":
            await asyncio.sleep(0.4)
            return web.json_response({"ok": True, "result": []})
        return web.json_response({"ok": True, "result": True})

    def __enter__(self) -> Stub:
        self._thread.start()
        assert self._ready.wait(10)
        return self

    def __exit__(self, *exc) -> None:
        self._loop.call_soon_threadsafe(self._stop.set_result, None)
        self._thread.join(5)


def run_bot(tmp_path: Path, stub: Stub | None, env_over: dict | None = None, interrupt=None):
    stubdir = tmp_path / "stubsite"
    stubdir.mkdir(exist_ok=True)
    (stubdir / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
    guard = tmp_path / "guard.flag"
    env = {
        k: v for k, v in os.environ.items() if k not in ENV and k not in {"BOT_TOKEN", "TIMEZONE"}
    }
    env.update({**ENV, "BOT_TOKEN": TOKEN, "DATABASE_PATH": str(tmp_path / "smoke.db")})
    env.update(env_over or {})
    env.update(
        PYTHONPATH=os.pathsep.join([str(ROOT), str(stubdir)]),
        PYTHONUTF8="1",
        GOSSIP_STUB_PORT=str(stub.port if stub else 9),
        GOSSIP_GUARD_FILE=str(guard),
    )
    if interrupt:
        env["GOSSIP_INTERRUPT_AFTER"] = str(interrupt)
    proc = subprocess.run(
        [sys.executable, "-m", "bot"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert not guard.exists(), "child tried to reach a non-loopback host"
    return proc


LINE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} "
    r"(INFO|WARNING|ERROR) [A-Za-z_.]+( [A-Za-z_]+| [a-z]+=\w+)*$"
)


def assert_clean_output(proc, *extra_secrets: str) -> None:
    out = proc.stdout + proc.stderr
    for secret in (TOKEN, "FAKETOKENFORQAONLY", ENV["ANONYMITY_SECRET"], *extra_secrets):
        assert secret not in out
    assert "Traceback" not in out and 'File "' not in out


def test_config_error_exits_2_naming_only_the_variable(tmp_path):
    proc = run_bot(tmp_path, None, {"BOT_TOKEN": "bad-token-VALUE-MARK"})
    assert proc.returncode == 2 and proc.stdout == ""
    assert proc.stderr == "config error: BOT_TOKEN\n"


def test_unauthorized_token_exits_1_and_never_prints_the_token(tmp_path):
    with Stub("unauthorized") as stub:
        proc = run_bot(tmp_path, stub)
    assert proc.returncode == 1
    assert_clean_output(proc)
    lines = [ln for ln in proc.stderr.splitlines() if ln.strip()]
    assert lines and all(LINE.match(ln) for ln in lines), lines
    assert any("startup_failed exc=TelegramUnauthorizedError" in ln for ln in lines)
    assert (tmp_path / "smoke.db").exists()
    assert [m for m, _ in stub.hits] == ["getMe"]


def test_bot_without_delete_rights_starts_and_polls_with_the_group_pending(tmp_path):
    """R89 supersedes the old exit 1: rights are judged by the reconcile loop, not at startup."""
    with Stub("not_admin") as stub:
        proc = run_bot(tmp_path, stub, interrupt=4)
    methods = [m for m, _ in stub.hits]
    assert proc.returncode == 0, proc.stderr
    assert "getUpdates" in methods and "setMyCommands" in methods and "getChatMember" in methods
    assert_clean_output(proc)
    assert "startup_failed" not in proc.stderr
    raw = sqlite3.connect(tmp_path / "smoke.db")
    assert raw.execute("SELECT status FROM groups").fetchall() == [("pending",)]
    raw.close()


def test_unreachable_api_exits_1_cleanly(tmp_path):
    proc = run_bot(tmp_path, None)  # stub port 9: connection refused on loopback
    assert proc.returncode == 1
    assert_clean_output(proc)
    assert re.search(r"startup_failed exc=\w+", proc.stderr)


def test_full_startup_polling_and_graceful_interrupt_exit_0(tmp_path):
    with Stub("ok") as stub:
        proc = run_bot(tmp_path, stub, interrupt=4)
    assert proc.returncode == 0, proc.stderr
    assert_clean_output(proc)
    methods = [m for m, _ in stub.hits]
    assert methods[0] == "getMe"  # R89: no rights check before polling
    assert {"deleteWebhook", "setMyCommands", "getUpdates"} <= set(methods)
    polling = next(f for m, f in stub.hits if m == "getUpdates")
    assert json.loads(polling["allowed_updates"]) == ["message", "callback_query", "my_chat_member"]
    sets = [f for m, f in stub.hits if m == "setMyCommands"]
    assert len(sets) == 1
    commands = json.loads(sets[0]["commands"])
    assert [c["command"] for c in commands] == [
        "start", "menu", "gossip", "confess", "poll", "mygossips", "groups", "stats", "rules",
            "privacy", "help", "cancel",
    ]  # fmt: skip
    assert "moderation" not in [c["command"] for c in commands]  # R62
    assert json.loads(sets[0]["scope"]) == {"type": "all_private_chats"}  # R55
    deletes = [f.get("scope") for m, f in stub.hits if m == "deleteMyCommands"]
    assert [json.loads(s) if s else None for s in deletes] == [None, {"type": "all_group_chats"}]
    lines = [ln for ln in proc.stderr.splitlines() if ln.strip()]
    assert all(LINE.match(ln) for ln in lines), lines
    assert any("recovered count=0" in ln for ln in lines) and any(
        "startup_ok" in ln for ln in lines
    )
    assert any(ln.endswith("shutdown") for ln in lines)
    db = tmp_path / "smoke.db"
    wal = tmp_path / "smoke.db-wal"
    assert db.exists() and (not wal.exists() or wal.stat().st_size == 0)
    db.unlink()  # file handle released after exit


def test_restart_marks_leftover_pending_unknown(tmp_path):
    from bot import groups
    from bot.db import Database

    seed = Database(str(tmp_path / "smoke.db"))
    gid = groups.ensure_legacy(seed, GROUP, "2026-01-01", 0).id
    with seed.tx() as conn:
        conn.execute(
            "INSERT INTO publications (group_id, number, chat_id, kind, status, day, owner_hash) "
            "VALUES (?, 1, ?, 'gossip', 'pending', '2026-01-01', ?)",
            (gid, GROUP, "a" * 64),
        )
    seed.close()
    with Stub("ok") as stub:
        proc = run_bot(tmp_path, stub, interrupt=3)
    assert proc.returncode == 0 and "recovered count=1" in proc.stderr
    check = Database(str(tmp_path / "smoke.db"))
    rows = check.conn.execute("SELECT status, owner_hash FROM publications").fetchall()
    check.close()
    assert rows == [("unknown", None)]
