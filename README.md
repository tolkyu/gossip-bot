# Пліткарка 💋

Telegram bot that lets the members of private groups publish gossip, confessions, polls, photos, videos and replies anonymously. One installation serves many groups (release 2.0); every group is isolated: its own numbering, statistics, limits, reports and moderators.
Python 3.12, aiogram 3, SQLite, long polling. No paid services, no AI APIs, no open ports.

## 1. BotFather

1. Open [@BotFather](https://t.me/BotFather), send `/newbot`, choose a name and username. Keep the token secret; it goes only into `.env`.
2. `/setprivacy` → your bot → **Enable** (the bot does not need to read group messages).
3. `/setjoingroups` decides who may add the bot to a group. **Enable** means anyone can add it: every such group is registered automatically and the bot works there for its members (open registration, by design). If the bot must serve only your own groups, set **Disable** after you have added it to them. The bot caps abuse (100 active groups, 500 stored rows, throttled updates) but cannot tell friend from foe.

## 2. Adding the bot to a group

1. Add the bot to the group, then *Manage group → Administrators → Add admin* → the bot. Grant **Delete messages**; every other right can be off.
2. The bot registers the group by itself (the `my_chat_member` update) and activates it after a live check of its own rights. A group where the bot is only a member, or an admin without *Delete messages*, stays *pending*: nothing is published there and the bot says nothing. Giving the right later is enough, no restart.
3. About a minute after the group becomes active the bot posts one welcome message with a button that opens the bot. Members who press it are connected to the group. Anybody else opens the bot through any button the bot has placed in the group (every post carries the buttons).
4. A supergroup is recommended: links to posts work only there. A plain group that is later upgraded to a supergroup moves over by itself, no restart and no setting. See "Supergroup migration".
5. If the bot is removed, the group becomes *inactive*: nothing is sent or accepted, the data is kept (so a re-added bot continues where it stopped). Inactive groups without any publication are deleted after 30 days.
6. If the group restricts who may post or send media, make sure the bot is allowed to.

## 3. Configuration

Copy `.env.example` to `.env` (Windows: `copy .env.example .env`; Linux: also `chmod 600 .env`).

| Variable | Meaning |
|---|---|
| `BOT_TOKEN` | BotFather token |
| `ANONYMITY_SECRET` | HMAC key: `python -c "import secrets; print(secrets.token_hex(32))"` |
| `DATABASE_PATH` | SQLite file (Compose overrides it with `/data/bot.db`); must live on persistent storage |
| `GROUP_CHAT_ID` | optional; only for migrating an existing 1.x installation, see section 4 |
| `RATE_LIMIT_SECONDS` | cooldown between publications, per group, default 60 |
| `DAILY_MESSAGE_LIMIT` | publications and replies per user per day, per group, default 10 |
| `TIMEZONE` | default `Europe/Kyiv`; all schedules below follow it |
| `DIGEST_ENABLED` | `1` or `0`, default `1`: Sunday 20:00 weekly digest |
| `QUESTION_ENABLED` | `1` or `0`, default `1`: question of the day every second day at 12:00 |
| `CONFESSION_NIGHT_ENABLED` | `1` or `0`, default `1`: Friday 21:00 to Saturday 00:00 confession night |
| `REGISTRATION_OPEN` | `1` or `0`, default `1`: whether the bot accepts new groups. With `0` it leaves any unknown group at once and stores nothing; known groups keep working. At most 20 new groups are registered per day; a group that stays pending without any post for 7 days is forgotten and left |

Never change `ANONYMITY_SECRET` after launch: authors would lose access to their own posts (admins can still delete them). Back it up separately from the database. A new installation needs no group ID at all.

## 4. Upgrading from 1.x (one group)

1. Keep `GROUP_CHAT_ID` in `.env` for the first 2.0 start: that group becomes the *legacy* group, so existing posts, buttons under old posts, ownership and quotas keep working. Without it, a database with posts of exactly one chat is migrated the same way; several chats are all migrated as ordinary groups (old buttons then answer "unavailable").
2. Before it touches an older database the bot writes a backup next to it: `<database>.bak-v<old version>` (`.bak-vN.2` ... if one exists). The backup still holds the pseudonymous author, quota and report hashes that existed at that moment (no content, no raw IDs). The bot deletes its own backups after **14 days** at startup; delete them earlier yourself once you have checked the new version. A failed migration restores nothing and changes nothing: the old file is intact and the bot exits with code 1.
3. After the first 2.0 start `GROUP_CHAT_ID` is ignored and may be removed from `.env`; it is not required for anything.
4. The legacy group never gets the welcome message.

## 5. Run

Docker:

```bash
docker compose up -d --build
docker compose logs -f
```

Data lives in the `gossip-data` volume. Run exactly one instance. `docker compose down` keeps data; `down -v` deletes it.

Without Docker (for example a panel host such as Kerit Cloud, no root needed):

- Python 3.12 or newer, `pip install -r requirements.txt` (or `uv pip install -r requirements.txt`), 256 MB RAM and a fraction of one CPU are enough; the bot opens no ports.
- Environment variables or a `.env` file as above; start command `python -m bot`.
- `DATABASE_PATH` must point to a persistent, writable folder that survives restarts and redeploys. Without it every restart starts from an empty database and loses all groups, numbers and ownership.
- Exactly **one instance** at a time (a second one fails with `OperationalError` or double-handles updates). Stop the old one before starting a new one.
- Run it again when it exits: the panel's auto-restart is enough.

Locally:

```bash
uv venv -p 3.12 && uv pip install -r requirements.txt
.venv/Scripts/python -m bot      # Linux/macOS: .venv/bin/python -m bot
```

Exit code 2: configuration error (the variable is named). Exit code 1: startup failure. Only the exception type is logged on purpose: `TelegramUnauthorizedError` = wrong token, `OperationalError` = database unavailable or another instance is running, `TelegramNetworkError` = no connection, `BackupError` or `SchemaError` = the upgrade was refused and the database is untouched. The bot starts with zero groups; a group is activated by the first live check of its rights.

## Commands

Registered automatically at startup, for private chats only:

| Command | Action |
|---|---|
| `/start` | Запустити Пліткарку |
| `/menu` | Головне меню |
| `/gossip` | Розповісти плітку |
| `/confess` | Зізнатися |
| `/poll` | Анонімне опитування |
| `/mygossips` | Мої плітки (10 per page, delete with confirmation) |
| `/groups` | Мої групи |
| `/stats` | Статистика |
| `/rules` | Правила користування |
| `/privacy` | Анонімність та конфіденційність |
| `/help` | Допомога |
| `/cancel` | Скасувати поточну дію |

Unlisted: `/moderation` for group admins (deleting needs the admin right *Delete messages*); it lists open reports of every group where you are an admin right now. Any command except `/cancel`, `/groups` and `/moderation` discards an unfinished draft, like the menu buttons. Messages are throttled per user (burst 20, then 1 per second); excess is ignored silently.

## 6. First check

Each member opens the bot once through a button of the bot in their group (the welcome message, or any post) and presses **Start**. Admins must do this too, or they cannot receive report notifications (`/moderation` still lists reports of connected groups). Before inviting friends, try the whole flow in a separate test group.

## Several groups

- The bot recognizes your groups by proof, not by a list: opening a group's button as a member connects you to it, and every action still checks your membership live. Nothing links one person to several groups except a keyed hash per group, and different groups use different keys.
- With one group you notice nothing. With several, «👥 Мої групи» (or `/groups`) lists the groups where you are a member and switches between them. If you are in several and nothing is chosen yet, the bot asks. A choice lives only in the bot's memory: after a restart it asks again.
- A button under a post always acts in that post's group. A link to another group never switches silently: the bot names the group and asks for a confirmation before anything starts. Group names are shown with their registration date and a short code (the same code every time, even if the group is renamed), because anybody can name a group anything: compare the code, not the name.
- A draft belongs to the group it was started in and is published only there; switching group discards an unfinished draft with one notice and is refused while a publication is being sent.

## How it works

- Private chat: 💋 write text, a photo or a video → preview (it names the target group) → publish. 📝 lists your own posts in the current group with delete buttons. 📊 shows that group's totals.
- Every post carries buttons for an anonymous reply, a new gossip and a report. Native reactions are controlled by the group settings.
- Admins moderate reports without seeing authors. They cannot block an author; moderation is identity-blind by design. An admin of one group has no powers in another.
- If Telegram does not confirm a send, the bot never retries: the post may or may not be in the group. Such a post cannot be managed through the bot; admins delete it by hand.
- Cooldowns reset on restart; daily limits do not.
- Disappearing posts: the preview has a button that sets 1, 6 or 24 hours (default: never). The post disappears only if the bot is running at that time **and** still has the right to delete messages in the group; otherwise it stays (admins can delete it by hand). Replies, screenshots and notifications already sent are not removed.
- Polls: `/poll`, first line is the question, then 2 to 10 options. They are anonymous; the bot never sees votes.

### Posts by the bot itself

The bot posts to every active group on its own, in plain text without previews, and these posts are not publications (no number, no limits, no author, not counted in statistics):

- One welcome message when a group becomes active (see section 2); never repeated within 24 hours and never for the legacy group.
- Sunday 20:00: weekly digest with the counts of gossip, confessions, polls and replies and up to 10 links to the newest posts that stay. Nothing is sent in a week without publications. Links appear only in supergroups.
- Every second day at 12:00: a question from a fixed list with the button «Розповісти плітку».
- Friday 21:00 and Saturday 00:00: confession night announcements. The opening has a button that starts a confession; confessions work at any time and the closing is sent only if the opening was.

At most once: a run is recorded before it is sent and is never repeated, so a lost announcement is possible but a duplicate is not. A run missed while the bot was offline is made up within 60 minutes (the opening until 23:00), otherwise skipped. A first start, a new group, or turning a job on never sends a run whose time has already passed. With many groups the bot sends at most 20 group messages per minute and the rest follow in the next minutes, inside the same windows. Switch jobs off in `.env`; a restart is needed.

## Privacy: what is and is not protected

Hidden from group members and admins: sender name, username and ID. The bot re-sends content and never forwards it, dropping formatting, hidden links and mention entities.

Stored: per group the post number, message ID, kind, day, status, parent, and a per-post HMAC of the author; daily counters and report records, also HMAC-keyed; and a per-group HMAC record that a person was verified in that group. Text and media are not stored. Drafts live in RAM for up to 15 minutes. The key of every group is different, so records of one person cannot be matched across groups without the server secret.

This is pseudonymity, **not** absolute anonymity:
- Telegram sees everything sent to the bot, and your private chat with the bot stays in your Telegram history.
- The server operator holds the token and the secret and could read messages in transit or match HMACs against known member IDs.
- Writing style, content, faces, voices, video file names/metadata, plain @mentions, personalised links, and posting time can identify an author.
- Deleting a post does not undo screenshots, notifications or backups of the server disk (including the `.bak-v*` migration backup).

## Supergroup migration

When a group is upgraded to a supergroup its chat ID changes. The bot notices by itself (three independent signals) and keeps the same group: numbers, reports, quotas and the groups' buttons continue. No restart and no `GROUP_CHAT_ID` change is needed.

One limit remains: posts sent **before** the upgrade stay in the database and in statistics, but the bot can no longer reply to them, delete them for their authors or make them disappear, and «Мої плітки» no longer lists them. Telegram may or may not keep old message IDs after an upgrade; the bot assumes it does not, to avoid deleting a wrong message. Admins can still delete such posts by hand. If you plan to upgrade a group, do it early. This also applies to the legacy group of a 1.x installation.

## Development

```bash
uv pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -q
.venv/Scripts/ruff check . && .venv/Scripts/ruff format --check .
```

Telegram is always mocked in tests. To update dependencies: `uv pip compile --universal --python-version 3.12 requirements.in -o requirements.txt --no-header`.

The Claude Code harness (`CLAUDE.md`, `AGENTS.md`, `.claude/`, `.harness/`) is for development only. `python .harness/verify_agents.py` prints the models and effort that subagents actually used.

## Out of scope

Scheduled publications by members (rejected: the content would have to stay on disk). Forum topics (only the General topic of a group is served). Blocking an author.
