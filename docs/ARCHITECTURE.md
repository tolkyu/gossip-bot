# Пліткарка 💋 — Architecture

Status: T3. Inputs: AGENTS.md, docs/REQUIREMENTS.md (R1-R54), .harness/DECISIONS.md (D1-D15). aiogram 3.34.0, Python 3.12, stdlib `sqlite3`.
Single process, one asyncio loop, long polling. SQLite calls are **synchronous inside the event loop**: every statement touches a handful of rows, so blocking is microseconds and it makes each transaction atomic w.r.t. other handlers (no `await` inside a transaction, ever).

## 1. Modules (`bot/`, run by `python -m bot`; user text only in `texts.py`, whose names are not referenced here)
| Module | Responsibility |
|---|---|
| `__main__.py` | `main()`: config, logging, DB, bot, startup checks (§9), `dp.start_polling(...)`, shutdown (§8), exit codes |
| `config.py` | `Settings` (frozen dataclass), `load_settings(env) -> Settings`; raises `ConfigError(var_name)` (no values) |
| `logs.py` | `setup_logging()`, `event(name, **fields)` with a field whitelist, `ScrubFilter` (§10) |
| `db.py` | `Database` (connection, pragmas, schema/version, `tx()`), row queries for publications and stats, startup recovery |
| `limits.py` | HMAC keys (`owner_key/quota_key/report_key/report_quota_key`), Kyiv day/week math, `reserve`, `refund`, `purge` |
| `drafts.py` | in-memory `Draft`, `DraftStore`, state machine (§5), album dedup |
| `content.py` | `Content` dataclass, `parse_message(msg) -> Content \| Reject`, UTF-16 lengths, `render(...)` post frame |
| `access.py` | `membership(bot, chat, uid)`, `is_admin`, `parse_start(payload)`, callback regexes, private-chat filter |
| `publish.py` | `confirm_publish`, `classify_send_error`, `delete_own`, `send_post` (the only code that sends to the group) |
| `reports.py` | `submit_report`, `notify_admins`, `moderate`, `/moderation` listing |
| `handlers.py` | `AppContext`, routers: start/menu, draft flow, my list, stats, report/moderation callbacks, global error handler |

No other dependencies (`python-dotenv`, `tzdata`, aiogram only). `AppContext(settings, db, drafts, bot_username, now: Callable[[], int], halted: bool)` is injected through `dp.workflow_data`.

## 2. SQLite (user_version = 1; STRICT tables need SQLite >= 3.37, bundled with Python 3.12)
Pragmas at open, in order: `locking_mode=EXCLUSIVE`, `journal_mode=WAL`, `synchronous=FULL` (the `pending` row must be durable before the send), `secure_delete=ON`, `foreign_keys=ON`, `busy_timeout=2000`; connection `isolation_level=None` (explicit `BEGIN IMMEDIATE`). EXCLUSIVE + a write at startup (§9) is a cheap guard: a second instance gets `database is locked` and exits (verified with two connections). Use a Docker named volume (WAL needs a local FS).
```sql
CREATE TABLE publications (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id     INTEGER NOT NULL CHECK (chat_id < 0),
  kind        TEXT    NOT NULL CHECK (kind IN ('gossip', 'reply')),
  parent_id   INTEGER REFERENCES publications (id),
  message_id  INTEGER CHECK (message_id > 0),
  owner_hash  TEXT    CHECK (owner_hash IS NULL OR length(owner_hash) = 64),
  status      TEXT    NOT NULL
              CHECK (status IN ('pending', 'published', 'failed', 'unknown', 'deleted')),
  created_at  INTEGER NOT NULL CHECK (created_at > 0),            -- epoch seconds UTC
  CHECK ((kind = 'gossip') = (parent_id IS NULL)),
  CHECK ((status IN ('pending', 'published')) = (owner_hash IS NOT NULL)),   -- D7 + R21
  CHECK (status <> 'published' OR message_id IS NOT NULL),
  CHECK (status NOT IN ('pending', 'failed', 'unknown') OR message_id IS NULL)
) STRICT;
CREATE UNIQUE INDEX publications_msg ON publications (chat_id, message_id) WHERE message_id IS NOT NULL;
CREATE INDEX publications_owner ON publications (owner_hash, id) WHERE owner_hash IS NOT NULL;
CREATE INDEX publications_stats ON publications (kind, created_at) WHERE status = 'published';
CREATE INDEX publications_pending ON publications (id) WHERE status = 'pending';
CREATE TABLE quota (   -- cooldown + daily count; reports use a separate key domain with last_at = 0
  key TEXT PRIMARY KEY CHECK (length(key) = 64),
  day TEXT NOT NULL CHECK (day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),   -- Kyiv date
  count INTEGER NOT NULL CHECK (count >= 0),
  last_at INTEGER NOT NULL CHECK (last_at >= 0)
) STRICT, WITHOUT ROWID;
CREATE INDEX quota_day ON quota (day);
CREATE TABLE reports (
  pub_id INTEGER NOT NULL REFERENCES publications (id),
  reporter_hash TEXT NOT NULL CHECK (length(reporter_hash) = 64),
  status TEXT NOT NULL CHECK (status IN ('open', 'dismissed')),
  PRIMARY KEY (pub_id, reporter_hash)         -- one report per user per publication (R35)
) STRICT, WITHOUT ROWID;
CREATE INDEX reports_open ON reports (pub_id) WHERE status = 'open';
```
Validated in an in-memory sqlite3 3.49: every violating insert (bad status/kind/chat, owner NULL on published, owner set on failed/unknown/deleted, message_id on pending, duplicate message_id, reply without parent, orphan FK, duplicate report, bad quota key/day) is rejected. Deleted/failed/unknown rows are never physically removed (AUTOINCREMENT numbers are never reused, D3). Report rows of a publication that becomes `deleted` are physically deleted; `dismissed` rows stay (they block re-reporting, D11). No timestamps in `reports` (nothing to correlate).
**Key domains (D4 + one addition, flagged):** `owner:{chat}:{uid}`, `quota:{chat}:{uid}`, `report:{chat}:{pub}:{uid}`, and new `rquota:{chat}:{uid}` for the 10-reports/day limit (`report:` hashes include `pub`, so they cannot be counted per user). Keys are `hmac.new(secret, msg, sha256).hexdigest()`.
Schema version: fresh file (`user_version=0`, no tables) -> create + `PRAGMA user_version=1`; `user_version` other than 1 -> refuse to start. No migration framework.

## 3. Transactions (`Database.tx()` = `BEGIN IMMEDIATE` ... `COMMIT`/`ROLLBACK`, sync, no awaits)
- **reserve(key, now, day, rate, limit, chat, kind, parent, owner)** one tx: (parent for replies must be `published`, else `ParentGone`); read quota row; refuse `Cooldown(remaining)` if `now - last_at < rate` (negative clamps to 0, i.e. clock step back cannot lock a user beyond `rate`); refuse `DailyLimit` if row.day == day and count >= limit; upsert `(day, count+1 if same day else 1, last_at=now)`; insert `pending` row; opportunistic `purge`. Returns `Reservation(pub_id, token)`, `token = (day, now, prev_row | None)` kept **in memory only**.
- **finalize_published(pub_id, message_id)**: `UPDATE ... SET status='published', message_id=? WHERE id=? AND status='pending'`.
- **finalize_unknown(pub_id)**: `status='unknown', owner_hash=NULL WHERE status='pending'`; quota untouched.
- **finalize_failed(pub_id, token)** one tx: `status='failed', owner_hash=NULL WHERE status='pending'`, then exact refund: row = quota; if row.day == token.day **and** row.last_at == token.now -> restore `prev` verbatim (UPDATE to prev, or DELETE if prev was None); elif row.day == token.day and count > 0 -> `count-1`, leave last_at; else nothing. Result: count is exactly what it was before the attempt, a pre-existing cooldown (`prev.last_at`) is back, the failed attempt leaves no cooldown, and a newer submission's cooldown is never cleared. (Simulated: fresh key -> row removed; 2nd of day -> (1, old last_at); across midnight -> yesterday's row restored; cooldown from a prior submission still enforced after refund.) Normally unreachable race: the SENDING lock (§5) allows one in-flight send per user; the compare is defense in depth.
- **purge(today, now, rate)**: `DELETE FROM quota WHERE day < today AND last_at + rate <= now` (R30: midnight never bypasses the cooldown; `rquota` rows have last_at 0 and go after the day passes). Run at startup and inside `reserve`.
- **delete_own(pub_id, owner)**: `UPDATE ... SET status='deleted', owner_hash=NULL WHERE id=? AND owner_hash=? AND status='published'` + `DELETE FROM reports WHERE pub_id=?`; rowcount 0 -> already gone/not yours.
- **mark_deleted_by_mod(pub_id)**: same UPDATE with `WHERE id=? AND status IN ('published','unknown')`; **mark_parent_gone** same guard.
- **add_report(pub_id, rhash, rqkey, day, limit)** one tx: pub status IN (published, unknown) else `Gone`; `INSERT OR IGNORE` precheck via `SELECT` -> `Already`; rquota count < limit else `ReportLimit`; `was_first = no open report for pub`; insert; bump rquota. Quota is consumed only when the report row is inserted.
- **dismiss(pub_id)**: `UPDATE reports SET status='dismissed' WHERE pub_id=? AND status='open'`; rowcount 0 -> `AlreadyHandled`.
- **stats(now)**: four `COUNT(*)` with `status='published'` over `created_at` ranges (`day_start`, `week_start` Monday 00:00 local, computed with `zoneinfo`, DST-safe because boundaries are converted to epoch).
- **recover()** at startup: `UPDATE publications SET status='unknown', owner_hash=NULL WHERE status='pending'` (R3, R46). It is also the first write, which takes the exclusive lock.

## 4. Status transitions (allowed only through the functions above; every UPDATE is guarded by `WHERE status=...`)
| From | To | Trigger | Owner_hash | Quota |
|---|---|---|---|---|
| (insert) | pending | `reserve` | set | consumed |
| pending | published | send OK | kept | kept |
| pending | failed | definite send error | NULL | exact refund |
| pending | unknown | ambiguous error, cancellation, restart | NULL | kept |
| published | deleted | owner delete, admin delete, send found parent missing | NULL | not restored |
| unknown | deleted | admin delete | already NULL | n/a |
Any other transition is a bug: failed/deleted are terminal; unknown can only go to deleted. `unknown` has no `message_id`, so the bot cannot delete it itself: its moderation DM carries only Відхилити (flag, deviation from R36 wording "Видалити/Відхилити"; admins remove the post by hand; row stays `unknown`).

## 5. Draft state machine (drafts.py; one `Draft` per user id in a dict, TTL 15 min monotonic, checked lazily on every access; nothing persisted)
`Draft(uid, kind, parent_id, state, nonce, content, expires)`; `nonce = secrets.token_hex(4)`; callback data `dr:(ok|ed|cx):<nonce>` (<64 bytes).
States: **ASK** (awaiting content) -> **PREVIEW** (content set) -> **SENDING** (claimed). Transitions:
- begin (menu/deep link `g`/`r_<id>`): any non-SENDING draft is discarded, new Draft in ASK, new nonce.
- content message: ASK or PREVIEW -> PREVIEW, new nonce, new preview (older preview buttons stale). Invalid content leaves the draft unchanged.
- `ed` (valid nonce, PREVIEW): -> ASK, new nonce, content dropped. `cx` (PREVIEW): draft removed.
- `ok` (valid nonce, PREVIEW): **claim = synchronous**: `state = SENDING`, no `await` between the check and the assignment (D6). Then: membership (await) -> `reserve` (sync) -> send (await) -> finalize (sync) -> confirmation DM (await).
  - not a member: draft removed, no quota. Cooldown/DailyLimit: state back to PREVIEW (same nonce), message with seconds. ParentGone: draft removed, "gossip no longer exists".
  - definite failure: state back to PREVIEW (same nonce), draft kept. Success / unknown: draft removed (consumed). Finalize verifies `store.get(uid) is draft` before touching the store.
- SENDING is exempt from TTL expiry. Everything below runs under it.
Race analysis (all handlers run on one loop; a race is only possible across `await`s, and the state checks are before any await in each handler):
- *Double-confirm*: second `ok` sees SENDING (or no draft after consumption) -> "stale/in progress" alert; exactly one `reserve`.
- *Edit vs confirm*: whichever callback runs first wins. `ed` after `ok` sees SENDING -> alert, no change; `ok` after `ed` sees ASK and a new nonce -> stale. Same for `cx` (cancel during send is refused: "already sending"; it never aborts a send, because after the Telegram call starts the outcome is ambiguous anyway).
- *Menu / `/start` / deep link during SENDING*: refused with a "publication in progress" text, draft untouched (this refines R44, which applies to ASK/PREVIEW).
- *Content message during SENDING*: ignored with the same busy text.
- *Expiry*: expired draft + any button -> "draft expired" + menu; expiry cannot hit SENDING.
- *Delete by user vs delete by admin (and double-tap)*: both call `deleteMessage` (idempotent: second gets "message to delete not found" = success) and then a status-guarded UPDATE; the loser sees rowcount 0 and reports "already deleted". No state is lost either way.
- *Report vs deletion*: `add_report` and `delete_*` are serial transactions. Report first: its rows are deleted with the publication. Deletion first: `add_report` returns `Gone`. Admin DM may arrive for an already deleted post: moderation actions answer "already handled" (rowcount 0).
- *Report double-tap / two admins*: PK + `OR IGNORE` -> `Already` (idempotent, no quota); `was_first` is computed inside the tx so exactly one report triggers notification; dismiss/delete by the second admin returns `AlreadyHandled`. A crash between commit and notification loses the DM; `/moderation` lists open reports (recovery path).
- *Reply to a parent deleted between preview and send*: either `reserve` returns `ParentGone` (nothing consumed) or the send fails with "replied message not found" -> definite failure (refund) + `mark_parent_gone` (R49). `allow_sending_without_reply=False`.
- *Unknown album items*: `(uid, media_group_id)` kept 60 s; first item rejected once, others dropped silently (R45).

## 6. Error classification (verified by import in the venv; aiogram 3.34 hierarchy)
Base `TelegramAPIError` <- `TelegramBadRequest`(400), `TelegramNotFound`(404), `TelegramConflictError`(409), `TelegramUnauthorizedError`(401), `TelegramForbiddenError`(403), `TelegramRetryAfter`(429, `.retry_after`), `TelegramMigrateToChat`(`.migrate_to_chat_id`), `TelegramServerError`(>=500; `RestartingTelegram` subclass), `TelegramNetworkError` (timeouts and transport; `TelegramEntityTooLarge`(413) is its subclass). `ClientDecodeError` derives from `AiogramError` only.
**Group send (`send_post`):** *Definite* (Telegram answered with a rejection): `TelegramRetryAfter`, `TelegramBadRequest`, `TelegramForbiddenError`, `TelegramNotFound`, `TelegramUnauthorizedError`, `TelegramEntityTooLarge` (test it **before** `TelegramNetworkError`), `TelegramMigrateToChat` (also sets `ctx.halted = True`, R51; later publishes answer "temporarily unavailable"). *Ambiguous* (message may exist): `TelegramNetworkError` (other), `TelegramServerError`, `ClientDecodeError`, `TimeoutError`, `asyncio.CancelledError`, bare/unknown `TelegramAPIError` (incl. 409), any other `Exception` after the send started. Rule: when in doubt, ambiguous (never double-post).
**deleteMessage:** `TelegramBadRequest` containing "message to delete not found" -> success; other BadRequest/Forbidden ("can't be deleted") -> keep row, tell user; anything else -> keep row, "unknown outcome, check the group". Never retried. Cancel while deleting changes nothing (the user retries; idempotent).
**getChatMember / getChatAdministrators / DMs:** any failure of membership -> fail closed with "try later" (R7), except `TelegramBadRequest` "user not found"/"participant" -> not a member. DM failures (Forbidden, network) are swallowed after the state change (R36, R52).
Message-text matching is lowercase substring on `exc.message`; the text is never logged.

## 7. Entry points: ordered checks (each stops at the first failure; `*` = Telegram await)
All routers carry a private-chat filter (message `chat.type == "private"`, callbacks via `callback.message.chat.type`; no `from_user`/bot sender -> dropped silently, R8; `allowed_updates=["message","callback_query"]`). `AppContext.halted` short-circuits publish only.
| Entry | Order |
|---|---|
| `/start [payload]` | membership* -> SENDING busy? -> `parse_start` (`^(r_\d{1,12}\|g\|p_\d{1,12})$`; invalid/none -> invalid-link text + menu, R23) -> discard draft -> `g`: begin; `r_id`: DB row (chat, status published) else "unavailable", begin reply draft; `p_id`: row (published/unknown) else "unavailable", report confirm |
| menu buttons, free text w/o draft | membership* -> busy? -> discard draft (tell user if one existed) -> action |
| content message | draft exists, state ASK/PREVIEW, not expired -> `parse_message` (type, UTF-16 limits, no forward/album, entities dropped) -> PREVIEW. No membership call here (rechecked at 🚀) |
| `dr:ok` | regex -> draft by uid, nonce, state PREVIEW, TTL -> claim (SENDING) -> halted? -> membership* -> `reserve` -> send* -> finalize -> DM* |
| `dr:ed` / `dr:cx` | regex -> draft, nonce, PREVIEW, TTL -> transition |
| `my:<page>` | regex -> membership* -> list `status='published' AND owner_hash=owner_key` (`LIMIT 11` for has-next), 10 per page |
| `dl:<id>` then `dy:<id>` (confirm) | regex -> membership* -> row owned (HMAC equality) and published -> `deleteMessage`* -> `delete_own` |
| `rp:<id>` (report confirm) | regex -> membership* -> `add_report` (dup, limit, status) -> if `was_first`: `getChatAdministrators`*, DM each human admin* |
| `mo:(d\|x):<id>`, `/moderation` | regex -> `is_admin`* -> open reports exist for id (else AlreadyHandled) -> `deleteMessage`* + `mark_deleted_by_mod` / `dismiss`. Never reads `owner_hash` (R38) |
| 📊 stats | membership* -> `stats()` |
Any callback failing regex/lookup: `answer(alert)`, no state change (R43). Callback payloads use numeric ids and 8-hex nonces only.

## 8. Shutdown and cancellation
- `dp.start_polling(bot, allowed_updates=[...], handle_signals=True, tasks_shutdown_timeout=GRACE)`, `GRACE = 25` s; `AiohttpSession(timeout=20)` so every send finishes or times out inside GRACE; compose `stop_grace_period: 30s`. Verified in aiogram 3.34 source: on SIGTERM/SIGINT polling is cancelled, then `_wait_for_handle_update_tasks(GRACE)` lets in-flight handlers finish, tasks still running after GRACE are cancelled and awaited, then `shutdown` hooks and `session.close()`.
- **Orderly SIGTERM while a send is in flight:** the handler task keeps running: send completes -> `finalize_published` -> confirmation DM. If Telegram hangs past GRACE, the task gets `CancelledError` at the `await send`: `except asyncio.CancelledError: finalize_unknown(pub_id); raise` (sync, so no further cancellation point), draft already consumed. The DB is closed only after the polling coroutine returns, i.e. after all tasks ended (`finally: db.close()` in `main`). A kill -9 or crash is covered by `recover()`.
- Cancellation at other awaits: before `reserve` nothing to undo (draft returns to PREVIEW only if the task survives; on shutdown it is gone anyway); after `finalize_*` only the DM is lost. No `shield` needed because state changes are synchronous.
- Updates fetched but never started at shutdown are lost; users simply press again. Windows has no `add_signal_handler`; dev runs rely on Ctrl-C (`KeyboardInterrupt`) with the same `finally`.

## 9. Startup checks (`__main__`, any failure -> log event with exception type, exit 1; config errors exit 2)
1. `load_settings`: all R1 rules, `GROUP_CHAT_ID < 0`. 2. `Database.open`: pragmas, schema version, `recover()`, `purge()` (first write = lock; "database is locked" -> exit with "another instance"). 3. `Bot(token, session=AiohttpSession(timeout=20), default=DefaultBotProperties(parse_mode=None))`; `getMe` (stores `bot_username`, `bot_id`). 4. `getChat(GROUP_CHAT_ID).type in {"group","supergroup"}` (links `t.me/c/...` only when id starts with `-100`; otherwise link omitted). 5. `getChatMember(chat, bot_id)`: `ChatMemberOwner`, or `ChatMemberAdministrator` with `can_delete_messages` (R2/D12). 6. `delete_webhook(drop_pending_updates=False)`. 7. Log "started". One instance only: second poller gets `TelegramConflictError` (409) forever, so run exactly one container (`restart: unless-stopped`, no `deploy.replicas`).

## 10. Logging (D14)
`logs.event(name, **fields)`: only `name` plus whitelisted scalar keys (`exc`=type name, `status`, `count`, `ms`); no user id, publication number, text, file_id. Lifecycle events: `startup_ok`, `startup_failed exc=`, `recovered count=`, `publish_failed exc=`, `publish_unknown exc=`, `send_definite exc=`, `shutdown`. Root logger: one stderr handler with `ScrubFilter`. `aiogram`, `aiogram.event`, `aiohttp`, `asyncio` loggers are set to WARNING and the filter rewrites every non-`bot` record to `"<logger> <levelname> <exc type name or 'redacted'>"`, dropping `msg/args/exc_info/exc_text/stack_info` (aiogram logs tracebacks and exception messages otherwise). Global `dp.errors` handler logs `exc=<type>`, answers a generic Ukrainian error, returns True (aiogram then does not log). Test: failing publish with a unique marker, capture all handlers' output, assert marker absent (R41).

## 11. Docker
`python:3.12-slim`, `pip install -r requirements.txt` (pinned), `USER 10001`, `WORKDIR /app`, `CMD ["python","-m","bot"]`, no `EXPOSE`. Compose: one service, `env_file: .env`, named volume `gossip-data:/data` with `DATABASE_PATH=/data/gossip.db` (volume owned by 10001 via image `mkdir`+`chown`), `restart: unless-stopped`, `stop_grace_period: 30s`, no ports. `.dockerignore`/`.gitignore`: `.env`, `*.db*`. Never scale beyond 1; moving the volume keeps ownership only while ANONYMITY_SECRET is unchanged (D4). Supergroup migration: operator edits GROUP_CHAT_ID (R51).

## 12. Testability
`tests/fake_session.py`: `FakeSession(BaseSession)` implements the 3 abstract methods (`make_request`, `stream_content`, `close`; verified). `make_request(bot, method, timeout)` appends `(type(method).__name__, method.model_dump(exclude_none=True))` to `calls`, then pops a scripted outcome for that method class (value or exception instance such as `TelegramRetryAfter(method, "m", 5)`; also `asyncio.Event` gates to hold a send open), falling back to canned builders (`GetChatMember` -> member/admin by uid table, `SendMessage/SendPhoto/SendVideo` -> `Message` with an incrementing `message_id`, `DeleteMessage` -> True). `Bot("123:ABC", session=FakeSession())`; real `Dispatcher` with the real routers; updates are built as `Update(...)` and driven with `await dp.feed_update(bot, update)` (concurrency tests: `asyncio.gather` of several feeds while a gate holds the send). `AppContext.now` is a fake clock; DB is `:memory:` or tmp_path with a fixed secret; `tz` settable for the Sunday/Monday/DST/midnight checks. Assertions use recorded calls (no forwardMessage, parse_mode None, reply_parameters, reply_markup URLs) and direct DB reads. No network, no real token.

## 13. Requirement map
| R | Where |
|---|---|
| R1, R2, R4 | config.py; §9 steps 1-5; §2 pragmas, §11 |
| R3, R46 | `recover()` §3; §9 step 6; §8 |
| R5-R8, R47, R54 | `access.membership/is_admin`, private filter; §7 first rows; §6 |
| R9-R11, R42 | handlers.py + texts.py (menu, rules shown at first draft and in preview) |
| R12-R14, R45 | content.py `parse_message`; album dedup §5. Note: render frame must keep post <= 4096 (text) and <= 1024 (caption): max intro phrase + fixed lines <= 224 UTF-16 units; a test over the phrase list enforces it |
| R15-R16, R20, R43, R44, R50 | §5 state machine, callback regexes §7, DraftStore TTL |
| R17, R19, R26 | `content.render` (gossip frame, short reply frame), AUTOINCREMENT id, `reply_parameters` with `allow_sending_without_reply=False` |
| R18, R21, R27, R29, R48, R49, R51-R53 | §3 reserve/finalize, §4, §5, §6, `publish.py` |
| R22-R25 | `access.parse_start`, URL buttons built from `bot_username`, §7 |
| R28, R30 | `limits.py`, quota table, `purge` |
| R31-R34 | `my:`/`dl:`/`dy:` §7, `delete_own`, §6 deleteMessage rules |
| R35-R38 | reports.py, §3 add_report/dismiss, §5 report races, §7 |
| R39 | `Database.stats` |
| R40, R41 | §2 (columns only), no forwardMessage anywhere, §10 |

## 14. Challenges to the brief
1. `unknown` rows have no message_id, so admin "Видалити" cannot work on them (§4): only Відхилити is offered.
2. `rquota:` is a fifth HMAC domain, needed for the per-user daily report limit (D11) because reporter hashes are per publication.
3. Frame overhead vs Telegram limits (caption 1024): the 800/3500 user limits only hold if the frame stays small (R13 map row).
4. R44 for SENDING drafts: menu actions are refused instead of discarding (cannot cancel an in-flight send).
