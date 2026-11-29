"""Incoming message parsing and post rendering (text, photo, video)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bot import texts

TEXT_LIMIT = 3500
CAPTION_LIMIT = 800


def utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class Content:
    kind: str  # "text" | "photo" | "video"
    text: str  # message text or caption (may be empty for media)
    file_id: str | None = None
    spoiler: bool = False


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


def render(content: Content, intro: str, number: int | None, parent: int | None = None) -> str:
    """Final post text or caption; ``number=None`` renders the preview placeholder."""
    num = number or 0
    if parent is not None:
        out = texts.render_reply(num, parent, content.text)
    else:
        out = texts.render_post(num, intro, content.text)
    return out.replace("№000", "№…", 1) if number is None else out
