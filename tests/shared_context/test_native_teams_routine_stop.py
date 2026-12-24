"""The owner stops a routine from Teams with 「停用排程 <代碼>」 (Neal 2026-12-22): a fixed command the API answers itself,
so no turn is sent. The API app, the relay route's identity checks, the routine store and clock are real; the Team data
Table and Hosted are offline doubles."""

from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from shared_context.behavior_store import BehaviorStore
from shared_context.errors import Problem
from shared_context.native_hitl_attention import approval_code
from shared_context.native_routine_wire import NativeRoutineDefinition, routine_disable_change
from shared_context.native_routines import NativeRoutineService
from test_native_routine_clock import clock_api, due_minute, expected_rid, publish, routine_records
from test_native_teams_relay import STRANGER, relay_case
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_turn_api import native_api
from test_native_routine_api import routine_api

CODE = approval_code("daily-summary")
WHAT = "每天 09:00（UTC）執行：Read the original work."
STOPPED = f"已停用「{WHAT}」。\n\n之後不會再執行。如果有一輪正在跑，它會跑完，結果請到工作台看。"
UNKNOWN = "這個代碼沒有對應的排程。回覆「停用排程」可以看生效中的排程和代碼。"
UNSTOPPED = "這次沒有停用。回覆「停用排程」可以看目前的排程，或到工作台處理。"
NONE = "這位助理沒有生效中的排程。"
UNREAD = "現在讀不到這位助理的排程，請到工作台處理。"


@pytest.fixture
def chat(clock_api, signing_key, monkeypatch):
    """The owner's one-to-one chat with the Agent, whose daily routine is on."""
    c = relay_case(SimpleNamespace(case=clock_api), signing_key, monkeypatch)
    c.acks, c.case = True, clock_api
    c.first = publish(clock_api, "09:00")["definition"]
    # Any Hosted submit besides the seed's would be a turn started by the command.
    c.turns = lambda: sorted(clock_api.remote.records)
    c.before = c.turns()
    return c


def said(response):
    assert response.status_code == 200, response.text
    return response.json()["state"], response.json()["text"]


def current(c, routine_id="daily-summary"):
    read = c.case.client.get(f"{c.case.routine_prefix}/definitions/{routine_id}", headers=c.case.headers)
    assert read.status_code == 200, read.text
    return read.json()["definition"]


def test_the_bare_command_lists_the_active_routines_with_their_codes(chat):
    c = chat
    reminder = c.case.client.post(c.case.routine_prefix + "/definitions", headers=c.case.headers, json={
        "request_id": "reminder-v1", "routine_id": "a-reminder", "kind": "reminder", "enabled": True,
        "conversation_id": "native-cid", "related_request_id": "human-seed",
        "schedule": {"kind": "once", "scheduled_for": due_minute(c.case, 60).isoformat()}})
    assert reminder.status_code == 200, reminder.text
    publish(c.case, "10:00", "definition-hourly", routine_id="hourly", content="看信箱", schedule={
        "kind": "daily", "time_zone": "Asia/Taipei", "local_time": "10:00", "every_minutes": 60})
    publish(c.case, "11:00", "definition-off", routine_id="already-off", enabled=False)
    assert said(c.post(text=" 停用排程 ")) == ("done", "\n\n".join((
        "生效中的排程（停用請回覆「停用排程 代碼」）：", f"{CODE}：{WHAT}",
        f"{approval_code('hourly')}：全天每 60 分鐘，從 10:00 起算（Asia/Taipei）執行：看信箱")))
    assert current(c)["enabled"] is True and c.turns() == c.before


def test_the_command_disables_the_routine_once_and_the_next_slot_does_not_run(chat):
    c, case = chat, chat.case
    due = due_minute(case)
    first = publish(case, due.strftime("%H:%M"), "definition-2", expected_version_id="definition-1")["definition"]
    stopped = STOPPED.replace("09:00", due.strftime("%H:%M"))
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", stopped)
    off = current(c)
    assert (off["enabled"], off["expected_version_id"], off["content"]) == (False, "definition-2", first["content"])
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", stopped), "the relay polls the same message"
    assert said(c.post("act-2", f"停用排程\u00a0{CODE}")) == ("done", stopped), "pasted from Teams"
    assert current(c) == off
    assert said(c.post("act-3", "停用排程")) == ("done", NONE)
    case.c.h.time = due + timedelta(seconds=2)
    assert case.clock.tick()["triggered"] == 0
    assert routine_records(case) == {} and c.turns() == c.before


def test_an_open_run_is_left_alone_and_the_next_slot_does_not_run(chat):
    c, case = chat, chat.case
    due = due_minute(case)
    publish(case, due.strftime("%H:%M"), "definition-2", expected_version_id="definition-1")
    case.c.h.time = due + timedelta(seconds=2)
    assert case.clock.tick()["triggered"] == 1
    running = routine_records(case)
    assert said(c.post(text=f"停用排程 {CODE}"))[0] == "done"
    case.c.h.time = due + timedelta(days=1, seconds=2)
    case.clock.tick()
    assert routine_records(case) == running and list(running) == [expected_rid(case, due)]


def test_only_the_owner_can_stop_or_list_routines(chat):
    c = chat
    for text in ("停用排程", f"停用排程 {CODE}"):
        for user in (STRANGER, None):
            assert said(c.post(text=text, user=user)) == ("refused", "這個助理只回應它的主人。")
    assert current(c) == c.first


def test_in_a_group_chat_the_words_are_an_ordinary_message(chat, monkeypatch):
    c = chat
    c.acks = False
    sent = []
    monkeypatch.setattr("shared_context.native_teams_relay.TeamsRelay._submit",
                        lambda self, gateway, owner, rid, conversation_id, text: sent.append(text) or (None, False))
    assert said(c.post(text=f"停用排程 {CODE}"))[0] == "running"
    assert sent == [f"停用排程 {CODE}"] and current(c) == c.first


@pytest.mark.parametrize("text", ["幫我停用排程", "停用排程 12345", f"停用排程{CODE}", f"停用排程 {CODE} 謝謝", "停用排程\n今天的待辦"])
def test_anything_but_the_whole_command_goes_to_the_assistant(chat, monkeypatch, text):
    c, sent = chat, []
    monkeypatch.setattr("shared_context.native_teams_relay.TeamsRelay._submit",
                        lambda self, gateway, owner, rid, conversation_id, text: sent.append(text) or (None, False))
    assert said(c.post(text=text))[0] == "running"
    assert sent == [text] and current(c) == c.first


def test_a_code_of_no_routine_and_one_two_routines_share_write_nothing(chat, monkeypatch):
    c = chat
    assert said(c.post(text="停用排程 %06d" % ((int(CODE) + 1) % 1_000_000))) == ("failed", UNKNOWN)
    publish(c.case, "10:00", "definition-other", routine_id="other")
    monkeypatch.setattr("shared_context.native_teams_relay.approval_code", lambda routine_id: CODE)
    assert said(c.post("act-2", f"停用排程 {CODE}")) == ("failed", "代碼重複，請到工作台處理。")
    assert current(c) == c.first and current(c, "other")["enabled"] is True


def test_every_page_of_routines_is_searched(chat):
    c = chat
    for number in range(20):
        publish(c.case, "10:00", f"definition-a{number:02}", routine_id=f"a{number:02}")
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", STOPPED)
    assert current(c)["enabled"] is False


def racing(monkeypatch, first):
    """``first`` runs after Teams read the routine and before its write."""
    original = NativeRoutineService.publish

    def publish_after(self, principal, agent_id, command):
        monkeypatch.setattr(NativeRoutineService, "publish", original)
        first()
        return original(self, principal, agent_id, command)

    monkeypatch.setattr(NativeRoutineService, "publish", publish_after)


def test_the_workbench_and_teams_disabling_together_write_one_version(chat, monkeypatch):
    c, saved = chat, []

    def workbench():
        change = routine_disable_change(NativeRoutineDefinition.model_validate_json(json.dumps(c.first)))
        saved.append(c.case.client.post(c.case.routine_prefix + "/definitions", json=change.model_dump(mode="json"),
                                        headers=c.case.headers))

    racing(monkeypatch, workbench)
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", STOPPED)
    assert saved[0].status_code == 200 and current(c) == saved[0].json()["definition"]


def test_a_routine_changed_meanwhile_is_not_stopped_and_teams_says_so(chat, monkeypatch, caplog):
    c = chat
    racing(monkeypatch, lambda: publish(c.case, "10:00", "definition-2", expected_version_id="definition-1"))
    assert said(c.post(text=f"停用排程 {CODE}")) == ("failed", UNSTOPPED)
    assert (current(c)["request_id"], current(c)["enabled"]) == ("definition-2", True)
    assert "FA_TEAMS_RELAY_ROUTINE_UNSTOPPED code=NATIVE_ROUTINE_CHANGED" in caplog.text


def committing(monkeypatch, first, times=1):
    """``first`` runs inside Teams' own transaction, after it read the guard row and before it commits."""
    original, left = BehaviorStore._submit, [times]

    def submit_after(self, operations, request):
        if left[0]:
            keep, left[0] = left[0] - 1, 0
            try:
                first()
            finally:
                left[0] = keep
        return original(self, operations, request)

    monkeypatch.setattr(BehaviorStore, "_submit", submit_after)


def test_the_workbench_disabling_it_inside_teams_transaction_is_reported_as_disabled(chat, monkeypatch):
    c, saved = chat, []

    def workbench():
        change = routine_disable_change(NativeRoutineDefinition.model_validate_json(json.dumps(c.first)))
        saved.append(c.case.client.post(c.case.routine_prefix + "/definitions", json=change.model_dump(mode="json"),
                                        headers=c.case.headers))

    committing(monkeypatch, workbench)
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", STOPPED)
    assert saved[0].status_code == 200 and current(c) == saved[0].json()["definition"]


def test_an_unrelated_write_inside_teams_transaction_does_not_stop_the_disable(chat, monkeypatch):
    c = chat
    committing(monkeypatch, lambda: publish(c.case, "10:00", "definition-other", routine_id="other"))
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", STOPPED)
    assert current(c)["enabled"] is False and current(c, "other")["enabled"] is True


def test_conflicts_that_never_end_claim_no_outcome(chat, monkeypatch):
    c, tries = chat, []

    def busy():
        tries.append(1)
        raise Problem(412, "BEHAVIOR_CONFLICT", "synthetic concurrent write")

    committing(monkeypatch, busy, times=100)
    assert c.post(text=f"停用排程 {CODE}").status_code == 503
    assert len(tries) == 4 and current(c) == c.first


def test_a_new_version_saved_already_off_is_reported_as_disabled(chat, monkeypatch):
    c = chat
    racing(monkeypatch, lambda: publish(c.case, "09:00", "definition-2", expected_version_id="definition-1",
                                        enabled=False))
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", STOPPED)
    assert current(c)["request_id"] == "definition-2"


@pytest.mark.parametrize("why", ["disabled here", "unreadable"])
@pytest.mark.parametrize("text", ["停用排程", f"停用排程 {CODE}"])
def test_when_the_routines_cannot_be_read_teams_never_says_to_send_the_command_again(chat, monkeypatch, why, text):
    c = chat
    if why == "disabled here":
        monkeypatch.setenv("FA_NATIVE_ROUTINES_ENABLED", "0")
    else:
        def broken(*_):
            raise Problem(409, "NATIVE_ROUTINE_INVALID", "synthetic")

        monkeypatch.setattr(NativeRoutineService, "list", broken)
    assert said(c.post(text=text)) == ("failed", UNREAD)


def test_an_instruction_with_hidden_characters_is_shown_with_them_written_out(chat):
    c = chat
    publish(c.case, "09:00", "definition-2", expected_version_id="definition-1", content="看\u202e信箱")
    assert said(c.post(text="停用排程"))[1].endswith("執行：看\\u202e信箱")


def test_an_unknown_write_result_is_left_to_the_relays_next_poll(chat, monkeypatch):
    c = chat

    def lost():
        raise Problem(503, "BEHAVIOR_COMMIT_UNKNOWN", "synthetic lost reply")

    racing(monkeypatch, lost)
    assert c.post(text=f"停用排程 {CODE}").status_code == 503
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", STOPPED)
