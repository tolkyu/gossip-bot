"""In-memory drafts (D1, D6): never persisted, TTL by monotonic clock."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass

from bot.content import Content

ASK = "ask"
PREVIEW = "preview"
SENDING = "sending"
TTL = 900.0
ALBUM_TTL = 60.0
TTL_STEPS = (0, 1, 6, 24)  # hours until the post disappears; 0 = never (R66)


@dataclass
class Draft:
    uid: int
    kind: str
    parent_id: int | None
    state: str
    nonce: str
    expires: float
    content: Content | None = None
    intro: str | None = None
    format: str = "gossip"
    ttl: int = 0
    group_id: int = 0  # the group named on screen when the draft started (R84)


class DraftStore:
    def __init__(self, mono: Callable[[], float]) -> None:
        self._mono = mono
        self._drafts: dict[int, Draft] = {}
        self._albums: dict[tuple[int, str], float] = {}

    def sweep(self) -> int:
        """Drop every expired draft that is not being sent; returns how many."""
        now = self._mono()
        dead = [u for u, d in self._drafts.items() if d.state != SENDING and now >= d.expires]
        for uid in dead:
            del self._drafts[uid]
        self._albums = {k: t for k, t in self._albums.items() if now - t < ALBUM_TTL}
        return len(dead)

    def get(self, uid: int) -> Draft | None:
        self.sweep()
        return self._drafts.get(uid)

    def begin(
        self,
        uid: int,
        kind: str = "gossip",
        parent_id: int | None = None,
        fmt: str = "gossip",
        group_id: int = 0,
    ) -> Draft:
        self.sweep()
        draft = Draft(
            uid,
            kind,
            parent_id,
            ASK,
            secrets.token_hex(4),
            self._mono() + TTL,
            format=fmt,
            group_id=group_id,
        )
        self._drafts[uid] = draft
        return draft

    def set_content(self, draft: Draft, content: Content, intro: str) -> None:
        draft.content, draft.intro, draft.state = content, intro, PREVIEW
        self._renew(draft)

    def to_ask(self, draft: Draft) -> None:
        draft.content, draft.intro, draft.state = None, None, ASK
        self._renew(draft)

    def cycle_ttl(self, draft: Draft) -> None:
        """Next disappearing step; rotates the nonce (R66)."""
        draft.ttl = TTL_STEPS[(TTL_STEPS.index(draft.ttl) + 1) % len(TTL_STEPS)]
        self._renew(draft)

    def _renew(self, draft: Draft) -> None:
        draft.nonce = secrets.token_hex(4)
        draft.expires = self._mono() + TTL

    def remove(self, uid: int, draft: Draft | None = None) -> None:
        current = self._drafts.get(uid)
        if current is not None and draft is None and current.state == SENDING:
            return  # D37-4: only the publish that owns a SENDING draft may end it
        if current is not None and (draft is None or current is draft):
            del self._drafts[uid]

    def album_seen(self, uid: int, group_id: str) -> bool:
        """True if this album was already rejected once for the user (R45)."""
        now = self._mono()
        self.sweep()
        key = (uid, group_id)
        if key in self._albums:
            return True
        self._albums[key] = now
        return False
