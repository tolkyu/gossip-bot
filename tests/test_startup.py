"""startup_checks and amain exit codes, driven by FakeSession."""

import asyncio
import logging
import sqlite3

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.methods import GetMe

from bot import texts
from bot.__main__ import amain, startup_checks
from bot.db import SCHEMA_VERSION
from tests.conftest import ENV, GROUP, Harness
from tests.fake_session import BOT_ID, FakeSession


@pytest.fixture(autouse=True)
def restore_logging():
    yield
    logging.getLogger().handlers.clear()


def factory(session):
    return lambda settings: Bot("123456:TESTTOKEN", session=session)


def env_for(tmp_path, **kw):
    return {**ENV, "DATABASE_PATH": str(tmp_path / "s.db"), **kw}


def run_checks(h):
    asyncio.run(startup_checks(h.bot, h.settings, h.ctx))


@pytest.mark.parametrize(
    "status", ["creator", "administrator", "admin_del", "member", "admin_nodel", "left"]
)
def test_startup_checks_never_depend_on_rights_or_the_chat(h, status):
    """R89: rights are no longer a startup condition; the reconcile loop decides later."""
    h.session.members[BOT_ID] = status
    h.session.chat_type = "private"
    run_checks(h)
    assert h.ctx.bot_username == "gossip_test_bot" and h.ctx.bot_id == BOT_ID
    commands = h.session.sent(method="SetMyCommands")[0]["commands"]
    assert [c["command"] for c in commands] == [n for n, _ in texts.COMMANDS]
    assert h.session.sent(method="SetMyCommands")[0]["scope"] == {"type": "all_private_chats"}
    assert h.session.sent(method="DeleteWebhook")[0].get("drop_pending_updates") is False
    assert not h.session.sent(method="GetChatMember") and not h.session.sent(method="GetChat")


def test_exit_2_on_config_error_names_variable_only(tmp_path, capsys):
    code = asyncio.run(amain(env_for(tmp_path, BOT_TOKEN="")))
    assert code == 2
    assert capsys.readouterr().err.strip() == "config error: BOT_TOKEN"


def test_exit_1_on_schema_error_type_name_only(tmp_path, capsys):
    path = tmp_path / "s.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE junk (x)")
    conn.execute("PRAGMA user_version=7")
    conn.commit()
    conn.close()
    session = FakeSession()
    code = asyncio.run(amain(env_for(tmp_path), factory(session)))
    err = capsys.readouterr().err
    assert code == 1 and "startup_failed exc=SchemaError" in err
    assert str(path) not in err and "Traceback" not in err and not session.calls


def test_exit_1_when_database_unusable(tmp_path, capsys):
    (tmp_path / "dir.db").mkdir()
    code = asyncio.run(amain(env_for(tmp_path, DATABASE_PATH=str(tmp_path / "dir.db"))))
    err = capsys.readouterr().err
    assert code == 1 and "startup_failed exc=" in err and "Traceback" not in err


def no_polling(monkeypatch, started=None):
    async def fake_polling(self, bot, **kwargs):
        if started is not None:
            started.update(kwargs)

    monkeypatch.setattr(Dispatcher, "start_polling", fake_polling)


@pytest.mark.parametrize("status", ["member", "admin_nodel", "left"])
def test_exit_0_even_when_the_bot_cannot_delete(tmp_path, capsys, monkeypatch, status):
    session = FakeSession()
    session.members[BOT_ID] = status
    no_polling(monkeypatch)
    assert asyncio.run(amain(env_for(tmp_path), factory(session))) == 0
    err = capsys.readouterr().err
    assert "startup_ok" in err and "startup_failed" not in err
    assert not session.sent(method="GetChatMember")  # reconcile runs inside the dispatcher


def test_exit_1_when_getme_fails_on_the_network(tmp_path, capsys):
    session = FakeSession()
    session.script("GetMe", ConnectionError("secret-marker"))
    assert asyncio.run(amain(env_for(tmp_path), factory(session))) == 1
    err = capsys.readouterr().err
    assert "startup_failed exc=ConnectionError" in err and "secret-marker" not in err
    assert not session.sent(method="SetMyCommands")
    sqlite3.connect(tmp_path / "s.db").close()  # the database lock was released


def test_exit_1_on_an_invalid_token(tmp_path, capsys):
    session = FakeSession()
    method = GetMe()
    session.script("GetMe", TelegramUnauthorizedError(method=method, message="Unauthorized"))
    assert asyncio.run(amain(env_for(tmp_path), factory(session))) == 1
    err = capsys.readouterr().err
    assert "startup_failed exc=TelegramUnauthorizedError" in err
    assert "123456:TESTTOKEN" not in err and not session.sent(method="DeleteWebhook")


def test_start_with_zero_groups_and_no_group_chat_id(tmp_path, capsys, monkeypatch):
    session = FakeSession()
    no_polling(monkeypatch)
    env = env_for(tmp_path)
    del env["GROUP_CHAT_ID"]
    assert asyncio.run(amain(env, factory(session))) == 0
    assert "startup_ok" in capsys.readouterr().err
    raw = sqlite3.connect(tmp_path / "s.db")
    assert raw.execute("SELECT COUNT(*) FROM groups").fetchone() == (0,)
    raw.close()


def test_group_chat_id_registers_the_legacy_row_on_a_fresh_database(tmp_path, monkeypatch):
    session = FakeSession()
    no_polling(monkeypatch)
    assert asyncio.run(amain(env_for(tmp_path), factory(session))) == 0
    raw = sqlite3.connect(tmp_path / "s.db")
    rows = raw.execute("SELECT chat_id, legacy, status, scope FROM groups").fetchall()
    raw.close()
    assert rows == [(GROUP, 1, "pending", str(GROUP))]  # activated by the reconcile loop


def test_exit_0_after_clean_polling_and_db_closed(tmp_path, capsys, monkeypatch):
    session = FakeSession()
    started = {}
    no_polling(monkeypatch, started)
    assert asyncio.run(amain(env_for(tmp_path), factory(session))) == 0
    err = capsys.readouterr().err
    assert "startup_ok" in err and "shutdown" in err
    assert started["allowed_updates"] == ["message", "callback_query", "my_chat_member"]
    assert started["handle_signals"] is True and started["tasks_shutdown_timeout"] == 25.0
    h = Harness(tmp_path / "s.db")  # reopens: the previous process released the file
    h.db.close()
    assert GROUP < 0 and SCHEMA_VERSION == 4
