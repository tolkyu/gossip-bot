# Multi-group design (release 2.0, T21)
Design for REQUIREMENTS section 18 (R77-R92) and D30-D34, incremental on the current code (schema 3, `bot/jobs.py` present). SQL below was executed (section 12); Python is signatures only.

## 0. Challenges and additions
1. R90 caps only active groups; pending/inactive rows are unbounded under open registration. Add `MAX_GROUP_ROWS = 500`: beyond it the bot calls `leaveChat` and stores nothing; inactive rows without publications are deleted after 30 days (title is the only free text we keep).
2. R82 gives users no timestamps (privacy), so with more than 10 candidates the order is: selected group first, then group id. Groups beyond 10 appear only after the user opens that group's link again. Accepted.
3. R80/D33 means every pre-migration publication of a group that later becomes a supergroup stays in the database but cannot be replied to, deleted by its owner or made to disappear; «Мої плітки» hides them and statistics keep counting them. This also holds for the live MVP group if it is upgraded. UX text must say so. Whether Telegram keeps message ids on upgrade is unverified; D33 is the safe reading.
4. R79 welcome is sent by the 60 s jobs loop, at least 60 s after the last status change: this shrinks the merge race of R80 to near zero.
5. R88 several chat_ids without GROUP_CHAT_ID: all become groups, none is marked legacy (old links and buttons then answer "unavailable"); quota and bot_runs rows are dropped (one extra daily allowance, no baselines: jobs restart from "now"). The owner can avoid this by keeping GROUP_CHAT_ID for the first 2.0 start.
6. R92: «Мої плітки» recomputes one HMAC per published row (D16): 0.17 s CPU per 100 000 rows (measured, this PC). Fine below ~100k rows per group; beyond, scan only the newest 5000 rows (add when needed).
7. R82 records say "this user was verified in group X" to anyone holding DB and secret (same class as D4 owner hashes). Removed on a definite non-member answer and with the group row.

## 1. Schema v4 (fresh install runs this; user_version=4)
Decisions: `id` stays the internal AUTOINCREMENT row id (R86) and is the target of the composite foreign keys; `number` is the public per-group number. `publications.chat_id` stays (D33). `parent_id` is an internal id: the same group by constraint. Tenant tables carry `group_id`. `scope` (HMAC scope, R87) is random for new groups and `str(chat_id)` for the legacy group, so every old hash stays valid. `token` is public (links), `scope` never leaves the process.
```sql
CREATE TABLE groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id INTEGER NOT NULL UNIQUE CHECK (chat_id < 0),
  token TEXT NOT NULL UNIQUE CHECK (length(token) = 20 AND token NOT GLOB '*[^0-9a-f]*'),
  scope TEXT NOT NULL UNIQUE CHECK (length(scope) BETWEEN 1 AND 24),
  title TEXT NOT NULL DEFAULT '' CHECK (length(title) <= 64),
  status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'inactive')),
  legacy INTEGER NOT NULL DEFAULT 0 CHECK (legacy IN (0, 1)),
  next_number INTEGER NOT NULL DEFAULT 1 CHECK (next_number >= 1),
  registered TEXT NOT NULL CHECK (registered GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  changed_at INTEGER NOT NULL CHECK (changed_at >= 0),
  welcome INTEGER NOT NULL DEFAULT 0 CHECK (welcome IN (0, 1, 2)),
  welcome_at INTEGER
) STRICT;
CREATE UNIQUE INDEX groups_legacy ON groups (legacy) WHERE legacy = 1;
CREATE TABLE members (
  key TEXT PRIMARY KEY CHECK (length(key) = 64),
  group_id INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
CREATE INDEX members_group ON members (group_id);
CREATE TABLE publications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL REFERENCES groups (id),
  number INTEGER NOT NULL CHECK (number >= 1),
  chat_id INTEGER NOT NULL CHECK (chat_id < 0),
  kind TEXT NOT NULL CHECK (kind IN ('gossip', 'reply')),
  parent_id INTEGER,
  message_id INTEGER CHECK (message_id > 0),
  owner_hash TEXT CHECK (owner_hash IS NULL OR length(owner_hash) = 64),
  status TEXT NOT NULL CHECK (status IN ('pending', 'published', 'failed', 'unknown', 'deleted')),
  day TEXT NOT NULL CHECK (day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  format TEXT NOT NULL DEFAULT 'gossip' CHECK (format IN ('gossip', 'confession', 'poll')),
  delete_at INTEGER,
  UNIQUE (group_id, number),
  UNIQUE (group_id, id),
  FOREIGN KEY (group_id, parent_id) REFERENCES publications (group_id, id),
  CHECK ((kind = 'gossip') = (parent_id IS NULL) AND (kind = 'gossip' OR format = 'gossip')),
  CHECK (status <> 'published' OR (owner_hash IS NOT NULL AND message_id IS NOT NULL)),
  CHECK (status NOT IN ('failed', 'unknown', 'deleted') OR owner_hash IS NULL),
  CHECK (status NOT IN ('pending', 'failed', 'unknown') OR message_id IS NULL),
  CHECK (delete_at IS NULL OR (delete_at > 0 AND status IN ('pending', 'published')))
) STRICT;
CREATE UNIQUE INDEX publications_msg ON publications (chat_id, message_id) WHERE message_id IS NOT NULL;
CREATE INDEX publications_stats ON publications (group_id, kind, day) WHERE status = 'published';
CREATE INDEX publications_pending ON publications (id) WHERE status = 'pending';
CREATE INDEX publications_due ON publications (delete_at) WHERE delete_at IS NOT NULL;
CREATE TABLE reports (
  group_id INTEGER NOT NULL,
  pub_id INTEGER NOT NULL,
  reporter_hash TEXT NOT NULL CHECK (length(reporter_hash) = 64),
  status TEXT NOT NULL CHECK (status IN ('open', 'dismissed')),
  PRIMARY KEY (pub_id, reporter_hash),
  FOREIGN KEY (group_id, pub_id) REFERENCES publications (group_id, id)
) STRICT, WITHOUT ROWID;
CREATE INDEX reports_open ON reports (pub_id) WHERE status = 'open';
CREATE TABLE quota (
  key TEXT PRIMARY KEY CHECK (length(key) = 64),
  group_id INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE,
  day TEXT NOT NULL CHECK (day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  count INTEGER NOT NULL CHECK (count >= 0)
) STRICT, WITHOUT ROWID;
CREATE INDEX quota_day ON quota (day);
CREATE TABLE bot_runs (
  group_id INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE,
  job TEXT NOT NULL CHECK (length(job) BETWEEN 1 AND 32),
  period TEXT NOT NULL CHECK (length(period) BETWEEN 1 AND 32),
  PRIMARY KEY (group_id, job)
) STRICT, WITHOUT ROWID;
```
Allocation of a number, inside the existing `BEGIN IMMEDIATE`: `UPDATE groups SET next_number = next_number + 1 WHERE id=? RETURNING next_number - 1` (needs SQLite 3.35; STRICT already needs 3.37). Failed rows burn numbers as today.
HMAC inputs (limits.py): `owner:{scope}:{number}:{uid}`, `quota:{scope}:{day}:{uid}`, `report:{scope}:{number}:{uid}`, `rquota:{scope}:{day}:{uid}`, `member:{scope}:{uid}`. Same strings as v3 when scope = old chat id and number = old id.

## 2. Migration 1/2/3 -> 4 (R88)
Startup order in `Database._init_schema` for versions 1-3 (file on disk):
1. Refuse if `<db>.bak-v<old>` exists (never overwrite). Create it empty with `os.open(O_CREAT|O_EXCL, 0o600)`, then `VACUUM INTO` it on the same connection. Any error: exit 1, old file untouched.
2. `PRAGMA foreign_keys=OFF` (a no-op inside a transaction), `BEGIN IMMEDIATE`, run `MIGRATION_1_2` / `MIGRATION_2_3` as needed, then step 4, `PRAGMA foreign_key_check` (any row: `IntegrityError`), `PRAGMA user_version=4`, `COMMIT`.
3. On any exception: `ROLLBACK`, close, delete our own backup (the original is intact, the backup is only a copy), exit 1. Always `PRAGMA foreign_keys=ON` afterwards and assert it reads 1.
4. Python in the transaction (`migrate_3_to_4(conn, legacy_chat, today, now)`): detect chats, `UPDATE publications SET status='unknown', owner_hash=NULL, delete_at=NULL WHERE status='pending'` (the old `recover()`, so pending hashes die here), read `seq` from `sqlite_sequence`, `ALTER TABLE {reports,publications,quota,bot_runs} RENAME TO <t>_old`, `DROP INDEX` the 6 old index names (they moved with the tables), execute section 1, insert one `groups` row per chat (`status='pending'`, `scope=str(chat)`, `token=secrets.token_hex(10)`, `welcome=0`, `legacy=1` for the legacy chat), then:
```sql
INSERT INTO publications (id, group_id, number, chat_id, kind, parent_id, message_id, owner_hash,
                          status, day, format, delete_at)
SELECT o.id, g.id, o.id, o.chat_id, o.kind, o.parent_id, o.message_id, o.owner_hash,
       o.status, o.day, o.format, o.delete_at
FROM publications_old o JOIN groups g ON g.chat_id = o.chat_id ORDER BY o.id;
INSERT INTO reports (group_id, pub_id, reporter_hash, status)
SELECT p.group_id, r.pub_id, r.reporter_hash, r.status
FROM reports_old r JOIN publications p ON p.id = r.pub_id;
UPDATE groups SET next_number = COALESCE(
  (SELECT MAX(number) FROM publications p WHERE p.group_id = groups.id), 0) + 1;
```
then `UPDATE sqlite_sequence SET seq=max(seq, :old_seq) WHERE name='publications'` (INSERT when absent: AUTOINCREMENT continuity, next internal id is `old_seq+1` even when the top rows are gone), copy `quota` and `bot_runs` into the legacy group (dropped when there is none), `DROP TABLE` the four `_old` tables.
5. After COMMIT: `PRAGMA wal_checkpoint(TRUNCATE)`. Rows come up `pending`; the startup reconcile (section 4) activates them.

Legacy detection (S = distinct `chat_id` in publications, E = GROUP_CHAT_ID):
| S | E | groups created | legacy |
|---|---|---|---|
| empty | unset | none | none |
| empty or any | set | S plus E | E |
| one chat | unset | that chat | that chat |
| several | unset | all of S | none (challenge 5) |
| E not in S | set | S plus E (E has no history) | E |
E is ignored on every later start. `GROUP_CHAT_ID` stays valid syntax (R88) but must not be required (R89).

Hygiene (D18). `secure_delete=ON` is already set before init and makes `DROP TABLE` zero the freed pages; the WAL holds only new page images and is truncated at the end. Verified at byte level (section 12): hashes of rows the migration removes occur 0 times in db+wal afterwards, every retained hash occurs exactly once (no stale copy in a free page), WAL size 0; with `secure_delete=OFF` the retained hashes occur twice, so the pragma is load-bearing. Backup choice: `VACUUM INTO` writes only live rows, no free pages and no WAL, so it holds no deleted history, unlike the backup API (page-for-page copy including free pages). Privacy consequence: the backup still holds every owner/quota/report hash that existed at that moment (including the pending ones the migration removes), no content and no raw IDs. README: delete `*.bak-v*` after checking the new version; the bot never deletes a backup that succeeded. The file mode is 0600 on POSIX only (Windows reports 0666: ACLs rule there). VACUUM INTO needs free disk of about the database size.

## 3. GroupContext and the group filter
```python
@dataclass(frozen=True, slots=True)
class Group: id: int; chat_id: int; token: str; scope: str; title: str; status: str; legacy: bool
class GroupRuntime: halted: bool; flood_until: float; cooldowns: Cooldowns; ttl_backoff: dict[int, tuple[float, float]]; dirty: bool
@dataclass(frozen=True)
class GroupContext: app: AppContext; group: Group; db: GroupDB; rt: GroupRuntime   # + owner_key/quota_key/... bound to group.scope
class GroupDB:                 # bot/db.py: the only code with tenant SQL; __init__(db, group_id); no group argument anywhere
    def reserve_parts / get_pub(number) / owned_rows() / stats(today, week) / week_counts / due(...) ...
class Groups:                  # bot/groups.py: cross-group by design (register, by_token, by_chat, active, migrate, set_status, members)
async def enter(ctx, bot, uid, group, *, admin=False) -> GroupContext | Refusal   # bot/access.py
```
`enter()` re-reads the group row (fresh status), checks `status == 'active'` and not halted, and does the live membership (or admin rights) check; it is the only constructor of a user-facing `GroupContext` (system code in jobs/TTL uses `GroupContext.for_system(group)`; a test allows only these two call sites). Handlers, `limits`, `mine`, `reports`, `publish`, `jobs` take `gc`, never `ctx.db`. How forgetting is made hard:
1. No SQL on tenant tables outside `GroupDB`; `Database.conn` stays for tests but a test fails on `.conn`, `.execute(` or `.tx(` anywhere in `bot/` except `db.py` and `groups.py`.
2. A test parses `db.py`: every string in `GroupDB` that mentions `publications|reports|quota|bot_runs|members` must contain `group_id`.
3. Numbers are unique only together with `group_id`, so a lookup by number alone can return another group's row only if the filter is forgotten, and the lint above catches that. Writes are also guarded by the composite foreign keys.
4. `settings.group_chat_id` is removed (becomes `legacy_chat_id`); a test greps for it.
5. Every flow test runs against two groups (fixture parametrization) and asserts counts per group.

## 4. Group state machine (R77, R78, R89, R91)
`want(m)` of a ChatMember `m` (my_chat_member `new_chat_member`, or `getChatMember(chat, bot.id)`): `inactive` if status is left/kicked; `active` if administrator with `can_delete_messages` (a creator cannot be a bot); otherwise `pending` (plain member, restricted with or without `can_send_messages`, admin without delete right). Chat type must be group/supergroup, else the update is ignored (channels: ignored, R77).
Rule: **a payload may only register a row or lower a status; raising a status needs a live read.** Payload effects: `left/kicked` -> `inactive` now; `pending/active` for a known row: set `dirty`, and demote `active -> pending` now; for an unknown chat: `INSERT ... ON CONFLICT (chat_id) DO NOTHING` as `pending`, `welcome=1`, title cleaned (R84), subject to the caps (R90). Every payload also sets `rt.dirty`. The 60 s loop reconciles at most 5 dirty groups per tick with `getChatMember(chat, bot.id)` and applies `want()` unconditionally; transient errors keep `dirty`, change nothing (R78); Forbidden or "chat not found" -> `inactive`; `TelegramMigrateToChat` -> section 5.
| Transition | Effect |
|---|---|
| none -> pending | row created, welcome armed (1) |
| pending -> active | welcome 1 -> 2, `changed_at=now` (welcome section 6) |
| active -> pending (demoted, can_delete lost, restricted) | nothing sent, drafts kept, publishing refused by `enter()`, jobs skip the group |
| any -> inactive (removed) | welcome 0; data, members, runs stay (R91); `enter()`, jobs, TTL skip it |
| inactive -> pending (re-added) | welcome armed again; a live read decides active |
Out-of-order and duplicate updates converge because the payload is only a trigger: a stale "left" after a re-add lowers the row and the live read restores it within a tick; a stale "member" after a real removal makes the live read answer left. Two updates in the same second are therefore harmless. Per-chat flood: a `Throttle(capacity=5, refill=0.1/s, max_entries=1000)` keyed by chat id in front of the router; a dropped update only sets `dirty` (never stored for unknown chats). Publishing re-checks `status` on every action and a send answering Forbidden or "not enough rights" sets `dirty`. Startup: reconcile every non-inactive group once (paced 0.1 s), zero groups is fine, nothing is fatal (R89). `allowed_updates = [message, callback_query, my_chat_member]`; the only group `message` handled is one with `migrate_to_chat_id` or `migrate_from_chat_id` (reads those fields and `chat.id` only); forum topics are out of scope (General only).

## 5. Supergroup migration (R80)
Three signals call one idempotent `Groups.migrate(old, new)`: (1) service message in the old chat (`message.chat.id=old`, `migrate_to_chat_id=new`), (2) service message in the new chat (`migrate_from_chat_id=old`), (3) `TelegramMigrateToChat.migrate_to_chat_id` from any call about the group's current chat (send, delete, getChatMember, reconcile). Telegram generates all three, so none can name a foreign chat; still require `new` to start with `-100`, `old != new`, and `old` to be some row's current `chat_id`. One transaction:
`gnew = row(chat_id=new)`; if it exists: `DELETE FROM groups WHERE id=gnew` (members, quota, bot_runs cascade; a row with publications raises FK `IntegrityError`: rollback, log `group_migrate_conflict`, both rows stay, the old one goes inactive at its next reconcile; accepted limit, near-impossible thanks to the 60 s welcome delay), then `UPDATE groups SET chat_id=:new, changed_at=:now WHERE chat_id=:old` and mark `dirty` (rights in the new chat are unknown). No row for `old` means done already: no-op.
Races: any order of the signals is safe (first wins, others match 0 rows); my_chat_member of the new chat before the migration creates a row that is merged away; after it, `ON CONFLICT DO NOTHING` finds the moved row; `group_id`, scope, numbers, reports, quota and drafts (bound to `group_id`) are untouched. Draft in flight: `reserve` stores `chat_id` of the row at that moment and `send_post` uses that value; if the send hits the old chat it fails definitely (`TelegramMigrateToChat`): refund, draft back to PREVIEW (D5), migrate, the user presses publish again. If the send succeeded first, the row is published with the old `chat_id` and falls under D33. Rows `pending` at that time are not special (restart makes them unknown). The old behaviour "halted until restart" disappears. Per D33 a row is replied to, deleted, disappears (`due()` joins `g.chat_id = p.chat_id`, so no endless retry) or is listed only when `publications.chat_id = groups.chat_id`; link building uses the row's own `chat_id`.

## 6. Welcome claim (R79)
The jobs loop selects `status='active' AND welcome=2 AND changed_at <= now-60` and claims with
`UPDATE groups SET welcome=0, welcome_at=:n WHERE id=:g AND status='active' AND welcome=2 AND changed_at<=:n-60 AND (welcome_at IS NULL OR welcome_at<=:n-86400)`:
only `rowcount == 1` sends (`jobs.send_announcement`, button `?start=j_<token>`, never retried). A re-armed welcome inside 24 h simply waits for the window. The migrated legacy row has `welcome=0`, so it never gets one; registration arms 1, activation turns it into 2, removal clears it.

## 7. Connections and selection (R82, R83, D31)
`members(key)` rows are written only after a live membership proof: opening any group link (`j g c r p`), pressing `sg:` for a candidate. Candidate lookup per user action costs no API call: HMAC `member:{scope}:{uid}` for each active group (at most 100 HMACs, about 0.2 ms) and one `SELECT group_id FROM members WHERE key IN (...)`; plus the legacy group when the user has no record anywhere. Then verify live, in order selected-first, at most 10 `getChatMember` calls (R90); a definite non-member deletes the record; `MembershipUnavailable` for all candidates fails closed with the existing message.
- Fast path: a selected group in memory (`sessions[uid] = (group_id, expiry)`, no persistence) costs one call; the user's other groups are probed only for «👥 Мої групи» or when that call says non-member.
- 1 verified group: selected silently; several and none selected: inline list `sg:<token>`; none: explanation (no group names, no hint that others exist). A deep link selects its group after proof. Text buttons act on the selection; after a restart the user is asked or auto-resolved again.
- Switching is refused while SENDING; otherwise an ASK/PREVIEW draft is discarded with one notice (R84). `Draft` gains `group_id`; its nonce callbacks stay `dr:*`; `confirm_publish` calls `enter(..., draft.group_id)` again.
- `/moderation` runs per group: it lists the groups where the user is currently admin (live admin check per candidate, the same 10 cap) or the selected one; its buttons carry the token.
- Title spoofing: lists show the cleaned title; two equal titles of one user's candidates get " #1", " #2" (by group id); the preview and success texts always name the target group.

## 8. Deep links and callbacks (R81)
Deep links (`fullmatch`, payload <= 64): `j_[0-9a-f]{20}`, `g_<tok>`, `c_<tok>`, `r_<tok>_[0-9]{1,9}`, `p_<tok>_[0-9]{1,9}` where tok is `[0-9a-f]{20}` (80 bits); longest is 32 chars. Legacy `r_[0-9]{1,12}|g|c|p_[0-9]{1,12}` stay and resolve to the legacy group only (`groups.legacy=1`), otherwise "unavailable". No ambiguity: a token never fits the 12-digit legacy form. Unknown token, other group, non-member, missing publication: one identical answer to a non-member; a verified member of a pending or inactive group gets "group unavailable" (no secret).
Callbacks (<= 64 bytes, ASCII, strict regex, group named by token, never by session):
| Data | Max len | Notes |
|---|---|---|
| `dr:(ok\|ed\|cx\|tt):<8hex>` | 14 | unchanged; draft in memory carries the group |
| `dl\|dy\|dn:<tok>:<num>`, `rp\|rn:<tok>:<num>` | 34 | `<num>` <= 9 digits |
| `mo:(d\|x):<tok>:<num>` | 35 | admin check against that group's chat |
| `my:<tok>:<page>`, `sg:<tok>`, `mn` | 28, 23, 2 | |
Old inline buttons (`dl:<n>`, `dy`, `dn`, `rp`, `rn`, `mo:d|x:<n>`, `my:<page>`) stay valid through a fallback regex: group-less means the legacy group, which is exact because they were produced when only that group existed; without a legacy group they answer the stale alert. Stale in any case: every `dr:*` (drafts live in memory and the redeploy empties them, D1). A callback is a pointer: every handler runs `enter()` for the token's group.

## 9. Per-group state, TTL worker, jobs fan-out (R85)
`ctx.runtimes[group_id]` (created lazily, removed with the row) replaces `ctx.halted`, `ctx.cooldowns`, `ctx.flood_until`, `ctx.ttl_backoff`; cooldown, quota, report limit and halted are per group; the private-user `Throttle` stays global.
- TTL: one `due(now, limit)` query over `status='published' AND delete_at<=now` joined to active groups with `p.chat_id=g.chat_id`, oldest first, total `TTL_BATCH=20` per tick; per row use the group's runtime (halted, flood, backoff keyed by internal id) and `groups.chat_id`; sleep 0.05 s between deletes (<= 20/s, below Telegram's 30/s).
- Jobs: `tick` loops over active, non-halted groups; `since:<toggle>` baselines and the claim live in `bot_runs(group_id, job)`; a group's baselines are written when it first becomes active and again at startup (`prepare` per group), so a new group never receives back-sends (R73); the pure `due_key` is unchanged. At most 20 sends per tick overall (100 groups at the same minute need 5 ticks, inside every grace window); a claim is taken only when `rt.flood_until` has passed, and `TelegramRetryAfter` sets `rt.flood_until`, so a flooded group is skipped without losing its catch-up window; only a send that itself fails is lost (D28). Welcome (section 6) is handled in the same loop. Digest counts, question cycle and night state are per group; digest links use only rows with the group's current `chat_id`.

## 10. Threats
| Threat | Defence |
|---|---|
| Cross-group callback replay (button of A pressed while using B, or old DM) | token names the group, `enter()` proves live membership of that group, publication lookups need `(group_id, number)`, composite FKs; ownership HMAC includes the scope |
| Token guessing | 80-bit random token; token is a pointer only; membership always live; unknown token and non-member are indistinguishable |
| Hostile group adds the bot | open by D34: isolated row, no data of other groups reachable; caps (100 active, 500 rows), per-chat update throttle, <= 10 API calls per user action; owner can disable with BotFather `/setjoingroups` (R91) |
| Title spoofing | titles cleaned (control and bidi removed, 64 chars, plain text), duplicates numbered, target named in preview; deep links bind the real group |
| Admin of A acting in B | `mo:` and `/moderation` check live admin rights in the callback's group; `notify_admins` lists only that group's admins; reports and publications are FK-bound to one group |
| Member who left | membership live on every privileged action; a definite non-member deletes the record; drafts of a left user die at the next confirm |
| Forged or stale my_chat_member, forged migration | payload only lowers or registers; raising needs a live read; migration validates shape and only moves a row whose `chat_id` equals `old` |
| Cross-group correlation of one person | per-group random scope in every HMAC (R87) |
| Merge conflict on migration | FK restrict prevents data loss; two rows stay |

## 11. Implementation plan (each slice: pytest quick run, ruff, existing tests meaningful)
Key trick: the test harness group is the legacy group (scope `str(GROUP)`, same HMACs, number = id), so existing tests, deep links and `dl:<n>` buttons keep their meaning.
1. S1 schema v4 + migration + backup + `tests/test_migration.py` (add v1/v2/v3 -> 4, hashes, rollback); tenant SQL gets `group_id` from one `Group` read at startup; `SCHEMA_VERSION=4`. Helpers: `conftest.py` (create group row, `seed()` inserts `group_id, number, chat_id`; the 18 raw `INSERT INTO publications` go through `h.insert_pub`), tests asserting version 3 or `sqlite_sequence`.
2. S2 `GroupContext`/`GroupDB`/`GroupRuntime`, lint tests; `ctx.halted/cooldowns/ttl_backoff` (36 uses in 8 files) become `h.rt.*`; `settings.group_chat_id` -> `legacy_chat_id` (test_config, test_jobs, test_qa_limits).
3. S3 `Groups` + state machine + reconcile + zero-group start: `fake_session.py` learns `my_chat_member` updates, `getChatMember` for the bot id, `getChat`, `leave_chat`; `allowed_updates`; tests for transitions, out-of-order, caps.
4. S4 migration signals and merge: fake service messages and `TelegramMigrateToChat` injection; race tests.
5. S5 members, selection, `/groups`, token links, callback regexes with legacy fallback, texts and the new button (tests counting buttons or commands in `test_qa_spec`, `test_commands` change; R55 and UX doc amended).
6. S6 per-group TTL/jobs fan-out, welcome claim, pacing and caps.
7. S7 two-group fixture over the whole suite, threat tests, README/.env.example/UX/ARCHITECTURE, rehearsal of the migration on a copy of a generated v3 file (never on production data), owner OK, backup, redeploy.

## 12. Validation results (sqlite 3.49.1, scratch scripts outside the repo)
Generated v1, v2 and v3 files (v3 = the current `bot/db.py` constants) with all five statuses, a reply, reports open and dismissed, quota rows, bot_runs and delete_at; nine runs over seven S/E variants. Highlights (all assertions passed: integrity_check ok, foreign_key_check empty, row counts, ids and `number=id` preserved, user_version 4, foreign_keys back to 1):
| Run | S / E | Groups (legacy, next_number) | Pending hash in db+wal before -> after | Retained hash copies | Other |
|---|---|---|---|---|---|
| A1, A2, A3 (v1, v2, v3) | {C1} / C1 | 1 (legacy, 7) | 1 -> 0 | 1 each row | WAL 0 bytes; seq 6 -> next internal id 7; quota 2 rows; bot_runs 0, 0, 2 |
| B3 | {C1, small id} / C1 | 2 (C1 legacy 7, other 13) | 1,1 -> 0,0 | 1 each of 4 | backup holds the pending hash once, no -wal |
| C3 | same / unset | 2 (none legacy) | 1,1 -> 0,0 | 1 each | quota 0 rows, bot_runs 0 |
| D3 | {C1} / unset | 1 (legacy) | 1 -> 0 | 1 each | quota 2, bot_runs 2 |
| E3 | {C1} / C2 | 2 (C1 plain 7, C2 legacy 1) | 1 -> 0 | 1 each | quota and runs go to C2 |
| F3 | {C1} / C1, seq raised to 46 | 1 | 1 -> 0 | 1 each | next internal id 47 (continuity) |
| G3 control | {C1} / C1, secure_delete=OFF | 1 | - | 2 each (stale copy in a free page) | proves the pragma is needed |
Backups (`VACUUM INTO`): 40-49 KB, no -wal file; file mode printed 0o666 because this PC is Windows (0600 applies on POSIX).

Constraint rejections (16 of 16 refused, none wrongly accepted): duplicate chat_id/token/(group,number), second legacy group, malformed token, positive chat_id, bad status, reply to a parent of another group (FK), gossip with parent (CHECK), unknown group (FK), report naming another group (FK), published without owner hash (CHECK), deleting a group that has data (FK), quota for a missing group (FK), merge of a row with data (FK), plus a migration with a cross-chat parent: refused, file byte-identical, version 3, backup removed. Also verified: empty-group merge cascades (no orphan members/quota/bot_runs), welcome claim (early: 0, due: 1, repeat: 0, inside 24 h: 0, after: 1), triple registration adds one row, `RETURNING` numbering.
Not verified: behaviour against the real Telegram API (service-message delivery under privacy mode, message-id continuity on upgrade, exact error texts), the Docker image's SQLite build, and any test suite run (no code was changed).

## 13. Requirement map
R77 s4, s7 (records), s0.1 | R78 s4 | R79 s6 | R80 s5 | R81 s8 | R82 s7 | R83 s7 | R84 s3, s7 | R85 s1, s3, s9 | R86 s1 | R87 s1 | R88 s2 | R89 s4 | R90 s0.1, s4, s7, s9, s10 | R91 s4, s10 | R92 s0.6, s2 (disk), s9 (pacing)
