"""Environment configuration. Errors name the variable, never its value."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from zoneinfo import ZoneInfo

TOKEN_RE = re.compile(r"^[0-9]{1,20}:[A-Za-z0-9_-]{3,}$")
INT_RE = re.compile(r"^-?[0-9]{1,20}$")
UINT_RE = re.compile(r"^[0-9]{1,9}$")
MIN_CHAT_ID = -(10**13)  # Telegram ids stay far inside int64; -100... supergroups ~ -1e12


class ConfigError(Exception):
    """Invalid configuration; ``var`` is the variable name only."""

    def __init__(self, var: str) -> None:
        super().__init__(var)
        self.var = var


@dataclass(frozen=True)
class Settings:
    bot_token: str
    legacy_chat_id: int | None
    secret: bytes
    database_path: str
    rate_limit: int
    daily_limit: int
    timezone: str
    tz: ZoneInfo
    digest_enabled: bool = True
    question_enabled: bool = True
    night_enabled: bool = True
    registration_open: bool = True


def _get(env: Mapping[str, str], name: str, default: str | None = None) -> str:
    value = (env.get(name) or "").strip()
    if value:
        return value
    if default is None:
        raise ConfigError(name)
    return default


def _positive(env: Mapping[str, str], name: str, default: str) -> int:
    value = _get(env, name, default)
    if not UINT_RE.fullmatch(value) or int(value) <= 0:
        raise ConfigError(name)
    return int(value)


def _flag(env: Mapping[str, str], name: str) -> bool:
    value = _get(env, name, "1")
    if value not in ("0", "1"):
        raise ConfigError(name)
    return value == "1"


def load_settings(env: Mapping[str, str]) -> Settings:
    token = _get(env, "BOT_TOKEN")
    if not TOKEN_RE.fullmatch(token):
        raise ConfigError("BOT_TOKEN")
    chat = (env.get("GROUP_CHAT_ID") or "").strip()  # optional (R89): only a legacy hint (R88)
    if chat and (not INT_RE.fullmatch(chat) or not MIN_CHAT_ID <= int(chat) < 0):
        raise ConfigError("GROUP_CHAT_ID")
    secret = _get(env, "ANONYMITY_SECRET")
    if len(secret) < 32 or len(set(secret)) < 10:
        raise ConfigError("ANONYMITY_SECRET")
    path = _get(env, "DATABASE_PATH")
    rate = _positive(env, "RATE_LIMIT_SECONDS", "60")
    daily = _positive(env, "DAILY_MESSAGE_LIMIT", "10")
    tzname = _get(env, "TIMEZONE", "Europe/Kyiv")
    try:
        tz = ZoneInfo(tzname)
    except (KeyError, ValueError, OSError):
        raise ConfigError("TIMEZONE") from None
    return Settings(
        token,
        int(chat) if chat else None,
        secret.encode(),
        path,
        rate,
        daily,
        tzname,
        tz,
        _flag(env, "DIGEST_ENABLED"),
        _flag(env, "QUESTION_ENABLED"),
        _flag(env, "CONFESSION_NIGHT_ENABLED"),
        _flag(env, "REGISTRATION_OPEN"),
    )
