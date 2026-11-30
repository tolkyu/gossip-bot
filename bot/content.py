"""Incoming message parsing and post rendering (text, photo, video)."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from bot import texts

TEXT_LIMIT = 3500
CAPTION_LIMIT = 800
POLL_QUESTION_LIMIT = 200
POLL_OPTION_LIMIT = 100
POLL_MIN_OPTIONS = 2
POLL_MAX_OPTIONS = 10


def utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class Content:
    kind: str  # "text" | "photo" | "video" | "poll" (question in ``text``)
    text: str  # message text or caption (may be empty for media)
    file_id: str | None = None
    spoiler: bool = False
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reject:
    reason: str


def parse_message(msg: Any) -> Content | Reject:
    """Accept text, one photo or one video (+caption). Entities are never read (D8)."""
    if getattr(msg, "forward_origin", None) is not None:
        return Reject(texts.UNSUPPORTED_CONTENT)
    if getattr(msg, "media_group_id", None) is not None:
        return Reject(texts.ALBUM_REJECTED)
    text = getattr(msg, "text", None)
    if text is not None:
        text = text.strip()
        if not text:
            return Reject(texts.EMPTY_CONTENT)
        length = utf16_len(text)
        if length > TEXT_LIMIT:
            return Reject(texts.TOO_LONG_TEXT.format(actual=length, limit=TEXT_LIMIT))
        return Content("text", text)
    if getattr(msg, "animation", None) is not None:
        return Reject(texts.UNSUPPORTED_CONTENT)
    photo = getattr(msg, "photo", None)
    video = getattr(msg, "video", None)
    if photo:
        kind, file_id = "photo", max(photo, key=lambda p: p.width * p.height).file_id
    elif video is not None:
        kind, file_id = "video", video.file_id
    else:
        return Reject(texts.UNSUPPORTED_CONTENT)
    caption = (getattr(msg, "caption", None) or "").strip()
    length = utf16_len(caption)
    if length > CAPTION_LIMIT:
        return Reject(texts.TOO_LONG_CAPTION.format(actual=length, limit=CAPTION_LIMIT))
    spoiler = bool(getattr(msg, "has_media_spoiler", False))
    return Content(kind, caption, file_id, spoiler)


def visible_key(line: str) -> str:
    """Comparison key: what a reader sees (no format characters, NFKC, casefold)."""
    shown = "".join(ch for ch in line if unicodedata.category(ch) != "Cf")
    return unicodedata.normalize("NFKC", shown).casefold().strip()


def parse_poll(msg: Any) -> Content | Reject:
    """R65: one plain text message, first line = question, next 2-10 lines = options."""
    if getattr(msg, "forward_origin", None) is not None or getattr(msg, "poll", None) is not None:
        return Reject(texts.POLL_UNSUPPORTED)
    text = getattr(msg, "text", None)
    if text is None:
        return Reject(texts.POLL_UNSUPPORTED)
    lines = [line.strip() for line in text.splitlines() if visible_key(line)]
    if not lines:
        return Reject(texts.EMPTY_CONTENT)
    question, options = lines[0], lines[1:]
    if not POLL_MIN_OPTIONS <= len(options) <= POLL_MAX_OPTIONS:
        return Reject(
            texts.POLL_OPTION_COUNT.format(
                lo=POLL_MIN_OPTIONS, hi=POLL_MAX_OPTIONS, actual=len(options)
            )
        )
    length = utf16_len(question)
    if length > POLL_QUESTION_LIMIT:
        return Reject(texts.POLL_QUESTION_LONG.format(actual=length, limit=POLL_QUESTION_LIMIT))
    for option in options:
        length = utf16_len(option)
        if length > POLL_OPTION_LIMIT:
            return Reject(texts.POLL_OPTION_LONG.format(actual=length, limit=POLL_OPTION_LIMIT))
    if len({visible_key(o) for o in options}) != len(options):
        return Reject(texts.POLL_DUPLICATE)
    return Content("poll", question, options=tuple(options))


def ttl_line(ttl_hours: int) -> str:
    return texts.TTL_LINE.format(label=texts.TTL_LABELS[ttl_hours]) if ttl_hours else ""


def render(
    content: Content,
    intro: str,
    number: int | None,
    parent: int | None = None,
    fmt: str = "gossip",
    ttl_hours: int = 0,
) -> str:
    """Final post text or caption; ``number=None`` renders the preview placeholder."""
    num = number or 0
    if parent is not None:
        out = texts.render_reply(num, parent, content.text)
    elif content.kind == "poll":
        out = texts.render_poll(num, content.text)
    elif fmt == "confession":
        out = texts.render_confession(num, content.text)
    else:
        out = texts.render_post(num, intro, content.text)
    if ttl_hours:
        out += ("\n" if content.kind == "poll" else "\n\n") + ttl_line(ttl_hours)
    return out.replace("№000", "№…", 1) if number is None else out
