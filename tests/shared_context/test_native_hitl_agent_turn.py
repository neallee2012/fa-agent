"""A same-Team Agent's handoff (Neal 2026-11-19) and a scheduled run with no owner append (Neal 2026-12-01) are
reviewed by the rules alone."""

import asyncio
import json

import pytest

from shared_context.behavior_native_turn_wire import NativeAgentOrigin, NativeTurnAddress
from shared_context.native_hitl_runtime import NativeAutoReview, NativeHitlRuntime
from test_m3_auth import jwk_client, signing_key
from test_native_hitl import change, hitl, post
from test_native_hitl_h2 import human_decide, model_sender, pending_view, permit, setup_gate, verdict
from test_native_routine_hitl import routine_gate


def _rules_only(case, hitl, outcome, takeover):
    """Rules already added; the offline model answers ``outcome`` naming every current rule."""
    ids = [rule.rule_id for rule in asyncio.run(case.client.rules()).rules]
    case.sender = model_sender([verdict(outcome, ids, takeover=takeover)])
    case.gate = NativeHitlRuntime(case.context, case.client, NativeAutoReview(case.sender),
                                  clock=lambda: hitl.now, poll_seconds=0.005, human_inputs=lambda: ())
    case.context.hitl = case.gate
    return case


def agent_gate(hitl, tmp_path, outcome="allow", *, takeover=False):
    case = setup_gate(hitl, tmp_path)
    address = NativeTurnAddress(agent_id="native-b", conversation_id="cid-b", request_id="rid-b")
    origin = NativeAgentOrigin(kind="agent_request", message_kind="request", message_id="msg-one", sender=address,
                               recipient_agent_id="native-a", root_id="root-one", root=address, hop=1)
    case.context.receipt = case.runtime.receipt = case.context.receipt.model_copy(update={"source": origin})
    return _rules_only(case, hitl, outcome, takeover)


def scheduled_gate(hitl, tmp_path, outcome="allow", *, takeover=False):
    return _rules_only(routine_gate(hitl, tmp_path), hitl, outcome, takeover)


ORIGINS = pytest.mark.parametrize("gate,origin", [(agent_gate, "team_agent"), (scheduled_gate, "routine")])


def add_rule(hitl, request_id, text, behavior):
    assert post(hitl, "/rules", change(hitl, request_id, text=text, behavior=behavior)).status_code == 200


def last_review(case):
    return case.gate.calls["call-one"].claim.record.hitl.reviews[-1]


@ORIGINS
def test_allow_rule_lets_a_rules_only_turn_run_without_a_card(hitl, tmp_path, gate, origin):
    add_rule(hitl, "allow-click", "Allow synthetic echo commands.", "allow_automatically")
    case = gate(hitl, tmp_path)

    async def check():
        assert await asyncio.wait_for(permit(case), 10) == (True, None)
        payload = json.loads(case.sender.observed[0]["input"][0]["content"])
        assert payload["verified_human_request"] is None and payload["request_origin"] == origin
        assert case.context.receipt.command.content not in case.sender.observed[0]["input"][0]["content"]
        assert last_review(case).source == "rules" and last_review(case).outcome == "allow"
        await case.gate.close()
    asyncio.run(check())


@ORIGINS
def test_rules_only_turn_without_a_matching_rule_asks(hitl, tmp_path, gate, origin):
    case = gate(hitl, tmp_path, "ask")

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        assert view.pending.command.review.outcome == "ask" and len(case.sender.observed) == 1
        human_decide(case, view, "deny")
        assert (await waiting)[0] is False
        await case.gate.close()
    asyncio.run(check())


@ORIGINS
@pytest.mark.parametrize("matched", ["none", "ask_first_only"])
def test_model_allow_without_a_matched_allow_rule_is_turned_into_ask(hitl, tmp_path, matched, gate, origin):
    if matched == "ask_first_only":
        add_rule(hitl, "ask-echo", "Ask before echo commands.", "ask_first")
    case = gate(hitl, tmp_path)

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        review = view.pending.command.review
        assert review.outcome == "ask" and not waiting.done()
        assert review.reason == ("reviewed" if matched == "none" else "ask_rule")
        human_decide(case, view, "deny")
        await waiting
        await case.gate.close()
    asyncio.run(check())


@ORIGINS
def test_ask_first_wins_over_allow_and_takeover_still_denies(hitl, tmp_path, gate, origin):
    add_rule(hitl, "allow-echo", "Allow echo commands.", "allow_automatically")
    add_rule(hitl, "ask-echo", "Ask before echo commands.", "ask_first")
    case = gate(hitl, tmp_path)

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        assert view.pending.command.review.reason == "ask_rule"
        human_decide(case, view, "deny")
        await waiting
        await case.gate.close()
    asyncio.run(check())
    taken = gate(hitl, tmp_path / "t", "deny", takeover=True)

    async def deny():
        assert await asyncio.wait_for(permit(taken), 10) == (False, "NATIVE_HITL_TAKEOVER")
        await taken.gate.close()
    asyncio.run(deny())


def test_no_human_words_and_no_rules_only_origin_asks_without_the_model(hitl, tmp_path):
    sender = model_sender([verdict("allow")])
    rules = asyncio.run(setup_gate(hitl, tmp_path).client.rules())
    review = asyncio.run(NativeAutoReview(sender)(None, rules, None))
    assert review.reason == "human_request_unavailable" and sender.observed == []
