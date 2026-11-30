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
| `publish.py` | `confirm_publish`, `classify_send_error`, `delete_own`, `send_post` (the only code that sends publications to the group) |
| `jobs.py` | release 1.2 bot posts: `due_key` (pure), `tick`/`loop`, `send_announcement` (the only non-publication group send) |
| `questions.py` | fixed list of questions (R71) |
| `reports.py` | `submit_report`, `notify_admins`, `moderate`, `/moderation` listing |
| `handlers.py` | `AppContext`, routers: start/menu, draft flow, my list, stats, report/moderation callbacks, global error handler |

No other dependencies (`python-dotenv`, `tzdata`, aiogram only). `AppContext(settings, db, drafts, bot_username, now: Callable[[], int], halted: bool)` is injected through `dp.workflow_data`.

## 2. SQLite (user_version = 1 in the MVP, 2 since release 1.1, see section 15; STRICT tables need SQLite >= 3.37, bundled with Python 3.12)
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

## 15. Release 1.1 (R63-R69)
- **Schema v2** (`user_version = 2`): `publications` gains `format TEXT NOT NULL DEFAULT 'gossip' CHECK (format IN ('gossip','confession','poll') AND (kind='gossip' OR format='gossip'))` and `delete_at INTEGER CHECK (delete_at IS NULL OR (delete_at > 0 AND status IN ('pending','published')))`, plus partial index `publications_due (delete_at) WHERE delete_at IS NOT NULL`. `kind` is unchanged. The v1 DDL is kept as `SCHEMA_V1`; a fresh file runs it and then `MIGRATION_1_2`, so fresh and migrated files are identical. `ALTER TABLE ... ADD COLUMN` with a constant default and CHECK is the only in-place option for a STRICT table with CHECKs (SQLite verifies the CHECK on existing rows); `AUTOINCREMENT` state in `sqlite_sequence` is untouched.
- **Migration 1 -> 2** runs in one `BEGIN IMMEDIATE` transaction; `PRAGMA user_version=2` is transactional, so any failure rolls back DDL and version together, the exception propagates and `amain` exits 1 (type name only). Any other version, and version 0 with tables or version 1 without tables, raises `SchemaError`.
- Every transition out of `pending`/`published` (`finalize_failed`, `finalize_unknown`, `recover`, `mark_deleted`) also sets `delete_at=NULL`; `reserve` computes it from `ctx.now()`, rounded up to 600 s.
- **One publish pipeline**: polls go through `publish.deliver` (`send_poll`: `is_anonymous=True`, `type="regular"`, one answer, `question_parse_mode=None`, plain options) and `send_post`/`confirm_publish`. `Content.kind == "poll"` carries the question in `text` and the options in `options`; the poll question is `render()` output (prefix, question, optional `⏳` line), at most 27 + 1 + 200 + ~22 UTF-16 units, below Telegram's 300.
- **Draft**: `Draft.format` and `Draft.ttl` (hours 0/1/6/24). `dr:tt:<nonce>` cycles `ttl`, rotates the nonce, edits the keyboard in place (resends on failure); refused while `SENDING` like every draft button; `ttl` survives `to_ask`/`set_content`.
- **Worker** `handlers.ttl_loop` is started and cancelled by the dispatcher startup/shutdown hooks (like `sweep_loop`; started only when `bot` is in the workflow data). Each tick (first at startup, then every `ttl_interval` = 60 s) reads at most 20 due `published` rows (`Database.due`), skips ids in the in-memory backoff (`ctx.ttl_backoff`, 60 s doubling to 1 h), calls `publish.delete_post` and, on ok/not found, `mark_deleted` (status-guarded, so a concurrent user/admin deletion wins quietly). It never raises (`ttl_tick_failed` logs the exception type), does nothing while `ctx.halted`, and logs only outcome types, never ids.

## 16. Release 1.2 (R70-R76)
- **Schema v3**: table `bot_runs (job, period)` (STRICT, WITHOUT ROWID) holds the last claimed period per job (`digest`, `question`, `night_open`, `night_close`; ISO date keys, the night is keyed by its Friday) and a baseline row `since:<digest|question|night>` (epoch from which the job is enabled). `MIGRATION_2_3` runs in the same transaction as 1 -> 2 for v1 files, so any failure leaves the old version intact.
- **Claim**: `Database.claim_run(job, period, needs)` is one `BEGIN IMMEDIATE` upsert that succeeds only for a strictly newer period, so concurrent ticks and restarts cannot repeat a run; the closing passes `needs="night_open"` and requires that the opening was claimed for the same night. The claim is committed before `send_announcement`; no failure is retried (at most once, D28). `TelegramMigrateToChat` sets `ctx.halted`, which also stops claiming.
- **Schedule**: `jobs.due_key(job, local_now, since)` is pure. Runs are real instants (`datetime.combine(..., tzinfo).timestamp()`), so DST gaps/folds and the midnight closing work; a run is due in `[at, at + grace)` (60 min, opening 2 h) and only if `at >= since`. `jobs.prepare` runs at startup: enabled jobs insert their baseline once (`INSERT OR IGNORE`, so a restart keeps it and makes up a missed run, while a first start or turning a job on starts at now), disabled jobs delete it (toggling off claims and sends nothing). Without a baseline a job does not run.
- **Loop**: `jobs.loop` is started and cancelled by the dispatcher hooks like `ttl_loop` (60 s, `ctx.jobs_interval`, clock `ctx.now`, never dies; logs `jobs_tick_failed` with the type only).
- **Digest**: `week_counts` (published rows by `day`, Monday to the run's Sunday) and `week_links` (newest 10, `delete_at IS NULL`); links only when `access.group_link` exists; an empty week records the run and sends nothing. Question index is `ordinal // 2 % len(QUESTIONS)`.
- **Deep link** `?start=c` goes through `parse_start`, `gate`, `discard` and `start_draft(fmt="confession")`, like `g`.

## 17. Release 2.0, slices S1-S2 (R85-R88; design in docs/MULTITENANT.md)
- **Schema v4** (`SCHEMA_VERSION = 4`): `groups`, `members` and group-scoped `publications` (`group_id`, public `number`, unique together; the internal `id` never reaches texts, links or callbacks), `reports`, `quota`, `bot_runs`; composite foreign keys keep replies and reports inside one group. A fresh file runs `SCHEMA_V4`; files at version 1-3 go through `Database._upgrade`: `<db>.bak-v<old>` by `VACUUM INTO` (0600 where supported, never overwritten: the first free of `.bak-vN`, `.bak-vN.2` ... `.bak-vN.5`, else startup is refused; removed again if the migration fails), then one `BEGIN IMMEDIATE` transaction with `foreign_keys=OFF` that runs the old steps and `migrate_3_to_4` (pending rows become `unknown` and lose their hash, `number` = old id, `next_number` continues, `sqlite_sequence` never lowered, quota and runs go to the legacy group), `foreign_key_check`, `user_version=4`. Failure at any step (`MIGRATION_STEPS`, hook `_after_step`) rolls everything back. Own backups older than 14 days (mtime, injectable clock) are deleted at startup (`purge_backups`, B4).
- **Code**: `groups.py` holds `Group`, `GroupRuntime` (halted, flood_until, cooldowns, ttl_backoff, dirty), `GroupContext(app, group, db, rt)` (keys bound to the group's `scope`, so legacy HMACs are unchanged) and the cross-group SQL on `groups`. `db.GroupDB` is the only code with tenant SQL; every statement names `group_id` and lookups join `groups` on `chat_id` (D33). `limits`, `mine`, `reports`, `publish`, `jobs` take a `GroupContext`. `AppContext.runtimes` replaces `halted`, `cooldowns`, `flood_until`, `ttl_backoff`; `AppContext.current_group()` (legacy row, else the only active group) is kept for tests only: users act in the group chosen by `selection.py` (section 18); `access.enter()` (below) is the only user-facing constructor. TTL and jobs loop over active groups.
- **Group events (T24a, R77-R80, R89-R91)**: `chats.py` has the `my_chat_member` and migration-message handlers and the reconcile loop; all SQL for them is in `groups.py`. `allowed_updates = [message, callback_query, my_chat_member]`; the sender of a `my_chat_member` update is never read (lint test). A payload only registers a pending row or lowers a status; raising needs a live `getChatMember` of the bot (`reconcile_group`), done for at most 5 dirty groups per 60 s tick and for every row (inactive ones too, paced 0.1 s) at startup; transient errors keep `dirty`. A per-chat `Throttle(5, 0.1/s, 1000)` guards group updates. Caps: 500 rows (beyond: `leaveChat`, nothing stored), 100 active (idle groups older than 7 days without data, members or legacy flag are evicted, else the new one stays pending), empty inactive rows are purged after 30 days. `startup_checks` only does `getMe`, `deleteWebhook` and the commands (R89); a group is activated by the first reconcile, which also writes the job baselines.
- **`access.enter(app, bot, uid, group, admin=)`**: live membership (or admin rights) on the row's current `chat_id`, then the row is read again and must be `active` and not halted; returns a `GroupContext` or `Refusal(kind)` (`not_member`, `not_admin`, `unavailable`, `inactive`; status is only revealed after the live check passed). `publish.confirm_publish` enters again and re-reads the status right before `reserve`. A send or delete answering Forbidden or "not enough rights" sets `dirty`.
- **Supergroup migration (R80)**: `groups.migrate(old, new)` is idempotent and is called by the three signals (service message in the old chat, in the new chat, `TelegramMigrateToChat` from any call); it moves the row, merging an empty row of the new chat (FK refuses a row with data: `conflict`, both rows stay, the old one goes inactive at its next reconcile, `halted` is only a brief guard until then). Rows keep the `chat_id` they were sent to (D33): after a move they are never replied to, deleted, expired or listed, with zero API calls on old message ids; TTL and jobs stop a batch in flight (`GroupContext.moved()`). No restart is needed.

## 18. Release 2.0, slices S5-S7 (R81-R84, R85, R79; design in docs/MULTITENANT.md and D35 B1-B3)
- **`selection.py`**: connections, candidates and the in-memory selection. `members(key)` rows (`HMAC member:{scope}:{uid}`) are written only after a live proof (opening any group link, pressing `sg:`, an automatic single selection) and removed on a definite non-member answer. `candidates()` costs no API call: one HMAC per active group, one `SELECT ... WHERE key IN (...)`, plus the legacy group always (B1); order selected, legacy, group id; at most `MAX_PROBES = 10` live `getChatMember` calls per user action (R90). `resolve()` is the entry for every plain action: the selected group costs one call; otherwise every candidate is verified live and a silent selection happens only for exactly one verified candidate, no unavailable answer and no earlier selection in this process (B1); anything else returns `Ask` (the list of verified groups, each title with its registration date, identical labels numbered `#1`, `#2`) or a `Refusal`. `Sessions` (`uid -> group id`, pending link, sliding 7-day expiry, 10 000 entries, pruned by the sweep) is never persisted and never authorizes anything.
- **Links and callbacks (R81)**: `access.START_RE` accepts `j|g|c_<tok>`, `r|p_<tok>_<n>` (token = 20 hex, number <= 9 digits) and the pre-2.0 forms (`g`, `c`, `r_<n>`, `p_<n>`), which mean the legacy group only. Callbacks `dl|dy|dn|rp|rn:<tok>:<n>`, `mo:d|x:<tok>:<n>`, `my:<tok>:<page>`, `sg:<tok>` name their group; the old group-less forms are the legacy group, or the stale alert without one. A handler never reads the selection for a token: `cb_group` / `open_link` call `access.enter` for the token's group (live membership or admin rights). An unknown token costs one decoy `getChatMember` and is answered exactly like a non-member (`link_denied`: the same text; only a user without any verified group loses keyboard and draft). `dr:*` callbacks carry no group: the `Draft` holds `group_id` and `confirm_publish` enters that group again, so a changed selection cannot redirect a post.
- **B1 flow** (`open_link`): the link's group is proven live and its record written; if it is not the current selection and the user has another verified candidate (or an unavailable probe), nothing starts: the reply names the group and a button `sg:<tok>` confirms, the link waiting in memory (15 min, once, for that token only). Without another candidate the selection switches and the first reply names the group. `p_` never changes the selection; `r_`/`p_` check that the publication exists before asking. Switching (button, link) discards an ASK/PREVIEW draft with one notice and is refused while SENDING.
- **Names on screen**: prompts and results carry the group (title; with the date when the user has 2+ candidates), the final preview always title and date, and `/moderation` lists the groups where the user is admin right now (live, same probe cap) with their own buttons; admin DMs always name the group when more than one is active.
- **Jobs and TTL (R85)**: `jobs.tick` walks the active groups from a rotating cursor with a budget of `JOBS_BUDGET = 20` group sends per tick (welcome posts included), paced by `job_pace` (0.05 s); a claim is taken only while budget and `flood_until` allow, so a group not served this tick keeps its window. `groups.claim_welcome` is the single atomic claim of section 6 of the design (`legacy = 0`, 60 s settled, 24 h window). `handlers.ttl_tick` takes one global query (`groups.due_global`, oldest first over all active groups with `p.chat_id = g.chat_id`, halted and flooded groups left out), at most `TTL_BATCH = 20` deletions per tick, 0.05 s apart, with each group's own backoff. `chats.reconcile_tick` rotates its cursor, so groups whose live read keeps failing cannot starve the others.
- **Tests**: `tests/test_selection.py` and `tests/test_isolation.py` run the real Dispatcher with two to 100 groups (`tests/multi.py`, per-chat membership in `FakeSession.chat_members`).

## T27 hardening (D37)

- Group labels with a date carry a stable code: first 4 hex of SHA-256 of the group token (`selection.short_code`).
- Registration: at most 20 new groups a day (the larger of the database and an in-memory count), `REGISTRATION_OPEN=0` leaves unknown chats; pending rows without publications are purged and left after 7 days; a chat is left at most once an hour.
- Probes: the first `getChatMember` of an action is free; every further one is charged to the user throttle and a global bucket (`AppContext.probe_bucket`); when empty the answer is the "try later" text (fail closed).
- `RetryAfter` on any group send sets `flood_until`; a successful reconcile clears `halted`; the legacy row and flag survive merge and purge.
