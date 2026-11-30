"""Connections, candidates and the in-memory group selection (R82-R84, D31, D35 B1).

The selection is a pointer kept in memory only. It never authorizes anything: every action
proves live membership of the group it acts in (``access.enter``) and every flow names that
group on screen. Connection records (``members``) are written only after such a proof and are
removed when Telegram says the user is definitely not in the group.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from aiogram import Bot

from bot import access, groups, limits, logs, texts
from bot.access import MembershipUnavailable, Refusal

if TYPE_CHECKING:
    from bot.groups import Group, GroupContext
    from bot.handlers import AppContext

MAX_PROBES = 10  # R90: getChatMember calls per user action
SESSION_TTL = 7 * 86400.0  # a selection outlives a day of silence: B1 "previous selection"
PENDING_TTL = 900.0  # a link waiting for its confirmation button
MAX_SESSIONS = 10_000


@dataclass
class Session:
    group_id: int | None
    expires: float
    pending: tuple[str, str] | None = None  # (token, link payload) awaiting a button
    pending_expires: float = 0.0


class Sessions:
    """uid -> selection. Bounded (oldest entries go first) and pruned; nothing is persisted."""

    def __init__(self, max_entries: int = MAX_SESSIONS) -> None:
        self.max_entries = max_entries
        self._s: dict[int, Session] = {}

    def __len__(self) -> int:
        return len(self._s)

    def get(self, uid: int, now: float) -> Session | None:
        found = self._s.get(uid)
        if found is not None and now >= found.expires:
            del self._s[uid]
            return None
        return found

    def selected(self, uid: int, now: float) -> int | None:
        found = self.get(uid, now)
        return found.group_id if found is not None else None

    def _put(self, uid: int, now: float) -> Session:
        found = self.get(uid, now)
        if found is None:
            if len(self._s) >= self.max_entries:
                self.prune(now)
            while len(self._s) >= self.max_entries:
                del self._s[next(iter(self._s))]  # dicts keep insertion order: oldest first
            found = Session(None, now + SESSION_TTL)
            self._s[uid] = found
        return found

    def select(self, uid: int, group_id: int, now: float) -> None:
        found = self._put(uid, now)
        found.group_id = group_id
        found.expires = now + SESSION_TTL
        found.pending = None
        self._s[uid] = self._s.pop(uid)  # most recent last

    def touch(self, uid: int, now: float) -> None:
        found = self.get(uid, now)
        if found is not None:
            found.expires = now + SESSION_TTL

    def set_pending(self, uid: int, token: str, link: str, now: float) -> None:
        found = self._put(uid, now)
        found.pending = (token, link)
        found.pending_expires = now + PENDING_TTL

    def take_pending(self, uid: int, token: str, now: float) -> str | None:
        """The link waiting for ``token``'s confirmation, once; None when there is none."""
        found = self.get(uid, now)
        if found is None or found.pending is None:
            return None
        pending, found.pending = found.pending, None
        if pending[0] != token or now >= found.pending_expires:
            return None
        return pending[1]

    def drop(self, uid: int) -> None:
        self._s.pop(uid, None)

    def prune(self, now: float) -> None:
        for uid in [u for u, s in self._s.items() if now >= s.expires]:
            del self._s[uid]
        for found in self._s.values():
            if found.pending is not None and now >= found.pending_expires:
                found.pending = None


@dataclass(frozen=True)
class Ask:
    """The user must choose: several verified groups and no unambiguous selection (B1)."""

    options: tuple[Group, ...] = field(default_factory=tuple)


# --- candidates ---------------------------------------------------------------------------------
def member_key(app: AppContext, group: Group, uid: int) -> str:
    return limits.member_key(app.settings.secret, group.scope, uid)


def remember(app: AppContext, group: Group, uid: int) -> None:
    """Connection record, only after a live proof of membership in ``group``."""
    groups.add_member(app.db, member_key(app, group, uid), group.id)


def forget(app: AppContext, group: Group, uid: int) -> None:
    groups.drop_member(app.db, member_key(app, group, uid))


def candidates(app: AppContext, uid: int) -> list[Group]:
    """Active groups with a record, plus the legacy group always (B1). No API call.

    Order: the selected group, the legacy group, then group id; at most MAX_PROBES.
    """
    active = groups.active(app.db)
    keys = {member_key(app, g, uid): g for g in active}
    have = set(groups.member_groups(app.db, list(keys)).values())
    found = {g.id: g for g in active if g.id in have}
    legacy = groups.legacy(app.db)
    if legacy is not None:
        found.setdefault(legacy.id, legacy)
    selected = app.sessions.selected(uid, app.mono())

    def order(g: Group) -> tuple[int, int, int]:
        return (g.id != selected, not g.legacy, g.id)

    return sorted(found.values(), key=order)[:MAX_PROBES]


def no_groups(app: AppContext) -> bool:
    """Nothing to act on at all (zero groups is a valid state, R89)."""
    return groups.legacy(app.db) is None and not groups.active(app.db)


def multi(app: AppContext, uid: int) -> bool:
    """True when the user has two or more candidates: names then carry the registration date."""
    return len(candidates(app, uid)) >= 2


def label(group: Group, with_date: bool) -> str:
    title = group.title or texts.GROUP_UNNAMED
    if not with_date:
        return texts.GROUP_LABEL.format(title=title)
    code = short_code(group.token)
    return texts.GROUP_LABEL_DATE.format(title=title, date=_date(group.registered), code=code)


def short_code(token: str) -> str:
    """D37-1: first 4 hex of SHA-256 of the group token: stable across restarts and renames,
    and it tells apart groups that share a title and a day."""
    return hashlib.sha256(token.encode()).hexdigest()[:4]


def _date(day: str) -> str:
    year, month, number = day.split("-")
    return f"{number}.{month}.{year}"


def head(app: AppContext, group: Group, uid: int) -> str:
    """First lines of a user-visible result: the group, whenever the user has 2+ candidates."""
    if not multi(app, uid):
        return ""
    return texts.IN_GROUP.format(label=label(group, True)) + "\n\n"


def head_admin(app: AppContext, group: Group, uid: int) -> str:
    """Like ``head``, and always when several groups are active: an admin may serve many of
    them without any connection record, so a moderation message must say which one."""
    if multi(app, uid) or len(groups.active(app.db)) > 1:
        return texts.IN_GROUP.format(label=label(group, True)) + "\n\n"
    return ""


def option_labels(options: list[Group] | tuple[Group, ...]) -> list[str]:
    """Titles with registration dates (B2); identical labels get ' #1', ' #2' by group id."""
    labels = [label(g, True) for g in options]
    counts = {text: labels.count(text) for text in labels}
    seen: dict[str, int] = {}
    out = []
    for text in labels:
        if counts[text] > 1:
            seen[text] = seen.get(text, 0) + 1
            text = f"{text} #{seen[text]}"
        out.append(text)
    return out


# --- live probes --------------------------------------------------------------------------------
async def decoy(app: AppContext, bot: Bot, uid: int) -> None:
    """Spend the one getChatMember a known token would cost, so an unknown token looks alike.

    The result is ignored by design; with no group at all there is nothing to probe."""
    active = groups.active(app.db)
    if not active:
        return
    try:
        await bot.get_chat_member(active[0].chat_id, uid)
    except Exception as exc:
        logs.event("decoy_failed", exc=type(exc).__name__)


def may_probe(app: AppContext, uid: int, used: int) -> bool:
    """D37-3: the first probe of an action is free (it is what a single-group user costs, and the
    per-update throttle already charged it). Every further one is charged to the user's own
    throttle and to the global probe bucket; when either is empty the caller fails closed."""
    if used == 0:
        return True
    now = app.mono()
    return app.throttle.allow(uid, now) and app.probe_bucket.allow(0, now)


@dataclass
class Survey:
    verified: list[Group]
    unavailable: int = 0


async def survey(
    app: AppContext, bot: Bot, uid: int, *, skip: set[int] | None = None, used: int = 0
) -> Survey:
    """Probe the candidates (live, at most MAX_PROBES calls including ``used``)."""
    skip = skip or set()
    found = Survey([])
    for group in candidates(app, uid):
        if group.id in skip:
            continue
        if used >= MAX_PROBES:
            break
        if not may_probe(app, uid, used):
            found.unavailable += 1  # over budget: "try later", never "not a member"
            break
        used += 1
        try:
            ok = await access.membership(bot, group.chat_id, uid)
        except MembershipUnavailable:
            found.unavailable += 1
            continue
        if ok:
            found.verified.append(group)
        else:
            forget(app, group, uid)  # a definite non-member: the record goes
    return found


async def resolve(
    app: AppContext, bot: Bot, uid: int, *, skip: set[int] | None = None, used: int = 0
) -> GroupContext | Refusal | Ask:
    """The group a plain action (menu button, command, callback without a token) acts in.

    One call when a selection exists; otherwise the candidates are verified live. Silent
    auto-selection only for exactly one verified candidate and no earlier selection (B1).
    """
    now = app.mono()
    prev = app.sessions.selected(uid, now)
    skip = set(skip or ())  # groups the caller has just proven the user is not in
    unusable = False  # proven member of the previous selection, but the group is unusable
    if prev is not None and prev not in skip:
        current = groups.get(app.db, prev)
        if current is not None:
            used += 1
            skip.add(prev)
            entered = await access.enter(app, bot, uid, current)
            if not isinstance(entered, Refusal):
                app.sessions.touch(uid, now)
                return entered
            if entered.kind == "unavailable":
                return entered
            if entered.kind == "not_member":
                forget(app, current, uid)
            else:
                unusable = True
    found = await survey(app, bot, uid, skip=skip, used=used)
    if not found.verified:
        if found.unavailable:
            return Refusal("unavailable")
        return Refusal("inactive" if unusable or no_groups(app) else "not_member")
    if prev is None and len(found.verified) == 1 and not found.unavailable:
        return await choose(app, bot, uid, found.verified[0])
    return Ask(tuple(found.verified))


async def choose(
    app: AppContext, bot: Bot, uid: int, group: Group, *, proven: bool = True
) -> GroupContext | Refusal:
    """Select ``group`` after a live proof: record, remember in memory, build the context."""
    entered = await access.enter(app, bot, uid, group, proven=proven)
    if isinstance(entered, Refusal):
        return entered
    remember(app, group, uid)
    app.sessions.select(uid, group.id, app.mono())
    return entered
