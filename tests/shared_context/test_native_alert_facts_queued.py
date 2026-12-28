"""Dev 2026-12-12: an alert turn sat behind another turn of its Hosted session that waited a day for the owner's answer,
while its facts message said 「助理正在查原因」. A VM runs one turn at a time, so the facts message names that wait and
how to clear it. The HITL service and its routes are real (signed local HTTP); Hosted's receipts, the relay and its
token and the Table's discovery query (test_native_hitl_attention) are offline doubles. No Teams, relay or Azure."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from conftest import InMemoryRepository
from shared_context.errors import Problem
from shared_context.native_result_event import ResultEvents
from shared_context.native_result_notice import facts_text
from shared_context.native_teams_reach import RelayReference, TeamsReach, reach_key
from shared_context.native_teams_relay import CHAT_PARTITION
from test_m3_auth import HUMAN_OID, jwk_client, signing_key
from test_native_card_notice_send import REFERENCE, RELAY, URL
from test_native_hitl import hitl, post
from test_native_hitl_attention import attention, connect, pending, question
from test_native_hitl_questions import ask

ESSENTIALS = {"alertRule": "cpu-high", "severity": "Sev3"}
WORKING = "告警「cpu-high」（Sev3，觸發）\n\n助理正在查原因，查完會把回覆傳給你。"


@pytest.fixture
def bare(attention):
    """Every turn the alert path reads runs on VM vm-one (``asking``); no card is open yet."""
    c = attention
    c.records, c.sent = InMemoryRepository(), []
    c.asking = {"hosted_session_id": "vm-one", "status": "started"}
    reader = replace(c.owner, actions=frozenset({"read"}))  # the owner as the alert path reads (``_turns``)
    c.reads = []

    def read(owner, query):
        c.reads.append(query.request_id)
        if callable(c.asking):
            return c.asking()
        return SimpleNamespace(**c.asking), None

    gateway = SimpleNamespace(read=read)
    sender = SimpleNamespace(token=lambda label: "token",
                             send=lambda url, result, token, label: c.sent.append(result.text) or "sent")
    c.events = ResultEvents(c.app.state.native_hitl, c.records, lambda agent_id: (gateway, reader), lambda: c.now,
                            relays={"native-a": SimpleNamespace(relay_oid=RELAY, invocations_url=URL)}, sender=sender)
    partition = CHAT_PARTITION.format(tenant=c.owner.tenant_id, team=c.owner.team)
    TeamsReach(c.records, partition, "native-a", reach_key(RELAY, "native-a", HUMAN_OID)).remember(
        RelayReference.model_validate(REFERENCE), 1)
    return c


@pytest.fixture
def facts(bare):
    """Turn rid-one of native-a runs on VM vm-one and waits on an interactive question asked at START."""
    assert post(bare, "/questions", ask(bare).model_copy(update={"wait": "interactive"}), bare.agent).status_code == 200
    return bare


def facts_of(c, alert_rid="alert-rid"):
    alert = SimpleNamespace(agent_id="native-a", request_id=alert_rid, hosted_session_id="vm-one", status="accepted")
    assert c.events.facts(SimpleNamespace(request_id=alert_rid, trigger_data={"essentials": ESSENTIALS}), "native-a",
                          alert)
    return c.sent


def test_the_facts_and_refusal_of_a_generic_event_name_its_correlation_id(bare):
    intent = SimpleNamespace(request_id="alert-rid", trigger_data={"event": {
        "id": "ticket-1", "correlation_id": "INC-7", "received_at": "2026-12-24T01:00:00+00:00"}})
    receipt = SimpleNamespace(agent_id="native-a", request_id="alert-rid", hosted_session_id="vm-one", status="accepted")
    assert bare.events.facts(intent, "native-a", receipt) and bare.events.refused(intent, "native-a")
    facts, refused = bare.sent
    assert facts.startswith("告警「INC-7」（觸發）\n\n觸發時間：2026-12-24 09:00")
    assert refused.startswith("告警「INC-7」（觸發）沒有交給助理")


@pytest.mark.parametrize("description,line", [
    ("訂單服務的 VM\n  停止回應", "說明：訂單服務的 VM 停止回應\n\n"), (" ", ""),
    ("訂單\u202e服務", "說明：訂單\\u202e服務\n\n"),
    ("長" * 201, "說明：" + "長" * 199 + "…\n\n")])
def test_the_facts_quote_the_rule_s_own_description(description, line):
    assert facts_text({**ESSENTIALS, "description": description}) == WORKING.replace("助理正在", line + "助理正在")


def test_the_facts_of_an_alert_queued_behind_an_open_question_name_it_and_how_to_clear_it(facts):
    # Asked at START (09:00 UTC); an interactive question waits a day. Times are Asia/Taipei.
    assert facts_of(facts) == [
        "告警「cpu-high」（Sev3，觸發）\n\n"
        "助理在台北時間 10-02 17:00 問了你下面的問題，還在等你回答；這則告警排在後面，回答完才會開始查原因。"
        "沒回答的話，問題會在台北時間 10-03 17:00 過期。\n\n"
        "問題：Which colour should the synthetic chart use?\n- red\n- blue\n\n"
        "請到工作台回答；如果這段聊天之前就問過你這個問題，直接在這裡回答也可以。"]


@pytest.mark.parametrize("asking", [{"status": "completed"}, {"hosted_session_id": "vm-before"}])
def test_an_open_card_whose_turn_holds_nothing_on_the_alert_s_vm_keeps_the_working_line(facts, asking):
    facts.asking.update(asking)
    assert facts_of(facts) == [WORKING]


def test_a_card_past_the_first_page_of_open_cards_is_still_named(facts):
    """Cards that expire first are listed first, so the question, which waits a day, comes after a page of others."""
    for index in range(20):
        pending(facts, "native-a", facts.agent, f"rid-other-{index}")
    facts.asking = lambda: (SimpleNamespace(
        hosted_session_id="vm-one" if facts.reads[-1] == "rid-one" else "vm-before", status="started"), None)
    assert "問了你下面的問題" in facts_of(facts)[0]


def test_a_card_whose_turn_is_gone_does_not_hide_the_one_that_waits(facts):
    pending(facts, "native-a", facts.agent, "rid-gone")

    def read():
        if facts.reads[-1] == "rid-gone":
            raise Problem(404, "NATIVE_RID_MISSING", "no such original turn")
        return SimpleNamespace(hosted_session_id="vm-one", status="started"), None

    facts.asking = read
    assert "問了你下面的問題" in facts_of(facts)[0] and facts.reads[0] == "rid-gone"


def test_a_card_its_turn_does_not_wait_for_keeps_the_working_line(bare):
    """An alert or scheduled turn goes on after its detached card (ADR-0028 step 2)."""
    pending(bare, "native-a", bare.agent, "rid-one", wait="detached")
    assert facts_of(bare) == [WORKING]


def test_a_long_question_is_quoted_up_to_the_preview_length(bare):
    asked = ask(bare)
    asked = asked.model_copy(update={"wait": "interactive", "question": asked.question.model_copy(
        update={"question": "Q" * 300})})
    asked = asked.model_copy(update={"question_digest": asked.question.sha256})
    assert post(bare, "/questions", asked, bare.agent).status_code == 200
    assert "問題：" + "Q" * 199 + "…\n- red" in facts_of(bare)[0]


@pytest.mark.parametrize("make,said", [
    (lambda c: pending(c, "native-a", c.agent, "rid-one"),
     "助理在台北時間 10-02 17:00 有一步要你批准，還在等你處理；這則告警排在後面，處理完才會開始查原因。"
     "沒處理的話，這一步會在台北時間 10-02 17:10 過期。"),
    (lambda c: connect(c, "native-a", c.agent, "rid-one"),
     "助理在台北時間 10-02 17:00 要你完成連線，還在等你處理；這則告警排在後面，處理完才會開始查原因。"
     "沒處理的話，連線要求會在台北時間 10-02 17:09 過期。")])
def test_an_approval_or_connect_card_ahead_is_named_and_cleared_in_the_workbench(bare, make, said):
    make(bare)
    assert facts_of(bare) == ["告警「cpu-high」（Sev3，觸發）\n\n" + said + "\n\n請到工作台處理。"]


def test_a_slow_queue_lookup_never_spends_the_send_s_lease(facts):
    """The lookup runs before the claim, so the send still has its whole lease (``RELAY_BUDGET`` of ``LEASE``)."""
    def slow():
        facts.now += timedelta(seconds=60)
        return SimpleNamespace(hosted_session_id="vm-one", status="started"), None

    facts.asking = slow
    assert facts_of(facts)[0].endswith("直接在這裡回答也可以。")


def test_a_settled_facts_row_reads_no_card_again(facts):
    facts_of(facts)
    facts.reads.clear()
    assert facts_of(facts) and facts.reads == [] and len(facts.sent) == 1


@pytest.mark.parametrize("where", ["turn", "cards"])
def test_an_unreadable_queue_still_sends_the_working_line(facts, monkeypatch, where):
    def down(*_args, **_kwargs):
        raise Problem(503, "NATIVE_EXECUTION_UNAVAILABLE", "OFFLINE")

    if where == "turn":
        facts.asking = down
    else:
        monkeypatch.setattr("shared_context.native_hitl_attention.read_team_attention", down)
    assert facts_of(facts) == [WORKING]


def test_a_card_of_another_agent_is_not_what_the_alert_waits_behind(bare):
    question(bare, "native-b", bare.other_agent, "rid-b")
    assert facts_of(bare) == [WORKING] and bare.reads == []


def test_a_card_on_the_alert_turn_itself_is_not_what_it_waits_behind(facts):
    assert facts_of(facts, alert_rid="rid-one") == [WORKING] and facts.reads == []


def test_the_facts_message_names_the_alert_its_resources_and_the_time_in_taipei():
    essentials = {"alertRule": "vm-" + chr(0x202E) + "stopped", "severity": "Sev1",
                  "firedDateTime": "2026-12-07T11:57:00+00:00",
                  "alertTargetCount": 7, "alertTargetIDs": [f"/subscriptions/s/resourceGroups/g/providers/x/vm-{n}"
                                                            for n in range(5)]}
    assert facts_text(essentials) == (
        "告警「vm-\\u202estopped」（Sev1，觸發）\n\n資源：vm-0、vm-1、vm-2、vm-3、vm-4（另有 2 個）\n\n"
        "觸發時間：2026-12-07 19:57（台北時間）\n\n助理正在查原因，查完會把回覆傳給你。")
    assert facts_text({}) == "告警「未命名規則」（觸發）\n\n助理正在查原因，查完會把回覆傳給你。"
