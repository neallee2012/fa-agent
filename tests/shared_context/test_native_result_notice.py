"""ADR-0020 PR6: a Teams allow of a notified background card holds the turn's result as that message's final reply
(``ResultNotice`` ``inline``), and the relay's acknowledgement marks it sent. The native turn API, the HITL service and
its CAS, and ``CardNotices`` are real; the Team data Table, Hosted, the HITL answers on the relay route
(test_native_teams_relay.FakeHitl, as in PR5) and the review model are offline doubles. The result event (PR7) is
stood in for by direct ``ResultNotices.claim`` calls."""

from datetime import datetime, timedelta, timezone
import json
import logging
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from conftest import InMemoryRepository
from shared_context.behavior_auth import BehaviorPrincipal
from shared_context.behavior_native_turn_wire import NativeContinuationSubmit, NativeReceipt, continuation_request_id
from shared_context.behavior_team_registry import resolve_agent_scope
from shared_context.native_card_notice import WORKBENCH_URL_ENV, CardNotice, notice_key
from shared_context.native_continuation_wire import NativeContinuation, NativeContinuationView
from shared_context.native_hitl_attention import approval_code
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, RESULT_NOTICE_ENV, NativeHitlTurn
from shared_context.native_result_event import ResultEvents, _turns
from shared_context.native_result_notice import (
    MESSAGE_BYTES, OPENING_BYTES, ResultNotice, ResultNotices, result_key, result_text,
)
from shared_context.native_teams_reach import NOTIFY_RELAYS_ENV
from shared_context.native_teams_relay import AGENTS_ENV, CHAT_PARTITION, ENABLED_ENV, install_teams_relay_routes
from test_native_teams_relay import RELAY, STRANGER, complete, relay_case, rid
from test_native_teams_relay_background import (
    AGAIN, DENIED, HANDLED, RUNNING, notify_route, running_turn, tp_rows,
)
from test_native_responses_api import responses_api
from test_native_turn_api import native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_hitl import create_pending, hitl
from test_native_card_notice import notices, report, stored

WORKBENCH = "https://workbench.offline.invalid/fa"
INVOCATIONS = "https://project.offline.invalid/agents/relay-a/endpoint/protocols/invocations"
LATER = "已允許，助理還在做；做完後結果會送到這段聊天，也可以先到工作台看。"
LATER_WORKBENCH = "已允許，助理還在做，做完的結果會在工作台。"
ELSEWHERE = "已允許。結果另外送到這段聊天。"
HEADING = "你批准的工作「今天的待辦？」的結果："
REFERENCE = {"serviceUrl": "https://smba.offline.invalid/teams/", "bot": {"id": "28:bot"},
             "conversation": {"id": "conv_teams_a", "tenantId": "tenant", "conversationType": "personal"}}
TURN, CODE_A, CODE_B = rid("act-1"), approval_code("a" * 64), approval_code("b" * 64)


def size(text):
    return len(text.encode("utf-16-le"))


# The wording: one function for the allow's final reply and, later, the proactive send.


def heading_room():
    return (MESSAGE_BYTES - size(HEADING + "\n")) // 2


def test_a_result_that_fits_the_message_is_sent_whole():
    whole = "字" * heading_room()
    assert result_text("今天的待辦？", whole, WORKBENCH) == (HEADING + "\n" + whole, "full")
    assert size(result_text("今天的待辦？", whole, WORKBENCH)[0]) == MESSAGE_BYTES


@pytest.mark.parametrize("mark,keep", [("\n\n", ""), ("\n", ""), ("。", "。")])
def test_a_longer_result_sends_its_opening_cut_at_a_paragraph_then_a_line_then_a_sentence(mark, keep):
    first, second = "甲" * 900, "乙" * 900
    result = first + mark + second + mark + "丙" * heading_room()
    text, shape = result_text("今天的待辦？", result, WORKBENCH)
    opening = first + mark + second + keep
    assert (text, shape) == (HEADING + "\n" + opening + "\n\n（以上是開頭；完整內容在工作台：" + WORKBENCH + "）", "summary")
    assert size(opening) <= OPENING_BYTES


def test_a_paragraph_break_wins_over_a_later_line_break_and_a_sentence_end():
    result = "甲" * 500 + "\n\n" + "乙" * 500 + "\n" + "丙" * 500 + "。" + "丁" * 30_000
    text, _ = result_text("今天的待辦？", result, None)
    assert text == HEADING + "\n" + "甲" * 500 + "\n\n（以上是開頭；完整內容在工作台）"


@pytest.mark.parametrize("workbench,pointer", [
    (WORKBENCH, "（結果太長，完整內容在工作台：" + WORKBENCH + "）"), (None, "（結果太長，完整內容在工作台）")])
def test_a_long_result_with_no_line_or_sentence_end_is_never_cut_mid_sentence(workbench, pointer):
    for result in ("字" * (heading_room() + 1), "😀" * 7_000, "字" * 30_000 + "。\n\n"):
        assert result_text("今天的待辦？", result, workbench) == (HEADING + "\n" + pointer, "summary")


def test_the_heading_names_the_turn_by_its_first_30_characters():
    message = "請 每天\n早上整理" + "一" * 40
    text, _ = result_text(message, "好。", None)
    assert text == "你批准的工作「請 每天 早上整理" + "一" * 21 + "…」的結果：\n好。"


@pytest.mark.parametrize("fields", [
    {"state": "inline", "by": TURN},
    {"state": "inline", "until": datetime(2026, 12, 4, tzinfo=timezone.utc), "by": TURN, "via": "reply"},
    {"state": "sending", "attempts": 0, "lease_at": datetime(2026, 12, 4, tzinfo=timezone.utc)},
    {"state": "sent", "via": "reply", "sent_at": datetime(2026, 12, 4, tzinfo=timezone.utc)},
    {"state": "sent", "attempts": 0, "via": "proactive", "shape": "full",
     "sent_at": datetime(2026, 12, 4, tzinfo=timezone.utc)},
    {"state": "gave_up"},
])
def test_a_result_notice_keeps_only_the_fields_of_its_state(fields):
    with pytest.raises(ValidationError):
        ResultNotice(request_id=TURN, agent_id="native-a", relay_oid=RELAY, **fields)


# The /decisions and /acks routes.


def environ(agent_id, **extra):
    values = {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: agent_id}), CARD_NOTICE_ENV: "1",
              RESULT_NOTICE_ENV: "1", WORKBENCH_URL_ENV: WORKBENCH,
              NOTIFY_RELAYS_ENV: json.dumps({agent_id: {"relay_oid": RELAY, "invocations_url": INVOCATIONS}})}
    values.update(extra)
    return {key: value for key, value in values.items() if value is not None}


def notified_case(responses_api, signing_key, monkeypatch, **extra):
    """A turn of this chat (a scheduled turn) waits on background card a, whose notice this relay sent."""
    c = relay_case(responses_api, signing_key, monkeypatch,
                   environ=environ(responses_api.case.remote.target.agent_id, **extra))
    running_turn(c)
    c.hitl.card("a" * 64, TURN, wait="background")
    notify_route(c, "a" * 64)
    partition = next(partition for partition, key in c.records.data if key.startswith("hn-"))
    c.results = ResultNotices(c.records, partition)
    c.at = lambda: datetime.fromtimestamp(c.now[0], timezone.utc)
    return c


@pytest.fixture
def results(responses_api, signing_key, monkeypatch):
    return notified_case(responses_api, signing_key, monkeypatch)


def allow(c, code=CODE_A, activity="act-2", **extra):
    return c.decide(code, activity=activity, reference=REFERENCE, **extra).json()


def row(c, request_id=TURN):
    return c.results.load(request_id)[0]


def hr_rows(c):
    return [key for _, key in c.records.data if key.startswith("hr-")]


def test_a_teams_allow_holds_the_result_as_its_final_reply_and_the_ack_marks_it_sent(results, caplog):
    c = results
    caplog.set_level(logging.DEBUG)
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    held = row(c)
    assert (held.state, held.by, held.until, held.relay_oid, held.agent_id) == (
        "inline", rid("act-2"), c.at() + timedelta(seconds=280), RELAY, c.env.case.remote.target.agent_id)
    c.now[0] += 30
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    assert row(c) == held  # a later poll of the same message never moves until
    complete(c.env, TURN, "機密的三件事。")
    reply = allow(c)
    assert reply == {"state": "done", "text": HEADING + "\n機密的三件事。", "confirm": [TURN], "card": "allowed"}
    # Only the relay that holds the row acknowledges it (an old and a new relay may speak for one Agent).
    assert not c.results.acknowledge(TURN, STRANGER, c.at()) and row(c).state == "inline"
    assert c.ack([TURN]).json() == {"cleared": 1}
    sent = row(c)
    assert sent.model_dump(include={"state", "via", "shape", "sent_at", "attempts"}) == {
        "state": "sent", "via": "reply", "shape": "full", "sent_at": c.at(), "attempts": 0}
    assert c.ack([TURN]).json() == {"cleared": 0}
    assert tp_rows(c.records) == {} and len(c.hitl.submitted) == 1
    assert not any("機密" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("event_first", [True, False])
def test_n13_the_result_event_before_or_after_the_last_poll_never_sends_a_second_result(results, event_first):
    c = results
    allow(c)
    complete(c.env, TURN, "三件事。")
    c.now[0] += 5
    if event_first:
        notice, attempt = c.results.claim(TURN, c.at())
        assert (notice.state, attempt) == ("inline", 0)
    assert allow(c)["confirm"] == [TURN]
    if not event_first:
        # After the last poll, before its acknowledgement: still the Teams reply's.
        assert c.results.claim(TURN, c.at())[1] == 0 and row(c).state == "inline"
    c.ack([TURN])
    for later in (0, 3600):
        notice, attempt = c.results.claim(TURN, c.at() + timedelta(seconds=later))
        assert (notice.state, notice.via, attempt) == ("sent", "reply", 0)


def test_a_lost_ack_lets_the_event_take_the_row_only_after_until_and_30_seconds(results):
    c = results
    allow(c)
    until = row(c).until
    complete(c.env, TURN, "三件事。")
    assert allow(c)["confirm"] == [TURN]
    assert c.results.claim(TURN, until + timedelta(seconds=29))[1] == 0
    notice, attempt = c.results.claim(TURN, until + timedelta(seconds=30))
    assert (notice.state, notice.attempts, notice.shape, attempt) == ("sending", 1, "full", 1)
    # The acknowledgement that arrives after the event took the row changes nothing.
    assert c.ack([TURN]).json() == {"cleared": 0} and row(c) == notice


def test_an_ack_racing_the_event_leaves_exactly_one_owner(results):
    c = results
    allow(c)
    late = row(c).until + timedelta(seconds=31)
    complete(c.env, TURN, "三件事。")
    allow(c)
    replace, outcome = c.records.replace, {}

    def event_lands_first(partition, key, payload, etag):
        c.records.replace = replace
        outcome["event"] = c.results.claim(TURN, late)
        return replace(partition, key, payload, etag)

    c.records.replace = event_lands_first
    assert c.ack([TURN]).json() == {"cleared": 0}
    assert outcome["event"][1] == 1 and row(c).state == "sending"


@pytest.mark.parametrize("reference,text", [(REFERENCE, LATER), (None, LATER_WORKBENCH)])
def test_running_past_the_relays_wait_says_where_the_result_will_come(results, reference, text):
    c = results
    assert c.decide(CODE_A, activity="act-2", **({"reference": reference} if reference else {})).json() == {
        "state": "running", "text": text, "card": "allowed"}


def test_a_relay_not_registered_to_notify_promises_only_the_workbench(responses_api, signing_key, monkeypatch):
    c = notified_case(responses_api, signing_key, monkeypatch, **{NOTIFY_RELAYS_ENV: None})
    assert allow(c) == {"state": "running", "text": LATER_WORKBENCH, "card": "allowed"}


def test_another_card_releases_the_row_at_once_and_its_own_allow_holds_it_again(results):
    c = results
    allow(c)
    c.hitl.card("b" * 64, TURN, wait="background")
    c.now[0] += 20
    assert allow(c) == {"state": "needs_approval", "text": AGAIN, "card": "allowed"}
    released = row(c)
    assert (released.state, released.by, released.until) == ("inline", rid("act-2"), c.at() - timedelta(seconds=30))
    notify_route(c, "b" * 64)
    c.now[0] += 70
    assert allow(c, CODE_B, "act-3") == {"state": "running", "text": LATER, "card": "allowed"}
    moved = row(c)
    assert (moved.state, moved.by, moved.until) == ("inline", rid("act-3"), c.at() + timedelta(seconds=280))


def test_a_released_row_goes_to_the_event_without_waiting_out_the_first_allow(results):
    c = results
    allow(c)
    c.hitl.card("b" * 64, TURN, wait="background")
    allow(c)
    notice, attempt = c.results.claim(TURN, c.at())
    assert (notice.state, attempt) == ("sending", 1)


def test_a_row_the_event_took_answers_that_the_result_comes_on_its_own(results):
    c = results
    allow(c)
    c.now[0] += 311
    assert c.results.claim(TURN, c.at())[1] == 1
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    complete(c.env, TURN, "三件事。")
    assert allow(c) == {"state": "done", "text": ELSEWHERE, "card": "allowed", "card_only": True}
    assert c.ack([TURN]).json() == {"cleared": 0} and row(c).state == "sending"


def test_a_long_result_reply_is_the_same_paragraph_the_proactive_send_will_use(results):
    c = results
    allow(c)
    long = "\n\n".join(f"第 {index} 段。" + "說明" * 400 for index in range(20))
    complete(c.env, TURN, long)
    reply = allow(c)
    assert reply["text"] == result_text("今天的待辦？", long, WORKBENCH)[0]
    assert reply["text"].endswith("（以上是開頭；完整內容在工作台：" + WORKBENCH + "）")
    c.ack([TURN])
    assert (row(c).state, row(c).shape) == ("sent", "summary")


def test_n17_a_deny_in_teams_or_the_workbench_never_creates_a_result_notice(results):
    c = results
    assert c.decide(CODE_A, "deny", reference=REFERENCE).json() == {"state": "done", "text": DENIED, "card": "denied", "card_only": True}
    complete(c.env, TURN, "好，我沒有做。")
    assert c.decide(CODE_A, "deny", reference=REFERENCE).json() == {"state": "done", "text": DENIED, "card": "denied", "card_only": True}
    assert hr_rows(c) == [] and c.results.claim(TURN, c.at()) == (None, 0)
    # The workbench denies card b of another turn first; Teams' allow and deny only read that back.
    c.hitl.card("b" * 64, rid("act-9"), wait="background", status="deny")
    c.hitl.cards["b" * 64].decision = "deny"
    notify_route(c, "b" * 64)
    assert allow(c, CODE_B, "act-3") == {"state": "failed", "text": HANDLED, "card": "denied"}
    assert c.decide(CODE_B, "deny", activity="act-4", reference=REFERENCE).json() == {"state": "done", "text": DENIED, "card": "denied", "card_only": True}
    assert hr_rows(c) == [] and c.results.claim(rid("act-9"), c.at()) == (None, 0)


@pytest.mark.parametrize("flag", [None, "0"])
def test_with_the_result_flag_off_decisions_and_acks_are_pr5s(responses_api, signing_key, monkeypatch, flag):
    c = notified_case(responses_api, signing_key, monkeypatch, **{RESULT_NOTICE_ENV: flag})
    assert allow(c) == {"state": "running", "text": RUNNING, "card": "allowed"}
    complete(c.env, TURN, "三件事。")
    assert allow(c) == {"state": "done", "text": "三件事。", "card": "allowed"}
    assert c.ack([TURN]).json() == {"cleared": 0}
    assert hr_rows(c) == [] and tp_rows(c.records) == {}


def test_a_request_that_never_acknowledges_is_sent_to_the_workbench_and_holds_no_result(results):
    # A group chat or the Copilot window (no X-FA-Relay-Ack): background cards are decided only from a 1:1 chat.
    c = results
    c.acks = False
    assert allow(c) == {"state": "failed", "text": "這一步需要你批准，請到工作台處理。"}
    assert hr_rows(c) == []


@pytest.mark.parametrize("extra,match", [
    ({RESULT_NOTICE_ENV: "true"}, RESULT_NOTICE_ENV),
    ({CARD_NOTICE_ENV: None}, CARD_NOTICE_ENV),
    ({WORKBENCH_URL_ENV: "http://workbench.offline.invalid"}, WORKBENCH_URL_ENV),
])
def test_result_notice_settings_that_cannot_work_stop_relay_startup(responses_api, extra, match):
    with pytest.raises(ValueError, match=match):
        install_teams_relay_routes(responses_api.case.client.app, responses_api.case.composition,
                                   environ=environ("native-a", **extra), records=InMemoryRepository())


# N19: the card's notice and its turn's result are separate rows; neither flow changes the other's.


def card_with_sent_notice(c):
    command, result = create_pending(c)
    pid, turn = result["pending_id"], command.action.call.request_id
    partition = CHAT_PARTITION.format(tenant=c.agent.tenant_id, team=c.agent.team)
    sent = CardNotice(pending_id=pid, agent_id="native-a", state="sent", attempts=1, relay_oid=RELAY, shown=True,
                      sent_at=c.now + timedelta(seconds=61))
    c.records.create(partition, notice_key(pid), sent.model_dump(mode="json"))
    return pid, turn, sent, ResultNotices(c.records, partition)


def test_n19_a_result_that_gives_up_leaves_the_sent_card_notice_alone(notices):
    c = notices
    pid, turn, sent, results = card_with_sent_notice(c)
    results.hold(turn, "native-a", RELAY, rid("act-2"), c.now)
    moment = c.now + timedelta(seconds=310)
    for attempt in (1, 2, 3):
        assert results.claim(turn, moment)[1] == attempt
        moment += timedelta(seconds=121)
    notice, attempt = results.claim(turn, moment)
    assert (notice.state, notice.reason, attempt) == ("gave_up", "failed", 0)
    assert stored(c, pid) == sent


def test_n19_a_card_report_after_the_result_was_sent_changes_neither_row(notices):
    c = notices
    pid, turn, sent, results = card_with_sent_notice(c)
    results.hold(turn, "native-a", RELAY, rid("act-2"), c.now)
    results.reply(turn, "full", RELAY, c.now)
    assert results.acknowledge(turn, RELAY, c.now)
    delivered = results.load(turn)[0]
    c.now += timedelta(seconds=61)
    assert report(c, pid).json() == {"state": "sent"}
    assert stored(c, pid) == sent and results.load(turn)[0] == delivered
    assert {key[:3] for _, key in c.records.data} == {"hn-", "hr-"}
    assert result_key(turn) != notice_key(pid)


def test_a_result_moved_to_another_relays_message_is_marked_sent_by_that_relays_ack(notices):
    c = notices
    _, turn, _, results = card_with_sent_notice(c)
    results.hold(turn, "native-a", RELAY, rid("act-2"), c.now)
    results.hold(turn, "native-a", STRANGER, rid("act-3"), c.now)
    results.reply(turn, "full", STRANGER, c.now)
    assert not results.acknowledge(turn, RELAY, c.now)
    assert results.acknowledge(turn, STRANGER, c.now)
    assert (results.load(turn)[0].state, results.load(turn)[0].relay_oid) == ("sent", STRANGER)


def test_a_released_or_expired_hold_never_lets_a_reply_carry_the_result(notices):
    c = notices
    _, turn, _, results = card_with_sent_notice(c)
    results.hold(turn, "native-a", RELAY, rid("act-2"), c.now)
    assert not results.reply(turn, "full", STRANGER, c.now)[0]
    assert results.reply(turn, "full", RELAY, c.now)[0]
    results.release(turn, rid("act-2"), c.now)
    assert not results.reply(turn, "full", RELAY, c.now)[0]
    assert results.claim(turn, c.now + timedelta(seconds=1))[1] == 1


# N18: a turn that hands off while Teams waits on its allow; the continuation's result is the one sent.


class Sender:
    def __init__(self):
        self.sent = []

    def token(self, *, label):
        return "offline-token"

    def send(self, url, body, token, *, label):
        self.sent.append((url, body.text, label))
        return "sent"


def handed_off(c):
    """Hosted hands TURN to its first continuation: TURN reads ``unknown`` and the continuation owns its outcome."""
    remote = c.env.case.remote
    root = remote.records[TURN]
    remote.records[TURN] = NativeReceipt.model_validate({
        **root.model_dump(), "status": "unknown", "failure_code": "NATIVE_TURN_UNKNOWN", "dispatch": None,
        "continuation_available": True})
    rid_ = continuation_request_id(root.agent_id, root.conversation_id, TURN, 1)
    reference = NativeContinuation(continuation_of=TURN, root_request_id=TURN, attempt=1,
                                   source_submit_digest=root.submit_digest, checkpoint_sha256="c" * 64)
    remote.continuations[TURN] = NativeContinuationView(
        agent_id=root.agent_id, conversation_id=root.conversation_id, original_request_id=TURN, root_request_id=TURN,
        request_id=rid_, continuation=reference, state="admitted", source_hosted_session_id=root.hosted_session_id,
        target_hosted_session_id=root.hosted_session_id)
    submitted = NativeContinuationSubmit(command=root.command.model_copy(update={
        "request_id": rid_, "conversation_id": root.conversation_id}),
                                         capture=root.capture, routine=root.routine, continuation=reference,
                                         state_profile=root.state_profile)
    remote.records[rid_] = NativeReceipt(
        state_profile=submitted.state_profile, agent_id=root.agent_id, conversation_id=root.conversation_id,
        hosted_session_id=root.hosted_session_id, request_id=rid_, command=submitted.command,
        capture=submitted.capture, continuation=reference, routine=root.routine, submit_digest=submitted.sha256,
        capture_digest=submitted.capture.sha256, status="started", turn_number=2,
        response_id="resp-continuation")
    return rid_


def test_n18_a_turn_handed_off_during_the_poll_keeps_the_hold_and_its_continuation_sends_once(results):
    c = results
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    held = row(c)
    continuation = handed_off(c)
    c.now[0] += 30
    # Not the root's own failure: no reply carries anything and no acknowledgement marks the row.
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    assert row(c) == held and c.ack([TURN]).json() == {"cleared": 0}
    complete(c.env, continuation, "三件事。")
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"} and row(c) == held

    agent_id = c.env.case.remote.target.agent_id
    scope = resolve_agent_scope(c.env.case.composition.runtime.store, c.env.case.composition.config, agent_id)
    agent = BehaviorPrincipal(str(scope.tenant_id), "agent-oid", scope.team_id, "agent", agent_id,
                              frozenset({"submit"}))
    turn = NativeHitlTurn(agent_id=agent_id, conversation_id=c.env.case.remote.records[TURN].conversation_id,
                          request_id=continuation)
    sender = Sender()
    events = ResultEvents(c.hitl, c.records, _turns(c.env.case.composition), c.at, sender=sender, workbench=WORKBENCH,
                          relays={agent_id: SimpleNamespace(relay_oid=RELAY, invocations_url=INVOCATIONS)})
    reply, attempt = events.report(agent, turn)
    assert (reply.state, attempt) == ("inline", 0)
    c.now[0] = int((held.until + timedelta(seconds=30)).timestamp())
    for _ in range(2):
        reply, attempt = events.report(agent, turn)
        if attempt:
            events.deliver(agent, turn, attempt)
    assert reply.state == "sent" and attempt == 0
    assert sender.sent == [(INVOCATIONS, HEADING + "\n三件事。", "FA_RESULT_NOTICE_RELAY")]
    sent = row(c)
    assert (sent.state, sent.via) == ("sent", "proactive")
