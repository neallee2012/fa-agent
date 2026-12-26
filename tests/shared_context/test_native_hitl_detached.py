"""ADR-0028 step 2, API half: a detached card outlives its turn, one card per turn and action, and the owner's allow
carries one later call of the same Agent. Signed local HTTP into the real HITL routes and CAS; fake Table only."""

from datetime import timedelta

import pytest

from fastapi import FastAPI

from shared_context.native_hitl_api import ENABLED_ENV, install_native_hitl_routes
from shared_context.native_hitl_wire import (
    DETACHED_MINUTES_ENV, NativeHitlApprovalReference, NativeHitlAuthorize, NativeHitlCall, NativeHitlClose,
    NativeHitlEnd,
    NativeHitlPendingQuery, NativeHitlQuestion, NativeHitlQuestionCreate, NativeHitlTurn, hitl_settings,
)
from test_m3_auth import jwk_client, signing_key  # fixtures
from test_native_card_notice import notices, report, stored  # fixture
from test_native_hitl import decision, error, fail_apply, hitl, post, proposal, read  # fixture
from test_native_hitl_allowed import collect as allowed
from test_native_hitl_attention import attention, collect  # fixture

CARD = timedelta(minutes=30)


def detached(c, rid="alert-one", call_id="call-one", **arguments):
    command = proposal(c, rid=rid, call_id=call_id, request_id="pending-" + rid + "-" + call_id)
    action = command.action.model_copy(update={"arguments": {**command.action.arguments, **arguments}})
    return command.model_copy(update={"wait": "detached", "action": action, "action_digest": action.sha256})


def raise_card(c, rid="alert-one", call_id="call-one", **arguments):
    command = detached(c, rid, call_id, **arguments)
    response = post(c, "/pending", command, c.agent)
    assert response.status_code == 200, response.text
    return command, response.json()["result"]


def reference(command, result):
    return NativeHitlApprovalReference(
        pending_id=result["pending_id"], pending_digest=result["pending_digest"], call=command.action.call)


def decide(c, result, choice="allow_once"):
    response = post(c, "/decisions", decision(c, result, request_id="decide-" + result["pending_id"][:12], choice=choice))
    assert response.status_code == 200, response.text


def end(c, rid):
    turn = NativeHitlTurn(agent_id="native-a", conversation_id="cid-one", request_id=rid)
    assert post(c, "/end", NativeHitlEnd(request_id="end-" + rid, turn=turn), c.agent).status_code == 200


def carry(c, original, held, claim, **arguments):
    """A later turn's call of the same tool, carrying the detached card ``held``."""
    call = NativeHitlCall(**{**original.action.call.model_dump(), "request_id": "later-" + claim,
                             "tool_call_id": "call-" + claim})
    action = original.action.model_copy(update={"call": call,
                                                "arguments": {**original.action.arguments, **arguments}})
    return post(c, "/authorize", NativeHitlAuthorize(
        request_id="claim-" + claim, action=action, action_digest=action.sha256, review=original.review,
        expected_rules_etag=None, effect_token="token-" + claim, detached=held), c.agent)


def turn_page(c, rid):
    query = NativeHitlPendingQuery(turn=NativeHitlTurn(agent_id="native-a", conversation_id="cid-one", request_id=rid))
    response = c.client.post("/native-hitl/v1/turn-pending", json=query.model_dump(mode="json"),
                             headers=c.headers(c.agent))
    assert response.status_code == 200, response.text
    return response.json()


def test_a_detached_card_is_decided_after_its_turn_and_carries_one_later_call_once(hitl):
    c = hitl
    command, card = raise_card(c)
    plain = post(c, "/pending", proposal(c, rid="alert-one", call_id="call-plain", request_id="plain"), c.agent)
    plain = plain.json()["result"]
    end(c, "alert-one")
    view = read(c, card["pending_id"]).json()
    assert view["turn_closed"] and view["attention"]["item_id"] == card["pending_id"]
    page = turn_page(c, "alert-one")
    assert page["closed"] and [item["item_id"] for item in page["attention"]] == [card["pending_id"]]
    error(post(c, "/decisions", decision(c, plain, request_id="plain")), 409, "NATIVE_HITL_TURN_CLOSED")

    decide(c, card)
    allowed = carry(c, command, reference(command, card), "first")
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["result"]["authorization"]["detached"] == reference(command, card).model_dump(mode="json")
    error(carry(c, command, reference(command, card), "again"), 409, "NATIVE_HITL_ALREADY_AUTHORIZED")


def test_the_api_refuses_a_detached_reference_that_does_not_fit(hitl):
    c = hitl
    changed, changed_card = raise_card(c, "alert-changed")
    decide(c, changed_card)
    error(carry(c, changed, reference(changed, changed_card), "changed", command="rm -rf synthetic"),
          409, "NATIVE_HITL_ACTION_CHANGED")

    denied, denied_card = raise_card(c, "alert-denied")
    decide(c, denied_card, "deny")
    error(carry(c, denied, reference(denied, denied_card), "denied"), 403, "NATIVE_HITL_PERMISSION_REQUIRED")

    waiting, waiting_card = raise_card(c, "alert-waiting")
    error(carry(c, waiting, reference(waiting, waiting_card), "undecided"), 403, "NATIVE_HITL_PERMISSION_REQUIRED")

    live = proposal(c, rid="owner-turn", request_id="live")
    live_card = post(c, "/pending", live, c.agent).json()["result"]
    decide(c, live_card)
    error(carry(c, live, reference(live, live_card), "not-detached"), 409, "NATIVE_HITL_ACTION_CHANGED")

    # The card's own call carrying it names its keys twice; the still unused allow runs it once.
    own = NativeHitlAuthorize(
        request_id="claim-own", action=changed.action, action_digest=changed.action_digest, review=changed.review,
        expected_rules_etag=None, effect_token="token-own", detached=reference(changed, changed_card))
    assert post(c, "/authorize", own, c.agent).status_code == 200
    error(carry(c, changed, reference(changed, changed_card), "after-own"), 409, "NATIVE_HITL_ALREADY_AUTHORIZED")


@pytest.mark.parametrize("own_first", [True, False])
def test_one_allow_runs_once_whether_the_cards_own_call_or_a_later_one_claims_it(hitl, own_first):
    c = hitl
    command, card = raise_card(c)
    decide(c, card)
    held = reference(command, card)
    own = NativeHitlAuthorize(
        request_id="claim-own-live", action=command.action, action_digest=command.action_digest,
        review=command.review, expected_rules_etag=None, effect_token="token-own-live", approval=held)
    if own_first:
        error(post(c, "/authorize", own, c.agent), 409, "NATIVE_HITL_ACTION_CHANGED")
        assert carry(c, command, held, "later").status_code == 200
    else:
        assert carry(c, command, held, "later").status_code == 200
        error(post(c, "/authorize", own, c.agent), 409, "NATIVE_HITL_ACTION_CHANGED")


def test_the_agent_cannot_close_an_allowed_card_inside_the_owners_window(hitl):
    c = hitl
    command, card = raise_card(c)

    def close(status, attempt=""):
        return post(c, "/observations", NativeHitlClose(
            request_id="close-" + status + attempt, pending_id=card["pending_id"],
            pending_digest=card["pending_digest"], status=status), c.agent)
    # Undecided, its turn's end does not interrupt it.
    error(close("interrupted", "-pending"), 409, "NATIVE_HITL_STATE_CONFLICT")
    c.now += CARD - timedelta(minutes=1)
    decide(c, card)
    c.now += timedelta(minutes=2)
    assert not read(c, card["pending_id"]).json()["expired"]
    error(close("expired"), 409, "NATIVE_HITL_STATE_CONFLICT")
    assert carry(c, command, reference(command, card), "inside").status_code == 200
    # Used, it cannot be closed as approved, not executed (only an unused allowed card can, ADR-0028 step 2).
    error(close("interrupted"), 409, "NATIVE_HITL_STATE_CONFLICT")

    other, other_card = raise_card(c, "alert-two")
    decide(c, other_card)
    c.now += CARD
    assert read(c, other_card["pending_id"]).json()["expired"]
    assert post(c, "/observations", NativeHitlClose(
        request_id="close-late", pending_id=other_card["pending_id"], pending_digest=other_card["pending_digest"],
        status="expired"), c.agent).status_code == 200


def test_a_detached_card_is_carried_only_in_its_own_conversation(hitl):
    c = hitl
    command, card = raise_card(c)
    decide(c, card)
    call = NativeHitlCall(**{**command.action.call.model_dump(), "conversation_id": "cid-other",
                             "request_id": "elsewhere", "tool_call_id": "call-elsewhere"})
    action = command.action.model_copy(update={"call": call})
    error(post(c, "/authorize", NativeHitlAuthorize(
        request_id="claim-elsewhere", action=action, action_digest=action.sha256, review=command.review,
        expected_rules_etag=None, effect_token="token-elsewhere", detached=reference(command, card)), c.agent),
        409, "NATIVE_HITL_ACTION_CHANGED")
    assert carry(c, command, reference(command, card), "home").status_code == 200


def test_a_call_with_its_own_card_cannot_carry_an_earlier_one(hitl):
    c = hitl
    command, card = raise_card(c)
    decide(c, card)
    later, later_card = raise_card(c, "later-own", "call-own")
    decide(c, later_card, "deny")
    error(post(c, "/authorize", NativeHitlAuthorize(
        request_id="claim-own-denied", action=later.action, action_digest=later.action_digest, review=later.review,
        expected_rules_etag=None, effect_token="token-own-denied", detached=reference(command, card)), c.agent),
        409, "NATIVE_HITL_ACTION_CHANGED")


def test_one_turn_asking_the_same_action_again_gets_the_same_card(hitl):
    c = hitl
    _, card = raise_card(c)
    _, retry = raise_card(c, call_id="call-two")
    assert (retry["pending_id"], retry["status"]) == (card["pending_id"], "pending")
    decide(c, card)
    _, allowed = raise_card(c, call_id="call-three")
    assert (allowed["pending_id"], allowed["status"]) == (card["pending_id"], "allow")
    assert len(turn_page(c, "alert-one")["references"]) == 1

    _, other_args = raise_card(c, call_id="call-four", command="echo other")
    _, other_turn = raise_card(c, "alert-two")
    assert len({card["pending_id"], other_args["pending_id"], other_turn["pending_id"]}) == 3


@pytest.mark.parametrize("spent", ["expired", "denied", "used"])
def test_a_spent_card_no_longer_blocks_a_new_one(hitl, spent):
    c = hitl
    command, card = raise_card(c)
    if spent == "expired":
        c.now += CARD
    elif spent == "denied":
        decide(c, card, "deny")
    else:
        decide(c, card)
        assert carry(c, command, reference(command, card), "used").status_code == 200
    _, fresh = raise_card(c, call_id="call-two")
    assert fresh["pending_id"] != card["pending_id"] and fresh["status"] == "pending"
    _, again = raise_card(c, call_id="call-three")
    assert again["pending_id"] == fresh["pending_id"]


def test_a_carried_card_still_says_it_is_spent_after_its_allow_window(hitl):
    """A continuation may re-call the card's action long after the owner's click: it must learn the card is spent,
    not that it expired, or its runtime never lets it propose the next change."""
    c = hitl
    command, card = raise_card(c)
    decide(c, card)
    assert carry(c, command, reference(command, card), "first").status_code == 200
    c.now += CARD
    error(carry(c, command, reference(command, card), "late"), 409, "NATIVE_HITL_ALREADY_AUTHORIZED")


def test_a_carried_card_closed_as_effect_unknown_still_says_it_is_spent(hitl):
    c = hitl
    command, card = raise_card(c)
    decide(c, card)
    assert carry(c, command, reference(command, card), "first").status_code == 200
    assert post(c, "/observations", NativeHitlClose(
        request_id="close-unknown", pending_id=card["pending_id"], pending_digest=card["pending_digest"],
        status="effect_unknown"), c.agent).status_code == 200
    error(carry(c, command, reference(command, card), "again"), 409, "NATIVE_HITL_ALREADY_AUTHORIZED")


def test_the_allow_window_counts_from_the_owners_click(hitl):
    c = hitl
    start = c.now
    inside, inside_card = raise_card(c, "alert-inside")
    past, past_card = raise_card(c, "alert-past")
    assert read(c, inside_card["pending_id"]).json()["pending"]["expires_at"] == (
        (start + CARD).isoformat().replace("+00:00", "Z"))
    # Past the 600 s background wait, a minute before the card expires.
    c.now = start + CARD - timedelta(minutes=1)
    decide(c, inside_card)
    decide(c, past_card)
    view = read(c, inside_card["pending_id"])
    assert view.status_code == 200, view.text
    assert view.json()["grant"]["expires_at"] == (c.now + CARD).isoformat().replace("+00:00", "Z")
    allowed_at = c.now
    c.now = allowed_at + CARD - timedelta(seconds=1)
    assert carry(c, inside, reference(inside, inside_card), "inside").status_code == 200
    c.now = allowed_at + CARD
    error(carry(c, past, reference(past, past_card), "past"), 410, "NATIVE_HITL_EXPIRED")
    # An allowed card whose window ran out is spent too.
    _, fresh = raise_card(c, "alert-past", call_id="call-two")
    assert fresh["pending_id"] != past_card["pending_id"]


def test_the_card_lifetime_is_its_own_setting(hitl):
    app = FastAPI()
    install_native_hitl_routes(app, hitl.composition, environ={ENABLED_ENV: "1", DETACHED_MINUTES_ENV: "45"})
    assert app.state.native_hitl.wait_seconds == {"background": 600, "interactive": 86400, "detached": 2700}
    assert hitl_settings({ENABLED_ENV: "1"})[3] == 1800
    assert hitl_settings({ENABLED_ENV: "1", DETACHED_MINUTES_ENV: "45"})[3] == 2700
    assert hitl_settings({ENABLED_ENV: "1", DETACHED_MINUTES_ENV: "100000"})[3] == 6_000_000  # the relay's bound
    for value in ("0", "-1", "1.5", "100001", "35791395"):
        with pytest.raises(ValueError):
            hitl_settings({ENABLED_ENV: "1", DETACHED_MINUTES_ENV: value})


def test_a_concurrent_create_loses_cleanly_and_a_retry_converges_on_one_card(hitl, monkeypatch):
    c = hitl
    first, second = detached(c), detached(c, call_id="call-two")
    count, real = 0, c.table.submit_transaction

    def submit(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:  # the second create's apply: the first create commits in between
            c.service.submit(c.agent, first)
        return real(*args, **kwargs)
    monkeypatch.setattr(c.table, "submit_transaction", submit)
    error(post(c, "/pending", second, c.agent), 412, "BEHAVIOR_CONFLICT")
    monkeypatch.undo()
    card = c.service.reconcile(c.agent, first).payload["result"]
    _, retry = raise_card(c, call_id="call-three")
    assert retry["pending_id"] == card["pending_id"]
    assert [ref["pending_id"] for ref in turn_page(c, "alert-one")["references"]] == [card["pending_id"]]


@pytest.mark.parametrize("after", [False, True])
def test_a_lost_create_apply_leaves_no_second_card(hitl, monkeypatch, after):
    c = hitl
    command = detached(c)
    fail_apply(c, monkeypatch, stage=2, after=after)
    error(post(c, "/pending", command, c.agent), 503, "BEHAVIOR_COMMIT_UNKNOWN")
    replay = post(c, "/pending", command, c.agent)
    _, retry = raise_card(c, call_id="call-two")
    if after:
        assert replay.status_code == 200 and replay.json()["result"]["pending_id"] == retry["pending_id"]
    else:
        # The same request ID stays unknown, as every non-closing command does; a new call raises the card.
        error(replay, 503, "BEHAVIOR_COMMIT_UNKNOWN")
    assert [ref["pending_id"] for ref in turn_page(c, "alert-one")["references"]] == [retry["pending_id"]]


def test_a_detached_card_stays_in_team_attention_and_its_notice_is_claimed_at_creation(attention, notices):
    c = attention
    _, card = raise_card(c)
    background = post(c, "/pending", proposal(c, rid="alert-background", request_id="background"), c.agent)
    background = background.json()["result"]
    end(c, "alert-one")
    c.now += timedelta(seconds=61)
    assert {entry["item"]["item_id"] for entry in collect(c)} == {card["pending_id"], background["pending_id"]}
    # Claimed by the API when the card was saved; with no relay here it ends as no_reference, never sent again.
    assert stored(c, card["pending_id"]).reason == "no_reference"
    assert report(c, card["pending_id"]).json() == {"state": "gave_up", "reason": "no_reference"}
    assert report(c, background["pending_id"]).status_code == 202


def test_only_an_approval_card_can_be_detached(hitl):
    c = hitl
    asked = NativeHitlQuestion(call=proposal(c).action.call, question="Which option?", choices=("yes", "no"))
    command = NativeHitlQuestionCreate(request_id="question-one", question=asked, question_digest=asked.sha256)
    body = {**command.model_dump(mode="json"), "wait": "detached"}
    # Known since ADR-0029 for the platform's own question; no assistant may raise one.
    response = c.client.post("/native-hitl/v1/questions", json=body, headers=c.headers(c.agent))
    error(response, 403, "NATIVE_HITL_SCOPE_DENIED")

    routine = detached(c)
    action = routine.action.model_copy(update={
        "category": "routine", "tool": "propose_routine", "target": "conversation:cid-one",
        "arguments": {"local_time": "09:30", "time_zone": "UTC", "content": "Summarise the synthetic notes."}})
    routine = routine.model_copy(update={"action": action, "action_digest": action.sha256})
    error(post(c, "/pending", routine, c.agent), 422, "NATIVE_HITL_INVALID_REQUEST")


def test_the_allowed_log_shows_a_carried_call_as_the_owners_once_approval(attention):
    c = attention
    command, card = raise_card(c)
    end(c, "alert-one")
    c.now += CARD - timedelta(minutes=1)
    decide(c, card)
    c.now += timedelta(minutes=2)  # past the card's own expiry, inside the allow's window
    assert carry(c, command, reference(command, card), "logged").status_code == 200
    [entry], _ = allowed(c)
    assert entry["by"] == "human_once"
    assert entry["approval"] == reference(command, card).model_dump(mode="json")
