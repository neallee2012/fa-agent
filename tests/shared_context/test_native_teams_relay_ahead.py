"""A Teams message whose turn waits behind another conversation's, which waits for the owner (a VM runs one turn at a
time): its running reply says so and has what that turn waits for, while its own reply still comes by itself. Hosted/
platform fake, fake HITL service and the in-memory Table only; the question is in test_native_teams_typed_answer."""

import pytest

from shared_context.behavior_native_turn_wire import NativeReceipt
from shared_context.errors import Problem
from shared_context.native_teams_relay import APPROVAL_BUTTONS_ENV
from test_native_teams_relay import HELD_LEAD, NO_CARD, relay, relay_case, rid
from test_native_teams_relay_approval_buttons import environ
from test_native_teams_relay_background import notices_on, notify_route, tp_rows
from test_native_teams_relay_catch_up import RUNNING, chat
from test_native_responses_api import responses_api
from test_native_turn_api import native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key

QUEUED = "這則收到了。助理在等你處理另一個對話的事（在下面），那件事做完才會輪到這則。"
NOT_STARTED = ("這則還沒開始做，助理還在等你處理另一個對話的事；上面沒有那張卡的話，請到工作台處理。"
               "這則做完後，回覆會附在你下一則訊息的回覆前面。")
OTHER, CARD = "conv_teams_b", "a" * 64


def behind(c, **card):
    """A turn this chat's relay never recorded (the workbench started it, say) waits for card a (code 301355)."""
    c.acks = False
    assert c.post("act-0", "重開 vm-1", chat=OTHER).json()["state"] == "running"
    c.hitl.card(CARD, rid("act-0", OTHER), **card)
    c.acks = c.steps = c.one_card = c.ahead = True
    return c


def test_a_message_behind_another_conversations_card_has_it_at_once_and_its_own_reply_later(chat):
    c = behind(chat)
    first = c.post().json()
    assert first["ahead"]["approvals"][0].pop("step")["tool"] == "shell"
    assert first == {"state": "running", "text": NOT_STARTED, "ahead": {
        "state": "needs_approval", "text": QUEUED, "approvals": [{"code": "301355", "summary": "（shell）"}]}}
    c.ahead = False  # it was sent, so the later polls do not ask for it
    assert c.post().json() == {"state": "running", "text": NOT_STARTED}
    assert c.decide().json()["card"] == "allowed"  # the code works where it was shown
    assert c.post().json() == {"state": "running", "text": RUNNING}
    c.finish("act-0", "重開好了。", chat=OTHER)
    assert c.decide().json() == {"state": "done", "text": "重開好了。", "card": "allowed", "confirm": [rid("act-0", OTHER)]}
    c.finish("act-1", "三件事。")
    assert c.post().json() == {"state": "done", "text": "三件事。", "confirm": [rid("act-1")]}  # not the other one again


def test_an_older_relay_is_only_told_so_and_the_next_message_of_the_chat_then_shows_the_card(chat):
    c = behind(chat)
    c.ahead = False
    assert c.post().json() == {"state": "running", "text": NOT_STARTED}
    assert c.decide().json() == {"state": "failed", "text": NO_CARD}  # nobody was shown its code here
    c.env.state["inflight"] = rid("act-1")  # the message before holds this chat's own conversation
    held = c.post("act-2", "還有嗎？").json()
    assert (held["state"], held["text"] + "\n\n") == ("needs_approval", HELD_LEAD)
    assert [card["code"] for card in held["approvals"]] == ["301355"]
    assert rid("act-2") not in c.env.case.remote.records
    assert c.decide(activity="act-3").json()["card"] == "allowed"


@pytest.mark.parametrize("notices", [True, False])
def test_a_background_card_ahead_works_here_and_its_turns_result_comes_only_once(request, monkeypatch, notices):
    """With card notices on, the code works by the card's own notice and the API sends that turn's result itself."""
    c = behind(request.getfixturevalue("notices_on" if notices else "relay"), wait="background")
    notify_route(c, CARD)
    other = rid("act-0", OTHER)
    monkeypatch.setattr(NativeReceipt, "human_origin", property(lambda receipt: receipt.request_id != other))
    assert c.post().json()["ahead"]["approvals"][0]["code"] == "301355"
    [recorded] = tp_rows(c.records).values()
    assert (other in {entry["rid"] for entry in recorded}) is not notices
    assert c.decide().json()["card"] == "allowed"


def test_with_the_buttons_off_the_typed_code_it_shows_works_too(responses_api, signing_key, monkeypatch):
    c = behind(relay_case(responses_api, signing_key, monkeypatch,
                          environ=environ(responses_api, **{APPROVAL_BUTTONS_ENV: "0"})))
    shown = c.post().json()["ahead"]
    assert "允許請回覆「允許 301355」" in shown["text"] and "approvals" not in shown
    assert c.decide().json()["card"] == "allowed"


@pytest.mark.parametrize("case", ["group", "detached", "unreadable"])
def test_nothing_changes_in_a_group_chat_or_when_no_such_wait_is_found(chat, monkeypatch, case):
    c = behind(chat, wait="detached" if case == "detached" else "interactive")
    c.acks = case != "group"
    if case == "unreadable":
        def down(*args, **kwargs):
            raise Problem(503, "BEHAVIOR_UNAVAILABLE", "synthetic outage")

        monkeypatch.setattr("shared_context.native_hitl_attention.read_team_attention", down)
    assert c.post().json() == {"state": "running", "text": RUNNING if c.acks else "助理還在做，做完的結果會在工作台。"}
