"""ADR-0020 補充 (Neal 2026-12-06): an alert or scheduled turn's ask_user question goes to the owner's Teams, the owner
answers on the card, and the turn waits for that at most FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS. Signed local HTTP into
the real HITL routes and CAS; the Team data Table, the behavior Table, the relay's HTTP, the managed identity token and
the review model are offline doubles. No Teams, relay or Azure."""

import asyncio
from datetime import timedelta
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from conftest import TENANT, InMemoryRepository
from shared_context import native_question_notice
from shared_context.errors import Problem
from shared_context.native_hitl_runtime import NativeHitlClient
from shared_context.native_hitl_wire import (
    CARD_NOTICE_ENV, NATIVE_HITL_PREFIX, UNATTENDED_ASK_ENV, NativeHitlAnswer, NativeHitlEnd,
    NativeHitlPendingQuery, NativeHitlQuestionReadback,
)
from shared_context.native_question_notice import (
    QuestionNotice, install_question_notice_routes, question_notice_key,
)
from shared_context.native_responses_wire import NATIVE_RESPONSES_PROFILE
from shared_context.native_teams_reach import RelayReference, TeamsReach, reach_key
from shared_context.native_teams_relay import (
    AGENTS_ENV, ANSWERS_PATH, CHAT_PARTITION, ENABLED_ENV, Chat, RelayAnswer, RelayReply, TeamsRelay,
    install_teams_relay_routes,
)
from test_m3_auth import HUMAN_OID, jwk_client, signing_key
from test_native_card_notice_send import OTHER_RELAY, REFERENCE, RELAY, URL, Token, environ
from test_native_hitl import hitl, post
from test_native_hitl_h2 import SID
from test_native_hitl_questions import TURN, answer, ask, create_question, page, read_question
from test_native_routine_hitl import routine_gate

PATH = NATIVE_HITL_PREFIX + "/question-notices"
ANSWERED = RelayReply(state="done", text="已送出你的回答，助理會接著做。", card="answered", card_only=True)
EXPIRED = RelayReply(state="failed", text="這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。", card="expired", card_only=True)
GONE = RelayReply(state="failed", text="找不到這張卡對應的問題，請到工作台查看。")


def receipt(c, rid):
    """Hosted's receipt of the asking turn: TURN's conversation, or one of its own for another question's turn."""
    return SimpleNamespace(conversation_id={"rid-one": "cid-one"}.get(rid, "cid-" + rid), state_profile=c.lane,
                           routine=c.routine, command=SimpleNamespace(content="每天早上\n整理新聞"))


def install(c, env, *, reach=True):
    c.records, c.token, c.calls, c.answers = InMemoryRepository(), Token(), [], []
    gateway = SimpleNamespace(read=lambda owner, query: (receipt(c, query.request_id), None))

    def relay(request):
        c.calls.append(json.loads(request.content))
        return c.answers.pop(0)() if c.answers else httpx.Response(200, json={"state": "sent"})

    service = c.app.state.native_hitl
    scope = service.resolve_agent
    # The Team registry's scope carries the owner oid; the shared fixture's stand-in leaves it out.
    service.resolve_agent = lambda agent_id: SimpleNamespace(**vars(scope(agent_id)), human_oid=HUMAN_OID)
    c.lane, c.routine = NATIVE_RESPONSES_PROFILE, None
    install_question_notice_routes(c.app, c.composition, environ=env, records=c.records, credential=c.token,
                                   relay_transport=httpx.MockTransport(relay), turns=lambda agent_id: (gateway, None))
    c.partition = CHAT_PARTITION.format(tenant=c.agent.tenant_id, team=c.agent.team)
    if reach:
        TeamsReach(c.records, c.partition, "native-a", reach_key(RELAY, "native-a", HUMAN_OID)).remember(
            RelayReference.model_validate(REFERENCE), 1)
    return c


@pytest.fixture
def asked(hitl):
    return install(hitl, environ())


def report(c, qid, seconds=300, principal=None):
    return c.client.post(PATH, json={"question_id": qid, "answer_by": (c.now + timedelta(seconds=seconds)).isoformat()},
                         headers=c.headers(c.agent if principal is None else principal))


def stored(c, qid):
    record = c.records.data.get((c.partition, question_notice_key(qid)))
    return None if record is None else QuestionNotice.model_validate_json(json.dumps(record.payload))


def question(c, **kwargs):
    return create_question(c, **kwargs)[1]["question_id"]


def test_off_by_default_and_on_only_with_its_dependencies(hitl):
    for env in ({}, {CARD_NOTICE_ENV: "0"}):
        app = FastAPI()
        install_question_notice_routes(app, object(), environ=env)
        assert not any(getattr(route, "path", None) == PATH for route in app.routes)
    with pytest.raises(ValueError, match="FA_NATIVE_HITL_ENABLED"):
        install_question_notice_routes(FastAPI(), hitl.composition, environ={CARD_NOTICE_ENV: "1"},
                                       records=InMemoryRepository())


def test_a_report_wakes_the_relay_once_with_the_question_and_its_answer_by_never_moves(asked):
    c = asked
    qid = question(c)
    response = report(c, qid)
    assert (response.status_code, response.json()) == (202, {"state": "sending"})
    key = question_notice_key(qid)
    assert c.calls == [{"kind": "question", "reference": REFERENCE, "notice": key,
                        "question": "Which colour should the synthetic chart use?", "choices": ["red", "blue"],
                        "allow_freeform": True, "minutes_left": 5}]
    row = stored(c, qid)
    assert (row.state, row.attempts, row.relay_oid, row.answer_by) == ("sent", 1, RELAY, c.now + timedelta(seconds=300))
    c.now += timedelta(seconds=30)
    assert report(c, qid, seconds=270).json() == {"state": "sent"}
    assert report(c, qid, seconds=500).json() == {"state": "sent"}
    assert len(c.calls) == 1 and stored(c, qid).answer_by == row.answer_by


QUESTION = "Which colour should the synthetic chart use?"


def works_on(alert=None, executes=None):
    return SimpleNamespace(alert=alert, executes=executes, trigger_data={"essentials": {"alertRule": "cpu-high"}})


@pytest.mark.parametrize("routine,name", [
    (works_on(alert="alert"), "告警「cpu-high」："),
    (works_on(), "排程「每天早上 整理新聞」："),
    (works_on(alert="alert", executes="card"), "告警「cpu-high」："),
    (works_on(executes="card"), "你允許的那一步："),  # its message is FA's instruction to carry out the card
])
def test_the_card_names_the_alert_or_schedule_the_question_is_about(asked, routine, name):
    asked.routine = routine
    assert report(asked, question(asked)).status_code == 202
    assert asked.calls[0]["question"] == name + QUESTION


def test_a_name_that_leaves_the_question_no_room_is_left_out(asked):
    asked.routine = works_on()
    command = ask(asked)
    longest = command.question.model_copy(update={"question": "Q" * 1_995})
    command = command.model_copy(update={"question": longest, "question_digest": longest.sha256})
    qid = post(asked, "/questions", command, asked.agent).json()["result"]["question_id"]
    assert report(asked, qid).status_code == 202
    assert asked.calls[0]["question"] == "Q" * 1_995


@pytest.mark.parametrize("read", ["refused", "slow"])
def test_an_asking_turn_that_cannot_be_read_in_time_costs_the_card_only_its_name(asked, monkeypatch, read):
    c = asked
    c.routine, whole, sent = works_on(), receipt, threading.Event()

    def unread(c, rid):
        if read == "refused":
            raise Problem(503, "FOUNDRY_INVOCATION_UNKNOWN", "offline")
        assert sent.wait(30)  # answers only once the card is out
        return whole(c, rid)

    monkeypatch.setitem(globals(), "receipt", unread)
    monkeypatch.setattr(native_question_notice, "NAME_SECONDS", 0.05)
    c.answers = [lambda: sent.set() or httpx.Response(200, json={"state": "sent"})]
    qid = question(c)
    assert report(c, qid).status_code == 202
    assert c.calls[0]["question"] == QUESTION and stored(c, qid).state == "sent"
    chat = Chat.in_partition(c.records, c.partition, "native-a", RELAY, REFERENCE["conversation"]["id"])
    assert chat.followed()[0] == (None if read == "refused" else "cid-one")


def test_a_slow_token_and_a_stuck_name_read_together_still_send_the_card(asked, monkeypatch):
    """The wait for the name ends NAME_SECONDS after the read began, not after the token: 21 + 10 s would cost the claim."""
    c, get_token = asked, asked.token.get_token

    def late(*scopes):
        c.now += timedelta(seconds=21)
        return get_token(*scopes)

    def stuck(timeout=None):
        if timeout is None:
            raise Problem(503, "FOUNDRY_INVOCATION_UNKNOWN", "offline")
        c.now += timedelta(seconds=max(timeout, 0))
        raise TimeoutError

    c.token.get_token = late
    monkeypatch.setattr(native_question_notice, "time", SimpleNamespace(monotonic=lambda: c.now.timestamp()))
    monkeypatch.setattr(native_question_notice, "_ASKING", SimpleNamespace(
        submit=lambda *_: SimpleNamespace(result=stuck)))
    qid = question(c)
    assert report(c, qid).status_code == 202
    assert [call["question"] for call in c.calls] == [QUESTION] and stored(c, qid).state == "sent"


def test_a_name_read_too_slowly_leaves_the_card_to_the_next_claim(asked, monkeypatch):
    """The lease is checked after the wait: a card sent with less than RELAY_BUDGET of it left could be sent twice."""
    c, whole = asked, receipt

    def slow(c, rid):
        c.now += timedelta(seconds=31)
        return whole(c, rid)

    monkeypatch.setitem(globals(), "receipt", slow)
    qid = question(c)
    assert report(c, qid).status_code == 202
    assert c.calls == [] and stored(c, qid).state == "sending"


def test_answer_by_is_clamped_to_the_question_expiry_and_must_be_in_the_future(asked):
    c = asked
    qid = question(c)
    for seconds in (0, -5):
        response = report(c, qid, seconds=seconds)
        assert (response.status_code, response.json()["error"]["code"]) == (422, "QUESTION_NOTICE_INVALID")
    assert stored(c, qid) is None and c.calls == []
    assert report(c, qid, seconds=7200).status_code == 202
    assert stored(c, qid).answer_by == c.now + timedelta(seconds=600)
    assert c.calls[0]["minutes_left"] == 10


@pytest.mark.parametrize("case,status,code", [
    ("another_agent", 403, "NATIVE_HITL_SCOPE_DENIED"),
    ("another_team", 403, "NATIVE_HITL_SCOPE_DENIED"),
    ("owner", 403, "NATIVE_HITL_AGENT_ONLY"),
    ("interactive", 409, "QUESTION_NOTICE_NOT_BACKGROUND"),
    ("expired", 410, "NATIVE_HITL_EXPIRED"),
    ("answered", 409, "NATIVE_HITL_STATE_CONFLICT"),
    ("closed", 409, "NATIVE_HITL_STATE_CONFLICT"),
    ("unknown", 404, "NATIVE_HITL_NOT_FOUND"),
])
def test_only_the_waiting_agent_of_a_live_background_question_can_report_it(asked, case, status, code):
    c = asked
    principal = {"another_agent": c.other_agent, "another_team": c.other_team, "owner": c.owner}.get(case, c.agent)
    if case == "interactive":
        command = ask(c).model_copy(update={"wait": "interactive"})
        qid = post(c, "/questions", command, c.agent).json()["result"]["question_id"]
    else:
        command, created = create_question(c)
        qid = "0" * 64 if case == "unknown" else created["question_id"]
        if case == "answered":
            assert post(c, "/answers", answer(created)).status_code == 200
        if case == "closed":
            assert post(c, "/end", NativeHitlEnd(request_id="end-one", turn=TURN), c.agent).status_code == 200
    if case == "expired":
        c.now += timedelta(seconds=601)
    response = report(c, qid, seconds=60, principal=principal)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert c.calls == [] and not any(key.startswith("qn-") for _, key in c.records.data)


@pytest.mark.parametrize("case", ["map_unset", "no_reach"])
def test_without_a_relay_or_an_address_the_report_gives_up_at_once(hitl, case):
    c = install(hitl, environ() if case == "no_reach" else {CARD_NOTICE_ENV: "1"}, reach=False)
    qid = question(c)
    assert report(c, qid).json() == {"state": "gave_up", "reason": "no_reference"}
    assert stored(c, qid).model_dump(include={"state", "attempts", "reason"}) == {
        "state": "gave_up", "attempts": 0, "reason": "no_reference"}
    assert c.calls == [] and c.token.scopes == []


def test_blocked_is_final_and_an_unknown_outcome_waits_for_its_lease(asked):
    c = asked
    qid = question(c)
    c.answers = [lambda: httpx.Response(502, json={"state": "failed"})]
    assert report(c, qid).json() == {"state": "sending"}
    c.now += timedelta(seconds=30)
    assert report(c, qid).json() == {"state": "sending"}
    assert len(c.calls) == 1
    c.now += timedelta(seconds=91)
    c.answers = [lambda: httpx.Response(200, json={"state": "blocked"})]
    assert report(c, qid).json() == {"state": "sending"}
    assert len(c.calls) == 2
    assert report(c, qid).json() == {"state": "gave_up", "reason": "blocked"}
    assert stored(c, qid).attempts == 2 and len(c.calls) == 2


def test_a_token_that_arrives_at_answer_by_sends_no_card(asked):
    c = asked
    qid = question(c)
    get_token = c.token.get_token

    def slow(scope):
        c.now += timedelta(seconds=300)
        return get_token(scope)

    c.token.get_token = slow
    assert report(c, qid).json() == {"state": "sending"}
    assert c.token.scopes and c.calls == [] and stored(c, qid).state == "sending"


def test_a_question_with_no_choice_and_no_own_reply_gives_up_at_once(asked):
    c = asked
    qid = question(c, choices=(), freeform=False)
    assert report(c, qid).json() == {"state": "gave_up", "reason": "failed"}
    assert stored(c, qid).attempts == 0 and c.calls == [] and c.token.scopes == []


# The press on the card: /teams-relay/v1/answers.


def relay(c, relay_oid=RELAY, one_card=False, follow=None):
    service = TeamsRelay(c.composition, {RELAY: "native-a", OTHER_RELAY: "native-a"}, c.records,
                         hitl=c.app.state.native_hitl, card_notice=True)
    if follow is not None:
        service.follow, service._follow_turn = True, lambda *turn: follow.append(turn[-1])
    service._scope = lambda agent_id: SimpleNamespace(tenant_id=TENANT, team_id=c.agent.team, human_oid=HUMAN_OID)
    return lambda pick="2", text=None, **extra: service.answer(relay_oid, RelayAnswer(**{
        "activity_id": "act-1", "chat_id": "a:personal", "user_oid": HUMAN_OID, "notice": c.notice, "pick": pick,
        **({} if text is None else {"text": text}), **extra}), one_card=one_card)


@pytest.fixture
def sent(asked):
    c = asked
    c.qid = question(c)
    assert report(c, c.qid).json() == {"state": "sending"} and stored(c, c.qid).state == "sent"
    c.notice = question_notice_key(c.qid)
    return c


def saved(c):
    return NativeHitlQuestionReadback.model_validate_json(read_question(c, c.qid).content).answer


def answered_before(answer):
    """Neal 2026-12-25: a press on a question already answered says what the answer was."""
    return RelayReply(state="failed", text=f"你之前已經回答過這個問題了，這次沒有再送出。當時的回答：「{answer}」。",
                      card="handled", card_only=True)


def test_the_owner_s_press_is_written_once_as_the_owner_s_answer(sent):
    c = sent
    press = relay(c)
    assert press() == ANSWERED
    first = saved(c)
    assert (first.answer, first.was_freeform) == ("blue", False)
    assert press() == ANSWERED
    assert saved(c) == first
    assert press("1") == answered_before("blue")
    assert press("other", "my own words") == answered_before("blue")
    assert saved(c) == first
    assert c.app.state.native_hitl.rules(c.owner).revision == 0
    # Once its turn has ended a repeat still reads the saved answer; it is never told the card expired.
    assert post(c, "/end", NativeHitlEnd(request_id="end-one", turn=TURN), c.agent).status_code == 200
    assert press() == ANSWERED and press("1") == answered_before("blue")


def test_an_own_reply_is_written_stripped_and_only_where_the_question_allows_one(sent):
    c = sent
    assert relay(c)("other", "  Use teal  ") == ANSWERED
    assert (saved(c).answer, saved(c).was_freeform) == ("Use teal", True)
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", freeform=False)
    assert report(c, c.qid).status_code == 202
    c.notice = question_notice_key(c.qid)
    with pytest.raises(Problem) as refused:
        relay(c)("other", "Use teal")
    assert refused.value.body["error"]["code"] == "TEAMS_ANSWER_INVALID" and saved(c) is None


@pytest.mark.parametrize("pick,text,shown", [
    ("2", None, "blue"), ("other", "改用\n  {answer}\u202e", "改用 {answer}\\u202e"),
    ("other", "長" * 201, "長" * 199 + "…")])
def test_a_card_that_says_it_all_says_which_answer_was_sent_on_one_short_line(sent, pick, text, shown):
    """Neal 2026-12-25: the pressed card showed only that some answer was sent."""
    press = relay(sent, one_card=True)
    answered = ANSWERED.model_copy(update={"text": f"已送出你的回答：「{shown}」，助理會接著做。"})
    assert press(pick, text) == answered and press("1") == answered_before(shown)


@pytest.mark.parametrize("pick,text", [("3", None), ("10", None), ("other", "   ")])
def test_a_press_that_names_no_choice_of_the_question_is_refused(sent, pick, text):
    c = sent
    with pytest.raises(Problem) as refused:
        relay(c)(pick, text)
    assert refused.value.body["error"]["code"] == "TEAMS_ANSWER_INVALID" and saved(c) is None


@pytest.mark.parametrize("pick,text", [("1", "red"), ("other", None), ("11", None), ("0", None)])
def test_a_choice_is_named_by_its_number_alone_and_only_an_own_reply_carries_text(sent, pick, text):
    c = sent
    with pytest.raises(ValueError):
        relay(c)(pick, text)
    assert saved(c) is None


def test_a_press_at_answer_by_is_expired_and_writes_nothing(sent):
    c = sent
    c.now += timedelta(seconds=300)
    assert relay(c)() == EXPIRED and saved(c) is None


def test_a_press_after_the_turn_closed_unanswered_is_expired_and_writes_nothing(sent):
    c = sent
    assert post(c, "/end", NativeHitlEnd(request_id="end-one", turn=TURN), c.agent).status_code == 200
    assert relay(c)() == EXPIRED and saved(c) is None


def test_only_the_owner_through_the_relay_that_sent_the_notice_can_answer(sent):
    c = sent
    assert relay(c)(user_oid="eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee") == RelayReply(
        state="refused", text="這個助理只回應它的主人。")
    assert relay(c, OTHER_RELAY)() == GONE
    c.notice = question_notice_key("f" * 64)
    assert relay(c)() == GONE
    assert saved(c) is None


def test_a_notice_that_was_never_sent_takes_no_answer(hitl):
    c = install(hitl, environ(), reach=False)
    c.qid = question(c)
    assert report(c, c.qid).json()["state"] == "gave_up"
    c.notice = question_notice_key(c.qid)
    assert relay(c)() == GONE and saved(c) is None


def test_the_answers_route_is_installed_only_with_card_notices():
    composition = SimpleNamespace(runtime=SimpleNamespace(work_policy=object()), verifier=SimpleNamespace(tokens=None))
    relays = {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: "native-a"})}
    for env, installed in ((relays, False), ({**relays, CARD_NOTICE_ENV: "1"}, True)):
        app = FastAPI()
        install_teams_relay_routes(app, composition, environ=env, records=InMemoryRepository())
        assert any(getattr(route, "path", None) == ANSWERS_PATH for route in app.routes) is installed


# Hosted: the routine turn's ask_user asks Teams and waits at most the configured time.


def unattended_gate(c, tmp_path, monkeypatch, *, seconds="300", answer=None, routine=True):
    monkeypatch.setenv(CARD_NOTICE_ENV, "1")
    if seconds is not None:
        monkeypatch.setenv(UNATTENDED_ASK_ENV, seconds)
    else:
        monkeypatch.delenv(UNATTENDED_ASK_ENV, raising=False)
    if routine:
        case = routine_gate(c, tmp_path)
    else:
        from test_native_hitl_h2 import setup_gate
        case = setup_gate(c, tmp_path)
    case.gate.slow_poll_seconds = 0.005
    case.reports = []

    def api(request):
        if request.url.path.endswith("/question-notices"):
            case.reports.append(json.loads(request.content))
            if answer is not None:
                return answer()
        result = c.client.request(request.method, request.url.path, content=request.content, headers=request.headers)
        return httpx.Response(result.status_code, content=result.content, headers=result.headers)

    case.gate.client = NativeHitlClient("https://api.offline.invalid", lambda: c.headers(c.agent)["Authorization"][7:],
                                        transport=httpx.MockTransport(api))
    return case


async def until(predicate):
    async with asyncio.timeout(10):
        while not (value := predicate()):
            await asyncio.sleep(0.005)
    return value


def ask_user(case):
    return asyncio.create_task(case.gate.user_input(
        {"question": "Which colour?", "choices": ["red", "blue"], "allowFreeform": True}, {"session_id": SID}))


async def unattended(waiting):
    async with asyncio.timeout(10):
        with pytest.raises(Problem) as refused:
            await waiting
    return refused.value.body["error"]["code"]


def test_an_unattended_question_reaches_teams_and_returns_the_owner_s_answer(asked, tmp_path, monkeypatch):
    c = asked
    case = unattended_gate(c, tmp_path, monkeypatch)

    async def check():
        waiting = ask_user(case)
        await until(lambda: c.calls)
        qid = case.reports[0]["question_id"]
        assert case.reports == [{"question_id": qid, "answer_by": (c.now + timedelta(seconds=300)).isoformat()}]
        assert c.calls[0]["question"] == "Which colour?" and not waiting.done()
        c.qid, c.notice = qid, question_notice_key(qid)
        c.now += timedelta(seconds=299)
        assert relay(c)() == ANSWERED
        assert await waiting == {"answer": "blue", "wasFreeform": False}
        assert len(case.reports) == 1  # "sent" ends the reports
        await case.gate.close()

    asyncio.run(check())


def test_no_answer_by_answer_by_ends_the_wait_as_unattended(asked, tmp_path, monkeypatch):
    c = asked
    case = unattended_gate(c, tmp_path, monkeypatch, seconds="120")

    async def check():
        waiting = ask_user(case)
        await until(lambda: c.calls)
        assert case.reports[0]["answer_by"] == (c.now + timedelta(seconds=120)).isoformat()
        c.now += timedelta(seconds=119)
        await asyncio.sleep(0.05)
        assert not waiting.done()
        c.now += timedelta(seconds=1)
        assert await unattended(waiting) == "NATIVE_HITL_UNATTENDED"
        # The question stays as saved, unanswered; the late press is told it expired.
        c.qid = case.reports[0]["question_id"]
        c.notice = question_notice_key(c.qid)
        assert relay(c)() == EXPIRED and saved(c) is None
        await case.gate.close()

    asyncio.run(check())


def test_no_one_to_answer_ends_the_wait_at_once(hitl, tmp_path, monkeypatch):
    c = install(hitl, environ(), reach=False)
    case = unattended_gate(c, tmp_path, monkeypatch)

    async def check():
        assert await unattended(ask_user(case)) == "NATIVE_HITL_UNATTENDED"
        assert len(case.reports) == 1 and c.calls == []
        assert len(page(c, case.gate.turn)["references"]) == 1
        await case.gate.close()

    asyncio.run(check())


@pytest.mark.parametrize("answer,retried", [
    (lambda: httpx.Response(404, json={"error": {"code": "NOT_FOUND"}}), False),
    (lambda: httpx.Response(409, json={"error": {"code": "QUESTION_NOTICE_NOT_BACKGROUND"}}), False),
    (lambda: httpx.Response(202, json={"state": "gave_up", "reason": "blocked"}), False),
    (lambda: httpx.Response(500, json={"error": {"code": "OFFLINE"}}), True),
    (lambda: httpx.Response(412, json={"error": {"code": "BEHAVIOR_CONFLICT"}}), True),
    (lambda: httpx.Response(429, json={"error": {"code": "THROTTLED"}}), True),
    (lambda: (_ for _ in ()).throw(httpx.ConnectError("offline")), True),
    (lambda: httpx.Response(202, json={"unexpected": True}), True),
])
def test_a_refused_report_ends_the_wait_and_an_unsettled_one_is_sent_again(asked, tmp_path, monkeypatch, answer,
                                                                           retried):
    c = asked
    case = unattended_gate(c, tmp_path, monkeypatch, answer=answer)

    async def check():
        waiting = ask_user(case)
        await until(lambda: case.reports)
        if not retried:
            assert await unattended(waiting) == "NATIVE_HITL_UNATTENDED"
        else:
            c.now += timedelta(seconds=29)
            await asyncio.sleep(0.05)
            assert len(case.reports) == 1
            c.now += timedelta(seconds=1)
            await until(lambda: len(case.reports) == 2)
            assert case.reports[1] == case.reports[0]
            c.now += timedelta(seconds=270)
            assert await unattended(waiting) == "NATIVE_HITL_UNATTENDED"
        await case.gate.close()

    asyncio.run(check())


def test_an_answer_saved_between_a_read_and_the_next_report_is_returned(asked, tmp_path, monkeypatch):
    """The owner answers (workbench or Teams) after Hosted's last read; the report then sees a question that no longer
    waits (409 NATIVE_HITL_STATE_CONFLICT). That only ends the reports: the next read returns the answer."""
    c = asked

    def answer_then_report():
        if len(case.reports) == 1:
            return httpx.Response(500, json={"error": {"code": "OFFLINE"}})
        qid = case.reports[-1]["question_id"]
        view = NativeHitlQuestionReadback.model_validate_json(read_question(c, qid).content)
        assert post(c, "/answers", NativeHitlAnswer(
            request_id="answer-one", question_id=qid, question_digest=view.reference.question_digest, answer="blue",
            was_freeform=False)).status_code == 200
        result = c.client.post(PATH, json=case.reports[-1], headers=c.headers(c.agent))
        assert result.json()["error"]["code"] == "NATIVE_HITL_STATE_CONFLICT"
        return httpx.Response(result.status_code, content=result.content, headers=result.headers)

    case = unattended_gate(c, tmp_path, monkeypatch, answer=answer_then_report)

    async def check():
        waiting = ask_user(case)
        await until(lambda: case.reports)
        c.now += timedelta(seconds=30)
        assert await asyncio.wait_for(waiting, 10) == {"answer": "blue", "wasFreeform": False}
        assert len(case.reports) == 2
        await case.gate.close()

    asyncio.run(check())


@pytest.mark.parametrize("status,code", [(409, "NATIVE_HITL_STATE_CONFLICT"), (409, "NATIVE_HITL_TURN_CLOSED"),
                                         (410, "NATIVE_HITL_EXPIRED")])
def test_a_report_refused_as_no_longer_waiting_stops_reporting_and_the_read_decides(asked, tmp_path, monkeypatch,
                                                                                    status, code):
    c = asked
    case = unattended_gate(c, tmp_path, monkeypatch, answer=lambda: httpx.Response(status, json={"error": {"code": code}}))

    async def check():
        waiting = ask_user(case)
        await until(lambda: case.reports)
        c.now += timedelta(seconds=60)
        await asyncio.sleep(0.05)
        assert not waiting.done() and len(case.reports) == 1
        c.now += timedelta(seconds=240)
        assert await unattended(waiting) == "NATIVE_HITL_UNATTENDED"
        assert len(case.reports) == 1
        await case.gate.close()

    asyncio.run(check())


@pytest.mark.parametrize("seconds", [None, "0", "3601", "five", "-1", " 300"])
def test_unset_zero_or_an_invalid_ask_time_refuses_at_once_and_saves_nothing(asked, tmp_path, monkeypatch, seconds):
    c = asked
    case = unattended_gate(c, tmp_path, monkeypatch, seconds=seconds)

    async def check():
        async with asyncio.timeout(1):
            assert await unattended(ask_user(case)) == "NATIVE_HITL_UNATTENDED"
        assert case.reports == [] and page(c, case.gate.turn)["references"] == []
        await case.gate.close()

    asyncio.run(check())


@pytest.mark.parametrize("origin", ["person", "relay"])
def test_a_person_s_or_another_agent_s_turn_still_asks_only_in_the_workbench(asked, tmp_path, monkeypatch, origin):
    c = asked
    case = unattended_gate(c, tmp_path, monkeypatch, routine=False)
    if origin == "relay":
        case.context.receipt = case.context.receipt.model_copy(update={"source": object()})
        from shared_context.native_hitl_runtime import NativeHitlRuntime
        case.gate = NativeHitlRuntime(case.context, case.gate.client, case.gate.reviewer, clock=case.gate.clock,
                                      poll_seconds=0.005)

    async def check():
        waiting = ask_user(case)
        await until(lambda: page(c, case.gate.turn)["attention"])
        c.now += timedelta(seconds=301)
        await asyncio.sleep(0.05)
        assert not waiting.done() and case.reports == [] and c.calls == []
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await case.gate.close()

    asyncio.run(check())


# ADR-0029 結案卡: a question the API asks about unattended work, which no turn waits on.


CLOSE_OR_GO_ON = ("同意結案", "繼續查")


@pytest.fixture
def owner_ask(asked):
    c = asked
    c.service = c.app.state.native_hitl
    c.ask = lambda text: c.service.ask_owner(TURN, "a" * 64, text, CLOSE_OR_GO_ON)
    c.qid = c.ask("告警「cpu-high」查到原因了。")
    assert post(c, "/end", NativeHitlEnd(request_id="end-one", turn=TURN), c.agent).status_code == 200
    c.notice = question_notice_key(c.qid)
    c.announce = lambda: c.app.state.question_notices.announce(c.owner, c.qid)

    def answer():
        view = c.service.read_question(c.owner, c.qid)
        return None if view.answer is None else view.answer.answer, view.attention is not None
    c.answer = answer
    return c


def test_an_owner_ask_is_sent_once_without_a_deadline_and_points_no_chat(owner_ask):
    c = owner_ask
    assert c.announce() is True and c.announce() is True
    assert c.calls == [{"kind": "question", "reference": REFERENCE, "notice": c.notice,
                        "question": "告警「cpu-high」查到原因了。", "choices": list(CLOSE_OR_GO_ON),
                        "allow_freeform": False}]
    chat = Chat.in_partition(c.records, c.partition, "native-a", RELAY, REFERENCE["conversation"]["id"])
    assert chat.asked()[0] is None  # what the owner types stays an ordinary message


def test_an_owner_ask_is_sent_again_until_the_relay_takes_it(owner_ask):
    """An Agent's question is given up after three tries; work that waits only on this one would stop unheard."""
    c = owner_ask
    c.answers.extend([lambda: httpx.Response(500)] * 5)
    for sends in range(1, 6):
        assert c.announce() is False and c.announce() is False and len(c.calls) == sends
        c.now += native_question_notice.LEASE
    assert c.announce() is True and len(c.calls) == 6


def test_an_agent_cannot_report_an_owner_ask(owner_ask):
    c = owner_ask
    with pytest.raises(Problem) as refused:
        c.app.state.question_notices.report(c.agent, c.qid, c.now + timedelta(minutes=5))
    assert refused.value.body["error"]["code"] == "QUESTION_NOTICE_NOT_BACKGROUND"


def test_an_answered_owner_ask_moves_no_chat_to_its_conversation(owner_ask):
    c, followed = owner_ask, []
    c.announce()
    assert relay(c, one_card=True, follow=followed)("2").card == "answered" and followed == []


@pytest.mark.parametrize("one_card,text", [(True, "已送出你的回答：「繼續查」。"), (False, "✅ 已送出你的回答：「繼續查」。")])
def test_an_owner_ask_is_answered_weeks_later_after_every_turn_ended(owner_ask, one_card, text):
    c = owner_ask
    c.announce()
    c.now += timedelta(days=400)
    entry = c.service.read_question(c.owner, c.qid).attention
    assert (entry.wait, entry.choices) == ("detached", CLOSE_OR_GO_ON)
    assert entry.question.call.request_id == TURN.request_id  # the workbench names the work by its first turn
    assert c.service.questions(c.agent, NativeHitlPendingQuery(turn=TURN)).references == ()
    assert c.answer() == (None, True)
    assert relay(c, one_card=one_card)("2") == ANSWERED.model_copy(update={"text": text})
    assert c.answer() == ("繼續查", False)
    assert c.service.rules(c.owner).revision == 0


def test_an_owner_ask_that_ended_takes_no_answer(owner_ask):
    c = owner_ask
    c.announce()
    c.service.end_question(c.qid)
    c.service.end_question(c.qid)
    assert relay(c)("1") == EXPIRED.model_copy(update={"text": "這件事有新的進展，這張卡不用回答了。"})
    assert c.answer() == (None, False)
    assert c.announce() is True and c.service.read_question(c.owner, c.qid).attention is None


def test_a_resent_owner_ask_is_the_question_first_saved(owner_ask):
    c = owner_ask
    assert c.ask("別的字") == c.qid
    assert c.service.read_question(c.owner, c.qid).question.command.question.question == "告警「cpu-high」查到原因了。"


def test_an_agent_cannot_raise_a_question_that_outlives_its_turn(asked):
    response = post(asked, "/questions", ask(asked).model_copy(update={"wait": "detached"}), asked.agent)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "NATIVE_HITL_SCOPE_DENIED")
