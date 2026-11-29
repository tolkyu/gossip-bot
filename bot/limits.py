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
    from bot.handlers import AppContext


def _mac(secret: bytes, message: str) -> str:
    return hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()


def owner_key(secret: bytes, chat: int, pub_id: int, uid: int) -> str:
    return _mac(secret, f"owner:{chat}:{pub_id}:{uid}")


def quota_key(secret: bytes, chat: int, day: str, uid: int) -> str:
    return _mac(secret, f"quota:{chat}:{day}:{uid}")


def report_key(secret: bytes, chat: int, pub_id: int, uid: int) -> str:
    return _mac(secret, f"report:{chat}:{pub_id}:{uid}")


def rquota_key(secret: bytes, chat: int, day: str, uid: int) -> str:
    return _mac(secret, f"rquota:{chat}:{day}:{uid}")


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
    pub_id: int
    qkey: str
    uid: int
    stamped: float
    prev_stamp: float | None
    parent_message_id: int | None = None


@dataclass(frozen=True)
class Refused:
    kind: str  # "cooldown" | "daily" | "parent"
    value: int  # seconds remaining or the daily limit


def reserve(ctx: AppContext, uid: int, kind: str, parent_id: int | None) -> Reservation | Refused:
    """Atomically check and consume quota and insert the ``pending`` row (D5, D16)."""
    s = ctx.settings
    mono = ctx.mono()
    ctx.cooldowns.prune(mono, s.rate_limit)
    wait = ctx.cooldowns.remaining(uid, mono, s.rate_limit)
    if wait > 0:
        return Refused("cooldown", wait)
    day = local_day(ctx.now(), s.tz)
    qkey = quota_key(s.secret, s.group_chat_id, day, uid)
    purged = 0
    parent_mid: int | None = None
    with ctx.db.tx() as conn:
        if kind == "reply":
            parent = conn.execute(
                "SELECT message_id FROM publications "
                "WHERE id=? AND chat_id=? AND status='published'",
                (parent_id, s.group_chat_id),
            ).fetchone()
            if parent is None:
                return Refused("parent", 0)
            parent_mid = parent[0]
        row = conn.execute("SELECT count FROM quota WHERE key=?", (qkey,)).fetchone()
        count = row[0] if row else 0
        if count >= s.daily_limit:
            return Refused("daily", s.daily_limit)
        conn.execute(
            "INSERT INTO quota (key, day, count) VALUES (?, ?, 1) "
            "ON CONFLICT (key) DO UPDATE SET count = count + 1",
            (qkey, day),
        )
        cur = conn.execute(
            "INSERT INTO publications (chat_id, kind, parent_id, status, day) "
            "VALUES (?, ?, ?, 'pending', ?)",
            (s.group_chat_id, kind, parent_id, day),
        )
        pub_id = cur.lastrowid
        assert pub_id is not None
        conn.execute(
            "UPDATE publications SET owner_hash=? WHERE id=?",
            (owner_key(s.secret, s.group_chat_id, pub_id, uid), pub_id),
        )
        purged = conn.execute("DELETE FROM quota WHERE day < ?", (day,)).rowcount
    if purged:
        ctx.db.checkpoint()
    prev = ctx.cooldowns.stamp(uid, mono)
    return Reservation(pub_id, qkey, uid, mono, prev, parent_mid)


def finalize_published(ctx: AppContext, res: Reservation, message_id: int) -> None:
    with ctx.db.tx() as conn:
        conn.execute(
            "UPDATE publications SET status='published', message_id=? "
            "WHERE id=? AND status='pending'",
            (message_id, res.pub_id),
        )


def finalize_unknown(ctx: AppContext, res: Reservation) -> None:
    """Ambiguous outcome: quota and cooldown stay consumed, owner hash is dropped."""
    with ctx.db.tx() as conn:
        conn.execute(
            "UPDATE publications SET status='unknown', owner_hash=NULL "
            "WHERE id=? AND status='pending'",
            (res.pub_id,),
        )
    ctx.db.checkpoint()


def finalize_failed(ctx: AppContext, res: Reservation) -> None:
    """Definite failure: refund the quota unit and restore the previous cooldown."""
    with ctx.db.tx() as conn:
        conn.execute(
            "UPDATE publications SET status='failed', owner_hash=NULL "
            "WHERE id=? AND status='pending'",
            (res.pub_id,),
        )
        conn.execute("UPDATE quota SET count = count - 1 WHERE key=? AND count > 0", (res.qkey,))
        conn.execute("DELETE FROM quota WHERE key=? AND count = 0", (res.qkey,))
    ctx.cooldowns.restore(res.uid, res.stamped, res.prev_stamp)
    ctx.db.checkpoint()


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
