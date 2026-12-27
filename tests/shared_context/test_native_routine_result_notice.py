"""Every ended scheduled turn sends one result message to the owner's Teams chat through the Agent's notify relay
(``FA_NATIVE_HITL_RESULT_NOTICE=1``), and its occurrence settles only once that message is sent or given up (ADR-0020);
a turn that says it has nothing new settles without one.

The API app, the routine clock and store, and ``ResultNotice`` CAS are real; the Team data Table, Hosted, the relay's
HTTP and the managed identity token are offline doubles."""

from datetime import timedelta
from types import SimpleNamespace
import json
import logging

import httpx
import pytest

from conftest import InMemoryRepository
from shared_context import native_routines
from shared_context.behavior_agent_template import TemplateSkill
from shared_context.behavior_capabilities import CapabilityRef
from shared_context.behavior_native_turn_wire import NativeReceipt
from shared_context.behavior_team_registry import resolve_agent_scope
from shared_context.native_hitl_wire import RESULT_NOTICE_ENV, NativeHitlTurn
from shared_context.native_result_event import install_result_notice_routes
from shared_context.native_result_notice import MESSAGE_BYTES, ResultNotices, _size, routine_text
from shared_context.native_teams_reach import NOTIFY_RELAYS_ENV, RelayReference, TeamsReach, reach_key
from shared_context.native_teams_relay import CHAT_PARTITION, TEXT
from test_native_alert_result_notice import handed_off, hr_rows, texts
from test_native_card_notice_send import Token
from test_native_result_notice import INVOCATIONS, REFERENCE, WORKBENCH, environ
from test_native_routine_clock import clock_api, due_minute, expected_rid, publish, routine_records
from test_native_teams_relay import RELAY
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_turn_api import native_api
from test_native_routine_api import routine_api

RESULT = "昨晚有 2 個錯誤。\n先看排程。"
SENT = "昨晚有 2 個錯誤。\n\n先看排程。"
MESSAGE = "Read the original work."
FAILED = ("助理中途停了，這次沒有做完，也不會自動補做。原因：系統沒有記到主因（細節在工作台那則訊息的「詳細」）。"
          "要補做，請在這裡寫出要做什麼；做到哪裡，請到工作台看。\n\n工作台："
          + WORKBENCH)
STATE_FULL = TEXT["state_full"] + "\n\n工作台：" + WORKBENCH
BUSY = "助理當時正忙，這次沒有執行，也不會自動補做。要補做，請在這裡寫出要做什麼。\n\n工作台：" + WORKBENCH
TEAMS_MESSAGE = "tr-" + "a" * 40


STOP = "\n\n不需要這份排程時，請傳「停用排程」。"


def wording(due, said):
    """The whole message: the result first, how to stop the routine last."""
    return f"排程「{MESSAGE}」（{due:%m-%d %H:%M}）的結果：\n\n{said}{STOP}"


def notified(case, *, reach=True, **extra):
    """The result routes on the app whose routine clock already runs; one clock drives the schedule and the leases."""
    case.records, case.calls, case.answers, case.token = InMemoryRepository(), [], [], Token()

    def relay(request):
        case.calls.append((str(request.url), json.loads(request.content)))
        return case.answers.pop(0)() if case.answers else httpx.Response(200, json={"state": "sent"})

    app = case.client.app
    case.cards = ()
    app.state.native_hitl = SimpleNamespace(_now=lambda: case.c.h.time, detached_cards=lambda *_: tuple(case.cards))
    install_result_notice_routes(app, case.composition, environ=environ(case.agent_id, **extra), records=case.records,
                                 credential=case.token, relay_transport=httpx.MockTransport(relay))
    scope = resolve_agent_scope(case.composition.runtime.store, case.composition.config, case.agent_id)
    partition = CHAT_PARTITION.format(tenant=str(scope.tenant_id), team=scope.team_id)
    case.notices = ResultNotices(case.records, partition)
    if reach:
        key = reach_key(RELAY, case.agent_id, scope.human_oid)
        TeamsReach(case.records, partition, case.agent_id, key).remember(RelayReference.model_validate(REFERENCE), 1)
    return case


@pytest.fixture
def routines(clock_api):
    return notified(clock_api)


def started(case, **changes):
    """An enabled routine whose due occurrence was sent and still runs: ``(due, rid)``."""
    due = due_minute(case)
    publish(case, due.strftime("%H:%M"), **changes)
    case.c.h.time = due + timedelta(seconds=2)
    assert case.clock.tick()["triggered"] == 1
    return due, expected_rid(case, due)


def ended(case, rid, text=RESULT):
    case.remote.text = text
    case.remote.completed(rid)


def later(case, **delta):
    case.c.h.time += timedelta(**delta)
    return case.clock.tick()


def watched(case, minutes):
    """The clock keeps checking for ``minutes``, a few minutes apart."""
    for _ in range(minutes // 4):
        later(case, minutes=4)


def owed(case):
    """The occurrences the clock still follows."""
    return [item["request_id"] for item in case.due().json()["occurrences"] if item["registered"]]


def test_a_turn_that_raised_no_card_sends_its_result_once_and_settles(routines, caplog):
    case = routines
    caplog.set_level(logging.DEBUG)
    due, rid = started(case)
    assert case.calls == [] and owed(case) == [rid]
    ended(case, rid)
    later(case, minutes=1)
    assert case.calls == [(INVOCATIONS + "?api-version=v1", {
        "kind": "result", "reference": REFERENCE, "text": wording(due, SENT)})]
    notice = case.notices.load(rid)[0]
    assert (notice.state, notice.via, notice.shape, notice.attempts) == ("sent", "proactive", "full", 1)
    assert owed(case) == []
    later(case, minutes=1)
    later(case, minutes=5)
    assert len(case.calls) == 1
    messages = [record.getMessage() for record in caplog.records]
    assert any(message.startswith("FA_ROUTINE_RESULT_NOTICE_WOKE") and message.endswith("state=sent")
               for message in messages)
    assert not any("昨晚有" in message or MESSAGE in message for message in messages)


def test_a_relay_that_keeps_failing_is_tried_three_times_and_usage_is_recorded_once(routines, caplog):
    from test_turn_usage_ledger import ledger

    case = routines
    case.answers += [lambda: httpx.Response(504)] * 4
    _, rid = started(case)
    ended(case, rid)
    before = ledger(case.c)
    later(case, minutes=1)
    recorded = ledger(case.c)
    assert recorded != before
    for attempt in (2, 3):
        later(case, seconds=60)
        assert len(case.calls) == attempt - 1, "the lease still holds"
        later(case, seconds=61)
        assert len(case.calls) == attempt and owed(case) == [rid]
    later(case, seconds=121)
    notice = case.notices.load(rid)[0]
    assert (notice.state, notice.reason) == ("gave_up", "failed")
    assert len(case.calls) == 3 and owed(case) == [] and ledger(case.c) == recorded
    assert "FA_ROUTINE_RESULT_NOTICE_GAVE_UP attempt=3 reason=failed" in caplog.text


def test_an_interval_routine_skips_the_slot_while_a_result_is_owed_and_runs_the_next(routines):
    case = routines
    case.answers.append(lambda: httpx.Response(504))
    due, rid = started(case, schedule={"kind": "daily", "time_zone": "UTC", "local_time": due_minute(case).strftime(
        "%H:%M"), "every_minutes": 15})
    ended(case, rid)
    case.c.h.time = due + timedelta(minutes=14, seconds=2)
    case.clock.tick()
    case.c.h.time = due + timedelta(minutes=15, seconds=2)
    case.clock.tick()
    assert list(routine_records(case)) == [rid] and len(case.calls) == 1
    later(case, minutes=2)
    assert len(case.calls) == 2 and owed(case) == []
    case.c.h.time = due + timedelta(minutes=30, seconds=2)
    case.clock.tick()
    assert set(routine_records(case)) == {rid, expected_rid(case, due + timedelta(minutes=30))}


@pytest.mark.parametrize("settings,reason", [
    ({"reach": False}, "no_reference"), ({NOTIFY_RELAYS_ENV: None}, None), ({RESULT_NOTICE_ENV: None}, None)])
def test_without_an_address_a_relay_or_the_flag_nothing_is_sent_and_the_next_slot_still_runs(
        clock_api, settings, reason):
    case = notified(clock_api, **settings)
    due, rid = started(case)
    ended(case, rid)
    later(case, minutes=1)
    assert case.calls == [] and owed(case) == []
    assert [case.notices.load(rid)[0].reason] == [reason] if reason else hr_rows(case) == []
    case.c.h.time = due + timedelta(days=1, seconds=2)
    case.clock.tick()
    assert expected_rid(case, due + timedelta(days=1)) in routine_records(case)


def said(case, rid, **outcome):
    """What the assistant said of the turn as it ended (ADR-0029)."""
    case.remote.records[rid] = NativeReceipt.model_validate({
        **case.remote.records[rid].model_dump(), "outcome": outcome})


def test_a_run_whose_assistant_says_nothing_is_new_sends_nothing_and_settles(routines, caplog):
    case = routines
    due, rid = started(case)
    ended(case, rid)
    said(case, rid, status="done", nothing_new=True)
    later(case, minutes=1)
    assert case.calls == [] and hr_rows(case) == [] and owed(case) == []
    assert f"FA_ROUTINE_RESULT_NOTICE_UNSENT rid={rid[:8]} reason=nothing_new" in caplog.text
    case.c.h.time = due + timedelta(days=1, seconds=2)
    case.clock.tick()
    assert expected_rid(case, due + timedelta(days=1)) in routine_records(case)


@pytest.mark.parametrize("outcome", [
    {"status": "done"}, {"status": "not_done", "nothing_new": True}, {"status": "unreported", "nothing_new": True}])
def test_anything_less_than_done_with_nothing_new_is_sent(routines, outcome):
    case = routines
    _, rid = started(case)
    ended(case, rid)
    said(case, rid, **outcome)
    later(case, minutes=1)
    assert len(case.calls) == 1 and SENT in texts(case)[0] and owed(case) == []


@pytest.mark.parametrize(("outcome", "lead", "again"), [
    ({"status": "not_done", "summary": "X 的查詢額度用完了，請到 https://x.example/billing 儲值。"},
     "這次沒有做完。X 的查詢額度用完了，請到 https://x.example/billing 儲值。\n\n", True),
    ({"status": "not_done", "summary": "先看排程。"}, "這次沒有做完。\n\n", True),  # the reply already says it
    ({"status": "unreported"}, "助理沒有確認這次是不是都做完了。\n\n", False),
    ({"status": "done", "summary": "查過了。"}, "", False)])
def test_a_run_that_is_not_done_says_so_first_with_why_and_keeps_its_reply(routines, outcome, lead, again):
    case = routines
    due, rid = started(case)
    ended(case, rid)
    said(case, rid, **outcome)
    later(case, minutes=1)
    following = f"\n\n下次會在 {due + timedelta(days=1):%m-%d %H:%M} 執行。" if again else ""
    assert texts(case) == [wording(due, lead + SENT + following)]


@pytest.mark.parametrize("newer", ["capability", "skill", None])
def test_a_run_that_is_not_done_says_when_the_assistant_has_newer_tools_or_skills(routines, monkeypatch, newer):
    case = routines
    due, rid = started(case)
    used = case.remote.records[rid].capture.template
    now = used if newer is None else used.model_copy(update={
        "skills": (*used.skills, TemplateSkill(name="x-digest", version_id="c" * 32, sha256="a" * 64))}) if (
        newer == "skill") else used.model_copy(update={"settings": used.settings.model_copy(update={
            "capabilities": (*used.settings.capabilities, CapabilityRef(entry_id="x-search", entry_sha256="b" * 64))})})
    monkeypatch.setattr(native_routines, "current_selection",
                        lambda store, policy: SimpleNamespace(command=SimpleNamespace(template=now)))
    ended(case, rid)
    said(case, rid, status="not_done", summary="查不到 X。")
    later(case, minutes=1)
    [text] = texts(case)
    assert ("助理後來加的，這次沒有用到" in text) is (newer is not None) and "下次會在" in text


def test_a_run_that_is_not_done_names_no_next_run_once_its_routine_is_off(routines):
    case = routines
    due, rid = started(case)
    publish(case, due.strftime("%H:%M"), "definition-2", expected_version_id="definition-1", enabled=False)
    ended(case, rid)
    said(case, rid, status="not_done", summary="查不到。")
    later(case, minutes=1)
    assert all("下次會在" not in text for text in texts(case))


def test_a_turn_that_broke_after_saying_nothing_is_new_is_sent(routines):
    case = routines
    due, rid = started(case)
    said(case, rid, status="done", nothing_new=True)
    case.remote.records[rid] = case.remote.records[rid].model_copy(
        update={"status": "unknown", "failure_code": "NATIVE_TURN_UNKNOWN"})
    later(case, minutes=1)
    assert texts(case) == [wording(due, FAILED)]


@pytest.mark.parametrize("cards", [("card-1",), None])
def test_a_run_whose_card_was_raised_or_cannot_be_read_is_sent_whatever_it_says(routines, cards):
    """The card's own notice is tried once; when that failed, this message is how the owner hears of it."""
    case = routines
    due, rid = started(case)
    ended(case, rid)
    said(case, rid, status="done", nothing_new=True)
    case.cards = cards
    later(case, minutes=1)
    assert texts(case) == [wording(due, SENT)]


def test_a_continuation_says_whether_anything_is_new(routines):
    case = routines
    _, rid = started(case)
    child = handed_off(case, rid, "admitted")
    ended(case, child)
    said(case, child, status="done", nothing_new=True)
    later(case, minutes=1)
    assert case.calls == [] and owed(case) == []


def test_the_owner_who_allowed_a_card_still_gets_its_result(routines):
    case = routines
    due, rid = started(case)
    case.notices.hold(rid, case.agent_id, RELAY, TEAMS_MESSAGE, case.c.h.time)
    ended(case, rid)
    said(case, rid, status="done", nothing_new=True)
    later(case, minutes=10)
    assert texts(case) == [wording(due, SENT)] and owed(case) == []


def test_a_result_the_card_path_already_sent_is_not_sent_again(routines):
    case = routines
    _, rid = started(case)
    now = case.c.h.time
    case.notices.hold(rid, case.agent_id, RELAY, TEAMS_MESSAGE, now)
    assert case.notices.reply(rid, "full", RELAY, now)[0] and case.notices.acknowledge(rid, RELAY, now)
    ended(case, rid)
    later(case, minutes=1)
    assert case.calls == [] and owed(case) == []


@pytest.mark.parametrize("undone", [False, True])
def test_a_schedule_whose_card_hosted_reported_is_worded_as_a_schedule(routines, undone):
    """The card path (``deliver``) sends the same words as the clock."""
    case = routines
    due, rid = started(case)
    ended(case, rid)
    if undone:
        said(case, rid, status="not_done", summary="查不到。")
    record = case.remote.records[rid]
    events = case.clock.service.results
    _, attempt = case.notices.claim(rid, case.c.h.time, (case.agent_id, RELAY))
    _, owner = events.turns(case.agent_id)
    events.deliver(owner, NativeHitlTurn(agent_id=case.agent_id, conversation_id=record.conversation_id,
                                         request_id=rid), attempt)
    assert texts(case) == [wording(due, SENT if not undone else
                                   f"這次沒有做完。查不到。\n\n{SENT}\n\n下次會在 {due + timedelta(days=1):%m-%d %H:%M} 執行。")]


def test_the_card_path_names_a_full_conversation(routines):
    case = routines
    due, rid = started(case)
    record = case.remote.records[rid] = case.remote.records[rid].model_copy(
        update={"status": "unknown", "failure_code": "NATIVE_STATE_FULL"})
    events = case.clock.service.results
    _, attempt = case.notices.claim(rid, case.c.h.time, (case.agent_id, RELAY))
    _, owner = events.turns(case.agent_id)
    events.deliver(owner, NativeHitlTurn(agent_id=case.agent_id, conversation_id=record.conversation_id,
                                         request_id=rid), attempt)
    assert texts(case) == [wording(due, STATE_FULL)]


def test_a_teams_allow_holding_the_result_keeps_the_occurrence_until_its_reply_is_acknowledged(routines):
    case = routines
    _, rid = started(case)
    case.notices.hold(rid, case.agent_id, RELAY, TEAMS_MESSAGE, case.c.h.time)
    ended(case, rid)
    later(case, minutes=1)
    assert owed(case) == [rid] and case.notices.load(rid)[0].state == "inline"
    now = case.c.h.time
    assert case.notices.reply(rid, "full", RELAY, now)[0] and case.notices.acknowledge(rid, RELAY, now)
    later(case, minutes=1)
    assert owed(case) == [] and case.calls == []


def test_a_recovered_turn_waits_for_its_continuation_and_sends_that_result_once(routines):
    case = routines
    due, rid = started(case)
    child = handed_off(case, rid)
    later(case, minutes=1)
    handed_off(case, rid, "admitted")
    later(case, minutes=1)
    assert case.calls == [] and hr_rows(case) == [] and owed(case) == [rid]
    ended(case, child)
    later(case, minutes=1)
    later(case, minutes=1)
    assert texts(case) == [wording(due, SENT)]
    assert owed(case) == [] and case.notices.load(rid)[0].state == "sent"


@pytest.mark.parametrize("status,sentence", [
    ({"status": "unknown", "failure_code": "NATIVE_TURN_UNKNOWN"}, FAILED),
    ({"status": "unknown", "failure_code": "NATIVE_STATE_FULL"}, STATE_FULL),
    ({"status": "busy_refused", "failure_code": "NATIVE_AGENT_BUSY"}, BUSY)])
def test_a_turn_that_did_not_finish_says_so(routines, status, sentence):
    case = routines
    due, rid = started(case)
    case.remote.records[rid] = case.remote.records[rid].model_copy(update=status)
    later(case, minutes=1)
    assert texts(case) == [wording(due, sentence)] and owed(case) == []


def test_a_routine_disabled_while_its_turn_runs_sends_no_result(routines):
    case = routines
    due, rid = started(case)
    publish(case, due.strftime("%H:%M"), "definition-2", expected_version_id="definition-1", enabled=False)
    ended(case, rid)
    later(case, minutes=1)
    assert case.calls == [] and hr_rows(case) == []


def test_the_heading_uses_the_schedules_zone_and_a_long_result_sends_its_opening():
    from datetime import datetime, timezone

    occurrence = SimpleNamespace(routine_id="daily-summary", scheduled_for=datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc),
                                 time_zone="Asia/Taipei")
    message = "整理昨晚的錯誤，\n列出要處理的" + "一" * 40
    title = "排程「整理昨晚的錯誤， 列出要處理的" + "一" * 15 + "…」（12-23 01:00）的結果："
    done = SimpleNamespace(state="done", text="甲" * 900 + "\n" + "乙" * MESSAGE_BYTES)
    text, shape = routine_text(occurrence, message, done, WORKBENCH)
    assert (text, shape) == (
        title + "\n\n" + "甲" * 900 + "\n\n（以上是開頭；完整內容在工作台：" + WORKBENCH + "）" + STOP, "summary")
    # The message that just fits, and one character more: both end with how to stop the routine.
    room = (MESSAGE_BYTES - _size(title + "\n\n" + STOP)) // 2
    whole = "乙" * room
    text, shape = routine_text(occurrence, message, SimpleNamespace(state="done", text=whole), WORKBENCH)
    assert (text, shape, _size(text)) == (title + "\n\n" + whole + STOP, "full", MESSAGE_BYTES)
    text, shape = routine_text(occurrence, message, SimpleNamespace(state="done", text=whole + "乙"), WORKBENCH)
    assert (text, shape) == (title + "\n\n（結果太長，完整內容在工作台：" + WORKBENCH + "）" + STOP, "summary")


def all_ended(case, *names):
    """Routines whose runs all ended and owe their results: their RIDs in the clock's order."""
    due = due_minute(case)
    for name in names:
        publish(case, due.strftime("%H:%M"), "definition-" + name, routine_id=name)
    case.c.h.time = due + timedelta(seconds=2)
    assert case.clock.tick()["triggered"] == len(names)
    rids = sorted(routine_records(case))
    for rid in rids:
        ended(case, rid)
    return rids


def two_ended(case):
    return all_ended(case, "daily-summary", "daily-two")


def test_a_hanging_relay_never_takes_the_alert_passes_time(routines):
    """One send may take 65 s, more than a whole tick's budget."""
    case = routines
    two_ended(case)
    now, passes = [0.0], []

    def hang():
        now[0] += 65
        return httpx.Response(504)

    case.answers += [hang] * 6
    case.clock.monotonic = lambda: now[0]
    case.clock.alerts = SimpleNamespace(tick=lambda note, deadline, clock: passes.append(clock() < deadline),
                                        work=SimpleNamespace(send_owed=lambda note, clock: None))
    for _ in range(12):
        before = len(case.calls)
        assert later(case, minutes=1)["deferred"] == 0
        assert len(case.calls) - before <= 1
    assert passes == [True] * 12
    assert len(case.calls) == 6 and owed(case) == []


def test_results_that_end_together_are_all_sent_in_one_tick_so_no_interval_slot_is_lost(routines):
    case = routines
    all_ended(case, "daily-1", "daily-2", "daily-3", "daily-4")
    later(case, minutes=1)
    assert len(case.calls) == 4 and owed(case) == []


def test_no_send_starts_after_30_seconds_of_sending_and_a_run_that_owes_nothing_still_settles(routines):
    case = routines
    rids = all_ended(case, "daily-1", "daily-2", "daily-3", "daily-4")
    now = [0.0]

    def slow():
        now[0] += 16
        return httpx.Response(200, json={"state": "sent"})

    case.answers += [slow] * 3
    case.clock.monotonic = lambda: now[0]
    at = case.c.h.time
    case.notices.hold(rids[3], case.agent_id, RELAY, TEAMS_MESSAGE, at)
    assert case.notices.reply(rids[3], "full", RELAY, at)[0] and case.notices.acknowledge(rids[3], RELAY, at)
    later(case, minutes=1)
    assert len(case.calls) == 2 and owed(case) == [rids[2]]
    later(case, minutes=1)
    assert len(case.calls) == 3 and owed(case) == []


def test_a_result_that_cannot_be_read_does_not_hold_up_the_next_one(routines, monkeypatch, caplog):
    case = routines
    first, second = two_ended(case)
    load = ResultNotices.load

    def broken(self, rid):
        if rid == first:
            raise RuntimeError("synthetic")
        return load(self, rid)

    monkeypatch.setattr(ResultNotices, "load", broken)
    for _ in range(2):
        assert later(case, minutes=1)["refused"] == 0
    assert len(case.calls) == 1 and owed(case) == [first]
    assert caplog.text.count("code=RuntimeError") == 1
    monkeypatch.setattr(ResultNotices, "load", load)
    later(case, minutes=1)
    assert len(case.calls) == 2 and owed(case) == []


def quarter_hourly(case):
    return started(case, schedule={"kind": "daily", "time_zone": "UTC", "local_time": due_minute(case).strftime(
        "%H:%M"), "every_minutes": 15})


def unreadable(case, monkeypatch):
    """The ended run's continuation answers an error on every read."""
    from shared_context import native_result_event
    from shared_context.errors import Problem

    def broken(*_):
        raise Problem(503, "NATIVE_CONTINUATION_UNCONFIRMED", "synthetic")

    monkeypatch.setattr(native_result_event, "continuation_owns_outcome", broken)


@pytest.mark.parametrize("stuck", ["prepared", "unreadable"])
def test_a_continuation_that_never_starts_ends_the_wait_and_the_next_slot_runs(routines, monkeypatch, stuck):
    case = routines
    due, rid = quarter_hourly(case)
    handed_off(case, rid)
    if stuck == "unreadable":
        unreadable(case, monkeypatch)
    later(case, minutes=1)
    watched(case, 176)
    assert case.calls == [] and owed(case) == [rid]
    later(case, minutes=4)
    assert texts(case) == [wording(due, FAILED)] and owed(case) == []
    case.c.h.time = due + timedelta(minutes=195, seconds=2)
    case.clock.tick()
    assert expected_rid(case, due + timedelta(minutes=195)) in routine_records(case) and len(case.calls) == 1


def test_time_the_clock_never_checked_is_not_waiting(routines):
    """A clock that stopped for hours finds the handoff it saw a minute old: the wait starts again."""
    case = routines
    due, rid = started(case)
    child = handed_off(case, rid)
    later(case, minutes=1)
    later(case, hours=3)
    assert case.calls == [] and owed(case) == [rid]
    handed_off(case, rid, "admitted")
    ended(case, child)
    later(case, minutes=1)
    assert texts(case) == [wording(due, SENT)] and owed(case) == []


def test_a_row_that_never_reads_ends_the_wait_without_a_message(routines, monkeypatch, caplog):
    case = routines
    due, rid = quarter_hourly(case)
    ended(case, rid)

    def broken(self, rid):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(ResultNotices, "load", broken)
    later(case, minutes=1)
    assert owed(case) == [rid]
    watched(case, 180)
    assert owed(case) == [] and case.calls == []
    assert "FA_ROUTINE_RESULT_NOTICE_DROPPED" in caplog.text


def test_a_slow_turn_or_continuation_is_never_cut_short(routines):
    """The wait counts only while nothing runs: neither the turn's own hours nor its continuation's."""
    case = routines
    due, rid = started(case)
    later(case, hours=20)
    child = handed_off(case, rid)
    later(case, minutes=1)
    later(case, hours=2)
    handed_off(case, rid, "admitted")
    for _ in range(3):
        later(case, hours=20)
    assert case.calls == [] and rid in owed(case)
    ended(case, child)
    later(case, minutes=1)
    assert texts(case) == [wording(due, SENT)] and rid not in owed(case)


def test_the_real_app_factory_gives_its_routine_clock_the_result_sender(native_api, monkeypatch):
    """The clock is built before the result routes; the factory's order is what connects them."""
    from shared_context.behavior_server import application
    from shared_context.native_result_event import ResultEvents

    composition = native_api.composition
    monkeypatch.setattr(composition, "installation", lambda: None)
    monkeypatch.setattr(composition.runtime, "validate_startup", lambda: None)
    monkeypatch.setenv("FA_NATIVE_ROUTINE_CLOCK", "api")
    monkeypatch.setenv("FA_NATIVE_HITL_ENABLED", "1")
    for name, value in environ(composition.config.targets[0].agent_id).items():
        monkeypatch.setenv(name, value)
    app = application(composition)
    results = app.state.native_routine_clock.service.results
    assert isinstance(results, ResultEvents) and results.relays and results.workbench == WORKBENCH
