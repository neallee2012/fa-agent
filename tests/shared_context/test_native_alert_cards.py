"""ADR-0028 step 2 「修復結果改看卡片紀錄」: an alert incident whose turn raised detached approval cards follows those
cards' records, never the reply's text, and the API closes its cards when it ends. Real alert, HITL, executor and
watch services over signed local HTTP; Hosted and the notify relay are the offline doubles of
test_native_hitl_detached_executor and test_native_alert_watch."""

import json
from datetime import timedelta

import httpx
import pytest

from shared_context.behavior_native_turn_wire import NativeReceipt
from shared_context.native_alert_watch import WINDOW_ENV, AlertWatch, card_fate, card_step
from shared_context.native_detached_executor import EXECUTOR_ENV, executor_content
from shared_context.native_hitl_wire import (
    NativeHitlApprovalReference, NativeHitlAuthorize, NativeHitlCall, NativeHitlClose,
)
from conftest import InMemoryRepository
from relay_source import relay_source
from test_native_alert_ingress import alert, bind, post
from test_native_alert_result_notice import START, notified, texts
from test_native_alert_watch import CLOSE, at, saved, seed
from test_native_hitl_detached_executor import (
    ARGUMENTS, HITL, allow, card_command, executor_rid, executor_turns, raise_card as raise_one, with_hitl)
from test_native_result_notice import WORKBENCH
from instruction_flow_helpers import instruction_models  # fixture
from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from test_m3_auth import jwk_client, signing_key, token  # fixtures
from test_native_alert_ingress import alert_api  # fixture
from test_native_responses_api import responses_api  # fixture
from test_native_routine_api import routine_api  # fixture
from test_native_turn_api import native_api  # fixture

PROPOSE = "結論：VM 被停止\n信心：高\n\n建議下一步\n【需主人批准】啟動 vm-1\n\n處置結果：未執行（待批准）"
START_VM, UNSURE = "execute_resource_action；完整參數在工作台", "execute_resource_action（{}不確定有沒有執行）；完整參數在工作台"
STOP_VM = {**ARGUMENTS, "action": "deallocate"}
ARM = {"request": {"scope": {"type": "ResourceGroup", "subscriptionId": "s", "resourceGroupName": "rg-1"},
                   "providerNamespace": "Microsoft.Compute",
                   "resourceSegments": [{"resourceType": "virtualMachines", "resourceName": "vm-1"}]}}


@pytest.fixture
def carded(request, monkeypatch):
    monkeypatch.setenv(EXECUTOR_ENV, "1")
    case = with_hitl(request.getfixturevalue("alert_api"), monkeypatch, executor=True)
    notified(case, **{WINDOW_ENV: "30"})
    case.clock.alerts._now = case.hitl._now = case.at
    return case


def raise_card(case, turn, arguments, call_id):
    return {**raise_one(case, turn, arguments, call_id), "call_id": call_id, "arguments": arguments}


def raised(case, *arguments, text=PROPOSE):
    """An alert turn that raised one detached card per ``arguments`` and ended: (binding_id, turn, cards)."""
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    cards = [raise_card(case, turn, value, "call-" + str(number)) for number, value in enumerate(arguments)]
    case.remote.text = text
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


def close_outs(case):
    return [text for text in texts(case) if text.startswith(CLOSE)]


def told(case):
    """The close-out bodies in order, each taken by the relay's own model."""
    bodies = [body for _, body in case.calls if body["text"].startswith(CLOSE)]
    for body in bodies:
        relay_source().NOTICE.validate_json(json.dumps(body))
    return bodies


def ran(arguments=ARGUMENTS):
    return {"tool": "execute_resource_action", "target": "mcp-toolbox/execute_resource_action", "arguments": arguments}


@pytest.mark.parametrize("when, told", [
    ("incident open", True), ("alert turn running", True), ("another alert open", False), ("no relay", False),
    ("no chat", False), ("chat unreadable", False)])
def test_the_approved_steps_message_promises_the_alerts_end_only_when_fa_will_tell_the_owner(carded, when, told):
    case = carded
    if when == "another alert open":  # its card still waits; this alert gets no incident if that card runs first
        binding_id = raised(case, STOP_VM)[0]
    else:
        binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert(alert_id="alert-2")).json()["request_id"]
    turn = case.remote.records[rid]
    action = card_command(case, turn, None, "call-1").action
    card = raise_card(case, turn, None, "call-1")
    if when not in {"alert turn running", "another alert open"}:
        case.remote.completed(rid)
        case.clock.tick()
    if when == "no relay":
        case.clock.alerts.result_notice.relays = {}
    if when in {"no chat", "chat unreadable"}:  # the owner never wrote to the Teams bot; or that cannot be read
        case.clock.alerts.result_notice.records = InMemoryRepository() if when == "no chat" else None
    allow(case, card)
    sent = case.remote.records[executor_rid(case, turn, card)].command.content
    assert "最後的回覆像傳簡訊給主人" in sent and ("由 FA 追蹤" in sent) == told
    assert (sent == executor_content(action)) == told  # /pending measures the longest message


def test_a_card_that_ran_starts_the_wait_for_azure_monitor_and_closes_the_incidents_other_card(carded):
    case = carded
    binding_id, turn, (start, stop) = raised(case, None, STOP_VM)
    watch = saved(case, binding_id)
    assert (watch.state, watch.cards) == ("proposed", (start["pending_id"], stop["pending_id"]))
    listed = lambda: [(item["in_flight"], item["watch_state"]) for item in case.client.get(
        case.owner_prefix, headers=case.headers).json()["bindings"]]
    assert listed() == [(None, "proposed")]
    at(case, 5)
    executed(case, turn, start)
    watch = saved(case, binding_id)
    assert (watch.state, watch.started_at, watch.deadline) == (
        "verifying", START + timedelta(minutes=5), START + timedelta(minutes=35))
    assert (state(case, start), state(case, stop)) == ("allow", "interrupted")  # the card that ran is never closed
    refused(decide(case, stop), 409, "NATIVE_HITL_STATE_CONFLICT")
    assert len(executor_turns(case)) == 1
    at(case, 6)
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    case.clock.tick()
    assert saved(case, binding_id).state == "resolved"
    assert listed() == [(None, None)]
    [close_out] = told(case)
    close_out.pop("reference")
    assert close_out == {"kind": "result", "text": CLOSE + "狀態：已解決\n\n解除：17:06（台北時間）\n\n處置",
                         "steps": [ran()], "workbench_url": WORKBENCH}


OLD_RELAY = [lambda: httpx.Response(422, json={"error": "body"}), lambda: httpx.Response(200, json={"state": "sent"})]


def closing_answers(case, answers):
    """``answers`` for the close-out's calls; every other message is sent."""
    relay = case.relay

    def answered(request):
        response = relay(request)
        return answers.pop(0)() if answers and case.calls[-1][1]["text"].startswith(CLOSE) else response

    case.clock.alerts.result_notice.sender.transport = httpx.MockTransport(answered)


def test_an_older_relay_gets_the_close_out_in_words_once_in_the_same_claim(carded):
    case = carded
    closing_answers(case, list(OLD_RELAY))
    binding_id, turn, (card,) = raised(case, ARM)
    executed(case, turn, card, "unknown")
    reason = "原因：批准後的執行沒有確定結果，不確定有沒有改動。我不會再自動改任何東西；要我繼續處理，直接在這裡告訴我，要改東西時會再請你批准"
    stepped, words = told(case)
    head = CLOSE + "狀態：需要你處理\n\n" + reason + "\n\n解除：還沒收到告警解除的通知\n\n處置"
    assert (stepped["text"], stepped["steps"]) == (head, [
        {**ran(ARM), "subject": "vm-1（rg-1）", "uncertain": True}])
    assert words["text"] == head + "：" + UNSURE.format("vm-1，rg-1，") + "\n\n工作台：" + WORKBENCH
    assert "steps" not in words and "workbench_url" not in words
    assert saved(case, binding_id).notified is True
    case.clock.tick()
    assert len(told(case)) == 2


def test_an_unknown_answer_to_the_close_out_sends_no_words_and_its_lease_sends_the_card_again(carded):
    case = carded
    closing_answers(case, [lambda: httpx.Response(500)])
    binding_id, turn, (card,) = raised(case, None)
    at(case, 1)
    executed(case, turn, card, "unknown")
    assert len(told(case)) == 1 and saved(case, binding_id).notified is False
    at(case, 4)
    case.clock.tick()
    assert [body["steps"] for body in told(case)] == [[{**ran(), "uncertain": True}]] * 2
    assert saved(case, binding_id).notified is True


def test_an_older_relay_that_refuses_late_gets_the_words_only_in_the_next_claim(carded):
    case = carded

    def late():
        at(case, 2)
        return OLD_RELAY[0]()

    closing_answers(case, [late, *OLD_RELAY])
    binding_id, turn, (card,) = raised(case, None)
    at(case, 1)
    executed(case, turn, card, "unknown")
    assert len(told(case)) == 1 and saved(case, binding_id).notified is False
    at(case, 4)
    case.clock.tick()
    assert ["steps" in body for body in told(case)] == [True, True, False]
    assert saved(case, binding_id).notified is True


def test_a_card_that_cannot_be_read_does_not_hold_the_close_out_back(carded, monkeypatch, caplog):
    case = carded
    binding_id, turn, (card,) = raised(case, None)
    service, incident = type(case.clock.alerts), type(case.clock.alerts)._incident

    def unread(self, watch):
        if watch.state != "proposed":
            raise RuntimeError("synthetic")
        return incident(self, watch)

    monkeypatch.setattr(service, "_incident", unread)
    executed(case, turn, card, "unknown")
    [words] = told(case)
    assert words["text"].endswith("處置：" + UNSURE.format("") + "\n\n工作台：" + WORKBENCH) and "steps" not in words
    assert "FA_ALERT_CLOSE_OUT_STEPS_UNREAD code=RuntimeError" in caplog.text


@pytest.mark.parametrize("choice,closed,reason", [
    ("deny", "rejected", "你拒絕了這次修復"), (None, "expired", "批准卡逾時沒有處理")])
def test_cards_all_denied_or_all_timed_out_close_the_incident_once_with_a_note(carded, choice, closed, reason):
    case = carded
    binding_id, _, (card,) = raised(case, None)
    if choice:
        assert decide(case, card, choice).status_code == 200
    else:
        at(case, 31)  # past the 30-minute card window; nothing writes expired, the clock reads the time
    case.clock.tick()
    watch = saved(case, binding_id)
    assert (watch.state, watch.reason, watch.notified) == (closed, reason, True)
    [close_out] = close_outs(case)
    assert "處置：無（沒有改任何東西）" in close_out and reason in close_out
    at(case, 90)
    case.clock.tick()
    assert len(close_outs(case)) == 1 and executor_turns(case) == {}


def test_an_allowed_card_whose_executor_turn_ended_without_running_it_closes_as_not_run(carded):
    case = carded
    binding_id, turn, (card,) = raised(case, None)
    allow(case, card)
    ended(case, executor_rid(case, turn, card))
    assert saved(case, binding_id).state == "not_run"
    assert "批准後沒有執行（沒有改任何東西）" in close_outs(case)[0]


def test_an_executor_turn_of_unknown_outcome_hands_the_incident_to_the_owner(carded):
    case = carded
    binding_id, turn, (card,) = raised(case, None)
    executed(case, turn, card, "unknown")
    watch = saved(case, binding_id)
    assert (watch.state, watch.reason) == ("escalated", "批准後的執行沒有確定結果，不確定有沒有改動")
    [close_out] = told(case)
    assert close_out["text"].endswith("\n\n解除：還沒收到告警解除的通知\n\n處置")
    assert close_out["steps"] == [{**ran(), "uncertain": True}]


def test_an_executor_turn_that_only_lost_its_reply_to_the_output_limit_still_waits_for_azure_monitor(carded):
    # 2026-12-25: the approved start had run, yet the owner read "沒有做完" and a close-out that asked them to act.
    case = carded
    binding_id, turn, (start,) = raised(case, None)
    executed(case, turn, start, "unknown", "NATIVE_MODEL_OUTPUT_LIMIT")
    assert saved(case, binding_id).state == "verifying"
    told_owner = [text for text in texts(case) if "你批准的動作已經執行過了" in text]
    assert len(told_owner) == 1 and not close_outs(case)
    assert not any("沒有做完" in text for text in texts(case))


def test_an_output_limit_after_a_call_of_unknown_effect_never_says_it_ran(carded):
    case = carded
    binding_id, turn, (start,) = raised(case, None)
    allow(case, start)
    assert carry(case, turn, start, "exec-call-0").status_code == 200
    close = NativeHitlClose(request_id="close-unknown", pending_id=start["pending_id"],
                            pending_digest=start["pending_digest"], status="effect_unknown")
    closed = case.client.post(HITL + "/observations", json=close.model_dump(mode="json"), headers=case.agent_headers)
    assert closed.status_code == 200, closed.text
    ended(case, executor_rid(case, turn, start), "unknown", "NATIVE_MODEL_OUTPUT_LIMIT")
    assert saved(case, binding_id).state == "escalated"
    assert not any("已經執行過了" in text for text in texts(case))


def test_an_output_limit_before_the_card_was_carried_never_says_it_ran(carded):
    case = carded
    binding_id, turn, (start,) = raised(case, None)
    allow(case, start)
    ended(case, executor_rid(case, turn, start), "unknown", "NATIVE_MODEL_OUTPUT_LIMIT")
    assert saved(case, binding_id).state == "not_run"
    assert not any("已經執行過了" in text for text in texts(case))


def test_one_card_ran_and_one_of_unknown_effect_go_to_the_owner_naming_both(carded):
    case = carded
    binding_id, turn, cards = raised(case, None, STOP_VM)
    for card in cards:
        allow(case, card)
        assert carry(case, turn, card, "exec-" + card["call_id"]).status_code == 200
    case.remote.completed(executor_rid(case, turn, cards[0]))
    ended(case, executor_rid(case, turn, cards[1]), "unknown")
    assert saved(case, binding_id).state == "escalated"
    assert saved(case, binding_id).action == (
        "execute_resource_action；execute_resource_action（不確定有沒有執行）；完整參數在工作台")
    [close_out] = told(case)
    assert close_out["steps"] == [ran(), {**ran(STOP_VM), "uncertain": True}]


def test_once_azure_monitor_resolved_the_incident_a_late_allow_opens_nothing_and_authorize_refuses(carded):
    case = carded
    binding_id, turn, (early, late) = raised(case, None, STOP_VM)
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    allow(case, early)  # before the clock read the resolve: the executor checks the incident itself
    assert executor_turns(case) == {}
    case.clock.tick()
    watch = saved(case, binding_id)
    assert (watch.state, watch.action) == ("resolved", "")
    assert (state(case, early), state(case, late)) == ("interrupted", "interrupted")
    refused(carry(case, turn, early, "exec-early"), 403, "NATIVE_HITL_PERMISSION_REQUIRED")
    refused(decide(case, late), 409, "NATIVE_HITL_STATE_CONFLICT")
    case.clock.tick()
    assert executor_turns(case) == {}
    assert "處置：無（沒有改任何東西）" in close_outs(case)[0]


def test_a_newer_alert_replacing_a_waiting_incident_closes_the_older_cards(carded):
    case = carded
    binding_id, _, (old,) = raised(case, None)
    rid = post(case, binding_id, alert(alert_id="second")).json()["request_id"]
    new = raise_card(case, case.remote.records[rid], STOP_VM, "call-new")
    case.remote.completed(rid)
    case.clock.tick()
    assert saved(case, binding_id).cards == (new["pending_id"],)
    assert (state(case, old), state(case, new)) == ("interrupted", "pending")


@pytest.mark.parametrize("reply", ["結論：批次工作\n信心：中\n根因：排程關機", "結論：批次工作\n信心：中\n\n修復提案：無，不需要改",
                                   "修復提案：\n- 動作：啟動 vm-1\n\n處置結果：已執行"])
def test_a_newer_alert_with_no_card_leaves_the_waiting_incident_as_it_is(carded, reply):
    """ADR-0028 step 3: the reply is never read, so a turn that raised no card opens and replaces nothing."""
    case = carded
    binding_id, _, (old,) = raised(case, None)
    rid = post(case, binding_id, alert(alert_id="second")).json()["request_id"]
    case.remote.text = reply
    case.remote.completed(rid)
    case.clock.tick()
    watch = saved(case, binding_id)
    assert (watch.state, watch.cards, state(case, old)) == ("proposed", (old["pending_id"],), "pending")


def test_a_report_only_watch_saved_before_step_3_gives_way_to_the_next_card_incident(carded):
    case = carded
    binding_id, turn, _ = raised(case)
    seed(case, binding_id, turn.request_id, state="reported", closed_by=turn.request_id, root_cause="排程關機")
    rid = post(case, binding_id, alert(alert_id="second")).json()["request_id"]
    new = raise_card(case, case.remote.records[rid], STOP_VM, "call-new")
    case.remote.completed(rid)
    case.clock.tick()
    watch = saved(case, binding_id)
    assert (watch.state, watch.fix_rid, watch.cards) == ("proposed", rid, (new["pending_id"],))


def test_a_newer_alert_never_replaces_an_incident_whose_card_is_running(carded):
    case = carded
    binding_id, turn, (card,) = raised(case, None)
    allow(case, card)
    assert carry(case, turn, card, "exec-run").status_code == 200
    rid = post(case, binding_id, alert(alert_id="second")).json()["request_id"]
    new = raise_card(case, case.remote.records[rid], STOP_VM, "call-new")
    case.remote.completed(rid)
    case.clock.tick()
    assert (saved(case, binding_id).cards, state(case, new)) == ((card["pending_id"],), "pending")
    ended(case, executor_rid(case, turn, card))
    assert (saved(case, binding_id).state, saved(case, binding_id).action) == ("verifying", START_VM)


def test_a_call_that_lands_while_a_newer_alert_closes_the_older_cards_keeps_the_older_incident(carded, monkeypatch):
    case = carded
    binding_id, turn, (card,) = raised(case, None)
    allow(case, card)
    rid = post(case, binding_id, alert(alert_id="second")).json()["request_id"]
    new = raise_card(case, case.remote.records[rid], STOP_VM, "call-new")
    service = type(case.clock.alerts.hitl())
    close = service.end_detached

    def raced(self, pid):
        assert carry(case, turn, card, "exec-race").status_code == 200
        monkeypatch.setattr(service, "end_detached", close)
        return close(self, pid)

    monkeypatch.setattr(service, "end_detached", raced)
    case.remote.completed(rid)
    case.clock.tick()
    assert (saved(case, binding_id).cards, state(case, card), state(case, new)) == (
        (card["pending_id"],), "allow", "pending")
    ended(case, executor_rid(case, turn, card))
    assert (saved(case, binding_id).state, saved(case, binding_id).action) == ("verifying", START_VM)


def test_a_call_that_lands_while_the_incident_closes_its_cards_is_never_ended_under(carded, monkeypatch):
    case = carded
    binding_id, turn, (card,) = raised(case, None)
    allow(case, card)
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    service = type(case.clock.alerts.hitl())
    close = service.end_detached

    def raced(self, pid):
        assert carry(case, turn, card, "exec-race").status_code == 200
        monkeypatch.setattr(service, "end_detached", close)
        return close(self, pid)

    monkeypatch.setattr(service, "end_detached", raced)
    case.clock.tick()
    assert (saved(case, binding_id).state, state(case, card)) == ("proposed", "allow")
    ended(case, executor_rid(case, turn, card))
    assert saved(case, binding_id).action == START_VM and saved(case, binding_id).state != "proposed"


def next_card(case, turn, card, arguments, call_id):
    """``card``'s executor turn, after carrying it, raises its own detached card (ADR-0028 step 2b)."""
    allow(case, card)
    assert carry(case, turn, card, "exec-" + card["call_id"]).status_code == 200
    return raise_card(case, case.remote.records[executor_rid(case, turn, card)], arguments, call_id)


def test_a_card_the_executor_turn_raised_keeps_the_incident_waiting_until_it_ends(carded):
    case = carded
    binding_id, turn, (check,) = raised(case, {**ARGUMENTS, "action": "runCommand"})
    fix = next_card(case, turn, check, STOP_VM, "call-fix")
    at(case, 5)
    ended(case, executor_rid(case, turn, check))
    assert (saved(case, binding_id).state, state(case, fix)) == ("proposed", "pending")
    assert decide(case, fix, "deny").status_code == 200
    case.clock.tick()
    watch = saved(case, binding_id)
    assert (watch.state, watch.cards) == ("verifying", (check["pending_id"],))
    assert watch.action == START_VM  # one card ran
    at(case, 60)
    case.clock.tick()
    assert [step["arguments"]["action"] for step in told(case)[0]["steps"]] == ["runCommand"]


def test_azure_monitor_resolving_the_incident_closes_the_card_its_executor_turn_raised(carded):
    case = carded
    binding_id, turn, (check,) = raised(case, {**ARGUMENTS, "action": "runCommand"})
    fix = next_card(case, turn, check, STOP_VM, "call-fix")
    ended(case, executor_rid(case, turn, check))
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    case.clock.tick()
    assert (saved(case, binding_id).state, state(case, fix)) == ("resolved", "interrupted")
    refused(decide(case, fix), 409, "NATIVE_HITL_STATE_CONFLICT")


def test_a_card_that_ran_then_a_next_card_left_to_time_out_starts_the_wait_for_azure_monitor(carded):
    case = carded
    binding_id, turn, (check,) = raised(case, {**ARGUMENTS, "action": "runCommand"})
    fix = next_card(case, turn, check, STOP_VM, "call-fix")
    ended(case, executor_rid(case, turn, check))
    at(case, 31)
    case.clock.tick()
    assert (saved(case, binding_id).state, state(case, fix)) == ("verifying", "pending")
    refused(decide(case, fix), 410, "NATIVE_HITL_EXPIRED")


def test_a_newer_alert_never_replaces_an_incident_waiting_on_a_card_its_executor_turn_raised(carded):
    case = carded
    binding_id, turn, (check,) = raised(case, {**ARGUMENTS, "action": "runCommand"})
    fix = next_card(case, turn, check, STOP_VM, "call-fix")
    ended(case, executor_rid(case, turn, check))
    newer = post(case, binding_id, alert(alert_id="alert-2")).json()["request_id"]
    case.remote.completed(newer)
    case.clock.tick()
    raise_card(case, case.remote.records[newer], {**ARGUMENTS, "action": "restart"}, "call-newer")
    case.clock.tick()
    assert (saved(case, binding_id).fix_rid, state(case, fix)) == (turn.request_id, "pending")


def test_the_executor_turns_own_alternatives_close_once_one_runs_and_its_next_card_keeps_the_incident(carded):
    """Two levels under the alert turn: the check's executor offers two fixes; one runs and raises a third card."""
    case = carded
    binding_id, turn, (check,) = raised(case, {**ARGUMENTS, "action": "runCommand"})
    fix = next_card(case, turn, check, STOP_VM, "call-fix")
    first = case.remote.records[executor_rid(case, turn, check)]
    other = raise_card(case, first, {**ARGUMENTS, "action": "restart"}, "call-other")
    ended(case, first.request_id)
    verify = next_card(case, first, fix, {**ARGUMENTS, "action": "start"}, "call-verify")
    case.clock.tick()
    assert (state(case, fix), state(case, other), state(case, verify)) == ("allow", "interrupted", "pending")
    ended(case, executor_rid(case, first, fix))
    assert (saved(case, binding_id).state, state(case, verify)) == ("proposed", "pending")


def test_the_alternatives_one_turn_raised_close_once_one_of_them_runs(carded):
    case = carded
    binding_id, turn, (start, stop) = raised(case, None, STOP_VM)
    allow(case, start)
    assert carry(case, turn, start, "exec-call-0").status_code == 200
    case.clock.tick()
    assert (saved(case, binding_id).state, state(case, start), state(case, stop)) == ("proposed", "allow", "interrupted")


def test_a_turn_with_no_card_opens_no_watch_for_its_text_proposal(carded):
    """ADR-0009: an old image's alert turn proposes in text (待批准) and raises no card; nothing can carry it out."""
    case = carded
    binding_id, _, _ = raised(case)
    assert saved(case, binding_id) is None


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


@pytest.mark.parametrize("fates,resolved,step", [
    (["executed", "uncertain"], False, "escalated"), (["executed", "running"], False, "proposed"),
    (["uncertain", "running"], False, "proposed"), (["executed", "waiting"], False, "proposed"),
    (["executed", "waiting"], True, "verifying"),
    (["uncertain", "waiting"], False, "escalated"),
    (["running", "waiting"], True, "proposed"), (["waiting"], True, "resolved"), (["waiting", "denied"], False, "proposed"),
    (["denied", "denied"], False, "rejected"), (["denied", "unrun"], False, "not_run"),
    (["denied", "expired"], False, "expired"),
])
def test_the_incident_step_follows_the_precedence_of_the_adr(fates, resolved, step):
    assert card_step(fates, resolved) == step


def test_a_watch_with_no_cards_is_saved_as_before():
    watch = AlertWatch(binding_id="b", fix_rid="r" * 64, alert_id="a", alert_rule="r", essentials={},
                       started_at=START)
    assert "cards" not in watch.model_dump(mode="json")
