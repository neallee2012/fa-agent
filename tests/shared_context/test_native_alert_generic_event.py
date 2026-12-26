"""ADR-0028 第 5 步: a ``senders`` binding takes generic events (id, correlation_id, status, details) from any platform.

Same offline doubles as test_native_alert_ingress: signed synthetic tokens, the in-process API and the fake Hosted.
"""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from test_native_alert_ingress import (
    AZNS_OID, INSTRUCTION, SCOPE, WEBHOOK, alert, alert_api, alert_turns, bind, post, sends, webhook_token)
from test_native_alert_result_notice import notified, texts
from test_native_alert_watch import at, saved, seed
from shared_context.native_alert_watch import WINDOW_ENV
from shared_context.native_result_notice import close_out_message
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_turn_api import native_api
from test_native_routine_api import routine_api
from test_native_responses_api import responses_api

SENDER = "77777777-7777-4777-8777-777777777777"
OTHER = "88888888-8888-4888-8888-888888888888"


@pytest.fixture
def generic(alert_api, signing_key):
    case = alert_api
    case.sender_token = webhook_token(signing_key, oid=SENDER, sub=SENDER, appid=SENDER)
    return case


def bind_senders(case, request_id="generic-v1", **changes):
    return bind(case, request_id, scopes=[], senders=[SENDER], **changes)["binding"]["binding_id"]


def event(event_id="ticket-1", **fields):
    return {"id": event_id, **fields}


def send(case, binding_id, body, token=None):
    return post(case, binding_id, body, token=case.sender_token if token is None else token)


def view(case, binding_id):
    return case.client.get(case.owner_prefix + "/" + binding_id, headers=case.headers).json()


# The binding model.


def test_a_binding_saved_before_senders_keeps_its_hash():
    """The hash of this binding on origin/main ceaff551, before ``senders`` existed: it is every alert turn's
    ``definition_sha256``, so a new field must not change it."""
    from shared_context.native_alerts import AlertBinding

    binding = AlertBinding.model_validate_json(json.dumps({
        "request_id": "binding-v1", "binding_id": "b1", "conversation_id": "native-cid", "content": "Only read.",
        "scopes": ["/subscriptions/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/resourceGroups/rg-app"], "enabled": True,
        "tenant_id": "t1", "team_id": "team1", "agent_id": "agent1", "owner_oid": "o1",
        "approved_at": "2026-12-10T00:00:00Z"}))
    assert binding.sha256 == "404d53c6b67ab278f06ab35656a292427066a9bbf1fb9cc39b0835be7f78865b"
    assert "senders" not in binding.model_dump(mode="json")


@pytest.mark.parametrize("changes,code", [
    ({"scopes": [SCOPE], "senders": [SENDER]}, 422),
    ({"scopes": [], "senders": []}, 422),
    ({"scopes": [], "senders": ["not-an-oid"]}, 422),
    ({"scopes": [], "senders": [AZNS_OID]}, 422),
])
def test_a_binding_names_either_scopes_or_senders_and_never_azure_monitors_shared_identity(generic, changes, code):
    case = generic
    body = {"request_id": "bad", "conversation_id": "native-cid", "content": INSTRUCTION, "enabled": True, **changes}
    assert case.client.post(case.owner_prefix, json=body, headers=case.headers).status_code == code


def test_a_senders_binding_keeps_no_scopes_and_canonical_senders(generic):
    case = generic
    saved_binding = bind(case, scopes=[], senders=[SENDER.upper(), SENDER])["binding"]
    assert saved_binding["senders"] == [SENDER] and "scopes" not in saved_binding


# Who may post: token, binding, sender, and only then the body.


def test_a_wrong_sender_a_missing_and_a_disabled_binding_get_the_same_403_before_the_body_is_read(
        generic, signing_key, monkeypatch):
    from shared_context import behavior_team_registry
    from shared_context.errors import Problem

    case = generic
    live = bind_senders(case)
    disabled = bind_senders(case, "generic-off", enabled=False)
    azure = bind(case, "azure-v1")["binding"]["binding_id"]
    other = webhook_token(signing_key, oid=OTHER, sub=OTHER)
    no_role = webhook_token(signing_key, oid=SENDER, sub=SENDER, roles=["Behavior.Agent"])
    # Azure Monitor's shared app, even under an oid the owner listed (the AZNS setting may be unset).
    azns_listed = webhook_token(signing_key, oid=SENDER, sub=SENDER)
    cases = [(live, other), (live, case.webhook_token), (live, azns_listed), (live, no_role),
             ("no-such-binding", case.sender_token),
             ("bad.binding.id", case.sender_token), (disabled, case.sender_token), (azure, case.sender_token)]
    answers = set()
    for binding_id, token in cases:
        # A body the event parser would refuse (422): a 403 proves it was never read.
        for body in ({"no": "id"}, event()):
            refused = send(case, binding_id, body, token=token)
            answers.add((refused.status_code, refused.content, tuple(sorted(refused.headers.items()))))
    with monkeypatch.context() as retired:
        def gone(*args):
            raise Problem(410, "AGENT_RETIRED", "the Agent is retired")
        retired.setattr(behavior_team_registry, "resolve_agent_scope", gone)
        refused = send(case, live, {"no": "id"})
        answers.add((refused.status_code, refused.content, tuple(sorted(refused.headers.items()))))
    assert len(answers) == 1, answers
    status, content, _ = answers.pop()
    assert status == 403 and json.loads(content)["error"]["code"] == "ALERT_SOURCE_DENIED"
    assert alert_turns(case) == {} and view(case, live)["unopened"] == []
    # The same sender and body do reach the live binding.
    assert send(case, live, {"no": "id"}).status_code == 422
    assert send(case, live, event()).status_code == 202


def test_without_the_azns_setting_azure_bindings_refuse_and_generic_ones_still_receive(generic, monkeypatch):
    case = generic
    azure = bind(case, "azure-v1")["binding"]["binding_id"]
    live = bind_senders(case)
    monkeypatch.setattr(case.clock.alerts, "settings", replace(case.clock.alerts.settings, azns_oid=None))
    assert post(case, azure, alert()).status_code == 403
    assert send(case, live, event()).status_code == 202


# Events.


def test_an_event_opens_one_turn_and_a_resend_of_its_id_only_reads_back(generic):
    case = generic
    binding_id = bind_senders(case)
    accepted = send(case, binding_id, event(correlation_id="INC-1", status="new", details={"title": "disk full"}))
    assert accepted.status_code == 202 and accepted.json()["outcome"] == "dispatch"
    rid = accepted.json()["request_id"]
    turn = case.remote.records[rid]
    assert turn.command.content == INSTRUCTION and turn.routine.alert.alert_id == "ticket-1"
    data = turn.routine.trigger_data
    assert data["event"]["id"] == "ticket-1" and data["event"]["correlation_id"] == "INC-1"
    assert json.loads(data["details"]) == {"title": "disk full"}
    before = sends(case)
    resent = send(case, binding_id, event(correlation_id="INC-1", status="new", details={"title": "disk full"}))
    assert resent.status_code == 202 and resent.json() == accepted.json() and sends(case) == before
    changed = send(case, binding_id, event(details={"title": "other"}))
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "ALERT_CONFLICT"


def test_details_with_nulls_and_decimals_reach_the_turn_as_the_same_json(generic):
    from shared_context.native_routine_wire import store_stable

    case = generic
    binding_id = bind_senders(case)
    details = {"assignee": None, "score": 1.0, "ratio": 0.25, "big": 12345678901234567890, "tags": [None, -2.5]}
    rid = send(case, binding_id, event(details=details)).json()["request_id"]
    data = case.remote.records[rid].routine.trigger_data
    assert store_stable(data) and json.loads(data["details"]) == details
    assert '"score":1.0' in data["details"]


def test_an_event_that_finds_the_binding_busy_is_kept_and_gets_the_next_turn(generic):
    case = generic
    binding_id = bind_senders(case)
    first = send(case, binding_id, event("ticket-1")).json()["request_id"]
    busy = send(case, binding_id, event("ticket-2", correlation_id="INC-2"))
    assert busy.status_code == 202 and busy.json()["outcome"] == "binding_busy"
    send(case, binding_id, event("ticket-3", details={"title": "disk full"}))
    # Its own resolved finds it while it waits.
    assert send(case, binding_id, event("close", correlation_id="INC-2", status="resolved")).json()["outcome"] == "resolved"
    assert list(alert_turns(case)) == [first]
    case.remote.completed(first)
    case.clock.tick()
    case.clock.tick()
    assert set(alert_turns(case)) == {first, busy.json()["request_id"]}
    waiting = case.remote.records[busy.json()["request_id"]].routine.trigger_data["unopened_since_last_turn"]
    [other] = waiting["recent"]
    assert (waiting["count"], other["alertId"]) == (1, "ticket-3") and "disk full" in other["detailsExcerpt"]


def test_resolved_matches_the_open_event_by_correlation_and_otherwise_is_ignored(generic):
    case = generic
    binding_id = bind_senders(case)
    opened = send(case, binding_id, event("ticket-1", correlation_id="INC-1")).json()["request_id"]
    unknown = send(case, binding_id, event("close-x", correlation_id="INC-9", status="resolved"))
    assert unknown.status_code == 202 and unknown.json()["outcome"] == "ignored"
    assert view(case, binding_id)["unopened"] == []
    # A resolved never waits on the busy binding: it is the open event's own Resolved.
    first = send(case, binding_id, event("close-1", correlation_id="INC-1", status=" Resolved\n"))
    assert first.status_code == 202 and first.json()["outcome"] == "resolved"
    again = send(case, binding_id, event("close-2", correlation_id="INC-1", status="resolved", details={"n": 2}))
    assert again.status_code == 202 and again.json() == first.json()
    unopened = view(case, binding_id)["unopened"]
    assert [(item["reason"], item["alert_id"]) for item in unopened] == [("resolved", "ticket-1")]
    assert list(alert_turns(case)) == [opened]
    # Once the event ended there is nothing open to clear.
    case.remote.completed(opened)
    case.clock.tick()
    late = send(case, binding_id, event("close-3", correlation_id="INC-1", status="resolved"))
    assert late.json()["outcome"] == "ignored"


def test_a_refusal_before_sending_closes_a_generic_event_like_an_alert(generic):
    from shared_context.native_alerts import NativeAlertService

    case = generic
    binding_id = bind_senders(case)
    with pytest.MonkeyPatch.context() as restart:
        restart.setattr(NativeAlertService, "dispatch_after_reply", lambda self, rid: None)
        assert send(case, binding_id, event(correlation_id="INC-1")).status_code == 202
    bind(case, "generic-v2", binding_id=binding_id, expected_version_id="generic-v1", scopes=[], senders=[SENDER],
         enabled=False)
    case.clock.tick()
    assert alert_turns(case) == {}
    current = view(case, binding_id)
    assert current["in_flight"] is None and current["unopened"][-1]["reason"] == "refused"
    assert current["unopened"][-1]["alert_rule"] == "INC-1"


@pytest.mark.parametrize("fields,name", [({"correlation_id": "INC-7"}, "INC-7"), ({}, "ticket-1")])
def test_the_result_message_names_a_generic_event_by_its_correlation_id_or_id(generic, fields, name):
    case = notified(generic)
    rid = send(case, bind_senders(case), event(**fields)).json()["request_id"]
    case.remote.completed(rid)
    case.clock.tick()
    assert texts(case)[-1].startswith(f"告警「{name}」（觸發）處理結果：")


def test_trigger_data_stays_within_the_bound_whatever_the_event_sizes():
    from datetime import datetime, timezone

    from shared_context.native_alert_event import GenericEvent, event_trigger_data
    from shared_context.native_alerts import TRIGGER_DATA_BYTES, _size
    from shared_context.native_routine_wire import store_stable

    worst = "\x01" * 256
    received = datetime(2026, 12, 10, tzinfo=timezone.utc)
    unopened = {"count": 20, "recent": [{"alertId": worst, "alertRule": "😀" * 100, "monitorCondition": "Fired",
                                          "firedDateTime": received.isoformat(), "reason": "binding_busy"}] * 5}
    for details in (None, "x", {"blob": "😀" * 9000}, [None, 0.5] * 3000):
        source = GenericEvent(id=worst, correlation_id="😀" * 256, status="\x02" * 64, details=details)
        data = event_trigger_data(source, received, unopened)
        assert _size(data) <= TRIGGER_DATA_BYTES and store_stable(data)
        assert data["event"]["id"] == worst


def test_a_generic_events_watch_keeps_its_name_for_the_close_out_and_no_rule_to_match(watched_generic):
    from types import SimpleNamespace

    case = watched_generic
    binding_id = bind_senders(case)
    rid = send(case, binding_id, event(correlation_id="INC-1")).json()["request_id"]
    alerts = case.clock.alerts
    watch = alerts._cards_raised(alerts._intent(rid), SimpleNamespace(agent_id=view(case, binding_id)["binding"]["agent_id"]),
                                 ("a" * 64,))
    assert watch.alert_rule == "" and close_out_message(watch.model_copy(update={"state": "expired"}), "").startswith(
        "告警「INC-1」\n\n狀態：")


# With the watch and the Teams result on (ADR-0023): opened, fixed, resolved, then reopened as a new event.


@pytest.fixture
def watched_generic(generic):
    case = notified(generic, **{WINDOW_ENV: "30"})
    case.clock.alerts._now = case.at
    return case


def test_the_same_correlation_opened_resolved_then_reopened_with_a_new_id_is_a_new_event(watched_generic):
    case = watched_generic
    binding_id = bind_senders(case)
    first = send(case, binding_id, event("ticket-1", correlation_id="INC-1")).json()["request_id"]
    case.remote.completed(first)
    case.clock.tick()
    assert view(case, binding_id)["in_flight"] is None and texts(case), "the result went to Teams"
    seed(case, binding_id, first, state="verifying", alert_id="ticket-1", deadline=case.at() + timedelta(minutes=30))
    watch = saved(case, binding_id)
    assert (watch.state, watch.fix_rid, watch.alert_id) == ("verifying", first, "ticket-1")
    at(case, 5)
    assert send(case, binding_id, event("close-1", correlation_id="INC-1", status="resolved")).json()[
        "outcome"] == "resolved"
    at(case, 6)
    case.clock.tick()
    assert saved(case, binding_id).state == "resolved"
    reopened = send(case, binding_id, event("ticket-1-reopen", correlation_id="INC-1"))
    assert reopened.status_code == 202 and reopened.json()["outcome"] == "dispatch"
    assert set(alert_turns(case)) == {first, reopened.json()["request_id"]}


def test_an_event_that_waits_is_saved_before_its_202_and_sent_again_is_the_same_one(generic, monkeypatch):
    """Its sender was told 503 to send it again before ADR-0029; a 202 now ends its duty, so nothing may be lost."""
    case = generic
    binding_id = bind_senders(case)
    first = send(case, binding_id, event("ticket-1")).json()["request_id"]
    store = case.clock.alerts.store
    with monkeypatch.context() as down:
        def refuse(*_, **__):
            raise OSError("synthetic")
        down.setattr(type(store), "transact", refuse)
        lost = send(case, binding_id, event("ticket-2"))
        assert (lost.status_code, lost.json()["error"]["code"]) == (503, "ALERT_UNCONFIRMED")
    replies = [send(case, binding_id, event("ticket-2")) for _ in range(3)]
    assert {(item.status_code, item.json()["outcome"]) for item in replies} == {(202, "binding_busy")}
    case.remote.completed(first)
    for _ in range(2):
        case.clock.tick()
    waited = replies[0].json()["request_id"]
    assert list(alert_turns(case)) == [first, waited]
    case.remote.completed(waited)
    case.clock.tick()
    assert send(case, binding_id, event("ticket-2")).json()["request_id"] == waited
    case.clock.tick()
    assert list(alert_turns(case)) == [first, waited]
