"""Connections, selection and links with several groups (R81-R84, D31, D35 B1/B2).

Everything goes through the real Dispatcher with the Telegram session mocked.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bot import access, drafts, groups, selection, texts
from tests.conftest import USER
from tests.multi import Multi

EVIL = 616161616


@pytest.fixture
def m(tmp_path):
    harness = Multi(tmp_path / "m.db")
    yield harness
    harness.db.conn.close()


def connect(m: Multi, uid: int, *indexes: int) -> None:
    """Membership plus a connection record, as if the user had opened those groups' links."""
    m.member(uid, *indexes)
    for i in indexes:
        selection.remember(m.ctx, m.groups[i], uid)


def last(m: Multi, uid: int = USER) -> dict:
    return m.dms(uid)[-1]


# ----------------------------------------------------------------------------- one group
def test_a_single_group_is_selected_silently_and_costs_one_call_per_action(m):
    m.member(USER, 0)

    async def go() -> list[int]:
        await m.say(USER, "/menu")
        marks = []
        for text in (texts.BTN_STATS, texts.BTN_MY, "/rules"):
            before = m.mark()
            await m.say(USER, text)
            marks.append(len(m.probes(before)))
        return marks

    assert m.run(go()) == [1, 1, 1]
    assert not any("sg:" in str(p.get("reply_markup")) for p in m.dms())
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(0)


def test_the_first_action_of_a_single_group_user_verifies_exactly_one_group(m):
    m.member(USER, 0)
    before = m.mark()
    m.run(m.say(USER, texts.BTN_STATS))
    assert m.probes(before) == [m.chat(0)]


# ------------------------------------------------------------------------- several groups
def test_two_verified_groups_without_selection_ask_and_start_nothing(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, texts.BTN_TELL)

    m.run(go())
    ask = last(m)
    assert ask["text"] == texts.GROUPS_ASK
    assert m.buttons(ask) == [f"sg:{m.tok(0)}", f"sg:{m.tok(1)}"]
    assert all("додана" in label for label in m.labels(ask))  # B2: title and date
    assert m.ctx.drafts.get(USER) is None
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) is None


def test_choosing_a_group_selects_it_and_the_next_prompt_names_it(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 1)
        await m.say(USER, texts.BTN_TELL)

    m.run(go())
    assert "«Бета» (додана 30.11.2026, код " in last(m)["text"]
    assert m.ctx.drafts.get(USER).group_id == m.gid(1)


def test_the_legacy_group_is_always_a_candidate_even_when_records_exist_elsewhere(m):
    m.member(USER, 0, 1)
    selection.remember(m.ctx, m.groups[1], USER)  # a record for B only
    before = m.mark()
    m.run(m.say(USER, "/menu"))
    assert m.chat(0) in m.probes(before)  # verified live although it has no record
    assert m.buttons(last(m)) == [f"sg:{m.tok(0)}", f"sg:{m.tok(1)}"]


def test_a_legacy_non_member_with_one_record_is_selected_silently(m):
    m.member(USER, 1)
    selection.remember(m.ctx, m.groups[1], USER)
    before = m.mark()
    m.run(m.say(USER, "/menu"))
    assert m.probes(before) == [m.chat(0), m.chat(1)]
    assert last(m)["text"] == texts.MENU_TEXT
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(1)


def test_lookalike_groups_are_told_apart_by_date_and_code(m):
    a = m.add_group("Альфа", status="active")  # an attacker group with the legacy group's title
    b = m.add_group("Альфа", status="active")
    with m.db.tx() as conn:
        conn.execute(
            "UPDATE groups SET registered='2026-11-01' WHERE id IN (?, ?)", (m.gid(a), m.gid(b))
        )
    connect(m, USER, 0, a, b)
    m.run(m.say(USER, "/groups"))
    labels = m.labels(last(m))
    assert len(labels) == 3 and len(set(labels)) == 3
    assert any("30.11.2026" in label and "#" not in label for label in labels)
    # D37-1: the stable short code tells look-alikes apart; no " #n" suffix is needed any more
    twins = [label for label in labels if "01.11.2026" in label]
    assert len(twins) == 2 and all("#" not in label and ", код " in label for label in twins)


def test_start_without_a_payload_asks_too(m):
    connect(m, USER, 0, 1)
    m.run(m.say(USER, "/start"))
    assert last(m)["text"] == texts.GROUPS_ASK


# -------------------------------------------------------------------------- B1 scenarios
def test_a_link_to_another_group_asks_first_and_the_current_draft_survives(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.pick(USER, 0) if False else None
        await m.say(USER, "/menu")
        await m.pick(USER, 0)
        await m.draft("для альфи")
        await m.link(USER, "g", 1)

    m.run(go())
    ask = last(m)
    assert "«Бета»" in ask["text"] and f"sg:{m.tok(1)}" in m.buttons(ask)
    draft = m.ctx.drafts.get(USER)
    assert draft.state == drafts.PREVIEW and draft.group_id == m.gid(0)
    m.run(m.press(USER, f"dr:ok:{m.nonce()}"))
    assert m.pubs(0) == 1 and m.pubs(1) == 0 and len(m.posts(0)) == 1 and not m.posts(1)


def test_confirming_the_link_discards_the_old_draft_once_and_starts_in_the_new_group(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 0)
        await m.draft("для альфи")
        await m.link(USER, "g", 1)
        await m.pick(USER, 1)

    m.run(go())
    tail = [p["text"] for p in m.dms()[-2:]]
    assert tail[0] == texts.DRAFT_DISCARDED
    assert "Тепер ти в групі «Бета»" in tail[1]
    assert sum(p["text"] == texts.DRAFT_DISCARDED for p in m.dms()) == 1
    assert m.ctx.drafts.get(USER).group_id == m.gid(1)
    assert m.ctx.drafts.get(USER).state == drafts.ASK


def test_the_confirmation_is_for_the_group_it_names_not_for_any_other(m):
    connect(m, USER, 0, 1, 2)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 0)
        await m.link(USER, "g", 1)  # asks for B
        await m.pick(USER, 2)  # presses C instead: only C is selected, no draft from the link

    m.run(go())
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(2)
    assert m.ctx.drafts.get(USER) is None


def test_the_selection_changing_between_preview_and_publish_cannot_redirect_the_post(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 0)
        await m.draft("для альфи")
        m.ctx.sessions.select(USER, m.gid(1), m.ctx.mono())  # forced: the worst case
        await m.press(USER, f"dr:ok:{m.nonce()}")

    m.run(go())
    assert m.pubs(0) == 1 and m.pubs(1) == 0
    assert len(m.posts(0)) == 1 and not m.posts(1)
    assert "«Альфа»" in last(m)["text"]  # the result names the group it went to


def test_a_second_group_joined_later_never_switches_silently(m):
    m.member(USER, 0)

    async def go() -> None:
        await m.say(USER, "/menu")  # silently group 0
        m.member(USER, 0, 1)
        await m.say(USER, texts.BTN_TELL)  # B is not a candidate yet: still A
        assert m.ctx.drafts.get(USER).group_id == m.gid(0)
        await m.link(USER, "j", 1)  # B's link: A is another verified group, so it asks

    m.run(go())
    assert f"sg:{m.tok(1)}" in m.buttons(last(m))
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(0)
    m.run(m.pick(USER, 1))
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(1)
    assert m.ctx.drafts.get(USER) is None  # the old draft went with the switch
    m.run(m.say(USER, "/groups"))
    current = [label for label in m.labels(last(m)) if label.startswith("✅")]
    assert len(current) == 1 and "Бета" in current[0]


def test_when_the_only_group_is_lost_the_next_group_is_offered_not_taken(m):
    m.member(USER, 0)

    async def go() -> None:
        await m.say(USER, "/menu")  # silently group 0
        m.member(USER, 1)  # left A, joined B
        selection.remember(m.ctx, m.groups[1], USER)
        await m.say(USER, texts.BTN_TELL)

    m.run(go())
    assert last(m)["text"] == texts.GROUPS_ASK and m.buttons(last(m)) == [f"sg:{m.tok(1)}"]
    assert m.ctx.drafts.get(USER) is None


def test_a_link_to_the_only_remaining_group_switches_with_the_group_named(m):
    m.member(USER, 0)
    m.run(m.say(USER, "/menu"))
    m.member(USER, 1)  # A lost
    m.run(m.link(USER, "g", 1))
    assert "«Бета»" in last(m)["text"] and "Тепер ти в групі" in last(m)["text"]
    assert m.ctx.drafts.get(USER).group_id == m.gid(1)


# ------------------------------------------------------------------------------ switching
def test_switching_is_refused_while_a_publish_is_in_flight(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 0)
        await m.draft("x")
        m.ctx.drafts.get(USER).state = drafts.SENDING
        await m.pick(USER, 1)
        await m.say(USER, "/groups")

    m.run(go())
    assert texts.ALREADY_PUBLISHING_ALERT in m.alerts()
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(0)
    assert m.ctx.drafts.get(USER).state == drafts.SENDING
    assert last(m)["text"] == texts.ALREADY_PUBLISHING


@pytest.mark.parametrize("state", ["ask", "preview"])
def test_switching_discards_ask_and_preview_with_one_notice(m, state):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 0)
        if state == "ask":
            await m.say(USER, texts.BTN_TELL)
        else:
            await m.draft("x")
        await m.pick(USER, 1)

    m.run(go())
    assert [p["text"] for p in m.dms()].count(texts.DRAFT_DISCARDED) == 1
    assert m.ctx.drafts.get(USER) is None
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) == m.gid(1)


def test_choosing_the_current_group_again_discards_nothing(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 0)
        await m.draft("x")
        await m.pick(USER, 0)

    m.run(go())
    assert m.ctx.drafts.get(USER) is not None
    assert texts.DRAFT_DISCARDED not in [p["text"] for p in m.dms()]


# ------------------------------------------------------------- tokens and non-members
def test_unknown_and_foreign_tokens_look_the_same_to_a_non_member(m):
    m.member(EVIL, 0)  # a member of A only

    async def probe(payload: str) -> tuple[list[str], dict]:
        before = m.mark()
        await m.start(EVIL, payload)
        names = [n for n, _ in m.session.calls[before:]]
        sent = m.session.calls[-1][1]
        return names, {k: v for k, v in sent.items() if k != "chat_id"}

    foreign = m.run(probe(f"g_{m.tok(1)}"))
    unknown = m.run(probe("g_" + "0" * 20))
    assert foreign == unknown
    assert foreign[1]["text"] == texts.NOT_MEMBER
    foreign_r = m.run(probe(f"r_{m.tok(1)}_1"))
    unknown_r = m.run(probe("r_" + "f" * 20 + "_1"))
    assert foreign_r == unknown_r


def test_a_stranger_gets_the_same_answer_for_group_links_with_or_without_a_publication(m):
    m.member(EVIL)
    answers = []
    for payload in (
        f"p_{m.tok(1)}_1",
        f"p_{m.tok(1)}_999",
        f"r_{m.tok(1)}_1",
        "p_" + "a" * 20 + "_1",
    ):
        m.run(m.start(EVIL, payload))
        answers.append(last(m, EVIL)["text"])
    assert set(answers) == {texts.NOT_MEMBER}


def test_a_member_of_a_pending_group_is_told_it_is_unavailable_and_nothing_starts(m):
    m.member(USER, 0, 1)
    groups.transition(m.db, m.gid(1), "pending", m.clock.wall)
    m.run(m.link(USER, "g", 1))
    assert last(m)["text"] == texts.BOT_UNAVAILABLE
    assert m.ctx.drafts.get(USER) is None


def test_records_are_written_only_after_a_live_proof_and_hold_no_identity(m):
    m.member(EVIL)
    m.run(m.link(EVIL, "j", 1))
    assert m.member_rows() == 0
    m.member(USER, 0, 1)
    m.run(m.link(USER, "j", 1))
    assert m.member_rows() == 1
    key = m.db.conn.execute("SELECT key FROM members").fetchone()[0]
    assert len(key) == 64 and str(USER) not in key


def test_a_definite_non_member_loses_the_record(m):
    connect(m, USER, 0, 1)
    assert m.member_rows() == 2
    m.set_status(USER, 1, "left")
    m.run(m.press(USER, f"dl:{m.tok(1)}:1"))
    assert m.alerts()[-1] == texts.NOT_MEMBER and m.member_rows() == 1


def test_an_unavailable_check_keeps_the_record_and_fails_closed(m):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import GetChatMember

    connect(m, USER, 0, 1)
    error = TelegramNetworkError(GetChatMember(chat_id=1, user_id=1), "x")
    m.session.script("GetChatMember", error)
    m.session.script("GetChatMember", error)
    m.run(m.say(USER, "/menu"))
    assert last(m)["text"] == texts.MEMBERSHIP_UNAVAILABLE and m.member_rows() == 2


def test_a_partly_unavailable_check_never_selects_silently(m):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import GetChatMember

    connect(m, USER, 0, 1)
    m.session.script(
        "GetChatMember", TelegramNetworkError(GetChatMember(chat_id=1, user_id=1), "x")
    )
    m.run(m.say(USER, "/menu"))
    assert last(m)["text"] == texts.GROUPS_ASK and m.buttons(last(m)) == [f"sg:{m.tok(1)}"]
    assert m.ctx.sessions.selected(USER, m.ctx.mono()) is None


# --------------------------------------------------------------- /groups and the probe cap
def test_groups_lists_only_groups_the_user_is_verified_in(m):
    connect(m, USER, 0, 1, 2)
    m.member(USER, 0, 1)  # left the third
    m.run(m.say(USER, "/groups"))
    assert m.buttons(last(m)) == [f"sg:{m.tok(0)}", f"sg:{m.tok(1)}"]
    assert "Гама" not in str([p["text"] for p in m.dms()])
    assert m.member_rows() == 2  # the third record went with the definite answer


def test_a_user_without_any_verified_group_gets_the_explanation_and_no_names(m):
    m.member(EVIL)
    m.run(m.say(EVIL, "/groups"))
    assert last(m, EVIL)["text"] == texts.NOT_MEMBER
    assert not any(t in last(m, EVIL)["text"] for t in ("Альфа", "Бета", "Гама"))


def test_at_most_ten_groups_are_probed_per_action(m):
    for n in range(14):
        m.add_group(f"Г{n}", status="active")
    everything = list(range(len(m.groups)))
    connect(m, USER, *everything)
    before = m.mark()
    m.run(m.say(USER, "/groups"))
    assert len(m.probes(before)) == selection.MAX_PROBES == 10
    assert len(m.buttons(last(m))) == 10


def test_the_candidate_order_is_selected_then_legacy_then_id(m):
    connect(m, USER, 0, 1, 2)
    m.ctx.sessions.select(USER, m.gid(2), m.ctx.mono())
    assert [g.id for g in selection.candidates(m.ctx, USER)] == [m.gid(2), m.gid(0), m.gid(1)]


# ----------------------------------------------------------------- legacy links, old buttons
def test_legacy_links_resolve_only_to_the_legacy_group_and_never_switch_silently(m):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 1)
        await m.start(USER, "g")  # an old button under an old post of the legacy group

    m.run(go())
    ask = last(m)
    assert "«Альфа»" in ask["text"] and f"sg:{m.tok(0)}" in m.buttons(ask)
    assert m.ctx.drafts.get(USER) is None
    m.run(m.pick(USER, 0))
    assert m.ctx.drafts.get(USER).group_id == m.gid(0)


def test_old_buttons_without_a_token_act_on_the_legacy_group_not_the_selection(m):
    connect(m, USER, 0, 1)
    number = m.seed(uid=USER)  # a row of the legacy group
    m.run(m.say(USER, "/menu"))
    m.run(m.pick(USER, 1))
    m.run(m.press(USER, f"dl:{number}"))
    assert "dy:" in str(last(m)["reply_markup"]) and m.tok(0) in str(last(m)["reply_markup"])
    assert "«Альфа»" in last(m)["text"]  # two candidates: the group is named


def test_without_a_legacy_group_old_links_and_buttons_are_unavailable(m):
    m.member(USER, 1)
    selection.remember(m.ctx, m.groups[1], USER)
    with m.db.tx() as conn:
        conn.execute("UPDATE groups SET legacy=0")
    m.run(m.start(USER, "g"))
    assert last(m)["text"] == texts.LINK_UNAVAILABLE and m.ctx.drafts.get(USER) is None
    m.run(m.press(USER, "dl:1"))
    assert m.alerts()[-1] == texts.STALE_BUTTON_ALERT


def test_a_bad_token_shape_is_not_a_link(m):
    m.member(USER, 0)
    for bad in ("g_" + "0" * 19, "g_" + "Z" * 20, f"r_{m.tok(0)}", f"r_{m.tok(0)}_1234567890", "j"):
        assert access.parse_start(bad) is None, bad
        m.run(m.start(USER, bad))
        assert last(m)["text"] == texts.DEEPLINK_INVALID


# ------------------------------------------------------------------------ names on screen
def test_prompts_name_the_group_and_add_the_date_only_with_two_candidates(m):
    m.member(USER, 0)
    m.run(m.say(USER, texts.BTN_TELL))
    assert "«Альфа»" in last(m)["text"] and "додана" not in last(m)["text"]
    connect(m, USER, 0, 1)
    m.run(m.say(USER, texts.BTN_TELL))
    assert "«Альфа» (додана 30.11.2026, код " in last(m)["text"]


def test_the_final_preview_always_shows_title_and_date(m):
    m.member(USER, 0)
    m.run(m.draft("x"))
    assert "Опублікую тут: «Альфа» (додана 30.11.2026, код " in last(m)["text"]


def test_a_legacy_group_without_a_title_gets_a_neutral_fallback(tmp_path):
    h = Multi(tmp_path / "e.db", titles=("", "Бета"))
    h.member(USER, 0)
    h.run(h.say(USER, texts.BTN_TELL))
    assert texts.GROUP_UNNAMED in last(h)["text"] and "«»" not in last(h)["text"]
    h.db.conn.close()


@pytest.mark.parametrize(
    "action",
    [texts.BTN_MY, texts.BTN_STATS],
)
def test_my_list_and_stats_name_the_group_with_two_candidates(m, action):
    connect(m, USER, 0, 1)

    async def go() -> None:
        await m.say(USER, "/menu")
        await m.pick(USER, 1)
        await m.say(USER, action)

    m.run(go())
    assert last(m)["text"].startswith("Група: «Бета» (додана")


def test_delete_and_report_screens_name_the_group_with_two_candidates(m):
    connect(m, USER, 0, 1)
    m.run(m.publish_in(USER, 1, "моя"))
    m.clock.advance(61)
    m.run(m.press(USER, f"dl:{m.tok(1)}:1"))
    assert last(m)["text"].startswith("Група: «Бета»")
    m.run(m.press(USER, f"dy:{m.tok(1)}:1"))
    assert last(m)["text"].startswith("Група: «Бета»") and "видалено" in last(m)["text"]


# ------------------------------------------------------------------------------ sessions
def test_sessions_are_bounded_and_pruned():
    store = selection.Sessions(max_entries=3)
    for uid in range(5):
        store.select(uid, 1, now=100.0 + uid)
    assert len(store) == 3 and store.selected(0, 105.0) is None and store.selected(4, 105.0) == 1
    assert store.selected(4, 100.0 + selection.SESSION_TTL + 10) is None  # expired
    store.set_pending(4, "a" * 20, "g_" + "a" * 20, now=200.0)
    store.prune(200.0 + selection.PENDING_TTL + 1)
    assert store.take_pending(4, "a" * 20, 200.0 + selection.PENDING_TTL + 1) is None
    store.prune(1e9)
    assert len(store) == 0


def test_a_pending_link_is_taken_once_and_only_for_its_token():
    store = selection.Sessions()
    store.set_pending(1, "a" * 20, "g_" + "a" * 20, now=10.0)
    assert store.take_pending(1, "b" * 20, 11.0) is None
    store.set_pending(1, "a" * 20, "g_" + "a" * 20, now=10.0)
    assert store.take_pending(1, "a" * 20, 11.0) == "g_" + "a" * 20
    assert store.take_pending(1, "a" * 20, 12.0) is None


def test_the_sweep_prunes_sessions(m):
    m.member(USER, 0)
    m.run(m.say(USER, "/menu"))
    assert len(m.ctx.sessions) == 1
    m.clock.advance(selection.SESSION_TTL + 5)
    m.ctx.sessions.prune(m.ctx.mono())
    assert len(m.ctx.sessions) == 0


# --------------------------------------------------------------------------- the surface
def test_groups_is_listed_after_mygossips_and_has_a_menu_button():
    names = [n for n, _ in texts.COMMANDS]
    assert len(names) == 12 and names[names.index("mygossips") + 1] == "groups"
    assert dict(texts.COMMANDS)["groups"] == "Мої групи" and texts.BTN_GROUPS == "👥 Мої групи"


def test_callback_data_with_a_token_fits_telegrams_limit():
    token = "f" * 20
    for data in (
        f"dl:{token}:999999999",
        f"dy:{token}:999999999",
        f"mo:d:{token}:999999999",
        f"my:{token}:9999",
        f"sg:{token}",
    ):
        assert len(data.encode()) <= 64


def test_callbacks_are_validated_strictly(m):
    m.member(USER, 0)
    for bad in (
        f"dl:{m.tok(0)}:1234567890",  # more than nine digits behind a token
        f"dl:{m.tok(0).upper()}:1",
        f"dl:{m.tok(0)}:",
        f"sg:{m.tok(0)}x",
        f"mo:z:{m.tok(0)}:1",
        "my:",
    ):
        m.run(m.press(USER, bad))
        assert m.alerts()[-1] == texts.STALE_BUTTON_ALERT, bad


def test_the_copy_is_honest_about_disappearing_posts_and_the_docs_cover_the_setup():
    assert "право" in texts.TTL_NOTE and "працюватиме" in texts.TTL_NOTE  # B3
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    for needle in (
        "/setjoingroups",
        ".bak-v",
        "14 days",
        "GROUP_CHAT_ID",
        "Kerit Cloud",
        "requirements.txt",
        "python -m bot",
        "one instance",
        "Supergroup migration",
        "not** absolute anonymity",
    ):
        assert needle in readme, needle
    env = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    lines = env.splitlines()
    assert not any(line.startswith("GROUP_CHAT_ID") for line in lines)  # not required (R89)
    assert "# GROUP_CHAT_ID=-1001234567890" in lines
