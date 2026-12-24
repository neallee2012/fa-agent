"""ADR-0020 補充: unless ``FA_TEAMS_RELAY_APPROVAL_BUTTONS=0`` (on by default since 2026-12-08) a reply waiting for interactive cards lists their codes for
buttons, and only the Teams message that decided a card gets its turn's reply."""

import json
from types import SimpleNamespace

import pytest

from shared_context.native_hitl_wire import CARD_NOTICE_ENV
from shared_context.native_teams_relay import AGENTS_ENV, APPROVAL_BUTTONS_ENV, ENABLED_ENV
from test_m3_auth import jwk_client, signing_key
from test_native_responses_api import responses_api
from test_native_teams_relay import RELAY, ROUTINE, ROUTINE_SUMMARY, complete, relay_case, rid
from test_native_teams_relay_catch_up import ask, chat
from test_native_teams_relay_background import notify_route, running_turn
from test_native_turn_api import native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models

LINE = "這一步需要你批准（shell）。允許請回覆「允許 {code}」，拒絕請回覆「拒絕 {code}」；也可以到工作台處理。"
RUNNING = "這一輪還在跑，完成後結果在工作台。"
HANDLED = "這個項目已處理過。"


def environ(env, **extra):
    return {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: env.case.remote.target.agent_id}),
            APPROVAL_BUTTONS_ENV: "1", **extra}


@pytest.fixture
def relay(responses_api, signing_key, monkeypatch):
    """The relay routes with the flag on; ``chat`` (catch-up) builds on it."""
    return relay_case(responses_api, signing_key, monkeypatch, environ=environ(responses_api))


def test_a_waiting_reply_lists_each_interactive_card_next_to_the_same_text(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    relay.hitl.card("b" * 64, rid("act-1"))
    assert relay.post().json() == {
        "state": "needs_approval", "text": LINE.format(code="301355") + "\n" + LINE.format(code="066836"),
        "approvals": [{"code": "301355", "summary": "（shell）"}, {"code": "066836", "summary": "（shell）"}]}


def test_in_a_one_to_one_chat_the_text_shows_what_each_button_runs_without_typed_commands(relay):
    """Neal 2026-12-08: the button cards carry the codes, so the text drops the typed commands; Neal 2026-12-14: it
    still lists each card's tool, target and arguments, so the owner sees what a press would run."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    relay.hitl.card("b" * 64, rid("act-1"))
    asking = relay.post().json()
    asking.pop("confirm", None)
    assert asking == {
        "state": "needs_approval", "text": "這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。"
        "\n\n（代碼 301355）\n\n工具：shell\n\n目標：workspace\n\n參數：{}\n\n（代碼 066836）\n\n工具：shell\n\n目標：workspace\n\n參數：{}",
        "approvals": [{"code": "301355", "summary": "（shell）"}, {"code": "066836", "summary": "（shell）"}]}


def test_the_text_shows_each_card_s_exact_material_escaped_within_one_reply_budget(relay):
    """Neal 2026-12-14: the owner judges a card by what it would run, escaped as the card notice is, so a hidden
    character cannot reorder what the owner reads; past the reply's budget the workbench shows the rest."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), target="vm\u202e1", arguments={"script": "chown fademo \u202eorders.db"})
    relay.hitl.card("b" * 64, rid("act-1"), arguments={"script": "x" * 7_000})
    relay.hitl.card("c" * 64, rid("act-1"), arguments={"script": "y" * 2_000})
    text = relay.post().json()["text"]
    assert ('（代碼 301355）\n\n工具：shell\n\n目標：vm\\u202e1\n\n參數：{"script":"chown fademo \\u202eorders.db"}'
            in text and "\u202e" not in text)
    assert "（代碼 066836）\n\n工具：shell" in text and "x" * 7_000 in text
    assert "完整的工具、目標與參數請到工作台查看。" in text and "y" * 100 not in text
    assert len(text.encode("utf-16-le")) <= 24_000


def test_a_group_chat_keeps_the_short_command_pairs(relay):
    """A group chat (no acknowledgement) is not the owner's alone, so it shows no arguments (Neal 2026-12-14)."""
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), arguments={"script": "chown fademo orders.db"})
    assert "chown" not in relay.post().json()["text"]


def test_past_three_cards_the_text_keeps_every_typed_command(relay):
    """The relay shows buttons for the first three only, so a fourth card's code must stay in the text."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    for pending in "abcd":
        relay.hitl.card(pending * 64, rid("act-1"), arguments={"n": pending})
    asking = relay.post().json()
    assert len(asking["approvals"]) == 4
    assert asking["text"].count("允許請回覆「允許 ") == 4
    assert all(f'參數：{{"n":"{pending}"}}\n\n允許請回覆' in asking["text"] for pending in "abcd")


def test_a_routine_card_gets_a_button_and_the_text_shows_its_schedule_in_plain_words(relay):
    """Neal 2026-12-15: a routine card is decided in Teams like any interactive card (its allow writes the schedule)."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), category="routine", arguments=ROUTINE)
    asking = relay.post().json()
    asking.pop("confirm", None)
    assert asking == {
        "state": "needs_approval", "text": "這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。"
        "\n\n（代碼 301355）\n\n排程：每天 18:43（Asia/Taipei）執行\n\n內容：查看 Foundry 新文章，整理給我。",
        "approvals": [{"code": "301355", "summary": ROUTINE_SUMMARY}]}


def test_a_background_card_gets_no_button_here_its_notice_has_them(responses_api, signing_key, monkeypatch):
    c = relay_case(responses_api, signing_key, monkeypatch, environ=environ(responses_api, **{CARD_NOTICE_ENV: "1"}))
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"), wait="background")
    assert c.post().json() == {"state": "needs_approval",
                               "text": "這一輪又有一步需要你批准，內容和代碼會另外送到這裡；也可以到工作台處理。"}


def test_a_carried_earlier_message_waiting_for_a_card_gets_no_button(chat):
    assert chat.post("act-1", "寄信給 Neal？").json()["state"] == "running"
    chat.later()
    chat.hitl.card("a" * 64, rid("act-1"))
    reply = ask(chat, "act-2", "下一步？", "先寫測試。")
    assert reply["text"] == f"先前的訊息還在等你處理：\n「寄信給 Neal？」\n{LINE.format(code='301355')}\n\n——\n先寫測試。"
    assert "approvals" not in reply


@pytest.mark.parametrize("first,second", [("allow_once", "allow_once"), ("allow_once", "deny"), ("deny", "deny")])
def test_whichever_message_decides_first_gets_the_turn_and_the_other_is_already_handled(relay, first, second):
    assert relay.post().json()["state"] == "running"
    relay.acks = True  # a one-to-one chat: the only place with buttons
    relay.hitl.card("a" * 64, rid("act-1"))
    saved = "allowed" if first == "allow_once" else "denied"
    decided = relay.decide("301355", first, activity="typed").json()
    assert decided["card"] == saved and decided["text"] != HANDLED
    # The other message: a press after the typed command, or the command typed after a press (the same body).
    assert relay.decide("301355", second, activity="pressed").json() == {
        "state": "failed", "text": HANDLED, "card": saved}
    # The deciding message's own polls still get its turn.
    complete(relay.env, rid("act-1"), "三件事。")
    done = relay.decide("301355", first, activity="typed").json()
    assert done.pop("confirm") and done == {"state": "done", "text": "三件事。", "card": saved}
    assert relay.decide("301355", second, activity="pressed").json() == {
        "state": "failed", "text": HANDLED, "card": saved}
    assert len(relay.hitl.submitted) == 1


def test_a_card_decided_in_the_workbench_is_already_handled_in_teams(relay):
    assert relay.post().json()["state"] == "running"
    relay.acks = True
    relay.hitl.card("a" * 64, rid("act-1"))
    card = relay.hitl.cards["a" * 64]
    card.status, card.decision = "allow", "allow_rule"
    card.command = SimpleNamespace(choice="allow_rule", request_id="workbench-decision", expected_rules_revision=0,
                                   expected_rules_etag=None)
    assert relay.decide("301355").json() == {"state": "failed", "text": HANDLED, "card": "allowed"}
    assert relay.hitl.submitted == []


def test_with_the_flag_0_another_message_with_the_same_choice_still_gets_the_turn(responses_api, signing_key,
                                                                                  monkeypatch):
    # The buttons are on by default (2026-12-08), so the opt-out is an explicit ``0``.
    c = relay_case(responses_api, signing_key, monkeypatch,
                   environ=environ(responses_api, **{APPROVAL_BUTTONS_ENV: "0"}))
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"))
    assert c.decide("301355", activity="typed").json()["card"] == "allowed"
    assert c.decide("301355", activity="pressed").json() == {"state": "running", "text": RUNNING, "card": "allowed"}


def test_a_notified_background_card_with_both_flags_still_answers_another_message_with_the_turn(
        responses_api, signing_key, monkeypatch):
    c = relay_case(responses_api, signing_key, monkeypatch, environ=environ(responses_api, **{CARD_NOTICE_ENV: "1"}))
    running_turn(c)
    c.hitl.card("a" * 64, rid("act-1"), wait="background")
    notify_route(c, "a" * 64)
    first = c.decide("301355", activity="typed").json()
    assert first["card"] == "allowed" and first["text"] != HANDLED
    assert c.decide("301355", activity="pressed").json() == first
    assert len(c.hitl.submitted) == 1


def test_with_the_flag_a_group_chat_still_answers_another_message_with_the_turn(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    first = relay.decide("301355", activity="typed").json()
    assert first["card"] == "allowed" and first["text"] != HANDLED
    assert relay.decide("301355", activity="pressed").json() == first


@pytest.mark.parametrize("value,buttons", [(None, True), ("", True), ("1", True), ("0", False)])
def test_the_buttons_are_on_unless_the_flag_is_0(responses_api, signing_key, monkeypatch, value, buttons):
    env = environ(responses_api)
    if value is None:
        del env[APPROVAL_BUTTONS_ENV]
    else:
        env[APPROVAL_BUTTONS_ENV] = value
    c = relay_case(responses_api, signing_key, monkeypatch, environ=env)
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"))
    reply = c.post().json()
    assert reply["state"] == "needs_approval" and reply["text"] == LINE.format(code="301355")
    assert ("approvals" in reply) is buttons


def test_any_other_value_of_the_flag_stops_startup(responses_api, signing_key, monkeypatch):
    with pytest.raises(ValueError, match=APPROVAL_BUTTONS_ENV + " must be absent, 0 or 1"):
        relay_case(responses_api, signing_key, monkeypatch,
                   environ=environ(responses_api, **{APPROVAL_BUTTONS_ENV: "off"}))
