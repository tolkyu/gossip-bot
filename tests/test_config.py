import pytest

from bot.config import ConfigError, load_settings
from tests.conftest import ENV


def env(**kw):
    e = {**ENV}
    e.update(kw)
    return {k: v for k, v in e.items() if v is not None}


def test_defaults_and_values():
    s = load_settings(env())
    assert (s.rate_limit, s.daily_limit, s.timezone) == (60, 10, "Europe/Kyiv")
    assert s.legacy_chat_id < 0 and isinstance(s.secret, bytes)


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("BOT_TOKEN", None),
        ("BOT_TOKEN", "  "),
        ("BOT_TOKEN", "nocolon"),
        ("GROUP_CHAT_ID", "12345"),
        ("GROUP_CHAT_ID", "0"),
        ("GROUP_CHAT_ID", "abc"),
        ("ANONYMITY_SECRET", None),
        ("ANONYMITY_SECRET", "short"),
        ("ANONYMITY_SECRET", "a" * 40),
        ("ANONYMITY_SECRET", "ab" * 20),
        ("DATABASE_PATH", None),
        ("RATE_LIMIT_SECONDS", "0"),
        ("RATE_LIMIT_SECONDS", "x"),
        ("RATE_LIMIT_SECONDS", "-5"),
        ("DAILY_MESSAGE_LIMIT", "0"),
        ("DAILY_MESSAGE_LIMIT", "1.5"),
        ("TIMEZONE", "Mars/Olympus"),
    ],
)
def test_invalid_names_variable_not_value(var, value):
    with pytest.raises(ConfigError) as err:
        load_settings(env(**{var: value}))
    assert err.value.var == var
    if value and len(value) > 3:
        assert value not in str(err.value)


def test_optional_overrides():
    s = load_settings(env(RATE_LIMIT_SECONDS="5", DAILY_MESSAGE_LIMIT="2", TIMEZONE="UTC"))
    assert (s.rate_limit, s.daily_limit, s.timezone) == (5, 2, "UTC")


def test_group_chat_id_is_optional():
    for blank in (None, "", "  "):
        values = {**env()}
        values.pop("GROUP_CHAT_ID", None)
        if blank is not None:
            values["GROUP_CHAT_ID"] = blank
        assert load_settings(values).legacy_chat_id is None
