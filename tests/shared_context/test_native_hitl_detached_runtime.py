"""ADR-0028 step 2, Hosted part one: with FA_NATIVE_HITL_DETACHED=1 an alert or scheduled turn leaves its approval card
behind (wait "detached") and goes on at once; the card outlives the turn, and closing the turn leaves it open."""

import asyncio
from datetime import timedelta

import pytest

from shared_context.native_hitl_runtime import NativeAutoReview, NativeHitlRuntime
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, DETACHED_ENV, NativeHitlPendingQuery
from test_m3_auth import jwk_client, signing_key
from test_native_hitl import change, hitl, post, proposal
from test_native_hitl_agent_turn import agent_gate
from test_native_hitl_h2 import human_decide, model_sender, pending_view, permit, setup_gate, verdict
from test_native_routine_hitl import routine_gate

REQUESTED = (False, "NATIVE_HITL_APPROVAL_REQUESTED")


@pytest.fixture
def detached(monkeypatch):
    monkeypatch.setenv(DETACHED_ENV, "1")
    monkeypatch.setenv(CARD_NOTICE_ENV, "1")


def mcp(case, call_id, url="https://example.invalid"):
    return {**case.packet, "tool_call_id": call_id, "tool_name": "browser_navigate", "arguments": {"url": url}}


def shell(case, call_id, command="echo synthetic"):
    return {**case.packet, "tool_call_id": call_id, "arguments": {"command": command}}


async def cards(case):
    page = await case.client.pending(NativeHitlPendingQuery(turn=case.gate.turn))
    return [await case.client.read(reference.pending_id) for reference in page.references]


def paths(case, suffix):
    return [path for method, path, _ in case.client.observed if method == "POST" and path.endswith(suffix)]


@pytest.mark.parametrize("kind", ["custom", "mcp"])
def test_an_unattended_call_gets_a_detached_card_at_once_and_the_card_outlives_the_turn(hitl, tmp_path, detached, kind):
    case = routine_gate(hitl, tmp_path)
    packet, options = ((shell(case, "call-one"), {}) if kind == "custom"
                       else (mcp(case, "call-one"), {"kind": "mcp", "server": "playwright"}))

    async def check():
        async with asyncio.timeout(5):
            assert await permit(case, packet, **options) == REQUESTED
        view = await pending_view(case)
        assert (view.pending.command.wait, view.status) == ("detached", "pending")
        hitl.now += timedelta(seconds=121)
        await case.gate.close()
        after = await case.client.read(view.approval.pending_id)
        assert after.turn_closed and after.status == "pending"

    asyncio.run(check())
    assert paths(case, "/observations") == [] and paths(case, "/card-notices") == []


@pytest.mark.parametrize("kind", ["custom", "mcp"])
def test_a_retry_of_the_same_action_in_the_turn_gets_the_same_card(hitl, tmp_path, detached, kind):
    case = routine_gate(hitl, tmp_path)
    call, options = (shell, {}) if kind == "custom" else (mcp, {"kind": "mcp", "server": "playwright"})

    async def check():
        async with asyncio.timeout(5):
            assert await permit(case, call(case, "call-one"), **options) == REQUESTED
            assert await permit(case, call(case, "call-two"), **options) == REQUESTED
            human_decide(case, (await cards(case))[0], "allow_once")
            # Allowed but unused, the card is still the one for this action; this turn still does not run it.
            assert await permit(case, call(case, "call-three"), **options) == REQUESTED
            assert await permit(case, call(case, "call-one"), **options) == (False, "NATIVE_HITL_ALREADY_AUTHORIZED")
        held = await cards(case)
        assert len(held) == 1 and held[0].pending.command.action.call.tool_call_id == "call-one"
        assert held[0].status == "allow"
        # Only the call that raised the card records it; a retry's own record never names another call's card.
        assert case.gate.calls["call-one"].claim.record.hitl.pending == held[0].approval
        assert case.gate.calls["call-two"].claim.record.hitl.pending is None
        await case.gate.close()
        assert (await case.client.read(held[0].approval.pending_id)).status == "allow"

    asyncio.run(check())
    assert paths(case, "/observations") == []


def test_another_action_in_the_same_turn_gets_its_own_card(hitl, tmp_path, detached):
    case = routine_gate(hitl, tmp_path)

    async def check():
        async with asyncio.timeout(5):
            assert await permit(case, shell(case, "call-one")) == REQUESTED
            assert await permit(case, shell(case, "call-two", "echo other")) == REQUESTED
        assert [view.pending.command.action.arguments for view in await cards(case)] == [
            {"command": "echo synthetic"}, {"command": "echo other"}]
        await case.gate.close()

    asyncio.run(check())


def test_a_card_raised_only_when_the_tool_runs_is_detached_too(hitl, tmp_path, detached):
    """Allowed by a rule at the permission callback, then the rule is gone before ``invoke``: the card is raised there."""
    assert post(hitl, "/rules", change(hitl, "allow", text="Allow synthetic echo commands.",
                                       behavior="allow_automatically")).status_code == 200
    rule_id = hitl.service.rules(hitl.owner).rules[0].rule_id
    case = routine_gate(hitl, tmp_path)
    case.sender = model_sender([verdict("allow", [rule_id]), verdict("ask")])
    case.gate = case.context.hitl = NativeHitlRuntime(
        case.context, case.client, NativeAutoReview(case.sender), clock=lambda: hitl.now, poll_seconds=0.005,
        human_inputs=lambda: ())
    packet = shell(case, "call-one")

    async def check():
        async with asyncio.timeout(5):
            assert await permit(case, packet) == (True, None)
            assert post(hitl, "/rules", change(hitl, "drop", "delete", rule_id=rule_id)).status_code == 200
            for attempt in range(2):
                with pytest.raises(Exception) as refused:
                    await case.gate.invoke(packet, lambda _: pytest.fail("ran in the turn that raised the card"))
                assert getattr(refused.value, "public_code", "") == "NATIVE_HITL_APPROVAL_REQUESTED"
                if attempt == 0:
                    human_decide(case, await pending_view(case), "allow_once")
        view = await pending_view(case)
        assert (view.pending.command.wait, view.status) == ("detached", "allow")
        await case.gate.close()
        assert (await case.client.read(view.approval.pending_id)).status == "allow"

    asyncio.run(check())
    assert paths(case, "/observations") == [] and paths(case, "/authorize") == []


def background_card(hitl, case, call_id="call-background"):
    response = post(hitl, "/pending", proposal(
        hitl, rid=case.context.receipt.request_id, call_id=call_id, request_id="pending-" + call_id), hitl.agent)
    assert response.status_code == 200, response.text
    return response.json()["result"]["pending_id"]


@pytest.mark.parametrize("close", ["finish_turn", "interrupt_handed_off"])
def test_closing_the_turn_skips_its_detached_card_and_still_closes_the_others(hitl, tmp_path, detached, close):
    case = routine_gate(hitl, tmp_path)

    async def check():
        async with asyncio.timeout(5):
            assert await permit(case, shell(case, "call-one")) == REQUESTED
        # Listed first, so a close loop that stopped at the detached card would leave the background card open.
        detached_id = (await cards(case))[0].approval.pending_id
        background_id = background_card(hitl, case)
        if close == "finish_turn":
            await NativeHitlRuntime.finish_turn(case.client, case.runtime, case.context.receipt)
        else:
            await NativeHitlRuntime.interrupt_handed_off(case.client, case.context.receipt)
        assert (await case.client.read(detached_id)).status == "pending"
        assert (await case.client.read(background_id)).status == "interrupted"

    asyncio.run(check())


def unattended_routine(hitl, tmp_path):
    return routine_gate(hitl, tmp_path), "background"


def human(hitl, tmp_path):
    return setup_gate(hitl, tmp_path), "interactive"


def agent(hitl, tmp_path):
    return agent_gate(hitl, tmp_path, "ask"), "background"


@pytest.mark.parametrize("flag,make", [("0", unattended_routine), ("1", human), ("1", agent)])
def test_other_turns_and_the_flag_off_still_wait_for_the_owner(hitl, tmp_path, monkeypatch, flag, make):
    monkeypatch.setenv(DETACHED_ENV, flag)
    case, wait = make(hitl, tmp_path)

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        assert view.pending.command.wait == wait and not waiting.done()
        human_decide(case, view, "allow_once")
        assert await asyncio.wait_for(waiting, 5) == (True, None)
        await case.gate.close()

    asyncio.run(check())
