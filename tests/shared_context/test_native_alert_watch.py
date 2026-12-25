"""ADR-0023 resolved-only: after an approved fix the watch waits for the alert's source alone. A new Fired of the same
rule reopens it, Resolved resolves it, and silence past the window hands it to the owner; the owner's Teams hears how
it ended once. ADR-0028 step 3: a reply is never read, so only cards open a watch (test_native_alert_cards); the
verifying watches here are seeded as a card that ran, or a text fix before step 3, leaves them. Same doubles as
test_native_alert_result_notice."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from shared_context.native_alert_watch import (
    NO_MORE, SILENT, WINDOW_ENV, AlertWatch, alert_verify_settings, close_out_text, closing, rule_of)
from shared_context.native_result_notice import teams_lines
from shared_context.native_routine_wire import NativeRoutineTurnSource
from test_native_alert_ingress import alert, alert_api, alert_turns, bind, post, view_of
from test_native_alert_result_notice import HEADING, START, notified, texts
from test_native_result_notice import WORKBENCH
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_turn_api import native_api
from test_native_routine_api import routine_api
from test_native_responses_api import responses_api

FIX = "結論：VM 被停止\n信心：高\n\n修復提案：\n- 動作：啟動 VM\n\n處置結果：已執行"
# ADR-0023 「告警事實訊息」 of test_native_alert_ingress.alert(): sent once while the alert turn runs.
FACTS = ("告警「cpu-high」（Sev3，觸發）\n\n資源：vm-1\n\n觸發時間：2026-12-03 09:02（台北時間）\n\n"
         "助理正在查原因，查完會把回覆傳給你。")
CLOSE = "告警「cpu-high」（Sev3）\n\n"


@pytest.fixture
def watched(alert_api):
    case = notified(alert_api, **{WINDOW_ENV: "30"})
    case.clock.alerts._now = case.at
    return case


def answered(case, result=FIX):
    """An alert turn that ended with ``result`` and raised no card: (binding_id, rid)."""
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    case.remote.text = result
    case.remote.completed(rid)
    case.clock.tick()
    return binding_id, rid


def seed(case, binding_id, rid, **fields):
    """The binding's watch row as ``fields`` save it, over the alert of ``answered``."""
    service, essentials = case.clock.alerts, alert()["data"]["essentials"]
    row = {"binding_id": binding_id, "fix_rid": rid, "alert_id": essentials["alertId"],
           "alert_rule": rule_of(essentials), "essentials": essentials, "started_at": case.at(), **fields}
    watch = AlertWatch.model_validate_json(json.dumps(row, default=str))
    service._watch_change(binding_id, "seed", rid, lambda current, rows: watch)
    return watch


def fix(case):
    """A fix that ran after the alert turn ended: the binding's watch verifying for 30 minutes."""
    binding_id, rid = answered(case)
    seed(case, binding_id, rid, state="verifying", action="啟動 VM", deadline=case.at() + timedelta(minutes=30))
    return binding_id, rid


def at(case, minutes):
    case.now[0] = START + timedelta(minutes=minutes)


def saved(case, binding_id):
    from shared_context.native_alerts import _read
    service = case.clock.alerts
    return _read(service.store.read_record(service.key("watch", binding_id)), AlertWatch)


def close_outs(case):
    return [text for text in texts(case) if text.startswith(CLOSE)]


def test_settings_are_off_by_default_and_take_whole_minutes():
    assert alert_verify_settings({}) is None
    assert alert_verify_settings({WINDOW_ENV: "30"}).window_minutes == 30
    with pytest.raises(ValueError):
        alert_verify_settings({WINDOW_ENV: "half"})
    with pytest.raises(ValueError):
        alert_verify_settings({WINDOW_ENV: str(24 * 60 + 1)})


@pytest.mark.parametrize("reply", [FIX, "結論：批次工作\n信心：中\n\n修復提案：無，不需要改", "結論：批次工作\n信心：中",
                                   "處置結果：不需修改", "處置結果：未執行（拒絕）"])
def test_a_reply_with_no_card_opens_no_watch_and_goes_to_teams_as_it_is(watched, reply):
    """ADR-0028 step 3: whatever the reply says about a fix, it is the report; no card, nothing to watch."""
    binding_id, _ = answered(watched, reply)
    assert saved(watched, binding_id) is None
    assert texts(watched) == [FACTS, HEADING + "\n\n" + teams_lines(reply) + "\n\n工作台：" + WORKBENCH]
    at(watched, 60)
    watched.clock.tick()
    assert len(alert_turns(watched)) == 1 and len(texts(watched)) == 2
    assert view_of(watched, binding_id)["in_flight"] is None


def test_the_source_resolving_the_alert_closes_the_watch_at_the_next_tick_with_no_check_turn(watched):
    """Neal 2026-12-09: dev run22, aks03 and ca03 escalated on wrong check verdicts though Azure Monitor resolved each
    alert 9-19 minutes after the fix; its Resolved alone now closes the watch."""
    case = watched
    binding_id, fix_rid = fix(case)
    started = saved(case, binding_id)
    assert (started.state, started.fix_rid, started.deadline) == ("verifying", fix_rid, START + timedelta(minutes=30))
    assert texts(case)[0] == FACTS and len(texts(case)) == 2
    at(case, 25)
    case.clock.tick()
    assert saved(case, binding_id).state == "verifying" and len(texts(case)) == 2
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    assert saved(case, binding_id).state == "verifying"
    at(case, 26)
    case.clock.tick()
    closed = saved(case, binding_id)
    assert (closed.state, closed.closed_by, closed.notified) == ("resolved", None, True)
    assert close_outs(case) == [CLOSE + "狀態：已解決\n\n解除：17:25（台北時間）\n\n處置：啟動 VM"
                                "\n\n工作台：" + WORKBENCH]
    at(case, 90)
    case.clock.tick()
    assert len(alert_turns(case)) == 1 and len(texts(case)) == 3


def test_a_resolve_that_came_before_the_clock_saw_the_fix_is_not_called_before_it(watched):
    """dev 2026-12-25: the fix ran at 12:20, the resolve came at 12:21, the clock saw both at 12:22 and the close-out
    said the alert had resolved before the fix. ``started_at`` is only when the clock saw the fix."""
    case = watched
    binding_id, rid = answered(case)
    seed(case, binding_id, rid, state="verifying", action="啟動 VM", resolved_at=START - timedelta(minutes=1),
         deadline=case.at() + timedelta(minutes=30))
    case.clock.tick()
    assert saved(case, binding_id).state == "resolved"
    assert close_outs(case)[-1].startswith(CLOSE + "狀態：已解決\n\n解除：16:59（台北時間）\n\n")


def test_a_window_with_no_resolved_hands_the_alert_to_the_owner_once_in_facts_alone(watched):
    """A failed fix leaves a stateful alert silent, and an activity log alert never resolves: the window ends it. The
    close-out says what happened, not which source or which kind of alert stays silent (ADR-0028 step 3)."""
    case = watched
    binding_id, _ = fix(case)
    at(case, 29)
    case.clock.tick()
    assert saved(case, binding_id).state == "verifying"
    at(case, 30)
    case.clock.tick()
    closed = saved(case, binding_id)
    assert (closed.state, closed.closed_by, closed.notified) == ("escalated", None, True)
    assert close_outs(case) == [
        CLOSE + "狀態：需要你處理\n\n原因：處置後 30 分鐘沒有收到解除。" + NO_MORE
        + "\n\n解除：還沒收到告警解除的通知\n\n處置：啟動 VM\n\n工作台：" + WORKBENCH]
    assert "Azure Monitor" not in close_outs(case)[0]
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    at(case, 40)
    case.clock.tick()
    assert saved(case, binding_id).state == "escalated" and len(close_outs(case)) == 1


def test_the_same_rule_firing_again_reopens_it_with_a_close_out_of_its_own_once(watched):
    """The new alert's own turn may start the binding's next watch, so the reopen is told on its own."""
    case = watched
    binding_id, _ = fix(case)
    at(case, 5)
    rid = post(case, binding_id, alert(alert_id="alert-2")).json()["request_id"]
    reopened = saved(case, binding_id)
    assert (reopened.state, reopened.closed_by, reopened.notified) == ("reopened", None, False)
    case.remote.text = "結論：VM 又被停止\n信心：高"
    case.remote.completed(rid)
    case.clock.tick()
    close_out = texts(case)[-2]
    assert close_out.startswith(CLOSE + "狀態：告警又觸發\n\n")
    assert "\n\n原因：告警在觀察期內又觸發。我不會再自動改任何東西" in close_out
    assert texts(case)[-1] == HEADING + "\n\n" + teams_lines("結論：VM 又被停止\n信心：高") + "\n\n工作台：" + WORKBENCH
    assert saved(case, binding_id).notified is True
    sent = len(texts(case))
    at(case, 40)
    case.clock.tick()
    assert len(alert_turns(case)) == 2 and len(texts(case)) == sent


def test_a_refire_while_the_binding_is_busy_reopens_it_even_after_the_old_alert_resolved(watched):
    """While another rule's turn holds the binding, a Fired of the watched rule is only recorded; the Resolved of the
    old alert that follows must not hide it (ADR-0023 resolved-only, rule 1 before rule 2)."""
    case = watched
    binding_id, _ = fix(case)
    at(case, 5)
    assert post(case, binding_id, alert(alert_id="disk-1", alertRule="disk-full")).status_code == 202
    assert view_of(case, binding_id)["in_flight"] is not None
    assert post(case, binding_id, alert(alert_id="alert-2")).json()["outcome"] == "binding_busy"
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    waiting = saved(case, binding_id)
    assert waiting.state == "verifying" and waiting.refired_at is not None and waiting.resolved_at is not None
    at(case, 6)
    case.clock.tick()
    assert saved(case, binding_id).state == "reopened"
    assert len(close_outs(case)) == 1 and close_outs(case)[0].startswith(CLOSE + "狀態：告警又觸發\n\n")


def test_a_report_only_watch_saved_before_step_3_reads_and_is_never_told_again(watched):
    """Its close-out went out with its alert turn's result (``closed_by``); the clock and a later Resolved leave it."""
    case = watched
    binding_id, rid = answered(case)
    told = len(texts(case))
    seed(case, binding_id, rid, state="reported", closed_by=rid, action="無，不需要改", root_cause="排程關機")
    assert saved(case, binding_id).standalone is False
    at(case, 60)
    case.clock.tick()
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    case.clock.tick()
    assert (saved(case, binding_id).state, len(texts(case))) == ("reported", told)


def test_a_watch_saved_by_the_check_turns_still_reads_and_any_other_unknown_field_is_refused():
    """Watches saved before 2026-12-09 carry five retired fields, and before ADR-0028 step 3 the reply's 根因; they are
    dropped on read, nothing is migrated."""
    old = {"binding_id": "b", "fix_rid": "r" * 16, "alert_id": "a", "alert_rule": "x", "essentials": {},
           "started_at": "2026-12-07T00:00:00+00:00", "every_seconds": 600, "checks": 3, "next_check": 4,
           "verdicts": ["穩定", "穩定", "穩定"], "criterion": "powerState 是 running", "state": "resolved",
           "closed_by": "c" * 64, "resolved_at": "2026-12-07T00:09:00+00:00", "root_cause": "VM 被停止"}
    watch = AlertWatch.model_validate_json(json.dumps(old))
    assert (watch.state, watch.resolved_at) == ("resolved", datetime(2026, 12, 7, 0, 9, tzinfo=timezone.utc))
    assert "檢查：" not in close_out_text(watch) and "VM 被停止" not in close_out_text(watch)
    assert "root_cause" not in watch.model_dump(mode="json")
    with pytest.raises(ValidationError):
        AlertWatch.model_validate_json(json.dumps({**old, "surprise": 1}))


def test_a_watch_still_verifying_from_the_check_turns_ends_at_its_old_window():
    """A row saved before 2026-12-09 had no deadline while verifying; without one it would wait forever."""
    old = AlertWatch.model_validate_json(json.dumps({
        "binding_id": "b", "fix_rid": "r" * 16, "alert_id": "a", "alert_rule": "x", "essentials": {},
        "started_at": "2026-12-07T00:00:00+00:00", "every_seconds": 600, "checks": 3, "state": "verifying"}))
    assert closing(old, datetime(2026, 12, 7, 0, 29, tzinfo=timezone.utc)) == old
    ended = closing(old, datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc))
    assert (ended.state, ended.reason) == ("escalated", SILENT.format(minutes=30))


def test_arm_tool_notes_carry_no_per_resource_read_hints():
    from shared_context.connector_registry import ARM
    # ADR-0024: per-resource-type read hints come from the approved official skills, not ARM tool notes.
    assert "get_resource" not in ARM.read.tool_notes
    assert "execute_resource_action" in ARM.write.tool_notes


def suffixes():
    """``(alert, plain)``: the turn suffix of an alert routine and of a plain scheduled routine."""
    from datetime import datetime, timezone

    from shared_context.behavior_routine_wire import RoutineOccurrence
    from shared_context.native_routine_wire import NativeAlertOccurrence, NativeRoutineOrigin, NativeRoutineTurnSource

    occurrence = RoutineOccurrence(routine_id="binding-1", approved_version="v1", time_zone="UTC",
                                   scheduled_for=datetime(2026, 12, 7, tzinfo=timezone.utc), definition_sha256="a" * 64)
    base = {"tenant_id": "tenant", "team_id": "team", "owner_oid": "owner", "agent_id": "agent",
            "conversation_id": "cid", "occurrence": occurrence, "content_sha256": "b" * 64}
    alert_ = NativeAlertOccurrence(binding_id="binding-1", alert_id="/subscriptions/s/providers/x/alerts/a",
                                   monitor_condition="Fired")
    return tuple(NativeRoutineTurnSource(routine=origin, request_id=origin.request_id, status="started").suffix
                 for origin in (NativeRoutineOrigin(**base, alert=alert_), NativeRoutineOrigin(**base)))

