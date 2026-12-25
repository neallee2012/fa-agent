"""ADR-0028: an owner's new skill version or a refusal before the first send never leaves an alert binding busy.

An alert turn opens its own conversation with the Team's current approved version of each skill its binding's
conversation selected; scheduled routines and human conversations keep their captured version. A refusal before the
first send that the next tick would meet again ends that alert and tells the owner once."""

from datetime import timedelta

import httpx
import pytest

from shared_context.behavior_native_capture import resolve_capture, resolve_routine_capture
from shared_context.behavior_assistant_wire import InstructionSubmit
from shared_context.behavior_native_turn_wire import NativeAgentCommand
from shared_context.errors import Problem
from shared_context.native_result_event import message_id
from test_native_capture import _approved_skill, _choose, _follow, _native_conversation, _skill_template
from test_native_alert_ingress import alert, bind, post, view_of
from test_native_alert_result_notice import notified, texts
from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key, token  # fixture
from test_native_turn_api import native_api  # fixture
from test_native_routine_api import routine_api  # fixture
from test_native_responses_api import responses_api  # fixture
from test_native_alert_ingress import alert_api, ALERT_AUDIENCE, AZNS_OID, webhook_token  # fixture


def _home(c):
    """The owner's conversation an alert binding was approved in, with skill version 1 selected."""
    original = _approved_skill(c, "1" * 32, b"Original guide.\n")
    _choose(c, _skill_template(original))
    first = resolve_capture(c.control, c.authority, c.human,
                            InstructionSubmit(request_id="home", content="Bind alerts here."))
    return original, first, _native_conversation(c, first, "home")


def _unattended(c, home, **kwargs):
    command = NativeAgentCommand(request_id="alert-rid", conversation_id=home.conversation_id,
                                 content="Investigate the alert.", model=home.capture.model.id)
    return resolve_routine_capture(c.control, c.authority, command, conversation=home, authorize=lambda: None,
                                   **kwargs)


def test_an_alert_turn_takes_the_new_approved_skill_version_and_its_conversation_continues(synthetic_standing_v1):
    c = synthetic_standing_v1
    _, first, home = _home(c)
    current = _approved_skill(c, "2" * 32, b"Newly approved guide.\n")
    with pytest.raises(Problem) as routine:
        _unattended(c, home)
    assert routine.value.body["error"]["code"] == "PROFILE_SELECTION_SOURCES_CHANGED"
    captured = _unattended(c, home, current_skills=True)
    assert captured.template.skills == (current,)
    assert captured.profile_selection_id == first.profile_selection_id
    assert captured.template.model_dump(exclude={"skills"}) == first.template.model_dump(exclude={"skills"})
    later = _follow(c.control, c, _native_conversation(c, captured, "alert-rid"), "alert-follow")
    assert later.template.skills == (current,)


def test_a_skill_no_longer_approved_still_refuses_the_alert_turn(synthetic_standing_v1):
    from shared_context.m3_auth import HumanApprover
    from shared_context.m3_models import SkillDeactivationInput

    c = synthetic_standing_v1
    original, _, home = _home(c)
    service = c.authority.artifacts
    actor = c.authority.actors[c.control.policy.template.agent_oid]
    service.deactivate_skill(HumanApprover(service.approval.approver_oid, actor.team), actor.team, "receipt-guide",
        service.get(actor, actor.team, "receipt-guide").etag, SkillDeactivationInput(
            schema_version="fa-skill-deactivation-v1", decision_id="d" * 32, version_id=original.version_id,
            sha256=original.sha256, metadata_sha256=original.metadata_sha256))
    with pytest.raises(Problem) as refused:
        _unattended(c, home, current_skills=True)
    assert refused.value.body["error"]["code"] == "PROFILE_SELECTION_SOURCES_CHANGED"


@pytest.fixture
def skilled_alert_api(request, monkeypatch, signing_key):
    """``alert_api`` whose binding conversation was opened with skill version 1 selected."""
    from test_native_routine_api import clock_call
    from test_native_turn_api import submit

    for name, value in {"FA_NATIVE_ROUTINES_ENABLED": "1", "FA_NATIVE_ROUTINE_CLOCK": "api", "FA_ALERT_INGRESS": "1",
                        "FA_ALERT_AUDIENCE": ALERT_AUDIENCE, "FA_ALERT_AZNS_OID": AZNS_OID}.items():
        monkeypatch.setenv(name, value)
    case = request.getfixturevalue("native_api")
    case.original = _approved_skill(case.c, "1" * 32, b"Original guide.\n")
    _choose(case.c, _skill_template(case.original))
    assert submit(case, "human-seed").status_code == 202
    case.remote.completed("human-seed")
    case.headers = case.c.h.headers(signing_key, "Behavior.Read Behavior.Approve")
    case.agent_id = case.foundry.target.agent_id
    case.clock = case.client.app.state.native_routine_clock
    case.clock.agent_ids = lambda: (case.agent_id,)
    case.owner_prefix = f"/alerts/v1/agents/{case.agent_id}/bindings"
    case.webhook_token = webhook_token(signing_key)
    return case


def test_after_a_new_skill_version_the_next_alert_runs_with_it_and_frees_its_binding(skilled_alert_api):
    case = skilled_alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    current = _approved_skill(case.c, "2" * 32, b"Newly approved guide.\n")
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    turn = case.remote.records[rid]
    assert turn.capture.template.skills == (current,)
    assert case.remote.records["human-seed"].capture.template.skills == (case.original,)
    case.remote.completed(rid)
    case.clock.tick()
    assert view_of(case, binding_id)["in_flight"] is None


def _refusing(monkeypatch, status, code):
    def refuse(*_args, **_kwargs):
        raise Problem(status, code, "OFFLINE refused before the first send")
    monkeypatch.setattr("shared_context.behavior_native_capture.resolve_routine_capture", refuse)


@pytest.mark.parametrize(("status", "code"), [
    (409, "PROFILE_SELECTION_SOURCES_CHANGED"), (413, "SKILL_CATALOG_LIMIT"), (422, "NATIVE_PROFILE_UNSUPPORTED")])
def test_a_refusal_before_the_first_send_ends_the_alert_and_frees_the_binding(alert_api, monkeypatch, status, code):
    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    _refusing(monkeypatch, status, code)
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    view = view_of(case, binding_id)
    assert view["in_flight"] is None and view["unopened"][-1]["reason"] == "refused"
    assert all(record.request_id != rid for record in case.remote.records.values())


def test_the_owner_is_told_once_and_the_binding_waits_until_the_message_is_settled(alert_api, monkeypatch):
    case = notified(alert_api)
    binding_id = bind(case)["binding"]["binding_id"]
    _refusing(monkeypatch, 409, "PROFILE_SELECTION_SOURCES_CHANGED")
    case.answers.append(lambda: httpx.Response(503))
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    assert view_of(case, binding_id)["in_flight"] == rid
    case.now[0] += timedelta(minutes=10)
    case.clock.tick()
    assert view_of(case, binding_id)["in_flight"] is None
    sent = texts(case)
    assert len(sent) == 2 and sent[0] == sent[1]
    assert "cpu-high" in sent[-1] and "PROFILE_SELECTION_SOURCES_CHANGED" not in sent[-1]  # only the log has it
    assert case.notices.load(message_id("refused", rid))[0].state == "sent"
    case.clock.tick()
    assert len(texts(case)) == 2


@pytest.mark.parametrize(("status", "code"), [(409, "NATIVE_SESSION_CHANGED"), (403, "NATIVE_TURNS_DISABLED")])
def test_a_refusal_that_may_clear_still_keeps_the_alert_for_the_next_tick(alert_api, monkeypatch, status, code):
    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    _refusing(monkeypatch, status, code)
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    assert view_of(case, binding_id)["in_flight"] == rid
