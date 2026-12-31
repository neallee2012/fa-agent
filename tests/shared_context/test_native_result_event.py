"""ADR-0020 PR7, API side: ``POST /native-hitl/v1/result-notices`` decides whether a background turn's result goes to the
owner's Teams chat and sends it there at most once. The native turn API and its gateway, the Teams relay routes,
``CardNotice`` and ``ResultNotice`` CAS are real; the Team data Table, Hosted, the HITL answers
(test_native_teams_relay.FakeHitl, as in PR5 and PR6), the relay's HTTP and the managed identity token are offline
doubles. The route's caller checks run on the real HITL service."""

from datetime import timedelta
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from conftest import InMemoryRepository
from shared_context.behavior_auth import BehaviorPrincipal
from shared_context.behavior_team_registry import resolve_agent_scope
from shared_context.native_card_notice import notice_key
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, NATIVE_HITL_PREFIX, RESULT_NOTICE_ENV, NativeHitlTurn
from shared_context.native_card_notice import NotifyRelayClient
from shared_context.native_result_event import ResultEvents, _turns, install_result_notice_routes
from shared_context.native_result_notice import EXECUTOR_HEADING
from shared_context.native_teams_reach import RelayReference, TeamsReach, notify_relays, reach_key
from shared_context.native_teams_relay import teams_relay_agents
from shared_context.slack_entry import slack_key
from slack_helpers import slack_case, slack_environ
from test_native_teams_relay import RELAY, complete, rid, token
from test_native_teams_relay_background import AGAIN, notify_route
from test_native_result_notice import (
    ELSEWHERE, HEADING, INVOCATIONS, LATER, REFERENCE, TURN, allow, environ, hr_rows, notified_case, row,
)
from test_native_card_notice_send import Token
from test_native_responses_api import responses_api
from test_native_turn_api import native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_hitl import create_pending, hitl

PATH = NATIVE_HITL_PREFIX + "/result-notices"
RESULT = "三件事。"
SENT_TEXT = HEADING + "\n" + RESULT


def events(c, *, reach=True, **extra):
    """The result route on the relay case's app, sharing its Team data Table and clock."""
    c.calls, c.answers, c.token = [], [], Token()
    app, composition = c.env.case.client.app, c.env.case.composition
    agent_id = c.env.case.remote.target.agent_id

    def relay(request):
        if request.url.host == "slack.com":
            return c.slack.fake(request)
        c.calls.append((str(request.url), json.loads(request.content)))
        return c.answers.pop(0)() if c.answers else httpx.Response(200, json={"state": "sent"})

    c.relay = relay
    install_result_notice_routes(app, composition, environ=environ(agent_id, **extra), records=c.records,
                                 credential=c.token, relay_transport=httpx.MockTransport(relay), clock=c.at)
    scope = resolve_agent_scope(composition.runtime.store, composition.config, agent_id)
    c.agent = BehaviorPrincipal(str(scope.tenant_id), scope.identity.oid, scope.team_id, "agent", scope.identity.actor,
                                frozenset({"read", "submit"}))
    c.turn = NativeHitlTurn(agent_id=agent_id, conversation_id=c.env.case.remote.records[TURN].conversation_id,
                            request_id=TURN)
    if reach:
        partition = next(partition for partition, key in c.records.data if key.startswith("hn-"))
        TeamsReach(c.records, partition, agent_id, reach_key(RELAY, agent_id, c.owner)).remember(
            RelayReference.model_validate(REFERENCE), 1)
    return c


def report(c, turn=None, *, headers=None):
    agent = {"Authorization": "Bearer " + token(c.signing_key, {
        "oid": c.env.case.c.control.policy.template.agent_oid, "idtyp": "app", "roles": ["Behavior.Agent"]},
        remove=("scp",))}
    return c.env.case.client.post(PATH, json=(turn or c.turn).model_dump(mode="json"), headers=headers or agent)


@pytest.fixture
def results(responses_api, signing_key, monkeypatch):
    c = events(notified_case(responses_api, signing_key, monkeypatch))
    c.signing_key = signing_key
    return c


def workbench_allow(c, pid="a" * 64):
    card = c.hitl.cards[pid]
    card.status, card.decision = "allow", "allow_once"


def sent_texts(c):
    return [body["text"] for _, body in c.calls]


# N15: the owner allowed in the workbench.


def test_n15_a_notified_card_allowed_in_the_workbench_sends_the_result_to_teams_once(results, caplog):
    c = results
    caplog.set_level(logging.DEBUG)
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    response = report(c)
    assert (response.status_code, response.json()) == (202, {"state": "sending"})
    assert c.calls == [(INVOCATIONS + "?api-version=v1", {"kind": "result", "reference": REFERENCE, "text": SENT_TEXT})]
    assert c.token.scopes == ["https://ai.azure.com/.default"]
    sent = row(c)
    assert sent.model_dump(include={"state", "via", "shape", "attempts", "relay_oid", "sent_at"}) == {
        "state": "sent", "via": "proactive", "shape": "full", "attempts": 1, "relay_oid": RELAY, "sent_at": c.at()}
    c.now[0] += 3600
    assert report(c).json() == {"state": "sent"}
    assert len(c.calls) == 1 and row(c) == sent
    assert not any(RESULT in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("alert", [None, "alert"])
def test_the_result_of_a_turn_that_carried_out_a_card_does_not_quote_fas_own_instruction(results, monkeypatch, alert):
    c, ended = results, ResultEvents._ended

    def executor(self, turn):
        gateway, owner, receipt = ended(self, turn)
        return gateway, owner, receipt.model_copy(update={"routine": SimpleNamespace(alert=alert, executes="card")})

    monkeypatch.setattr(ResultEvents, "_ended", executor)
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    assert report(c).status_code == 202
    assert sent_texts(c) == [EXECUTOR_HEADING + "\n" + RESULT]


@pytest.mark.parametrize("notice,decision", [
    (None, "allow_once"), ("gave_up", "allow_once"), ("sending", "allow_once"), ("sent", "deny"), ("sent", None)])
def test_n15_n17_without_a_notified_card_the_owner_allowed_the_result_stays_in_the_workbench(
        responses_api, signing_key, monkeypatch, notice, decision):
    c = notified_case(responses_api, signing_key, monkeypatch)
    pid = "a" * 64
    c.records.data.pop(next(key for key in c.records.data if key[1] == notice_key(pid)))
    if notice is not None:
        notify_route(c, pid, notice)
    card = c.hitl.cards[pid]
    card.decision, card.status = decision, {"allow_once": "allow", "deny": "deny"}.get(decision, "pending")
    # A card of another turn, notified and allowed, never counts for this one.
    c.hitl.card("c" * 64, rid("act-9"), wait="background")
    notify_route(c, "c" * 64)
    workbench_allow(c, "c" * 64)
    c = events(c, reach=False)
    c.signing_key = signing_key
    complete(c.env, TURN, RESULT)
    assert report(c).json() == {"state": "not_needed"}
    assert hr_rows(c) == [] and c.calls == []


def test_n15_without_the_owners_chat_address_the_result_gives_up_and_nothing_is_sent(
        responses_api, signing_key, monkeypatch):
    c = events(notified_case(responses_api, signing_key, monkeypatch), reach=False)
    c.signing_key = signing_key
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    assert report(c).json() == {"state": "sending"}
    assert (row(c).state, row(c).reason) == ("gave_up", "no_reference")
    assert c.calls == [] and c.token.scopes == []
    assert report(c).json() == {"state": "gave_up", "reason": "no_reference"}


# ADR-0006 補充 (Slack): the owner chose another place for notices after the card went out.


@pytest.mark.parametrize("to_slack", [True, False])
def test_a_result_goes_where_the_owner_has_notices_now(responses_api, signing_key, monkeypatch, to_slack):
    c = notified_case(responses_api, signing_key, monkeypatch)
    pid, agent_id = "a" * 64, c.env.case.remote.target.agent_id
    c.slack = slack_case(c, signing_key)
    events(c, **slack_environ())
    c.signing_key = signing_key
    c.slack.link()
    c.slack.owner({"action": "notices", "on": to_slack})
    if not to_slack:  # the card's notice went to Slack
        [(partition, key)] = [key for key in c.records.data if key[1] == notice_key(pid)]
        notice = c.records.get(partition, key)
        c.records.replace(partition, key, {**notice.payload, "relay_oid": slack_key(agent_id)}, notice.etag)
    before = c.slack.fake.said()
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    assert report(c).json() == {"state": "sending"}
    in_slack = c.slack.fake.said()[len(before):]
    assert (in_slack, sent_texts(c)) == (([SENT_TEXT], []) if to_slack else ([], [SENT_TEXT]))
    assert (row(c).state, row(c).relay_oid) == ("sent", slack_key(agent_id) if to_slack else RELAY)
    assert report(c).json() == {"state": "sent"}


# N13 and N14: the owner allowed in Teams.


@pytest.mark.parametrize("event_first", [True, False])
def test_n13_a_turn_ending_within_the_relays_wait_is_answered_once_by_the_allow_message(results, event_first):
    c = results
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    complete(c.env, TURN, RESULT)
    c.now[0] += 5
    if event_first:
        assert report(c).json() == {"state": "inline"}
    reply = allow(c)
    assert reply == {"state": "done", "text": SENT_TEXT, "confirm": [TURN], "card": "allowed"}
    if not event_first:
        assert report(c).json() == {"state": "inline"}
    assert c.ack([TURN]).json() == {"cleared": 1}
    for later in (0, 3600):
        c.now[0] += later
        assert report(c).json() == {"state": "sent"}
    assert c.calls == [] and (row(c).state, row(c).via) == ("sent", "reply")


def test_n13_a_lost_ack_sends_the_result_once_more_after_the_hold(results):
    c = results
    allow(c)
    complete(c.env, TURN, RESULT)
    assert allow(c)["text"] == SENT_TEXT
    c.now[0] += 280 + 29
    assert report(c).json() == {"state": "inline"} and c.calls == []
    c.now[0] += 1
    assert report(c).json() == {"state": "sending"}
    assert sent_texts(c) == [SENT_TEXT] and (row(c).state, row(c).via) == ("sent", "proactive")


def test_n14_a_turn_running_past_the_relays_wait_sends_its_result_on_its_own(results):
    c = results
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    c.now[0] += 280
    assert allow(c) == {"state": "running", "text": LATER, "card": "allowed"}
    complete(c.env, TURN, RESULT)
    c.now[0] += 30
    assert report(c).json() == {"state": "sending"}
    assert sent_texts(c) == [SENT_TEXT]
    # The relay stopped polling long ago; any later poll of that message only says where the result went.
    assert allow(c) == {"state": "done", "text": ELSEWHERE, "card": "allowed", "card_only": True}
    assert c.ack([TURN]).json() == {"cleared": 0}
    assert (row(c).state, row(c).via) == ("sent", "proactive") and len(c.calls) == 1


def test_n14_another_card_releases_the_hold_and_its_workbench_allow_sends_the_result_at_once(results):
    c = results
    allow(c)
    c.hitl.card("b" * 64, TURN, wait="background")
    c.now[0] += 20
    assert allow(c) == {"state": "needs_approval", "text": AGAIN, "card": "allowed"}
    notify_route(c, "b" * 64)
    workbench_allow(c, "b" * 64)
    complete(c.env, TURN, RESULT)
    c.now[0] += 5
    assert report(c).json() == {"state": "sending"}
    assert sent_texts(c) == [SENT_TEXT] and row(c).via == "proactive"


# At most one delivery: two replicas, an unknown outcome, a refusal.


def test_two_api_replicas_reporting_at_once_wake_the_relay_once(results):
    c = results
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    env = environ(c.turn.agent_id)
    relays, sender = notify_relays(env, teams_relay_agents(env)), NotifyRelayClient(c.token, httpx.MockTransport(c.relay))
    replicas = [ResultEvents(c.hitl, c.records, _turns(c.env.case.composition), c.at, relays=relays, sender=sender,
                             workbench=None) for _ in range(2)]
    create, outcome = c.records.create, {}

    def the_other_replica_lands_first(partition, key, payload):
        c.records.create = create
        outcome["other"] = replicas[1].report(c.agent, c.turn)
        return create(partition, key, payload)

    c.records.create = the_other_replica_lands_first
    first = replicas[0].report(c.agent, c.turn)
    assert (outcome["other"][1], first[1]) == (1, 0)
    assert first[0].state == "sending"
    replicas[1].deliver(c.agent, c.turn, 1)
    replicas[0].deliver(c.agent, c.turn, 1)
    assert len(c.calls) == 1 and row(c).state == "sent"


def test_an_unknown_outcome_is_claimed_again_after_its_lease_and_gives_up_after_three_attempts(results):
    c = results
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    c.answers += [lambda: httpx.Response(200, json={"state": "failed"}),
                  lambda: httpx.Response(504), lambda: (_ for _ in ()).throw(httpx.ReadTimeout("offline"))]
    assert report(c).json() == {"state": "sending"}
    c.now[0] += 119
    assert report(c).json() == {"state": "sending"} and len(c.calls) == 1
    for attempt in (2, 3):
        c.now[0] += 121
        assert report(c).json() == {"state": "sending"}
        assert len(c.calls) == attempt and row(c).attempts == attempt
    c.now[0] += 121
    assert report(c).json() == {"state": "gave_up", "reason": "failed"}
    assert len(c.calls) == 3


def test_a_blocked_chat_is_final(results):
    c = results
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    c.answers.append(lambda: httpx.Response(200, json={"state": "blocked"}))
    assert report(c).json() == {"state": "sending"}
    c.now[0] += 600
    assert report(c).json() == {"state": "gave_up", "reason": "blocked"}
    assert len(c.calls) == 1


def test_a_turn_still_running_is_refused_and_nothing_is_written(results):
    c = results
    workbench_allow(c)
    response = report(c)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "RESULT_NOTICE_NOT_ENDED")
    assert hr_rows(c) == [] and c.calls == []


# The flag and the caller.


@pytest.mark.parametrize("flag", [None, "0"])
def test_with_the_flag_off_there_is_no_route(responses_api, signing_key, monkeypatch, flag):
    c = notified_case(responses_api, signing_key, monkeypatch, **{RESULT_NOTICE_ENV: flag})
    c = events(c, **{RESULT_NOTICE_ENV: flag})
    c.signing_key = signing_key
    complete(c.env, TURN, RESULT)
    assert report(c).status_code == 404
    assert hr_rows(c) == []


@pytest.mark.parametrize("extra,match", [
    ({RESULT_NOTICE_ENV: "true"}, RESULT_NOTICE_ENV), ({CARD_NOTICE_ENV: None}, CARD_NOTICE_ENV)])
def test_settings_that_cannot_work_stop_startup(hitl, extra, match):
    with pytest.raises(ValueError, match=match):
        install_result_notice_routes(hitl.app, hitl.composition, environ=environ("native-a", **extra),
                                     records=InMemoryRepository())
    with pytest.raises(ValueError, match="FA_NATIVE_HITL_ENABLED"):
        install_result_notice_routes(FastAPI(), hitl.composition, environ=environ("native-a"))


def test_a_row_of_another_agent_for_the_same_rid_is_refused_and_left_as_it_is(results):
    c = results
    workbench_allow(c)
    complete(c.env, TURN, RESULT)
    c.results.hold(TURN, "native-b", RELAY, "tr-" + "b" * 40, c.at())
    c.now[0] += 3600
    before = c.records.data[next(key for key in c.records.data if key[1].startswith("hr-"))]
    response = report(c)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "NATIVE_HITL_SCOPE_DENIED")
    assert c.records.data[next(key for key in c.records.data if key[1].startswith("hr-"))] == before
    assert c.calls == [] and c.token.scopes == []
    # Claimed by Agent B's own event in the meantime: Agent A's send after its 202 neither sends nor settles it.
    claimed, attempt = c.results.claim(TURN, c.at())
    ResultEvents(c.hitl, c.records, _turns(c.env.case.composition), c.at, relays={}, sender=None,
                 workbench=None).deliver(c.agent, c.turn, attempt)
    assert (attempt, row(c)) == (1, claimed) and c.calls == []


@pytest.mark.parametrize("who,status,code", [
    ("other_agent", 403, "NATIVE_HITL_SCOPE_DENIED"), ("other_team", 403, "NATIVE_HITL_SCOPE_DENIED"),
    ("owner", 403, "NATIVE_HITL_AGENT_ONLY")])
def test_only_the_turns_own_agent_reports_it(hitl, who, status, code):
    c = hitl
    create_pending(c)

    def never(agent_id):
        raise AssertionError("the turn is read only after the caller is checked")

    install_result_notice_routes(c.app, c.composition, environ={CARD_NOTICE_ENV: "1", RESULT_NOTICE_ENV: "1"},
                                 records=InMemoryRepository(), turns=never)
    turn = NativeHitlTurn(agent_id="native-a", conversation_id="cid-one", request_id="rid-one")
    response = c.client.post(PATH, json=turn.model_dump(mode="json"), headers=c.headers(getattr(c, who)))
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
