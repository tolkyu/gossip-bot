# ruff: noqa: F811
"""QA: spec extras, in-flight (SENDING) refusal and a seeded random concurrency fuzz."""

from __future__ import annotations

import ast
import asyncio
import random
import re
from pathlib import Path

import pytest

from bot import limits, texts
from tests.conftest import GROUP, OTHER, USER
from tests.test_qa_faults import feed_safely
from tests.test_qa_support import FAULTS, QAHarness, qa  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
ADMIN = 777000111


# ---------------------------------------------------------------- R9 / R10 / R31 / R42
def test_menu_has_exactly_the_six_specified_buttons(qa):
    h = qa
    h.run(h.say(USER, "/start"))
    kb = h.dms()[-1]["reply_markup"]["keyboard"]
    labels = [b["text"] for row in kb for b in row]
    assert labels == [
        "💋 Розповісти плітку",
        "📝 Мої плітки",
        "🕯 Зізнатися",
        "🗳 Опитування",
        "📊 Статистика",
        "ℹ️ Як це працює",
        "👥 Мої групи",
    ]  # R9 amended by R64/R65 (release 1.1) and R83 (release 2.0)


def test_help_covers_required_topics(qa):
    """R10: anonymity model, rules, limits, plain @mentions/URLs stay in text, how to report."""
    h = qa
    h.run(h.say(USER, texts.BTN_HELP))
    help_text = "\n".join(p["text"] for p in h.dms()).lower()
    assert "hmac" in help_text and "правила" in help_text and "скарг" in help_text
    assert "ліміт" in help_text or "хвилин" in help_text or "на день" in help_text, "limits"
    assert "@" in help_text or "посилан" in help_text, "plain @mentions/URLs note"


def test_my_list_shows_the_kind_of_each_publication(qa):
    """R31: number, date, KIND, link and delete button."""
    h = qa
    parent = h.seed(uid=OTHER)
    reply = h.seed(uid=USER, kind="reply", parent=parent)
    gossip = h.seed(uid=USER)
    h.run(h.say(USER, texts.BTN_MY))
    items = h.dms()[-1]["text"].split("\n\n")
    by_number = {int(m.group(1)): item for item in items if (m := re.match(r"№(\d+)", item))}
    assert "відпов" in by_number[reply].lower()
    assert "відпов" not in by_number[gossip].lower()


def test_no_user_facing_cyrillic_outside_texts_module():
    for path in (ROOT / "bot").glob("*.py"):
        if path.name in ("texts.py", "questions.py"):  # questions.py: approved copy file (R71)
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) not in docstrings:
                    assert not re.search("[Ѐ-ӿ]", node.value), (path.name, node.value)


def test_secrets_and_databases_are_git_ignored():
    ignore = (ROOT / ".gitignore").read_text()
    for pattern in (".env", "*.db", "*.db-*"):
        assert pattern in ignore.splitlines()


def test_my_list_scales_linearly_with_group_history(qa):
    """owned_rows recomputes an HMAC per published row (D16); keep the event loop responsive."""
    import time

    h = qa
    h.insert_many(
        [
            {
                "number": i,
                "chat_id": GROUP,
                "kind": "gossip",
                "status": "published",
                "day": "2026-01-01",
                "owner_hash": f"{i:064x}",
                "message_id": i,
            }
            for i in range(1, 20001)
        ]
    )
    start = time.perf_counter()
    h.run(h.say(USER, texts.BTN_MY))
    assert time.perf_counter() - start < 1.5


# ---------------------------------------------------------------- in-flight refusal (D21)
async def in_flight(h: QAHarness) -> None:
    """Spin until the group send is blocked on the gate."""
    for _ in range(500):
        if any(n == "SendMessage" and p.get("chat_id") == GROUP for n, p in h.session.calls):
            return
        await asyncio.sleep(0)
    raise AssertionError("publication never reached the group send")


def test_everything_is_refused_while_a_publication_is_in_flight(qa):
    h = qa
    h.run(h.draft("flight"))
    nonce = h.nonce()
    gate = asyncio.Event()
    h.session.script("SendMessage", gate, chat_id=GROUP)

    async def go():
        publishing = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        await in_flight(h)
        before = len(h.dms())
        for text in ("/start", "/start g", "/cancel", texts.BTN_TELL, texts.BTN_MY, "more text"):
            await h.say(USER, text)
        await h.photo(USER, "x")
        for action in ("ok", "ed", "cx"):
            await h.press(USER, f"dr:{action}:{nonce}")
        refused = h.dms()[before:]
        assert refused and all(
            p["text"] in {texts.ALREADY_PUBLISHING, texts.NOT_MEMBER} for p in refused
        ), [p["text"] for p in refused]
        assert h.drafts_in("sending") == [USER]
        gate.set()
        await publishing

    h.run(go())
    assert h.count("published") == 1 and len(h.session.sent(GROUP)) == 1
    assert h.ctx.drafts.get(USER) is None


def test_membership_lost_during_flight_does_not_unpublish_or_strand(qa):
    h = qa
    h.run(h.draft("flight"))
    nonce = h.nonce()
    gate = asyncio.Event()
    h.session.script("SendMessage", gate, chat_id=GROUP)

    async def go():
        publishing = asyncio.create_task(h.press(USER, f"dr:ok:{nonce}"))
        await in_flight(h)
        h.session.members[USER] = "left"
        await h.say(USER, "/start")
        gate.set()
        await publishing

    h.run(go())
    assert h.count("published") == 1 and h.drafts_in("sending") == []


# ---------------------------------------------------------------- random concurrency fuzz
def actions(h: QAHarness, rnd: random.Random, uid: int):
    n = lambda: safe_nonce_for(h, uid)  # noqa: E731
    pub = lambda: rnd.randint(1, 8)  # noqa: E731
    return [
        lambda: h.say(uid, texts.BTN_TELL),
        lambda: h.say(uid, f"gossip {rnd.random()}"),
        lambda: h.say(uid, "/start"),
        lambda: h.say(uid, "/start g"),
        lambda: h.say(uid, f"/start r_{pub()}"),
        lambda: h.say(uid, f"/start p_{pub()}"),
        lambda: h.say(uid, "/cancel"),
        lambda: h.say(uid, texts.BTN_MY),
        lambda: h.say(uid, texts.BTN_STATS),
        lambda: h.photo(uid, "cap"),
        lambda: h.video(uid),
        lambda: h.press(uid, f"dr:ok:{n()}"),
        lambda: h.press(uid, f"dr:ok:{n()}"),
        lambda: h.press(uid, f"dr:ok:{n()}"),
        lambda: h.press(uid, f"dr:ed:{n()}"),
        lambda: h.press(uid, f"dr:cx:{n()}"),
        lambda: h.press(uid, "dr:ok:deadbeef"),
        lambda: h.press(uid, f"dl:{pub()}"),
        lambda: h.press(uid, f"dy:{pub()}"),
        lambda: h.press(uid, f"rp:{pub()}"),
        lambda: h.press(uid, f"mo:d:{pub()}"),
        lambda: h.press(uid, f"mo:x:{pub()}"),
        lambda: h.press(uid, "my:0"),
        lambda: h.say(uid, "/moderation"),
        lambda: flap(h, rnd, uid),
        lambda: tick(h, rnd),
    ]


def safe_nonce_for(h: QAHarness, uid: int) -> str:
    try:
        return h.nonce(uid)
    except AssertionError:
        return "00000000"


async def flap(h: QAHarness, rnd: random.Random, uid: int) -> None:
    if uid != ADMIN:
        h.session.members[uid] = rnd.choice(["member", "member", "left", "kicked", "restricted_in"])


async def tick(h: QAHarness, rnd: random.Random) -> None:
    h.clock.advance(rnd.choice([1, 20, 61, 400, 901]))


@pytest.mark.parametrize("seed", range(60))
def test_random_concurrent_flows_keep_global_invariants(tmp_path, seed):
    rnd = random.Random(seed)
    h = QAHarness(tmp_path / "fuzz.db")
    users = [USER, OTHER, 31, 32, ADMIN]
    for u in users:
        h.session.members[u] = "member"
    h.make_admin(ADMIN)
    for owner in (USER, OTHER, 31, USER):
        h.seed(uid=owner)
    seeded = 4
    h.session.yields = rnd.randint(0, 3)
    for _ in range(rnd.randint(0, 8)):
        h.session.fail_at(rnd.randrange(0, 250), FAULTS[rnd.choice(sorted(FAULTS))])
    start_mono = h.clock.mono

    async def actor(uid: int) -> None:
        pool = actions(h, rnd, uid)
        for _ in range(rnd.randint(6, 14)):
            await feed_safely(rnd.choice(pool)())
            await asyncio.sleep(0)

    async def everyone() -> None:
        await asyncio.gather(*(actor(u) for u in users))

    h.run(everyone())
    assert h.count("pending") == 0, f"seed {seed}: pending row"
    assert h.drafts_in("sending") == [], f"seed {seed}: SENDING stuck"
    delivered = sum(
        1 for n, c in h.session.ok if n in {"SendMessage", "SendPhoto", "SendVideo"} and c == GROUP
    )
    rows = h.rows("SELECT id, status, owner_hash FROM publications WHERE id > ?", seeded)
    live = [r for r in rows if r[1] in {"published", "deleted"}]
    assert len(live) == delivered, f"seed {seed}: rows {len(live)} != delivered posts {delivered}"
    s = h.settings
    elapsed = h.clock.mono - start_mono
    for uid in users:
        mine = [
            r for r in rows if r[1] == "published"
            and r[2] == limits.owner_key(s.secret, GROUP, r[0], uid)
        ]  # fmt: skip
        assert len(mine) <= int(elapsed // s.rate_limit) + 1, f"seed {seed}: cooldown bypass"
        assert len(mine) <= s.daily_limit * (int(elapsed // 86400) + 2)
    assert (
        h.rows(
            "SELECT count(*) FROM publications WHERE status!='published' AND owner_hash IS NOT NULL"
        )[0][0]
        == 0
    )
    dup = h.rows(
        "SELECT chat_id, message_id, count(*) FROM publications "
        "WHERE message_id IS NOT NULL GROUP BY 1,2 HAVING count(*)>1"
    )
    assert dup == []
    for uid in users:  # every user can still reach the menu afterwards
        h.session.members[uid] = "member"
        h.run(feed_safely(h.say(uid, "/start")))
        assert h.dms(uid)[-1]["text"] != texts.ALREADY_PUBLISHING
