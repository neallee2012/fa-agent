"""ADR-0028 step 2 with ADR-0029: what becomes of an alert's detached approval cards, from their records alone. Real
alert, HITL and executor services over signed local HTTP; Hosted and the notify relay are the offline doubles of
test_native_hitl_detached_executor and test_native_alert_result_notice. How the alert's work goes on from there is in
test_native_alert_work_flow."""

from datetime import timedelta

import pytest

from shared_context.behavior_native_turn_wire import NativeReceipt
from shared_context.native_alert_watch import card_fate
from shared_context.native_detached_executor import EXECUTOR_ENV
from shared_context.native_hitl_wire import (
    NativeHitlApprovalReference, NativeHitlAuthorize, NativeHitlCall, NativeHitlClose,
)
from test_native_alert_ingress import alert, bind, post
from test_native_alert_result_notice import START, notified, texts
from test_native_hitl_detached_executor import (
    ARGUMENTS, HITL, allow, card_command, executor_rid, executor_turns, raise_card as raise_one, with_hitl)
from instruction_flow_helpers import instruction_models  # fixture
from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from test_m3_auth import jwk_client, signing_key, token  # fixtures
from test_native_alert_ingress import alert_api  # fixture
from test_native_responses_api import responses_api  # fixture
from test_native_routine_api import routine_api  # fixture
from test_native_turn_api import native_api  # fixture

STOP_VM = {**ARGUMENTS, "action": "deallocate"}


@pytest.fixture
def carded(request, monkeypatch):
    monkeypatch.setenv(EXECUTOR_ENV, "1")
    case = with_hitl(request.getfixturevalue("alert_api"), monkeypatch, executor=True)
    notified(case)
    case.clock.alerts._now = case.hitl._now = case.at
    return case


def raise_card(case, turn, arguments, call_id):
    return {**raise_one(case, turn, arguments, call_id), "call_id": call_id, "arguments": arguments}


def raised(case, *arguments):
    """An alert turn that raised one detached card per ``arguments`` and ended: (binding_id, turn, cards)."""
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    cards = [raise_card(case, turn, value, "call-" + str(number)) for number, value in enumerate(arguments)]
    case.remote.completed(rid)
    case.clock.tick()
    return binding_id, turn, cards


def carry(case, turn, card, call_id):
    """Hosted's ``/authorize`` from ``card``'s executor turn: the card's own tool and arguments, carrying it."""
    command = card_command(case, turn, card["arguments"], call_id)
    call = NativeHitlCall(**{**command.action.call.model_dump(), "request_id": executor_rid(case, turn, card)})
    action = command.action.model_copy(update={"call": call})
    held = NativeHitlApprovalReference(pending_id=card["pending_id"], pending_digest=card["pending_digest"],
                                       call=command.action.call.model_copy(update={"tool_call_id": card["call_id"]}))
    return case.client.post(HITL + "/authorize", json=NativeHitlAuthorize(
        request_id="claim-" + call_id, action=action, action_digest=action.sha256, review=command.review,
        expected_rules_etag=None, effect_token="token-" + call_id, detached=held).model_dump(mode="json"),
        headers=case.agent_headers)


def executed(case, turn, card, *ending):
    """The owner allows ``card``; its executor turn carries it and ends as ``ending`` says (``ended``)."""
    allow(case, card)
    response = carry(case, turn, card, "exec-" + card["call_id"])
    assert response.status_code == 200, response.text
    ended(case, executor_rid(case, turn, card), *ending)


def ended(case, rid, status="completed", code="NATIVE_TURN_UNKNOWN"):
    if status == "completed":
        case.remote.completed(rid)
    else:
        case.remote.records[rid] = NativeReceipt.model_validate({
            **case.remote.records[rid].model_dump(), "status": "unknown", "failure_code": code})
    case.clock.tick()
    case.clock.tick()


def state(case, card):
    return case.client.get(f"{HITL}/pending/{card['pending_id']}", headers=case.headers).json()["status"]


def decide(case, card, choice="allow_once"):
    rules = case.client.get(HITL + "/rules", headers=case.headers).json()
    return case.client.post(HITL + "/decisions", headers=case.headers, json={
        "request_id": "decide-" + card["pending_id"][:12], "pending_id": card["pending_id"],
        "pending_digest": card["pending_digest"], "choice": choice, "expected_rules_revision": rules["revision"],
        "expected_rules_etag": rules["etag"]})


def refused(response, status, code):
    assert (response.status_code, response.json()["error"]["code"]) == (status, code), response.text


def test_an_executor_turn_that_only_lost_its_reply_to_the_output_limit_says_so(carded):
    # 2026-12-25: the approved start had run, yet the owner read "沒有做完".
    case = carded
    _, turn, (start,) = raised(case, None)
    executed(case, turn, start, "unknown", "NATIVE_MODEL_OUTPUT_LIMIT")
    assert case.executor.fate(start["pending_id"]) == "executed"
    told_owner = [text for text in texts(case) if "你批准的動作已經執行過了" in text]
    assert len(told_owner) == 1
    assert not any("沒有做完" in text for text in texts(case))


def test_an_output_limit_after_a_call_of_unknown_effect_never_says_it_ran(carded):
    case = carded
    _, turn, (start,) = raised(case, None)
    allow(case, start)
    assert carry(case, turn, start, "exec-call-0").status_code == 200
    close = NativeHitlClose(request_id="close-unknown", pending_id=start["pending_id"],
                            pending_digest=start["pending_digest"], status="effect_unknown")
    closed = case.client.post(HITL + "/observations", json=close.model_dump(mode="json"), headers=case.agent_headers)
    assert closed.status_code == 200, closed.text
    ended(case, executor_rid(case, turn, start), "unknown", "NATIVE_MODEL_OUTPUT_LIMIT")
    assert case.executor.fate(start["pending_id"]) == "uncertain"
    assert not any("已經執行過了" in text for text in texts(case))


def test_an_output_limit_before_the_card_was_carried_never_says_it_ran(carded):
    case = carded
    _, turn, (start,) = raised(case, None)
    allow(case, start)
    ended(case, executor_rid(case, turn, start), "unknown", "NATIVE_MODEL_OUTPUT_LIMIT")
    assert case.executor.fate(start["pending_id"]) == "unrun"
    assert not any("已經執行過了" in text for text in texts(case))


def test_a_card_raised_after_its_work_ended_closes_and_a_late_allow_opens_nothing(carded):
    """The owner turned the binding off while an approved step ran; what that step then asks for goes nowhere."""
    case = carded
    binding_id, turn, (check,) = raised(case, None)
    allow(case, check)
    assert carry(case, turn, check, "exec-check").status_code == 200
    bind(case, "binding-off", binding_id=binding_id, expected_version_id="binding-v1", enabled=False)
    case.clock.tick()
    assert case.clock.alerts.work.load(turn.request_id).ended == "stopped"
    first = case.remote.records[executor_rid(case, turn, check)]
    late, other = (raise_card(case, first, value, call_id) for value, call_id in ((STOP_VM, "late"), (None, "other")))
    case.executor.run(late["pending_id"])
    assert (state(case, late), state(case, other)) == ("interrupted", "pending")
    refused(decide(case, late), 409, "NATIVE_HITL_STATE_CONFLICT")
    allow(case, other)
    assert len(executor_turns(case)) == 1 and state(case, other) == "interrupted"
    refused(carry(case, first, other, "exec-other"), 403, "NATIVE_HITL_PERMISSION_REQUIRED")


def test_a_card_of_a_round_belongs_to_the_work_its_alert_opened(carded):
    case = carded
    binding_id, turn, _ = raised(case)
    case.clock.tick()
    [following] = [record for record in case.remote.records.values()
                   if record.routine is not None and record.routine.alert.round == 2]
    card = raise_card(case, following, None, "call-2")
    assert case.clock.alerts.card_ended(card["pending_id"]) is False
    bind(case, "binding-off", binding_id=binding_id, expected_version_id="binding-v1", enabled=False)
    ended(case, following.request_id)
    assert case.clock.alerts.card_ended(card["pending_id"]) is True


def next_card(case, turn, card, arguments, call_id):
    """``card``'s executor turn, after carrying it, raises its own detached card (ADR-0028 step 2b)."""
    allow(case, card)
    assert carry(case, turn, card, "exec-" + card["call_id"]).status_code == 200
    return raise_card(case, case.remote.records[executor_rid(case, turn, card)], arguments, call_id)


def test_the_executor_turns_own_alternatives_close_once_one_runs_and_its_next_card_stays(carded):
    """Two levels under the alert turn: the check's executor offers two fixes; one runs and raises a third card."""
    case = carded
    _, turn, (check,) = raised(case, {**ARGUMENTS, "action": "runCommand"})
    fix = next_card(case, turn, check, STOP_VM, "call-fix")
    first = case.remote.records[executor_rid(case, turn, check)]
    other = raise_card(case, first, {**ARGUMENTS, "action": "restart"}, "call-other")
    ended(case, first.request_id)
    verify = next_card(case, first, fix, {**ARGUMENTS, "action": "start"}, "call-verify")
    case.clock.tick()
    assert (state(case, fix), state(case, other), state(case, verify)) == ("allow", "interrupted", "pending")
    ended(case, executor_rid(case, first, fix))
    assert state(case, verify) == "pending"


@pytest.mark.parametrize("status,used,done,fate", [
    ("pending", False, None, "waiting"), ("deny", False, None, "denied"), ("expired", False, None, "expired"),
    ("allow", False, None, "waiting"), ("allow", True, None, "running"), ("allow", True, "completed", "executed"),
    ("allow", True, "unknown", "uncertain"), ("effect_unknown", True, None, "uncertain"),
    ("allow", False, "completed", "unrun"), ("allow", False, "busy_refused", "unrun"),
    ("allow", False, "refused", "unrun"), ("interrupted", False, None, "unrun"),
])
def test_a_cards_fate_comes_from_its_records(status, used, done, fate):
    later = START + timedelta(minutes=30)
    assert card_fate(status, START, later, later, used, done, later) == fate


def test_time_alone_ends_an_undecided_card_an_unused_allow_or_a_call_no_one_follows_any_more():
    later = START + timedelta(hours=1)
    assert card_fate("pending", START, START, None, False, None, later) == "expired"
    assert card_fate("allow", START, later, START, False, None, later) == "unrun"
    assert card_fate("allow", START, later, later, True, None, START) == "uncertain"
