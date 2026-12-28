"""ADR-0028 step 2, API dispatch: the owner's allow on a detached card opens exactly one executor turn at the card's
RID in the card's conversation, the routine clock resends one a crash dropped, and nothing is sent with the flag off.
Signed local HTTP into the real routine, alert and HITL routes; the Hosted session is the fake transport."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from instruction_flow_helpers import instruction_models  # fixture
from shared_context.behavior_api import _install_error_handlers
from shared_context.behavior_peer_runtime import install_peer_routing
from shared_context.errors import Problem
from shared_context.native_detached_executor import EXECUTOR_ENV, ExecutorDone
from shared_context.native_hitl_api import install_native_hitl_routes
from shared_context.native_hitl_wire import (
    ENABLED_ENV, NativeHitlAction, NativeHitlCall, NativeHitlClose, NativeHitlDecision, NativeHitlPendingCreate,
    NativeHitlReview,
)
from shared_context.native_result_notice import EXECUTOR_HEADING
from shared_context.native_routine_wire import native_executor_request_id
from shared_context.native_teams_relay import follow_chat
from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from test_m3_auth import jwk_client, signing_key, token  # fixtures
from test_native_alert_ingress import alert, alert_api, bind, post  # fixture
from test_native_alert_result_notice import notified, texts
from test_native_routine_api import daily_definition, routine_api  # fixture
from test_native_teams_chat_follow import owner_chat, responses_lane
from test_native_turn_api import native_api  # fixture
from test_team_agent_routing import _register_scope, team_agent  # fixture

HITL = "/native-hitl/v1"
ARGUMENTS = {"resource_id": "/subscriptions/x/resourceGroups/rg-app/providers/Microsoft.Compute/virtualMachines/vm-1",
             "action": "start"}


def with_hitl(case, monkeypatch, *, executor):
    """The alert API of ``alert_api`` with the HITL routes; ``executor`` turns the API dispatcher on."""
    install_native_hitl_routes(case.client.app, case.composition, environ={ENABLED_ENV: "1"})
    case.hitl = case.client.app.state.native_hitl
    case.store = case.composition.runtime.store
    case.executor = getattr(case.client.app.state, "native_detached_executor", None)
    assert (case.executor is not None) == executor
    if executor:
        case.dropped = []
        case.executor.pool = SimpleNamespace(submit=lambda function, *args: function(*args))
    return case


@pytest.fixture
def executor_api(request, monkeypatch):
    monkeypatch.setenv(EXECUTOR_ENV, "1")
    return with_hitl(request.getfixturevalue("alert_api"), monkeypatch, executor=True)


@pytest.fixture
def executor_off(request, monkeypatch):
    return with_hitl(request.getfixturevalue("alert_api"), monkeypatch, executor=False)


def alert_turn(case):
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    case.remote.completed(rid)
    case.clock.tick()  # the alert turn ends and frees its binding
    return case.remote.records[rid]


def card_command(case, turn, arguments, call_id):
    rules = case.client.get(HITL + "/rules", headers=case.headers).json()
    action = NativeHitlAction(
        call=NativeHitlCall(agent_id=turn.agent_id, conversation_id=turn.conversation_id, request_id=turn.request_id,
                            sdk_session_id="sdk-original", tool_call_id=call_id),
        category="mcp", tool="execute_resource_action", target="mcp-toolbox/execute_resource_action",
        arguments=ARGUMENTS if arguments is None else arguments)
    return NativeHitlPendingCreate(
        request_id="pending-" + call_id, action=action, action_digest=action.sha256, wait="detached",
        review=NativeHitlReview(rules_revision=rules["revision"], source="default", outcome="ask"))


def raise_card(case, turn, arguments=None, call_id="call-one"):
    command = card_command(case, turn, arguments, call_id)
    response = case.client.post(HITL + "/pending", json=command.model_dump(mode="json"), headers=case.agent_headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def allow(case, card, choice="allow_once"):
    rules = case.client.get(HITL + "/rules", headers=case.headers).json()
    command = NativeHitlDecision(
        request_id="decide-" + card["pending_id"][:12], pending_id=card["pending_id"],
        pending_digest=card["pending_digest"], choice=choice,
        expected_rules_revision=rules["revision"], expected_rules_etag=rules["etag"])
    response = case.client.post(HITL + "/decisions", json=command.model_dump(mode="json"), headers=case.headers)
    assert response.status_code == 200, response.text


def executor_rid(case, turn, card):
    """Written from the ADR: Team, Agent and card fix it, nothing about the moment it is sent."""
    template = case.c.control.policy.template
    return native_executor_request_id(template.tenant_id, template.team_id, turn.agent_id, card["pending_id"])


def executor_turns(case):
    return {rid: record for rid, record in case.remote.records.items()
            if record.routine is not None and record.routine.executes is not None}


def test_an_allow_opens_one_executor_turn_at_the_cards_rid_in_its_own_conversation(executor_api):
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)
    assert executor_turns(case) == {}
    allow(case, card)
    rid = executor_rid(case, turn, card)
    assert list(executor_turns(case)) == [rid]
    sent = case.remote.records[rid]
    assert sent.conversation_id == turn.conversation_id and sent.routine.alert == turn.routine.alert
    assert sent.routine.executes.pending_id == card["pending_id"]
    assert json.loads(sent.command.content.split("\n", 1)[1]) == {
        "tool": "execute_resource_action", "target": "mcp-toolbox/execute_resource_action", "arguments": ARGUMENTS}
    # It never holds the binding: a new alert opens its own turn while the executor turn runs.
    binding_id = turn.routine.alert.binding_id
    assert case.client.get(f"{case.owner_prefix}/{binding_id}", headers=case.headers).json()["in_flight"] is None
    # Hosted checks the executor turn like any routine turn before it runs.
    check = {"request_id": rid, "conversation_id": sent.conversation_id,
             "definition_sha256": sent.routine.occurrence.definition_sha256}
    path = "/work-policy/v1/native-capabilities/routine/check"
    assert case.client.post(path, json=check, headers=case.agent_headers).status_code == 200
    assert case.client.post(path, json={**check, "conversation_id": "native-cid"},
                            headers=case.agent_headers).status_code == 403


def test_a_card_an_executor_turn_raised_opens_the_next_executor_turn_in_the_same_conversation(executor_api):
    """ADR-0028 step 2b: the executor turn goes on after its card and asks for the next step on a card of its own."""
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)
    allow(case, card)
    first = case.remote.records[executor_rid(case, turn, card)]
    following = raise_card(case, first, {**ARGUMENTS, "action": "deallocate"}, "call-next")
    allow(case, following)
    rid = executor_rid(case, turn, following)
    assert set(executor_turns(case)) == {first.request_id, rid}
    sent = case.remote.records[rid]
    assert sent.conversation_id == turn.conversation_id and sent.routine.alert == turn.routine.alert
    assert sent.routine.executes.pending_id == following["pending_id"]
    assert "接著處理" in sent.command.content


def test_a_crash_between_the_allow_and_the_send_is_sent_once_by_the_clock(executor_api):
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)
    case.executor.pool = SimpleNamespace(submit=lambda *_: None)  # the process stops right after the decision
    allow(case, card)
    assert executor_turns(case) == {}
    case.clock.tick()
    rid = executor_rid(case, turn, card)
    assert list(executor_turns(case)) == [rid]
    first = case.remote.records[rid]
    case.clock.tick()
    case.executor.run(card["pending_id"])
    assert list(executor_turns(case)) == [rid] and case.remote.records[rid].submit_digest == first.submit_digest
    # Once its turn is final the clock no longer touches it, even though the card's allow window is still open.
    case.remote.completed(rid)
    case.clock.tick()
    calls = len(case.remote.calls)
    case.clock.tick()
    assert len(case.remote.calls) == calls


def reads(case, monkeypatch):
    """The store reads of one clock tick, by key."""
    found, read = [], type(case.store).read_record
    with monkeypatch.context() as counting:
        counting.setattr(type(case.store), "read_record", lambda self, key: found.append(key) or read(self, key))
        case.executor.tick(lambda *_, **__: None, float("inf"))
    return found


def test_a_waiting_card_costs_the_clock_few_reads_and_one_with_nothing_left_costs_none(executor_api, monkeypatch):
    """A card may wait a day, so the clock meets each about 1,400 times."""
    case = executor_api
    turn = alert_turn(case)
    waiting = raise_card(case, turn, call_id="call-waiting")
    assert len(reads(case, monkeypatch)) <= 12
    allow(case, waiting, "deny")
    ran_ = raise_card(case, turn, {**ARGUMENTS, "action": "restart"}, "call-ran")
    allow(case, ran_)
    case.remote.completed(executor_rid(case, turn, ran_))
    reads(case, monkeypatch)
    reads(case, monkeypatch)
    assert reads(case, monkeypatch) == []


def test_an_allow_lasts_as_long_as_its_card_did_and_says_when_it_was_given(executor_api):
    """Also across a change of the setting while the card waits."""
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)
    case.executor.pool = SimpleNamespace(submit=lambda *_: None)
    window = case.hitl.wait_seconds["detached"]
    case.hitl.wait_seconds = {**case.hitl.wait_seconds, "detached": 2 * window}
    now = case.hitl._now() + timedelta(minutes=20)
    case.hitl.clock = lambda: now
    allow(case, card)
    assert case.executor.allowed_at(card["pending_id"]) == now
    case.hitl.clock = lambda: now + timedelta(seconds=window + 1)
    assert case.executor.fate(card["pending_id"]) == "unrun"


def test_a_day_long_card_is_still_followed_after_the_setting_goes_back_to_thirty_minutes(executor_api):
    case = executor_api
    turn = alert_turn(case)
    case.hitl.wait_seconds = {**case.hitl.wait_seconds, "detached": 86400}
    card = raise_card(case, turn)
    case.hitl.wait_seconds = {**case.hitl.wait_seconds, "detached": 1800}
    allow(case, card)
    case.remote.completed(executor_rid(case, turn, card))
    assert case.executor.fate(card["pending_id"]) != "unrun"
    case.clock.tick()
    assert case.executor.fate(card["pending_id"]) == "unrun"  # its turn ended, without carrying the call


@pytest.mark.parametrize("resolved", ["12-28 01:00", None, "unread"])
def test_the_turn_is_told_when_the_card_was_raised_and_allowed_and_when_the_alert_resolved(executor_api, resolved):
    case = executor_api
    turn = alert_turn(case)

    def at(_pid):
        if resolved == "unread":
            raise Problem(503, "FOUNDRY_UNAVAILABLE", "synthetic")
        return None if resolved is None else datetime(2026, 12, 27, 17, tzinfo=timezone.utc)
    case.executor.resolved = at
    start = datetime(2026, 12, 27, 6, tzinfo=timezone.utc)
    case.hitl.clock = lambda: start
    card = raise_card(case, turn)
    case.hitl.clock = lambda: start + timedelta(minutes=12)
    allow(case, card)
    said = case.remote.records[executor_rid(case, turn, card)].command.content.split("。")[0]
    assert said == "主人已在批准卡上允許下面這一個動作（台北時間 12-27 14:00 提出，台北時間 12-27 14:12 允許" + (
        "；這則告警已在台北時間 12-28 01:00 解除）" if resolved == "12-28 01:00" else "）")


def test_a_routines_card_waits_until_a_later_run_raises_its_own_and_an_allowed_one_still_runs(executor_api):
    case = executor_api
    due = case.c.h.time.replace(second=0, microsecond=0) + timedelta(minutes=1)
    saved = case.client.post(case.routine_prefix + "/definitions", headers=case.headers, json=daily_definition(
        enabled=True, schedule={"kind": "daily", "time_zone": "UTC", "local_time": due.strftime("%H:%M"),
                                 "every_minutes": 15}))
    assert saved.status_code == 200, saved.text

    def run(at):
        case.c.h.time = at + timedelta(seconds=2)
        rid = case.trigger({"routine_id": "daily-summary", "scheduled_for": at.isoformat()}).json()["request_id"]
        case.remote.completed(rid)
        return case.remote.records[rid]

    case.hitl.wait_seconds = {**case.hitl.wait_seconds, "detached": 86400}
    first = run(due)
    undecided = raise_card(case, first, call_id="call-undecided")
    allowed = raise_card(case, first, {**ARGUMENTS, "action": "restart"}, "call-allowed")
    case.executor.pool = SimpleNamespace(submit=lambda *_: None)
    allow(case, allowed)
    case.executor.run(undecided["pending_id"])
    fate = case.executor.fate
    assert (fate(undecided["pending_id"]), fate(allowed["pending_id"])) == ("waiting", "waiting")
    run(due + timedelta(minutes=15))  # nothing to ask: the card still stands
    case.executor.run(undecided["pending_id"])
    assert fate(undecided["pending_id"]) == "waiting"
    third = run(due + timedelta(minutes=30))
    raise_card(case, third, call_id="call-anew")
    case.c.h.time += timedelta(seconds=5)  # e.g. the next step an earlier run's allowed card asked for
    after = raise_card(case, first, {**ARGUMENTS, "action": "stop"}, "call-after")
    case.executor.run(after["pending_id"])
    assert fate(after["pending_id"]) == "waiting"
    case.hitl.end_detached(allowed["pending_id"], undecided=True)  # the owner's allow came between the read and this
    for card in (undecided, allowed):
        case.executor.run(card["pending_id"])
    assert fate(undecided["pending_id"]) == "unrun" and list(executor_turns(case)) == [executor_rid(case, first, allowed)]


def test_an_undecided_denied_unsendable_or_expired_card_opens_nothing(executor_api, monkeypatch, caplog):
    case = executor_api
    turn = alert_turn(case)
    pending = raise_card(case, turn, call_id="call-pending")
    denied = raise_card(case, turn, arguments={**ARGUMENTS, "action": "stop"}, call_id="call-denied")
    allow(case, denied, "deny")
    # A card whose executor turn could never carry its action is never shown, so never allowed.
    large = card_command(case, turn, {"template": "x" * 9000}, "call-large")
    response = case.client.post(HITL + "/pending", json=large.model_dump(mode="json"), headers=case.agent_headers)
    assert (response.status_code, response.json()["error"]["code"]) == (413, "NATIVE_HITL_CARD_TOO_LARGE")
    case.clock.tick()
    assert executor_turns(case) == {}
    assert case.executor.run(pending["pending_id"]) is None
    # An allow whose send was dropped is not sent after the owner's window ends.
    late = raise_card(case, turn, arguments={**ARGUMENTS, "action": "restart"}, call_id="call-late")
    case.executor.pool = SimpleNamespace(submit=lambda *_: None)
    allow(case, late)
    clock = case.hitl.clock
    case.hitl.clock = lambda: clock() + timedelta(hours=24, minutes=1)
    case.executor.run(late["pending_id"])
    assert executor_turns(case) == {}
    # Nor is one saved before a send that failed (an image that refuses ``executes``): retried only inside the window.
    case.hitl.clock = clock
    case.executor.pool = SimpleNamespace(submit=lambda function, *args: function(*args))
    failed = raise_card(case, turn, arguments={**ARGUMENTS, "action": "deallocate"}, call_id="call-failed")
    sends = []

    def refused(*args, **kwargs):
        sends.append(args[2].request_id)
        raise Problem(422, "NATIVE_REQUEST_INVALID", "an older image")

    monkeypatch.setattr("shared_context.behavior_native_responses_api.submit_native_turn", refused)
    allow(case, failed)
    rid = executor_rid(case, turn, failed)
    assert case.store.read_record(case.executor.key("send", rid)) is not None and sends.count(rid) == 1
    case.clock.tick()
    case.clock.tick()
    # The clock logs a card that keeps failing once, not every minute.
    deferred = [r for r in caplog.records if r.name.endswith("native_routine_clock")
                and r.getMessage().startswith("FA_DETACHED_EXECUTOR_DEFERRED card=" + failed["pending_id"][:8])]
    assert sends.count(rid) == 3 and len(deferred) == 1
    case.hitl.clock = lambda: clock() + timedelta(hours=24, minutes=1)
    case.clock.tick()
    case.executor.run(failed["pending_id"])
    assert sends.count(rid) == 3 and rid not in case.remote.records


def test_an_allowed_card_already_closed_as_approved_not_executed_is_not_sent_after(executor_api):
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)
    case.executor.pool = SimpleNamespace(submit=lambda *_: None)
    allow(case, card)
    closed = NativeHitlClose(request_id="close-unused", pending_id=card["pending_id"],
                             pending_digest=card["pending_digest"], status="interrupted")
    response = case.client.post(HITL + "/observations", json=closed.model_dump(mode="json"), headers=case.agent_headers)
    assert response.status_code == 200, response.text
    case.clock.tick()
    assert executor_turns(case) == {}


def test_with_the_flag_off_an_allow_opens_nothing(executor_off):
    case = executor_off
    turn = alert_turn(case)
    card = raise_card(case, turn)
    allow(case, card)
    case.clock.tick()
    assert executor_turns(case) == {}
    assert case.hitl.detached_executor is None


def done(case, turn, card):
    record = case.store.read_record(case.executor.key("done", executor_rid(case, turn, card)))
    return None if record is None else ExecutorDone.model_validate(record.payload["data"])


def not_run(caplog):
    return [r.getMessage() for r in caplog.records if "FA_DETACHED_EXECUTOR_NOT_RUN" in r.getMessage()]


def test_a_card_whose_conversation_settings_changed_is_closed_once_and_never_sent(executor_api, monkeypatch, caplog):
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)

    def changed(*_args, **_kwargs):
        raise Problem(409, "PROFILE_SELECTION_SOURCES_CHANGED", "the original selected Team skills changed")

    monkeypatch.setattr("shared_context.behavior_native_capture.resolve_routine_capture", changed)
    allow(case, card)
    assert executor_turns(case) == {}
    assert done(case, turn, card) == ExecutorDone(status="refused", reason="PROFILE_SELECTION_SOURCES_CHANGED")
    calls = len(case.remote.calls)
    case.clock.tick()
    case.clock.tick()
    assert len(case.remote.calls) == calls and len(not_run(caplog)) == 1


def test_a_refusal_after_another_sender_saved_the_turn_does_not_close_it(executor_api, monkeypatch, caplog):
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)
    send = case.executor.key("send", executor_rid(case, turn, card))
    read = case.store.read_record

    def changed(*_args, **_kwargs):
        # The other sender saved and sent this turn while this one was checking its settings.
        monkeypatch.setattr(case.store, "read_record", lambda key: object() if key == send else read(key))
        raise Problem(409, "PROFILE_SELECTION_SOURCES_CHANGED", "the original selected Team skills changed")

    monkeypatch.setattr("shared_context.behavior_native_capture.resolve_routine_capture", changed)
    allow(case, card)
    monkeypatch.setattr(case.store, "read_record", read)
    assert done(case, turn, card) is None and not_run(caplog) == []


def test_a_busy_refused_executor_turn_records_why_it_did_not_run(executor_api, caplog):
    """Invocations lane (this fixture): Hosted refuses a queued routine turn once its steering queue stays full."""
    case = executor_api
    turn = alert_turn(case)
    card = raise_card(case, turn)
    allow(case, card)
    rid = executor_rid(case, turn, card)
    case.remote.records[rid] = case.remote.records[rid].model_copy(
        update={"status": "busy_refused", "failure_code": "NATIVE_TURN_BUSY"})
    case.clock.tick()
    case.clock.tick()
    assert done(case, turn, card) == ExecutorDone(status="busy_refused", reason="NATIVE_TURN_BUSY")
    assert len(not_run(caplog)) == 1


def test_an_allow_through_a_registered_agents_prefix_opens_the_executor_turn(executor_api):
    """A registered Agent's app (``/agents/<id>``) has its own HITL service; its allow reaches the one executor."""
    case = executor_api
    root = case.composition
    peer = SimpleNamespace(runtime=root.runtime, verifier=root.verifier, config=root.config,
                           _agent_message_owner=root)
    peer_app = FastAPI()
    install_native_hitl_routes(peer_app, peer, environ={ENABLED_ENV: "1"})
    assert case.executor.hitl is case.hitl and peer_app.state.native_hitl is not case.hitl
    case.client.app.mount("/agents/peer-agent", peer_app)
    turn = alert_turn(case)
    card = raise_card(case, turn)
    rules = case.client.get(HITL + "/rules", headers=case.headers).json()
    command = NativeHitlDecision(
        request_id="decide-peer", pending_id=card["pending_id"], pending_digest=card["pending_digest"],
        choice="allow_once", expected_rules_revision=rules["revision"], expected_rules_etag=rules["etag"])
    response = case.client.post("/agents/peer-agent" + HITL + "/decisions", json=command.model_dump(mode="json"),
                                headers=case.headers)
    assert response.status_code == 200, response.text
    assert list(executor_turns(case)) == [executor_rid(case, turn, card)]


@pytest.mark.parametrize("refusal", ["saved_before_the_bound", "trigger_data_unreadable"])
def test_a_card_that_could_never_be_sent_is_closed_once(executor_api, monkeypatch, caplog, refusal):
    case = executor_api
    turn = alert_turn(case)
    if refusal == "saved_before_the_bound":  # the card was shown while the executor was off
        executor, case.hitl.detached_executor = case.hitl.detached_executor, None
        card = raise_card(case, turn, arguments={"template": "x" * 9000})
        case.hitl.detached_executor = executor
        expected = "NATIVE_HITL_CARD_TOO_LARGE"
    else:
        card = raise_card(case, turn)
        expected = "NATIVE_ROUTINE_INVALID"

        def unreadable(*_args, **_kwargs):
            raise Problem(422, expected, "trigger data the store would rewrite", not_dispatched=True)

        monkeypatch.setattr("shared_context.behavior_native_responses_api.submit_native_turn", unreadable)
    allow(case, card)
    case.clock.tick()
    assert done(case, turn, card) == ExecutorDone(status="refused", reason=expected)
    assert executor_turns(case) == {} and len(not_run(caplog)) == 1


def test_a_registered_agents_allow_through_its_real_prefix_reaches_the_one_executor(team_agent, signing_key):
    """Real peer routing (``/agents/<id>``, ``build_peer``): a registered Agent's card allowed in its own app."""
    case = team_agent
    _register_scope(case)
    queued = []
    case.a.detached_executor = SimpleNamespace(allowed=queued.append, hitl=None)

    def app_for(composition):
        app = FastAPI()
        _install_error_handlers(app)
        install_native_hitl_routes(app, composition, environ={ENABLED_ENV: "1"})
        return app

    app = app_for(case.a)
    install_peer_routing(app, case.a, app_for)
    root = app.state.native_hitl
    owner = case.c.h.headers(signing_key, "Behavior.Read Behavior.Approve")
    agent = {"Authorization": "Bearer " + token(signing_key, {
        "oid": case.target.agent_oid, "idtyp": "app", "roles": ["Behavior.Agent"]}, remove=("scp",))}
    prefix = "/agents/" + case.target.agent_id + HITL
    with TestClient(app, backend_options={"loop_factory": lambda: case.loop}) as browser:
        rules = browser.get(prefix + "/rules", headers=owner).json()
        action = NativeHitlAction(
            call=NativeHitlCall(agent_id=case.target.agent_id, conversation_id="peer-cid", request_id="peer-alert",
                                sdk_session_id="sdk-peer", tool_call_id="call-peer"),
            category="mcp", tool="execute_resource_action", target="mcp-toolbox/execute_resource_action",
            arguments=ARGUMENTS)
        command = NativeHitlPendingCreate(
            request_id="pending-peer", action=action, action_digest=action.sha256, wait="detached",
            review=NativeHitlReview(rules_revision=rules["revision"], source="default", outcome="ask"))
        created = browser.post(prefix + "/pending", json=command.model_dump(mode="json"), headers=agent)
        assert created.status_code == 200, created.text
        card = created.json()["result"]
        decision = NativeHitlDecision(
            request_id="decide-peer", pending_id=card["pending_id"], pending_digest=card["pending_digest"],
            choice="allow_once", expected_rules_revision=rules["revision"], expected_rules_etag=rules["etag"])
        decided = browser.post(prefix + "/decisions", json=decision.model_dump(mode="json"), headers=owner)
        assert decided.status_code == 200, decided.text
    assert queued == [card["pending_id"]]
    assert case.a.detached_executor.hitl is root


# Neal 2026-12-11: the executor turn's reply reaches the owner's Teams chat, under the alert result notice's sender.


@pytest.fixture
def reporting(request, monkeypatch):
    monkeypatch.setenv(EXECUTOR_ENV, "1")
    case = notified(request.getfixturevalue("alert_api"))
    return with_hitl(case, monkeypatch, executor=True)


def reports(case):
    return [text for text in texts(case) if text.startswith(EXECUTOR_HEADING)]


def ran(case):
    """An allowed card whose executor turn then completed with a reply: (turn, card, executor RID)."""
    turn = alert_turn(case)
    card = raise_card(case, turn)
    allow(case, card)
    rid = executor_rid(case, turn, card)
    case.remote.text = "已啟動 vm-1。"
    case.remote.completed(rid)
    return turn, card, rid


def test_an_executor_turns_reply_reaches_the_owners_chat_once_and_the_chat_follows_it(reporting, monkeypatch):
    responses_lane(monkeypatch)
    case = reporting
    turn, card, rid = ran(case)
    follow_chat(owner_chat(case), "conv-other", case.now[0].timestamp())
    case.clock.tick()
    case.clock.tick()
    assert reports(case) == [EXECUTOR_HEADING + "\n已啟動 vm-1。"]
    assert done(case, turn, card).status == "completed" and case.notices.load(rid)[0].state == "sent"
    assert owner_chat(case).followed()[0] == case.remote.records[rid].conversation_id


def test_an_unsettled_send_is_tried_again_by_the_clock_and_never_holds_done(reporting):
    case = reporting
    turn, card, rid = ran(case)
    case.answers.append(lambda: httpx.Response(500))
    case.clock.tick()
    assert done(case, turn, card).status == "completed" and case.notices.load(rid)[0].state == "sending"
    case.clock.tick()
    assert reports(case) == [EXECUTOR_HEADING + "\n已啟動 vm-1。"]  # the failed try only; its lease still holds
    case.now[0] += timedelta(minutes=3)
    case.clock.tick()
    assert reports(case) == [EXECUTOR_HEADING + "\n已啟動 vm-1。"] * 2 and case.notices.load(rid)[0].state == "sent"


def test_an_executor_turn_that_ended_unknown_is_reported_too(reporting):
    case = reporting
    turn = alert_turn(case)
    card = raise_card(case, turn)
    allow(case, card)
    rid = executor_rid(case, turn, card)
    case.remote.records[rid] = case.remote.records[rid].model_copy(update={"status": "unknown", "dispatch": None})
    case.clock.tick()
    case.clock.tick()
    assert done(case, turn, card).status == "unknown"
    assert len(reports(case)) == 1 and case.notices.load(rid)[0].state == "sent"


def test_a_refused_executor_turn_sends_nothing(reporting, monkeypatch):
    case = reporting
    turn = alert_turn(case)
    card = raise_card(case, turn)

    def changed(*_args, **_kwargs):
        raise Problem(409, "PROFILE_SELECTION_SOURCES_CHANGED", "the original selected Team skills changed")

    monkeypatch.setattr("shared_context.behavior_native_capture.resolve_routine_capture", changed)
    allow(case, card)
    case.clock.tick()
    assert done(case, turn, card).status == "refused" and reports(case) == []


def test_a_busy_refused_executor_turn_sends_nothing(reporting):
    case = reporting
    turn = alert_turn(case)
    card = raise_card(case, turn)
    allow(case, card)
    rid = executor_rid(case, turn, card)
    case.remote.records[rid] = case.remote.records[rid].model_copy(
        update={"status": "busy_refused", "failure_code": "NATIVE_TURN_BUSY"})
    case.clock.tick()
    case.clock.tick()
    assert done(case, turn, card).status == "busy_refused" and reports(case) == []


def test_without_the_alert_result_notice_nothing_is_sent(request, monkeypatch):
    monkeypatch.setenv(EXECUTOR_ENV, "1")
    case = with_hitl(notified(request.getfixturevalue("alert_api"), flag="0"), monkeypatch, executor=True)
    turn, card, _ = ran(case)
    case.clock.tick()
    assert case.executor.results() is None and done(case, turn, card).status == "completed"
    assert case.calls == []
