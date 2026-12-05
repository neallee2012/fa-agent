"""ADR-0020 補充: an alert result's 「建議下一步」 items as a button card (``FA_ALERT_SUGGESTION_CARD=1``).

The parser is pure. The card send runs the real alert clock, ``NativeAlertService`` and ``ResultNotice`` CAS; a press runs
the real relay route against the Responses double, as the other Teams relay tests do. No Azure, Teams or model."""

import json
from datetime import datetime, timezone

import pytest

from shared_context.behavior_native_turn_wire import NativeReceipt, NativeSubmit
from shared_context.behavior_team_registry import resolve_agent_scope
from shared_context.native_result_notice import (
    ALERT_RESULT_NOTICE_ENV, SUGGESTION_CARD_ENV, SUGGESTION_CHARS, ResultNotices, result_key, suggestions,
)
from shared_context.native_responses_wire import NATIVE_STATE_PROFILE
from shared_context.native_teams_relay import (
    AGENTS_ENV, CHAT_PARTITION, ENABLED_ENV, SUGGESTIONS_PATH, install_teams_relay_routes,
)
from test_m3_auth import token
from test_native_alert_result_notice import HEADING, fired, in_flight, notified
from test_native_result_notice import INVOCATIONS, REFERENCE, WORKBENCH
from test_native_teams_relay import RELAY, STRANGER, complete, relay_case, rid, submits

from test_native_alert_ingress import alert_api  # noqa: F401
from test_native_routine_api import routine_api  # noqa: F401
from test_native_responses_api import responses_api  # noqa: F401
from test_native_turn_api import native_api  # noqa: F401
from test_conversation_transfer_startup import synthetic_standing_v1  # noqa: F401
from instruction_flow_helpers import instruction_models  # noqa: F401
from test_m3_auth import jwk_client, signing_key  # noqa: F401

READ_ONLY, APPROVE = "【可直接做・唯讀】", "【需主人批准】"
CLOSING = "CPU 升高來自批次工作。\n\n建議下一步\n" + READ_ONLY + "看排程紀錄，確認批次時間\n" + APPROVE + "重啟 vm-a，恢復服務"
ITEMS = [{"tag": "可直接做・唯讀", "text": "看排程紀錄，確認批次時間"}, {"tag": "需主人批准", "text": "重啟 vm-a，恢復服務"}]
RUNNING = "這一輪還在跑，完成後結果在工作台。"
USED = "這張卡已經用過（每張只能選一次）；要再交代，請到工作台的這段告警對話。"
GONE = "找不到這張卡對應的告警結果，請到工作台處理。"
BUSY_USED = "Agent 正在忙，這次沒有處理；這張卡已經用過，要再交代，請到工作台的這段告警對話。"
SENT_AT = datetime(2026, 12, 5, tzinfo=timezone.utc)


def pairs(reply):
    return [(item.tag, item.text) for item in suggestions(reply)]


# The closing section.


@pytest.mark.parametrize("reply,expected", [
    (CLOSING, [("可直接做・唯讀", "看排程紀錄，確認批次時間"), ("需主人批准", "重啟 vm-a，恢復服務")]),
    ("x\n## 建議下一步：\n1. **【需主人批准】** 重啟 vm-a\n- 【可直接做·唯讀】看 log\n\n",
     [("需主人批准", "重啟 vm-a"), ("可直接做・唯讀", "看 log")]),
    ("x\n**建議下一步**：【需主人批准】重啟 vm-a", [("需主人批准", "重啟 vm-a")]),
    ("x\n建議下一步\n- **【需主人批准】重啟 vm-a**\n- **【可直接做・唯讀】看 log** ", [("需主人批准", "重啟 vm-a"), ("可直接做・唯讀", "看 log")]),
    ("早先的建議下一步\n" + APPROVE + "舊的\n\n三、建議下一步\n" + READ_ONLY + "新的", [("可直接做・唯讀", "新的")]),
])
def test_tagged_items_under_the_last_heading_become_suggestions(reply, expected):
    assert pairs(reply) == expected


@pytest.mark.parametrize("reply", [
    "CPU 升高來自批次工作。",
    "x\n建議下一步：目前不需要動作",
    "x\n建議下一步\n目前不需要動作",
    "x\n建議下一步",
    "x\n建議下一步\n【建議】看 log",
    "x\n建議下一步\n" + APPROVE + "重啟 vm-a\n以上。",
    "x\n建議下一步（兩項）\n" + APPROVE + "重啟 vm-a",
    "x\n建議下一步\n" + "\n".join(APPROVE + f"第 {n} 項" for n in range(1, 5)),
    "x\n建議下一步\n" + APPROVE + "長" * (SUGGESTION_CHARS + 1),
    "x\n建議下一步\n" + APPROVE,
    "x\n建議下一步\n1. " + APPROVE + "   ",
    "x\n建議下一步\n1. " + APPROVE + "　**",
    "我建議下一步先看 log\n" + APPROVE + "重啟 vm-a",
])
def test_anything_but_one_to_three_tagged_items_is_no_card(reply):
    assert suggestions(reply) == ()


def test_an_item_at_the_bound_is_kept_whole():
    assert pairs("建議下一步\n" + APPROVE + "長" * SUGGESTION_CHARS) == [("需主人批准", "長" * SUGGESTION_CHARS)]


# The flag.


def test_the_flag_needs_the_alert_result_notice_and_only_takes_0_or_1(responses_api):
    app, composition = responses_api.case.client.app, responses_api.case.composition
    with pytest.raises(ValueError, match=SUGGESTION_CARD_ENV + "=1 requires " + ALERT_RESULT_NOTICE_ENV + "=1"):
        install_teams_relay_routes(app, composition, environ={SUGGESTION_CARD_ENV: "1"}, records={})
    with pytest.raises(ValueError, match=SUGGESTION_CARD_ENV):
        install_teams_relay_routes(app, composition, environ={SUGGESTION_CARD_ENV: "yes"}, records={})


# The card after the result.


@pytest.fixture
def carded(alert_api):
    return notified(alert_api, **{SUGGESTION_CARD_ENV: "1"})


def test_the_result_goes_out_as_before_and_its_suggestions_follow_as_one_card(carded):
    _, alert_rid = fired(carded, CLOSING)
    carded.clock.tick()
    text, card = carded.calls
    assert text == (INVOCATIONS + "?api-version=v1", {
        "kind": "result", "reference": REFERENCE, "text": HEADING + "\n" + CLOSING + "\n\n工作台：" + WORKBENCH})
    assert card == (INVOCATIONS + "?api-version=v1", {
        "kind": "suggestions", "reference": REFERENCE, "notice": result_key(alert_rid), "suggestions": ITEMS})
    assert carded.notices.load(alert_rid)[0].state == "sent"


@pytest.mark.parametrize("flag", [None, "0"])
def test_with_the_flag_off_the_relay_gets_exactly_the_result_it_got_before(alert_api, flag):
    case = notified(alert_api, **{SUGGESTION_CARD_ENV: flag})
    fired(case, CLOSING)
    case.clock.tick()
    assert [body for _, body in case.calls] == [
        {"kind": "result", "reference": REFERENCE, "text": HEADING + "\n" + CLOSING + "\n\n工作台：" + WORKBENCH}]


def test_a_reply_without_suggestions_sends_the_result_alone(carded):
    fired(carded, "CPU 升高來自批次工作。\n\n建議下一步：目前不需要動作")
    carded.clock.tick()
    assert [body["kind"] for _, body in carded.calls] == ["result"]


def test_a_result_the_relay_did_not_take_sends_no_card(carded):
    from httpx import Response

    carded.answers.append(lambda: Response(200, json={"state": "blocked"}))
    fired(carded, CLOSING)
    carded.clock.tick()
    assert [body["kind"] for _, body in carded.calls] == ["result"]


def test_a_relay_that_refuses_the_card_leaves_the_result_sent(carded):
    from httpx import Response

    carded.answers += [lambda: Response(200, json={"state": "sent"}), lambda: Response(422, json={"error": "body"})]
    binding_id, alert_rid = fired(carded, CLOSING)
    carded.clock.tick()
    assert [body["kind"] for _, body in carded.calls] == ["result", "suggestions"]
    assert carded.notices.load(alert_rid)[0].state == "sent" and in_flight(carded, binding_id) is None


# A press.


def environ(env, flag="1", **extra):
    return {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: env.case.remote.target.agent_id}),
            ALERT_RESULT_NOTICE_ENV: "1", **({} if flag is None else {SUGGESTION_CARD_ENV: flag}), **extra}


def alerted(env, signing_key, monkeypatch, flag="1", **extra):
    """A relay case whose chat turn act-1 stands in for an ended alert turn this relay sent a result for."""
    c = relay_case(env, signing_key, monkeypatch, environ=environ(env, flag, **extra))
    assert c.post("act-1", "告警").json()["state"] == "running"
    complete(c.env, rid("act-1"), CLOSING)
    composition, agent_id = c.env.case.composition, c.env.case.remote.target.agent_id
    scope = resolve_agent_scope(composition.runtime.store, composition.config, agent_id)
    partition = CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id)
    c.notices = ResultNotices(c.records, partition)
    c.notices.claim(rid("act-1"), SENT_AT, (agent_id, RELAY))
    c.notices.settle(rid("act-1"), 1, SENT_AT, shape="full")
    c.alert = c.env.case.remote.records[rid("act-1")]

    def press(activity="press-1", pick="2", text=APPROVE + "重啟 vm-a，恢復服務", *, chat="conv_teams_a", user=c.owner,
              oid=RELAY, notice=result_key(rid("act-1")), **extra):
        body = {"activity_id": activity, "chat_id": chat, "notice": notice, "pick": pick, "text": text, **extra,
                **({} if user is None else {"user_oid": user})}
        signed = token(signing_key, {"oid": oid, "idtyp": "app"}, remove=("scp", "appid"))
        return c.env.case.client.post(SUGGESTIONS_PATH, json=body, headers={"Authorization": "Bearer " + signed})

    c.press = press
    return c


@pytest.fixture
def alert_chat(responses_api, signing_key, monkeypatch):
    return alerted(responses_api, signing_key, monkeypatch)


def pick_rid(notice=None):
    import hashlib

    notice = notice or result_key(rid("act-1"))
    return "tr-" + hashlib.sha256(f"{RELAY}|{notice}".encode()).hexdigest()[:40]


def use_rows(c):
    return [key for _, key in c.records.data if key.startswith("hs-")]


def test_a_press_is_the_owners_next_turn_in_the_alerts_conversation(alert_chat):
    c = alert_chat
    assert c.press().json() == {"state": "running", "text": RUNNING, "card": "sent"}
    turn = c.env.case.remote.records[pick_rid()]
    assert turn.command.content == "我選擇建議：" + APPROVE + "重啟 vm-a，恢復服務"
    assert turn.command.conversation_id == c.alert.conversation_id and turn.source is None and turn.routine is None
    complete(c.env, pick_rid(), "已重啟。")
    assert c.press().json() == {"state": "done", "text": "已重啟。", "card": "sent"}
    assert len(submits(c.env)) == 2


def test_other_is_the_owners_own_words(alert_chat):
    assert alert_chat.press(pick="other", text="先別重啟，查一下記憶體。").json()["card"] == "sent"
    assert alert_chat.env.case.remote.records[pick_rid()].command.content == \
        "我不採用上面的建議，我的指示：先別重啟，查一下記憶體。"


def test_the_alerts_conversation_wins_over_the_chats_current_one(alert_chat):
    c = alert_chat
    assert c.reset().status_code == 200
    assert c.post("act-2", "新對話").json()["state"] == "running"
    current = c.env.case.remote.records[rid("act-2")].conversation_id
    complete(c.env, rid("act-2"), "好。")
    assert c.press().json()["card"] == "sent"
    assert current != c.alert.conversation_id
    assert c.env.case.remote.records[pick_rid()].command.conversation_id == c.alert.conversation_id


def test_the_body_cannot_name_a_conversation(alert_chat):
    assert alert_chat.press(conversation_id="conv-elsewhere").status_code == 422
    assert pick_rid() not in alert_chat.env.case.remote.records and use_rows(alert_chat) == []


@pytest.mark.parametrize("user", [STRANGER, None])
def test_anyone_but_the_owner_is_refused_and_nothing_is_sent(alert_chat, user):
    assert alert_chat.press(user=user).json() == {"state": "refused", "text": "這個助理只回應它的主人。"}
    assert pick_rid() not in alert_chat.env.case.remote.records and use_rows(alert_chat) == []
    assert alert_chat.press().json()["card"] == "sent"


def test_a_second_press_of_a_used_card_sends_nothing(alert_chat):
    c = alert_chat
    assert c.press().json()["card"] == "sent"
    for activity, pick, text in [("press-2", "1", READ_ONLY + "看排程紀錄，確認批次時間"), ("press-3", "2", APPROVE + "重啟 vm-a，恢復服務"),
                                 ("press-4", "other", "算了")]:
        assert c.press(activity, pick, text).json() == {"state": "failed", "text": USED, "card": "used"}
    assert len(submits(c.env)) == 2 and len(use_rows(c)) == 1
    assert c.press().json()["card"] == "sent"


def test_the_press_that_claimed_the_card_still_gets_its_turn_after_a_crash_before_sending(alert_chat, monkeypatch):
    c = alert_chat
    from shared_context.native_teams_relay import TeamsRelay

    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(TeamsRelay, "_submit", staticmethod(lambda *args: (_ for _ in ()).throw(RuntimeError("down"))))
        c.press()
    assert len(use_rows(c)) == 1 and pick_rid() not in c.env.case.remote.records
    assert c.press("press-2").json()["card"] == "used"
    assert c.press().json()["card"] == "sent"
    assert c.env.case.remote.records[pick_rid()].command.conversation_id == c.alert.conversation_id


@pytest.mark.parametrize("first", [None, ("agent-other", RELAY), ("agent", "0e0e0e0e-0000-4000-8000-000000000009")])
def test_a_notice_this_relay_never_sent_for_this_agent_is_gone(alert_chat, first):
    c = alert_chat
    if first is not None:
        agent_id = c.env.case.remote.target.agent_id if first[0] == "agent" else first[0]
        c.notices.claim("alert-elsewhere", SENT_AT, (agent_id, first[1]))
        c.notices.settle("alert-elsewhere", 1, SENT_AT, shape="full")
    assert c.press(notice=result_key("alert-elsewhere")).json() == {"state": "failed", "text": GONE}
    assert use_rows(c) == [] and len(submits(c.env)) == 1


def test_a_result_still_being_sent_has_no_card_to_press(alert_chat):
    c = alert_chat
    c.notices.claim("alert-sending", SENT_AT, (c.env.case.remote.target.agent_id, RELAY))
    assert c.press(notice=result_key("alert-sending")).json() == {"state": "failed", "text": GONE}
    assert use_rows(c) == [] and len(submits(c.env)) == 1


def test_words_hosted_would_refuse_leave_the_card_unused(alert_chat):
    c = alert_chat
    assert c.press(pick="other", text="\x01" * 2000).status_code == 422
    assert use_rows(c) == [] and pick_rid() not in c.env.case.remote.records
    assert c.press("press-2").json()["card"] == "sent"


def test_an_alert_conversation_off_the_responses_lane_is_gone_and_the_card_stays_unused(alert_chat):
    c = alert_chat
    receipts = c.env.case.remote.records
    submit = NativeSubmit(command=c.alert.command, capture=c.alert.capture, state_profile=NATIVE_STATE_PROFILE)
    receipts[rid("act-1")] = NativeReceipt.model_validate({
        **c.alert.model_dump(), "state_profile": NATIVE_STATE_PROFILE, "response_id": None,
        "submit_digest": submit.sha256})
    assert c.press().json() == {"state": "failed", "text": GONE}
    assert use_rows(c) == [] and pick_rid() not in receipts and len(submits(c.env)) == 1
    receipts[rid("act-1")] = c.alert
    assert c.press().json()["card"] == "sent"


def test_a_pick_hosted_refuses_as_busy_says_so_and_the_card_is_used(alert_chat, monkeypatch):
    c = alert_chat
    monkeypatch.setattr("shared_context.native_teams_relay.TeamsRelay._held", lambda *args: None)
    c.env.state["holder"] = rid("act-1")
    busy = {"state": "busy", "text": BUSY_USED, "card": "used"}
    assert c.press().json() == busy
    assert c.press().json() == busy
    assert c.press("press-2").json() == {"state": "failed", "text": USED, "card": "used"}
    assert len(use_rows(c)) == 1


def test_a_press_while_the_selected_version_has_no_session_waits_and_leaves_the_card_unused(alert_chat, monkeypatch):
    c = alert_chat
    from shared_context.native_teams_relay import Problem, TeamsRelay

    def moved(*args):
        raise Problem(409, "NATIVE_SESSION_CHANGED", "synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(TeamsRelay, "_read", staticmethod(moved))
        assert c.press().json() == {"state": "running", "text": RUNNING, "not_dispatched": True}
    assert use_rows(c) == [] and pick_rid() not in c.env.case.remote.records
    assert c.press().json()["card"] == "sent"


def test_without_the_flag_there_is_no_route(responses_api, signing_key, monkeypatch):
    assert alerted(responses_api, signing_key, monkeypatch, flag=None).press().status_code == 404
