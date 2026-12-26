"""ADR-0020 PR5: with ``FA_NATIVE_HITL_CARD_NOTICE=1`` a Teams code decides a background card only when this relay sent
its notice with the code shown. The HITL service, its CAS and a scheduled turn's runtime are real; the Table, Hosted,
the platform and the review model are offline doubles."""

import asyncio
from datetime import datetime, timezone
import json
import re

import pytest

from conftest import InMemoryRepository
from shared_context.behavior_team_registry import resolve_agent_scope
from shared_context.m2_copilot import ToolOutput
from shared_context.native_card_notice import CardNotice, notice_key
from shared_context.native_hitl_attention import approval_code
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, NativeHitlTurn
from shared_context.native_teams_relay import (
    AGENTS_ENV, CHAT_PARTITION, ENABLED_ENV, RelayDecision, RelayReply, TeamsRelay, install_teams_relay_routes,
)
from test_native_teams_relay import (
    HELD_LEAD, RELAY, STRANGER, complete, decided_before, holding, relay, relay_case, rid,
)
from test_native_responses_api import responses_api
from test_native_turn_api import native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key
from test_native_hitl import hitl, inventory, read
from test_native_hitl_attention import attention, pending
from test_native_hitl_h2 import human_decide, pending_view, permit
from test_native_routine_hitl import routine_gate

WORKBENCH = "這一步需要你批准，請到工作台處理。"
AGAIN = "又有一步需要你批准，內容會另外送到這裡；也可以到工作台處理。"
DENIED = "已拒絕，這一步沒有執行。"
RUNNING = "助理還在做，做完的結果會在工作台。"
RUNNING_CATCH_UP = "助理還在做；做完後，回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。"
NO_CARD = "找不到對應的批准卡，可能已經處理過或過期了。還在等你批准的，請到工作台看。"
RETRY = "這次沒有送成，請再試一次。"
AT = datetime(2026, 12, 4, tzinfo=timezone.utc)
ROWS = {
    "sent": {"state": "sent", "attempts": 1, "relay_oid": RELAY, "shown": True, "sent_at": AT},
    "missing": None,
    "sending": {"state": "sending", "attempts": 1, "lease_at": AT},
    "gave_up": {"state": "gave_up", "attempts": 1, "reason": "no_reference"},
    "not_shown": {"state": "sent", "attempts": 1, "relay_oid": RELAY, "shown": False, "sent_at": AT},
    "other_relay": {"state": "sent", "attempts": 1, "relay_oid": STRANGER, "shown": True, "sent_at": AT},
}
HIDDEN = [name for name in ROWS if name != "sent"]


def write_notice(records, partition, pid, agent_id, row):
    if ROWS[row] is not None:
        notice = CardNotice(pending_id=pid, agent_id=agent_id, **ROWS[row])
        records.create(partition, notice_key(pid), notice.model_dump(mode="json"))


def tp_rows(records):
    return {key: record.payload["pending"] for (_, key), record in records.data.items() if key.startswith("tp-")}


# The Teams decision against the real HITL service.


def teams(c):
    c.records = InMemoryRepository()
    return TeamsRelay(c.composition, {}, c.records, hitl=c.service, card_notice=True)


def notify(c, pid, row="sent"):
    write_notice(c.records, CHAT_PARTITION.format(tenant=c.owner.tenant_id, team=c.owner.team), pid, "native-a", row)


def command(code, choice="allow_once", activity_id="act-2"):
    return RelayDecision(activity_id=activity_id, chat_id="teams-chat", user_oid="o", choice=choice, code=code)


def decisions(c):
    return [row for row in inventory(c).rows.values() if row.payload["data"].get("kind") == "native_hitl_decision"]


@pytest.mark.parametrize("chat_conversation", ["cid-one", "cid-teams", None])
@pytest.mark.parametrize("row", ROWS)
def test_only_a_notice_this_relay_sent_with_the_code_shown_lets_teams_decide_a_background_card(
        attention, row, chat_conversation):
    c = attention
    _, card = pending(c, "native-a", c.agent, "rid-a")
    pid, relay = card["pending_id"], teams(c)
    notify(c, pid, row)
    # The chat's own conversation (a scheduled turn), another one (an alert), none at all, or a recorded turn: never
    # the scope of a background card.
    outcome, background = relay._decide(c.owner, "native-a", chat_conversation, command(approval_code(pid)),
                                        frozenset({"rid-a"}), RELAY, personal=True)
    if row == "sent":
        assert (outcome, background) == (
            NativeHitlTurn(agent_id="native-a", conversation_id="cid-one", request_id="rid-a"), True)
        assert read(c, pid).json()["status"] == "allow"
    else:
        assert (outcome, background) == (RelayReply(state="failed", text=WORKBENCH), False)
        assert read(c, pid).json()["status"] == "pending" and decisions(c) == []


def test_interactive_cards_keep_todays_scope_with_card_notices_on(attention):
    c = attention
    _, card = pending(c, "native-a", c.agent, "rid-a", wait="interactive")
    relay, code = teams(c), approval_code(card["pending_id"])
    assert relay._decide(c.owner, "native-a", "cid-other", command(code), relay_oid=RELAY, personal=True) == (
        RelayReply(state="failed", text=NO_CARD), False)
    assert relay._decide(c.owner, "native-a", None, command(code), relay_oid=RELAY, personal=True) == (
        RelayReply(state="failed", text=NO_CARD), False)
    turn = NativeHitlTurn(agent_id="native-a", conversation_id="cid-one", request_id="rid-a")
    assert relay._decide(c.owner, "native-a", None, command(code), frozenset({"rid-a"}), RELAY, personal=True) == (turn, False)
    assert relay._decide(c.owner, "native-a", "cid-one", command(code), relay_oid=RELAY, personal=True) == (turn, False)
    assert c.records.data == {}  # no card notice is read or written for an interactive card


def test_a_notified_background_deny_is_recorded_once(attention):
    c = attention
    _, card = pending(c, "native-a", c.agent, "rid-a")
    pid, relay = card["pending_id"], teams(c)
    notify(c, pid)
    first = relay._decide(c.owner, "native-a", None, command(approval_code(pid), "deny"), relay_oid=RELAY, personal=True)
    again = relay._decide(c.owner, "native-a", None, command(approval_code(pid), "deny"), relay_oid=RELAY, personal=True)
    assert first == again and first[1] is True
    assert read(c, pid).json()["status"] == "deny" and len(decisions(c)) == 1


@pytest.mark.parametrize("workbench,answer", [
    ("allow_once", "turn"),
    ("deny", RelayReply(**decided_before("deny", "allow_once"))),
    (None, RelayReply(state="failed", text=RETRY)),  # an unrelated write wins the commit; the card still waits
])
def test_a_teams_allow_racing_a_workbench_decision_on_a_notified_card_runs_the_tool_at_most_once(
        attention, tmp_path, workbench, answer):
    c = attention
    case = routine_gate(c, tmp_path)
    relay, calls = teams(c), []

    async def tool(_):
        calls.append("sent")
        return ToolOutput("once")

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        pid = view.approval.pending_id
        assert view.pending.command.wait == "background"
        notify(c, pid)
        submit, count = c.table.submit_transaction, 0

        def workbench_wins_the_teams_commit(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                c.table.before_submit = (
                    (lambda: human_decide(case, view, workbench)) if workbench else
                    (lambda: pending(c, "native-a", c.agent, "rid-unrelated", call_id="tool-two")))
            return submit(*args, **kwargs)

        c.table.submit_transaction = workbench_wins_the_teams_commit
        outcome, background = relay._decide(c.owner, "native-a", None, command(approval_code(pid)), relay_oid=RELAY, personal=True)
        c.table.submit_transaction = submit
        turn = NativeHitlTurn(agent_id="native-a", conversation_id=view.approval.call.conversation_id,
                              request_id=view.approval.call.request_id)
        assert (outcome, background) == (turn if answer == "turn" else answer, True)
        if workbench is None:
            assert c.service.read(c.owner, pid).status == "pending" and decisions(c) == []
            human_decide(case, view)
        # The same Teams message again only reads the saved decision back.
        again = relay._decide(c.owner, "native-a", None, command(approval_code(pid)), relay_oid=RELAY, personal=True)[0]
        assert again == (answer if workbench == "deny" else turn)
        saved = c.service.read(c.owner, pid)
        assert saved.decision.request_id == "human-one" and len(decisions(c)) == 1
        allowed = (await waiting)[0]
        assert allowed is (workbench != "deny")
        if allowed:
            await case.gate.invoke(case.packet, tool)
        await case.gate.close()

    asyncio.run(check())
    authorizations = [row for row in inventory(c).rows.values()
                      if row.payload["data"].get("kind") == "native_hitl_authorization"]
    assert (calls, len(authorizations)) == (([], 0) if workbench == "deny" else (["sent"], 1))


# The /decisions route: Hosted and the HITL answers are offline doubles (test_native_teams_relay.FakeHitl).


@pytest.fixture
def notices_on(responses_api, signing_key, monkeypatch):
    agent_id = responses_api.case.remote.target.agent_id
    return relay_case(responses_api, signing_key, monkeypatch, environ={
        ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: agent_id}), CARD_NOTICE_ENV: "1"})


def running_turn(c, activity="act-1", chat="conv_teams_a"):
    """A running turn in ``chat``'s conversation that no Teams relay records (a scheduled or alert turn stands in);
    the relay acknowledges carried replies from here on (X-FA-Relay-Ack: 1)."""
    assert c.post(activity, chat=chat).json()["state"] == "running"
    c.acks = True


def notify_route(c, pid, row="sent"):
    composition, agent_id = c.env.case.composition, c.env.case.remote.target.agent_id
    scope = resolve_agent_scope(composition.runtime.store, composition.config, agent_id)
    write_notice(c.records, CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id), pid, agent_id, row)


@pytest.fixture
def notified(notices_on):
    """A turn of this chat's conversation (a scheduled turn) waits on background card a (code 301355), notified."""
    running_turn(notices_on)
    notices_on.hitl.card("a" * 64, rid("act-1"), wait="background")
    notify_route(notices_on, "a" * 64)
    return notices_on


def test_with_card_notices_off_a_background_card_in_this_chat_is_decided_as_today(relay):
    running_turn(relay)
    relay.hitl.card("a" * 64, rid("act-1"), wait="background")
    assert relay.decide("301355", chat="conv_teams_never_seen").json() == {"state": "failed", "text": NO_CARD}
    assert relay.decide("301355").json() == {"state": "running", "text": RUNNING_CATCH_UP, "card": "allowed"}
    assert relay.hitl.cards["a" * 64].status == "allow"
    assert [[entry["rid"] for entry in entries] for entries in tp_rows(relay.records).values()] == [[rid("act-1")]]


@pytest.mark.parametrize("row", HIDDEN)
def test_a_background_card_not_shown_by_this_relay_is_left_to_the_workbench(notices_on, row):
    c = notices_on
    running_turn(c)
    c.hitl.card("a" * 64, rid("act-1"), wait="background")
    notify_route(c, "a" * 64, row)
    for chat in ("conv_teams_a", "conv_teams_never_seen"):
        assert c.decide("301355", chat=chat).json() == {"state": "failed", "text": WORKBENCH}
    assert c.hitl.submitted == [] and c.hitl.cards["a" * 64].status == "pending"


def test_an_alert_card_is_found_when_notified_even_from_a_chat_never_seen(notices_on):
    c = notices_on
    # An alert opens a conversation of its own, never this Teams chat's.
    running_turn(c, "act-9", "conv_teams_b")
    c.hitl.card("c" * 64, rid("act-9", "conv_teams_b"), conversation_id="conv-alert", wait="background")
    assert c.decide("698122", chat="conv_teams_c").json() == {"state": "failed", "text": WORKBENCH}
    assert c.decide("000000", chat="conv_teams_c").json() == {"state": "failed", "text": NO_CARD}
    assert c.hitl.submitted == []
    notify_route(c, "c" * 64)
    assert c.decide("698122", chat="conv_teams_c", activity="act-3").json() == {"state": "running", "text": RUNNING, "card": "allowed"}
    [(_, decided)] = c.hitl.submitted
    assert decided.pending_id == "c" * 64 and decided.choice == "allow_once"
    assert tp_rows(c.records) == {}


def test_an_interactive_card_with_card_notices_on_is_decided_as_today(notices_on):
    c = notices_on
    running_turn(c)
    c.hitl.card("a" * 64, rid("act-1"))
    assert c.decide("301355", chat="conv_teams_never_seen").json() == {"state": "failed", "text": NO_CARD}
    assert c.decide("301355").json() == {"state": "running", "text": RUNNING_CATCH_UP, "card": "allowed"}
    assert [[entry["rid"] for entry in entries] for entries in tp_rows(c.records).values()] == [[rid("act-1")]]


def test_a_notified_background_deny_never_carries_the_result(notified):
    c = notified
    assert c.decide("301355", "deny").json() == {"state": "done", "text": DENIED, "card": "denied", "card_only": True}
    complete(c.env, rid("act-1"), "好，我沒有做。")
    assert c.decide("301355", "deny").json() == {"state": "done", "text": DENIED, "card": "denied", "card_only": True}
    assert c.decide("301355", "deny", activity="act-3").json() == {"state": "done", "text": DENIED, "card": "denied", "card_only": True}
    assert len(c.hitl.submitted) == 1 and c.hitl.cards["a" * 64].status == "deny"
    assert tp_rows(c.records) == {}


def test_a_notified_background_allow_is_never_recorded_for_the_next_message(notified):
    c = notified
    assert c.decide("301355").json() == {"state": "running", "text": RUNNING, "card": "allowed"}
    assert tp_rows(c.records) == {}
    complete(c.env, rid("act-1"), "三件事。")
    assert c.decide("301355").json() == {"state": "done", "text": "三件事。", "card": "allowed"}
    assert len(c.hitl.submitted) == 1 and tp_rows(c.records) == {}


def test_a_new_background_card_after_the_allow_is_announced_without_its_code(notified):
    c = notified
    assert c.decide("301355").json() == {"state": "running", "text": RUNNING, "card": "allowed"}
    c.hitl.card("b" * 64, rid("act-1"), wait="background")
    reply = c.decide("301355").json()
    assert reply == {"state": "needs_approval", "text": AGAIN, "card": "allowed"}
    assert not re.search(r"[0-9]{6}", reply["text"])
    assert tp_rows(c.records) == {}


@pytest.mark.parametrize("row,personal", [("sent", True), ("sent", False), ("other_relay", True)])
def test_a_message_held_behind_a_background_card_brings_it_again_only_where_its_notice_showed_it(
        notices_on, row, personal):
    c = notices_on
    holding(c)
    c.acks = c.steps = c.one_card = personal
    c.hitl.card("a" * 64, rid("act-0"), wait="background")
    notify_route(c, "a" * 64, row)
    held = c.post("act-1").json()
    if (row, personal) != ("sent", True):
        assert held == {"state": "needs_approval", "text": HELD_LEAD + WORKBENCH}
        return
    assert held["text"] == HELD_LEAD.strip() and [(item["code"], "step" in item) for item in held["approvals"]] == [
        ("301355", True)]
    assert c.decide("301355").json() == {"state": "running", "text": RUNNING, "card": "allowed"}


def test_a_malformed_card_notice_flag_stops_relay_startup(responses_api):
    environ = {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: "native-a"}), CARD_NOTICE_ENV: "true"}
    with pytest.raises(ValueError, match=CARD_NOTICE_ENV):
        install_teams_relay_routes(responses_api.case.client.app, responses_api.case.composition, environ=environ,
                                   records=InMemoryRepository())


def test_a_notified_background_card_is_decided_only_from_the_one_to_one_chat(notified):
    c = notified
    c.acks = False  # a group chat or the Copilot window: the relay never acknowledges there
    assert c.decide("301355").json() == {"state": "failed", "text": WORKBENCH}
    assert c.hitl.submitted == [] and c.hitl.cards["a" * 64].status == "pending"
    c.acks = True
    assert c.decide("301355", activity="act-3").json() == {"state": "running", "text": RUNNING, "card": "allowed"}
    assert len(c.hitl.submitted) == 1
