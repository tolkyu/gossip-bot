# Пліткарка 💋 — Requirements

Status: T1 draft. Binding inputs: AGENTS.md, .harness/DECISIONS.md (D1-D15, cited as [Dn]).
Each requirement is verifiable with a mocked Telegram. "Kyiv day" = calendar day in TIMEZONE (default Europe/Kyiv).

## 1. Scope
In: private-chat bot for members of ONE configured group; anonymous gossip, anonymous replies, own-deletion, reports, admin moderation, aggregate stats.
Out (listed only, not to be built): anonymous confessions, polls, scheduled posts, weekly digest, question of the day, confession nights, disappearing gossip.

## 2. Configuration and startup
- R1 Env vars: BOT_TOKEN, GROUP_CHAT_ID, ANONYMITY_SECRET, DATABASE_PATH, RATE_LIMIT_SECONDS, DAILY_MESSAGE_LIMIT, TIMEZONE. Defaults only for the last three optional ones: 60, 10, Europe/Kyiv. Check: a missing/empty required var, non-integer or <=0 limit, unknown timezone, or ANONYMITY_SECRET shorter than 32 chars aborts startup with a non-zero exit and an error naming the variable (never its value).
- R2 GROUP_CHAT_ID must be a negative integer. Startup calls getChat/getChatMember for the bot itself; if the bot is not a group admin with delete-messages right, startup fails [D12].
- R3 Startup marks every `pending` row `unknown` [D5], uses long polling with allowed_updates = message, callback_query [D15].
- R4 .env and database are never committed; DB file is created if missing, with PRAGMA secure_delete=ON and WAL-safe single-process access.

## 3. Access and membership
- R5 Every private-chat entry (/start, menu button, deep link) calls getChatMember for the user [D9]. Allowed: creator, administrator, member, restricted with is_member=true. Otherwise the bot shows one refusal text and no menu.
- R6 Membership is rechecked, never cached, before publish, reply publish, delete, report and moderation action [D9].
- R7 If getChatMember errors (network, 5xx) the action is refused (fail closed) with "try later"; no state is consumed.
- R8 Updates from groups, channels and any chat other than private are ignored without reply [D15].

## 4. Main menu
- R9 After successful membership check /start shows exactly four reply buttons: «💋 Розповісти плітку», «📝 Мої плітки», «📊 Статистика», «ℹ️ Як це працює».
- R10 «ℹ️ Як це працює» shows: anonymity model (what the operator can and cannot see, D4 brute-force disclosure), the rules (R11), limits, that plain @mentions/URLs stay in text, and how to report.
- R11 Rules text forbids harassment, threats, and non-consensual private information (phones, addresses, documents, private photos); the user sees it before the first publication and in the preview step.

## 5. Gossip flow
- R12 «Розповісти плітку» starts a draft and asks for content. Accepted: text; one photo; one video; photo/video with caption. Everything else (album, document, voice, sticker, animation, poll, forward, etc.) gets a rejection message and the draft stays unchanged [D8].
- R13 Limits in UTF-16 units: text <=3500, caption <=800 [D8]. Over-limit input is rejected with the current length and the limit; empty/whitespace-only text is rejected.
- R14 Incoming entities are discarded; the post is sent with parse_mode=None and link previews disabled [D8]. A text containing `<b>`, `*`, `[x](url)` or a text_mention arrives in the group as literal plain text.
- R15 Preview shows the final post exactly as it will appear (including number placeholder) with buttons 🚀 Опублікувати, ✏️ Редагувати, ❌ Скасувати. Every callback carries draft nonce; validated strictly [AGENTS.md].
- R16 ✏️ Редагувати discards the content, keeps the draft slot, issues a new nonce and asks for new content; old preview buttons become stale (R37). ❌ Скасувати deletes the draft and returns to the menu.
- R17 Post format (plain text, in this order): `💋 Плітка №NNN` / random intro phrase from a fixed list in texts.py / user text / `Ви знаєте, що любите мене.` / `XOXO, Пліткарка 💋`. NNN is the public id zero-padded to 3 digits, wider when >999 [D3]. For media the same block is the caption; a media post without user text still carries the frame.
- R18 Publish sequence: claim draft (owner+nonce, synchronous) [D6] -> membership recheck -> one BEGIN IMMEDIATE transaction: check cooldown and daily quota, consume quota, insert `pending` row [D5] -> send to group -> mark `published` with message_id -> private confirmation with link. Group buttons per R22 attached to the message.
- R19 The public number is the AUTOINCREMENT row id shared by gossip and replies; numbers are never reused; gaps are allowed [D3].
- R20 Draft TTL 15 min, in memory only [D1]. After expiry or restart, pressing any draft button answers "draft expired" and offers the menu. No draft content, user ID or media file_id is written to disk or logs.
- R21 Definite failure (HTTP 429, 4xx): row `failed`, owner_hash NULL, quota refunded, draft kept, user may retry. Ambiguous failure (timeout, network, 5xx, decode error, cancellation): row `unknown`, quota kept, draft consumed, owner_hash NULL, NO automatic retry, user told the post may or may not have appeared and must check the group before re-sending [D5].

## 6. Group post buttons (deep links)
- R22 Every publication, including replies, has three URL buttons: 💬 Відповісти анонімно (`?start=r_<id>`), ✍️ Розповісти плітку (`?start=g`), 🚩 Поскаржитися (`?start=p_<id>`) [D10].
- R23 /start payload must match `^(r_\d{1,12}|g|p_\d{1,12})$`; r/p additionally need a DB row for the configured chat_id. Anything else shows the invalid-link message and the menu. Deep links still pass R5.
- R24 Deep link `g` opens the gossip flow; an existing draft is discarded as in R44.

## 7. Anonymous replies
- R25 Deep link `r_<id>` is valid only for `published` rows (not unknown/failed/deleted/pending). The user is asked for content (same types and limits as R12-R14); preview and confirmation follow R15-R16 with a note saying which gossip is being answered.
- R26 A reply is sent as a Telegram reply (reply_to_message_id = parent message_id) in the group with the short reply frame (reply number, parent number, text; no gossip frame), its own number from the shared sequence, and the R22 buttons. Replying to a reply is allowed (parent = that reply row).
- R27 Replies count toward the same cooldown and daily limit as gossip [D5]. Reply to a parent deleted between preview and publish: the group send fails or the row is `deleted`; the user is told the gossip no longer exists, quota refunded, nothing published (no orphan top-level post — allow_sending_without_reply=false).

## 8. Limits
- R28 Cooldown RATE_LIMIT_SECONDS (60) between two successful or unknown submissions of the same user; refusal shows seconds remaining. Daily limit DAILY_MESSAGE_LIMIT (10) of gossip+replies per Kyiv day, quota keyed by HMAC "quota:" [D4].
- R29 Limit check and consumption are atomic [D5]; two concurrent publishes at quota 9/10 yield exactly one success. Deleting a publication does not restore quota [D7]. Failed (definite) refunds; unknown does not.
- R30 Quota rows are purged once their day has passed AND the cooldown has elapsed (midnight must not bypass the cooldown); the day boundary uses TIMEZONE, including DST changes.

## 9. My gossip and deletion
- R31 «📝 Мої плітки» lists the user's `published` gossip and replies (match by owner HMAC, D4) newest first, paged at 10: number, date, kind, t.me/c link, 🗑 delete button. No text is shown [D2]. Empty list shows an empty-state message.
- R32 Delete: confirmation step -> membership recheck -> ownership recheck (HMAC equals row owner_hash) -> deleteMessage. Success sets status `deleted` and owner_hash NULL [D7]. "Message to delete not found" counts as success. "Can't be deleted" or ambiguous result keeps the row and tells the user [D12].
- R33 Deleting a gossip does not delete its replies; they remain in the group as replies to a missing message and can still be reported/deleted by their owners.
- R34 A user who lost ownership data (failed/deleted rows, changed secret) simply sees no entry; there is no recovery path.

## 10. Reports and moderation
- R35 🚩 deep link `p_<id>` -> membership check -> row must be published or unknown -> confirmation (reporter hash HMAC "report:{chat}:{pub}:{uid}", D4). One report per user per publication; second attempt says "already reported". Max 10 reports per user per Kyiv day [D11]. Users may report their own post (no special case, identity is unknown to admins).
- R36 First open report for a publication notifies every current human group administrator (live getChatAdministrators, bots skipped) by DM with number, link (omitted for unknown), and buttons Видалити / Відхилити. Further reports on the same publication increase a count but do not re-notify. Notification never contains author or reporter data. A DM that fails (admin never started the bot) is skipped silently, others continue.
- R37 Admin actions (and /moderation listing of open reports with counts) require an admin recheck at action time (R6). Delete: deleteMessage, status `deleted`, reports closed. Dismiss: reports closed, the same reporters cannot re-report that publication [D11]. A non-admin pressing admin buttons is refused.
- R38 Moderation never reads, displays or depends on owner_hash or any identity [AGENTS.md].

## 11. Statistics
- R39 «📊 Статистика» shows four numbers computed from status=published only [D13]: total gossip (excludes replies), gossip today (Kyiv), gossip this week (Monday 00:00 Kyiv), total replies. No per-user data. Check: seed rows across the Sunday/Monday and midnight boundaries, deleted/unknown/failed excluded.

## 12. Privacy and logging
- R40 Never forwardMessage; media resent by file_id with send_photo/send_video [D8]. The DB stores only: id, chat_id, kind, parent_id, message_id, owner_hash, status, created_at (plus quota, report, moderation tables with hashes only) [D2]. No content, file_id, raw user ID, name or username on disk.
- R41 Logs hold lifecycle events and exception type names only; no messages, tracebacks, update bodies, per-user events or publication numbers; aiogram and aiohttp loggers are configured the same [D14]. Check: run a failing publish with a unique marker string in text and grep captured logs.
- R42 All user-facing text is Ukrainian and lives only in bot/texts.py. Warning shown at preview: plain @mentions and URLs remain visible in the post [D8].

## 13. User flows (summary)
F1 Publish: menu -> content -> preview -> 🚀 -> recheck -> group post -> DM "Опубліковано, №NNN, link".
F2 Reply: group button -> bot deep link -> content -> preview -> 🚀 -> reply in thread -> DM confirmation.
F3 Report: group 🚩 -> confirm -> DM to admins -> admin deletes/dismisses -> reporter is not notified of outcome.
F4 Delete own: Мої плітки -> 🗑 -> confirm -> deleted.

## 14. Edge cases
- R43 Stale buttons: a callback with unknown/old nonce, consumed draft, expired draft, deleted/failed target, or malformed data answers with an alert ("кнопка застаріла") and changes no state; a callback from a user other than the draft owner is rejected [D6]. Callback data is validated by regex before any lookup.
- R44 Menu button pressed while drafting: the draft is cancelled (content dropped, nonce invalidated), the pressed menu action runs, and the user is told the draft was discarded. /start does the same. Old preview buttons are then stale (R43).
- R45 Albums: the first media_group item triggers one rejection ("надішліть одне фото або відео"); the remaining items of the same media_group_id are dropped silently (no message per item).
- R46 Restart: drafts vanish [D1]; pending->unknown [D5]; published rows remain and are fully usable (delete, report, reply). A restart between claim and send yields `unknown`, never a duplicate send.
- R47 Membership lost mid-flow: user leaves/kicked after preview -> recheck at 🚀 refuses, draft is dropped, no quota consumed, no menu shown. Admin loses admin status before moderating -> refused. Lost members keep no access to "Мої плітки" or delete (R6); their old group posts remain until a current admin removes them.
- R48 Ambiguous send: see R21; row `unknown` shows in Мої плітки? No (no link, status not published) — it is reportable only [D11], not replyable (R25), not counted in stats (R39).
- R49 Deleted parent: deep link r_<id> on a deleted/unknown/failed row answers "плітка недоступна". Reply publish to a message deleted manually by an admin in the group (row still `published`): Telegram error "message to reply not found" is a definite failure (R27), the row is marked `deleted` as a side effect.
- R50 Concurrency: double-tap 🚀 or two taps racing publish exactly once (R18, D6); two users publishing at once get distinct ids; the cooldown cannot be bypassed with parallel requests (R29). Report double-tap is idempotent.
- R51 Supergroup migration: a send failing with migrate_to_chat_id is a definite failure (quota refunded, draft back in preview, nothing is retried automatically). Since release 2.0 the group row moves to the new id at once (R80) and the user may publish again; posts sent before the migration can no longer be managed through the bot (D33).
- R52 User blocked the bot or never started it: confirmation DM failure after a successful group publish does not change status or retry the group send.
- R53 Telegram 429 on group send: definite failure per R21 (not retried automatically; user can retry after the shown delay).
- R54 Photo/video file_id from a user who then loses membership before 🚀: handled by R47; the file_id is never reused across users.

## 15. Commands and navigation (owner change request, 2026-11-29)
- R55 Startup registers exactly these nine commands, in order, with setMyCommands, scope all_private_chats: start «Запустити Пліткарку», menu «Головне меню», gossip «Розповісти плітку», mygossips «Мої плітки», stats «Статистика», rules «Правила користування», privacy «Анонімність та конфіденційність», help «Допомога», cancel «Скасувати поточну дію». Default-scope and all_group_chats commands are deleted, so nothing is listed in groups. A failure of these calls is logged (type only) and does not stop the bot.
- R56 /menu behaves as /start without payload but with a short menu text; /gossip, /mygossips, /stats, /help share one handler each with the matching menu button. No duplicate handlers; one action sends no redundant message.
- R57 /rules and /privacy show the rules and the honest privacy limits separately; «ℹ️ Як це працює» and /help keep their full content.
- R58 Commands follow R5 (live membership, fail closed) and R44 (draft discarded with one notice; refused while SENDING).
- R59 /cancel clears the local draft even when membership is lost or cannot be checked; it never cancels a send in progress and sends a single answer. The menu is shown only to confirmed members.
- R60 Main navigation is a persistent reply keyboard (is_persistent). Contextual screens (my list, delete confirm and result, report confirm and result, moderation item) use inline keyboards with «🏠 Головне меню», which rechecks membership and discards nothing except an ASK/PREVIEW draft (R44). Existing buttons stay unchanged; the preview keyboard keeps exactly its three buttons, where ❌ returns to the menu.
- R61 Deleting always requires confirmation (dl -> dy); «Мої плітки» is paged by 10.
- R62 /moderation still works for admins but is not listed, as it is not among the nine.

## 16. Release 1.1 (owner request after MVP acceptance)
Two earlier rules are amended: R55 lists twelve commands (confess «Зізнатися», poll «Анонімне опитування» after gossip; groups «Мої групи» after mygossips, R83), and R60 allows one extra preview button row (R66). "Out" in section 1 no longer covers confessions, polls and disappearing posts.
- R63 Formats: publications have `format` gossip | confession | poll; `kind` is unchanged. Replies always have format gossip. All limits, quota, cooldown, ownership, deletion, reports, moderation, replies, deep links and recovery apply to every format identically.
- R64 Confession: «🕯 Зізнатися» / /confess. Same content, limits and flow as gossip; frame `🕯 Сповідь №NNN`, body, short closing; no gossip intro.
- R65 Poll: «🗳 Опитування» / /poll. One text message: first non-empty line is the question, the following 2-10 non-empty lines are options. UTF-16 limits: question 200 (Telegram 300 including the prefix `🗳 Опитування №NNN`), option 100; duplicate (casefold) options are rejected with an explanation. Sent with sendPoll: is_anonymous=True, type regular, no parse modes or entities, one answer. Media, native or forwarded polls are rejected. The preview is the text of the question and options, never a live poll. The bot never receives or stores votes (allowed_updates unchanged).
- R66 Disappearing: the preview of every publication, including replies, has an extra row with one button cycling «⏳ Не зникає» -> «⏳ 1 год» -> «⏳ 6 год» -> «⏳ 24 год» (default never). It changes the draft synchronously, rotates the nonce and edits the keyboard in place. The published text shows `⏳ Має зникнути через ≈…` (best effort), except in polls, where it stays inside the question limit.
- R67 Only `delete_at` (epoch, rounded up to 10 minutes) is stored, NULL otherwise and after deletion. A worker every 60 s deletes due `published` rows with at most 20 per tick: ok or not found -> `deleted`, owner_hash NULL, reports removed, WAL truncated (D18). failed/unclear -> retried with in-memory backoff (max 1 h); deletion is idempotent, so retrying is safe. Works after restart; due posts are deleted soon after startup. Stops when halted (R51). An `unknown` post cannot disappear: the ambiguous-outcome text says so. Deletion does not remove replies, screenshots or notifications: the copy says so honestly.
- R68 Schema migrates 1 -> 2 in one transaction at startup with all rows preserved (existing rows: format gossip, delete_at NULL); failure leaves version 1 intact and exits 1. Other versions are refused.
- R69 Statistics keep the four numbers (gossip counts every format except replies) and add totals for confessions and polls. «Мої плітки» shows the format and, when set, that the post disappears.

## 17. Release 1.2 (owner answers, 2026-11-29): posts by the bot itself
Scheduled publications are rejected by the owner and stay out of scope. All times are in TIMEZONE, DST-safe.
- R70 Weekly digest: Sunday 20:00. Counts for the current week (gossip, confessions, polls, replies) and up to 10 newest links to still published, non-disappearing posts. No text, no author data, no per-user figures. Nothing is sent in a week without publications.
- R71 Question: every second day at 12:00 (days with an even date ordinal), cycling through bot/questions.py in order without early repeats, with the reply button «✍️ Розповісти плітку» only.
- R72 Confession night: Friday 21:00 opening and Saturday 00:00 closing announcements; the opening carries a deep link button that starts a confession (`?start=c`). Confessions work at any time; the night changes nothing else. The closing is sent only if the opening was.
- R73 At most once: the run is recorded in the database BEFORE sending and an ambiguous or failed send is never retried. A run missed because the bot was offline is made up only within 60 minutes (opening: until 23:00; closing: within 60 minutes), otherwise skipped. A first start never sends a run whose time passed before that start.
- R74 Bot posts are not publications: no number, quota, owner or statistics. Halted (R51) stops them. Plain text, link previews disabled.
- R75 Env toggles DIGEST_ENABLED, QUESTION_ENABLED, CONFESSION_NIGHT_ENABLED: 1 or 0, default 1, validated at startup; added to .env.example and README.
- R76 Schema 3: table for the last run per job (job name, period key) only; migrates from 1 and 2 like R68.

## 18. Release 2.0 (owner request, 2026-11-30): multiple independent groups
Replaces every "ONE configured group" / GROUP_CHAT_ID rule above: "the group" now means the publication's or the user's selected group. Everything else stays in force, per group.
- R77 Registration: my_chat_member updates (added to allowed_updates) register a group automatically; only the group id, title, status, registration date and what this section needs are stored. Who added the bot is never read, stored or logged. One row per group; repeated or concurrent updates never duplicate it. Channels and private chats are ignored.
- R78 Status: active only while the bot is administrator with can_delete_messages (and not restricted from posting); otherwise pending (present, rights missing) or inactive (removed). Changes apply without restart. At startup known groups are reconciled with getChatMember; a network failure changes nothing.
- R79 A welcome post with a deep link `?start=j_<token>` is sent once after activation, claimed in the database before sending and never retried; again only after a real removal and at most once per 24 h. The migrated legacy group never gets one automatically.
- R80 Supergroup migration (migrate_to/from_chat_id service message or TelegramMigrateToChat) moves the same group row to the new id; ownership, numbering, reports and history stay. A row already created for the new id is merged if it has no data. Old message ids are never reused in the new chat: a publication may be replied to or deleted only when its own chat_id equals the group's current chat_id (otherwise another person's message could be hit). Only such service messages are handled in groups; all other group content is ignored unread.
- R81 The per-group token is random (>= 64 bits), not derived from the id. Deep links: `j_<token>`, `g_<token>`, `c_<token>`, `r_<token>_<number>`, `p_<token>_<number>` (<= 64 chars, strict regexes). Links in already published posts (`g`, `c`, `r_<n>`, `p_<n>`) keep working for the migrated legacy group only. A token is a pointer, never an authorization: membership is always checked, and unknown token, foreign group and missing publication are indistinguishable to a non-member.
- R82 Connections: opening a group's link as a verified member stores HMAC("member:{scope}:{uid}") for that group; nothing else links users to groups. Candidate groups are the active groups with a matching record, plus the legacy group for users without any; each candidate is verified live with getChatMember. A lost membership removes the record. Never enumerate other groups and never reveal that they exist.
- R83 «👥 Мої групи» / /groups lists the candidates and switches between them. Exactly one verified group -> selected automatically without extra messages; several and none selected -> the user is asked; none -> explains how to connect. The selection lives in memory only. A deep link selects its group.
- R84 A draft is bound to its group when it starts; switching discards an ASK/PREVIEW draft with one notice and is refused while SENDING. The preview and prompt show the target group title. Publishing uses only the draft's group, rechecking membership and group status. Titles are untrusted text: plain, single line, control and bidi characters removed, max 64 chars.
- R85 Isolation: publications, numbering, replies, parent links, statistics, reports, moderation, quota, cooldown, report limit, ownership, halted state, bot posts (section 17) and admin rights are independent per group. Every query on tenant data filters by group_id, and database constraints forbid a reply or report from crossing groups. /moderation and its buttons apply to the group named in them, authorized by live admin rights in that group.
- R86 Numbering: unique (group_id, number), starting at 1 and never reused; the internal global row id never appears in texts, links or callback data.
- R87 HMACs use a per-group random scope in place of the chat id, so records of one person cannot be correlated across groups. The legacy group's scope is its old chat id, so existing ownership, quotas and reports remain valid.
- R88 Migration from schema 1, 2 and 3 in one transaction without data loss: every distinct chat_id in publications becomes a group; GROUP_CHAT_ID, if set, adds or marks the legacy group; number = old id; the next number continues after the maximum. GROUP_CHAT_ID becomes optional and is ignored after migration. Before migrating, a consistent backup copy `<db>.bak-v<old>` (0600) is written next to the file; startup aborts if it cannot be. A failure leaves the old version intact.
- R89 Startup succeeds with zero groups. The missing-rights check no longer stops the bot; the group becomes pending.
- R90 Limits against abuse of open registration: at most 100 active groups (constant), group updates throttled per chat, no unbounded fan-out: getChatMember calls per user action are capped at 10 candidate groups.
- R91 Removal keeps the group's data so that it can be reactivated; while inactive nothing is sent or accepted and bot posts stop. README states this and how to prevent others from adding the bot (BotFather /setjoingroups).
- R92 Runs without Docker and root as one Python process with requirements.txt, a writable folder and environment variables or .env, no open ports, within 256 MB RAM and 30% of one CPU (Kerit Cloud free tier as advertised).

## 19. Resolved points
- «Мої плітки» lists gossip and replies. Intro phrases: exactly the 8 specified by the owner. Secret change orphans ownership (README). Admins find link-less `unknown` posts manually.
