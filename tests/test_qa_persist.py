# ruff: noqa: F811
"""QA: persistence across restarts (real file DB), data minimisation on disk, log privacy."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from bot import limits, logs, texts
from bot.__main__ import amain
from bot.db import SCHEMA_VERSION, Database, SchemaError
from tests.conftest import ENV, GROUP, OTHER, USER
from tests.test_qa_support import logbuf, qa  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
ADMIN = 777000111


def disk_bytes(path: str) -> bytes:
    blob = b""
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(path + suffix)
        if p.exists():
            blob += p.read_bytes()
    return blob


# ---------------------------------------------------------------- restart
def test_everything_published_survives_restart_and_stays_usable(qa):
    h = qa
    h.make_admin(ADMIN)
    h.run(h.publish("persist me"))
    h.run(h.draft("unsent draft", OTHER))
    other_nonce = h.nonce(OTHER)
    quota = h.quota_total()
    h.restart()
    assert h.count("published") == 1 and h.quota_total() == quota
    # drafts vanish
    h.run(h.press(OTHER, f"dr:ok:{other_nonce}"))
    assert h.session.sent(GROUP) == h.session.sent(GROUP)[:1]
    assert h.session.sent(method="AnswerCallbackQuery")[-1]["text"] == texts.DRAFT_EXPIRED_ALERT
    # ownership (HMAC recompute) still works in the new context
    h.run(h.say(USER, texts.BTN_MY))
    assert f"dl:{h.token}:1" in str(h.dms()[-1]["reply_markup"])
    # reply, report and delete still work
    h.run(h.say(OTHER, "/start r_1"))
    h.run(h.say(OTHER, "re"))
    h.run(h.press(OTHER, f"dr:ok:{h.nonce(OTHER)}"))
    assert h.count("published") == 2
    h.run(h.press(OTHER, "rp:1"))
    assert h.dms(ADMIN)
    h.run(h.press(USER, "dy:1"))
    assert h.status_of(1) == "deleted"
    # daily quota is still enforced after restart (it is on disk), cooldown is not (D17)
    assert h.quota_total() == quota + 2  # reply + report quota units


def test_pending_rows_become_unknown_on_restart_and_hash_leaves_disk(qa):
    h = qa
    pid = h.seed(uid=USER, status="pending")
    owner = h.rows("SELECT owner_hash FROM publications")[0][0]
    assert owner
    h.restart()
    assert h.rows("SELECT status, owner_hash, message_id FROM publications") == [
        ("unknown", None, None)
    ]
    h.db.close()
    assert owner.encode() not in disk_bytes(str(h.path)), pid
    h.open()


def test_hard_kill_between_reserve_and_send_yields_unknown_never_published(tmp_path):
    db = tmp_path / "crash.db"
    script = (
        "import json,os,sys\n"
        "from bot.config import load_settings\n"
        "from bot.db import Database\n"
        "from bot.drafts import DraftStore\n"
        "from bot.handlers import AppContext\n"
        "from bot import groups, limits\n"
        "s=load_settings(json.loads(sys.argv[1]))\n"
        "ctx=AppContext(s,Database(s.database_path),DraftStore(lambda:0.0))\n"
        "groups.ensure_legacy(ctx.db,s.legacy_chat_id,'2026-01-01',0)\n"
        "r=limits.reserve(ctx.single(),424242424,'gossip',None)\n"
        "assert not isinstance(r,limits.Refused)\n"
        "os._exit(0)\n"
    )
    env = {**ENV, "DATABASE_PATH": str(db)}
    subprocess.run(
        [sys.executable, "-c", script, json.dumps(env)],
        cwd=ROOT,
        check=True,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"},
        timeout=60,
    )
    database = Database(str(db))
    assert database.conn.execute("SELECT status FROM publications").fetchall() == [("pending",)]
    assert database.recover() == 1
    row = database.conn.execute("SELECT status, owner_hash, message_id FROM publications")
    assert row.fetchall() == [("unknown", None, None)]
    assert database.conn.execute("SELECT SUM(count) FROM quota").fetchone()[0] == 1
    database.close()


def test_second_process_cannot_open_the_same_database(tmp_path):
    first = Database(str(tmp_path / "x.db"))
    with pytest.raises(sqlite3.OperationalError):
        Database(str(tmp_path / "x.db"))
    first.close()
    Database(str(tmp_path / "x.db")).close()


def test_wrong_schema_version_and_garbage_files_abort_startup_cleanly(tmp_path, capsys):
    bad_version = tmp_path / "v.db"
    conn = sqlite3.connect(bad_version)
    conn.execute("CREATE TABLE t (a)")
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaError):
        Database(str(bad_version)).close()
    garbage = tmp_path / "g.db"
    garbage.write_bytes(b"NOT A DATABASE " * 100)
    for path in (bad_version, garbage, tmp_path):  # tmp_path itself is a directory
        code = asyncio.run(amain({**ENV, "DATABASE_PATH": str(path)}))
        assert code == 1
    captured = capsys.readouterr()
    assert str(tmp_path) not in captured.out + captured.err


def test_pragmas_and_schema_shape(qa):
    h = qa
    q = lambda p: h.db.conn.execute(f"PRAGMA {p}").fetchone()[0]  # noqa: E731
    assert q("secure_delete") == 1 and q("foreign_keys") == 1
    assert q("journal_mode") == "wal" and q("locking_mode") == "exclusive"
    assert q("synchronous") == 2 and q("journal_size_limit") == 0
    cols = {
        t: {r[1] for r in h.db.conn.execute(f"PRAGMA table_info({t})")}
        for t in ("publications", "quota", "reports", "bot_runs")
    }
    assert cols == {
        "publications": {
            "id",
            "group_id",  # release 2.0 (R85, R86)
            "number",
            "chat_id",
            "kind",
            "parent_id",
            "message_id",
            "owner_hash",
            "status",
            "day",
            "format",  # release 1.1 (R63, R67, R68)
            "delete_at",
        },
        "quota": {"key", "group_id", "day", "count"},
        "reports": {"group_id", "pub_id", "reporter_hash", "status"},
        "bot_runs": {"group_id", "job", "period"},  # R76 job and period key, per group (R85)
    }
    tables = {r[0] for r in h.db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables - {"sqlite_sequence"} == {
        "groups",
        "members",
        "publications",
        "quota",
        "reports",
        "bot_runs",
    }


# ---------------------------------------------------------------- nothing sensitive on disk
def test_no_content_ids_names_or_removed_hashes_on_disk(qa):
    h = qa
    h.make_admin(ADMIN)
    marker = "ZZ-UNIQUE-TEXT-MARKER"
    h.run(h.publish(marker))
    h.clock.advance(61)
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.photo(USER, "photo-caption-MARK"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    h.clock.advance(61)
    h.run(h.say(USER, texts.BTN_TELL))
    h.run(h.video(USER, "video-caption-MARK"))
    h.session.fail_at(h.session.n + 2, lambda m: RuntimeError("x"))  # ambiguous -> unknown
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    s = h.settings
    removed = [limits.owner_key(s.secret, GROUP, pid, USER) for pid in (1, 2, 3)]
    h.run(h.press(OTHER, "rp:1"))
    reporter = limits.report_key(s.secret, GROUP, 1, OTHER)
    h.run(h.press(USER, "dy:1"))  # delete: owner hash and report rows must vanish
    h.restart()
    h.db.close()
    blob = disk_bytes(str(h.path))
    assert removed[0].encode() not in blob, "deleted post's owner hash on disk"
    assert reporter.encode() not in blob, "closed report hash on disk"
    assert removed[2].encode() not in blob, "unknown post's owner hash on disk"
    for needle in (marker, "photo-caption-MARK", "video-caption-MARK", "biggest", "vid1",
                   str(USER), str(OTHER), "mark_user", "Marker", "gossip_test_bot", "TESTTOKEN",
                   str(ADMIN)):  # fmt: skip
        assert needle.encode() not in blob, f"{needle!r} found on disk"
    h.open()
    statuses = dict(h.rows("SELECT id, status FROM publications"))
    assert statuses == {1: "deleted", 2: "published", 3: "unknown"}
    assert h.rows("SELECT owner_hash FROM publications WHERE id=3") == [(None,)]


# ---------------------------------------------------------------- log privacy
LINE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} "
    r"(INFO|WARNING|ERROR|CRITICAL) [A-Za-z_]+( [a-z]+=[A-Za-z0-9_]+)*$"
)


def test_logs_hold_only_lifecycle_events_and_type_names(qa, logbuf):
    h = qa
    h.make_admin(ADMIN)
    secret = "SECRET-GOSSIP-TEXT-9917"
    h.run(h.publish(secret))
    h.clock.advance(61)
    h.run(h.draft(secret))
    h.session.fail_at(h.session.n + 2, lambda m: RuntimeError(f"{secret} {USER}"))
    h.run(h.press(USER, f"dr:ok:{h.nonce()}"))
    h.session.fail_at(h.session.n + 1, lambda m: RuntimeError(f"{secret} {USER}"))
    h.run(h.say(USER, "/start"))  # handler error path
    h.run(h.press(OTHER, "rp:1"))
    h.run(h.press(USER, "dy:1"))
    h.run(h.press(ADMIN, "mo:d:1"))
    out = logbuf.getvalue()
    assert out.strip(), "expected lifecycle lines"
    for line in out.splitlines():
        assert LINE.match(line), f"unexpected log line shape: {line!r}"
    for needle in (
        secret,
        str(USER),
        str(OTHER),
        str(ADMIN),
        "TESTTOKEN",
        "Traceback",
        "№",
        "t.me",
    ):
        assert needle not in out


def test_third_party_loggers_are_scrubbed_to_type_names(logbuf):
    token = "123456:TESTTOKEN"
    try:
        raise ValueError(f"bad url https://api.telegram.org/bot{token}/getMe SECRETMARK")
    except ValueError:
        logging.getLogger("aiogram.dispatcher").error(
            "Failed to fetch updates - %s: %s", "ValueError", f"{token} SECRETMARK", exc_info=True
        )
        logging.getLogger("aiohttp.client").exception("conn %s", token)
        logging.getLogger("asyncio").error("Task exception was never retrieved %s", token)
        logging.getLogger("aiogram.event").info("Update id=1 is handled %s", token)
    out = logbuf.getvalue()
    assert token not in out and "SECRETMARK" not in out and "Traceback" not in out
    assert "api.telegram.org" not in out


def test_event_helper_drops_unlisted_fields_and_sanitises_exc(logbuf):
    logs.event(
        "x", uid=424242, text="gossip", pub=7, exc="Weird Name\n<script>", status="ok", count=3
    )
    logs.event("y", status=True, ms=1.5)
    out = logbuf.getvalue()
    assert "424242" not in out and "gossip" not in out and "pub" not in out
    assert "<script>" not in out and "\n<" not in out
    assert "exc=WeirdNamescript" in out and "count=3" in out


def test_excepthook_prints_type_only(capsys):
    logs.excepthook(ValueError, ValueError("SECRETMARK 123456:TESTTOKEN"), None)
    err = capsys.readouterr().err
    assert err == "fatal ValueError\n"
