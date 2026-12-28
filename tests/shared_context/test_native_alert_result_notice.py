"""ADR-0018 x ADR-0020: an ended alert turn sends one result message to the owner's Teams chat through the Agent's
notify relay (``FA_ALERT_RESULT_NOTICE=1``), and frees its binding only once that message is sent or given up.

The API app, the routine clock, ``NativeAlertService`` and ``ResultNotice`` CAS are real; the Team data Table, Hosted,
the relay's HTTP and the managed identity token are offline doubles."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import json
import logging

import httpx
import pytest
from fastapi import FastAPI

from conftest import InMemoryRepository
from shared_context.behavior_native_turn_wire import NativeContinuationSubmit, NativeReceipt, continuation_request_id
from shared_context.behavior_team_registry import resolve_agent_scope
from shared_context.native_card_notice import WORKBENCH_URL_ENV
from shared_context.native_continuation_wire import NativeContinuation, NativeContinuationView
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, RESULT_NOTICE_ENV, NativeHitlTurn
from shared_context.native_result_event import ALERT_RESULT_NOTICE_ENV, install_alert_result_notice, message_id
from shared_context.native_result_notice import OPENING_BYTES, ResultNotices, _cut, _size, alert_text, teams_lines
from shared_context.native_teams_reach import RelayReference, TeamsReach, reach_key
from shared_context.native_teams_relay import CHAT_PARTITION, TEXT
from test_native_alert_ingress import alert, bind, post, view_of
from test_native_card_notice_send import Token
from test_native_result_notice import INVOCATIONS, REFERENCE, WORKBENCH, environ
from test_native_teams_relay import RELAY
from test_native_turn_api import submit
from test_native_alert_ingress import alert_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_turn_api import native_api
from test_native_routine_api import routine_api
from test_native_responses_api import responses_api

RULE = "cpu-high"
RESULT = "CPU 升高來自批次工作。\n\n建議：先看排程。"
HEADING = "告警「cpu-high」（Sev3，觸發）處理結果："
OPENING = "（以上是開頭，完整內容在工作台）"
TOO_LONG = "（結果太長，完整內容在工作台）"
FAILED = "助理沒查完就停了，這則告警還沒有結論。原因：系統沒有記到主因（細節在工作台那則訊息的「詳細」）。請到工作台看查到哪裡；要它再查，請在這裡寫出要查什麼。"
BUSY = "助理當時正忙，沒有處理這則告警，也不會自動補查。要它查，請在這裡寫出要查什麼。"
START = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
ESSENTIALS = {"alertRule": RULE, "severity": "Sev3"}
# ADR-0023 「告警事實訊息」 of test_native_alert_ingress.alert(): sent once while the alert turn runs.
FACTS = ("告警「cpu-high」（Sev3，觸發）\n\n資源：vm-1\n\n觸發時間：2026-12-03 09:02（台北時間）\n\n"
         "助理正在查原因，查完會把回覆傳給你。")
CLOSE = "告警「cpu-high」（Sev3）\n\n"  # how each message of an alert's work starts


def settings(agent_id, flag="1", **extra):
    """The relay settings of ADR-0020 without any FA_NATIVE_HITL_* flag: the alert notice needs none of them."""
    return environ(agent_id, **{CARD_NOTICE_ENV: None, RESULT_NOTICE_ENV: None, ALERT_RESULT_NOTICE_ENV: flag,
                                **extra})


def notified(case, *, flag="1", reach=True, **extra):
    case.records, case.calls, case.answers, case.token = InMemoryRepository(), [], [], Token()
    case.now = [START]
    case.at = lambda: case.now[0]

    def relay(request):
        case.calls.append((str(request.url), json.loads(request.content)))
        return case.answers.pop(0)() if case.answers else httpx.Response(200, json={"state": "sent"})

    case.relay = relay
    case.environ = settings(case.agent_id, flag, **extra)
    install_alert_result_notice(case.clock.alerts, case.client.app, case.composition, environ=case.environ,
                                records=case.records, credential=case.token,
                                relay_transport=httpx.MockTransport(relay), clock=case.at)
    scope = resolve_agent_scope(case.composition.runtime.store, case.composition.config, case.agent_id)
    case.partition = CHAT_PARTITION.format(tenant=str(scope.tenant_id), team=scope.team_id)
    case.notices = ResultNotices(case.records, case.partition)
    if reach:
        key = reach_key(RELAY, case.agent_id, scope.human_oid)
        TeamsReach(case.records, case.partition, case.agent_id, key).remember(RelayReference.model_validate(REFERENCE), 1)
    return case


@pytest.fixture
def alerts(alert_api):
    """With the message at the turn's start taken as sent: ``test_the_facts_go_out_once...`` covers it."""
    case = notified(alert_api)
    case.clock.alerts.result_notice.facts = lambda *_: True
    return case


def fired(case, result=RESULT, **essentials):
    """A bound alert whose turn was sent and then completed with ``result``: (binding_id, rid)."""
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert(**essentials)).json()["request_id"]
    assert view_of(case, binding_id)["in_flight"] == rid
    case.remote.text = result
    case.remote.completed(rid)
    return binding_id, rid


def at(case, minutes):
    case.now[0] = START + timedelta(minutes=minutes)


def hr_rows(case):
    return [key for _, key in case.records.data if key.startswith("hr-")]


def texts(case):
    return [body["text"] for _, body in case.calls]


def in_flight(case, binding_id):
    return view_of(case, binding_id)["in_flight"]


# The flag.


@pytest.mark.parametrize("flag", [None, "0"])
def test_with_the_flag_off_the_alert_ends_as_before_and_nothing_goes_to_teams(alert_api, flag):
    case = notified(alert_api, flag=flag)
    assert case.clock.alerts.result_notice is None
    binding_id, _ = fired(case)
    case.clock.tick()
    assert in_flight(case, binding_id) is None
    assert case.calls == [] and hr_rows(case) == [] and case.token.scopes == []


def test_a_flag_value_other_than_0_or_1_stops_startup(alert_api):
    with pytest.raises(ValueError, match=ALERT_RESULT_NOTICE_ENV):
        install_alert_result_notice(SimpleNamespace(result_notice=None), alert_api.client.app, alert_api.composition,
                                    environ=settings(alert_api.agent_id, "yes"), records=InMemoryRepository())


def test_with_card_notices_on_the_flag_requires_the_result_notice_at_startup(alert_api):
    """A Teams allow would carry the result inline without a row to mark it, and the alert clock would send it again."""
    with pytest.raises(ValueError, match=RESULT_NOTICE_ENV + "=1"):
        install_alert_result_notice(SimpleNamespace(result_notice=None), alert_api.client.app, alert_api.composition,
                                    environ=settings(alert_api.agent_id, **{CARD_NOTICE_ENV: "1"}),
                                    records=InMemoryRepository(), credential=Token())
    service = SimpleNamespace(result_notice=None)
    install_alert_result_notice(service, alert_api.client.app, alert_api.composition,
                                environ=settings(alert_api.agent_id, **{CARD_NOTICE_ENV: "1", RESULT_NOTICE_ENV: "1"}),
                                records=InMemoryRepository(), credential=Token())
    assert service.result_notice is not None


def test_the_flag_without_the_team_data_table_stops_startup(alert_api):
    with pytest.raises(ValueError, match=ALERT_RESULT_NOTICE_ENV + " requires the Team data Table"):
        install_alert_result_notice(SimpleNamespace(result_notice=None), FastAPI(), alert_api.composition,
                                    environ=settings(alert_api.agent_id), credential=Token())


# One message per alert turn.


def test_a_completed_alert_turn_sends_one_result_message_and_frees_the_binding(alerts):
    case = alerts
    binding_id, rid = fired(case)
    case.clock.tick()
    assert case.calls == [(INVOCATIONS + "?api-version=v1", {
        "kind": "result", "reference": REFERENCE, "text": HEADING + "\n\n" + RESULT + "\n\n工作台：" + WORKBENCH})]
    assert case.token.scopes == ["https://ai.azure.com/.default"]
    sent = case.notices.load(rid)[0]
    assert sent.model_dump(include={"state", "via", "shape", "attempts", "relay_oid", "agent_id", "sent_at"}) == {
        "state": "sent", "via": "proactive", "shape": "full", "attempts": 1, "relay_oid": RELAY,
        "agent_id": case.agent_id, "sent_at": START}
    assert in_flight(case, binding_id) is None
    case.now[0] += timedelta(hours=1)
    case.clock.tick()
    assert post(case, binding_id, alert()).status_code == 202
    case.clock.tick()
    assert case.clock.alerts.dispatch(rid) == "completed"
    replica = SimpleNamespace(result_notice=None)
    install_alert_result_notice(replica, case.client.app, case.composition, environ=case.environ,
                                records=case.records, credential=case.token,
                                relay_transport=httpx.MockTransport(case.relay), clock=case.at)
    intent = case.clock.alerts._intent(rid)
    assert replica.result_notice.alert_ended(intent, case.remote.records[rid]) is True
    assert len(case.calls) == 1 and case.notices.load(rid)[0] == sent


def test_without_a_workbench_url_the_message_has_no_workbench_line(alert_api):
    case = notified(alert_api, **{WORKBENCH_URL_ENV: None})
    fired(case)
    case.clock.tick()
    assert texts(case) == [FACTS, HEADING + "\n\n" + RESULT]


def test_an_unnamed_rule_without_severity_still_says_which_alert_it_was(alerts):
    case = alerts
    fired(case, alertRule="  ", severity="")
    case.clock.tick()
    assert texts(case) == ["告警「未命名規則」（觸發）處理結果：\n\n" + RESULT + "\n\n工作台：" + WORKBENCH]


def test_a_long_result_sends_its_opening_cut_at_a_paragraph_and_points_to_the_workbench(alerts):
    case = alerts
    first, second = "甲" * 900, "乙" * 900
    _, rid = fired(case, first + "\n\n" + second + "\n\n" + "丙" * 3000)
    case.clock.tick()
    assert len((first + "\n\n" + second).encode("utf-16-le")) <= OPENING_BYTES
    assert texts(case) == [HEADING + "\n\n" + first + "\n\n" + second + "\n\n" + OPENING + "\n\n工作台：" + WORKBENCH]
    assert case.notices.load(rid)[0].shape == "summary"


def test_a_long_result_without_any_break_sends_only_the_pointer(alerts):
    case = alerts
    fired(case, "字" * 3000)
    case.clock.tick()
    assert texts(case) == [HEADING + "\n\n" + TOO_LONG + "\n\n工作台：" + WORKBENCH]


@pytest.mark.parametrize("status,sentence", [
    ({"status": "unknown", "failure_code": "NATIVE_TURN_UNKNOWN"}, FAILED),
    ({"status": "unknown", "failure_code": "NATIVE_STATE_FULL"}, TEXT["state_full"]),
    ({"status": "busy_refused", "failure_code": "NATIVE_AGENT_BUSY"}, BUSY)])
def test_a_turn_that_did_not_finish_says_so(alerts, status, sentence):
    case = alerts
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    case.remote.records[rid] = case.remote.records[rid].model_copy(update=status)
    case.clock.tick()
    assert texts(case) == [HEADING + "\n\n" + sentence + "\n\n工作台：" + WORKBENCH]
    assert in_flight(case, binding_id) is None


def handed_off(case, rid, state="prepared"):
    """Hosted recovered the alert turn: its root reads ``unknown`` and a continuation now owns the outcome. ``state``
    is the continuation view's; ``admitted`` also has the continuation's own receipt, ``started``. Its RID."""
    root = case.remote.records[rid] = NativeReceipt.model_validate({
        **case.remote.records[rid].model_dump(), "status": "unknown", "failure_code": "NATIVE_TURN_UNKNOWN",
        "dispatch": None, "continuation_available": True})
    child = continuation_request_id(root.agent_id, root.conversation_id, rid, 1)
    reference = NativeContinuation(continuation_of=rid, root_request_id=rid, attempt=1,
                                   source_submit_digest=root.submit_digest, checkpoint_sha256="c" * 64)
    case.remote.continuations[rid] = NativeContinuationView(
        agent_id=root.agent_id, conversation_id=root.conversation_id, original_request_id=rid, root_request_id=rid,
        request_id=child, continuation=None if state == "blocked" else reference, state=state,
        failure_code="NATIVE_CONTINUATION_LIMIT" if state == "blocked" else None,
        source_hosted_session_id=root.hosted_session_id)
    if state == "admitted":
        submitted = NativeContinuationSubmit(
            command=root.command.model_copy(update={"request_id": child, "conversation_id": root.conversation_id}),
            capture=root.capture, routine=root.routine, continuation=reference, state_profile=root.state_profile)
        case.remote.records[child] = NativeReceipt(
            state_profile=submitted.state_profile, agent_id=root.agent_id, conversation_id=root.conversation_id,
            hosted_session_id=root.hosted_session_id, request_id=child, command=submitted.command,
            capture=submitted.capture, continuation=reference, routine=root.routine,
            submit_digest=submitted.sha256, capture_digest=submitted.capture.sha256, status="started",
            turn_number=2)
    return child


def test_a_recovered_alert_turn_waits_for_its_continuation_and_sends_its_result_once(alerts):
    case = alerts
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    child = handed_off(case, rid)
    case.clock.tick()
    assert case.calls == [] and hr_rows(case) == [] and in_flight(case, binding_id) == rid
    handed_off(case, rid, "admitted")
    case.clock.tick()
    assert case.calls == [] and hr_rows(case) == [] and in_flight(case, binding_id) == rid
    case.remote.text = RESULT
    case.remote.completed(child)
    for _ in range(2):
        case.clock.tick()
    assert texts(case) == [HEADING + "\n\n" + RESULT + "\n\n工作台：" + WORKBENCH]
    assert case.notices.load(rid)[0].state == "sent" and in_flight(case, binding_id) is None


def test_a_recovery_hosted_could_not_continue_says_the_turn_did_not_finish(alerts):
    case = alerts
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    handed_off(case, rid, "blocked")
    case.clock.tick()
    assert texts(case) == [HEADING + "\n\n" + FAILED + "\n\n工作台：" + WORKBENCH]
    assert in_flight(case, binding_id) is None


# The row the card path shares.


def test_a_result_the_card_path_already_sent_is_not_sent_again(alerts):
    case = alerts
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    case.notices.hold(rid, case.agent_id, RELAY, "tr-" + "a" * 40, case.at())
    assert case.notices.reply(rid, "full", RELAY, case.at())[0]
    assert case.notices.acknowledge(rid, RELAY, case.at())
    case.remote.completed(rid)
    case.clock.tick()
    assert case.calls == [] and in_flight(case, binding_id) is None


def test_an_alert_turn_whose_card_hosted_reported_is_not_worded_as_a_schedule(alerts):
    """An alert turn also carries a routine origin (its binding's)."""
    case = alerts
    _, rid = fired(case)
    receipt = case.remote.records[rid]
    assert receipt.routine is not None
    events = case.clock.alerts.result_notice
    _, attempt = case.notices.claim(rid, case.at(), (case.agent_id, RELAY))
    _, owner = events.turns(case.agent_id)
    events.deliver(owner, NativeHitlTurn(agent_id=case.agent_id, conversation_id=receipt.conversation_id,
                                         request_id=rid), attempt)
    assert len(case.calls) == 1 and texts(case)[0].startswith("你批准的工作「")


def test_a_teams_allow_holding_the_result_keeps_the_binding_until_its_reply_is_acknowledged(alerts):
    case = alerts
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    case.notices.hold(rid, case.agent_id, RELAY, "tr-" + "a" * 40, case.at())
    case.remote.text = RESULT
    case.remote.completed(rid)
    case.clock.tick()
    assert in_flight(case, binding_id) == rid and case.notices.load(rid)[0].state == "inline"
    assert case.notices.reply(rid, "full", RELAY, case.at())[0]
    assert case.notices.acknowledge(rid, RELAY, case.at())
    case.clock.tick()
    assert in_flight(case, binding_id) is None and case.calls == []


def test_another_agents_row_for_the_same_rid_is_left_alone(alerts, caplog):
    case = alerts
    caplog.set_level(logging.WARNING)
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    held = case.notices.hold(rid, "native-b", RELAY, "tr-" + "b" * 40, case.at())
    case.remote.completed(rid)
    case.clock.tick()
    assert case.calls == [] and case.notices.load(rid)[0] == held
    assert in_flight(case, binding_id) is None
    assert any(record.getMessage().startswith("FA_ALERT_RESULT_NOTICE_SCOPE") for record in caplog.records)


# When the relay cannot send it.


def test_without_the_owners_chat_address_the_notice_gives_up_and_frees_the_binding(alert_api):
    case = notified(alert_api, reach=False)
    binding_id, rid = fired(case)
    case.clock.tick()
    notice = case.notices.load(rid)[0]
    assert (notice.state, notice.reason) == ("gave_up", "no_reference")
    assert case.calls == [] and case.token.scopes == [] and in_flight(case, binding_id) is None


def test_a_blocked_chat_is_final(alerts):
    case = alerts
    case.answers.append(lambda: httpx.Response(200, json={"state": "blocked"}))
    binding_id, rid = fired(case)
    case.clock.tick()
    notice = case.notices.load(rid)[0]
    assert (notice.state, notice.reason) == ("gave_up", "blocked")
    assert len(case.calls) == 1 and in_flight(case, binding_id) is None


def test_an_unknown_outcome_keeps_the_binding_and_is_retried_after_the_lease_at_most_three_times(alerts, caplog):
    case = alerts
    caplog.set_level(logging.WARNING)
    case.answers += [lambda: httpx.Response(200, json={"state": "failed"}), lambda: httpx.Response(504),
                     lambda: (_ for _ in ()).throw(httpx.ReadTimeout("offline"))]
    binding_id, rid = fired(case)
    case.clock.tick()
    assert len(case.calls) == 1 and in_flight(case, binding_id) == rid
    case.now[0] += timedelta(seconds=119)
    case.clock.tick()
    assert len(case.calls) == 1 and in_flight(case, binding_id) == rid
    for attempt in (2, 3):
        case.now[0] += timedelta(seconds=121)
        case.clock.tick()
        assert len(case.calls) == attempt and case.notices.load(rid)[0].attempts == attempt
        assert in_flight(case, binding_id) == rid
    case.now[0] += timedelta(seconds=121)
    case.clock.tick()
    notice = case.notices.load(rid)[0]
    assert (notice.state, notice.reason) == ("gave_up", "failed")
    assert len(case.calls) == 3 and in_flight(case, binding_id) is None
    assert any(record.getMessage() == "FA_ALERT_RESULT_NOTICE_GAVE_UP attempt=3 reason=failed"
               for record in caplog.records)


# Only alert turns.


def test_scheduled_routine_and_chat_turns_never_send_an_alert_notice(alerts):
    case = alerts
    due = case.c.h.time.replace(second=0, microsecond=0) + timedelta(minutes=1)
    definition = {"request_id": "definition-1", "routine_id": "daily-summary", "expected_version_id": None,
                  "conversation_id": "native-cid", "kind": "routine", "content": "Read the original work.",
                  "enabled": True, "schedule": {"kind": "daily", "time_zone": "UTC", "local_time": due.strftime("%H:%M")}}
    saved = case.client.post(case.routine_prefix + "/definitions", json=definition, headers=case.headers)
    assert saved.status_code == 200, saved.text
    case.c.h.time = due + timedelta(seconds=2)
    routine = case.trigger({"routine_id": "daily-summary", "scheduled_for": due.isoformat()})
    assert routine.status_code == 202, routine.text
    case.remote.completed(routine.json()["request_id"])
    chat = submit(SimpleNamespace(client=case.client, headers=case.read_headers), "chat-rid",
                  conversation_id="native-cid")
    assert chat.status_code == 202, chat.text
    case.remote.completed("chat-rid")
    for _ in range(2):
        case.clock.tick()
    assert case.calls == [] and hr_rows(case) == []


def test_the_result_and_the_rule_name_never_reach_a_log_line(alerts, caplog):
    case = alerts
    caplog.set_level(logging.DEBUG)
    case.answers.append(lambda: httpx.Response(504))
    fired(case)
    case.clock.tick()
    case.now[0] += timedelta(seconds=121)
    case.clock.tick()
    assert len(case.calls) == 2
    messages = [record.getMessage() for record in caplog.records]
    assert any(message.startswith("FA_ALERT_RESULT_NOTICE_WOKE") for message in messages)
    assert not any(RESULT in message or "CPU 升高" in message or RULE in message for message in messages)


# ADR-0028 step 3: a reply goes as it is, whatever it names; a long one is cut at its opening like any other.

FIRST, SECOND, THIRD = "甲" * 900, "乙" * 900, "丙" * 900
SUGGESTIONS = "1. 【可直接做・唯讀】查批次工作的排程\n2. 【需主人批准】把批次移到離峰時段"


def composed(reply):
    """``(body, shape)``: the alert notice for a completed turn whose reply is ``reply``, without its heading and
    workbench lines, which every body sits between."""
    text, shape = alert_text(ESSENTIALS, "Fired", SimpleNamespace(state="done", text=reply), WORKBENCH)
    assert text.startswith(HEADING + "\n") and text.endswith("\n\n工作台：" + WORKBENCH)
    body = text[len(HEADING + "\n\n"):-len("\n\n工作台：" + WORKBENCH)]
    assert _size(body) <= OPENING_BYTES
    return body, shape


def test_a_reply_that_fits_is_sent_whole():
    reply = "CPU 升高來自批次工作。\n\n## 建議下一步\n\n" + SUGGESTIONS.replace("\n", "\n\n")
    assert composed(reply) == (reply, "full")


@pytest.mark.parametrize("title", ["", "## 建議下一步\n\n"])
def test_a_long_reply_sends_its_opening_whatever_its_last_section_is_called(title):
    reply = FIRST + "\n\n" + SECOND + "\n\n" + THIRD + "\n\n" + title + SUGGESTIONS
    assert composed(reply) == (FIRST + "\n\n" + SECOND + "\n\n" + OPENING, "summary")


def test_a_long_reply_whose_opening_has_no_break_says_only_that_it_is_too_long():
    assert composed("字" * 3000 + "\n建議下一步\n" + SUGGESTIONS) == (TOO_LONG, "summary")


BLOCK = ("結論：批次工作佔滿 CPU\n信心：中\n根因：排程的批次工作 2026-12-05 17:00（Asia/Taipei）開始執行\n"
         "已查：\n- 目前狀態：正常，修訂沒變\n- 平台：異常，CPU 95%\n修復提案：無，沒有可修改的項目")


def test_a_sent_result_puts_each_line_in_a_paragraph_of_its_own(alert_api):
    case = notified(alert_api)
    fired(case, BLOCK)
    case.clock.tick()
    assert texts(case)[1:] == [HEADING + "\n\n結論：批次工作佔滿 CPU\n\n信心：中\n\n根因：排程的批次工作 2026-12-05 17:00（Asia/Taipei）開始執行"
                           "\n\n已查：\n\n- 目前狀態：正常，修訂沒變\n\n- 平台：異常，CPU 95%\n\n修復提案：無，沒有可修改的項目"
                           "\n\n工作台：" + WORKBENCH]


@pytest.mark.parametrize("text,lines", [
    ("原因：x\n下一段\n- 一\n- 二", "原因：x\n\n下一段\n\n- 一\n\n- 二"),
    ("甲\n\n乙\n \n丙", "甲\n\n乙\n \n丙"),
    ("| a | b |\n|---|---|\n| 1 | 2 |", "| a | b |\n|---|---|\n| 1 | 2 |"),
    ("表：\n| a |\n|---|\n| 1 |\n下一段", "表：\n\n| a |\n|---|\n| 1 |\n\n下一段"),
    ("甲\n```\nx = 1\ny = 2\n```\n乙", "甲\n\n```\nx = 1\ny = 2\n```\n\n乙"),
    ("甲\n```\n未關的區塊\n照寫", "甲\n\n```\n未關的區塊\n照寫"),
    ("甲\n```x```\n乙", "甲\n\n```x```\n\n乙"),
])
def test_teams_lines_makes_every_line_break_outside_code_and_tables_a_paragraph_break_with_no_keyword(text, lines):
    assert teams_lines(text) == lines
    assert teams_lines(lines) == lines


def test_a_cut_inside_a_code_block_closes_the_block_so_the_text_after_it_is_not_code():
    reply = "說明\n```\n" + "\n".join(f"line {n}" for n in range(2000)) + "\n```\n結尾"
    head = _cut(reply)
    assert head.endswith("\n```") and head.count("```") == 2
    assert _cut("說明\n\n" + "很長的一段。" * 2000).count("```") == 0


def test_the_facts_go_out_once_while_the_turn_runs_and_a_blocked_chat_is_not_tried_again(alert_api):
    case = notified(alert_api)
    case.answers.append(lambda: httpx.Response(200, json={"state": "blocked"}))
    binding_id = bind(case)["binding"]["binding_id"]
    alert_rid = post(case, binding_id, alert()).json()["request_id"]
    case.clock.tick()
    case.clock.tick()
    assert texts(case) == [FACTS]
    row = case.notices.load(message_id("facts", alert_rid))[0]
    assert (row.state, row.reason) == ("gave_up", "blocked")
    case.remote.text = RESULT
    case.remote.completed(alert_rid)
    case.clock.tick()
    assert texts(case) == [FACTS, HEADING + "\n\n" + teams_lines(RESULT) + "\n\n工作台：" + WORKBENCH]
    assert view_of(case, binding_id)["in_flight"] is None


@pytest.mark.parametrize("unreadable", [False, True])
def test_a_continuation_that_never_starts_or_cannot_be_read_does_not_hold_the_alert_for_ever(
        alerts, monkeypatch, unreadable):
    """As a routine's run (``HANDOFF_LIMIT``): after three hours the root's own end is the result."""
    case = alerts
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    handed_off(case, rid)
    case.clock.monotonic = lambda: case.now[0].timestamp()
    if unreadable:  # asked about ever less often, up to the retry cap (15 minutes here)
        monkeypatch.setattr("shared_context.native_result_event._outcome", lambda *_: 1 / 0)
    for minute in range(0, 180):
        at(case, minute)
        case.clock.tick()
    assert case.calls == [] and in_flight(case, binding_id) == rid
    for minute in range(180, 200):
        at(case, minute)
        case.clock.tick()
    assert texts(case) == [HEADING + "\n\n" + FAILED + "\n\n工作台：" + WORKBENCH]
    assert in_flight(case, binding_id) is None
