"""ADR-0029: an alert whose turn says how it left its work goes on until its owner agrees to stop. Real alert, HITL and
executor services over signed local HTTP; Hosted and the notify relay are the offline doubles of
test_native_alert_cards."""

from datetime import timedelta

import pytest

from shared_context.behavior_native_turn_wire import NativeReceipt
from shared_context.errors import Problem
from shared_context.native_alert_work import AGREE, GO_ON, ROUND_CONTENT, AlertWork
from shared_context.native_hitl_wire import NativeHitlAnswer
from shared_context.native_routine_wire import ALERT_DONE, NativeRoutineCheck, NativeRoutineTurnSource
from shared_context.native_teams_relay import TEXT
from test_native_alert_cards import (
    HITL, STOP_VM, allow, carded, carry, decide, executor_rid, executor_turns, raise_card, state)
from test_native_alert_generic_event import bind_senders, event, generic, send
from test_native_alert_ingress import VM, alert, alert_turns, bind, post
from test_native_alert_result_notice import START, texts
from test_native_alert_watch import CLOSE, at, saved, seed
from instruction_flow_helpers import instruction_models  # fixture
from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from test_m3_auth import jwk_client, signing_key, token  # fixtures
from test_native_alert_ingress import alert_api  # fixture
from test_native_responses_api import responses_api  # fixture
from test_native_routine_api import routine_api  # fixture
from test_native_turn_api import native_api  # fixture

SUMMARY = "磁碟滿了，清掉舊紀錄就好"


def ended(case, rid, status="done", wait=None, **receipt):
    """Turn ``rid`` ends on a Hosted that reports how it left its work; the clock then passes twice."""
    if receipt.get("status", "completed") == "completed":
        case.remote.completed(rid)
    case.remote.records[rid] = NativeReceipt.model_validate({
        **case.remote.records[rid].model_dump(), **receipt,
        "outcome": {"status": status, "summary": SUMMARY, "wait_minutes": wait}})
    ticks(case)


def ticks(case, count=2):
    for _ in range(count):
        case.clock.tick()


def opened(case, *ending, **receipt):
    """A bound alert whose first turn ended as ``ending`` says: (binding_id, rid)."""
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    ended(case, rid, *ending, **receipt)
    return binding_id, rid


def work_of(case, rid) -> AlertWork:
    return case.clock.alerts.work.load(rid)


def rounds(case):
    """The turns FA opened to go on, oldest first."""
    found = [record for record in alert_turns(case).values() if record.routine.alert.round is not None]
    return sorted(found, key=lambda record: record.routine.alert.round)


def question(case, rid):
    owner = case.clock.alerts.result_notice.turns(case.agent_id)[1]
    return case.hitl.read_question(owner, work_of(case, rid).asked)


def answer(case, asked, choice):
    command = NativeHitlAnswer(request_id="answer-" + asked.question.question_id[:12],
                               question_id=asked.question.question_id, question_digest=asked.question.sha256,
                               answer=choice, was_freeform=False)
    response = case.client.post(HITL + "/answers", json=command.model_dump(mode="json"), headers=case.headers)
    assert response.status_code == 200, response.text


def watch_state(case):
    [item] = case.client.get(case.owner_prefix, headers=case.headers).json()["bindings"]
    return item["watch_state"]


def test_an_unfinished_alert_goes_on_in_its_conversation_until_the_owner_agrees_to_stop(carded):
    case = carded
    binding_id, rid = opened(case, "not_done")
    assert "我會接著查。" in texts(case)[-1]
    said = len(texts(case))
    [following] = rounds(case)
    first = case.remote.records[rid]
    assert (following.conversation_id, following.command.content, following.routine.alert.round) == (
        first.conversation_id, ROUND_CONTENT, 2)
    assert following.routine.trigger_data["work"] == {"round": 2} and "essentials" in following.routine.trigger_data
    assert watch_state(case) == "working"
    ended(case, following.request_id, "done")
    # A middle round says nothing by itself; the owner is asked, and nothing runs meanwhile.
    assert len(texts(case)) == said and len(rounds(case)) == 1
    asked = question(case, rid)
    text = asked.question.command.question.question
    assert SUMMARY in text and "助理說這件事做完了" in text and "cpu-high" in text
    at(case, 60 * 24 * 40)
    ticks(case)
    assert question(case, rid).attention is not None and len(rounds(case)) == 1
    answer(case, asked, AGREE)
    ticks(case)
    assert work_of(case, rid).ended == "agreed" and watch_state(case) is None
    assert [text for text in texts(case) if text.startswith(CLOSE)] == texts(case)[said:]
    assert "你同意結案" in texts(case)[-1] and case.clock.alerts.work.open(binding_id) == ()


def test_the_budget_ends_free_rounds_too_and_going_on_buys_as_many_again(carded, caplog):
    case = carded
    _, rid = opened(case, "not_done")
    for _ in range(4):
        ended(case, rounds(case)[-1].request_id, "not_done")
    assert len(rounds(case)) == 4  # with the alert's own turn: five
    asked = question(case, rid)
    assert "再用最多 US$5" in asked.question.command.question.question
    answer(case, asked, GO_ON)
    ticks(case)
    assert rounds(case)[-1].routine.trigger_data["work"]["owner"] == GO_ON
    assert f"FA_ALERT_WORK_ANSWERED work={rid[:8]} round=5 status=not_done answer=go_on" in caplog.text
    for _ in range(4):
        ended(case, rounds(case)[-1].request_id, "not_done")
    assert len(rounds(case)) == 9 and work_of(case, rid).asked is None
    ended(case, rounds(case)[-1].request_id, "not_done")
    assert len(rounds(case)) == 9 and question(case, rid).attention is not None


def test_measured_cost_ends_the_rounds_earlier(carded, monkeypatch):
    import shared_context.behavior_instruction_cost as cost

    monkeypatch.setattr(cost, "agent_turn_metered", lambda control, rid: 1_500_000)  # each of a turn's three RIDs
    case = carded
    _, rid = opened(case, "not_done")
    assert rounds(case) == [] and question(case, rid).attention is not None


def test_the_wait_the_assistant_asked_for_ends_early_when_the_source_reports(carded):
    case = carded
    binding_id, rid = opened(case, "not_done", 30)
    assert "我會在台北時間 12-05 17:30 左右再看一次" in texts(case)[-1]
    at(case, 10)
    ticks(case)
    assert rounds(case) == []
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    ticks(case)
    [following] = rounds(case)
    assert following.routine.trigger_data["work"]["resolved_at"] == (START + timedelta(minutes=10)).isoformat()
    told = [text for text in texts(case) if "台北時間 12-05 17:10 解除了" in text]
    assert len(told) == 1 and "我會接著處理" in told[0]
    ended(case, following.request_id, "done")
    assert "告警已在台北時間 12-05 17:10 解除" in question(case, rid).question.command.question.question


def test_the_same_matter_fired_again_joins_the_work_and_takes_its_card_back(carded):
    case = carded
    binding_id, rid = opened(case, "done")
    asked = question(case, rid)
    at(case, 5)
    again = post(case, binding_id, alert("alert-2")).json()
    assert again["outcome"] == "joined" and len(alert_turns(case)) == 1
    assert [item.alert_id[-7:] for item in work_of(case, rid).unresolved] == ["alert-1", "alert-2"]
    ticks(case)
    assert len(rounds(case)) == 1 and case.hitl.read_question(
        case.clock.alerts.result_notice.turns(case.agent_id)[1], asked.question.question_id).attention is None
    # Another resource is another matter, with a turn of its own while this one goes on.
    other = post(case, binding_id, alert("alert-3", targets=(VM + "-other",))).json()
    assert other["outcome"] == "dispatch"
    for number in (1, 2):
        assert work_of(case, rid).resolved_at is None
        post(case, binding_id, alert(f"alert-{number}", condition="Resolved"))
    assert work_of(case, rid).resolved_at is not None


def test_an_answer_that_lands_as_the_card_closes_decides(carded, monkeypatch):
    case = carded
    binding_id, rid = opened(case, "done")
    asked, closing = question(case, rid), case.hitl.end_question
    at(case, 5)
    post(case, binding_id, alert("alert-2"))
    monkeypatch.setattr(case.hitl, "end_question", lambda qid: (answer(case, asked, AGREE), closing(qid)))
    ticks(case, 1)
    assert rounds(case) == [] and work_of(case, rid).ended == "agreed"


def test_a_fix_is_resolved_only_by_the_source_after_the_approved_action(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    start, stop = (raise_card(case, turn, value, f"call-{number}") for number, value in enumerate((None, STOP_VM)))
    ended(case, rid, "not_done")
    # Its cards wait for the owner without a round; the source's news is told and leaves them open.
    assert rounds(case) == [] and watch_state(case) == "working"
    at(case, 1)
    post(case, binding_id, alert(condition="Resolved"))
    ticks(case)
    assert "修復建議還在等你決定" in texts(case)[-1] and state(case, start) == "pending"
    at(case, 2)
    allow(case, start)
    assert carry(case, turn, start, "exec-1").status_code == 200
    ended(case, executor_rid(case, turn, start), "done", 10)
    assert state(case, stop) == "interrupted"  # one of the two alternatives ran
    # It was resolved before the fix, so that says nothing of the fix: the owner is asked once the wait is over.
    assert work_of(case, rid).asked is None
    at(case, 13)
    ticks(case)
    assert question(case, rid).attention is not None
    post(case, binding_id, alert("alert-2"))
    post(case, binding_id, alert("alert-2", condition="Resolved"))
    ticks(case)
    assert work_of(case, rid).ended == "resolved"
    assert "狀態：已解決" in texts(case)[-1] and "execute_resource_action" in texts(case)[-1]


def test_the_closing_message_names_what_ran_in_an_earlier_round(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    card = raise_card(case, turn, None, "call-1")
    ended(case, rid, "done")
    allow(case, card)
    assert carry(case, turn, card, "exec-1").status_code == 200
    ended(case, executor_rid(case, turn, card), "not_done")
    ticks(case, 1)
    [following] = rounds(case)
    assert following.routine.trigger_data["work"]["cards"] == [
        {"tool": "execute_resource_action", "result": "executed", "ran": "yes"}]
    executor = case.remote.records[executor_rid(case, turn, card)]
    assert NativeRoutineTurnSource(
        routine=executor.routine, request_id=executor.request_id, status="started").suffix.endswith(ALERT_DONE)
    ended(case, following.request_id, "done")
    answer(case, question(case, rid), AGREE)
    ticks(case)
    # The call went out; only the assistant can say whether the change worked.
    assert "處置：批准後送出 execute_resource_action" in texts(case)[-1]
    assert SUMMARY in texts(case)[-1]


@pytest.mark.parametrize("allowed", [False, True])
def test_a_proposed_fix_that_did_not_run_is_not_called_done(carded, allowed):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    card = raise_card(case, case.remote.records[rid], None, "call-1")
    ended(case, rid, "done")
    assert state(case, card) == "pending" and work_of(case, rid).asked is None
    if allowed:  # and its turn could never be sent
        allow(case, card)
    at(case, 200)
    ticks(case)
    text = question(case, rid).question.command.question.question
    assert "最後提出的動作沒有執行" in text and "請選「繼續查」，會再用最多 US$5。" in text and "做完了" not in text and rounds(case) == []
    answer(case, question(case, rid), GO_ON)
    ticks(case)
    assert rounds(case)[-1].routine.trigger_data["work"]["cards"] == [
        {"tool": "execute_resource_action", "result": "unrun" if allowed else "expired", "ran": "no"}]


def test_every_card_refused_ends_it_unless_the_assistant_has_more_to_find(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    card = raise_card(case, case.remote.records[rid], None, "call-1")
    ended(case, rid, "done")
    decide(case, card, "deny")
    ticks(case)
    assert work_of(case, rid).ended == "denied" and "你拒絕了" in texts(case)[-1] and executor_turns(case) == {}


def test_a_round_that_can_never_be_sent_asks_the_owner(carded, monkeypatch):
    case = carded
    from shared_context.native_alerts import NativeAlertService
    build = NativeAlertService._first_submission

    def gone(intent, *rest):
        if intent.round is not None:
            raise Problem(409, "NATIVE_CONVERSATION_MISSING", "synthetic")
        return build(intent, *rest)

    monkeypatch.setattr(NativeAlertService, "_first_submission", staticmethod(gone))
    _, rid = opened(case, "not_done")
    ticks(case)
    assert rounds(case) == [] and "下一輪送不出去" in question(case, rid).question.command.question.question


def test_disabling_the_binding_stops_the_work_and_closes_its_card(carded):
    case = carded
    binding_id, rid = opened(case, "done")
    asked = question(case, rid)
    bind(case, "binding-v2", binding_id=binding_id, expected_version_id="binding-v1", enabled=False)
    ticks(case)
    assert work_of(case, rid).ended == "stopped" and "已停止（告警綁定已停用）" in texts(case)[-1]
    assert question(case, rid).attention is None and asked.attention is not None


def test_alerts_that_come_during_the_first_turn_are_looked_into_together(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    others = [post(case, binding_id, alert(name, targets=targets)).json() for name, targets in (
        ("alert-2", (VM,)), ("alert-3", (VM + "-b",)), ("alert-4", (VM + "-c",)))]
    assert {item["outcome"] for item in others} == {"binding_busy"}
    post(case, binding_id, alert("alert-4", condition="Resolved", targets=(VM + "-c",)))
    ended(case, rid, "done")
    # The same matter joins the first work; the others share the next turn, and so its budget.
    assert [item.alert_id[-7:] for item in work_of(case, rid).unresolved] == ["alert-1", "alert-2"]
    batch = others[1]["request_id"]
    assert set(alert_turns(case)) == {rid, batch}
    data = case.remote.records[batch].routine.trigger_data
    [other] = data["unopened_since_last_turn"]["recent"]
    assert (data["unopened_since_last_turn"]["count"], other["alertId"][-7:], other["alertTargetIDs"]) == (
        1, "alert-4", [VM + "-c"])
    assert "resolvedDateTime" in other and "alertContext" in data and "resolvedDateTime" not in data
    assert any("一起查的還有 1 則" in text for text in texts(case))
    ended(case, batch, "not_done")
    assert [item.alert_id[-7:] for item in work_of(case, batch).unresolved] == ["alert-3"]
    assert post(case, binding_id, alert("alert-3", targets=(VM + "-b",))).json()["request_id"] == batch


def test_a_turn_of_an_older_hosted_opens_no_work(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    case.remote.completed(rid)
    ticks(case)
    assert work_of(case, rid) is None and watch_state(case) is None and rounds(case) == []


def test_one_resolved_event_clears_every_event_of_its_matter(generic, monkeypatch, request):
    from shared_context.native_alert_watch import WINDOW_ENV
    from test_native_alert_result_notice import notified
    from test_native_hitl_detached_executor import with_hitl

    case = notified(with_hitl(generic, monkeypatch, executor=False), **{WINDOW_ENV: "30"})
    case.clock.alerts._now = case.hitl._now = case.at
    binding_id = bind_senders(case)
    rid = send(case, binding_id, event("ticket-1", correlation_id="INC-1")).json()["request_id"]
    ended(case, rid, "done")
    assert send(case, binding_id, event("ticket-2", correlation_id="INC-1")).json()["outcome"] == "joined"
    assert len(work_of(case, rid).unresolved) == 2
    assert send(case, binding_id, event("close", correlation_id="INC-1", status="resolved")).json()["outcome"] == "resolved"
    assert work_of(case, rid).unresolved == () and work_of(case, rid).resolved_at is not None
    assert send(case, binding_id, event("close-2", correlation_id="INC-1", status="resolved")).json()["outcome"] == "ignored"


def test_an_earlier_alerts_resolved_does_not_keep_the_next_work_from_being_resolved(carded):
    case = carded
    binding_id, rid = opened(case, "done")
    post(case, binding_id, alert(condition="Resolved"))
    answer(case, question(case, rid), AGREE)
    ticks(case)
    other = post(case, binding_id, alert("alert-2", targets=(VM + "-b",))).json()["request_id"]
    ended(case, other, "not_done", 30)
    post(case, binding_id, alert("alert-2", condition="Resolved", targets=(VM + "-b",)))
    assert work_of(case, other).resolved_at is not None


@pytest.mark.parametrize("reports", [True, False])
def test_an_alert_that_waits_follows_the_binding_its_owner_edited_meanwhile(carded, reports):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    waited = post(case, binding_id, alert("alert-2", targets=(VM + "-b",))).json()["request_id"]
    bind(case, "binding-v2", binding_id=binding_id, expected_version_id="binding-v1", content="Look at the disks first.")
    if reports:
        ended(case, rid, "done")
    else:
        case.remote.completed(rid)
        ticks(case)
    assert alert_turns(case)[waited].command.content == "Look at the disks first."


def test_records_never_push_a_waiting_alert_off_the_binding(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    waited = post(case, binding_id, alert("alert-2", targets=(VM + "-b",))).json()["request_id"]
    for number in range(25):
        post(case, binding_id, alert(f"old-{number}", condition="Resolved", targets=(VM + f"-{number}",)))
    case.remote.completed(rid)
    ticks(case)
    assert waited in alert_turns(case)
    assert "unopened_since_last_turn" not in alert_turns(case)[waited].routine.trigger_data


def test_a_waiting_card_of_another_matter_is_left_open(carded):
    case = carded  # an older Hosted: no outcome, so the watch follows the cards
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    other = post(case, binding_id, alert("alert-2", targets=(VM + "-b",))).json()["request_id"]
    card = raise_card(case, case.remote.records[rid], None, "call-1")
    case.remote.completed(rid)
    ticks(case)
    second = raise_card(case, case.remote.records[other], STOP_VM, "call-2")
    case.remote.completed(other)
    ticks(case)
    assert (state(case, card), state(case, second)) == ("pending", "pending")
    allow(case, second)
    assert carry(case, case.remote.records[other], second, "exec-2").status_code == 200
    ticks(case)
    assert (state(case, card), state(case, second)) == ("pending", "allow")  # allowing one leaves the other to wait
    decide(case, card, "deny")
    assert (state(case, card), state(case, second)) == ("deny", "allow")


def test_a_resolved_event_reaches_one_that_the_running_turn_also_looks_into(generic, monkeypatch):
    from shared_context.native_alert_watch import WINDOW_ENV
    from test_native_alert_result_notice import notified
    from test_native_hitl_detached_executor import with_hitl

    case = notified(with_hitl(generic, monkeypatch, executor=False), **{WINDOW_ENV: "30"})
    case.clock.alerts._now = case.hitl._now = case.at
    binding_id = bind_senders(case)
    first, lead, _ = (send(case, binding_id, event(f"ticket-{name}", correlation_id=name)).json()["request_id"]
                      for name in ("INC-1", "INC-2", "INC-3"))
    ended(case, first, "done")
    assert lead in alert_turns(case)
    assert send(case, binding_id, event("close", correlation_id="INC-3", status="resolved")).json()["outcome"] == "resolved"
    ended(case, lead, "done")
    assert [item.alert_id for item in work_of(case, lead).unresolved] == ["ticket-INC-2"]


def test_a_retired_agents_work_ends_and_closes_its_card(carded, monkeypatch):
    import shared_context.behavior_team_registry as registry
    import shared_context.native_result_event as results

    case = carded
    binding_id, rid = opened(case, "done")
    asked = work_of(case, rid).asked

    def gone(*_, **__):
        raise Problem(410, "AGENT_RETIRED", "synthetic")
    monkeypatch.setattr(registry, "resolve_agent_scope", gone)
    monkeypatch.setattr(results, "resolve_agent_scope", gone)
    ticks(case)
    monkeypatch.undo()
    owner = case.clock.alerts.result_notice.turns(case.agent_id)[1]
    assert work_of(case, rid).ended == "stopped" and case.clock.alerts.work.open(binding_id) == ()
    assert case.hitl.read_question(owner, asked).attention is None


def test_the_owner_is_asked_even_when_the_assistants_words_stay_unreadable(carded, monkeypatch):
    from shared_context.native_result_event import ResultEvents

    def unreadable(*_):
        raise Problem(409, "NATIVE_STATE_INVALID", "synthetic")
    monkeypatch.setattr(ResultEvents, "summary", unreadable)
    case = carded
    _, rid = opened(case, "done")
    assert work_of(case, rid).asked is None  # it may only be busy: tried again first
    at(case, 16)
    case.clock.alerts._stalled.clear()
    ticks(case)
    assert "這次讀不到助理的說明" in question(case, rid).question.command.question.question


def test_two_alternatives_allowed_at_once_are_both_followed(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    both = [raise_card(case, turn, value, f"call-{number}") for number, value in enumerate((None, STOP_VM))]
    ended(case, rid, "done")
    for card in both:
        allow(case, card)
    for number, card in enumerate(both):
        assert carry(case, turn, card, f"exec-{number}").status_code == 200
    first, second = (executor_rid(case, turn, card) for card in both)
    more = raise_card(case, case.remote.records[first], {**STOP_VM, "x": 1}, "call-x")
    for rid_ in (first, second):
        ended(case, rid_, "done")
    assert work_of(case, rid).asked is None and state(case, more) == "pending"
    work = case.clock.alerts.work
    assert set(work._chain(work_of(case, rid).turn).rids) == {rid, first, second}  # each is paid for


def test_an_action_running_as_the_binding_is_disabled_is_not_called_nothing(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    card = raise_card(case, turn, None, "call-1")
    ended(case, rid, "done")
    allow(case, card)
    ticks(case, 1)
    assert carry(case, turn, card, "exec-1").status_code == 200
    bind(case, "binding-v2", binding_id=binding_id, expected_version_id="binding-v1", enabled=False)
    ticks(case)
    said = texts(case)[-1]
    assert "已停止（告警綁定已停用）" in said and "處置：批准後送出 execute_resource_action" in said and "不確定有沒有執行" in said
    assert SUMMARY not in said  # what the assistant said before the action, not of it


def test_an_action_whose_turn_reported_nothing_is_not_left_to_look_done(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    card = raise_card(case, turn, None, "call-1")
    ended(case, rid, "done")
    allow(case, card)
    assert carry(case, turn, card, "exec-1").status_code == 200
    case.remote.completed(executor_rid(case, turn, card))
    ticks(case, 1)
    bind(case, "binding-v2", binding_id=binding_id, expected_version_id="binding-v1", enabled=False)
    ticks(case)
    assert "處置：批准後送出 execute_resource_action" in texts(case)[-1] and "助理沒有說結果" in texts(case)[-1]


def test_a_round_goes_on_when_the_owner_edits_the_binding_before_it_is_sent(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    case.remote.completed(rid)
    case.remote.records[rid] = NativeReceipt.model_validate({
        **case.remote.records[rid].model_dump(), "outcome": {"status": "not_done", "summary": SUMMARY}})
    ticks(case, 1)
    assert work_of(case, rid).running is not None and rounds(case) == []
    bind(case, "binding-v2", binding_id=binding_id, expected_version_id="binding-v1", content="Look at the disks first.")
    ticks(case, 1)
    [following] = rounds(case)
    control = case.clock.alerts.result_notice.turns(case.agent_id)[0].composition.runtime.work_policy

    def check(record):
        """Hosted asks before a turn starts."""
        return case.clock.alerts.check(control, case.agent_id, NativeRoutineCheck(
            request_id=record.request_id, conversation_id=record.routine.conversation_id,
            definition_sha256=record.routine.occurrence.definition_sha256))
    assert check(following).definition_active
    with pytest.raises(Problem, match="binding changed"):  # the alert's own turn carries the old text
        check(case.remote.records[rid])
    bind(case, "binding-v3", binding_id=binding_id, expected_version_id="binding-v2", enabled=False)
    with pytest.raises(Problem, match="binding changed"):
        check(following)
    bind(case, "binding-v4", binding_id=binding_id, expected_version_id="binding-v3")
    ended(case, following.request_id, "done")
    assert work_of(case, rid).asked is not None


def test_a_round_that_runs_as_the_binding_is_disabled_ends_first_so_its_card_closes(carded):
    case = carded
    binding_id, rid = opened(case, "not_done")
    [following] = rounds(case)
    case.remote.records[following.request_id] = following.model_copy(update={"status": "started"})
    bind(case, "binding-v2", binding_id=binding_id, expected_version_id="binding-v1", enabled=False)
    ticks(case)
    assert work_of(case, rid).ended is None
    card = raise_card(case, case.remote.records[following.request_id], None, "call-1")
    ended(case, following.request_id, "done")
    assert work_of(case, rid).ended == "stopped" and state(case, card) == "interrupted"


def test_the_owners_card_goes_to_teams_after_everything_else_of_the_tick(carded, monkeypatch):
    case, order = carded, []
    executor = case.clock.executor
    monkeypatch.setattr(executor, "tick", lambda *_: order.append("actions"))

    class Relay:
        def announce(self, owner, qid):
            order.append(qid)
            raise Problem(503, "RELAY_DOWN", "synthetic")
    case.clock.alerts.work.questions = Relay
    _, rid = opened(case, "done")
    del order[:]
    ticks(case)
    asked = work_of(case, rid).asked
    assert order == ["actions", asked, "actions", asked]


def test_a_binding_with_too_many_open_works_goes_on_without_opening_one(carded, monkeypatch, caplog):
    import shared_context.native_alert_work as work

    case = carded
    binding_id, _ = opened(case, "done")
    monkeypatch.setattr(work, "OPEN_KEPT", 1)
    other = post(case, binding_id, alert("alert-2", targets=(VM + "-b",))).json()["request_id"]
    ended(case, other, "done")
    assert work_of(case, other) is None and "FA_ALERT_WORK_FULL" in caplog.text
    assert post(case, binding_id, alert("alert-3", targets=(VM + "-c",))).json()["outcome"] == "dispatch"


def test_the_most_open_works_of_the_largest_batches_fit_their_row():
    from shared_context.native_alert_work import OPEN_KEPT, OpenWork, OpenWorks
    from shared_context.native_alerts import UNOPENED_KEPT

    each = OpenWork(work_id="a" * 64, subjects=("b" * 64,) * (UNOPENED_KEPT + 1))
    assert len(OpenWorks(open=(each,) * OPEN_KEPT).model_dump_json()) < 44 * 1024


@pytest.fixture
def unwatched(carded):
    """An older Hosted: the first matter's card holds the binding's watch while the next one raised two alternatives."""
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    other = post(case, binding_id, alert("alert-2", targets=(VM + "-b",))).json()["request_id"]
    case.first = raise_card(case, case.remote.records[rid], None, "call-1")
    case.remote.completed(rid)
    ticks(case)
    case.turn = case.remote.records[other]
    case.start, case.stop = (raise_card(case, case.turn, value, f"call-{number}")
                             for number, value in enumerate((None, STOP_VM), 2))
    case.remote.completed(other)
    ticks(case)
    case.resolve = lambda: post(case, binding_id, alert("alert-2", condition="Resolved", targets=(VM + "-b",)))
    return case


def test_an_alternative_that_ran_closes_the_other_card_of_a_turn_without_a_watch(unwatched):
    case = unwatched
    allow(case, case.start)
    assert carry(case, case.turn, case.start, "exec-2").status_code == 200
    ticks(case, 1)
    assert [state(case, card) for card in (case.first, case.stop)] == ["pending", "interrupted"]


def test_a_resolved_alert_closes_the_cards_of_a_turn_without_a_watch(unwatched):
    case = unwatched
    assert case.resolve().status_code == 202
    allow(case, case.start)  # before the clock's next pass
    ticks(case, 1)
    assert executor_turns(case) == {}
    assert [state(case, card) for card in (case.first, case.start, case.stop)] == ["pending", "interrupted", "interrupted"]


def test_a_card_a_fix_raised_closes_with_its_alert_without_a_watch(unwatched):
    case = unwatched
    assert case.hitl.detached_executor.named(case.first["pending_id"]) == "告警「cpu-high」："
    allow(case, case.start)
    assert carry(case, case.turn, case.start, "exec-2").status_code == 200
    rid = executor_rid(case, case.turn, case.start)
    more = raise_card(case, case.remote.records[rid], {**STOP_VM, "x": 1}, "call-x")
    case.remote.completed(rid)
    ticks(case, 1)
    assert state(case, more) == "pending"
    case.resolve()
    ticks(case, 1)
    assert state(case, more) == "interrupted"


def test_a_summary_that_fails_once_after_a_long_wait_is_read_again(carded, monkeypatch):
    from shared_context.native_result_event import ResultEvents
    read, failed = ResultEvents.summary, []

    def once(self, *args):
        if not failed:
            failed.append(1)
            raise Problem(503, "FOUNDRY_UNAVAILABLE", "synthetic")
        return read(self, *args)
    monkeypatch.setattr(ResultEvents, "summary", once)
    case = carded
    _, rid = opened(case, "done", 120)
    at(case, 121)
    ticks(case, 3)
    assert failed and SUMMARY in question(case, rid).question.command.question.question


def test_the_owner_hears_how_many_are_looked_into_even_when_none_fits():
    from shared_context.native_result_notice import facts_text

    assert "一起查的還有 3 則" in facts_text({"alertRule": "r"}, waiting={"count": 3, "recent": []})


@pytest.mark.parametrize("watched", [True, False])
@pytest.mark.parametrize("early", [True, False])
def test_cards_of_alerts_looked_into_together_close_only_when_all_are_resolved(carded, watched, early):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    lead, _ = (post(case, binding_id, alert(f"alert-{number}", targets=(VM + f"-{number}",))).json()["request_id"]
               for number in (2, 3))
    resolve = lambda number: post(case, binding_id, alert(
        f"alert-{number}", condition="Resolved", targets=(VM + f"-{number}",)))
    if not watched:
        raise_card(case, case.remote.records[rid], None, "call-1")
    case.remote.completed(rid)
    ticks(case)
    card = raise_card(case, case.remote.records[lead], STOP_VM, "call-2")
    assert case.hitl.detached_executor.named(card["pending_id"]) == "告警「cpu-high」等 2 則："
    if early:
        resolve(2)
    case.remote.completed(lead)
    ticks(case)
    if not early:
        resolve(2)
    ticks(case)
    assert state(case, card) == "pending"
    resolve(3)
    ticks(case)
    assert state(case, card) == "interrupted"


def test_an_alert_resolved_while_it_waited_says_so_to_its_own_turn(carded):
    case = carded
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    waited = post(case, binding_id, alert("alert-2", targets=(VM + "-b",))).json()["request_id"]
    at(case, 1)
    post(case, binding_id, alert("alert-2", condition="Resolved", targets=(VM + "-b",)))
    case.remote.completed(rid)
    ticks(case)
    assert case.remote.records[waited].routine.trigger_data["resolvedDateTime"] == (START + timedelta(minutes=1)).isoformat()


@pytest.mark.parametrize("receipt", [
    {"status": "busy_refused", "failure_code": "NATIVE_TURN_BUSY"},
    {"status": "unknown", "failure_code": "NATIVE_TURN_NOT_STARTED"}])
def test_a_first_turn_that_never_ran_is_looked_into_again(carded, receipt):
    """Hosted writes ``unreported`` as it accepts the turn, so its receipt carries an outcome though nothing ran."""
    case = carded
    rid = post(case, bind(case)["binding"]["binding_id"], alert()).json()["request_id"]
    case.remote.records[rid] = NativeReceipt.model_validate({
        **case.remote.records[rid].model_dump(), **receipt, "outcome": {"status": "unreported"}})
    ticks(case)
    assert "我會接著查。" in texts(case)[-1]
    at(case, 10)  # a turn that failed waits a little before the next
    ticks(case)
    assert [turn.routine.alert.round for turn in rounds(case)] == [2] and work_of(case, rid).asked is None


def test_a_full_conversation_asks_the_owner_instead_of_more_rounds_there(carded):
    case = carded
    rid = post(case, bind(case)["binding"]["binding_id"], alert()).json()["request_id"]
    case.remote.records[rid] = NativeReceipt.model_validate({
        **case.remote.records[rid].model_dump(), "status": "unknown", "failure_code": "NATIVE_STATE_FULL",
        "outcome": {"status": "unreported"}})
    ticks(case)
    at(case, 120)
    ticks(case)
    assert TEXT["state_full"] in texts(case)[-1] and "我會接著查" not in texts(case)[-1]
    view = question(case, rid)
    asked = view.question.command.question
    assert rounds(case) == [] and work_of(case, rid).ended is None and asked.choices == (AGREE,)
    assert "這段對話存的內容滿了" in asked.question and "/foundry_new_preview" in asked.question
    # It can wait for days, so an API rolled back to release 82 has to read the row: its fields only.
    assert set(work_of(case, rid).turn.model_dump()) == {"request_id", "outcome", "cards", "failed", "cancelled"}
    assert post(case, work_of(case, rid).binding_id, alert("alert-2")).json()["outcome"] == "joined"  # fired again
    at(case, 240)
    ticks(case)
    assert rounds(case) == []
    answer(case, view, AGREE)
    ticks(case)
    assert work_of(case, rid).ended == "agreed" and "還沒查完就停下" in texts(case)[-1]


def test_an_action_allowed_in_a_full_conversation_opens_no_round_after_it(carded):
    case = carded
    rid = post(case, bind(case)["binding"]["binding_id"], alert()).json()["request_id"]
    turn = case.remote.records[rid]
    card = raise_card(case, turn, None, "call-1")
    case.remote.records[rid] = NativeReceipt.model_validate({
        **turn.model_dump(), "status": "unknown", "failure_code": "NATIVE_STATE_FULL",
        "outcome": {"status": "unreported"}})
    ticks(case)
    assert work_of(case, rid).asked is None  # its approval card still waits
    allow(case, card)
    assert carry(case, turn, card, "exec-1").status_code == 200
    ended(case, executor_rid(case, turn, card), "not_done", wait=30)
    at(case, 10)
    ticks(case)
    assert work_of(case, rid).asked is None  # it asked for time to see whether the action worked
    at(case, 40)
    ticks(case)
    asked = question(case, rid).question.command.question
    assert rounds(case) == [] and asked.choices == (AGREE,) and "這段對話存的內容滿了" in asked.question


def test_a_cancelled_round_ends_the_work_and_says_so(carded):
    case = carded
    _, rid = opened(case, "not_done", cancel_requested=True)
    assert work_of(case, rid).ended == "stopped" and "已停止（你取消了這一輪）" in texts(case)[-1]


def test_cards_past_the_sending_time_are_owed_to_the_next_tick(carded):
    from shared_context.native_routines import SEND_BUDGET_SECONDS

    work, sent, now = carded.clock.alerts.work, [], [0]

    class Relay:
        def announce(self, owner, qid):
            sent.append(qid)
            now[0] += SEND_BUDGET_SECONDS
    work.questions, work.owed = Relay, [("owner", "q-1"), ("owner", "q-2")]
    work.send_owed(lambda *_, **__: None, lambda: now[0])
    assert sent == ["q-1"]


def test_what_the_owner_allowed_comes_first_and_the_alerts_still_get_their_time(carded, monkeypatch):
    case, order, now = carded, [], [0]
    case.clock.monotonic = lambda: now[0]

    def actions(note, deadline, clock):
        order.append("actions")
        now[0] = deadline + 1  # a computer that does not answer
    monkeypatch.setattr(case.clock.executor, "tick", actions)
    monkeypatch.setattr(case.clock.alerts, "tick", lambda note, deadline, clock: order.append(deadline - clock()))
    case.clock.tick()
    assert order == ["actions", case.clock.budget]


def test_events_looked_into_together_are_resolved_once_each_is(generic, monkeypatch):
    """An older Hosted: the fix's watch hears of every event its turn looked into, also of one that resolved and fired
    again before that turn opened."""
    from shared_context.native_alert_watch import WINDOW_ENV
    from test_native_alert_result_notice import notified
    from test_native_hitl_detached_executor import with_hitl

    case = notified(with_hitl(generic, monkeypatch, executor=False), **{WINDOW_ENV: "30"})
    case.clock.alerts._now = case.hitl._now = case.at
    binding_id = bind_senders(case)
    close = lambda name, id="close": send(
        case, binding_id, event(f"{id}-{name}", correlation_id=name, status="resolved")).json()
    first, lead, _ = (send(case, binding_id, event(f"t-{number}", correlation_id=name)).json()["request_id"]
                      for number, name in enumerate(("INC-1", "INC-2", "INC-3")))
    close("INC-3", "early")
    at(case, 1)
    send(case, binding_id, event("t-3", correlation_id="INC-3"))
    case.remote.completed(first)
    ticks(case)
    case.remote.completed(lead)
    ticks(case)
    at(case, 5)
    seed(case, binding_id, lead, state="verifying", alert_id="t-1", deadline=case.at() + timedelta(minutes=30))
    assert close("INC-2")["outcome"] == "resolved"
    ticks(case)
    assert saved(case, binding_id).state == "verifying"
    assert close("INC-3")["outcome"] == "resolved"
    ticks(case)
    assert saved(case, binding_id).state == "resolved"
