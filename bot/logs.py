"""Privacy-preserving logging (D14): lifecycle events and exception type names only."""

from __future__ import annotations

import logging
import sys
from typing import IO

ALLOWED_FIELDS = ("exc", "status", "count", "ms")
_log = logging.getLogger("bot")


def event(name: str, **fields: object) -> None:
    """Log ``name`` plus whitelisted scalar fields; everything else is dropped."""
    parts = [name]
    for key in ALLOWED_FIELDS:
        value = fields.get(key)
        if isinstance(value, (int, str)) and not isinstance(value, bool):
            text = str(value)
            if key == "exc":
                text = "".join(ch for ch in text if ch.isalnum() or ch == "_")[:64]
            parts.append(f"{key}={text}")
    _log.info(" ".join(parts))


class ScrubFilter(logging.Filter):
    """Rewrites every record not coming from the ``bot`` logger to type names only."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "bot":
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
            return True
        exc = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else "redacted"
        record.msg = f"{record.name} {record.levelname} {exc}"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


def setup_logging(stream: IO[str] | None = None) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.addFilter(ScrubFilter())
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in ("aiogram", "aiogram.event", "aiohttp", "asyncio"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return handler


def excepthook(exc_type: type[BaseException], exc: BaseException, tb: object) -> None:
    """sys.excepthook replacement: type name only, no message or traceback."""
    print(f"fatal {exc_type.__name__}", file=sys.stderr)
