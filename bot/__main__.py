"""Entry point: ``python -m bot``. Exit codes: 0 ok, 1 startup failure, 2 configuration."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Callable, Mapping

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
)
from dotenv import load_dotenv

from bot import drafts, groups, limits, logs, texts
from bot.config import ConfigError, Settings, load_settings
from bot.db import Database
from bot.handlers import AppContext, build_dispatcher

GRACE = 25.0
ALLOWED_UPDATES = ["message", "callback_query", "my_chat_member"]


async def register_commands(bot: Bot) -> None:
    """R55: list the nine commands for private chats only; every failure is non-fatal."""
    private = BotCommandScopeAllPrivateChats()
    commands = [BotCommand(command=n, description=d) for n, d in texts.COMMANDS]
    calls = (
        lambda: bot.delete_my_commands(),
        lambda: bot.delete_my_commands(scope=BotCommandScopeAllGroupChats()),
        lambda: bot.set_my_commands(commands, scope=private),
    )
    for call in calls:
        try:
            await call()
        except Exception as exc:
            logs.event("commands_failed", exc=type(exc).__name__)


async def startup_checks(bot: Bot, settings: Settings, ctx: AppContext) -> None:
    """getMe (an invalid token or a network failure raises: exit 1), webhook, commands.

    Rights are no longer checked here (R89): groups become pending and the reconcile loop
    activates them.
    """
    me = await bot.get_me()
    ctx.bot_username = me.username or ""
    ctx.bot_id = me.id
    await bot.delete_webhook(drop_pending_updates=False)
    await register_commands(bot)


async def amain(
    env: Mapping[str, str] | None = None,
    bot_factory: Callable[[Settings], Bot] | None = None,
) -> int:
    try:
        settings = load_settings(os.environ if env is None else env)
    except ConfigError as exc:
        print(f"config error: {exc.var}", file=sys.stderr)
        return 2
    logs.setup_logging()
    db: Database | None = None
    bot: Bot | None = None
    try:
        db = Database(settings.database_path, settings.legacy_chat_id, tz=settings.tz)
        today = limits.local_day(int(time.time()), settings.tz)
        if settings.legacy_chat_id is not None:
            groups.ensure_legacy(db, settings.legacy_chat_id, today, int(time.time()))
        db.purge(today)
        logs.event("recovered", count=db.recover())
        ctx = AppContext(settings, db, drafts.DraftStore(time.monotonic))
        bot = (bot_factory or make_bot)(settings)
        await startup_checks(bot, settings, ctx)
        logs.event("startup_ok")
        await build_dispatcher(ctx).start_polling(
            bot,
            allowed_updates=ALLOWED_UPDATES,
            handle_signals=True,
            tasks_shutdown_timeout=GRACE,
        )
    except Exception as exc:  # type name only: messages may carry data
        logs.event("startup_failed", exc=type(exc).__name__)
        return 1
    finally:
        if db is not None:
            db.close()
        if bot is not None:
            await bot.session.close()
        logs.event("shutdown")
    return 0


def make_bot(settings: Settings) -> Bot:
    return Bot(
        settings.bot_token,
        session=AiohttpSession(timeout=20),
        default=DefaultBotProperties(parse_mode=None),
    )


def main() -> None:
    sys.excepthook = logs.excepthook
    load_dotenv()
    try:
        code = asyncio.run(amain())
    except KeyboardInterrupt:
        code = 0
    raise SystemExit(code)


if __name__ == "__main__":
    main()
