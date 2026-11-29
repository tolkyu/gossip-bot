# ruff: noqa: F811
"""QA: mutation checks. Each critical guard is disabled by monkeypatching (bot/ is never edited)
in a child pytest process and the targeted QA test file must then FAIL, proving the suite would
catch the guard's removal. The same module doubles as the child's pytest plugin."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


async def _always_true(*args, **kwargs):
    return True


async def _fail_open(*args, **kwargs):
    from bot import access

    try:
        return await _ORIG_MEMBERSHIP(*args, **kwargs)
    except access.MembershipUnavailable:
        return True


_ORIG_MEMBERSHIP = None


def _m_membership(mp):
    from bot import publish

    mp.setattr(publish, "membership", _always_true)


def _m_ownership(mp):
    from bot import mine

    mp.setattr(mine, "owns", lambda *a, **k: True)


def _m_nonce(mp):
    from bot import drafts

    mp.setattr(drafts.secrets, "token_hex", lambda n=8: "0" * (2 * n))


def _m_cooldown(mp):
    from bot import limits

    mp.setattr(limits.Cooldowns, "remaining", lambda *a, **k: 0)


def _m_admin(mp):
    from bot import access

    mp.setattr(access, "is_admin", _always_true)


def _m_ambiguous(mp):
    from bot import publish

    mp.setattr(publish, "is_definite", lambda exc: True)


def _m_regex(mp):
    from bot import access

    mp.setattr(access, "START_RE", re.compile(r".*", re.S))


def _m_no_refund(mp):
    from bot import limits

    def broken(ctx, res):
        with ctx.db.tx() as conn:
            conn.execute(
                "UPDATE publications SET status='failed', owner_hash=NULL WHERE id=?", (res.pub_id,)
            )

    mp.setattr(limits, "finalize_failed", broken)


def _m_report_limit(mp):
    from bot import limits

    mp.setattr(limits, "REPORT_DAILY_LIMIT", 10**6)


def _m_fail_open(mp):
    global _ORIG_MEMBERSHIP
    from bot import access, publish

    _ORIG_MEMBERSHIP = access.membership
    mp.setattr(access, "membership", _fail_open)
    mp.setattr(publish, "membership", _fail_open)


def _m_scrub(mp):
    from bot import logs

    mp.setattr(logs.ScrubFilter, "filter", lambda self, record: True)


def _m_previews(mp):
    from aiogram.types import LinkPreviewOptions

    from bot import publish, ui

    on = LinkPreviewOptions(is_disabled=False)
    mp.setattr(ui, "NO_PREVIEW", on)
    mp.setattr(publish, "NO_PREVIEW", on)


def _m_private_only(mp):
    from bot import handlers

    mp.setattr(handlers, "_private_message", lambda msg: msg.from_user is not None)


def _m_sending_claim(mp):
    from bot import drafts, limits

    mp.setattr(drafts, "SENDING", drafts.PREVIEW)
    mp.setattr(limits.Cooldowns, "remaining", lambda *a, **k: 0)


def _m_ttl(mp):
    from bot import drafts

    mp.setattr(drafts.DraftStore, "sweep", lambda self: 0)


# name -> (patch, QA test file that must detect it)
MUTATIONS = {
    "publish_membership_recheck": (_m_membership, "tests/test_qa_flows.py"),
    "membership_fail_open": (_m_fail_open, "tests/test_qa_flows.py"),
    "ownership_check": (_m_ownership, "tests/test_qa_flows.py"),
    "draft_nonce": (_m_nonce, "tests/test_qa_flows.py"),
    "admin_recheck": (_m_admin, "tests/test_qa_flows.py"),
    "deeplink_regex": (_m_regex, "tests/test_qa_flows.py"),
    "private_chat_only": (_m_private_only, "tests/test_qa_flows.py"),
    "link_previews_disabled": (_m_previews, "tests/test_qa_flows.py"),
    "report_daily_limit": (_m_report_limit, "tests/test_qa_flows.py"),
    "draft_ttl_sweep": (_m_ttl, "tests/test_qa_flows.py"),
    "cooldown": (_m_cooldown, "tests/test_qa_limits.py"),
    "ambiguous_vs_definite": (_m_ambiguous, "tests/test_qa_faults.py"),
    "quota_refund": (_m_no_refund, "tests/test_qa_faults.py"),
    "double_tap_claim": (_m_sending_claim, "tests/test_qa_faults.py"),
    "log_scrub_filter": (_m_scrub, "tests/test_qa_persist.py"),
}


def pytest_configure(config):
    """Child-process hook: active only when loaded with ``-p tests.test_qa_mutation``."""
    name = os.environ.get("QA_MUTATION")
    if name:
        config._qa_mp = pytest.MonkeyPatch()
        MUTATIONS[name][0](config._qa_mp)


_BASELINE: dict[str, list[str]] = {}


def run_child(
    target: str, mutation: str | None, deselect: list[str]
) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": str(ROOT)}
    env.pop("QA_MUTATION", None)
    cmd = [sys.executable, "-m", "pytest", target, "-q", "-p", "no:cacheprovider", "-rf"]
    cmd += ["--tb=no"] + [f"--deselect={node}" for node in deselect]
    if mutation:
        env["QA_MUTATION"] = mutation
        cmd += ["-x", "-p", "tests.test_qa_mutation"]
    return subprocess.run(
        cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=300, check=False
    )


def failed_ids(child: subprocess.CompletedProcess) -> list[str]:
    return re.findall(r"^FAILED (\S+)", child.stdout, re.M)


def baseline(target: str) -> list[str]:
    """Tests that already fail WITHOUT any mutation (real defects); they must not count."""
    if target not in _BASELINE:
        child = run_child(target, None, [])
        assert "error" not in child.stdout.lower().split("passed")[-1], child.stdout[-500:]
        _BASELINE[target] = failed_ids(child)
    return _BASELINE[target]


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_suite_detects_removal_of_guard(name):
    target = MUTATIONS[name][1]
    known = baseline(target)
    child = run_child(target, name, known)
    new_failures = failed_ids(child)
    assert child.returncode == 1 and new_failures, (
        f"mutation {name!r} SURVIVED (pre-existing failures excluded: {known}): "
        f"{child.stdout[-800:]}"
    )
    assert not set(new_failures) & set(known)
