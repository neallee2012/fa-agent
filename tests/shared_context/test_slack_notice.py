"""An alert reaches its owner in Slack and is handled there until it closes. The alert service, its clock, HITL, the
executor, the notices and their rows are real, over signed local HTTP; Hosted, Slack and the Teams relay are fakes."""

from datetime import datetime, timedelta, timezone
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from conftest import InMemoryRepository
from shared_context.behavior_native_turn_wire import NativeReceipt
from shared_context.errors import Problem
from shared_context.native_alert_watch import taipei
from shared_context.native_card_notice import install_card_notice_routes
from shared_context.native_card_update import RelayQuestionUpdate
from shared_context.native_detached_executor import EXECUTOR_ENV
from shared_context.native_question_notice import RelayQuestion, install_question_notice_routes
from shared_context.native_result_event import RelayResult, install_alert_result_notice, install_result_notice_routes
from shared_context.native_teams_reach import NOTIFY_RELAYS_ENV
from slack_helpers import slack_case, slack_environ, teams_chat
from test_native_alert_cards import carry, decide, executor_rid, executor_turns, raise_card, state
from test_native_alert_ingress import alert, bind, post
from test_native_alert_result_notice import START, at, settings
from test_native_card_notice_send import Token
from test_native_hitl_detached_executor import with_hitl
from instruction_flow_helpers import instruction_models  # fixture
from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from test_m3_auth import jwk_client, signing_key  # fixtures
from test_native_alert_ingress import alert_api  # fixture
from test_native_responses_api import responses_api  # fixture
from test_native_routine_api import routine_api  # fixture
from test_native_teams_relay import complete as completed
from test_native_turn_api import native_api  # fixture

DIAGNOSIS = "結論：VM 被人關機。\n\n建議：啟動 vm-1，要你批准。"


class Now:
    """The alert case's clock as ``slack_case`` counts it, in seconds."""

    def __init__(self, case):
        self.case = case

    def __getitem__(self, _):
        return int(self.case.now[0].timestamp())

    def __setitem__(self, _, seconds):
        self.case.now[0] = datetime.fromtimestamp(seconds, timezone.utc)


def alerted(request, monkeypatch, signing_key, *, teams):
    """The alert API with a Slack app, and beside it a notify relay into Teams when ``teams``."""
    monkeypatch.setenv(EXECUTOR_ENV, "1")
    case = with_hitl(request.getfixturevalue("alert_api"), monkeypatch, executor=True)
    request.getfixturevalue("responses_api")  # alert and chat turns take the lane they have on stage
    case.records, case.now, case.calls = InMemoryRepository(), [START], []
    case.at = lambda: case.now[0]
    environ = {**settings(case.agent_id), "FA_NATIVE_HITL_CARD_NOTICE": "1", "FA_NATIVE_HITL_RESULT_NOTICE": "1",
               **slack_environ()}
    if not teams:
        del environ[NOTIFY_RELAYS_ENV]
    slack = slack_case(SimpleNamespace(env=SimpleNamespace(case=case), records=case.records, now=Now(case)),
                       signing_key, environ)

    def answer(sent):
        if sent.url.host == "slack.com":
            return slack.fake(sent)
        case.calls.append(json.loads(sent.content))
        return httpx.Response(200, json={"state": "sent", "messages": ["teams-1"]})

    options = {"environ": environ, "records": case.records, "credential": Token(),
               "relay_transport": httpx.MockTransport(answer)}
    app = case.client.app
    install_alert_result_notice(case.clock.alerts, app, case.composition, clock=case.at, **options)
    install_card_notice_routes(app, case.composition, **options)
    install_question_notice_routes(app, case.composition, **options)
    install_result_notice_routes(app, case.composition, clock=case.at, **options)
    app.state.card_notices.hitl.card_updates.pool = SimpleNamespace(submit=lambda function, *args: function(*args))
    case.clock.alerts._now = case.hitl._now = case.at
    case.slack = slack
    return case


@pytest.fixture
def alerts(request, monkeypatch, signing_key):
    return alerted(request, monkeypatch, signing_key, teams=False)


def complete(case, rid, text):
    completed(SimpleNamespace(case=case), rid, text)


def done(case, rid, text):
    """The ended turn says its work is done."""
    case.remote.records[rid] = NativeReceipt.model_validate({
        **case.remote.records[rid].model_dump(), "outcome": {"status": "done", "summary": text}})


def new(slack):
    """What was said in Slack since the last look."""
    said = slack.fake.said()
    fresh, slack.read = said[getattr(slack, "read", 0):], len(said)
    return fresh


def test_an_alert_is_told_asked_about_approved_and_closed_in_slack(alerts):
    case, slack = alerts, alerts.slack
    slack.link()
    slack.message("你好")
    slack.tick()
    greeted = list(case.remote.records.values())[-1]
    complete(case, greeted.request_id, "你好。")
    slack.tick()
    assert new(slack) == ["你好。"]

    binding_id = bind(case, conversation_id=greeted.conversation_id)["binding"]["binding_id"]
    rid = post(case, binding_id, alert()).json()["request_id"]
    turn = case.remote.records[rid]
    case.clock.tick()
    [facts] = new(slack)
    assert "cpu-high" in facts and "正在查原因" in facts

    card = raise_card(case, turn, None, "call-1")
    head, step = new(slack)
    assert "1 步在等你批准" in head and "execute_resource_action" in step and '"action":"start"' in step
    assert re.search(r"台北時間 \d\d-\d\d \d\d:\d\d 前可以決定", step)
    allow, deny = slack.fake.buttons()
    assert (allow[2], deny[2]) == ("fa_allow_once", "fa_deny")

    complete(case, rid, DIAGNOSIS)
    case.clock.tick()
    [result] = new(slack)
    assert DIAGNOSIS.splitlines()[0] in result

    slack.message("為什麼會被關機？")
    slack.tick()
    asked = list(case.remote.records.values())[-1]
    assert (asked.command.content, asked.conversation_id) == ("為什麼會被關機？", turn.conversation_id)
    assert turn.conversation_id != greeted.conversation_id
    complete(case, asked.request_id, "有人在 16:54 手動關的。")
    slack.tick()
    assert new(slack) == ["有人在 16:54 手動關的。"]

    slack.press(allow)
    slack.tick()
    assert state(case, card) == "allow" and len(executor_turns(case)) == 1
    changed = slack.fake.of("chat.update")
    assert changed and all(update["ts"] == allow[0] and "actions" not in update["blocks"] for update in changed)
    new(slack)
    assert carry(case, turn, card, "exec-1").status_code == 200
    complete(case, executor_rid(case, turn, card), "vm-1 已啟動。")
    done(case, executor_rid(case, turn, card), "vm-1 已啟動。")
    case.clock.tick()
    case.clock.tick()
    assert any("vm-1 已啟動。" in text for text in new(slack))

    at(case, 9)
    assert post(case, binding_id, alert(condition="Resolved")).status_code == 202
    case.clock.tick()
    [closed] = new(slack)
    assert "解除：台北時間" in closed and "vm-1 已啟動。" in closed
    for _ in range(3):
        case.clock.tick()
        slack.tick(70)
    assert not new(slack) and not case.calls


def test_the_owner_closes_an_alert_by_a_button_in_slack(alerts):
    case, slack = alerts, alerts.slack
    slack.link()
    rid = post(case, bind(case)["binding"]["binding_id"], alert()).json()["request_id"]
    case.remote.completed(rid)
    done(case, rid, "磁碟滿了，清掉舊紀錄就好。")
    case.clock.tick()
    case.clock.tick()
    assert "助理說這件事做完了" in new(slack)[-1]
    [agree] = [button for button in slack.fake.buttons() if button[3].endswith(":1")]
    slack.press(agree)
    slack.tick()
    case.clock.tick()
    assert "你同意結案" in new(slack)[-1] and case.clock.alerts.work.load(rid).ended == "agreed"


def test_a_step_longer_than_a_card_is_shown_whole_before_its_buttons(alerts):
    case, slack = alerts, alerts.slack
    slack.link()
    rid = post(case, bind(case)["binding"]["binding_id"], alert()).json()["request_id"]
    script = "x" * 6_000 + "; rm -rf /data"
    raise_card(case, case.remote.records[rid], {"script": script}, "call-1")
    said = new(slack)
    assert script in "".join(said).replace("\n", "") and len(slack.fake.buttons()) == 2
    assert all(len(text) <= 3_600 for text in said)


def test_the_owner_chooses_where_notices_go_and_an_unlinked_account_gets_none(request, monkeypatch, signing_key):
    case = alerted(request, monkeypatch, signing_key, teams=True)
    slack = case.slack
    get = case.clock.alerts.result_notice.relays.get
    teams_chat(slack, relay=False)
    assert get(case.agent_id).invocations_url.startswith("https://")
    assert slack.link()["linked"]["notices"] is False  # Teams already has them
    assert get(case.agent_id).invocations_url.startswith("https://")
    assert slack.owner({"action": "notices", "on": True}).json()["linked"]["notices"] is True
    assert get(case.agent_id).invocations_url == "slack:" + case.agent_id
    slack.owner({"action": "unlink"})
    assert get(case.agent_id).invocations_url.startswith("https://")


@pytest.mark.parametrize("in_slack", [True, False], ids=["to-teams", "to-slack"])
@pytest.mark.parametrize("asked", ["card", "question"])
def test_what_was_asked_changes_where_it_was_sent_after_notices_moved(request, monkeypatch, signing_key, in_slack, asked):
    case = alerted(request, monkeypatch, signing_key, teams=True)
    slack = case.slack
    teams_chat(slack, relay=False)
    slack.link()
    slack.owner({"action": "notices", "on": in_slack})
    rid = post(case, bind(case)["binding"]["binding_id"], alert()).json()["request_id"]
    if asked == "card":
        card = raise_card(case, case.remote.records[rid], None, "call-1")
    else:
        case.remote.completed(rid)
        done(case, rid, "磁碟滿了，清掉舊紀錄就好。")
        case.clock.tick()
        case.clock.tick()
    message = slack.fake.buttons()[0][0] if in_slack else "teams-1"
    slack.owner({"action": "notices", "on": not in_slack})
    case.calls.clear()
    if asked == "card":
        assert decide(case, card, "deny").status_code == 200
    else:
        [row] = [record.payload for (_, key), record in case.records.data.items() if key.startswith("hm-")]
        case.hitl.end_question(row["pending_id"])
    in_teams = [body["message"] for body in case.calls if body["kind"].endswith("_update")]
    assert [update["ts"] for update in slack.fake.of("chat.update")] == [message] * in_slack
    assert in_teams == [message] * (not in_slack)


def test_an_alert_reaches_slack_while_the_owner_has_not_written_in_teams(request, monkeypatch, signing_key):
    case = alerted(request, monkeypatch, signing_key, teams=True)
    slack = case.slack
    view = slack.link()
    assert (view["teams"], view["teams_reached"], view["linked"]["notices"]) == (True, False, True)
    post(case, bind(case)["binding"]["binding_id"], alert())
    case.clock.tick()
    assert "cpu-high" in new(slack)[0] and not case.calls


def test_a_message_with_an_unknown_outcome_is_sent_again_where_notices_go_now(request, monkeypatch, signing_key):
    case = alerted(request, monkeypatch, signing_key, teams=True)
    slack, notices = case.slack, case.clock.alerts.result_notice
    teams_chat(slack, relay=False)
    slack.link()
    teams = notices.relays.teams[case.agent_id]
    notices.sender.teams.ask = lambda *args, **options: None
    post(case, bind(case)["binding"]["binding_id"], alert())
    case.clock.tick()
    [(partition, key)] = [key for key in case.records.data if key[1].startswith("hr-")]
    row = lambda: case.records.get(partition, key).payload
    assert (row()["state"], row()["relay_oid"]) == ("sending", teams.relay_oid)
    slack.owner({"action": "notices", "on": True})
    case.now[0] += timedelta(minutes=3)
    case.clock.tick()
    assert "cpu-high" in new(slack)[0]
    assert (row()["state"], row()["relay_oid"]) == ("sent", notices.relays.get(case.agent_id).relay_oid)


def test_a_message_worded_for_an_account_linked_no_more_is_never_posted(alerts):
    case, slack = alerts, alerts.slack
    slack.link()
    notices = case.clock.alerts.result_notice
    relays, address = notices.relays, notices.relays.get(case.agent_id)
    post(case, bind(case)["binding"]["binding_id"], alert())
    slack.link("U0OTHER")
    slack.fake.calls.clear()
    body = RelayResult(reference={"conversation": {"id": "slack:T0WORK:D0OWNER"}}, text="私人內容")
    assert notices.sender.send(address.invocations_url, body, "") == "blocked" and not slack.fake.calls
    slack.owner({"action": "unlink"})
    assert relays.get(case.agent_id) is None
    case.clock.tick()
    assert not slack.fake.said()


def test_a_notice_waits_while_the_link_cannot_be_read(alerts, monkeypatch):
    case, slack = alerts, alerts.slack
    slack.link()
    relays = case.clock.alerts.result_notice.relays
    linked = relays.linked

    def unreadable():
        raise Problem(503, "STORAGE_UNAVAILABLE", "offline")

    relays.linked = unreadable
    post(case, bind(case)["binding"]["binding_id"], alert())
    case.clock.tick()
    assert not new(slack)
    relays.linked = linked
    case.clock.tick()
    assert "cpu-high" in new(slack)[0]


def test_a_question_goes_out_with_its_choices_and_ends_without_them(alerts):
    case, slack = alerts, alerts.slack
    slack.link()
    sender, url = case.clock.alerts.result_notice.sender, "slack:" + case.agent_id
    reference = {"conversation": {"id": "slack:T0WORK:D0OWNER"}}
    sent = sender.ask(url, RelayQuestion(reference=reference, notice="qn-" + "a" * 40, question="要看多久？",
                                         choices=("1 小時", "x" * 200), allow_freeform=True, minutes_left=9), "")
    [asked] = new(slack)
    # Never later than the API still takes the answer: nine minutes, rounded up, may be a little over eight.
    says = [taipei(datetime.now(timezone.utc) + timedelta(minutes=8, seconds=-ago)) for ago in (0, 60)]
    assert "x" * 200 in asked and any(f"打字回答，{until} 前有效" in asked for until in says)
    assert [value for *_, value in slack.fake.buttons()] == ["qn-" + "a" * 40 + ":1", "qn-" + "a" * 40 + ":2"]
    assert sender.send(url, RelayQuestionUpdate(reference=reference, message=sent.messages[0], question="要看多久？",
                                                state="answered", text="已回答：1 小時"), "") == "sent"
    [update] = slack.fake.of("chat.update")
    new(slack)
    # Without typing it still says until when, and names what Slack can send: it keeps a leading "/" to itself.
    sender.ask(url, RelayQuestion(reference=reference, notice="qn-" + "b" * 40, choices=("結案",), allow_freeform=False,
                                  question="要繼續，請傳「/foundry_new_preview」。", minutes_left=9), "")
    sender.send(url, RelayResult(reference=reference, text="滿了，請傳「/foundry_new_preview」。"), "")
    asked, told = new(slack)
    assert "請傳「新對話」" in asked and "前可以回答" in asked and "打字" not in asked and "請傳「新對話」" in told
    assert update["ts"] == sent.messages[0] and "已回答：1 小時" in update["text"] and "actions" not in update["blocks"]
