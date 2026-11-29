"""Routers: start/menu, draft flow, my list, reports, moderation, global error handler.

Private chats only (D15).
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

from bot import access, drafts, limits, logs, mine, publish, reports, texts
from bot.config import Settings
from bot.content import CAPTION_LIMIT, TEXT_LIMIT, Content, Reject, parse_message, render
from bot.db import Database
from bot.limits import Cooldowns, Throttle
from bot.ui import edit_or_say, menu_keyboard, safe_answer, say, with_home

SWEEP_SECONDS = 60.0
CMD = {name: Command(name) for name, _ in texts.COMMANDS}  # one source for filters (R55)


@dataclass
class AppContext:
    settings: Settings
    db: Database
    drafts: drafts.DraftStore
    bot_username: str = ""
    now: Callable[[], int] = lambda: int(time.time())
    mono: Callable[[], float] = time.monotonic
    cooldowns: Cooldowns = field(default_factory=Cooldowns)
    throttle: Throttle = field(default_factory=Throttle)
    halted: bool = False
    sweep_interval: float = SWEEP_SECONDS
    sweeper: asyncio.Task | None = None


def preview_keyboard(nonce: str) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(text=texts.BTN_PUBLISH, callback_data=f"dr:ok:{nonce}"),
        InlineKeyboardButton(text=texts.BTN_EDIT, callback_data=f"dr:ed:{nonce}"),
        InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data=f"dr:cx:{nonce}"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row])


def _private_message(msg: Message) -> bool:
    user = msg.from_user
    return msg.chat.type == "private" and user is not None and not user.is_bot


def _private_callback(cb: CallbackQuery) -> bool:
    msg = cb.message
    return msg is not None and msg.chat.type == "private" and not cb.from_user.is_bot


def _busy(ctx: AppContext, uid: int) -> bool:
    draft = ctx.drafts.get(uid)
    return draft is not None and draft.state == drafts.SENDING


async def gate(ctx: AppContext, bot: Bot, uid: int, chat_id: int) -> bool:
    """Membership (live) then busy check for every entry. Sends the refusal itself."""
    try:
        member = await access.membership(bot, ctx.settings.group_chat_id, uid)
    except access.MembershipUnavailable:
        await say(bot, chat_id, texts.MEMBERSHIP_UNAVAILABLE)
        return False
    if not member:
        if not _busy(ctx, uid):
            ctx.drafts.remove(uid)
        await say(bot, chat_id, texts.NOT_MEMBER, ReplyKeyboardRemove())
        return False
    if _busy(ctx, uid):
        await say(bot, chat_id, texts.ALREADY_PUBLISHING)
        return False
    return True


async def cb_member(ctx: AppContext, bot: Bot, cb: CallbackQuery) -> bool:
    """Live membership for a callback; answers with an alert when refused."""
    try:
        member = await access.membership(bot, ctx.settings.group_chat_id, cb.from_user.id)
    except access.MembershipUnavailable:
        await safe_answer(cb, texts.MEMBERSHIP_UNAVAILABLE, True)
        return False
    if not member:
        await safe_answer(cb, texts.NOT_MEMBER, True)
        return False
    return True


async def discard(ctx: AppContext, bot: Bot, uid: int, chat_id: int) -> None:
    if ctx.drafts.get(uid) is not None:
        ctx.drafts.remove(uid)
        await say(bot, chat_id, texts.DRAFT_DISCARDED)


async def start_draft(
    ctx: AppContext, bot: Bot, uid: int, chat_id: int, parent_id: int | None = None
) -> None:
    ctx.drafts.begin(uid, "reply" if parent_id else "gossip", parent_id)
    limits_txt = {"text_limit": TEXT_LIMIT, "caption_limit": CAPTION_LIMIT}
    if parent_id:
        prompt = texts.PROMPT_REPLY.format(parent=parent_id, **limits_txt)
    else:
        prompt = texts.PROMPT_GOSSIP.format(**limits_txt)
    await say(bot, chat_id, f"{prompt}\n\n{texts.IDENTIFY_WARNING}\n\n{texts.RULES}")


async def show_menu(bot: Bot, chat_id: int, text: str = texts.WELCOME) -> None:
    await say(bot, chat_id, text, menu_keyboard())


async def show_preview(ctx: AppContext, bot: Bot, chat_id: int, draft: drafts.Draft) -> None:
    assert draft.content is not None and draft.intro is not None
    text = render(draft.content, draft.intro, None, draft.parent_id)
    await publish.deliver(bot, chat_id, draft.content, text)
    header = texts.PREVIEW_REPLY_HEADER if draft.parent_id else texts.PREVIEW_HEADER
    parts = [header, texts.PLAIN_LINKS_WARNING, texts.IDENTIFY_WARNING, texts.RULES]
    await say(bot, chat_id, "\n\n".join(parts), preview_keyboard(draft.nonce))


async def show_my(ctx: AppContext, bot: Bot, chat_id: int, uid: int, page: int) -> None:
    text, markup = mine.page_view(ctx, uid, page)
    await say(bot, chat_id, text, markup)


async def show_stats(ctx: AppContext, bot: Bot, chat_id: int) -> None:
    s = ctx.settings
    today = limits.local_day(ctx.now(), s.tz)
    monday = date.fromisoformat(today)
    week = (monday - timedelta(days=monday.weekday())).isoformat()
    g_today, g_week, g_total, r_total = ctx.db.stats(s.group_chat_id, today, week)
    await say(
        bot,
        chat_id,
        texts.STATS.format(
            gossip_today=g_today, gossip_week=g_week, gossip_total=g_total, replies_total=r_total
        ),
    )


async def report_result(ctx: AppContext, bot: Bot, chat: int, r: publish.Result) -> None:
    """Private reply after a publish attempt; failures to deliver it are swallowed (R52)."""
    s = ctx.settings
    ok_text = texts.REPLY_SUCCESS if r.kind == "reply" else texts.PUBLISH_SUCCESS
    markup = None
    if r.status == "published":
        link = access.group_link(s.group_chat_id, r.message_id)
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
            "unknown": texts.PUBLISH_UNKNOWN,
        }[r.status]
    try:
        await say(bot, chat, text, markup)
    except Exception:
        logs.event("dm_failed")


def build_router() -> Router:
    router = Router(name="main")
    router.message.filter(_private_message)
    router.callback_query.filter(_private_callback)

    async def menu_action(msg: Message, bot: Bot, ctx: AppContext) -> bool:
        assert msg.from_user is not None
        if not await gate(ctx, bot, msg.from_user.id, msg.chat.id):
            return False
        await discard(ctx, bot, msg.from_user.id, msg.chat.id)
        return True

    @router.message(F.text, CMD["start"])
    async def on_start(msg: Message, command: CommandObject, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        uid, chat = msg.from_user.id, msg.chat.id
        if not await gate(ctx, bot, uid, chat):
            return
        payload = (command.args or "").strip()
        if not payload:
            await discard(ctx, bot, uid, chat)
            await show_menu(bot, chat)
            return
        link = access.parse_start(payload)
        if link is None:
            await show_menu(bot, chat, texts.DEEPLINK_INVALID)
            return
        if link == "g":
            await discard(ctx, bot, uid, chat)
            await start_draft(ctx, bot, uid, chat)
            return
        pub_id = int(link[2:])
        found = ctx.db.get_pub(pub_id, ctx.settings.group_chat_id)
        allowed = ("published",) if link[0] == "r" else ("published", "unknown")
        if found is None or found[0] not in allowed:
            await show_menu(bot, chat, texts.LINK_UNAVAILABLE)
            return
        await discard(ctx, bot, uid, chat)
        if link[0] == "r":
            await start_draft(ctx, bot, uid, chat, pub_id)
            return
        confirm = with_home(
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=texts.BTN_REPORT_CONFIRM, callback_data=f"rp:{pub_id}"
                        ),
                        InlineKeyboardButton(
                            text=texts.BTN_REPORT_BACK, callback_data=f"rn:{pub_id}"
                        ),
                    ]
                ]
            )
        )
        await say(bot, chat, texts.REPORT_CONFIRM.format(number=pub_id), confirm)

    @router.message(F.text, CMD["menu"])
    async def on_menu(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx):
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
        try:
            member = await access.membership(bot, ctx.settings.group_chat_id, uid)
        except access.MembershipUnavailable:
            await say(bot, chat, texts.CANCELLED if had_draft else texts.MEMBERSHIP_UNAVAILABLE)
            return
        if not member:
            await say(bot, chat, texts.NOT_MEMBER, ReplyKeyboardRemove())
        elif had_draft:
            await show_menu(bot, chat, texts.CANCELLED)
        else:
            await say(bot, chat, texts.NOTHING_TO_CANCEL)

    @router.message(F.text, CMD["rules"])
    async def on_rules(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx):
            await say(bot, msg.chat.id, f"{texts.RULES_INTRO}\n\n{texts.RULES}")

    @router.message(F.text, CMD["privacy"])
    async def on_privacy(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx):
            await say(bot, msg.chat.id, texts.HELP_PRIVACY)

    @router.message(F.text, CMD["help"])
    @router.message(F.text == texts.BTN_HELP)
    async def on_help(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx):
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
        if await menu_action(msg, bot, ctx):
            await start_draft(ctx, bot, msg.from_user.id, msg.chat.id)

    @router.message(F.text, CMD["mygossips"])
    @router.message(F.text == texts.BTN_MY)
    async def on_my(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        if await menu_action(msg, bot, ctx):
            await show_my(ctx, bot, msg.chat.id, msg.from_user.id, 0)

    @router.message(F.text, CMD["stats"])
    @router.message(F.text == texts.BTN_STATS)
    async def on_stats(msg: Message, bot: Bot, ctx: AppContext) -> None:
        if await menu_action(msg, bot, ctx):
            await show_stats(ctx, bot, msg.chat.id)

    @router.message(F.text, Command("moderation"))
    async def on_moderation(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        chat = msg.chat.id
        try:
            admin = await access.is_admin(bot, ctx.settings.group_chat_id, msg.from_user.id)
        except access.MembershipUnavailable:
            await say(bot, chat, texts.MEMBERSHIP_UNAVAILABLE)
            return
        if not admin:
            await say(bot, chat, texts.NOT_ADMIN)
            return
        items = reports.open_reports(ctx)
        total = reports.open_count(ctx)
        if not items:
            await say(bot, chat, texts.MOD_EMPTY)
            return
        await say(bot, chat, texts.MOD_LIST_HEADER)
        if total > len(items):
            await say(bot, chat, texts.MOD_MORE.format(shown=len(items), total=total))
        for pub_id, count, status, message_id in items:
            text, markup = reports.moderation_view(ctx, pub_id, status, message_id)
            await say(bot, chat, f"{text}\n\n{texts.MOD_COUNT.format(count=count)}", markup)

    @router.message()
    async def on_content(msg: Message, bot: Bot, ctx: AppContext) -> None:
        assert msg.from_user is not None
        uid, chat = msg.from_user.id, msg.chat.id
        draft = ctx.drafts.get(uid)
        if draft is None:
            if await gate(ctx, bot, uid, chat):
                await say(bot, chat, texts.UNKNOWN_INPUT)
            return
        if draft.state == drafts.SENDING:
            await say(bot, chat, texts.ALREADY_PUBLISHING)
            return
        parsed = parse_message(msg)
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
            result = await publish.confirm_publish(ctx, bot, draft, uid)
            await report_result(ctx, bot, chat, result)

    @router.callback_query(F.data.startswith("mn"))
    async def on_home(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        uid, chat = cb.from_user.id, cb.message.chat.id
        if access.HOME_CB_RE.fullmatch(cb.data or "") is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        if not await cb_member(ctx, bot, cb):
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

    @router.callback_query(F.data.startswith("my:"))
    async def on_my_page(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.MY_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        if not await cb_member(ctx, bot, cb):
            return
        await safe_answer(cb)
        text, markup = mine.page_view(ctx, cb.from_user.id, int(m.group(1)))
        await edit_or_say(bot, cb, text, markup)

    @router.callback_query(F.data.startswith(("dl:", "dy:", "dn:")))
    async def on_delete(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.DELETE_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        action, pub_id, uid = m.group(1), int(m.group(2)), cb.from_user.id
        chat = cb.message.chat.id
        if action == "dn":
            await safe_answer(cb)
            await say(bot, chat, texts.DELETE_CANCELLED, with_home())
            return
        if not await cb_member(ctx, bot, cb):
            return
        if action == "dl":
            if mine.owned_published(ctx, uid, pub_id) is None:
                await safe_answer(cb, texts.DELETE_NOT_FOUND_ALERT, True)
                return
            confirm = with_home(
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=texts.BTN_DELETE_CONFIRM, callback_data=f"dy:{pub_id}"
                            ),
                            InlineKeyboardButton(
                                text=texts.BTN_DELETE_KEEP, callback_data=f"dn:{pub_id}"
                            ),
                        ]
                    ]
                )
            )
            await safe_answer(cb)
            await say(bot, chat, texts.DELETE_CONFIRM.format(number=pub_id), confirm)
            return
        outcome = await mine.execute_delete(ctx, bot, uid, pub_id)
        if outcome == "gone":
            await safe_answer(cb, texts.DELETE_NOT_FOUND_ALERT, True)
            return
        await safe_answer(cb)
        reply = {
            "ok": texts.DELETE_SUCCESS,
            "failed": texts.DELETE_FAILED,
            "unclear": texts.DELETE_UNCLEAR,
        }[outcome]
        await say(bot, chat, reply.format(number=pub_id), with_home())

    @router.callback_query(F.data.startswith(("rp:", "rn:")))
    async def on_report(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.REPORT_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        pub_id, chat = int(m.group(2)), cb.message.chat.id
        if m.group(1) == "rn":
            await safe_answer(cb)
            await say(bot, chat, texts.DELETE_CANCELLED, with_home())
            return
        if not await cb_member(ctx, bot, cb):
            return
        res = reports.add_report(ctx, cb.from_user.id, pub_id)
        if res.status == "already":
            await safe_answer(cb, texts.REPORT_ALREADY_ALERT, True)
            return
        await safe_answer(cb)
        if res.status == "gone":
            await say(bot, chat, texts.REPORT_UNAVAILABLE, with_home())
        elif res.status == "limit":
            await say(
                bot, chat, texts.REPORT_LIMIT.format(limit=limits.REPORT_DAILY_LIMIT), with_home()
            )
        else:
            if res.was_first:
                await reports.notify_admins(ctx, bot, res, pub_id)
            try:
                await say(bot, chat, texts.REPORT_SUCCESS.format(number=pub_id), with_home())
            except Exception:
                logs.event("dm_failed")

    @router.callback_query(F.data.startswith("mo:"))
    async def on_moderate(cb: CallbackQuery, bot: Bot, ctx: AppContext) -> None:
        assert cb.message is not None
        m = access.MOD_CB_RE.fullmatch(cb.data or "")
        if m is None:
            await safe_answer(cb, texts.STALE_BUTTON_ALERT, True)
            return
        action, pub_id, chat = m.group(1), int(m.group(2)), cb.message.chat.id
        try:
            admin, can_delete = await access.admin_rights(
                bot, ctx.settings.group_chat_id, cb.from_user.id
            )
        except access.MembershipUnavailable:
            await safe_answer(cb, texts.MEMBERSHIP_UNAVAILABLE, True)
            return
        if not admin:
            await safe_answer(cb, texts.NOT_ADMIN, True)
            return
        if action == "d" and not can_delete:
            await safe_answer(cb, texts.MOD_NO_DELETE_RIGHT_ALERT, True)
            return
        open_row = reports.has_open(ctx, pub_id)
        if open_row is None:
            await safe_answer(cb, texts.MOD_DONE, True)
            return
        if action == "x":
            if not reports.dismiss(ctx, pub_id):
                await safe_answer(cb, texts.MOD_DONE, True)
                return
            await safe_answer(cb)
            await say(bot, chat, texts.MOD_DISMISSED.format(number=pub_id))
            return
        status, message_id = open_row
        if status != "published" or not message_id:
            await safe_answer(cb, texts.MOD_FAILED_ALERT, True)
            return
        if await publish.delete_post(ctx, bot, message_id) != "ok":
            await safe_answer(cb, texts.MOD_FAILED_ALERT, True)
            return
        ctx.db.mark_deleted(pub_id, ("published",))
        await safe_answer(cb)
        await say(bot, chat, texts.MOD_DELETED.format(number=pub_id))

    return router


async def sweep_loop(ctx: AppContext) -> None:
    """Periodically drop expired drafts and stale cooldowns so an idle bot holds no content."""
    while True:
        await asyncio.sleep(ctx.sweep_interval)
        ctx.drafts.sweep()
        ctx.cooldowns.prune(ctx.mono(), ctx.settings.rate_limit)
        ctx.throttle.prune(ctx.mono())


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

    @dp.startup()
    async def on_startup() -> None:
        ctx.sweeper = asyncio.create_task(sweep_loop(ctx))

    @dp.shutdown()
    async def on_shutdown() -> None:
        if ctx.sweeper is not None:
            ctx.sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ctx.sweeper
            ctx.sweeper = None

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
