"""ADR-0020 補充 2026-12-26: a Teams card of a notice shows its result once it is decided somewhere else or expires. Signed
local HTTP into the real HITL and card notice routes and CAS; the relay is a mock transport, the Tables are offline
doubles. No Teams, Hosted or Azure."""

from datetime import timedelta
import json
import threading
from time import monotonic
from types import SimpleNamespace

import httpx
import pytest

from shared_context.errors import Problem
from shared_context.native_card_notice import CardNotice, NoticeMessage, message_key
from shared_context.native_card_update import PAUSE_SECONDS
from shared_context.native_hitl_api import install_native_hitl_routes
from shared_context.native_hitl_attention import approval_code
from shared_context.native_hitl_wire import ENABLED_ENV, NativeHitlClose, NativeHitlReview
from shared_context.native_question_notice import QuestionNotices
from shared_context.native_detached_executor import DetachedExecutor
from shared_context.native_teams_relay import TEXT
from relay_source import relay_source
from test_m3_auth import jwk_client, signing_key  # fixtures
from test_native_card_notice_send import REFERENCE, SAID, card, notify, report, sent_bodies, stored  # fixture
from test_native_hitl import change, hitl, post  # fixture
from test_native_hitl_allowed import authorize
from test_native_hitl_questions import TURN, answer, create_question
from test_native_hitl_detached import decide, detached as detached_command, raise_card


def sent(*messages, state="sent"):
    return lambda: httpx.Response(200, json={"state": state, **({"messages": list(messages)} if messages else {})})


@pytest.fixture
def cards(notify):
    c = notify
    c.live = c.app.state.native_hitl
    updates, c.pauses, c.taken = c.live.card_updates, [], 0
    updates.sleep = c.pauses.append

    def told():
        """The bodies sent to the relay to change a card since the last call, once the queue is empty."""
        updates.pool.submit(lambda: None).result(10)
        bodies = [body for body in sent_bodies(c) if body["kind"].endswith("_update")]
        c.taken, new = len(bodies), bodies[c.taken:]
        return new

    c.told = told
    return c


def background(c, n=1, message="teams-1"):
    pid = card(c, n)
    c.now += timedelta(seconds=60)
    c.answers.append(sent(message))
    assert report(c, pid).status_code == 202
    return pid


def detached(c, message="teams-1", **kwargs):
    c.answers.append(sent(message))
    return raise_card(c, **kwargs)[1]["pending_id"]


def kept(c):
    return [NoticeMessage.model_validate_json(json.dumps(record.payload)) for (_, key), record in c.records.data.items()
            if key.startswith("hm-")]


def view(c, pid):
    return c.service.read(c.owner, pid)


def choose(c, pid, choice):
    decide(c, {"pending_id": pid, "pending_digest": view(c, pid).approval.pending_digest}, choice)


def close(c, pid, status):
    command = NativeHitlClose(request_id="close-one", pending_id=pid, status=status,
                              pending_digest=view(c, pid).approval.pending_digest)
    assert post(c, "/observations", command, c.agent).status_code == 200


def run_by_a_rule(c, pid):
    """A rule the owner added meanwhile lets the waiting call run: no decision is ever saved on its card."""
    assert post(c, "/rules", change(c, "rule-one", text="Allow echo.", behavior="allow_automatically")).status_code == 200
    authorize(c, "tool-1", NativeHitlReview(
        rules_revision=0, matched_rule_ids=(c.service.rules(c.owner).rules[0].rule_id,), source="rules", outcome="allow"),
        action=view(c, pid).pending.command.action)


def pass_by(c):
    """The detached executor's minute pass over the open cards."""
    executor = object.__new__(DetachedExecutor)
    executor.hitl, executor.store, executor.run = c.live, c.live.store, lambda pid: None
    executor.tenant_id, executor.team_id, executor._over = c.agent.tenant_id, c.agent.team, set()
    executor.tick(lambda *_, **__: None, monotonic() + 60)


def expire(c, pid):
    c.now = view(c, pid).pending.expires_at
    pass_by(c)


@pytest.mark.parametrize("raised, change, state, text", [
    (background, lambda c, pid: choose(c, pid, "allow_once"), "allowed", None),
    (background, lambda c, pid: choose(c, pid, "allow_rule"), "allowed", None),
    (background, lambda c, pid: choose(c, pid, "deny"), "denied", "denied"),
    (detached, lambda c, pid: choose(c, pid, "allow_once"), "allowed", "detached_allowed_unrun"),
    (detached, lambda c, pid: choose(c, pid, "deny"), "denied", "denied"),
    (detached, expire, "expired", "expired"), (detached, lambda c, pid: c.live.end_detached(pid), "expired", "closed"),
    (background, lambda c, pid: close(c, pid, "interrupted"), "expired", "closed"),
    (background, run_by_a_rule, "handled", "handled")],
    ids=["allow", "rule", "deny", "detached-allow", "detached-deny", "detached-expired", "alert-ended", "turn-ended", "run-by-a-rule"])
def test_a_card_that_no_longer_waits_gets_its_result_in_teams_once(cards, raised, change, state, text):
    c = cards
    pid = raised(c)
    pass_by(c)
    assert c.told() == [] and [row.state for row in kept(c)] == ["open"]  # it still waits for the owner
    change(c, pid)
    [body] = c.told()
    saved = view(c, pid).pending.command
    assert body == {
        "kind": "card_update", "reference": REFERENCE, "message": "teams-1", "code": approval_code(pid), "state": state,
        "tool": "shell", "target": "助理的電腦", "arguments": saved.action.arguments,
        **({} if text is None else {"text": TEXT[text]})}
    assert c.calls[-1].headers["authorization"] == "Bearer api-managed-identity-token"
    relay = relay_source()
    taken = relay.NOTICE.validate_json(json.dumps(body))
    assert (taken.kind, taken.state, taken.text) == ("card_update", state, body.get("text"))
    c.live.card_updates.changed(pid)
    assert c.told() == [] and [row.state for row in kept(c)] == ["done"]


def test_every_card_of_one_notice_is_changed_on_its_own_message(cards):
    c = cards
    first, second = card(c, 1), card(c, 2)
    c.now += timedelta(seconds=60)
    c.answers.append(sent("teams-1", "teams-2"))
    report(c, first)
    order = [item["code"] for item in sent_bodies(c)[0]["cards"]]
    choose(c, second, "deny")
    [body] = c.told()
    assert body["code"] == approval_code(second) and body["message"] == f"teams-{order.index(body['code']) + 1}"
    choose(c, first, "allow_once")
    [body] = c.told()
    assert body["code"] == approval_code(first) and body["message"] == f"teams-{order.index(body['code']) + 1}"


@pytest.mark.parametrize("answer", [
    sent(state="failed"), lambda: httpx.Response(422, json={"error": "body"}), lambda: httpx.Response(503)],
    ids=["teams", "older-relay", "unreachable"])
def test_an_update_that_fails_is_tried_three_times_and_never_touches_the_decision(cards, answer):
    c = cards
    pid = background(c)
    c.answers += [answer] * 3
    choose(c, pid, "allow_once")  # 200, whatever the relay says
    assert len(c.told()) == 3 and c.pauses == [PAUSE_SECONDS] * 2
    assert [row.state for row in kept(c)] == ["gave_up"]
    assert view(c, pid).decision.choice == "allow_once" and stored(c, pid).state == "sent"
    c.live.card_updates.changed(pid)
    assert c.told() == []


def test_a_decision_is_answered_while_the_relay_still_hangs(cards):
    c = cards
    pid, release = background(c), threading.Event()
    c.answers.append(lambda: release.wait(10) and httpx.Response(200, json={"state": "sent"}))
    choose(c, pid, "deny")
    assert [row.state for row in kept(c)] == ["open"]
    release.set()
    assert len(c.told()) == 1 and [row.state for row in kept(c)] == ["done"]


def test_a_card_decided_while_its_notice_was_still_on_its_way_is_changed_right_after(cards):
    c = cards
    pid = card(c)
    c.now += timedelta(seconds=60)

    def decided_meanwhile():
        choose(c, pid, "deny")
        assert c.told() == []  # nobody knows yet where Teams has it
        return httpx.Response(200, json={"state": "sent", "messages": ["teams-1"]})

    c.answers.append(decided_meanwhile)
    report(c, pid)
    [body] = c.told()
    assert (body["message"], body["state"]) == ("teams-1", "denied")


def test_a_relay_that_answers_no_message_ids_leaves_the_notice_sent_and_the_card_as_it_was(cards):
    c = cards
    c.answers += [sent(), lambda: httpx.Response(200, json={"state": "sent", "messages": {"no": "list"}}),
                  sent(None), sent(7)]
    for n in range(1, 5):
        pid = raise_card(c, rid=f"alert-{n}")[1]["pending_id"]
        assert stored(c, pid).state == "sent"
        choose(c, pid, "deny")
    assert kept(c) == [] and c.told() == []


def test_an_api_from_before_still_reads_the_notice_row_and_never_the_new_one(cards):
    c = cards
    pid = background(c)
    [payload] = [record.payload for (_, key), record in c.records.data.items() if key.startswith("hn-")]
    assert set(payload) == set(CardNotice.model_fields) and stored(c, pid).state == "sent"


def test_a_decision_whose_first_answer_was_lost_still_changes_the_card(cards, monkeypatch):
    c = cards
    pid = background(c)
    transact = c.live.store.transact

    def lost(request, changes, **kwargs):
        value = transact(request, changes, **kwargs)
        if view(c, pid).status == "deny":
            raise Problem(503, "BEHAVIOR_COMMIT_UNKNOWN", "synthetic")
        return value

    monkeypatch.setattr(c.live.store, "transact", lost)
    with pytest.raises(AssertionError):
        choose(c, pid, "deny")
    [body] = c.told()
    assert body["state"] == "denied"


def test_an_expired_card_waiting_behind_a_slow_relay_is_queued_once(cards):
    c = cards
    slow, pid, release = background(c), detached(c, "teams-2"), threading.Event()
    c.answers.append(lambda: release.wait(10) and httpx.Response(200, json={"state": "sent"}))
    choose(c, slow, "deny")
    for card_id in (slow, pid, pid):
        expire(c, card_id)
    assert c.live.card_updates.pool._work_queue.qsize() == 2  # each card once: the clock saw both expired
    release.set()
    assert [body["message"] for body in c.told()] == ["teams-1", "teams-2"]


def test_a_card_that_cannot_be_read_is_logged_and_holds_up_no_other(cards, caplog):
    c = cards
    broken, pid = background(c), detached(c, "teams-2")
    c.records.data[(c.partition, message_key(broken))].payload["state"] = "unknown"
    for item in (broken, pid):
        choose(c, item, "deny")
    [body] = c.told()
    assert body["message"] == "teams-2" and "FA_CARD_UPDATE_DEFERRED card=" + broken[:8] in caplog.text


def test_a_registered_agents_own_service_changes_cards_through_the_owners(cards):
    """Its app decides on its own ``NativeHitlService`` (``/agents/<id>/native-hitl/v1/decisions``)."""
    c = cards
    app = SimpleNamespace(state=SimpleNamespace(), include_router=lambda router: None)
    peer = SimpleNamespace(runtime=c.composition.runtime, verifier=c.composition.verifier, _agent_message_owner=c.composition)
    install_native_hitl_routes(app, peer, environ={ENABLED_ENV: "1"})
    assert app.state.native_hitl.card_updates is c.live.card_updates is not None


@pytest.mark.parametrize("read", ["ok", "refused", "no room"])
def test_a_detached_card_says_which_alert_it_is_for_as_sent_and_as_changed(cards, read):
    c = cards

    def named(pid):
        if read == "refused":
            raise Problem(503, "FOUNDRY_INVOCATION_UNKNOWN", "offline")
        return "告警「cpu-high」："
    c.live.detached_executor = SimpleNamespace(named=named, allowed=lambda pid: None)
    said = SAID.model_copy(update={"purpose": "p" * 200}) if read == "no room" else SAID
    c.answers.append(sent("teams-1"))
    response = post(c, "/pending", detached_command(c).model_copy(update={"explanation": said}), c.agent)
    assert response.status_code == 200, response.text
    choose(c, response.json()["result"]["pending_id"], "deny")
    [changed] = c.told()
    [shown] = sent_bodies(c)[0]["cards"]
    purpose = ("告警「cpu-high」：" if read == "ok" else "") + said.purpose
    assert shown["explanation"] == changed["explanation"] == {"purpose": purpose, "reason": said.reason}


# A question's card (an alert's or a routine's ask_user, and an alert work's closing question).

QUESTION = "Which colour should the synthetic chart use?"
CLOSING = "查到原因了，可以結案嗎？"


@pytest.fixture
def questions(cards):
    c = cards
    gateway = SimpleNamespace(read=lambda owner, query: (SimpleNamespace(
        conversation_id="cid-one", state_profile=None, command=SimpleNamespace(content="整理新聞"),
        routine=SimpleNamespace(alert=None, executes=None)), None))
    notices = c.app.state.card_notices
    c.notices = QuestionNotices(c.live, c.records, relays=notices.relays, sender=notices.sender,
                                turns=lambda agent_id: (gateway, None))
    return c


def ask_in_turn(c, *relay_answer):
    """A scheduled turn's question."""
    c.answers.append(sent(*relay_answer))
    qid = create_question(c)[1]["question_id"]
    _, attempt = c.notices.report(c.agent, qid, c.now + timedelta(minutes=5))
    c.notices.deliver(c.agent, qid, attempt)
    return qid


def ask_to_close(c, *relay_answer):
    """An alert work's closing question, which no turn waits on."""
    c.answers.append(sent(*relay_answer))
    qid = c.live.ask_owner(TURN, "a" * 64, CLOSING, ("同意結案", "繼續查"))
    assert c.notices.announce(c.owner, qid) is True
    return qid


def reply_in_workbench(c, qid, text):
    created = {"question_id": qid, "question_digest": c.live.read_question(c.owner, qid).reference.question_digest}
    assert post(c, "/answers", answer(created, text)).status_code == 200


@pytest.mark.parametrize("raised, change, shown, state, text", [
    (ask_in_turn, lambda c, qid: reply_in_workbench(c, qid, "blue"), "排程「整理新聞」：" + QUESTION, "answered",
     "已送出你的回答：「blue」。"),
    (ask_to_close, lambda c, qid: reply_in_workbench(c, qid, "同意結案"), CLOSING, "answered",
     "已送出你的回答：「同意結案」。"),
    (ask_to_close, lambda c, qid: c.live.end_question(qid), CLOSING, "expired", TEXT["question_moved_on"])],
    ids=["turn", "closing", "moved-on"])
def test_a_question_that_no_longer_waits_says_so_on_its_teams_card_once(questions, raised, change, shown, state, text):
    c = questions
    qid = raised(c, "teams-1")
    assert c.told() == [] and [row.state for row in kept(c)] == ["open"]
    change(c, qid)
    [body] = c.told()
    assert body == {"kind": "question_update", "reference": REFERENCE, "message": "teams-1", "question": shown,
                    "state": state, "text": text}
    assert relay_source().NOTICE.validate_json(json.dumps(body)).kind == "question_update"
    c.live.end_question(qid) if raised is ask_to_close else c.live.card_updates.changed(qid, question=True)
    assert c.told() == [] and [row.state for row in kept(c)] == ["done"]


def test_a_question_answered_while_its_card_was_still_on_its_way_is_changed_right_after(questions):
    c = questions
    qid = c.live.ask_owner(TURN, "a" * 64, CLOSING, ("同意結案", "繼續查"))
    c.answers.append(lambda: reply_in_workbench(c, qid, "同意結案") or sent("teams-1")())
    c.notices.announce(c.owner, qid)
    assert [(body["message"], body["state"]) for body in c.told()] == [("teams-1", "answered")]


def test_a_relay_that_names_no_message_leaves_the_question_card_as_it_was_sent(questions):
    c = questions
    reply_in_workbench(c, ask_to_close(c), "同意結案")
    assert c.told() == [] and kept(c) == []
