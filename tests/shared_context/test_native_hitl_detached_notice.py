"""ADR-0028 step 2: a detached card reaches the owner in Teams once, with its full arguments, and stays decidable there
after its turn closed. Signed local HTTP into the real HITL and card notice routes and CAS; the relay is a mock
transport, the Tables are offline doubles. No Teams, Hosted or Azure."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from conftest import InMemoryRepository

from shared_context.native_card_notice import NOTICE_BYTES, NoticeCard, install_card_notice_routes, notice_size
from shared_context.native_hitl_attention import approval_code
from shared_context.native_hitl_wire import (
    CARD_NOTICE_ENV, DETACHED_ENV, NATIVE_HITL_FAILURE_GUIDANCE, NativeHitlExplanation, NativeHitlPendingQuery,
)
from shared_context.native_teams_relay import CLOSED, TEXT, RelayReply
from test_m3_auth import jwk_client, signing_key  # fixtures
from test_native_card_notice_send import card as background_card, notify, sent_bodies, stored  # fixture
from test_native_hitl import error, hitl, post, read  # fixture
from test_native_hitl_attention import attention, pending  # fixture
from test_native_hitl_detached import detached, end, raise_card
from test_native_hitl_h2 import permit
from test_native_routine_hitl import routine_gate
from test_native_teams_relay import RELAY
from test_native_teams_relay_background import WORKBENCH, command, decisions, teams
from test_native_teams_relay_background import notify as mark_notified


def test_a_detached_card_is_announced_once_at_creation_with_its_full_arguments(notify):
    c = notify
    first, card = raise_card(c)
    pid = card["pending_id"]
    [body] = sent_bodies(c)
    assert body["cards"] == [{"code": approval_code(pid), "tool": "shell", "target": "助理的電腦",
                              "arguments": first.action.arguments, "minutes_left": 1440}]
    assert stored(c, pid).model_dump(include={"state", "shown", "attempts"}) == {
        "state": "sent", "shown": True, "attempts": 1}
    # The model asks the same action again in its turn, the Hosted resends the same create, the turn ends: one notice.
    _, reused = raise_card(c, call_id="call-two")
    assert reused["pending_id"] == pid
    assert post(c, "/pending", first, c.agent).status_code == 200
    end(c, "alert-one")
    assert len(c.calls) == 1


def test_a_create_whose_reply_was_lost_is_announced_once_by_its_reconcile(notify):
    c = notify
    command = detached(c)
    c.service.submit(c.agent, command)  # saved, but the Hosted never got the reply
    assert c.calls == []
    for _ in range(2):
        response = post(c, "/pending/reconcile", command, c.agent)
        assert response.status_code == 200, response.text
    pid = response.json()["result"]["pending_id"]
    assert [body["cards"][0]["code"] for body in sent_bodies(c)] == [approval_code(pid)]
    assert stored(c, pid).state == "sent"


def test_a_detached_notice_carries_only_its_own_card(notify):
    c = notify
    background = background_card(c)
    c.now += timedelta(seconds=60)
    _, card = raise_card(c)
    [body] = sent_bodies(c)
    assert [item["code"] for item in body["cards"]] == [approval_code(card["pending_id"])]
    # The background card waits for its own Hosted report.
    assert stored(c, background) is None


def test_an_unconfirmed_notice_is_sent_again_only_by_a_reuse_after_its_lease(notify):
    c = notify
    c.answers.append(lambda: httpx.Response(500))
    _, card = raise_card(c)
    pid = card["pending_id"]
    assert (stored(c, pid).state, len(c.calls)) == ("sending", 1)
    c.now += timedelta(seconds=119)
    raise_card(c, call_id="call-two")
    assert len(c.calls) == 1
    c.now += timedelta(seconds=2)
    raise_card(c, call_id="call-three")
    assert len(c.calls) == 2
    assert stored(c, pid).model_dump(include={"state", "attempts"}) == {"state": "sent", "attempts": 2}


@pytest.mark.parametrize("explanation", [None, NativeHitlExplanation(purpose="恢復服務。", reason="VM\u202e 已停止。" * 50)])
def test_the_card_is_refused_before_it_exists_exactly_when_its_notice_would_not_show_it(notify, explanation):
    c = notify

    def asked(n, **turn):
        return detached(c, command="x" * n, **turn).model_copy(update={"explanation": explanation})

    def size(n):
        action = asked(n).action
        return notice_size([NoticeCard(code="000000", tool=action.tool, target="助理的電腦", explanation=explanation,
                                       arguments=action.arguments, minutes_left=1440)], 0, None)

    exact = 10_000 + (NOTICE_BYTES - size(10_000)) // 2
    assert size(exact) == NOTICE_BYTES
    rows, notices = set(c.table.backing.rows), dict(c.records.data)
    refused = post(c, "/pending", asked(exact + 1, rid="alert-big"), c.agent)
    error(refused, 413, "NATIVE_HITL_CARD_TOO_LARGE")
    assert (set(c.table.backing.rows), c.records.data, c.calls) == (rows, notices, [])
    card = post(c, "/pending", asked(exact), c.agent).json()["result"]
    assert stored(c, card["pending_id"]).shown is True and len(sent_bodies(c)[0]["cards"]) == 1


def test_without_card_notices_a_detached_card_is_neither_announced_nor_bounded(hitl):
    _, card = raise_card(hitl, command="x" * 30_000)
    assert read(hitl, card["pending_id"]).json()["status"] == "pending"


@pytest.mark.parametrize("executor", ["teams", "workbench", None])
@pytest.mark.parametrize("choice", ["allow_once", "deny"])
def test_teams_decides_a_notified_detached_card_after_its_turn_closed(attention, choice, executor):
    c = attention
    queued = []
    if executor:  # FA_NATIVE_HITL_DETACHED_EXECUTOR=1; its sending is test_native_hitl_detached_executor's
        # ``teams``: the executor turn's reply comes to this chat (the alert result notice's sender is there).
        c.service.detached_executor = SimpleNamespace(
            allowed=queued.append, results=lambda: object() if executor == "teams" else None)
    _, card = pending(c, "native-a", c.agent, "rid-a", wait="detached")
    pid, relay = card["pending_id"], teams(c)
    mark_notified(c, pid)
    end(c, "rid-a")
    allow = choice == "allow_once"
    # The alert turn ended without waiting: its result is not this choice's outcome. A new turn is promised only when
    # the API sends one (Neal's dev test 12-11 09:21: with no executor the old reply promised a turn that never came).
    text = ("denied" if not allow else "detached_allowed_unrun" if executor is None else
            "detached_allowed" if executor == "teams" else "detached_allowed_workbench")
    expected = (RelayReply(state="done", text=TEXT[text], card="allowed" if allow else "denied", card_only=True), False)
    for _ in range(2):
        assert relay._decide(c.owner, "native-a", None, command(approval_code(pid), choice), relay_oid=RELAY,
                             personal=True) == expected
    assert read(c, pid).json()["status"] == ("allow" if allow else "deny") and len(decisions(c)) == 1
    assert queued == ([pid] if allow and executor else [])
    assert "不會自動執行" in TEXT["detached_allowed_unrun"]
    assert "送到這段聊天" in TEXT["detached_allowed"] and "工作台" in TEXT["detached_allowed_workbench"]


def test_without_card_notices_a_detached_card_decided_from_its_chat_never_answers_with_the_closed_turn(attention):
    c = attention
    proposed, card = pending(c, "native-a", c.agent, "rid-a", wait="detached")
    pid, relay = card["pending_id"], teams(c)
    relay.card_notice = False
    end(c, "rid-a")
    assert relay._decide(c.owner, "native-a", proposed.action.call.conversation_id, command(approval_code(pid)),
                         relay_oid=RELAY, personal=True) == (
        RelayReply(state="done", text=TEXT["detached_allowed_unrun"], card="allowed", card_only=True), False)
    assert read(c, pid).json()["status"] == "allow"


def test_with_the_executor_on_a_card_too_large_for_its_executor_turn_is_never_shown(hitl):
    c = hitl
    c.app.state.native_hitl.detached_executor = SimpleNamespace(allowed=lambda _: pytest.fail("no card, no allow"))
    rows = set(c.table.backing.rows)
    error(post(c, "/pending", detached(c, rid="rid-a", command="x" * 9000), c.agent), 413,
          "NATIVE_HITL_CARD_TOO_LARGE")
    assert set(c.table.backing.rows) == rows
    raise_card(c, rid="rid-a", command="x" * 7000)


def test_teams_still_refuses_a_background_card_after_its_turn_and_a_detached_one_it_did_not_announce(attention):
    c = attention
    _, background = pending(c, "native-a", c.agent, "rid-a")
    _, hidden = pending(c, "native-a", c.agent, "rid-b", wait="detached")
    relay = teams(c)
    mark_notified(c, background["pending_id"])
    end(c, "rid-a")
    end(c, "rid-b")
    assert relay._decide(c.owner, "native-a", None, command(approval_code(background["pending_id"])),
                         relay_oid=RELAY, personal=True) == (CLOSED, True)
    assert relay._decide(c.owner, "native-a", None, command(approval_code(hidden["pending_id"])),
                         relay_oid=RELAY, personal=True) == (RelayReply(state="failed", text=WORKBENCH), False)
    assert decisions(c) == []


def test_the_hosted_turn_gets_its_own_refusal_for_a_card_too_large_to_announce(hitl, tmp_path, monkeypatch):
    """The Hosted half as merged: the API's 413 reaches the model as NATIVE_HITL_CARD_TOO_LARGE, with no card left."""
    monkeypatch.setenv(DETACHED_ENV, "1")
    monkeypatch.setenv(CARD_NOTICE_ENV, "1")
    install_card_notice_routes(hitl.app, hitl.composition, environ={CARD_NOTICE_ENV: "1"},
                               records=InMemoryRepository())
    case = routine_gate(hitl, tmp_path)
    packet = {**case.packet, "tool_call_id": "call-big", "arguments": {"command": "x" * 30_000}}

    async def check():
        async with asyncio.timeout(5):
            assert await permit(case, packet) == (False, "NATIVE_HITL_CARD_TOO_LARGE")
        page = await case.client.pending(NativeHitlPendingQuery(turn=case.gate.turn))
        assert page.references == ()

    asyncio.run(check())
    assert "NATIVE_HITL_CARD_TOO_LARGE" in NATIVE_HITL_FAILURE_GUIDANCE
