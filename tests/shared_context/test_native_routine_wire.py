"""Native routine attribution preserves original identity without becoming a human instruction."""

from datetime import datetime, timedelta, timezone
import hashlib
import json

import pytest
from pydantic import ValidationError

from shared_context.behavior_routine_wire import RoutineOccurrence
from test_native_turn_wire import capture


def routine_origin():
    from shared_context.native_routine_wire import NativeRoutineOrigin

    return NativeRoutineOrigin(
        tenant_id="tenant", team_id="team", owner_oid="original-owner",
        agent_id="original-agent", conversation_id="original-cid",
        occurrence=RoutineOccurrence(
            routine_id="daily-summary", approved_version="approved-v1", time_zone="Asia/Taipei",
            scheduled_for=datetime(2026, 10, 4, 1, tzinfo=timezone.utc),
            definition_sha256="a" * 64, notification_policy="original-conversation"),
        content_sha256=hashlib.sha256(b"Read the original work.").hexdigest(),
        trigger_data={"purpose": "daily-summary"},
    )


def test_native_routine_round_trip_is_original_scheduled_data_not_a_human_or_approval():
    from shared_context.behavior_native_turn_wire import (
        NATIVE_REQUEST, NativeAgentCommand, NativeReceipt, NativeRoutineSubmit, NativeSubmit,
    )
    from shared_context.behavior_assistant_wire import InstructionSubmit
    from shared_context.native_sdk_profiles import native_context

    origin = routine_origin()
    command = NativeAgentCommand(
        request_id=origin.request_id, conversation_id=origin.conversation_id, content="Read the original work.")
    request = NativeRoutineSubmit(command=command, capture=capture(), routine=origin)
    assert NATIVE_REQUEST.validate_json(request.model_dump_json()) == request
    receipt = NativeReceipt(state_profile=request.state_profile,
        agent_id=origin.agent_id, hosted_session_id="hosted-session", request_id=command.request_id,
        conversation_id=origin.conversation_id, submit_digest=request.sha256,
        capture_digest=request.capture.sha256, command=command, capture=request.capture, routine=origin,
        status="started", turn_number=2)
    restored = NativeReceipt.model_validate_json(receipt.model_dump_json())
    context = native_context(restored, None)
    assert context.turn_origin.source_kind == "routine"
    assert context.turn_origin.actor_role == "routine-producer"
    assert context.turn_origin.routine == origin
    assert context.turn_origin.authorization is False and origin.authorization is False
    assert restored.human_origin is False
    assert command.authorize_own_result is False
    human = NativeSubmit(
        command=InstructionSubmit(request_id="human-rid", content="A human question"), capture=capture())
    assert "routine" not in human.model_dump(mode="json")
    with pytest.raises(ValidationError):
        NativeSubmit.model_validate_json(json.dumps({
            **human.model_dump(mode="json"), "routine": origin.model_dump(mode="json"),
        }))


def test_the_routine_note_tells_the_model_to_do_the_work_while_tool_calls_stay_gated():
    # gpt-5.4-mini read "authorization": false and "not ... operation approval" as "do nothing" on dev 2026-12-01.
    from shared_context.native_routine_wire import NativeRoutineTurnSource

    origin = routine_origin()
    source = NativeRoutineTurnSource(routine=origin, request_id=origin.request_id, status="started")
    note = source.suffix
    assert '"authorization":false' not in note and "operation approval" not in note
    assert '"authorization":false' in source.model_dump_json()
    event = note.split("## Scheduled routine event\n", 1)[1].split("\n", 1)[0]
    assert json.loads(event)["routine"]["occurrence"]["routine_id"] == "daily-summary"
    assert "Do the original scheduled work now: call the tools it needs directly." in note
    assert "the platform checks tool calls against the Team rules" in note


# Interval routines (docs/routine-interval-design.md, Neal 2026-12-01): an optional `every_minutes` on the daily schedule.
DAILY_DEFINITION = {
    "request_id": "definition-1", "routine_id": "daily-summary", "conversation_id": "native-cid", "kind": "routine",
    "content": "Read the original work.", "schedule": {"kind": "daily", "time_zone": "Asia/Taipei", "local_time": "09:00"},
    "enabled": True, "tenant_id": "tenant", "team_id": "team", "agent_id": "agent", "owner_oid": "owner",
    "approved_at": "2026-10-01T00:00:00Z"}


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


def schedule(local_time="09:00", every_minutes=None, time_zone="UTC"):
    from shared_context.native_routine_wire import NativeDailySchedule
    return NativeDailySchedule.model_validate_json(json.dumps({
        "time_zone": time_zone, "local_time": local_time,
        **({} if every_minutes is None else {"every_minutes": every_minutes})}))


def problem_code(call):
    from shared_context.errors import Problem
    with pytest.raises(Problem) as refused:
        call()
    return refused.value.body["error"]["code"]


def test_a_daily_definition_dumps_and_hashes_exactly_as_before_interval_routines():
    from shared_context.native_routine_wire import NativeRoutineDefinition
    daily = NativeRoutineDefinition.model_validate_json(json.dumps(DAILY_DEFINITION))
    # Bytes and digest from the base commit e0d1d9ac, before `every_minutes` existed.
    assert daily.model_dump_json() == (
        '{"request_id":"definition-1","routine_id":"daily-summary","expected_version_id":null,'
        '"conversation_id":"native-cid","kind":"routine","schedule":{"kind":"daily","time_zone":"Asia/Taipei",'
        '"local_time":"09:00"},"content":"Read the original work.","trigger_data":{},"enabled":true,'
        '"tenant_id":"tenant","team_id":"team","agent_id":"agent","owner_oid":"owner",'
        '"approved_at":"2026-10-01T00:00:00Z"}')
    assert daily.sha256 == "e99142ed34e36778cff19927ec47ac01d547bb1acf2ac1b5c003acc779639640"
    hourly, quarter = (NativeRoutineDefinition.model_validate_json(json.dumps({**DAILY_DEFINITION, "schedule": {
        **DAILY_DEFINITION["schedule"], "every_minutes": minutes}})) for minutes in (60, 15))
    assert hourly.schedule.every_minutes == 60 and '"every_minutes":60' in hourly.model_dump_json()
    assert len({daily.sha256, hourly.sha256, quarter.sha256}) == 3


@pytest.mark.parametrize("minutes", [15, 20, 30, 60, 120, 180, 240, 360, 480, 720])
def test_every_minutes_takes_only_the_allowed_intervals(minutes):
    assert schedule(every_minutes=minutes).every_minutes == minutes


@pytest.mark.parametrize("minutes", [10, 25, 1440, 0, -60, "60", 60.5])
def test_every_minutes_refuses_other_values(minutes):
    with pytest.raises(ValidationError):
        schedule(every_minutes=minutes)


def test_a_reminder_refuses_an_interval_and_a_proposal_carries_it_into_its_schedule():
    from shared_context.native_routine_wire import NativeRoutineChange, NativeRoutineProposal
    reminder = {"request_id": "reminder-v1", "routine_id": "reminder", "conversation_id": "native-cid",
                "kind": "reminder", "related_request_id": "unfinished", "enabled": True,
                "schedule": {"kind": "daily", "time_zone": "UTC", "local_time": "09:00"}}
    assert NativeRoutineChange.model_validate_json(json.dumps(reminder)).kind == "reminder"
    with pytest.raises(ValidationError, match="interval"):
        NativeRoutineChange.model_validate_json(json.dumps({
            **reminder, "schedule": {**reminder["schedule"], "every_minutes": 60}}))
    draft = {"local_time": "09:10", "time_zone": "Asia/Taipei", "content": "Check the error rate."}
    daily = NativeRoutineProposal.model_validate_json(json.dumps(draft))
    assert daily.every_minutes is None and daily.model_dump(mode="json") == draft
    assert daily.schedule.model_dump(mode="json") == {"kind": "daily", "time_zone": "Asia/Taipei", "local_time": "09:10"}
    interval = NativeRoutineProposal.model_validate_json(json.dumps({**draft, "every_minutes": 15}))
    assert interval.schedule.model_dump(mode="json") == {
        "kind": "daily", "time_zone": "Asia/Taipei", "local_time": "09:10", "every_minutes": 15}


@pytest.mark.parametrize("value,now,latest", [
    # Daily: today's slot once it arrived, else yesterday's.
    (("09:00", None), utc(2026, 10, 5, 8, 59), utc(2026, 10, 4, 9)),
    (("09:00", None), utc(2026, 10, 5, 9), utc(2026, 10, 5, 9)),
    # Every hour from 09:00 is every whole hour, before 09:00 too.
    (("09:00", 60), utc(2026, 10, 5, 3, 59, 59), utc(2026, 10, 5, 3)),
    # A non-round first slot: :10, :25, :40, :55 of every hour.
    (("09:10", 15), utc(2026, 10, 5, 14, 24), utc(2026, 10, 5, 14, 10)),
    (("09:10", 15), utc(2026, 10, 5, 14, 25), utc(2026, 10, 5, 14, 25)),
    # Wrapping past midnight: 22:00 + 240 is 02, 06, 10, 14, 18, 22; just after midnight the latest is yesterday's 22:00.
    (("22:00", 240), utc(2026, 10, 5, 0, 30), utc(2026, 10, 4, 22)),
    (("22:00", 240), utc(2026, 10, 5, 2, 0, 1), utc(2026, 10, 5, 2)),
    (("23:50", 720), utc(2026, 10, 5, 11, 49), utc(2026, 10, 4, 23, 50)),
    (("23:50", 720), utc(2026, 10, 5, 11, 50), utc(2026, 10, 5, 11, 50)),
])
def test_latest_occurrence_is_the_newest_slot_of_the_day_that_has_arrived(value, now, latest):
    from shared_context.behavior_routine_wire import latest_occurrence
    assert latest_occurrence(schedule(*value), now) == latest


def test_a_submitted_interval_occurrence_must_be_on_the_grid_arrived_and_the_latest():
    from shared_context.behavior_routine_wire import _occurrence
    value, now = schedule("09:10", 15), utc(2026, 10, 5, 14, 30)
    assert _occurrence(value, utc(2026, 10, 5, 14, 25), now) == utc(2026, 10, 5, 14, 25)
    assert problem_code(lambda: _occurrence(value, utc(2026, 10, 5, 14, 20), now)) == "ROUTINE_OCCURRENCE_INVALID"
    assert problem_code(lambda: _occurrence(value, utc(2026, 10, 5, 14, 40), now)) == "ROUTINE_OCCURRENCE_FUTURE"
    assert problem_code(lambda: _occurrence(value, utc(2026, 10, 5, 14, 10), now)) == "ROUTINE_OCCURRENCE_STALE"
    assert problem_code(lambda: _occurrence(value, utc(2026, 10, 4, 14, 25), now)) == "ROUTINE_OCCURRENCE_STALE"
    daily = schedule("09:10")
    assert problem_code(lambda: _occurrence(daily, utc(2026, 10, 5, 14, 25), now)) == "ROUTINE_OCCURRENCE_INVALID"


def test_dst_skips_only_the_missing_or_repeated_interval_slots():
    from shared_context.behavior_routine_wire import latest_occurrence
    hourly, quarter = (schedule("00:00", minutes, "America/New_York") for minutes in (60, 15))
    # 2027-03-14 02:00 EST does not exist: 01:00 EST runs, then 03:00 EDT; no 02:xx slot is ever the latest.
    assert latest_occurrence(hourly, utc(2027, 3, 14, 6, 59)) == utc(2027, 3, 14, 6)
    assert latest_occurrence(hourly, utc(2027, 3, 14, 7)) == utc(2027, 3, 14, 7)
    assert latest_occurrence(quarter, utc(2027, 3, 14, 6, 50)) == utc(2027, 3, 14, 6, 45)
    assert latest_occurrence(quarter, utc(2027, 3, 14, 7, 5)) == utc(2027, 3, 14, 7)
    # 2027-11-07 01:00-01:59 repeats: each 01:xx slot is ambiguous and refused (four for every 15 minutes), 02:00 EST runs.
    for now in (utc(2027, 11, 7, 5, 30), utc(2027, 11, 7, 6, 30)):
        assert problem_code(lambda: latest_occurrence(hourly, now)) == "ROUTINE_LOCAL_TIME_AMBIGUOUS"
    assert {problem_code(lambda: latest_occurrence(quarter, utc(2027, 11, 7, 5) + timedelta(minutes=minute)))
            for minute in range(0, 120, 15)} == {"ROUTINE_LOCAL_TIME_AMBIGUOUS"}
    assert latest_occurrence(hourly, utc(2027, 11, 7, 7)) == utc(2027, 11, 7, 7)
    assert latest_occurrence(quarter, utc(2027, 11, 7, 4, 50)) == utc(2027, 11, 7, 4, 45)


@pytest.mark.parametrize("value,now,expected", [
    (("09:00", None), utc(2026, 10, 5, 9), utc(2026, 10, 6, 9)),
    (("09:00", 60), utc(2026, 10, 5, 14, 30), utc(2026, 10, 5, 15)),
    (("09:10", 15), utc(2026, 10, 5, 23, 56), utc(2026, 10, 6, 0, 10)),
    (("22:00", 240), utc(2026, 10, 5, 22), utc(2026, 10, 6, 2)),
])
def test_next_run_is_the_next_slot_after_now(value, now, expected):
    from shared_context.native_routine_wire import next_daily_run
    assert next_daily_run(schedule(*value), now) == expected


def test_routines_and_proposals_default_on_and_only_zero_turns_them_off():
    from shared_context.errors import Problem
    from shared_context.native_routine_wire import native_routines_enabled, routine_proposals_enabled

    assert native_routines_enabled({}) is True
    assert routine_proposals_enabled({}) is True
    assert native_routines_enabled({"FA_NATIVE_ROUTINES_ENABLED": "1"}) is True
    assert native_routines_enabled({"FA_NATIVE_ROUTINES_ENABLED": "0"}) is False
    assert routine_proposals_enabled({"FA_NATIVE_ROUTINE_PROPOSALS": "0"}) is False
    assert routine_proposals_enabled({"FA_NATIVE_ROUTINES_ENABLED": "0"}) is False
    assert routine_proposals_enabled({"FA_NATIVE_ROUTINES_ENABLED": "1"}) is True
    with pytest.raises(Problem) as refused:
        native_routines_enabled({"FA_NATIVE_ROUTINES_ENABLED": "true"})
    assert refused.value.body["error"]["code"] == "NATIVE_ROUTINES_DISABLED"
