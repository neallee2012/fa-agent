"""ADR-0020 補充: with ``FA_TEAMS_RELAY_APPROVAL_BUTTONS=1`` a reply waiting for interactive cards lists their codes for
buttons, and only the Teams message that decided a card gets its turn's reply."""

import json
from types import SimpleNamespace

import pytest

from shared_context.native_hitl_wire import CARD_NOTICE_ENV
from shared_context.native_teams_relay import AGENTS_ENV, APPROVAL_BUTTONS_ENV, ENABLED_ENV
from test_m3_auth import jwk_client, signing_key
from test_native_responses_api import responses_api
from test_native_teams_relay import RELAY, complete, relay_case, rid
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


def test_a_routine_card_gets_no_button(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), category="routine")
    assert relay.post().json() == {"state": "needs_approval", "text": "這一步需要你批准，請到工作台處理，批准後結果會在工作台。"}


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


def test_without_the_flag_another_message_with_the_same_choice_still_gets_the_turn(responses_api, signing_key,
                                                                                   monkeypatch):
    c = relay_case(responses_api, signing_key, monkeypatch)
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
