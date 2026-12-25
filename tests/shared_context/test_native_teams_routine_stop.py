"""The owner stops routines from Teams with 「停用排程」 or 「停用所有排程」 and the card's checkboxes (Neal 2026-12-24), or
with a code an older message names (2026-12-22): fixed commands the API answers itself, so no turn is sent. The API app, the relay route's identity checks, the routine store and clock are real; the Team data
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
from shared_context.native_teams_relay import REPLY_UTF16_BYTES, ROUTINES_PATH
from test_native_routine_clock import clock_api, due_minute, expected_rid, publish, routine_records
from test_native_teams_relay import RELAY, STRANGER, relay_case
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key, token
from test_native_turn_api import native_api
from test_native_routine_api import routine_api

CODE = approval_code("daily-summary")
WHAT = "每天 09:00（UTC）執行：Read the original work."
STOPPED = f"已停用「{WHAT}」。\n\n之後不會再執行。如果有一輪正在跑，它會跑完，結果請到工作台看。"
UNKNOWN = "這個代碼沒有對應的排程。傳「停用排程」可以看生效中的排程。"
UNSTOPPED = "這次沒有停用。傳「停用排程」可以看目前的排程，或到工作台處理。"
PICK = "目前有 {} 份生效中的排程，請在下面的卡片選擇要停用的。卡片沒出現時，請到工作台處理。"
NONE = "這位助理沒有生效中的排程。"
UNREAD = "現在讀不到這位助理的排程，請到工作台處理。"


@pytest.fixture
def chat(clock_api, signing_key, monkeypatch):
    """The owner's one-to-one chat with the Agent, whose daily routine is on."""
    c = relay_case(SimpleNamespace(case=clock_api), signing_key, monkeypatch)
    c.acks, c.case, c.signing_key = True, clock_api, signing_key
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


def listed(response):
    """The card a listing asks the relay to show."""
    assert response.status_code == 200, response.text
    return response.json().get("routines")


def press(c, *keys, activity="press-1", user="owner", **changes):
    """The ticked routines of a card, as the relay sends them."""
    body = {"activity_id": activity, "chat_id": "conv_teams_a", "routines": list(keys),
            **({} if user is None else {"user_oid": c.owner if user == "owner" else user}), **changes}
    signed = token(c.signing_key, {"oid": RELAY, "idtyp": "app"}, remove=("scp", "appid"))
    return c.case.client.post(ROUTINES_PATH, json=body, headers={"Authorization": "Bearer " + signed})


def stopped(*lines):
    return (f"已停用 {len(lines)} 份排程：\n\n" + "\n".join(f"- {line}" for line in lines)
            + "\n\n之後不會再執行。如果有一輪正在跑，它會跑完，結果請到工作台看。")


def changed(*lines):
    return (f"有 {len(lines)} 份沒有停用，因為列出之後改過：\n\n" + "\n".join(f"- {line}" for line in lines)
            + "\n\n傳「停用排程」可以看現在的內容，再決定要不要停用。")


def unstopped(*lines):
    return (f"有 {len(lines)} 份這次沒有停用：\n\n" + "\n".join(f"- {line}" for line in lines)
            + "\n\n傳「停用排程」可以再試一次，或到工作台處理。")


def test_the_bare_command_lists_the_active_routines_for_a_card_and_shows_no_code(chat):
    c = chat
    reminder = c.case.client.post(c.case.routine_prefix + "/definitions", headers=c.case.headers, json={
        "request_id": "reminder-v1", "routine_id": "a-reminder", "kind": "reminder", "enabled": True,
        "conversation_id": "native-cid", "related_request_id": "human-seed",
        "schedule": {"kind": "once", "scheduled_for": due_minute(c.case, 60).isoformat()}})
    assert reminder.status_code == 200, reminder.text
    publish(c.case, "10:00", "definition-hourly", routine_id="hourly", content="看信箱", schedule={
        "kind": "daily", "time_zone": "Asia/Taipei", "local_time": "10:00", "every_minutes": 60})
    publish(c.case, "11:00", "definition-off", routine_id="already-off", enabled=False)
    response = c.post(text=" 停用排程 ")
    assert said(response) == ("done", PICK.format(2))
    assert listed(response) == {"ticked": False, "items": [
        {"key": "daily-summary:definition-1", "title": WHAT},
        {"key": "hourly:definition-hourly", "title": "全天每 60 分鐘，從 10:00 起算（台北時間）執行：看信箱"}]}
    assert current(c)["enabled"] is True and c.turns() == c.before


def test_the_card_and_the_result_list_by_time_of_day_then_the_interval_ones(chat):
    """The IDs, the order of the store, say nothing to the owner. Only Asia/Taipei is worded 台北時間."""
    c = chat
    for name, zone, at, every in (("a", "Asia/Taipei", "18:00", None), ("b", "Asia/Tokyo", "07:30", None),
                                  ("c", "Asia/Taipei", "00:00", 720), ("d", "Asia/Taipei", "00:05", 15)):
        publish(c.case, at, "definition-" + name, routine_id=name, content=name, schedule={
            "kind": "daily", "time_zone": zone, "local_time": at, **({"every_minutes": every} if every else {})})
    lines = ["每天 07:30（Asia/Tokyo）執行：b", WHAT, "每天 18:00（台北時間）執行：a",
             "全天每 15 分鐘，從 00:05 起算（台北時間）執行：d", "全天每 720 分鐘，從 00:00 起算（台北時間）執行：c"]
    items = listed(c.post(text="停用排程"))["items"]
    assert [item["title"] for item in items] == lines
    assert said(press(c, *(item["key"] for item in items))) == ("done", stopped(*lines))


@pytest.mark.parametrize("text", ["停用所有排程", "停用全部排程"])
def test_stop_all_is_the_same_card_with_every_box_ticked_and_writes_nothing_itself(chat, text):
    c = chat
    publish(c.case, "10:00", "definition-other", routine_id="other")
    plain, every = c.post(text="停用排程"), c.post("act-2", text)
    assert said(every) == ("done", "目前有 2 份生效中的排程，都已在下面的卡片勾選，按「停用勾選的排程」才會停用。"
                                   "卡片沒出現時，請到工作台處理。")
    assert listed(every) == {**listed(plain), "ticked": True}
    assert current(c)["enabled"] is True and current(c, "other")["enabled"] is True and c.turns() == c.before


def test_with_nothing_active_neither_command_shows_a_card(chat):
    c = chat
    publish(c.case, "09:00", "definition-2", expected_version_id="definition-1", enabled=False)
    for number, text in enumerate(("停用排程", "停用所有排程")):
        response = c.post(f"act-{number}", text)
        assert said(response) == ("done", NONE) and listed(response) is None


def test_past_one_card_the_text_says_how_many_are_left_out(chat):
    c = chat
    for number in range(21):
        publish(c.case, "10:00", f"definition-a{number:02}", routine_id=f"a{number:02}")
    more = "\n\n還有 2 份沒有列在這張卡上。停用一些之後再傳一次「停用排程」，後面的會補上來；也可以到工作台處理。"
    plain, every = c.post(text="停用排程"), c.post("act-2", "停用所有排程")
    assert said(plain) == ("done", PICK.format(22) + more)
    assert said(every) == ("done", "目前有 22 份生效中的排程，下面的卡片先列出並勾選其中 20 份，按「停用勾選的排程」才會停用。"
                                   "卡片沒出現時，請到工作台處理。" + more)
    keys = ["daily-summary:definition-1", *(f"a{n:02}:definition-a{n:02}" for n in range(21))]
    assert [item["key"] for item in listed(every)["items"]] == keys[:20]
    press(c, *keys[:2])
    after = c.post("act-3", "停用排程")
    assert said(after) == ("done", PICK.format(20)) and [item["key"] for item in listed(after)["items"]] == keys[2:]


def test_routines_that_read_alike_are_told_apart_on_the_card_and_in_the_reply(chat):
    """Neither the schedule nor the first words tell these apart, and the owner picks by this line alone."""
    c = chat
    start = "檢查訂用帳戶 12345678-1234-1234-1234-123456789abc 裡面所有虛擬機器的健康狀態，再整理成一份表格，並且列出需要處理的項目，範圍是資源群組 "
    for name in ("rg-prod", "rg-test"):
        publish(c.case, "10:00", f"definition-{name}", routine_id=name, content=start + name)
    middle, approved = "甲" * 50 + "{}" + "乙" * 30, {}
    for name in ("one", "two"):
        publish(c.case, "11:00", f"definition-{name}", routine_id=name, content=middle.format(name))
        approved[name] = f"{c.case.c.h.time + timedelta(hours=8):%m-%d %H:%M:%S}"
        c.case.c.h.time += timedelta(seconds=1)
    titles = {item["key"].split(":")[0]: item["title"] for item in listed(c.post(text="停用排程"))["items"]}
    head = "每天 10:00（UTC）執行：" + start[:49] + "…"
    assert titles["rg-prod"] == head + (start + "rg-prod")[-30:] and titles["rg-test"] == head + (start + "rg-test")[-30:]
    assert approved["one"] != approved["two"]
    for name in ("one", "two"):
        assert titles[name] == f"每天 11:00（UTC）執行：{'甲' * 49}…{'乙' * 30}（台北時間 {approved[name]} 批准）"
    assert titles["daily-summary"] == WHAT, "a line no other routine has stays as it is"
    for number in range(2):  # the second time the routine is already off
        assert said(press(c, "two:definition-two", activity=f"press-{number}")) == (
            "done", stopped("每天 11:00（UTC）執行：" + middle.format("two")))


def test_a_title_is_cut_after_its_hidden_characters_are_written_out(chat):
    c = chat
    publish(c.case, "09:00", "definition-2", expected_version_id="definition-1", content="看\u202e" * 60)
    [item] = listed(c.post(text="停用排程"))["items"]
    shown = "看\\u202e" * 60
    assert item["title"] == "每天 09:00（UTC）執行：" + shown[:49] + "…" + shown[-30:]


def test_the_fullest_reply_fits_one_teams_message(chat):
    c = chat
    for number in range(20):
        publish(c.case, "10:00", f"definition-a{number:02}", routine_id=f"a{number:02}", content="😀" * 1000, schedule={
            "kind": "daily", "time_zone": "America/Argentina/Buenos_Aires", "local_time": "10:00", "every_minutes": 720})
    state, text = said(press(c, *(f"a{number:02}:definition-a{number:02}" for number in range(20))))
    assert state == "done" and text.count("\n- ") == 20
    assert len(text.encode("utf-16-le")) <= REPLY_UTF16_BYTES


def test_a_press_disables_only_the_ticked_routines_once(chat):
    c = chat
    publish(c.case, "10:00", "definition-other", routine_id="other", content="看信箱")
    publish(c.case, "11:00", "definition-kept", routine_id="kept")
    keys = [item["key"] for item in listed(c.post(text="停用排程"))["items"] if not item["key"].startswith("kept")]
    first = press(c, *keys)
    assert said(first) == ("done", stopped(WHAT, "每天 10:00（UTC）執行：看信箱")) and first.json()["card"] == "stopped"
    off = current(c), current(c, "other")
    assert [(item["enabled"], item["expected_version_id"]) for item in off] == [
        (False, "definition-1"), (False, "definition-other")]
    assert current(c, "kept")["enabled"] is True
    again, another = press(c, *keys), press(c, *keys, activity="press-2")
    assert again.json() == first.json() == another.json(), "the relay polls the same press; the owner presses twice"
    assert (current(c), current(c, "other")) == off and c.turns() == c.before


def test_a_routine_added_after_the_card_stays_on_and_one_changed_since_is_named(chat):
    """停用所有排程 stops what the card listed, not whatever is active when the owner presses."""
    c = chat
    publish(c.case, "10:00", "definition-other", routine_id="other", content="看信箱")
    keys = [item["key"] for item in listed(c.post(text="停用所有排程"))["items"]]
    publish(c.case, "11:00", "definition-late", routine_id="late")
    publish(c.case, "12:00", "definition-other-2", routine_id="other", content="看新信箱",
            expected_version_id="definition-other")
    response = press(c, *keys)
    assert said(response) == ("failed", changed("每天 12:00（UTC）執行：看新信箱") + "\n\n" + stopped(WHAT))
    assert response.json()["card"] == "unstopped"
    assert current(c)["enabled"] is False
    assert (current(c, "other")["request_id"], current(c, "other")["enabled"]) == ("definition-other-2", True)
    assert current(c, "late")["enabled"] is True


def test_an_old_press_never_stops_a_routine_enabled_again_since(chat):
    c = chat
    [item] = listed(c.post(text="停用排程"))["items"]
    assert said(press(c, item["key"]))[0] == "done"
    publish(c.case, "09:00", "definition-3", expected_version_id=current(c)["request_id"])
    response = press(c, item["key"], activity="press-2")
    assert said(response) == ("failed", changed(WHAT)) and response.json()["card"] == "unstopped"
    assert current(c)["enabled"] is True


def test_a_routine_changed_while_a_press_is_written_stays_on(chat, monkeypatch):
    c = chat
    racing(monkeypatch, lambda: publish(c.case, "10:00", "definition-2", expected_version_id="definition-1"))
    assert said(press(c, "daily-summary:definition-1")) == ("failed", changed(WHAT))
    assert (current(c)["request_id"], current(c)["enabled"]) == ("definition-2", True)


def test_a_stop_refused_for_another_reason_never_says_changed(chat, monkeypatch):
    c = chat

    def refused(self, principal, agent_id, command):
        raise Problem(409, "NATIVE_SESSION_CHANGED", "synthetic refusal")

    with monkeypatch.context() as patched:
        patched.setattr(NativeRoutineService, "publish", refused)
        response = press(c, "daily-summary:definition-1")
    assert said(response) == ("failed", unstopped(WHAT)) and response.json()["card"] == "unstopped"
    assert current(c) == c.first
    assert said(press(c, "daily-summary:definition-1", activity="press-2")) == ("done", stopped(WHAT))


def test_a_lost_write_result_is_settled_by_the_presss_next_poll(chat, monkeypatch):
    c = chat
    publish(c.case, "10:00", "definition-other", routine_id="other", content="看信箱")
    original, calls = NativeRoutineService.publish, []

    def lost(self, principal, agent_id, command):
        view = original(self, principal, agent_id, command)
        calls.append(command.routine_id)
        if len(calls) == 2:
            raise Problem(503, "BEHAVIOR_COMMIT_UNKNOWN", "synthetic lost reply")
        return view

    monkeypatch.setattr(NativeRoutineService, "publish", lost)
    keys = ("daily-summary:definition-1", "other:definition-other")
    assert press(c, *keys).status_code == 503
    assert said(press(c, *keys)) == ("done", stopped(WHAT, "每天 10:00（UTC）執行：看信箱"))
    assert calls == ["daily-summary", "other"], "neither is written twice"


def test_only_the_owner_can_press_the_card(chat):
    c = chat
    for user in (STRANGER, None):
        assert said(press(c, "daily-summary:definition-1", user=user)) == ("refused", "這個助理只回應它的主人。")
    assert current(c) == c.first
    assert said(press(c, "daily-summary:definition-1"))[0] == "done"


def test_a_press_that_names_no_routine_of_the_agent_stops_nothing(chat):
    c = chat
    reminder = c.case.client.post(c.case.routine_prefix + "/definitions", headers=c.case.headers, json={
        "request_id": "reminder-v1", "routine_id": "a-reminder", "kind": "reminder", "enabled": True,
        "conversation_id": "native-cid", "related_request_id": "human-seed",
        "schedule": {"kind": "once", "scheduled_for": due_minute(c.case, 60).isoformat()}})
    assert reminder.status_code == 200, reminder.text
    for key in ("nobody:definition-1", "a-reminder:reminder-v1"):
        response = press(c, key)
        assert said(response) == ("failed", UNREAD) and "card" not in response.json()
    assert current(c, "a-reminder")["enabled"] is True
    publish(c.case, "12:00", "definition-other-2", routine_id="other", content="看信箱")
    mixed = press(c, "daily-summary:definition-1", "nobody:definition-1", "other:definition-other")
    assert said(mixed) == ("failed", "\n\n".join([
        changed("每天 12:00（UTC）執行：看信箱"), unstopped("（讀不到這份排程）"), stopped(WHAT)])), "what is still on comes first"


@pytest.mark.parametrize("change", [
    {"routines": []}, {"routines": ["daily-summary"]}, {"routines": ["daily-summary:definition-1,x:y"]},
    {"routines": [f"r{n}:v" for n in range(21)]}, {"enabled": True}])
def test_a_malformed_press_is_refused(chat, change):
    c = chat
    assert press(c, "daily-summary:definition-1", **change).status_code == 422
    assert current(c) == c.first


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
    for text in ("停用排程", "停用所有排程", f"停用排程 {CODE}"):
        for user in (STRANGER, None):
            assert said(c.post(text=text, user=user)) == ("refused", "這個助理只回應它的主人。")
    assert current(c) == c.first


@pytest.mark.parametrize("text", [f"停用排程 {CODE}", "停用所有排程"])
def test_in_a_group_chat_the_words_are_an_ordinary_message(chat, monkeypatch, text):
    c = chat
    c.acks = False
    sent = []
    monkeypatch.setattr("shared_context.native_teams_relay.TeamsRelay._submit",
                        lambda self, gateway, owner, rid, conversation_id, text, time_zone: sent.append(text) or (None, False))
    assert said(c.post(text=text))[0] == "running"
    assert sent == [text] and current(c) == c.first


@pytest.mark.parametrize("text", ["幫我停用排程", "停用所有排程 592393", "停用所有的排程", "停用排程 12345", f"停用排程{CODE}", f"停用排程 {CODE} 謝謝", "停用排程\n今天的待辦"])
def test_anything_but_the_whole_command_goes_to_the_assistant(chat, monkeypatch, text):
    c, sent = chat, []
    monkeypatch.setattr("shared_context.native_teams_relay.TeamsRelay._submit",
                        lambda self, gateway, owner, rid, conversation_id, text, time_zone: sent.append(text) or (None, False))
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
    assert listed(c.post(text="停用排程"))["items"][0]["title"].endswith("執行：看\\u202e信箱")


def test_an_unknown_write_result_is_left_to_the_relays_next_poll(chat, monkeypatch):
    c = chat

    def lost():
        raise Problem(503, "BEHAVIOR_COMMIT_UNKNOWN", "synthetic lost reply")

    racing(monkeypatch, lost)
    assert c.post(text=f"停用排程 {CODE}").status_code == 503
    assert said(c.post(text=f"停用排程 {CODE}")) == ("done", STOPPED)
