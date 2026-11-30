"""HMAC keys, day math, quota reservation and finalization (D4, D5, D16, D17).

Everything here is synchronous: a transaction never spans an ``await``.
"""

from __future__ import annotations

import hashlib
import hmac
import math
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from bot.groups import GroupContext


def _mac(secret: bytes, message: str) -> str:
    return hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()


def owner_key(secret: bytes, scope: str | int, number: int, uid: int) -> str:
    return _mac(secret, f"owner:{scope}:{number}:{uid}")


def quota_key(secret: bytes, scope: str | int, day: str, uid: int) -> str:
    return _mac(secret, f"quota:{scope}:{day}:{uid}")


def report_key(secret: bytes, scope: str | int, number: int, uid: int) -> str:
    return _mac(secret, f"report:{scope}:{number}:{uid}")


def rquota_key(secret: bytes, scope: str | int, day: str, uid: int) -> str:
    return _mac(secret, f"rquota:{scope}:{day}:{uid}")


def member_key(secret: bytes, scope: str | int, uid: int) -> str:
    return _mac(secret, f"member:{scope}:{uid}")


REPORT_DAILY_LIMIT = 10


def local_day(now: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(now, tz).date().isoformat()


class Cooldowns:
    """In-memory per-user cooldown (D17): monotonic stamps, pruned, reset by restart."""

    def __init__(self) -> None:
        self._last: dict[int, float] = {}

    def remaining(self, uid: int, mono: float, rate: int) -> int:
        last = self._last.get(uid)
        if last is None:
            return 0
        return max(0, math.ceil(rate - max(0.0, mono - last)))

    def stamp(self, uid: int, mono: float) -> float | None:
        prev = self._last.get(uid)
        self._last[uid] = mono
        return prev

    def restore(self, uid: int, stamped: float, prev: float | None) -> None:
        """Undo a stamp unless a newer one replaced it."""
        if self._last.get(uid) != stamped:
            return
        if prev is None:
            del self._last[uid]
        else:
            self._last[uid] = prev

    def prune(self, mono: float, rate: int) -> None:
        for uid in [u for u, t in self._last.items() if mono - t >= rate]:
            del self._last[uid]


@dataclass(frozen=True)
class Reservation:
    pub_id: int  # the public number within the group (R86)
    qkey: str
    uid: int
    stamped: float
    prev_stamp: float | None
    parent_message_id: int | None = None
    chat_id: int = 0  # chat the row was reserved for (D33): the send goes there


@dataclass(frozen=True)
class Refused:
    kind: str  # "cooldown" | "daily" | "parent"
    value: int  # seconds remaining or the daily limit


def delete_at_for(now: int, ttl_hours: int) -> int | None:
    """Epoch of disappearance rounded up to 10 minutes (R67); None = never."""
    if ttl_hours <= 0:
        return None
    return -(-(now + ttl_hours * 3600) // 600) * 600


def reserve(
    gc: GroupContext,
    uid: int,
    kind: str,
    parent_id: int | None,
    fmt: str = "gossip",
    ttl_hours: int = 0,
) -> Reservation | Refused:
    """Atomically check and consume quota and insert the ``pending`` row (D5, D16)."""
    app = gc.app
    s = app.settings
    mono = app.mono()
    gc.rt.cooldowns.prune(mono, s.rate_limit)
    wait = gc.rt.cooldowns.remaining(uid, mono, s.rate_limit)
    if wait > 0:
        return Refused("cooldown", wait)
    day = local_day(app.now(), s.tz)
    qkey = gc.quota_key(day, uid)
    out = gc.db.reserve(
        kind=kind,
        parent_number=parent_id,
        day=day,
        fmt=fmt,
        delete_at=delete_at_for(app.now(), ttl_hours),
        qkey=qkey,
        daily_limit=s.daily_limit,
        owner_of=lambda number: gc.owner_key(number, uid),
    )
    if isinstance(out, str):
        return Refused(out, 0 if out == "parent" else s.daily_limit)
    if out.purged:
        gc.db.checkpoint()
    prev = gc.rt.cooldowns.stamp(uid, mono)
    return Reservation(out.number, qkey, uid, mono, prev, out.parent_message_id, out.chat_id)


def finalize_published(gc: GroupContext, res: Reservation, message_id: int) -> None:
    gc.db.finalize_published(res.pub_id, message_id)


def finalize_unknown(gc: GroupContext, res: Reservation) -> None:
    """Ambiguous outcome: quota and cooldown stay consumed, owner hash is dropped."""
    gc.db.finalize_unknown(res.pub_id)


def finalize_failed(gc: GroupContext, res: Reservation) -> None:
    """Definite failure: refund the quota unit and restore the previous cooldown."""
    gc.db.finalize_failed(res.pub_id, res.qkey)
    gc.rt.cooldowns.restore(res.uid, res.stamped, res.prev_stamp)


class Throttle:
    """Per-user in-memory token bucket guarding every private update before any API call.

    Bounded: refilled buckets are equivalent to absent ones and are pruned first; if the table is
    still full, the bucket closest to full is evicted, so a drained (abusive) bucket is the last
    to go and cannot be reset cheaply.
    """

    def __init__(
        self, capacity: float = 20.0, refill: float = 1.0, max_entries: int = 10_000
    ) -> None:
        self.capacity = capacity
        self.refill = refill
        self.max_entries = max_entries
        self._buckets: dict[int, tuple[float, float]] = {}

    def _level(self, uid: int, now: float) -> float:
        tokens, last = self._buckets[uid]
        return min(self.capacity, tokens + max(0.0, now - last) * self.refill)

    def allow(self, uid: int, now: float) -> bool:
        if uid in self._buckets:
            tokens = self._level(uid, now)
        else:
            if len(self._buckets) >= self.max_entries:
                self._make_room(now)
            tokens = self.capacity
        if tokens < 1.0:
            self._buckets[uid] = (tokens, now)
            return False
        self._buckets[uid] = (tokens - 1.0, now)
        return True

    def _make_room(self, now: float) -> None:
        for uid in [u for u in self._buckets if self._level(u, now) >= self.capacity]:
            del self._buckets[uid]
        if len(self._buckets) >= self.max_entries:
            del self._buckets[max(self._buckets, key=lambda u: self._level(u, now))]

    def prune(self, now: float) -> None:
        """Drop refilled buckets (equivalent to absent) so idle user IDs leave memory."""
        for uid in [u for u in self._buckets if self._level(u, now) >= self.capacity]:
            del self._buckets[uid]

    def __len__(self) -> int:
        return len(self._buckets)
