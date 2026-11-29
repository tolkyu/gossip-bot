"""Regression tests for the audit fixes (throttle, render failure, moderation rights, ...)."""

import sqlite3

import pytest

from bot import db as db_module
from bot import limits, texts
from bot.limits import Throttle
from tests.conftest import OTHER, USER

ADMIN = 777000111


# --- A: throttle -------------------------------------------------------------------------------
def test_throttle_burst_then_refill_one_per_second():
    t = Throttle()
    assert all(t.allow(1, 100.0) for _ in range(20))
    assert not t.allow(1, 100.0)
    assert not t.allow(1, 100.5)
    assert t.allow(1, 101.0) and not t.allow(1, 101.0)
    assert t.allow(2, 100.0)  # other users are independent


def test_throttle_is_bounded_and_prunes_refilled_buckets():
    t = Throttle(capacity=2, refill=1.0, max_entries=5)
    for uid in range(5):
        t.allow(uid, 0.0)
    t.allow(99, 10.0)  # everyone refilled: pruned, not grown
    assert len(t) == 1
    for uid in range(200):
        t.allow(uid, 20.0)
    assert len(t) <= 5


def test_throttle_eviction_cannot_cheaply_reset_a_drained_bucket():
    t = Throttle(capacity=3, refill=0.001, max_entries=3)
    for _ in range(3):
        assert t.allow(1, 0.0)
    assert not t.allow(1, 0.0)
    for victim in (10, 11, 12, 13, 14):  # churn from other users
        t.allow(victim, 0.0)
    assert not t.allow(1, 0.0)  # the drained bucket survived the churn


def test_updates_over_budget_are_dropped_before_any_api_call(h):
    h.ctx.throttle = Throttle(capacity=3, refill=1.0)
    for _ in range(3):
        h.run(h.say(USER, "/help"))
    calls = len(h.session.calls)
    for _ in range(5):
        h.run(h.say(USER, "/help"))
        h.run(h.press(USER, "my:0"))
    assert len(h.session.calls) == calls  # nothing at all: no getChatMember, no reply
    h.run(h.say(OTHER, "/help"))
    assert len(h.session.calls) > calls
    h.clock.advance(1)
    h.run(h.say(USER, "/help"))
    assert len(h.session.calls) > calls + 1


def test_admins_are_not_exempt_from_throttle(h):
    h.make_admin(ADMIN)
    h.ctx.throttle = Throttle(capacity=1, refill=0.001)
    h.run(h.say(ADMIN, "/moderation"))
    n = len(h.session.calls)
    h.run(h.say(ADMIN, "/moderation"))
    assert len(h.session.calls) == n


# --- B: render/buttons failure after reserve ---------------------------------------------------
def test_render_failure_after_reserve_releases_and_returns_to_preview(h, monkeypatch):
    from bot import publish

    h.run(h.draft())
    nonce = h.nonce()

    def boom(*a, **k):
        raise RuntimeError("render")

    monkeypatch.setattr(publish, "group_buttons", boom)
    with pytest.raises(RuntimeError):
        h.run(publish.confirm_publish(h.ctx, h.bot, h.ctx.drafts.get(USER), USER))
    assert h.ctx.drafts.get(USER).state == "preview"
    assert h.rows("SELECT status, owner_hash FROM publications") == [("failed", None)]
    assert h.rows("SELECT count(*) FROM quota") == [(0,)]
    assert not h.group_posts()
    monkeypatch.undo()
    h.run(h.press(USER, f"dr:ok:{nonce}"))  # same draft publishes, no cooldown left behind
    assert [r[0] for r in h.rows("SELECT status FROM publications ORDER BY id")] == [
        "failed",
        "published",
    ]


# --- C: moderation delete needs the delete right -----------------------------------------------
def _open_report(h, pub):
    with h.db.tx() as conn:
        conn.execute("INSERT INTO reports VALUES (?, ?, 'open')", (pub, "d" * 64))


def test_admin_without_delete_right_cannot_delete_but_can_dismiss(h):
    pub = h.seed(USER)
    h.make_admin(ADMIN)
    h.session.members[ADMIN] = "admin_nodel"
    _open_report(h, pub)
    h.run(h.press(ADMIN, f"mo:d:{pub}"))
    assert h.status_of(pub) == "published"
    assert not any(name == "DeleteMessage" for name, _ in h.session.calls)
    alerts = [p["text"] for p in h.session.sent(method="AnswerCallbackQuery") if p.get("text")]
    assert alerts[-1] == texts.MOD_NO_DELETE_RIGHT_ALERT
    h.run(h.say(ADMIN, "/moderation"))
    assert h.dms(ADMIN)
    h.run(h.press(ADMIN, f"mo:x:{pub}"))
    assert h.last_texts(ADMIN) == texts.MOD_DISMISSED.format(number=pub)


@pytest.mark.parametrize("status", ["creator", "admin_del"])
def test_creator_and_deleting_admin_can_moderate_delete(h, status):
    pub = h.seed(USER)
    h.make_admin(ADMIN)
    h.session.members[ADMIN] = status
    _open_report(h, pub)
    h.run(h.press(ADMIN, f"mo:d:{pub}"))
    assert h.status_of(pub) == "deleted"


# --- D: Database closes the connection when a PRAGMA fails -------------------------------------
def test_database_closes_connection_if_pragma_fails(tmp_path, monkeypatch):
    holder = []
    real = sqlite3.connect

    class Wrapper:
        def __init__(self, conn):
            self.conn = conn
            self.closed = False

        def execute(self, sql, *a):
            if "journal_mode" in sql:
                raise sqlite3.OperationalError("boom")
            return self.conn.execute(sql, *a)

        def close(self):
            self.closed = True
            self.conn.close()

    def fake_connect(*a, **k):
        holder.append(Wrapper(real(*a, **k)))
        return holder[-1]

    monkeypatch.setattr(db_module.sqlite3, "connect", fake_connect)
    with pytest.raises(sqlite3.OperationalError):
        db_module.Database(str(tmp_path / "p.db"))
    assert holder[0].closed


# --- F: /moderation says when more than the cap are open ---------------------------------------
def test_moderation_says_when_more_than_ten_are_open(h):
    h.make_admin(ADMIN)
    for _ in range(12):
        _open_report(h, h.seed(USER))
    h.run(h.say(ADMIN, "/moderation"))
    blob = "\n".join(p["text"] for p in h.dms(ADMIN))
    assert texts.MOD_MORE.format(shown=10, total=12) in blob
    assert blob.count(texts.MOD_COUNT.format(count=1)) == 10


def test_help_parts_fit_and_show_limits(h):
    assert all(len(p) < 900 for p in texts.HELP_PARTS)
    h.run(h.say(USER, texts.BTN_HELP))
    blob = "\n".join(p["text"] for p in h.dms())
    assert "{" not in blob and str(h.settings.daily_limit) in blob
    assert limits.REPORT_DAILY_LIMIT > 0
