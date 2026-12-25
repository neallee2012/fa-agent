"""ADR-0020 補充 (Neal 2026-12-06): after an alert result or a question card answer, what the
owner types in that one-to-one chat continues the alert turn's conversation for FOLLOW_SECONDS; a reset ends it.

The real relay routes against the Responses double, as the other Teams relay tests do. No Azure, Teams or model."""

import json
from types import SimpleNamespace

import pytest

from conftest import TENANT
from shared_context.behavior_team_registry import resolve_agent_scope
from shared_context.native_hitl_attention import approval_code
from shared_context.native_responses_wire import NATIVE_RESPONSES_PROFILE, NATIVE_STATE_PROFILE
from shared_context.native_result_notice import ALERT_RESULT_NOTICE_ENV
from shared_context.native_teams_relay import (
    AGENTS_ENV, ENABLED_ENV, FOLLOW_SECONDS, Chat, RelayAnswer, TeamsRelay, follow_chat,
)
from test_native_alert_ingress import alert, bind, post
from test_native_alert_result_notice import fired, notified, texts
from test_native_alert_watch import at, fix, watched  # fixture
from test_native_card_notice_send import RELAY as NOTICE_RELAY
from test_native_question_notice import ANSWERED, sent
from test_native_teams_relay import RELAY, complete, relay_case, rid, submits

from test_native_alert_ingress import alert_api
from test_native_routine_api import routine_api
from test_native_responses_api import responses_api
from test_native_turn_api import native_api
from test_native_hitl import hitl
from test_native_question_notice import asked
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import HUMAN_OID, jwk_client, signing_key

CLOSING = "CPU 升高來自批次工作。\n\n建議下一步\n1. 看批次排程\n2. 調高 vm-a 規格"
NO_CARD = "這段聊天裡找不到這個代碼的批准卡，可能已經處理過或過期了。還在等你批准的，請到工作台看。"


def conversation(c, activity):
    return c.env.case.remote.records[rid(activity)].command.conversation_id


@pytest.fixture
def pointed(responses_api, signing_key, monkeypatch):
    """The owner's one-to-one chat, now in a conversation of its own, pointed at an alert's conversation as the alert's
    result notice points it (``follow_chat``). The chat's turn act-1 stands in for that alert turn."""
    agent_id = responses_api.case.remote.target.agent_id
    c = relay_case(responses_api, signing_key, monkeypatch, environ={
        ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: agent_id}), ALERT_RESULT_NOTICE_ENV: "1"})
    assert c.post("act-1", "告警").json()["state"] == "running"
    complete(c.env, rid("act-1"), CLOSING)
    c.alert = c.env.case.remote.records[rid("act-1")]
    c.acks = True
    assert c.reset().status_code == 200
    assert c.post("act-2", "新對話").json()["state"] == "running"
    c.current = c.env.case.remote.records[rid("act-2")].conversation_id
    complete(c.env, rid("act-2"), "好。")
    assert c.current != c.alert.conversation_id
    composition = c.env.case.composition
    scope = resolve_agent_scope(composition.runtime.store, composition.config, agent_id)
    follow_chat(Chat(c.records, scope, agent_id, RELAY, "conv_teams_a"), c.alert.conversation_id, c.now[0])
    return c


def test_a_typed_reply_continues_the_alerts_conversation(pointed):
    c = pointed
    assert c.post("act-3", "2").json()["state"] == "running"
    assert conversation(c, "act-3") == c.alert.conversation_id


def test_after_the_window_a_typed_message_goes_back_to_the_chats_conversation(pointed):
    c = pointed
    c.now[0] += FOLLOW_SECONDS
    assert c.post("act-3", "2").json()["state"] == "running"
    assert conversation(c, "act-3") == c.current


def test_each_followed_message_extends_the_window(pointed):
    c = pointed
    c.now[0] += FOLLOW_SECONDS - 60
    c.post("act-3", "2")
    complete(c.env, rid("act-3"), "已調高。")
    c.now[0] += FOLLOW_SECONDS - 60
    c.post("act-4", "再看一次 CPU")
    assert conversation(c, "act-4") == c.alert.conversation_id


def test_a_reset_ends_it(pointed):
    c = pointed
    assert c.reset("act-r2").status_code == 200
    c.post("act-3", "2")
    assert conversation(c, "act-3") is None
    assert c.env.case.remote.records[rid("act-3")].conversation_id not in {c.alert.conversation_id, c.current}


def test_a_chat_where_the_relay_does_not_acknowledge_keeps_its_own_conversation(pointed):
    c = pointed
    c.acks = False
    c.post("act-3", "2")
    assert conversation(c, "act-3") == c.current


def test_a_resent_message_stays_in_the_conversation_it_first_went_to(pointed):
    c = pointed
    c.post("act-3", "2")
    count = len(submits(c.env))
    c.now[0] += 2 * FOLLOW_SECONDS
    assert c.post("act-3", "2").json()["state"] == "running"
    complete(c.env, rid("act-3"), "已調高。")
    assert c.post("act-3", "2").json()["text"].startswith("已調高。")
    assert len(submits(c.env)) == count and conversation(c, "act-3") == c.alert.conversation_id


def test_an_approval_code_shown_in_the_followed_conversation_is_found(pointed):
    c = pointed
    pid = "f" * 64
    c.hitl.card(pid, rid("act-1"), conversation_id=c.alert.conversation_id)
    c.env.case.remote.single_text = CLOSING  # the fake serves one text: act-1's, read back for the decision's reply
    assert c.decide(approval_code(pid), activity="act-4").json()["card"] == "allowed"
    assert len(c.hitl.submitted) == 1


def test_an_approval_code_of_an_ended_follow_is_not_found(pointed):
    c = pointed
    pid = "f" * 64
    c.hitl.card(pid, rid("act-1"), conversation_id=c.alert.conversation_id)
    c.now[0] += FOLLOW_SECONDS
    assert c.decide(approval_code(pid), activity="act-4").json() == {"state": "failed", "text": NO_CARD}
    assert c.hitl.submitted == []


def test_with_every_writing_flow_off_a_left_pointer_is_never_read(responses_api, signing_key, monkeypatch):
    c = relay_case(responses_api, signing_key, monkeypatch)
    c.acks = True
    composition, agent_id = c.env.case.composition, c.env.case.remote.target.agent_id
    scope = resolve_agent_scope(composition.runtime.store, composition.config, agent_id)
    chat = Chat(c.records, scope, agent_id, RELAY, "conv_teams_a")
    follow_chat(chat, "conv-alert", c.now[0])
    assert chat.followed()[0] == "conv-alert"
    c.post("act-1", "2")
    assert conversation(c, "act-1") is None


def responses_lane(monkeypatch):
    """The alert double runs on the invocations lane; here it stands for a Responses lane alert, as on stage."""
    monkeypatch.setattr("shared_context.native_result_event.NATIVE_RESPONSES_PROFILE", NATIVE_STATE_PROFILE)


def test_an_alert_result_sent_to_the_chat_points_it_at_the_alerts_conversation(alert_api, monkeypatch):
    responses_lane(monkeypatch)
    case = notified(alert_api)
    _, alert_rid = fired(case, CLOSING)
    case.clock.tick()
    chat = Chat.in_partition(case.records, case.partition, case.agent_id, RELAY, "conv_teams_a")
    followed, until, _ = chat.followed()
    assert followed == case.remote.records[alert_rid].conversation_id
    assert until == int(case.now[0].timestamp()) + FOLLOW_SECONDS


def test_an_alert_off_the_responses_lane_points_nowhere(alert_api):
    """A Teams message runs only on the Responses lane; this alert ran on the invocations lane."""
    case = notified(alert_api)
    _, alert_rid = fired(case, CLOSING)
    case.clock.tick()
    assert case.notices.load(alert_rid)[0].state == "sent"
    assert Chat.in_partition(case.records, case.partition, case.agent_id, RELAY, "conv_teams_a").followed()[0] is None


def test_an_alert_result_the_relay_did_not_take_points_nowhere(alert_api, monkeypatch):
    from httpx import Response

    responses_lane(monkeypatch)
    case = notified(alert_api)
    case.answers.append(lambda: Response(200, json={"state": "blocked"}))
    fired(case, CLOSING)
    case.clock.tick()
    assert Chat.in_partition(case.records, case.partition, case.agent_id, RELAY, "conv_teams_a").followed()[0] is None


def owner_chat(case):
    return Chat.in_partition(case.records, case.partition, case.agent_id, RELAY, "conv_teams_a")


def test_a_close_out_points_the_chat_at_its_alerts_conversation_again(watched, monkeypatch):
    """Dev 2026-12-11 19:26: the owner typed under a close-out after the result's pointer had run out."""
    responses_lane(monkeypatch)
    case = watched
    _, alert_rid = fix(case)
    follow_chat(owner_chat(case), "conv-older-alert", case.now[0].timestamp())
    at(case, 30)
    case.clock.tick()
    assert texts(case)[-1].startswith("告警「cpu-high」（Sev3）\n\n狀態：需要你處理")
    followed, until, _ = owner_chat(case).followed()
    assert followed == case.remote.records[alert_rid].conversation_id
    assert until == int(case.now[0].timestamp()) + FOLLOW_SECONDS


def test_an_alerts_facts_leave_the_chat_where_it_was_while_the_turn_runs(watched, monkeypatch):
    """Pointed at the running alert turn, typed messages would wait there until UNCONFIRMED and never be sent."""
    responses_lane(monkeypatch)
    case = watched
    follow_chat(owner_chat(case), "conv-before", case.now[0].timestamp())
    post(case, bind(case)["binding"]["binding_id"], alert())
    case.clock.tick()
    assert texts(case)[-1].startswith("告警「cpu-high」（Sev3，觸發）")
    assert owner_chat(case).followed()[0] == "conv-before"


def test_facts_and_a_close_out_off_the_responses_lane_point_nowhere(watched):
    case = watched
    fix(case)
    at(case, 30)
    case.clock.tick()
    assert len(texts(case)) == 3 and texts(case)[-1].startswith("告警「cpu-high」（Sev3）\n\n狀態：")
    assert owner_chat(case).followed()[0] is None


@pytest.fixture
def answering(sent):
    c = sent
    c.chat = Chat.in_partition(c.records, c.partition, "native-a", NOTICE_RELAY, "a:personal")
    # The card's send points the chat too (test_native_teams_typed_answer); only the answer's own write is seen here.
    del c.records.data[c.partition, c.chat.follow_key]

    c.lane = NATIVE_RESPONSES_PROFILE

    def press(follow=True, pick="2"):
        service = TeamsRelay(SimpleNamespace(for_agent=lambda agent_id: None), {NOTICE_RELAY: "native-a"}, c.records,
                             hitl=c.app.state.native_hitl, card_notice=True, follow=follow, clock=lambda: 1_800_000_000)
        service._scope = lambda agent_id: SimpleNamespace(tenant_id=TENANT, team_id=c.agent.team, human_oid=HUMAN_OID)
        # Hosted's receipt of the asking turn (TURN): its conversation and lane.
        service._read = lambda gateway, owner, rid: (
            SimpleNamespace(conversation_id="cid-one", state_profile=c.lane) if rid == "rid-one" else None, None)
        return service.answer(NOTICE_RELAY, RelayAnswer(activity_id="act-1", chat_id="a:personal", user_oid=HUMAN_OID,
                                                       notice=c.notice, pick=pick))

    c.press = press
    return c


@pytest.mark.parametrize("follow", [True, False])
def test_a_question_card_answer_points_the_chat_at_the_questions_conversation(answering, follow):
    c = answering
    assert c.press(follow) == ANSWERED
    followed, until, _ = c.chat.followed()
    assert (followed, until) == (("cid-one", 1_800_000_000 + FOLLOW_SECONDS) if follow else (None, None))


def test_an_answer_to_a_turn_off_the_responses_lane_points_nowhere(answering):
    c = answering
    c.lane = NATIVE_STATE_PROFILE
    assert c.press() == ANSWERED
    assert c.chat.followed()[0] is None


def test_pressing_the_same_answer_again_leaves_a_newer_pointer_alone(answering):
    c = answering
    assert c.press() == ANSWERED
    follow_chat(c.chat, "conv-newer-alert", 1_800_000_000)
    assert c.press() == ANSWERED
    assert c.chat.followed()[0] == "conv-newer-alert"
