# ruff: noqa: F811
"""QA, release 1.2 (R70-R76) plus the small release 1.1 fixes, written against the requirements.

The expected send instants come from an independent model (EU DST rule in UTC arithmetic, not
zoneinfo, not ``jobs.due_key``). Telegram is always the fake session; nothing real is contacted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import random
import re
import sqlite3
import subprocess
import sys
import textwrap
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from bot import content, db, handlers, jobs, limits, texts
from bot.content import Content, Reject, parse_poll
from bot.db import MIGRATION_1_2, SCHEMA_V1, Database, GroupDB
from bot.questions import QUESTIONS
from tests.conftest import ENV, GROUP, OTHER, USER
from tests.test_qa_support import (  # noqa: F401
    FAULTS,
    FaultSession,
    QAHarness,
    WireSession,
    logbuf,
    qa,
    wire,
)

ROOT = Path(__file__).resolve().parent.parent
MIN = 60
OTHER_GROUP = -1009999999999
KINDS = {
    "Тижневий випуск": "digest",
    "Питання від": "question",
    "Сповідальна ніч відкрита": "night_open",
    "Сповідальна ніч скінчилась": "night_close",
}


# ------------------------------------------------------------------ independent time model
def _last_sunday(year: int, month: int) -> date:
    d = date(year, month, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def kyiv_offset(utc_ts: float) -> int:
    """Hours east of UTC: EU rule, DST from 01:00 UTC on the last Sunday of March to October."""
    dt = datetime.fromtimestamp(utc_ts, UTC)
    begin = datetime.combine(_last_sunday(dt.year, 3), time(1), UTC)
    end = datetime.combine(_last_sunday(dt.year, 10), time(1), UTC)
    return 3 if begin <= dt < end else 2


def local_ts(day: date, hh: int = 0, mm: int = 0) -> int:
    as_utc = int(datetime.combine(day, time(hh, mm), UTC).timestamp())
    return as_utc - kyiv_offset(as_utc - 2 * 3600) * 3600


def kind_of(text: str) -> str:
    return next(v for k, v in KINDS.items() if text.startswith(k))


@dataclasses.dataclass(frozen=True)
class Slot:
    ts: int
    name: str
    key: str
    grace: int


def schedule(first: date, last: date) -> list[Slot]:
    """Every scheduled run with run date in [first, last], straight from R70-R73."""
    out = []
    d = first
    while d <= last:
        if d.weekday() == 6:
            out.append(Slot(local_ts(d, 20), "digest", d.isoformat(), 3600))
        if d.toordinal() % 2 == 0:
            out.append(Slot(local_ts(d, 12), "question", d.isoformat(), 3600))
        if d.weekday() == 4:
            out.append(Slot(local_ts(d, 21), "night_open", d.isoformat(), 7200))
        if d.weekday() == 5:
            out.append(Slot(local_ts(d), "night_close", (d - timedelta(days=1)).isoformat(), 3600))
        d += timedelta(days=1)
    return sorted(out, key=lambda s: s.ts)


# ------------------------------------------------------------------ harness helpers
def mk(tmp_path: Path, name: str = "j.db", session_cls=FaultSession, **env: str) -> QAHarness:
    return QAHarness(tmp_path / name, session_cls, **env)


def reopen(h: QAHarness, **env: str) -> None:
    """Process restart as production does it: new settings, recover, per-start baselines."""
    h.env = {**h.env, **env}
    h.settings = type(h.settings)(**{**dataclasses.asdict(h.settings), **_flags(h.env)})
    h.restart()
    jobs.prepare(h.ctx)


def _flags(env: dict[str, str]) -> dict[str, bool]:
    return {
        "digest_enabled": env.get("DIGEST_ENABLED", "1") == "1",
        "question_enabled": env.get("QUESTION_ENABLED", "1") == "1",
        "night_enabled": env.get("CONFESSION_NIGHT_ENABLED", "1") == "1",
    }


def boot(h: QAHarness, ts: int) -> None:
    h.clock.wall = ts
    jobs.prepare(h.ctx)


async def tick_at(h: QAHarness, ts: int) -> list[dict]:
    before = len(h.group_posts())
    h.clock.wall = ts
    await jobs.tick(h.ctx, h.bot)
    return h.group_posts()[before:]


def sent_kinds(h: QAHarness) -> list[str]:
    return [kind_of(p["text"]) for p in h.group_posts()]


def seed_week_rows(h: QAHarness, monday: date, n: int = 1) -> None:
    for day in (monday, monday + timedelta(days=6)):
        for _ in range(n):
            h.seed(day=day.isoformat())


# ============================================================ R73: pure schedule, boundaries
@pytest.mark.parametrize("slot_name", ["digest", "question", "night_open", "night_close"])
def test_due_key_boundaries_inclusive_start_exclusive_grace(slot_name):
    job = next(j for j in jobs.JOBS if j.name == slot_name)
    slot = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == slot_name)
    from zoneinfo import ZoneInfo

    kyiv = ZoneInfo("Europe/Kyiv")

    def due(ts: int, since: float = 0) -> str | None:
        return jobs.due_key(job, datetime.fromtimestamp(ts, kyiv), since)

    assert due(slot.ts - 1) is None
    assert due(slot.ts) == slot.key
    assert due(slot.ts + slot.grace - 1) == slot.key
    assert due(slot.ts + slot.grace) is None
    assert due(slot.ts, since=slot.ts + 1) is None  # first start after the run time: skipped
    assert due(slot.ts, since=slot.ts) == slot.key


def test_grace_values_match_requirements():
    graces = {j.name: j.grace for j in jobs.JOBS}
    assert graces == {
        "digest": timedelta(minutes=60),
        "question": timedelta(minutes=60),
        "night_open": timedelta(hours=2),  # until 23:00
        "night_close": timedelta(minutes=60),
    }


# ============================================================ simulated clock, 8 weeks, DST
@pytest.mark.parametrize(
    ("first_day", "label"),
    [(date(2026, 3, 9), "spring"), (date(2026, 9, 14), "autumn")],
)
def test_minute_by_minute_eight_weeks_across_dst_exact_times_and_counts(tmp_path, first_day, label):
    h = mk(tmp_path)
    start = local_ts(first_day)
    end = local_ts(first_day + timedelta(days=56))
    weeks = [first_day + timedelta(days=7 * i) for i in range(8)]
    for i, monday in enumerate(weeks):  # every week has publications, varied per week
        for _ in range(i % 3 + 1):
            h.seed(day=monday.isoformat())
        h.seed(day=(monday + timedelta(days=6)).isoformat())
        h.seed(day=(monday + timedelta(days=2)).isoformat(), kind="reply", parent=1)
        if i % 2:
            h.seed(day=(monday + timedelta(days=3)).isoformat(), fmt="confession")
        if i % 4 == 0:
            h.seed(day=(monday + timedelta(days=4)).isoformat(), fmt="poll")

    async def go() -> list[tuple[int, str]]:
        boot(h, start)
        got = []
        for ts in range(start, end, MIN):
            for post in await tick_at(h, ts):
                got.append((ts, kind_of(post["text"])))
        return got

    got = asyncio.run(go())
    want = [(s.ts, s.name) for s in schedule(first_day, first_day + timedelta(days=56))]
    want = [w for w in want if start <= w[0] < end]
    assert got == want  # exact UTC instants, in order, each exactly once
    counts = {n: sum(1 for _, k in got if k == n) for n in ("digest", "question", "night_open")}
    assert counts == {"digest": 8, "question": 28, "night_open": 8}
    assert sum(1 for _, k in got if k == "night_close") == 8
    # the two DST changes really are inside the window (spring: Sun 29 Mar, autumn: Sun 25 Oct)
    assert kyiv_offset(start) != kyiv_offset(end - 1)
    digests = [p["text"] for p in h.group_posts() if p["text"].startswith("Тижневий")]
    for i, text in enumerate(digests):
        n_gossip = i % 3 + 1 + 1
        poll, conf = int(i % 4 == 0), int(i % 2)
        assert f"Плітки: {n_gossip}\nЗізнання: {conf}\nОпитування: {poll}\nВідповіді: 1" in text


# ============================================================ seeded offline-gap fuzz
def fuzz_run(tmp_path: Path, seed: int, mutate_jobs=None):
    rng = random.Random(seed)
    first = date(2026, 10, 19)  # Monday; covers the autumn DST Sunday and two Fridays
    last = first + timedelta(days=13)
    start, end = local_ts(first) + rng.randrange(0, 600) * MIN, local_ts(last + timedelta(days=1))
    slots = [s for s in schedule(first, last) if s.ts >= start]
    gaps: list[tuple[int, int]] = []
    cursor = start + MIN
    while cursor < end - 4 * 3600:
        s = rng.choice(slots)
        offset = rng.choice([rng.randrange(0, 30), 0, rng.randrange(0, 5)])
        a = max(cursor, s.ts - offset * MIN)
        length = rng.choice(
            [
                rng.randrange(1, 60),
                rng.randrange(60, 200),
                s.grace // MIN + rng.randrange(-3, 4) - offset,  # right at the grace edge
                rng.randrange(200, 1800),
            ]
        )
        a, b = a, a + max(length, 1) * MIN
        if a >= end:
            break
        gaps.append((a, b))
        cursor = b + rng.randrange(1, 400) * MIN
    h = mk(tmp_path, f"f{seed}.db")
    for monday in (first, first + timedelta(days=7)):
        seed_week_rows(h, monday)
    online = set()
    got: list[tuple[int, str, str]] = []

    async def go() -> None:
        boot(h, start)
        gi = 0
        ts = start
        was_offline = False
        while ts < end:
            while gi < len(gaps) and gaps[gi][1] <= ts:
                gi += 1
            offline = gi < len(gaps) and gaps[gi][0] <= ts < gaps[gi][1]
            if offline:
                was_offline = True
            else:
                if was_offline:
                    reopen(h)
                    was_offline = False
                online.add(ts)
                for post in await tick_at(h, ts):
                    got.append((ts, kind_of(post["text"]), post["text"]))
            ts += MIN

    asyncio.run(go())
    return slots, online, got, h


def expected_from_online(slots: list[Slot], online: set[int]) -> list[tuple[int, str]]:
    want, opened = [], set()
    for s in slots:
        first_tick = next((t for t in range(s.ts, s.ts + s.grace, MIN) if t in online), None)
        if first_tick is None:
            continue
        if s.name == "night_close" and s.key not in opened:
            continue
        if s.name == "night_open":
            opened.add(s.key)
        want.append((first_tick, s.name))
    return sorted(want)


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_fuzz_offline_gaps_at_most_once_and_grace_exact(tmp_path, seed):
    slots, online, got, h = fuzz_run(tmp_path, seed)
    sent = [(t, k) for t, k, _ in got]
    assert len(sent) == len(set(sent))
    per_slot = [k for _, k in sent]
    assert sorted(sent) == expected_from_online(slots, online)
    assert per_slot.count("night_close") <= per_slot.count("night_open")
    # at most once per (job, period), also for the persisted record
    assert {r[0] for r in h.rows("SELECT job FROM bot_runs")} <= {
        "digest",
        "question",
        "night_open",
        "night_close",
        "since:digest",
        "since:question",
        "since:night",
    }


def test_fuzz_actually_exercises_gaps_and_skips(tmp_path):
    slots, online, got, _ = fuzz_run(tmp_path, 3)
    sent = {(t, k) for t, k, _ in got}
    skipped = [
        s for s in slots if not any(s.ts <= t < s.ts + s.grace and k == s.name for t, k in sent)
    ]
    late = [
        s for t, k in sent for s in slots if s.name == k and t > s.ts and s.ts <= t < s.ts + s.grace
    ]
    assert skipped and late


# ============================================================ kill between claim and send
KILL_SCRIPT = textwrap.dedent(
    """
    import asyncio, json, os, sys
    sys.path.insert(0, sys.argv[1])
    from aiogram import Bot
    from bot import groups, jobs
    from bot.config import load_settings
    from bot.db import Database
    from bot.drafts import DraftStore
    from bot.handlers import AppContext
    env, base, due = json.loads(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    clock = [base]
    database = Database(env["DATABASE_PATH"])
    ctx = AppContext(load_settings(env), database, DraftStore(lambda: 0.0),
                     bot_username="gossip_test_bot", now=lambda: clock[0], mono=lambda: 0.0)
    group = groups.ensure_legacy(database, ctx.settings.legacy_chat_id, "2026-01-01", 0)
    groups.set_status(database, group.id, "active", 0)
    jobs.prepare(ctx)
    async def die(*a, **k):
        os._exit(9)
    jobs.send_announcement = die
    clock[0] = due
    asyncio.run(jobs.tick(ctx, Bot("123456:TESTTOKEN")))
    os._exit(3)
    """
)


@pytest.mark.parametrize("name", ["question", "night_open"])
def test_process_killed_between_claim_and_send_never_resends(tmp_path, name):
    path = tmp_path / "k.db"
    slot = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == name)
    env = {**ENV, "DATABASE_PATH": str(path)}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", KILL_SCRIPT, str(ROOT), json.dumps(env)]
        + [str(slot.ts - 600), str(slot.ts + 2 * MIN)],
        capture_output=True,
        timeout=90,
    )
    assert proc.returncode == 9, proc.stderr[-400:]
    h = mk(tmp_path, "k.db")
    h.db.close()
    h.open()
    h.db.recover()
    assert h.db.get_run(name) == slot.key  # recorded BEFORE the send

    async def go() -> None:
        for t in range(slot.ts + 3 * MIN, slot.ts + slot.grace + 3 * MIN, MIN):
            assert await tick_at(h, t) == []

    asyncio.run(go())
    assert h.group_posts() == []


# ============================================================ every fault kind: no retry ever
@pytest.mark.parametrize("fault", sorted(FAULTS))
@pytest.mark.parametrize("name", ["question", "night_open"])
def test_every_send_fault_is_never_retried(tmp_path, fault, name):
    h = mk(tmp_path)
    slot = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == name)
    boot(h, slot.ts - 3600)
    h.session.fail_at(0, FAULTS[fault])

    async def go() -> None:
        for t in range(slot.ts, slot.ts + slot.grace + 600, MIN):
            try:
                await tick_at(h, t)
            except asyncio.CancelledError:
                pass  # cancellation propagates by design; the claim already exists

    asyncio.run(go())
    assert h.session.n == 1  # exactly one attempt, ever
    assert h.db.get_run(name) == slot.key
    assert not h.rt.halted and (h.group_chat() != GROUP) == (fault == "migrate")  # R80


def test_after_migrate_the_next_job_goes_to_the_new_chat(tmp_path):
    h = mk(tmp_path)
    slots = {s.name: s for s in schedule(date(2026, 12, 4), date(2026, 12, 4))}
    boot(h, slots["question"].ts - 3600)
    h.session.fail_at(0, FAULTS["migrate"])

    async def go() -> None:
        await tick_at(h, slots["question"].ts)
        assert await tick_at(h, slots["night_open"].ts) == []  # old chat: nothing

    asyncio.run(go())
    assert not h.rt.halted and h.session.n == 2 and h.group_chat() != GROUP
    assert h.db.get_run("night_open") == slots["night_open"].key  # R80: sent to the new chat


def test_halted_from_the_start_sends_and_claims_nothing(tmp_path):
    h = mk(tmp_path)
    s = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == "question")
    boot(h, s.ts - 3600)
    h.rt.halted = True
    assert asyncio.run(tick_at(h, s.ts)) == []
    assert h.db.get_run("question") is None and h.session.n == 0


# ============================================================ concurrency, clock, toggles
@pytest.mark.parametrize("name", ["question", "night_open", "digest"])
def test_two_ticks_at_once_send_exactly_one(tmp_path, name):
    h = mk(tmp_path)
    s = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == name)
    h.seed(day=date.fromisoformat(s.key).isoformat())
    boot(h, s.ts - 3600)
    h.clock.wall = s.ts

    async def go() -> None:
        await asyncio.gather(*(jobs.tick(h.ctx, h.bot) for _ in range(3)))

    asyncio.run(go())
    assert len(h.group_posts()) == 1


def test_clock_stepping_backwards_never_resends_old_or_current_runs(tmp_path):
    h = mk(tmp_path)
    q = [s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == "question"]
    boot(h, q[0].ts - 3600)

    async def go() -> None:
        assert len(await tick_at(h, q[2].ts)) == 1
        assert await tick_at(h, q[2].ts - 4 * 3600) == []
        assert await tick_at(h, q[1].ts + 5 * MIN) == []  # an older key inside its own window
        assert await tick_at(h, q[0].ts + MIN) == []
        assert await tick_at(h, q[2].ts + 10 * MIN) == []  # forward again: still once
        assert len(await tick_at(h, q[3].ts)) == 1  # progress resumes with the next run

    asyncio.run(go())
    assert len(h.group_posts()) == 2


def test_toggle_off_then_on_never_back_sends_and_baseline_is_dropped(tmp_path):
    h = mk(tmp_path, QUESTION_ENABLED="0")
    s = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == "question")
    boot(h, s.ts - 3600)
    assert h.db.get_run("since:question") is None
    assert asyncio.run(tick_at(h, s.ts)) == []  # disabled: not sent
    h.clock.wall = s.ts + 10 * MIN
    reopen(h, QUESTION_ENABLED="1")  # enabled again inside the grace window
    assert asyncio.run(tick_at(h, s.ts + 10 * MIN)) == []  # no back-send
    assert h.db.get_run("since:question") == str(s.ts + 10 * MIN)
    nxt = next(
        x
        for x in schedule(date(2026, 12, 1), date(2026, 12, 14))
        if x.name == "question" and x.ts > s.ts
    )
    assert len(asyncio.run(tick_at(h, nxt.ts))) == 1
    reopen(h, QUESTION_ENABLED="0")  # on -> off drops the baseline again
    assert h.db.get_run("since:question") is None


def test_each_toggle_only_controls_its_own_jobs(tmp_path):
    first, last = date(2026, 12, 7), date(2026, 12, 20)
    for off, silent in (
        ("DIGEST_ENABLED", {"digest"}),
        ("QUESTION_ENABLED", {"question"}),
        ("CONFESSION_NIGHT_ENABLED", {"night_open", "night_close"}),
    ):
        h = mk(tmp_path, f"{off}.db", **{off: "0"})
        seed_week_rows(h, first)
        seed_week_rows(h, first + timedelta(days=7))

        async def go(h=h) -> None:
            boot(h, local_ts(first))
            for t in range(local_ts(first), local_ts(last + timedelta(days=1)), 10 * MIN):
                await tick_at(h, t)

        asyncio.run(go())
        kinds = set(sent_kinds(h))
        assert kinds == {"digest", "question", "night_open", "night_close"} - silent, off
        h.db.close()


def test_toggle_flag_values_are_validated_at_startup():
    from bot.config import ConfigError, load_settings

    for name in ("DIGEST_ENABLED", "QUESTION_ENABLED", "CONFESSION_NIGHT_ENABLED"):
        for bad in ("2", "true", "yes", "01", "-1", "٠", "True", "on"):
            with pytest.raises(ConfigError):
                load_settings({**ENV, name: bad})
        s = load_settings({**ENV, name: "0"})
        assert not {
            "DIGEST_ENABLED": s.digest_enabled,
            "QUESTION_ENABLED": s.question_enabled,
            "CONFESSION_NIGHT_ENABLED": s.night_enabled,
        }[name]
    s = load_settings({**ENV, "DIGEST_ENABLED": ""})  # blank = default, like every other variable
    assert s.digest_enabled and s.question_enabled and s.night_enabled


# ============================================================ first start / migration baselines
def make_v1(path: Path, version: int) -> None:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    for stmt in SCHEMA_V1.split(";\n"):
        if stmt.strip():
            conn.execute(stmt)
    conn.execute("PRAGMA user_version=1")
    if version == 2:
        for stmt in MIGRATION_1_2:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version=2")
    conn.close()


@pytest.mark.parametrize("origin", ["v1", "v2", "fresh"])
def test_first_start_after_any_schema_never_back_sends(tmp_path, origin):
    path = tmp_path / "o.db"
    if origin != "fresh":
        make_v1(path, int(origin[1]))
    h = QAHarness(path, FaultSession)
    assert h.db.conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 4
    slots = schedule(date(2026, 12, 7), date(2026, 12, 20))
    seed_week_rows(h, date(2026, 12, 7))
    # first start 10 minutes after Sunday 13 Dec digest... and after question / opening instants
    for pivot in [
        s for s in slots if s.name in ("digest", "question", "night_open", "night_close")
    ][:6]:
        h2 = mk(tmp_path, f"{origin}-{pivot.ts}.db")
        seed_week_rows(h2, date(2026, 12, 7))
        boot(h2, pivot.ts + 10 * MIN)

        async def go(h2=h2, pivot=pivot) -> None:
            for t in range(pivot.ts + 10 * MIN, pivot.ts + 10 * MIN + 3600, MIN):
                assert await tick_at(h2, t) == [], (origin, pivot)

        asyncio.run(go())
        h2.db.close()
    boot(h, local_ts(date(2026, 12, 6), 20, 30))  # Sunday digest passed 30 minutes ago
    assert asyncio.run(tick_at(h, local_ts(date(2026, 12, 6), 20, 31))) == []
    nxt = [s for s in slots if s.name == "question" and s.ts > local_ts(date(2026, 12, 6), 21)][0]
    assert len(asyncio.run(tick_at(h, nxt.ts))) == 1
    h.db.close()


def test_schema_three_has_only_job_and_period_and_migrates_from_v2_keeping_data(tmp_path):
    path = tmp_path / "m.db"
    make_v1(path, 2)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO publications (chat_id, kind, status, day) "
        "VALUES (-5, 'gossip', 'deleted', '2026-11-01')"
    )
    conn.commit()
    conn.close()
    Database(str(path)).close()
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    assert [r[1] for r in conn.execute("PRAGMA table_info(bot_runs)")] == [
        "group_id",
        "job",
        "period",
    ]
    assert conn.execute("SELECT count(*) FROM publications").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM bot_runs").fetchone()[0] == 0
    conn.close()


# ============================================================ digest content (R70, R74)
def independent_counts(rows: list[dict]) -> tuple[int, int, int, int]:
    live = [r for r in rows if r["status"] == "published" and r["chat"] == GROUP]
    g = sum(1 for r in live if r["kind"] == "gossip" and r["fmt"] == "gossip")
    c = sum(1 for r in live if r["kind"] == "gossip" and r["fmt"] == "confession")
    p = sum(1 for r in live if r["kind"] == "gossip" and r["fmt"] == "poll")
    return g, c, p, sum(1 for r in live if r["kind"] == "reply")


def test_digest_counts_and_links_match_an_independent_count(tmp_path):
    h = mk(tmp_path)
    monday, sunday = date(2026, 12, 7), date(2026, 12, 13)
    spec = []
    rng = random.Random(7)
    for _ in range(46):
        spec.append(
            {
                "day": (monday + timedelta(days=rng.randrange(-3, 10))).isoformat(),
                "status": rng.choice(
                    ["published"] * 5 + ["deleted", "unknown", "failed", "pending"]
                ),
                "kind": rng.choice(["gossip", "gossip", "reply"]),
                "fmt": rng.choice(["gossip", "gossip", "confession", "poll"]),
                "chat": rng.choice([GROUP] * 4 + [OTHER_GROUP]),
                "delete_at": rng.choice([None, None, None, 99_999_999_999]),
            }
        )
    ids = []
    for r in spec:
        fmt = "gossip" if r["kind"] == "reply" else r["fmt"]
        r["fmt"] = fmt
        pid = h.seed(
            status=r["status"],
            kind=r["kind"],
            parent=1 if r["kind"] == "reply" else None,
            day=r["day"],
            chat=r["chat"],
            fmt=fmt,
            delete_at=r["delete_at"] if r["status"] in ("published", "pending") else None,
        )
        ids.append(pid)
    in_week = [r for r in spec if monday.isoformat() <= r["day"] <= sunday.isoformat()]
    want = independent_counts(in_week)
    assert sum(want) > 12
    s = next(s for s in schedule(sunday, sunday) if s.name == "digest")
    boot(h, s.ts - 3600)
    (post,) = asyncio.run(tick_at(h, s.ts))
    text = post["text"]
    assert (
        texts.DIGEST.format(gossip=want[0], confessions=want[1], polls=want[2], replies=want[3])
        in text
    )
    live = [
        (pid, r)
        for pid, r in zip(ids, spec, strict=True)
        if r in in_week
        and r["status"] == "published"
        and r["chat"] == GROUP
        and r["delete_at"] is None
    ]
    newest = sorted((pid for pid, _ in live), reverse=True)[:10]
    links = re.findall(r"№(\d+) (https://t\.me/c/\S+)", text)
    assert [int(n) for n, _ in links] == newest
    for n, link in links:
        assert link == f"https://t.me/c/{str(GROUP)[4:]}/{5000 + int(n)}"
    assert "reply_markup" not in post
    assert not re.search(r"[0-9a-f]{32}", text)


def test_digest_no_publications_is_skipped_but_claimed_and_never_retried(tmp_path):
    h = mk(tmp_path)
    sunday = date(2026, 12, 13)
    h.seed(chat=OTHER_GROUP, day="2026-12-09")  # only another chat
    h.seed(status="deleted", day="2026-12-09")
    h.seed(status="unknown", day="2026-12-10")
    h.seed(status="failed", day="2026-12-10")
    h.seed(day="2026-12-14")  # Monday after: next week
    h.seed(day="2026-12-06")  # Sunday before: previous week
    s = next(s for s in schedule(sunday, sunday) if s.name == "digest")
    boot(h, s.ts - 3600)

    async def go() -> None:
        for t in range(s.ts, s.ts + 3600, MIN):
            assert await tick_at(h, t) == []

    asyncio.run(go())
    assert h.session.n == 0


def test_digest_only_disappearing_posts_has_counts_and_no_links_section(tmp_path):
    h = mk(tmp_path)
    for _ in range(3):
        h.seed(day="2026-12-08", delete_at=99_999_999_999)
    s = next(s for s in schedule(date(2026, 12, 13), date(2026, 12, 13)) if s.name == "digest")
    boot(h, s.ts - 60)
    (post,) = asyncio.run(tick_at(h, s.ts))
    assert "Плітки: 3" in post["text"] and "https://" not in post["text"]
    assert texts.DIGEST_LINKS_HEADER not in post["text"]


def test_digest_more_than_ten_links_keeps_only_the_newest_ten(tmp_path):
    h = mk(tmp_path)
    ids = [h.seed(day="2026-12-09") for _ in range(25)]
    s = next(s for s in schedule(date(2026, 12, 13), date(2026, 12, 13)) if s.name == "digest")
    boot(h, s.ts - 60)
    (post,) = asyncio.run(tick_at(h, s.ts))
    assert re.findall(r"№(\d+) ", post["text"]) == [f"{i:03d}" for i in sorted(ids)[-10:][::-1]]
    assert "Плітки: 25" in post["text"]


def test_digest_in_a_non_supergroup_chat_has_counts_but_no_links(tmp_path):
    h = mk(tmp_path)
    h.seed(day="2026-12-09")
    h.set_group_chat(-555)
    h.seed(chat=-555, day="2026-12-09")
    s = next(s for s in schedule(date(2026, 12, 13), date(2026, 12, 13)) if s.name == "digest")
    boot(h, s.ts - 60)
    asyncio.run(tick_at(h, s.ts))
    (post,) = h.session.sent(-555)
    assert "Плітки: 1" in post["text"] and "https://" not in post["text"]


# ============================================================ questions (R71)
def test_questions_unique_plain_and_cycle_in_order_without_early_repeats(tmp_path):
    assert len(set(QUESTIONS)) == len(QUESTIONS) >= 28
    assert all(q and q == q.strip() and "<" not in q and len(q) < 400 for q in QUESTIONS)
    h = mk(tmp_path)
    first, last = date(2026, 12, 29), date(2027, 5, 1)  # year end, Feb 28 -> Mar 1, 31-day months
    start = local_ts(first)
    boot(h, start)
    runs: list[tuple[date, str]] = []

    async def go() -> None:
        d = first
        while d <= last:
            for post in await tick_at(h, local_ts(d, 12, 0)):
                runs.append((d, post["text"]))
            d += timedelta(days=1)

    asyncio.run(go())
    days = [d for d, _ in runs]
    assert all(d.toordinal() % 2 == 0 for d in days)
    assert all((b - a).days == 2 for a, b in zip(days, days[1:], strict=False))  # every second day
    assert len(days) == len(
        [d for d in range((last - first).days + 1) if (first.toordinal() + d) % 2 == 0]
    )
    picked = [t.removeprefix(texts.QUESTION_POST.format(question="")) for _, t in runs]
    assert all(p in QUESTIONS for p in picked)
    n = len(QUESTIONS)
    for i in range(len(picked) - n + 1):
        assert len(set(picked[i : i + n])) == n  # no repeat before a full cycle
    i0 = QUESTIONS.index(picked[0])
    assert picked == [QUESTIONS[(i0 + i) % n] for i in range(len(picked))]  # in order


def test_question_runs_only_at_twelve_local_before_and_after_dst(tmp_path):
    for day in (date(2026, 3, 28), date(2026, 3, 30), date(2026, 10, 24), date(2026, 10, 26)):
        h = mk(tmp_path, f"q{day}.db")
        boot(h, local_ts(day, 0, 0) - 3600)
        ts = local_ts(day, 12)
        got = asyncio.run(tick_at(h, ts - 60)) + asyncio.run(tick_at(h, ts))
        assert (len(got) == 1) == (day.toordinal() % 2 == 0), day
        h.db.close()


# ============================================================ confession night dependency (R72)
FRI, SAT = date(2026, 12, 4), date(2026, 12, 5)


def night_run(
    tmp_path: Path, name: str, offline: tuple[int, int] | None, first_start: int | None = None
):
    """Opening at Fri 21:00, closing Sat 00:00; the bot is offline in [a, b) minutes since 20:00."""
    h = mk(tmp_path, name)
    t0 = local_ts(FRI, 20, 0)
    boot(h, first_start if first_start is not None else t0)
    log = []

    async def go() -> None:
        restarted = offline is None
        for m in range(0, 6 * 60):
            ts = t0 + m * MIN
            if offline and offline[0] <= m < offline[1]:
                continue
            if offline and not restarted and m >= offline[1]:
                reopen(h)
                restarted = True
            for post in await tick_at(h, ts):
                log.append((m, kind_of(post["text"])))

    asyncio.run(go())
    return [e for e in log if e[1].startswith("night")]


@pytest.mark.parametrize(
    ("offline", "want"),
    [
        (None, [(60, "night_open"), (240, "night_close")]),
        ((30, 150), [(150, "night_open"), (240, "night_close")]),  # restart mid-night: made up
        ((30, 179), [(179, "night_open"), (240, "night_close")]),  # 22:59 is still inside
        ((30, 180), []),  # 23:00 exclusive: opening skipped, so closing is skipped too
        ((30, 235), []),  # offline past 23:00 and across midnight
        ((61, 300), [(60, "night_open")]),  # offline until 01:00: closing window is over
        ((61, 299), [(60, "night_open"), (299, "night_close")]),  # 00:59 still inside
        ((61, 241), [(60, "night_open"), (241, "night_close")]),
    ],
)
def test_opening_closing_dependency_across_midnight_restarts_and_offline(tmp_path, offline, want):
    # (60, "open") for offline starting after 21:00 means: sent at once, then offline
    got = night_run(tmp_path, "n.db", offline)
    assert got == [(m, k) for m, k in want]


def test_first_start_between_opening_and_closing_sends_neither(tmp_path):
    assert night_run(tmp_path, "n.db", None, first_start=local_ts(FRI, 22, 0)) == []


def test_closing_never_follows_an_opening_of_a_different_week(tmp_path):
    h = mk(tmp_path)
    w1_open, w2_close = local_ts(date(2026, 12, 4), 21), local_ts(date(2026, 12, 12), 0)
    boot(h, w1_open - 60)

    async def go() -> None:
        assert [kind_of(p["text"]) for p in await tick_at(h, w1_open)] == ["night_open"]
        assert await tick_at(h, w2_close) == []  # week 2 opening never happened

    asyncio.run(go())


def test_closing_is_not_sent_after_a_definitely_rejected_opening(tmp_path):
    """R72: the closing is sent only if the opening was. A rejected opening was not sent."""
    h = mk(tmp_path)
    from tests.test_qa_support import bad

    boot(h, local_ts(FRI, 20))
    h.session.fail_at(0, bad)

    async def go() -> list[dict]:
        await tick_at(h, local_ts(FRI, 21))
        return await tick_at(h, local_ts(SAT, 0))

    assert asyncio.run(go()) == []


def test_night_opening_has_deep_link_button_and_closing_has_none(tmp_path):
    h = mk(tmp_path)
    h.ctx.bot_username = "gossip_test_bot"
    boot(h, local_ts(FRI, 20))

    async def go() -> None:
        await tick_at(h, local_ts(FRI, 21))
        await tick_at(h, local_ts(SAT, 0))

    asyncio.run(go())
    opening, closing = h.group_posts()
    assert opening["reply_markup"]["inline_keyboard"] == [
        [
            {
                "text": texts.BTN_CONFESS,
                "url": f"https://t.me/gossip_test_bot?start=c_{h.group.token}",
            }
        ]
    ]
    assert "reply_markup" not in closing
    assert f"?start=c_{h.group.token}" in json.dumps(opening)


# ============================================================ wire payload (R74)
def test_wire_payload_plain_text_no_preview_only_url_button_even_with_html_default(wire):
    h = wire
    h.bot = Bot(
        "123456:TESTTOKEN", session=h.session, default=DefaultBotProperties(parse_mode="HTML")
    )
    slots = schedule(date(2026, 12, 4), date(2026, 12, 6))
    seed_week_rows(h, date(2026, 11, 30))
    boot(h, slots[0].ts - 600)

    async def go() -> None:
        for s in slots:
            await tick_at(h, s.ts)

    asyncio.run(go())
    forms = h.session.wire_of("SendMessage", GROUP)
    assert [kind_of(f["text"]) for f in forms] == [
        "question",
        "night_open",
        "night_close",
        "question",
        "digest",
    ][: len(forms)]
    assert len(forms) == 5
    for f in forms:
        assert "parse_mode" not in f and "entities" not in f
        assert json.loads(f["link_preview_options"]) == {"is_disabled": True}
        assert not {"reply_parameters", "reply_to_message_id", "message_thread_id"} & set(f)
        assert f["chat_id"] == str(GROUP)
        assert "TESTTOKEN" not in json.dumps(f)
    buttons = {
        kind_of(f["text"]): json.loads(f["reply_markup"]) for f in forms if "reply_markup" in f
    }
    assert buttons["question"] == {
        "inline_keyboard": [
            [
                {
                    "text": "✍️ Розповісти плітку",
                    "url": f"https://t.me/gossip_test_bot?start=g_{h.group.token}",
                }
            ]
        ]
    }
    assert buttons["night_open"]["inline_keyboard"][0][0]["url"].endswith(
        f"?start=c_{h.group.token}"
    )
    assert all(
        len(b["inline_keyboard"]) == 1 and len(b["inline_keyboard"][0]) == 1
        for b in buttons.values()
    )
    assert all(
        "callback_data" not in btn
        for b in buttons.values()
        for r in b["inline_keyboard"]
        for btn in r
    )
    assert "reply_markup" not in forms[2] and "reply_markup" not in forms[4]  # closing, digest


def test_bot_posts_are_not_publications_no_number_quota_owner_stats(tmp_path):
    h = mk(tmp_path)
    boot(h, local_ts(FRI, 20))
    before_rows = h.rows("SELECT * FROM publications")
    quota_before = h.rows("SELECT * FROM quota")

    async def go() -> None:
        for s in schedule(date(2026, 12, 4), date(2026, 12, 6)):
            await tick_at(h, s.ts)

    asyncio.run(go())
    assert len(h.group_posts()) >= 3
    assert h.rows("SELECT * FROM publications") == before_rows
    assert h.rows("SELECT * FROM quota") == quota_before
    assert h.rows("SELECT * FROM reports") == []
    assert all("№" not in p["text"] for p in h.group_posts())


# ============================================================ logs and database hygiene
def test_logs_and_bot_runs_carry_no_hash_id_token_or_content(tmp_path, logbuf):
    h = mk(tmp_path)
    for monday in (date(2026, 12, 7),):
        seed_week_rows(h, monday, 2)
    uid_marker = str(USER)
    slots = schedule(date(2026, 12, 7), date(2026, 12, 13))
    boot(h, slots[0].ts - 600)
    h.session.fail_at(2, FAULTS["boom"])
    h.session.fail_at(3, FAULTS["net"])

    async def go() -> None:
        for s in slots:
            try:
                await tick_at(h, s.ts)
            except asyncio.CancelledError:
                pass

    asyncio.run(go())
    out = logbuf.getvalue()
    assert "bot_post_sent" in out and "bot_post_failed" in out
    for banned in (
        "123456:TESTTOKEN",
        str(GROUP),
        str(abs(GROUP)),
        uid_marker,
        "SECRETMARK",
        "https://",
        "t.me",
        *QUESTIONS[:5],
    ):
        assert banned not in out
    assert not re.search(r"[0-9a-f]{20}", out)
    for line in out.splitlines():
        assert re.fullmatch(
            r".* INFO bot_post_(sent|failed|skipped)( (status|exc)=\w+){0,2}", line
        ), line
    values = [v for row in h.rows("SELECT job, period FROM bot_runs") for v in row]
    assert not [v for v in values if re.fullmatch(r"[0-9a-f]{16,}", v)]
    assert uid_marker not in " ".join(values)


# ============================================================ deep link ?start=c (R72)
async def say_start(h: QAHarness, uid: int = USER, payload: str = "c") -> None:
    await h.say(uid, f"/start {payload}")


def draft_of(h: QAHarness, uid: int = USER):
    return h.ctx.drafts._drafts.get(uid)


@pytest.mark.parametrize("before", ["none", "ask", "preview", "poll", "reply", "confession"])
def test_start_c_member_always_ends_in_a_fresh_confession_draft(qa, before):
    h = qa
    pub = h.seed(uid=OTHER)

    async def go() -> None:
        if before == "ask":
            await h.say(USER, texts.BTN_TELL)
        elif before == "preview":
            await h.draft("старий текст")
        elif before == "poll":
            await h.say(USER, "/poll")
        elif before == "reply":
            await h.say(USER, f"/start r_{pub}")
        elif before == "confession":
            await say_start(h)
        await say_start(h)

    h.run(go())
    d = draft_of(h)
    assert d and (d.format, d.kind, d.parent_id, d.state, d.content, d.ttl) == (
        "confession",
        "gossip",
        None,
        "ask",
        None,
        0,
    )
    assert h.last_texts().startswith(texts.PROMPT_CONFESS[:20])


def test_start_c_while_sending_is_refused_and_the_send_continues(qa):
    h = qa
    gate = asyncio.Event()
    h.session.script("SendMessage", gate, GROUP)

    async def go() -> None:
        await h.draft("секрет")
        task = asyncio.create_task(h.press(USER, f"dr:ok:{h.nonce()}"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert draft_of(h).state == "sending"
        await say_start(h)
        assert h.last_texts() == texts.ALREADY_PUBLISHING
        assert draft_of(h).state == "sending" and draft_of(h).format == "gossip"
        gate.set()
        await task

    h.run(go())
    assert len(h.group_posts()) == 1 and h.status_of(1) == "published"


def test_start_c_non_member_and_unavailable_membership_create_nothing(qa):
    h = qa
    outsider = 616161616

    async def go() -> None:
        await say_start(h, outsider)
        h.session.script("GetChatMember", RuntimeError("SECRETMARK"), GROUP)
        await say_start(h, USER)

    h.run(go())
    assert h.last_texts(outsider) == texts.NOT_MEMBER and draft_of(h, outsider) is None
    assert h.last_texts(USER) == texts.MEMBERSHIP_UNAVAILABLE and draft_of(h) is None
    assert h.group_posts() == [] and h.rows() == []


def test_start_c_left_member_loses_existing_draft_and_gets_no_confession(qa):
    h = qa

    async def go() -> None:
        await h.say(USER, texts.BTN_TELL)
        h.session.members.pop(USER)
        await say_start(h)

    h.run(go())
    assert draft_of(h) is None and h.last_texts() == texts.NOT_MEMBER


@pytest.mark.parametrize("payload", ["C", "cc", "c_1", "c ", "c%20", "c​", "c;g", "c1", "-c"])
def test_start_c_lookalikes_are_invalid_deep_links(qa, payload):
    h = qa
    h.run(h.say(USER, f"/start {payload}"))
    d = draft_of(h)
    assert d is None or d.format != "confession" or payload == "c "
    if payload != "c ":
        assert h.last_texts() == texts.DEEPLINK_INVALID


def test_confession_via_link_publishes_at_any_time_with_confession_format_and_owner(qa):
    h = qa
    h.clock.wall = local_ts(date(2026, 12, 8), 10)  # a Tuesday morning: not a confession night

    async def go() -> None:
        await say_start(h)
        await h.say(USER, "таємне")
        await h.press(USER, f"dr:ok:{h.nonce()}")

    h.run(go())
    (post,) = h.group_posts()
    assert post["text"].startswith(texts.render_confession(1, "таємне")[:20])
    status, fmt, owner = h.rows("SELECT status, format, owner_hash FROM publications")[0]
    assert (status, fmt) == ("published", "confession")
    assert owner == limits.owner_key(h.settings.secret, GROUP, 1, USER)


# ============================================================ release 1.1 fixes
@pytest.mark.parametrize(
    "opts",
    [
        ["Так", "Т​ак"],  # zero-width space
        ["Так", "ТАК"],
        ["Tak", "Ｔak"],  # fullwidth Latin
        ["Так", "Так⁠"],  # word joiner
        ["ﬁne", "FINE"],  # NFKC ligature + casefold
        ["Так", "Т­ак"],  # soft hyphen
    ],
)
def test_poll_options_equal_to_a_reader_are_duplicates(opts):
    from types import SimpleNamespace

    m = SimpleNamespace(text="Питання\n" + "\n".join(opts), forward_origin=None, poll=None)
    r = parse_poll(m)
    assert isinstance(r, Reject) and r.reason == texts.POLL_DUPLICATE


def test_poll_invisible_only_lines_are_blank_and_distinct_options_pass():
    from types import SimpleNamespace

    raw = "П?\n​\n⁠\nА\nБ"
    m = SimpleNamespace(text=raw, forward_origin=None, poll=None)
    r = parse_poll(m)
    assert isinstance(r, Content) and r.options == ("А", "Б")
    assert content.visible_key("​‍") == ""


def due_rows(h: QAHarness, n: int) -> list[int]:
    return [h.seed(delete_at=100, day="2026-12-01") for _ in range(n)]


def test_flood_wait_pauses_every_delete_until_retry_after_then_backs_off_120s(qa):
    h = qa
    ids = due_rows(h, 3)
    h.clock.wall = 10_000
    calls: list[int] = []
    orig = h.session.make_request

    async def spy(bot, method, timeout=None):  # noqa: ASYNC109
        if type(method).__name__ == "DeleteMessage":
            calls.append(method.message_id)
            if len(calls) == 1:
                raise TelegramRetryAfter(method=method, message="x", retry_after=30)
        return await orig(bot, method, timeout)

    h.session.make_request = spy

    async def go() -> None:
        await handlers.ttl_tick(h.ctx, h.bot)
        assert calls == [5000 + ids[0]] and h.rt.flood_until == h.clock.mono + 30
        await handlers.ttl_tick(h.ctx, h.bot)  # still flooded
        h.clock.advance(29)
        await handlers.ttl_tick(h.ctx, h.bot)
        assert len(calls) == 1
        h.clock.advance(2)  # flood over: healthy rows first, the failed one waits 120 s
        await handlers.ttl_tick(h.ctx, h.bot)
        assert calls[1:] == [5000 + ids[1], 5000 + ids[2]]
        h.clock.advance(60)
        await handlers.ttl_tick(h.ctx, h.bot)
        assert len(calls) == 3
        h.clock.advance(61)  # 123 s after the failure: retried
        await handlers.ttl_tick(h.ctx, h.bot)
        assert calls[3:] == [5000 + ids[0]]

    h.run(go())
    assert {h.status_of(i) for i in ids} == {"deleted"}


def test_cant_delete_failures_retry_at_120_then_240_seconds(qa):
    h = qa
    (pid,) = due_rows(h, 1)
    calls = []
    orig = h.session.make_request

    async def spy(bot, method, timeout=None):  # noqa: ASYNC109
        if type(method).__name__ == "DeleteMessage":
            calls.append(h.clock.mono)
            raise TelegramBadRequest(method=method, message="Bad Request: message can't be deleted")
        return await orig(bot, method, timeout)

    h.session.make_request = spy

    async def go() -> None:
        for _ in range(500):
            await handlers.ttl_tick(h.ctx, h.bot)
            h.clock.advance(5)

    h.run(go())
    gaps = [b - a for a, b in zip(calls, calls[1:], strict=False)]
    assert gaps[:2] == [120.0, 240.0] and all(g >= 120 for g in gaps)
    assert h.status_of(pid) == "published"


# ============================================================ mutation checks (4 guards)
def scenario_at_most_once(h: QAHarness) -> int:
    s = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == "question")
    boot(h, s.ts - 600)

    async def go() -> None:
        for i, t in enumerate(range(s.ts, s.ts + 3600, MIN)):
            if i == 20:
                reopen(h)
            await tick_at(h, t)
        await asyncio.gather(*(jobs.tick(h.ctx, h.bot) for _ in range(2)))

    asyncio.run(go())
    return len(h.group_posts())


def scenario_late_opening(h: QAHarness) -> int:
    boot(h, local_ts(FRI, 20))
    return len(asyncio.run(tick_at(h, local_ts(FRI, 23, 30))))  # 30 min past the 23:00 limit


def scenario_closing_without_opening(h: QAHarness) -> int:
    boot(h, local_ts(FRI, 20))
    return len(asyncio.run(tick_at(h, local_ts(SAT, 0, 5))))


def scenario_first_start_after_run(h: QAHarness) -> int:
    s = next(s for s in schedule(date(2026, 12, 1), date(2026, 12, 14)) if s.name == "question")
    boot(h, s.ts + 5 * MIN)
    return len(asyncio.run(tick_at(h, s.ts + 6 * MIN)))


def test_mutation_claim_before_send_guard_is_detected(tmp_path, monkeypatch):
    assert scenario_at_most_once(mk(tmp_path, "a.db")) == 1
    monkeypatch.setattr(GroupDB, "claim_run", lambda self, job, period, needs=None: True)
    assert scenario_at_most_once(mk(tmp_path, "b.db")) > 1


def test_mutation_grace_window_guard_is_detected(tmp_path, monkeypatch):
    assert scenario_late_opening(mk(tmp_path, "a.db")) == 0
    wide = tuple(dataclasses.replace(j, grace=timedelta(days=3)) for j in jobs.JOBS)
    monkeypatch.setattr(jobs, "JOBS", wide)
    assert scenario_late_opening(mk(tmp_path, "b.db")) == 1


def test_mutation_opening_dependency_guard_is_detected(tmp_path, monkeypatch):
    assert scenario_closing_without_opening(mk(tmp_path, "a.db")) == 0
    free = tuple(dataclasses.replace(j, needs=None) for j in jobs.JOBS)
    monkeypatch.setattr(jobs, "JOBS", free)
    assert scenario_closing_without_opening(mk(tmp_path, "b.db")) == 1


def test_mutation_first_start_baseline_guard_is_detected(tmp_path, monkeypatch):
    assert scenario_first_start_after_run(mk(tmp_path, "a.db")) == 0
    monkeypatch.setattr(
        GroupDB, "put_run_if_absent", lambda self, job, period: GroupDB.drop_run(self, job)
    )
    # no baseline row at all: the tick must skip (fail closed), which is also safe
    assert scenario_first_start_after_run(mk(tmp_path, "b.db")) == 0
    monkeypatch.undo()
    real = GroupDB.put_run_if_absent
    monkeypatch.setattr(
        GroupDB, "put_run_if_absent", lambda self, job, period: real(self, job, "0")
    )
    assert scenario_first_start_after_run(mk(tmp_path, "c.db")) == 1
