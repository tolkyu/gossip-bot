# Пліткарка 💋

Telegram bot that lets members of one private group publish gossip, photos, videos and replies anonymously.
Python 3.12, aiogram 3, SQLite, long polling. No paid services, no AI APIs, no open ports.

## 1. BotFather

1. Open [@BotFather](https://t.me/BotFather), send `/newbot`, choose a name and username. Keep the token secret; it goes only into `.env`.
2. `/setprivacy` → your bot → **Enable** (the bot does not need to read group messages).
3. `/setjoingroups` → **Enable**, add the bot to your group, then set it back to **Disable**.
4. In the group: *Manage group → Administrators → Add admin* → the bot. Grant **Delete messages**; every other right can be off. Without it the bot refuses to start, because it could not verify members reliably or delete old posts.
5. If the group restricts who may post or send media, make sure the bot is allowed to.

## 2. Group chat ID

A supergroup is recommended: message links work only there. Make the group a supergroup before launch (for example by turning on visible chat history), because the conversion changes the ID.

To get the ID, send a message such as `/start@your_bot` in the group while the bot is **stopped**, then run this locally after the install step in section 4 (the token is read from `.env` and not printed):

```bash
.venv/Scripts/python -c "import json,urllib.request as u;from dotenv import dotenv_values as d;r=json.load(u.urlopen('https://api.telegram.org/bot'+d('.env')['BOT_TOKEN']+'/getUpdates'));print({x['message']['chat']['id'] for x in r['result'] if 'message' in x and x['message']['chat']['type']!='private'})"
```

Supergroup IDs start with `-100`.

## 3. Configuration

Copy `.env.example` to `.env` (Windows: `copy .env.example .env`; Linux: also `chmod 600 .env`).

| Variable | Meaning |
|---|---|
| `BOT_TOKEN` | BotFather token |
| `GROUP_CHAT_ID` | negative group ID |
| `ANONYMITY_SECRET` | HMAC key: `python -c "import secrets; print(secrets.token_hex(32))"` |
| `DATABASE_PATH` | SQLite file (Compose overrides it with `/data/bot.db`) |
| `RATE_LIMIT_SECONDS` | cooldown between publications, default 60 |
| `DAILY_MESSAGE_LIMIT` | publications and replies per user per day, default 10 |
| `TIMEZONE` | default `Europe/Kyiv` |

Never change `ANONYMITY_SECRET` after launch: authors would lose access to their own posts (admins can still delete them). Back it up separately from the database.

## 4. Run

Docker:

```bash
docker compose up -d --build
docker compose logs -f
```

Data lives in the `gossip-data` volume. Run exactly one instance. `docker compose down` keeps data; `down -v` deletes it.

Locally:

```bash
uv venv -p 3.12 && uv pip install -r requirements.txt
.venv/Scripts/python -m bot      # Linux/macOS: .venv/bin/python -m bot
```

Exit code 2: configuration error (the variable is named). Exit code 1: startup failure. Only the exception type is logged on purpose: `TelegramUnauthorizedError` = wrong token, `TelegramBadRequest` = wrong group ID or bot not in the group, `RuntimeError` = the chat is not a group or the bot lacks the delete right, `OperationalError` = database unavailable or another instance is running, `TelegramNetworkError` = no connection.

## Commands

Registered automatically at startup, for private chats only:

| Command | Action |
|---|---|
| `/start` | Запустити Пліткарку |
| `/menu` | Головне меню |
| `/gossip` | Розповісти плітку |
| `/mygossips` | Мої плітки (10 per page, delete with confirmation) |
| `/stats` | Статистика |
| `/rules` | Правила користування |
| `/privacy` | Анонімність та конфіденційність |
| `/help` | Допомога |
| `/cancel` | Скасувати поточну дію |

Unlisted: `/moderation` for group admins (deleting needs the admin right *Delete messages*). Any command except `/cancel` and `/moderation` discards an unfinished draft, like the menu buttons. Messages are throttled per user (burst 20, then 1 per second); excess is ignored silently.

## 5. First check

Each member opens the bot once and presses **Start**. Admins must do this too, or they cannot receive report notifications (`/moderation` still lists reports). Before inviting friends, try the whole flow in a separate test group.

## How it works

- Private chat: 💋 write text, a photo or a video → preview → publish. 📝 lists your own posts with delete buttons. 📊 shows group totals.
- Every post carries buttons for an anonymous reply, a new gossip and a report. Native reactions are controlled by the group settings.
- Admins moderate reports without seeing authors. They cannot block an author; moderation is identity-blind by design.
- If Telegram does not confirm a send, the bot never retries: the post may or may not be in the group. Such a post cannot be managed through the bot; admins delete it by hand.
- Cooldowns reset on restart; daily limits do not.

## Privacy: what is and is not protected

Hidden from group members and admins: sender name, username and ID. The bot re-sends content and never forwards it, dropping formatting, hidden links and mention entities.

Stored: post number, message ID, kind, day, status, parent, and a per-post HMAC of the author; daily counters and report records, also HMAC-keyed. Text and media are not stored. Drafts live in RAM for up to 15 minutes.

This is pseudonymity, **not** absolute anonymity:
- Telegram sees everything sent to the bot, and your private chat with the bot stays in your Telegram history.
- The server operator holds the token and the secret and could read messages in transit or match HMACs against known member IDs.
- Writing style, content, faces, voices, video file names/metadata, plain @mentions, personalised links, and posting time can identify an author.
- Deleting a post does not undo screenshots, notifications or backups of the server disk.

## Supergroup migration

If the group ID changes the bot stops publishing and logs `TelegramMigrateToChat`. Set the new `GROUP_CHAT_ID` and restart. Earlier posts can no longer be managed through the bot.

## Development

```bash
uv pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -q
.venv/Scripts/ruff check . && .venv/Scripts/ruff format --check .
```

Telegram is always mocked in tests. To update dependencies: `uv pip compile --universal --python-version 3.12 requirements.in -o requirements.txt --no-header`.

The Claude Code harness (`CLAUDE.md`, `AGENTS.md`, `.claude/`, `.harness/`) is for development only. `python .harness/verify_agents.py` prints the models and effort that subagents actually used.

## Out of MVP scope

Anonymous confessions mode, polls, scheduled posts, weekly digest, question of the day, confession nights, disappearing gossip.
