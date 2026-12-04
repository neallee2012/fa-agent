"""ADR-0018 實作 (dev 2026-12-04): an alert turn's receipt must read back from the platform State store.

The SDK's local State store keeps JSON as written; the platform store does not keep a number's form (``3.0`` returns as
``3``, large integers as doubles) and may drop null members. Hosted's receipt digest covers ``trigger_data``, so the
first alert built from Azure's raw alertContext was admitted (202) and then refused on every read (409
``NATIVE_STATE_INVALID``). Here the local store returns values the way the platform does; the API alert path and the
Hosted admission and read are the real ones.
"""

import json
import logging

import pytest

from shared_context.behavior_native_turn_wire import NativeRead, NativeRoutineSubmit
from shared_context.native_routine_wire import NativeRoutineOrigin, store_stable
from instruction_flow_helpers import instruction_models  # noqa: F401  fixture
from test_native_alert_ingress import (  # noqa: F401  fixtures
    INSTRUCTION, SCOPE, VM, WEBHOOK, alert, alert_api, alert_responses, bind, jwk_client, native_api, post,
    responses_api, routine_api, signing_key, synthetic_standing_v1, token, view_of, webhook_token)
from test_native_responses import responses  # noqa: F401  fixture
from test_native_routine_wire import routine_origin
from test_native_turns import IDENTITY, local_env, native_retry_policy  # noqa: F401  fixtures


def as_numbers_return(value):
    if isinstance(value, dict):
        return {key: as_numbers_return(item) for key, item in value.items()}
    if isinstance(value, list):
        return [as_numbers_return(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > 2**53 - 1:
        return float(value)
    return value


def without_null_members(value):
    if isinstance(value, dict):
        return {key: without_null_members(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [without_null_members(item) for item in value]
    return value


@pytest.fixture(params=[as_numbers_return, without_null_members])
def platform_store(request, monkeypatch):
    """The local State store, read back as the platform store returns JSON."""
    from azure.ai.agentserver.core.storage._local_state import LocalStateStoreBackend

    real = LocalStateStoreBackend._public_item

    def returned(item):
        public = real(item)
        return {**public, "value": request.param(public["value"])} if "value" in public else public

    monkeypatch.setattr(LocalStateStoreBackend, "_public_item", staticmethod(returned))
    return request.param


def metric_alert():
    """A Container App metric alert as Azure Monitor's common alert schema sends it: integral metric value, nulls."""
    body = alert()
    body["data"]["essentials"]["alertRuleId"] = None
    body["data"]["alertContext"] = {
        "properties": None, "conditionType": "SingleResourceMultipleMetricCriteria",
        "condition": {"windowSize": "PT5M", "allOf": [{
            "metricName": "Replicas", "metricNamespace": "microsoft.app/containerapps", "operator": "GreaterThan",
            "threshold": "0", "timeAggregation": "Maximum", "dimensions": [], "metricValue": 3.0,
            "webTestName": None, "sampleCount": 12345678901234567890}],
            "windowStartTime": "2026-12-03T22:48:00.000Z", "windowEndTime": "2026-12-03T22:53:00.000Z"}}
    return body


def api_alert_submission(env, signing_key, body):
    """The ``routine_receive`` the real API sends for ``body`` on the Responses lane, readdressed to the Hosted
    harness's Agent (its RID follows from the origin)."""
    from test_native_responses_api import PREFIX

    case = env.case
    seed = case.client.post(PREFIX + "/submit", headers=case.headers, json={"request_id": "seed", "content": "原始問題"})
    assert seed.status_code == 202, seed.text
    owner = case.c.h.headers(signing_key, "Behavior.Read Behavior.Approve")
    bound = case.client.post(f"/alerts/v1/agents/{case.foundry.target.agent_id}/bindings", headers=owner, json={
        "request_id": "binding-v1", "conversation_id": seed.json()["conversation_id"], "content": INSTRUCTION,
        "scopes": [SCOPE], "enabled": True})
    assert bound.status_code == 200, bound.text
    accepted = case.client.post(WEBHOOK + bound.json()["binding"]["binding_id"], json=body, headers={
        "Authorization": "Bearer " + webhook_token(signing_key)})
    assert accepted.status_code == 202, accepted.text
    sent = [json.loads(call.content) for call in env.calls if b'"routine_receive"' in (call.content or b"")]
    assert len(sent) == 1
    values = sent[0]
    values["routine"]["agent_id"] = IDENTITY.agent_id
    values["command"]["request_id"] = NativeRoutineOrigin.model_validate_json(json.dumps(values["routine"])).request_id
    return NativeRoutineSubmit.model_validate_json(json.dumps(values))


def with_trigger_data(submission, trigger_data):
    values = json.loads(submission.model_dump_json())
    values["routine"]["trigger_data"] = trigger_data
    return NativeRoutineSubmit.model_validate_json(json.dumps(values))


def admit_and_read(harness, submission):
    admitted = harness.invoke(submission)
    read = harness.invoke(NativeRead(request_id=submission.command.request_id))
    return admitted.status_code, read.status_code, read.json()


@pytest.fixture
def routines_on(monkeypatch):
    monkeypatch.setenv("FA_NATIVE_ROUTINES_ENABLED", "1")
    monkeypatch.setenv("FA_NATIVE_HITL_ENABLED", "1")


def test_an_api_built_alert_turn_reads_back_from_the_platform_store(
        alert_responses, signing_key, responses, routines_on, platform_store):
    submission = api_alert_submission(alert_responses, signing_key, metric_alert())
    assert store_stable(submission.routine.trigger_data)
    admitted, read, body = admit_and_read(responses, submission)
    assert (admitted, read, body["status"], body["dispatch"]["state"]) == (202, 200, "accepted", "needs_response")
    for _ in range(2):
        assert responses.invoke(NativeRead(request_id=submission.command.request_id)).status_code == 200
    context = json.loads(submission.routine.trigger_data["alertContext"])
    assert context["condition"]["allOf"][0]["metricValue"] == 3.0 and context["properties"] is None


def raw_trigger_data(submission):
    """What the API sent before 2026-12-04: Azure's alertContext as JSON and ``alertRuleId: null``."""
    return {**submission.routine.trigger_data,
            "alertContext": json.loads(submission.routine.trigger_data["alertContext"]),
            "essentials": {**submission.routine.trigger_data["essentials"], "alertRuleId": None}}


def admitted_unchecked(harness, submission, monkeypatch):
    """Admitted as an image before the store-stable check did."""
    with monkeypatch.context() as earlier:
        earlier.setattr("shared_context.native_routine_wire.store_stable", lambda value: True)
        return harness.invoke(submission)


def test_the_store_reproduces_dev_and_hosted_marks_the_dead_receipt(
        alert_responses, signing_key, responses, routines_on, platform_store, monkeypatch, caplog):
    """The 2026-12-04 dev sequence: admitted, then every read 409; a scheduled run beside it reads back."""
    submission = api_alert_submission(alert_responses, signing_key, metric_alert())
    dead = with_trigger_data(submission, raw_trigger_data(submission))
    assert admitted_unchecked(responses, dead, monkeypatch).status_code == 202
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            read = responses.invoke(NativeRead(request_id=dead.command.request_id))
            assert read.status_code == 409 and read.json()["error"] == {
                "code": "NATIVE_STATE_INVALID", "message": "this receipt can never be read or run",
                "receipt_undecodable": True}
    logged = [record.getMessage() for record in caplog.records
              if record.getMessage().startswith(("FA_NATIVE_RID_UNDECODABLE", "FA_NATIVE_STATE_INVALID"))]
    assert logged == [f"FA_NATIVE_RID_UNDECODABLE request_id_prefix={dead.command.request_id[:8]}"] * 2
    scheduled = routine_origin().model_copy(update={
        "agent_id": IDENTITY.agent_id, "conversation_id": "run-cid", "trigger_data": {},
        "content_sha256": submission.routine.content_sha256})
    run = NativeRoutineSubmit.model_validate_json(submission.model_copy(update={
        "routine": scheduled, "command": submission.command.model_copy(update={"request_id": scheduled.request_id}),
    }).model_dump_json())
    assert admit_and_read(responses, run)[:2] == (202, 200)


def test_a_receipt_saved_before_the_check_still_replays_and_reads(
        alert_responses, signing_key, responses, routines_on, monkeypatch):
    """The check is for a new RID only: an accepted receipt the store kept readable is resent as before."""
    submission = api_alert_submission(alert_responses, signing_key, metric_alert())
    earlier = with_trigger_data(submission, raw_trigger_data(submission))
    assert admitted_unchecked(responses, earlier, monkeypatch).status_code == 202
    again = responses.invoke(earlier)
    assert again.status_code == 202 and again.json()["status"] == "accepted", again.text
    assert responses.invoke(NativeRead(request_id=earlier.command.request_id)).status_code == 200


@pytest.mark.parametrize("trigger_data", [
    {"essentials": {"alertRuleId": None}}, {"metricValue": 3.0}, {"rows": [1, None]}, {"count": 2**53},
])
def test_hosted_refuses_a_new_routine_whose_trigger_data_the_store_would_rewrite(
        alert_responses, signing_key, responses, routines_on, trigger_data):
    submission = with_trigger_data(api_alert_submission(alert_responses, signing_key, alert()), trigger_data)
    admitted = responses.invoke(submission)
    assert admitted.status_code == 422, admitted.text
    assert admitted.json()["error"]["code"] == "NATIVE_ROUTINE_INVALID"
    assert admitted.json()["error"]["not_dispatched"] is True
    missing = responses.invoke(NativeRead(request_id=submission.command.request_id))
    assert missing.status_code == 404 and responses.sdk.calls == []


def test_store_stable_refuses_only_what_the_store_changes():
    assert store_stable({"a": "x", "b": [True, False, 0, -(2**53 - 1), 2**53 - 1, 0.5, 31.1105], "c": {"d": []}})
    for unstable in ({"a": None}, {"a": [None]}, {"a": 1.0}, {"a": -3.0}, {"a": 2**53}, {"a": {"b": -(2**53)}}):
        assert not store_stable(unstable), unstable


@pytest.mark.parametrize("context", [
    {"metricValue": 3.0, "webTestName": None, "count": 2**64, "dimensions": []},
    {"rows": ["值" * 900] * 20, "metricValue": 1.5},
])
def test_alert_trigger_data_is_store_stable_and_keeps_azures_context_as_text(context):
    from shared_context.native_alerts import CommonAlert, alert_trigger_data

    body = alert()
    body["data"]["alertContext"] = context
    data = alert_trigger_data(CommonAlert.model_validate_json(json.dumps(body)), {"count": 2, "recent": [
        {"alertId": "a", "alertRule": "r", "monitorCondition": "Fired", "firedDateTime": "t", "reason": "resolved"}]})
    assert store_stable(data) and "alertRuleId" not in data["essentials"]
    if "alertContext" in data:
        assert json.loads(data["alertContext"]) == context
    else:
        assert json.dumps(context, ensure_ascii=False, separators=(",", ":")).startswith(data["alertContextExcerpt"])


@pytest.mark.parametrize("context", [{"metricValue": 3.0, "webTestName": None}, {"rows": ["值" * 900] * 20}])
def test_an_intent_saved_before_the_fix_is_sent_in_the_current_form(context):
    from shared_context.native_alerts import CommonAlert, alert_trigger_data, stable_trigger_data

    body = alert()
    body["data"]["alertContext"] = context
    current = alert_trigger_data(CommonAlert.model_validate_json(json.dumps(body)), None)
    legacy = {**{key: value for key, value in current.items() if not key.startswith("alertContext")},
              "essentials": {**current["essentials"], "alertRuleId": None}, "alertContext": context}
    assert stable_trigger_data(legacy) == current and stable_trigger_data(current) == current


def hosted_read_refusal(harness, rid):
    """Hosted's real read answer, as the API's native client turns it into a Problem."""
    from types import SimpleNamespace
    from shared_context.behavior_foundry import _turn_refusal

    read = harness.invoke(NativeRead(request_id=rid))
    return _turn_refusal(SimpleNamespace(response=SimpleNamespace(status_code=read.status_code)), read.content, "read")


def test_a_tick_settles_the_alert_hosted_marks_dead_and_nothing_else(
        alert_api, responses, routines_on, platform_store, monkeypatch):
    """The dev RID 263575fd…: Hosted's dead-receipt answer, carried by the API client, frees the binding."""
    from shared_context.native_routines import NativeRoutineService

    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    dead = local_run({"metricValue": 3.0, "webTestName": None})
    assert admitted_unchecked(responses, dead, monkeypatch).status_code == 202
    refusal = hosted_read_refusal(responses, dead.command.request_id)
    assert (refusal.status, refusal.body["error"]["receipt_undecodable"]) == (409, True)

    def read(_client, _rid):
        raise refusal

    monkeypatch.setattr(NativeRoutineService, "_original", staticmethod(read))
    case.clock.tick()
    view = view_of(case, binding_id)
    assert view["in_flight"] is None
    assert (view["unopened"][-1]["request_id"], view["unopened"][-1]["reason"], view["unopened"][-1]["code"]) == (
        rid, "refused", "NATIVE_STATE_INVALID")


def local_run(trigger_data):
    """A routine run of the Hosted harness's own Agent on the Responses lane, opening its own conversation."""
    from test_native_routine_turns import fresh_run

    values = json.loads(fresh_run("run-cid", 0).model_dump_json())
    values["state_profile"] = "foundry-responses-v1"
    values["routine"]["trigger_data"] = trigger_data
    return NativeRoutineSubmit.model_validate_json(json.dumps(values))


@pytest.mark.parametrize("answer", [
    (409, {"code": "NATIVE_STATE_INVALID", "message": "the saved native state has an invalid shape"}),
    (409, {"code": "NATIVE_STATE_INVALID", "message": "x", "receipt_undecodable": "yes"}),
    (502, {"code": "NATIVE_STATE_INVALID", "message": "x", "receipt_undecodable": True}),
])
def test_any_other_state_refusal_keeps_the_alert_in_flight(alert_api, monkeypatch, answer):
    """Not Hosted's dead-receipt mark (a meta or queue decode, a newer image's live receipt, the API's own parse)."""
    from types import SimpleNamespace
    from shared_context.behavior_foundry import _turn_refusal
    from shared_context.native_routines import NativeRoutineService

    status, error = answer
    refusal = _turn_refusal(SimpleNamespace(response=SimpleNamespace(status_code=status)),
                            json.dumps({"error": error}).encode(), "read")
    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]

    def read(_client, _rid):
        raise refusal

    monkeypatch.setattr(NativeRoutineService, "_original", staticmethod(read))
    case.clock.tick()
    assert view_of(case, binding_id)["in_flight"] == rid


def _refused_by_hosted(*_args, **_kwargs):
    """Hosted's 422 before rid:<RID>, as the API's native client carries it."""
    from types import SimpleNamespace
    from shared_context.behavior_foundry import _turn_refusal
    raise _turn_refusal(SimpleNamespace(response=SimpleNamespace(status_code=422)), json.dumps({"error": {
        "code": "NATIVE_ROUTINE_INVALID", "message": "x", "not_dispatched": True}}).encode(), "routine_receive")


def test_a_saved_submission_hosted_refuses_before_any_rid_is_settled_as_refused(alert_api, monkeypatch):
    """An alert an earlier API saved with Azure's raw alertContext and never sent: every resend repeats it."""
    from shared_context.native_alerts import NativeAlertService

    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    with pytest.MonkeyPatch.context() as restart:
        restart.setattr(NativeAlertService, "dispatch_after_reply", lambda self, rid: None)
        rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    monkeypatch.setattr("shared_context.behavior_native_responses_api.submit_native_turn", _refused_by_hosted)
    case.clock.tick()
    view = view_of(case, binding_id)
    assert view["in_flight"] is None
    assert (view["unopened"][-1]["request_id"], view["unopened"][-1]["code"]) == (rid, "NATIVE_ROUTINE_INVALID")


def test_the_same_refusal_after_hosted_holds_the_rid_keeps_the_alert_in_flight(alert_api, monkeypatch):
    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    assert case.remote.records[rid].status == "accepted"
    monkeypatch.setattr("shared_context.behavior_native_responses_api.submit_native_turn", _refused_by_hosted)
    case.clock.tick()
    assert view_of(case, binding_id)["in_flight"] == rid


@pytest.mark.parametrize("trigger_data", [{"threshold": 1.0}, {"topic": None}])
def test_an_owner_cannot_save_a_routine_whose_trigger_data_the_store_would_rewrite(routine_api, trigger_data):
    from test_native_routine_api import daily_definition

    case = routine_api
    path = case.routine_prefix + "/definitions"
    refused = case.client.post(path, json=daily_definition(trigger_data=trigger_data), headers=case.headers)
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "NATIVE_ROUTINE_INVALID", refused.text
    saved = case.client.post(path, json=daily_definition("definition-2", trigger_data={"threshold": 0.5}),
                             headers=case.headers)
    assert saved.status_code == 200, saved.text
