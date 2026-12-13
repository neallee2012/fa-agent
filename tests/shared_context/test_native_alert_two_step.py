"""ADR-0023 two-step: the alert turn diagnoses and proposes; the watch then closes with one close-out message. The
alert clock, ``NativeAlertService``, the watch CAS and ``ResultNotice`` CAS are real; Hosted, the relay's HTTP and the
token are the offline doubles of test_native_alert_watch."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from shared_context.native_alert_watch import SILENT, AlertWatch, close_out_text
from shared_context.native_result_event import message_id
from shared_context.native_result_notice import close_out_message, facts_text, teams_lines
from test_native_alert_ingress import alert, bind, post, view_of
from test_native_alert_result_notice import HEADING, START, texts
from test_native_alert_watch import FACTS, answered, at, saved, suffixes, watched  # noqa: F401
from test_native_result_notice import WORKBENCH
from test_native_alert_ingress import alert_api  # noqa: F401
from test_conversation_transfer_startup import synthetic_standing_v1  # noqa: F401
from instruction_flow_helpers import instruction_models  # noqa: F401
from test_m3_auth import jwk_client, signing_key  # noqa: F401
from test_native_turn_api import native_api  # noqa: F401
from test_native_routine_api import routine_api  # noqa: F401
from test_native_responses_api import responses_api  # noqa: F401

CAUSE = ("admin@contoso.com 在 2026-12-05 16:54:35（Asia/Taipei）執行 "
         "Microsoft.Compute/virtualMachines/deallocate/action")
PROPOSE = ("結論：VM 被人工關機\n信心：高\n根因：" + CAUSE + "\n證據：Activity Log 一筆 deallocate 成功；Resource Health "
           "Unavailable\n\n修復提案：\n- 動作：啟動 vm-1（start）\n- 範圍：vm-1\n- 回復：再停止 vm-1\n"
           "\n建議下一步\n【需主人批准】啟動 vm-1\n\n處置結果：未執行（待批准）")
CLOSE_HEADING = "告警「cpu-high」（Sev3）\n\n"
NO_MORE = "我不會自動再改任何東西；要再修，需要新的提案和你的批准"


def watch_of(**changes):
    return AlertWatch(**{"binding_id": "b", "fix_rid": "r" * 64, "alert_id": "a", "alert_rule": "cpu-high",
                         "essentials": {"alertRule": "cpu-high", "severity": "Sev3"},
                         "started_at": datetime(2026, 12, 7, 12, tzinfo=timezone.utc), **changes})


def test_a_watch_saved_before_the_two_step_flow_still_reads():
    old = {"kind": "native_alert_watch", "binding_id": "b", "fix_rid": "r" * 64, "alert_id": "a", "alert_rule": "x",
           "essentials": {}, "started_at": "2026-12-07T00:00:00+00:00", "every_seconds": 600, "checks": 3,
           "verdicts": ["復發"], "state": "escalated", "closed_by": "c" * 64, "reason": "第 1 次檢查結果是「復發」"}
    watch = AlertWatch.model_validate_json(json.dumps(old))
    assert watch.state == "escalated" and "檢查：" not in close_out_text(watch)
    assert (watch.action, watch.deadline, watch.followup_rid, watch.notified) == ("", None, None, False)
    assert watch.standalone is False


# The close-out text.


# Each close-out line is a paragraph of its own: Teams renders the relay's text as Markdown, where one line break only
# joins the lines (t56: the whole close-out arrived as one line).
@pytest.mark.parametrize("changes,expected", [
    ({"state": "resolved", "resolved_at": datetime(2026, 12, 7, 12, 9, tzinfo=timezone.utc), "action": "啟動 vm-1"},
     ("狀態：已解決", "解除：20:09（台北時間）", "處置：啟動 vm-1")),
    ({"state": "resolved", "resolved_at": datetime(2026, 12, 7, 11, 58, tzinfo=timezone.utc), "action": "啟動 vm-1"},
     ("狀態：已解決", "解除：19:58（台北時間），在處置之前", "處置：啟動 vm-1")),
    ({"state": "escalated", "reason": SILENT.format(minutes=30), "action": "啟動 vm-1"},
     ("狀態：需要你處理（升級）", "解除：到結案時還沒收到", "處置：啟動 vm-1",
      "原因：處置後 30 分鐘沒有收到解除。" + NO_MORE)),
    ({"state": "reopened", "reason": "告警在觀察期內又觸發"},
     ("狀態：告警又觸發（重開）", "解除：到結案時還沒收到", "處置：沒有記錄", "原因：告警在觀察期內又觸發。" + NO_MORE)),
    ({"state": "expired", "reason": "30 分鐘內沒有批准", "action": "啟動 vm-1"},
     ("狀態：逾時未處理（沒有改任何東西）", "解除：到結案時還沒收到", "處置：無（沒有改任何東西）",
      "原因：30 分鐘內沒有批准。" + NO_MORE)),
    ({"state": "rejected", "reason": "你拒絕了這次修復", "resolved_at": datetime(2026, 12, 7, 16, 5, tzinfo=timezone.utc)},
     ("狀態：已拒絕（沒有改任何東西）", "解除：00:05（台北時間）", "處置：無（沒有改任何東西）",
      "原因：你拒絕了這次修復。" + NO_MORE)),
])
def test_each_close_out_says_how_it_ended_why_and_what_fa_changed(changes, expected):
    assert close_out_text(watch_of(**changes)) == "\n\n".join(expected)


def test_a_close_out_message_says_狀態_once_and_puts_each_line_apart():
    """t56: 「告警「alert-t56-r1b-aks」（Sev3）結案：結案：逾時未處理…」 on one line."""
    closed = {"state": "expired", "reason": "30 分鐘內沒有批准"}
    named = watch_of(**closed, essentials={"alertRule": "cpu（）high", "severity": "Sev3"})
    told = close_out_message(named, "")
    assert told == "告警「cpu（）high」（Sev3）\n\n" + close_out_text(named)
    assert told.count("狀態：") == 1 and "\n\n狀態：逾時未處理（沒有改任何東西）\n\n解除：" in told
    assert all(line == "" or line.startswith(("告警「", "狀態：", "解除：", "處置：", "原因："))
               for line in told.split("\n"))
    bare = watch_of(**closed, essentials={"alertRule": "cpu（）high"})
    assert close_out_message(bare, "") == "告警「cpu（）high」\n\n" + close_out_text(bare)


def test_the_facts_message_names_the_alert_its_resources_and_the_time_in_taipei():
    essentials = {"alertRule": "vm-" + chr(0x202E) + "stopped", "severity": "Sev1",
                  "firedDateTime": "2026-12-07T11:57:00+00:00",
                  "alertTargetCount": 7, "alertTargetIDs": [f"/subscriptions/s/resourceGroups/g/providers/x/vm-{n}"
                                                            for n in range(5)]}
    assert facts_text(essentials) == (
        "告警「vm-\\u202estopped」（Sev1，觸發）\n\n資源：vm-0、vm-1、vm-2、vm-3、vm-4（另有 2 個）\n\n"
        "觸發時間：2026-12-07 19:57（台北時間）\n\n助理正在查原因，查完會把回覆傳給你。")
    assert facts_text({}) == "告警「未命名規則」（觸發）\n\n助理正在查原因，查完會把回覆傳給你。"


# The service: watches saved before ADR-0028 step 2.


def legacy(case, **stored):
    """A binding whose alert turn proposed in text, with the ``proposed`` watch the code before ADR-0028 step 2 saved
    for it, written as that code stored it (``followup_rid`` and ``owns_result`` included, no ``cards``)."""
    from shared_context.behavior_store import ControlChanges, ControlRequest, ControlWrite
    from shared_context.native_alert_watch import rule_of

    binding_id, rid = answered(case, PROPOSE)
    service = case.clock.alerts
    intent = service._intent(rid)
    essentials = intent.trigger_data["essentials"]
    row = {"kind": "native_alert_watch", "binding_id": binding_id, "fix_rid": rid, "alert_id": intent.alert_id,
           "alert_rule": rule_of(essentials), "essentials": essentials, "context": "", "started_at": START.isoformat(),
           "resolved_at": None, "refired_at": None, "state": "proposed", "closed_by": None, "reason": "",
           "action": "啟動 vm-1（start）", "root_cause": CAUSE, "deadline": (START + timedelta(minutes=30)).isoformat(),
           "followup_rid": None, "owns_result": False, "notified": False, **stored}
    key = service.key("watch", binding_id)
    service.store.transact(ControlRequest(request_id=service.key("test-legacy", rid), request_digest="0" * 64,
                                          read_set=(key,)),
                           lambda rows: ControlChanges(writes=(ControlWrite(row_id=key, mode="create", data=row),),
                                                       result={"request_id": rid}))
    return binding_id, rid


def test_a_proposal_saved_before_the_switch_still_expires_and_says_so_once(watched):
    case = watched
    binding_id, alert_rid = legacy(case)
    at(case, 29)
    case.clock.tick()
    assert saved(case, binding_id).state == "proposed" and len(texts(case)) == 2
    at(case, 30)
    case.clock.tick()
    closed = saved(case, binding_id)
    assert (closed.state, closed.notified, closed.closed_by) == ("expired", True, None)
    assert texts(case)[-1] == (CLOSE_HEADING + "狀態：逾時未處理（沒有改任何東西）"
                               + "\n\n解除：到結案時還沒收到\n\n處置：無（沒有改任何東西）\n\n原因：30 分鐘內沒有批准。"
                               + NO_MORE + "\n\n工作台：" + WORKBENCH)
    at(case, 60)
    case.clock.tick()
    assert len(texts(case)) == 3
    assert case.notices.load(message_id("close", alert_rid, "expired"))[0].state == "sent"


@pytest.mark.parametrize("resolved", [False, True])
def test_a_tapped_proposal_saved_before_the_switch_goes_to_the_owner_as_unsure(watched, resolved):
    """Its follow-up turn may have run the fix, and nothing follows that turn any more: never 「沒有改任何東西」, even
    after a Resolved rewrote the row."""
    case = watched
    binding_id, alert_rid = legacy(case, followup_rid="tr-" + "a" * 40, owns_result=True,
                                   deadline=(START + timedelta(minutes=55)).isoformat())
    if resolved:
        assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
        assert saved(case, binding_id).resolved_at is not None
    at(case, 55)
    case.clock.tick()
    closed = saved(case, binding_id)
    assert (closed.state, closed.reason, closed.notified) == (
        "escalated", "按了建議，但之後的回合不再追蹤，不確定有沒有改動", True)
    assert "沒有改任何東西）" not in texts(case)[-1]
    assert case.notices.load(message_id("close", alert_rid, "escalated"))[0].state == "sent"


def test_a_close_out_the_relay_did_not_confirm_is_sent_again_after_its_lease_and_only_once(watched):
    case = watched
    binding_id, alert_rid = legacy(case)
    case.answers.append(lambda: httpx.Response(500))
    at(case, 30)
    case.clock.tick()
    assert (saved(case, binding_id).state, saved(case, binding_id).notified) == ("expired", False)
    sent = len(case.calls)
    at(case, 31)
    case.clock.tick()
    assert len(case.calls) == sent
    at(case, 33)
    case.clock.tick()
    assert len(case.calls) == sent + 1 and saved(case, binding_id).notified is True
    row = case.notices.load(message_id("close", alert_rid, "expired"))[0]
    assert (row.state, row.attempts) == ("sent", 2)
    at(case, 40)
    case.clock.tick()
    assert len(case.calls) == sent + 1


def test_the_facts_go_out_once_while_the_turn_runs_and_a_blocked_chat_is_not_tried_again(watched):
    case = watched
    case.answers.append(lambda: httpx.Response(200, json={"state": "blocked"}))
    binding_id = bind(case)["binding"]["binding_id"]
    alert_rid = post(case, binding_id, alert()).json()["request_id"]
    case.clock.tick()
    case.clock.tick()
    assert texts(case) == [FACTS]
    row = case.notices.load(message_id("facts", alert_rid))[0]
    assert (row.state, row.reason) == ("gave_up", "blocked")
    case.remote.text = PROPOSE
    case.remote.completed(alert_rid)
    case.clock.tick()
    assert texts(case) == [FACTS, HEADING + "\n\n" + teams_lines(PROPOSE) + "\n\n工作台：" + WORKBENCH]
    assert view_of(case, binding_id)["in_flight"] is None
