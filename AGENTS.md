# Пліткарка 💋 — shared agent instructions

Telegram bot letting members of one private group publish gossip, media and replies anonymously. The owner is an ordinary user.

## Stack
Python 3.12+, aiogram 3.x (long polling), SQLite (stdlib `sqlite3`), python-dotenv, pytest, ruff, Docker Compose. No AI APIs, paid services, Postgres, Redis, webhooks or other dependencies. Pinned versions.

## Navigation
- `bot/` application; `tests/` pytest; `docs/REQUIREMENTS.md`, `docs/ARCHITECTURE.md`, `docs/UX.md`
- `.harness/` state, backlog, decisions; `.claude/agents/` specialists (development only, never a runtime dependency)

## Commands (repo root)
- `uv venv -p 3.12 && uv pip install -r requirements-dev.txt`
- `.venv/Scripts/python -m pytest -q` (Linux/macOS: `.venv/bin/python`)
- `.venv/Scripts/ruff check . && .venv/Scripts/ruff format --check .`
- `python -m bot`; `docker compose up -d --build`

- The full suite takes ~3.5 min; quick run: add `--ignore=tests/test_qa_mutation.py --ignore=tests/test_qa_smoke.py`

## Conventions
Type hints; small functions; line length 100; code in English; user-facing text in Ukrainian and only in `bot/texts.py`.

## Security rules
- Never forwardMessage. Never persist, log or expose raw user IDs, names, usernames or message content in logs. Ownership = keyed HMAC-SHA256.
- Admin features never reveal or depend on author identity.
- Recheck membership on every privileged action. Validate every callback and deep link.
- Never auto-retry an ambiguous publish. Escape all user text.
- Never commit `.env` or databases. No real user data in tests. Telegram is always mocked in tests.

## Definition of Done
Acceptance criteria hold, tests exist and pass, ruff check/format pass, and the orchestrator has verified the diff and evidence.
