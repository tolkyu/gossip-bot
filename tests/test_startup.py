"""startup_checks and amain exit codes, driven by FakeSession."""

import asyncio
import logging
import sqlite3

import pytest
from aiogram import Bot, Dispatcher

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


@pytest.mark.parametrize("status", ["creator", "administrator", "admin_del"])
def test_startup_checks_accept_owner_or_admin_with_delete_right(h, status):
    h.session.members[BOT_ID] = status
    run_checks(h)
    assert h.ctx.bot_username == "gossip_test_bot"
    commands = h.session.sent(method="SetMyCommands")[0]["commands"]
    assert [c["command"] for c in commands] == [n for n, _ in texts.COMMANDS]
    assert h.session.sent(method="SetMyCommands")[0]["scope"] == {"type": "all_private_chats"}
    assert h.session.sent(method="DeleteWebhook")[0].get("drop_pending_updates") is False


@pytest.mark.parametrize("status", ["member", "admin_nodel", "left", "restricted_in"])
def test_startup_checks_reject_bot_without_delete_right(h, status):
    h.session.members[BOT_ID] = status
    with pytest.raises(RuntimeError):
        run_checks(h)
    assert not h.session.sent(method="SetMyCommands")


@pytest.mark.parametrize("chat_type", ["private", "channel"])
def test_startup_checks_reject_wrong_chat_type(h, chat_type):
    h.session.members[BOT_ID] = "creator"
    h.session.chat_type = chat_type
    with pytest.raises(RuntimeError):
        run_checks(h)
    assert not h.session.sent(method="GetChatMember")[1:]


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


@pytest.mark.parametrize("status", ["member", "admin_nodel"])
def test_exit_1_when_bot_cannot_delete(tmp_path, capsys, status):
    session = FakeSession()
    session.members[BOT_ID] = status
    code = asyncio.run(amain(env_for(tmp_path), factory(session)))
    err = capsys.readouterr().err
    assert code == 1 and "startup_failed exc=RuntimeError" in err
    assert "123456:TESTTOKEN" not in err and ENV["ANONYMITY_SECRET"] not in err
    # the database lock was released
    sqlite3.connect(tmp_path / "s.db").close()


def test_exit_1_when_wrong_chat_type(tmp_path, capsys):
    session = FakeSession()
    session.members[BOT_ID] = "creator"
    session.chat_type = "private"
    assert asyncio.run(amain(env_for(tmp_path), factory(session))) == 1
    assert "startup_failed exc=RuntimeError" in capsys.readouterr().err


def test_exit_0_after_clean_polling_and_db_closed(tmp_path, capsys, monkeypatch):
    session = FakeSession()
    session.members[BOT_ID] = "creator"
    started = {}

    async def fake_polling(self, bot, **kwargs):
        started.update(kwargs)

    monkeypatch.setattr(Dispatcher, "start_polling", fake_polling)
    assert asyncio.run(amain(env_for(tmp_path), factory(session))) == 0
    err = capsys.readouterr().err
    assert "startup_ok" in err and "shutdown" in err
    assert started["allowed_updates"] == ["message", "callback_query"]
    assert started["handle_signals"] is True and started["tasks_shutdown_timeout"] == 25.0
    h = Harness(tmp_path / "s.db")  # reopens: the previous process released the file
    h.db.close()
    assert GROUP < 0 and SCHEMA_VERSION == 1
