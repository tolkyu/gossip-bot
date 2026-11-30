"""Routers: start/menu, draft flow, my list, reports, moderation, global error handler.

Private chats only (D15). Every flow acts in exactly one group, named on screen, and proves live
membership of it first (``access.enter``); the selection in ``bot.selection`` is only a pointer.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
    TelegramObject,
)

from bot import (
    access,
    chats,
    drafts,
    groups,
    jobs,
    limits,
    logs,
    mine,
    publish,
    reports,
    selection,
    texts,
)
from bot.config import Settings
from bot.content import (
    CAPTION_LIMIT,
    POLL_MAX_OPTIONS,
    POLL_MIN_OPTIONS,
    POLL_OPTION_LIMIT,
    POLL_QUESTION_LIMIT,
    TEXT_LIMIT,
    Content,
    Reject,
    parse_message,
    parse_poll,
    render,
)
from bot.db import Database
from bot.groups import Group, GroupContext, GroupRuntime
from bot.limits import Throttle
from bot.ui import edit_or_say, menu_keyboard, safe_answer, say, with_home

SWEEP_SECONDS = 60.0
TTL_SECONDS = 60.0
TTL_BATCH = 20
TTL_BACKOFF_FIRST = 120.0  # longer than a tick, so healthy rows go first
TTL_BACKOFF_MAX = 3600.0
TTL_PACE = 0.05  # seconds between two deletions: at most 20 a second, below Telegram's 30
CMD = {name: Command(name) for name, _ in texts.COMMANDS}  # one source for filters (R55)


@dataclass
class AppContext:
    settings: Settings
    db: Database
    drafts: drafts.DraftStore
    bot_username: str = ""
    bot_id: int = 0  # from getMe at startup; 0 until then (Bot.id is the fallback)
    now: Callable[[], int] = lambda: int(time.time())
    mono: Callable[[], float] = time.monotonic
    throttle: Throttle = field(default_factory=Throttle)
    # per-chat flood guard for group updates (s4): 5 at once, one more every 10 s
    chat_throttle: Throttle = field(
        default_factory=lambda: Throttle(capacity=5.0, refill=0.1, max_entries=1000)
    )
    # D37-3: global bucket for the extra getChatMember probes of multi-group users
    probe_bucket: Throttle = field(
        default_factory=lambda: Throttle(capacity=60.0, refill=10.0, max_entries=1)
    )
    reg_day: str = ""  # D37-2: registrations counted in memory, robust to purges
    reg_count: int = 0
    left: dict[int, float] = field(default_factory=dict)  # chats just left
    runtimes: dict[int, GroupRuntime] = field(default_factory=dict)  # group id -> state (R85)
    sessions: selection.Sessions = field(default_factory=selection.Sessions)  # R83, memory only
    sweep_interval: float = SWEEP_SECONDS
    sweeper: asyncio.Task | None = None
    ttl_interval: float = TTL_SECONDS
    ttl_pace: float = TTL_PACE
    ttl_task: asyncio.Task | None = None
    jobs_interval: float = jobs.JOBS_SECONDS
    job_pace: float = 0.05  # seconds between two group sends of the jobs loop
    jobs_cursor: int = 0  # group id where the next jobs tick starts (budget rotation)
    jobs_task: asyncio.Task | None = None
    reconcile_interval: float = SWEEP_SECONDS
    reconcile_pace: float = 0.1  # seconds between startup reconcile calls
    reconcile_cursor: int = 0  # last group served by a reconcile tick (rotation)
    reconcile_task: asyncio.Task | None = None

    def runtime(self, group_id: int) -> GroupRuntime:
        """State of one group, created lazily (R85)."""
        return self.runtimes.setdefault(group_id, GroupRuntime())

    def current_group(self) -> Group | None:
        """The legacy group, else the only active one; tests only (handlers go through
        ``access.enter`` and the selection)."""
        found = groups.primary(self.db, self.settings.legacy_chat_id)
        if found is None:
            active = groups.active(self.db)
            found = active[0] if len(active) == 1 else None
        return found

    def single(self) -> GroupContext:
        """System context of the current group; tests only (handlers go through access.enter)."""
        group = self.current_group()
        if group is None:
            raise RuntimeError("no group")
        return GroupContext.for_system(self, group)


def preview_keyboard(nonce: str, ttl: int = 0) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(text=texts.BTN_PUBLISH, callback_data=f"dr:ok:{nonce}"),
        InlineKeyboardButton(text=texts.BTN_EDIT, callback_data=f"dr:ed:{nonce}"),
        InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data=f"dr:cx:{nonce}"),
    ]
    label = texts.BTN_TTL.format(label=texts.TTL_LABELS[ttl])
    ttl_row = [InlineKeyboardButton(text=label, callback_data=f"dr:tt:{nonce}")]
    return InlineKeyboardMarkup(inline_keyboard=[row, ttl_row])


def _private_message(msg: Message) -> bool:
    user = msg.from_user
    return msg.chat.type == "private" and user is not None and not user.is_bot


def _private_callback(cb: CallbackQuery) -> bool:
    msg = cb.message
    return msg is not None and msg.chat.type == "private" and not cb.from_user.is_bot


def _busy(ctx: AppContext, uid: int) -> bool:
    draft = ctx.drafts.get(uid)
    return draft is not None and draft.state == drafts.SENDING


REFUSAL_TEXT = {
    "not_member": texts.NOT_MEMBER,
    "unavailable": texts.MEMBERSHIP_UNAVAILABLE,
    "inactive": texts.BOT_UNAVAILABLE,
    "not_admin": texts.NOT_ADMIN,
}


def groups_markup(
    ctx: AppContext, uid: int, options: list[Group] | tuple[Group, ...]
) -> InlineKeyboardMarkup:
    """One ``sg:<token>`` button per verified group, with title and date (B2)."""
    current = ctx.sessions.selected(uid, ctx.mono())
    rows = []
    for group, text in zip(options, selection.option_labels(options), strict=True):
        if group.id == current:
            text = texts.BTN_CURRENT.format(label=text)
        rows.append([InlineKeyboardButton(text=text, callback_data=f"sg:{group.token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def say_groups(
    ctx: AppContext,
    bot: Bot,
    chat_id: int,
    uid: int,
    options: list[Group] | tuple[Group, ...],
    header: str,
) -> None:
    await say(bot, chat_id, header, groups_markup(ctx, uid, options))


async def refuse(ctx: AppContext, bot: Bot, chat_id: int, uid: int, why: access.Refusal) -> None:
    """The private answer to a refused entry; a definite non-member loses draft and keyboard."""
    if why.kind == "not_member":
        if not _busy(ctx, uid):
            ctx.drafts.remove(uid)
        await say(bot, chat_id, texts.NOT_MEMBER, ReplyKeyboardRemove())
    else:
        await say(bot, chat_id, REFUSAL_TEXT[why.kind])


async def gate(ctx: AppContext, bot: Bot, uid: int, chat_id: int) -> GroupContext | None:
    """Live membership, group status, then busy check for every entry. Sends the refusal itself.

    Several verified groups and no unambiguous selection: the user is asked (B1)."""
    res = await selection.resolve(ctx, bot, uid)
    if isinstance(res, selection.Ask):
        await say_groups(ctx, bot, chat_id, uid, res.options, texts.GROUPS_ASK)
        return None
    if isinstance(res, access.Refusal):
        await refuse(ctx, bot, chat_id, uid, res)
        return None
    if _busy(ctx, uid):
        await say(bot, chat_id, texts.ALREADY_PUBLISHING)
        return None
    return res


async def cb_member(ctx: AppContext, bot: Bot, cb: CallbackQuery) -> GroupContext | None:
    """Live membership and group status for a callback; answers with an alert when refused."""
    uid = cb.from_user.id
    res = await selection.resolve(ctx, bot, uid)
    if isinstance(res, selection.Ask):
        await safe_answer(cb)
        assert cb.message is not None
        await say_groups(ctx, bot, cb.message.chat.id, uid, res.options, texts.GROUPS_ASK)
        return None
    if isinstance(res, access.Refusal):
        await safe_answer(cb, REFUSAL_TEXT[res.kind], True)
        return None
    return res


def group_of(ctx: AppContext, token: str | None) -> Group | None:
    """The group a link or callback names: its token, or the legacy group for old forms (R81)."""
    if token is None:
        return groups.legacy(ctx.db)
    return groups.by_token(ctx.db, token)


async def cb_group(
    ctx: AppContext, bot: Bot, cb: CallbackQuery, token: str | None, *, admin: bool = False
) -> GroupContext | None:
    """Live membership (or admin rights) in the group the callback names; never the selection.

    An unknown token answers like a non-member, after a decoy probe (R81)."""
    uid = cb.from_user.id
    group = group_of(ctx, token)
    if group is None:
        if token is None:  # an old button, and there is no legacy group
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return None
        await selection.decoy(ctx, bot, uid)
        await safe_answer(cb, texts.NOT_ADMIN if admin else texts.NOT_MEMBER, True)
        return None
    entered = await access.enter(ctx, bot, uid, group, admin=admin)
    if isinstance(entered, access.Refusal):
        if entered.kind == "not_member":
            selection.forget(ctx, group, uid)
        await safe_answer(cb, REFUSAL_TEXT[entered.kind], True)
        return None
    return entered


async def discard(ctx: AppContext, bot: Bot, uid: int, chat_id: int) -> None:
    draft = ctx.drafts.get(uid)
    if draft is not None and draft.state != drafts.SENDING:  # D37-4: never a send in flight
        ctx.drafts.remove(uid, draft)
        await say(bot, chat_id, texts.DRAFT_DISCARDED)


async def start_draft(
    ctx: AppContext,
    bot: Bot,
    uid: int,
    chat_id: int,
    gc: GroupContext,
    parent_id: int | None = None,
    fmt: str = "gossip",
    switched: bool = False,
) -> None:
    """Begin a draft bound to ``gc``'s group; the prompt names that group (R84)."""
    ctx.drafts.begin(uid, "reply" if parent_id else "gossip", parent_id, fmt, gc.group.id)
    limits_txt = {"text_limit": TEXT_LIMIT, "caption_limit": CAPTION_LIMIT}
    if fmt == "poll":
        prompt = texts.PROMPT_POLL.format(
            lo=POLL_MIN_OPTIONS,
            hi=POLL_MAX_OPTIONS,
            question_limit=POLL_QUESTION_LIMIT,
            option_limit=POLL_OPTION_LIMIT,
        )
    elif fmt == "confession":
        prompt = texts.PROMPT_CONFESS.format(**limits_txt)
    elif parent_id:
        prompt = texts.PROMPT_REPLY.format(parent=parent_id, **limits_txt)
    else:
        prompt = texts.PROMPT_GOSSIP.format(**limits_txt)
    named = selection.label(gc.group, selection.multi(ctx, uid))
    line = (texts.NOW_IN_GROUP if switched else texts.IN_GROUP).format(label=named)
    await say(bot, chat_id, f"{prompt}\n\n{texts.IDENTIFY_WARNING}\n\n{texts.RULES}\n\n{line}")


async def show_menu(bot: Bot, chat_id: int, text: str = texts.WELCOME) -> None:
    await say(bot, chat_id, text, menu_keyboard())


async def show_preview(ctx: AppContext, bot: Bot, chat_id: int, draft: drafts.Draft) -> None:
    assert draft.content is not None and draft.intro is not None
    text = render(draft.content, draft.intro, None, draft.parent_id, draft.format)
    content = draft.content
    if content.kind == "poll":  # never a live poll in the preview (R65)
        options = "\n".join(texts.PREVIEW_POLL_OPTION.format(option=o) for o in content.options)
        text = f"{text}\n\n{options}"
        content = Content("text", text)
    await publish.deliver(bot, chat_id, content, text)
    header = {
        "confession": texts.PREVIEW_CONFESSION_HEADER,
        "poll": texts.PREVIEW_POLL_HEADER,
    }.get(draft.format, texts.PREVIEW_HEADER)
    if draft.parent_id:
        header = texts.PREVIEW_REPLY_HEADER
    parts = [header, texts.PLAIN_LINKS_WARNING, texts.IDENTIFY_WARNING, texts.RULES]
    target = groups.get(ctx.db, draft.group_id)
    if target is not None:  # the final preview always names title and date (B2)
        parts.append(texts.PREVIEW_GROUP.format(label=selection.label(target, True)))
    await say(bot, chat_id, "\n\n".join(parts), preview_keyboard(draft.nonce, draft.ttl))


async def refresh_preview_keyboard(bot: Bot, cb: CallbackQuery, draft: drafts.Draft) -> None:
    """Edit the keyboard in place after the nonce rotated; resend it if editing fails."""
    assert cb.message is not None
    markup = preview_keyboard(draft.nonce, draft.ttl)
    try:
        await bot.edit_message_reply_markup(
            chat_id=cb.message.chat.id, message_id=cb.message.message_id, reply_markup=markup
        )
    except Exception as exc:
        logs.event("ttl_edit_failed", exc=type(exc).__name__)
        await say(bot, cb.message.chat.id, texts.TTL_RESENT, markup)


async def show_my(gc: GroupContext, bot: Bot, chat_id: int, uid: int, page: int) -> None:
    head = selection.head(gc.app, gc.group, uid)
    text, markup = mine.page_view(gc, uid, page, head)
    await say(bot, chat_id, text, markup)


async def show_stats(gc: GroupContext, bot: Bot, chat_id: int, uid: int) -> None:
    ctx = gc.app
    s = ctx.settings
    today = limits.local_day(ctx.now(), s.tz)
    monday = date.fromisoformat(today)
    week = (monday - timedelta(days=monday.weekday())).isoformat()
    gdb = gc.db
    g_today, g_week, g_total, r_total = gdb.stats(today, week)
    confessions, polls = gdb.format_totals()
    body = texts.STATS.format(
        gossip_today=g_today, gossip_week=g_week, gossip_total=g_total, replies_total=r_total
    )
    extra = texts.STATS_FORMATS.format(confessions=confessions, polls=polls)
    await say(bot, chat_id, f"{selection.head(ctx, gc.group, uid)}{body}\n{extra}")


async def report_result(bot: Bot, chat: int, r: publish.Result, head: str = "") -> None:
    """Private reply after a publish attempt; failures to deliver it are swallowed (R52)."""
    ok_text = {
        "confession": texts.CONFESSION_SUCCESS,
        "poll": texts.POLL_SUCCESS,
    }.get(r.format, texts.PUBLISH_SUCCESS)
    if r.kind == "reply":
        ok_text = texts.REPLY_SUCCESS
    if r.status == "published" and r.ttl:
        ok_text += "\n\n" + texts.TTL_NOTE.format(label=texts.TTL_LABELS[r.ttl])
    markup = None
    if r.status == "published":
        link = access.group_link(r.chat_id, r.message_id)
        if link:
            ref = texts.PUBLISHED_REF.format(number=r.pub_id, link=link)
        else:
            ref = texts.PUBLISHED_REF_NO_LINK.format(number=r.pub_id)
        text, markup = f"{ok_text}\n\n{ref}", menu_keyboard()
    elif r.status == "not_member":
        text, markup = texts.NOT_MEMBER, ReplyKeyboardRemove()
    elif r.status == "parent_gone":
        text, markup = texts.PARENT_GONE, menu_keyboard()
    else:
        text = {
            "unavailable": texts.MEMBERSHIP_UNAVAILABLE,
            "halted": texts.BOT_UNAVAILABLE,
            "cooldown": texts.COOLDOWN.format(seconds=r.value),
            "daily": texts.DAILY_LIMIT.format(limit=r.value),
            "failed": texts.PUBLISH_FAILED_RETRY.format(seconds=r.value)
            if r.value
            else texts.PUBLISH_FAILED,
            "unknown": texts.PUBLISH_UNKNOWN + (texts.PUBLISH_UNKNOWN_TTL if r.ttl else ""),
        }[r.status]
    try:
        await say(bot, chat, head + text if r.status != "not_member" else text, markup)
    except Exception:
        logs.event("dm_failed")


def _report_confirm_markup(token: str, number: int) -> InlineKeyboardMarkup:
    return with_home(
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=texts.BTN_REPORT_CONFIRM, callback_data=f"rp:{token}:{number}"
                    ),
                    InlineKeyboardButton(
                        text=texts.BTN_REPORT_BACK, callback_data=f"rn:{token}:{number}"
                    ),
                ]
            ]
        )
    )


async def dispatch_link(
    ctx: AppContext,
    bot: Bot,
    uid: int,
    chat: int,
    gc: GroupContext,
    link: access.Link,
    switched: bool,
) -> None:
    """Run a deep link inside the group it names, which the caller has proven and selected
    (except ``p``, which never selects)."""
    group = gc.group
    if link.kind == "j":
        await discard(ctx, bot, uid, chat)
        named = selection.label(group, selection.multi(ctx, uid))
        await show_menu(bot, chat, texts.GROUP_SELECTED.format(label=named))
        return
    if link.kind in ("g", "c"):
        await discard(ctx, bot, uid, chat)
        fmt = "confession" if link.kind == "c" else "gossip"
        await start_draft(ctx, bot, uid, chat, gc, fmt=fmt, switched=switched)
        return
    assert link.number is not None
    found = gc.db.get_pub(link.number)
    allowed = ("published",) if link.kind == "r" else ("published", "unknown")
    if found is None or found[0] not in allowed:
        await show_menu(bot, chat, texts.LINK_UNAVAILABLE)
        return
    await discard(ctx, bot, uid, chat)
    if link.kind == "r":
        await start_draft(ctx, bot, uid, chat, gc, link.number, switched=switched)
        return
    text = selection.head(ctx, group, uid) + texts.REPORT_CONFIRM.format(number=link.number)
    await say(bot, chat, text, _report_confirm_markup(group.token, link.number))


async def link_denied(
    ctx: AppContext,
    bot: Bot,
    uid: int,
    chat: int,
    skip: set[int],
    used: int,
    verified_text: str = texts.NOT_MEMBER,
) -> None:
    """Not a member of the group the link names, or the token is unknown: one answer for both.

    Only a user with no verified group at all loses the keyboard and the draft. A user who is
    a member elsewhere gets ``verified_text``."""
    res = await selection.resolve(ctx, bot, uid, skip=skip, used=used)
    if isinstance(res, access.Refusal) and res.kind == "not_member":
        await refuse(ctx, bot, chat, uid, res)
    elif isinstance(res, access.Refusal):
        await say(bot, chat, texts.NOT_MEMBER)
    else:
        await say(bot, chat, verified_text)


async def open_link(ctx: AppContext, bot: Bot, uid: int, chat: int, payload: str) -> None:
    """R81, B1: prove the named group live; a link never switches silently."""
    link = access.split_link(payload)
    group = group_of(ctx, link.token)
    if group is None:
        await selection.decoy(ctx, bot, uid)  # same calls as an unknown token (R81)
        stale = texts.LINK_UNAVAILABLE if link.token is None else texts.NOT_MEMBER
        await link_denied(ctx, bot, uid, chat, set(), 1, stale)
        return
    entered = await access.enter(ctx, bot, uid, group)
    if isinstance(entered, access.Refusal):
        if entered.kind == "not_member":
            selection.forget(ctx, group, uid)
            await link_denied(ctx, bot, uid, chat, {group.id}, 1)
        else:
            await say(bot, chat, REFUSAL_TEXT[entered.kind])
        return
    selection.remember(ctx, group, uid)  # a link opened by a verified member is a proof (R82)
    if _busy(ctx, uid):
        await say(bot, chat, texts.ALREADY_PUBLISHING)
        return
    if link.kind in ("r", "p"):  # no question about a group for a post that is not there
        assert link.number is not None
        found = entered.db.get_pub(link.number)
        if found is None or found[0] not in (
            ("published",) if link.kind == "r" else ("published", "unknown")
        ):
            await show_menu(bot, chat, texts.LINK_UNAVAILABLE)
            return
    switched = False
    if link.kind != "p":
        current = ctx.sessions.selected(uid, ctx.mono())
        if current != group.id:
            others = await selection.survey(ctx, bot, uid, skip={group.id}, used=1)
            if others.verified or others.unavailable:  # B1: a button must confirm
                ctx.sessions.set_pending(uid, group.token, payload, ctx.mono())
                markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.BTN_LINK_CONFIRM, callback_data=f"sg:{group.token}"
                            )
                        ]
                    ]
                )
                live = {g.id for g in others.verified}  # only a group proven just now is named
                text = confirm_text(ctx, group, current if current in live else None)
                await say(bot, chat, text, with_home(markup))
                return
            if _busy(ctx, uid):  # a publish may have started while the others were probed
                await say(bot, chat, texts.ALREADY_PUBLISHING)
                return
            ctx.sessions.select(uid, group.id, ctx.mono())
            switched = current is not None
    await dispatch_link(ctx, bot, uid, chat, entered, link, switched)


def confirm_text(ctx: AppContext, target: Group, current_id: int | None) -> str:
    """D37-1: the link confirmation names the target and, when there is one, the current group."""
    label = selection.label(target, True)
    now = groups.get(ctx.db, current_id) if current_id is not None else None
    if now is None:
        return texts.LINK_OTHER_GROUP.format(label=label)
    return texts.LINK_SWITCH_GROUP.format(label=label, current=selection.label(now, True))


def build_router() -> Router:
    router = Router(name="main")
    router.message.filter(_private_message)
    router.callback_query.filter(_private_callback)

    async def menu_action(msg: Message, bot: Bot, ctx: AppContext) -> GroupContext | None:
        assert msg.from_user is not None
        gc = await gate(ctx, bot, msg.from_user.id, msg.chat.id)
        if gc is not None:
            await discard(ctx, bot, msg.from_user.id, msg.chat.id)
        return gc

    @router.message(F.text, CMD["start"])
    async def on_start(msg: Message, command: CommandObject, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        uid, chat = msg.from_user.id, msg.chat.id
        payload = (command.args or "").strip()
        link = access.parse_start(payload) if payload else None
        if link is not None:
            await open_link(ctx, bot, uid, chat, link)
            return
        gc = await gate(ctx, bot, uid, chat)
        if gc is None:
            return
        if not payload:
            await discard(ctx, bot, uid, chat)
            await show_menu(bot, chat)
            return
        await show_menu(bot, chat, texts.DEEPLINK_INVALID)

    @router.message(F.text, CMD["menu"])
    async def on_menu(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx) is not None:
            await show_menu(bot, msg.chat.id, texts.MENU_TEXT)

    @router.message(F.text, CMD["cancel"])
    async def on_cancel_cmd(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        uid, chat = msg.from_user.id, msg.chat.id
        draft = ctx.drafts.get(uid)
        if draft is not None and draft.state == drafts.SENDING:
            await say(bot, chat, texts.ALREADY_PUBLISHING)  # a send in progress is never cancelled
            return
        had_draft = draft is not None
        ctx.drafts.remove(uid)  # synchronous, before any await (R59)
        res = await selection.resolve(ctx, bot, uid)
        if isinstance(res, access.Refusal):
            if res.kind == "unavailable" and had_draft:
                await say(bot, chat, texts.CANCELLED)
            elif res.kind == "not_member":
                await say(bot, chat, texts.NOT_MEMBER, ReplyKeyboardRemove())
            else:
                await say(bot, chat, REFUSAL_TEXT[res.kind])
        elif had_draft:
            await show_menu(bot, chat, texts.CANCELLED)
        else:
            await say(bot, chat, texts.NOTHING_TO_CANCEL)

    @router.message(F.text, CMD["rules"])
    async def on_rules(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx) is not None:
            await say(bot, msg.chat.id, f"{texts.RULES_INTRO}\n\n{texts.RULES}")

    @router.message(F.text, CMD["privacy"])
    async def on_privacy(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx) is not None:
            await say(bot, msg.chat.id, texts.HELP_PRIVACY)

    @router.message(F.text, CMD["help"])
    @router.message(F.text == texts.BTN_HELP)
    async def on_help(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx) is not None:
            s = ctx.settings
            fill = {
                "rate": s.rate_limit,
                "daily": s.daily_limit,
                "text_limit": TEXT_LIMIT,
                "caption_limit": CAPTION_LIMIT,
                "reports": limits.REPORT_DAILY_LIMIT,
            }
            for part in texts.HELP_PARTS:
                await say(bot, msg.chat.id, part.format(**fill))

    @router.message(F.text, CMD["gossip"])
    @router.message(F.text == texts.BTN_TELL)
    async def on_tell(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        gc = await menu_action(msg, bot, ctx)
        if gc is not None:
            await start_draft(ctx, bot, msg.from_user.id, msg.chat.id, gc)

    @router.message(F.text, CMD["confess"])
    @router.message(F.text == texts.BTN_CONFESS)
    async def on_confess(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        gc = await menu_action(msg, bot, ctx)
        if gc is not None:
            await start_draft(ctx, bot, msg.from_user.id, msg.chat.id, gc, fmt="confession")

    @router.message(F.text, CMD["poll"])
    @router.message(F.text == texts.BTN_POLL)
    async def on_poll(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        gc = await menu_action(msg, bot, ctx)
        if gc is not None:
            await start_draft(ctx, bot, msg.from_user.id, msg.chat.id, gc, fmt="poll")

    @router.message(F.text, CMD["mygossips"])
    @router.message(F.text == texts.BTN_MY)
    async def on_my(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        gc = await menu_action(msg, bot, ctx)
        if gc is not None:
            await show_my(gc, bot, msg.chat.id, msg.from_user.id, 0)

    @router.message(F.text, CMD["groups"])
    @router.message(F.text == texts.BTN_GROUPS)
    async def on_groups(msg: Message, bot: Bot, ctx: AppContext) -> None:
        """R83: the verified groups, each one a ``sg:`` button; viewing discards nothing."""
        assert msg.from_user is not None
        uid, chat = msg.from_user.id, msg.chat.id
        found = await selection.survey(ctx, bot, uid)
        if not found.verified:
            if found.unavailable:
                await say(bot, chat, texts.MEMBERSHIP_UNAVAILABLE)
            else:
                await refuse(ctx, bot, chat, uid, access.Refusal("not_member"))
            return
        if _busy(ctx, uid):
            await say(bot, chat, texts.ALREADY_PUBLISHING)
            return
        await say_groups(ctx, bot, chat, uid, found.verified, texts.GROUPS_LIST)

    @router.message(F.text, CMD["stats"])
    @router.message(F.text == texts.BTN_STATS)
    async def on_stats(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        gc = await menu_action(msg, bot, ctx)
        if gc is not None:
            await show_stats(gc, bot, msg.chat.id, msg.from_user.id)

    async def moderation_contexts(
        ctx: AppContext, bot: Bot, uid: int
    ) -> tuple[list[GroupContext], set[str]]:
        """Groups where the user is an admin right now (live, at most MAX_PROBES calls)."""
        found: list[GroupContext] = []
        refused: set[str] = set()
        for used, group in enumerate(selection.candidates(ctx, uid)):
            if not selection.may_probe(ctx, uid, used):
                refused.add("unavailable")
                break
            entered = await access.enter(ctx, bot, uid, group, admin=True)
            if isinstance(entered, access.Refusal):
                refused.add(entered.kind)
            else:
                found.append(entered)
        return found, refused

    @router.message(F.text, Command("moderation"))
    async def on_moderation(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        uid, chat = msg.from_user.id, msg.chat.id
        found, refused = await moderation_contexts(ctx, bot, uid)
        if not found:
            for kind in ("unavailable", "inactive", "not_admin"):
                if kind in refused:
                    await say(bot, chat, REFUSAL_TEXT[kind])
                    return
            none = selection.no_groups(ctx)
            await say(bot, chat, REFUSAL_TEXT["inactive" if none else "not_admin"])
            return
        many = selection.multi(ctx, uid) or len(found) > 1
        shown = False
        for gc in found:
            items = reports.open_reports(gc)
            total = reports.open_count(gc)
            if not items:
                continue
            shown = True
            header = texts.MOD_LIST_HEADER
            if many:
                header = texts.MOD_GROUP_HEADER.format(label=selection.label(gc.group, True))
            await say(bot, chat, header)
            if total > len(items):
                await say(bot, chat, texts.MOD_MORE.format(shown=len(items), total=total))
            for pub_id, count, status, message_id in items:
                text, markup = reports.moderation_view(gc, pub_id, status, message_id)
                await say(bot, chat, f"{text}\n\n{texts.MOD_COUNT.format(count=count)}", markup)
        if not shown:
            head = selection.head_admin(ctx, found[0].group, uid) if many else ""
            await say(bot, chat, head + texts.MOD_EMPTY)

    @router.message()
    async def on_content(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        uid, chat = msg.from_user.id, msg.chat.id
        draft = ctx.drafts.get(uid)
        if draft is None:
            if await gate(ctx, bot, uid, chat) is not None:
                await say(bot, chat, texts.UNKNOWN_INPUT)
            return
        if draft.state == drafts.SENDING:
            await say(bot, chat, texts.ALREADY_PUBLISHING)
            return
        parsed = parse_poll(msg) if draft.format == "poll" else parse_message(msg)
        if isinstance(parsed, Reject):
            if msg.media_group_id and ctx.drafts.album_seen(uid, msg.media_group_id):
                return
            await say(bot, chat, parsed.reason)
            return
        assert isinstance(parsed, Content)
        ctx.drafts.set_content(draft, parsed, publish.pick_intro())
        await show_preview(ctx, bot, chat, draft)

    @router.callback_query(F.data.startswith("dr:"))
    async def on_draft_button(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        uid, chat = cb.from_user.id, cb.message.chat.id
        m = access.DRAFT_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        action, nonce = m.group(1), m.group(2)
        draft = ctx.drafts.get(uid)
        if draft is None:
            await safe_answer(cb, texts.DRAFT_EXPIRED_ALERT, True)
            return
        if draft.state == drafts.SENDING:
            await safe_answer(cb, texts.ALREADY_PUBLISHING_ALERT, True)
            return
        if draft.nonce != nonce or draft.state != drafts.PREVIEW:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        if action == "cx":
            ctx.drafts.remove(uid, draft)
            await safe_answer(cb)
            await show_menu(bot, chat, texts.CANCELLED)
        elif action == "tt":
            ctx.drafts.cycle_ttl(draft)
            await safe_answer(cb)
            await refresh_preview_keyboard(bot, cb, draft)
        elif action == "ed":
            ctx.drafts.to_ask(draft)
            await safe_answer(cb)
            await say(bot, chat, texts.EDIT_PROMPT)
        else:
            draft.state = drafts.SENDING  # claim: no await between the checks and this line
            try:
                await safe_answer(cb)
            except BaseException:  # cancelled while answering: never strand SENDING
                if draft.state == drafts.SENDING:
                    draft.state = drafts.PREVIEW
                raise
            # the group named in the preview, never the current selection (R84)
            group = groups.get(ctx.db, draft.group_id)
            if group is None:  # nothing to publish to: release the draft claim
                draft.state = drafts.PREVIEW
                await report_result(bot, chat, publish.Result("halted", kind=draft.kind))
                return
            result = await publish.confirm_publish(
                GroupContext.for_system(ctx, group), bot, draft, uid
            )
            await report_result(bot, chat, result, selection.head(ctx, group, uid))

    @router.callback_query(F.data.startswith("mn"))
    async def on_home(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        uid, chat = cb.from_user.id, cb.message.chat.id
        if access.HOME_CB_RE.fullmatch(cb.data or "") is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        if await cb_member(ctx, bot, cb) is None:
            if not _busy(ctx, uid):
                ctx.drafts.remove(uid)
            return
        if _busy(ctx, uid):
            await safe_answer(cb, texts.ALREADY_PUBLISHING_ALERT, True)
            return
        # no await between the busy check and the draft claim inside discard()
        await discard(ctx, bot, uid, chat)
        await safe_answer(cb)
        await show_menu(bot, chat, texts.MENU_TEXT)

    @router.callback_query(F.data.startswith("sg:"))
    async def on_switch(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        """R83/R84: select a group after a live proof; a draft of the old one is discarded
        with one notice, and switching is refused while a publish is in flight."""
        assert cb.message is not None
        uid, chat = cb.from_user.id, cb.message.chat.id
        m = access.GROUP_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        group = groups.by_token(ctx.db, m.group(1))
        if group is None:
            await selection.decoy(ctx, bot, uid)
            await safe_answer(cb, texts.NOT_MEMBER, True)
            return
        entered = await access.enter(ctx, bot, uid, group)
        if isinstance(entered, access.Refusal):
            if entered.kind == "not_member":
                selection.forget(ctx, group, uid)
            await safe_answer(cb, REFUSAL_TEXT[entered.kind], True)
            return
        current = ctx.sessions.selected(uid, ctx.mono())
        if current != group.id and _busy(ctx, uid):  # no await from here to the switch
            await safe_answer(cb, texts.ALREADY_PUBLISHING_ALERT, True)
            return
        pending = ctx.sessions.take_pending(uid, group.token, ctx.mono())
        selection.remember(ctx, group, uid)
        ctx.sessions.select(uid, group.id, ctx.mono())
        await safe_answer(cb)
        if current != group.id:
            await discard(ctx, bot, uid, chat)
        link = access.parse_start(pending) if pending else None
        if link is not None:
            await dispatch_link(ctx, bot, uid, chat, entered, access.split_link(link), True)
            return
        named = selection.label(group, selection.multi(ctx, uid))
        await show_menu(bot, chat, texts.GROUP_SELECTED.format(label=named))

    @router.callback_query(F.data.startswith("my:"))
    async def on_my_page(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.MY_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        gc = await cb_group(ctx, bot, cb, m.group(1))
        if gc is None:
            return
        await safe_answer(cb)
        head = selection.head(ctx, gc.group, cb.from_user.id)
        text, markup = mine.page_view(gc, cb.from_user.id, int(m.group(2)), head)
        await edit_or_say(bot, cb, text, markup)

    @router.callback_query(F.data.startswith(("dl:", "dy:", "dn:")))
    async def on_delete(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.DELETE_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        action, token, pub_id = access.split_cb(m)
        uid, chat = cb.from_user.id, cb.message.chat.id
        if action == "dn":
            await safe_answer(cb)
            await say(bot, chat, texts.DELETE_CANCELLED, with_home())
            return
        gc = await cb_group(ctx, bot, cb, token)
        if gc is None:
            return
        head = selection.head(ctx, gc.group, uid)
        if action == "dl":
            if mine.owned_published(gc, uid, pub_id) is None:
                await safe_answer(cb, texts.DELETE_NOT_FOUND_ALERT, True)
                return
            confirm = with_home(
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.BTN_DELETE_CONFIRM,
                                callback_data=f"dy:{gc.group.token}:{pub_id}",
                            ),
                            InlineKeyboardButton(
                                text=texts.BTN_DELETE_KEEP,
                                callback_data=f"dn:{gc.group.token}:{pub_id}",
                            ),
                        ]
                    ]
                )
            )
            await safe_answer(cb)
            await say(bot, chat, head + texts.DELETE_CONFIRM.format(number=pub_id), confirm)
            return
        outcome = await mine.execute_delete(gc, bot, uid, pub_id)
        if outcome == "gone":
            await safe_answer(cb, texts.DELETE_NOT_FOUND_ALERT, True)
            return
        await safe_answer(cb)
        reply = {
            "ok": texts.DELETE_SUCCESS,
            "failed": texts.DELETE_FAILED,
            "unclear": texts.DELETE_UNCLEAR,
        }[outcome]
        await say(bot, chat, head + reply.format(number=pub_id), with_home())

    @router.callback_query(F.data.startswith(("rp:", "rn:")))
    async def on_report(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.REPORT_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        action, token, pub_id = access.split_cb(m)
        chat = cb.message.chat.id
        if action == "rn":
            await safe_answer(cb)
            await say(bot, chat, texts.DELETE_CANCELLED, with_home())
            return
        gc = await cb_group(ctx, bot, cb, token)
        if gc is None:
            return
        head = selection.head(ctx, gc.group, cb.from_user.id)
        res = reports.add_report(gc, cb.from_user.id, pub_id)
        if res.status == "already":
            await safe_answer(cb, texts.REPORT_ALREADY_ALERT, True)
            return
        await safe_answer(cb)
        if res.status == "gone":
            await say(bot, chat, head + texts.REPORT_UNAVAILABLE, with_home())
        elif res.status == "limit":
            limit = limits.REPORT_DAILY_LIMIT
            await say(bot, chat, head + texts.REPORT_LIMIT.format(limit=limit), with_home())
        else:
            if res.was_first:
                await reports.notify_admins(gc, bot, res, pub_id)
            try:
                text = head + texts.REPORT_SUCCESS.format(number=pub_id)
                await say(bot, chat, text, with_home())
            except Exception:
                logs.event("dm_failed")

    @router.callback_query(F.data.startswith("mo:"))
    async def on_moderate(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.MOD_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        action, token, pub_id = access.split_cb(m)
        chat = cb.message.chat.id
        gc = await cb_group(ctx, bot, cb, token, admin=True)  # live admin rights in THAT group
        if gc is None:
            return
        head = selection.head_admin(ctx, gc.group, cb.from_user.id)
        if action == "d":  # the delete right is a second, live answer
            try:
                _, can_delete = await access.admin_rights(bot, gc.group.chat_id, cb.from_user.id)
            except access.MembershipUnavailable:
                await safe_answer(cb, texts.MEMBERSHIP_UNAVAILABLE, True)
                return
            if not can_delete:
                await safe_answer(cb, texts.MOD_NO_DELETE_RIGHT_ALERT, True)
                return
        open_row = reports.has_open(gc, pub_id)
        if open_row is None:
            await safe_answer(cb, texts.MOD_DONE, True)
            return
        if action == "x":
            if not reports.dismiss(gc, pub_id):
                await safe_answer(cb, texts.MOD_DONE, True)
                return
            await safe_answer(cb)
            await say(bot, chat, head + texts.MOD_DISMISSED.format(number=pub_id))
            return
        status, message_id = open_row
        if status != "published" or not message_id:
            await safe_answer(cb, texts.MOD_FAILED_ALERT, True)
            return
        if await publish.delete_post(gc, bot, message_id) != "ok":
            await safe_answer(cb, texts.MOD_FAILED_ALERT, True)
            return
        gc.db.mark_deleted(pub_id, ("published",))
        await safe_answer(cb)
        await say(bot, chat, head + texts.MOD_DELETED.format(number=pub_id))

    return router


async def sweep_loop(ctx: AppContext) -> None:
    """Periodically drop expired drafts and stale cooldowns so an idle bot holds no content."""
    while True:
        await asyncio.sleep(ctx.sweep_interval)
        ctx.drafts.sweep()
        for rt in list(ctx.runtimes.values()):
            rt.cooldowns.prune(ctx.mono(), ctx.settings.rate_limit)
        ctx.throttle.prune(ctx.mono())
        ctx.sessions.prune(ctx.mono())


async def ttl_tick(ctx: AppContext, bot: Bot) -> None:
    """Delete due disappearing posts (R67): at most TTL_BATCH per tick, oldest first over all
    active groups (global ordering), each with its group's own halted, flood and backoff state."""
    mono = ctx.mono()
    skip = tuple(g for g, rt in sorted(ctx.runtimes.items()) if rt.halted or mono < rt.flood_until)
    slack = sum(len(rt.ttl_backoff) for rt in ctx.runtimes.values())
    due = groups.due_global(ctx.db, ctx.now(), TTL_BATCH + slack, skip)
    live = {(g, n) for g, n, _, _ in due}
    for gid, rt in ctx.runtimes.items():
        if gid not in skip:  # a paused group keeps its backoff until it is looked at again
            rt.ttl_backoff = {n: b for n, b in rt.ttl_backoff.items() if (gid, n) in live}
    done = 0
    for gid, number, message_id, chat_id in due:
        if done >= TTL_BATCH:
            break
        group = groups.get(ctx.db, gid)
        if group is None:
            continue
        gc = GroupContext.for_system(ctx, group)
        rt = gc.rt
        if rt.halted or ctx.mono() < rt.flood_until or gc.moved() or group.chat_id != chat_id:
            continue  # a migration since the query: these rows belong to the old chat (D33)
        wait = rt.ttl_backoff.get(number)
        if wait is not None and mono < wait[0]:
            continue
        done += 1
        outcome = await publish.delete_post(gc, bot, message_id)
        if outcome == "ok":
            gc.db.mark_deleted(number, ("published",))  # status-guarded: a user may have won
            rt.ttl_backoff.pop(number, None)
        else:
            delay = min(TTL_BACKOFF_MAX, wait[1] * 2 if wait else TTL_BACKOFF_FIRST)
            rt.ttl_backoff[number] = (ctx.mono() + delay, delay)
            logs.event("ttl_delete_retry", status=outcome)
        if ctx.ttl_pace > 0:
            await asyncio.sleep(ctx.ttl_pace)


async def ttl_loop(ctx: AppContext, bot: Bot) -> None:
    """Every ttl_interval seconds; never dies on an exception, only on cancellation."""
    while True:
        try:
            await ttl_tick(ctx, bot)
        except Exception as exc:
            logs.event("ttl_tick_failed", exc=type(exc).__name__)
        await asyncio.sleep(ctx.ttl_interval)


async def throttle_middleware(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    """Drop private updates from a user over budget before any membership or API call."""
    source = event.message if isinstance(event, CallbackQuery) else event
    chat = getattr(source, "chat", None)
    user = getattr(event, "from_user", None)
    if chat is not None and chat.type == "private" and user is not None:
        ctx: AppContext = data["ctx"]
        if not ctx.throttle.allow(user.id, ctx.mono()):
            return None
    return await handler(event, data)


def build_dispatcher(ctx: AppContext) -> Dispatcher:
    dp = Dispatcher(ctx=ctx)
    dp.message.outer_middleware(throttle_middleware)
    dp.callback_query.outer_middleware(throttle_middleware)
    dp.include_router(build_router())
    dp.include_router(chats.build_router())

    @dp.startup()
    async def on_startup(bot: Bot | None = None) -> None:
        ctx.sweeper = asyncio.create_task(sweep_loop(ctx))
        if bot is not None:
            ctx.ttl_task = asyncio.create_task(ttl_loop(ctx, bot))
            ctx.reconcile_task = asyncio.create_task(chats.reconcile_loop(ctx, bot))
            jobs.prepare(ctx)
            ctx.jobs_task = asyncio.create_task(jobs.loop(ctx, bot))

    @dp.shutdown()
    async def on_shutdown() -> None:
        for name in ("sweeper", "ttl_task", "jobs_task", "reconcile_task"):
            task = getattr(ctx, name)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                setattr(ctx, name, None)

    @dp.errors()
    async def on_error(event: ErrorEvent, bot: Bot) -> bool:
        logs.event("handler_error", exc=type(event.exception).__name__)
        update = event.update
        chat_id = None
        if update.message is not None:
            chat_id = update.message.chat.id
        elif update.callback_query is not None and update.callback_query.message is not None:
            chat_id = update.callback_query.message.chat.id
        if chat_id is not None and chat_id > 0:
            try:
                await say(bot, chat_id, texts.UNEXPECTED_ERROR)
            except Exception:
                logs.event("dm_failed")
        return True

    return dp
