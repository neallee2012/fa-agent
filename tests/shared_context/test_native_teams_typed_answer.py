"""Dev 2026-12-07: the owner typed 「2」 under a question card instead of pressing it, and the message went to the
chat's own old conversation. While the card waits, what the owner types in that one-to-one chat answers it; once the
card is sent, the chat also continues the asking turn's conversation (ADR-0020 補充).

Signed local HTTP into the real HITL routes and the question notice route; the relay's turn path runs on the real
``TeamsRelay`` with Hosted's receipts and submit as offline doubles. No Teams, relay, model or Azure."""

from datetime import timedelta
from functools import partial
from types import SimpleNamespace

import pytest

from conftest import TENANT
from shared_context import native_teams_relay
from shared_context.behavior_native_turn_wire import NativeConversationRead
from shared_context.errors import Problem
from shared_context.native_question_notice import question_notice_key
from shared_context.native_responses_wire import NATIVE_STATE_PROFILE
from shared_context.native_teams_relay import (
    FOLLOW_SECONDS, LEASE_SECONDS, QUESTION_SCHEMA, RELAY_PREFIX, Chat, RelayAnswer, RelayReply, RelayReset, RelayTurn,
    TeamsRelay, _id,
)
from relay_source import relay_source
from test_m3_auth import HUMAN_OID
from test_native_card_notice_send import RELAY
from test_native_question_notice import answered_before, question, receipt, relay, report, saved, sent
from test_native_teams_relay import HELD_LEAD
from test_native_teams_relay_ahead import NOT_STARTED, QUEUED
from test_native_hitl import hitl, post as hitl_post
from test_native_hitl_attention import attention, pending
from test_native_hitl_questions import answer, ask, read_question
from shared_context.native_hitl_wire import NativeHitlEnd, NativeHitlQuestionReadback, NativeHitlTurn
from test_native_question_notice import asked
from test_m3_auth import jwk_client, signing_key

CHAT = "a:personal"


def typed(answer):
    return RelayReply(state="done", text=f"✅ 已送出你的回答：「{answer}」。")


def rid(activity):
    return _id(RELAY_PREFIX, RELAY, CHAT, activity)


@pytest.fixture
def chat(sent, monkeypatch):
    """The owner's one-to-one chat with the question card (red / blue, own reply allowed) waiting in it. Hosted's
    conversation names ``c.holder`` as the turn still running there (None: nothing runs)."""
    c = sent
    c.chat = Chat.in_partition(c.records, c.partition, "native-a", RELAY, CHAT)
    c.submitted, c.holder, c.receipts = [], None, {}

    def hosted(owner, query):
        if isinstance(query, NativeConversationRead):
            return SimpleNamespace(execution_hosted_session_id="vm-one", inflight_request_id=c.holder), None
        if query.request_id in c.receipts:
            return SimpleNamespace(**vars(c.receipts[query.request_id]()), hosted_session_id="vm-one",
                                   human_origin=False), None
        return SimpleNamespace(hosted_session_id="vm-one", status="started", human_origin=False, agent_id="native-a",
                               conversation_id=receipt(c, query.request_id).conversation_id,
                               request_id=query.request_id), None

    gateway = SimpleNamespace(read=hosted, owner_notice=lambda agent_id: None)
    monkeypatch.setattr(native_teams_relay, "NativeTurnGateway", lambda client, enabled: gateway)

    def read(gateway, owner, request_id):
        if request_id in c.receipts:
            return c.receipts[request_id](), None
        if request_id.startswith(RELAY_PREFIX):
            raise Problem(404, "NATIVE_RID_MISSING", "no such original turn")
        return receipt(c, request_id), None

    def submit(gateway, owner, request_id, conversation_id, text, time_zone):
        c.submitted.append((request_id, conversation_id, text))
        return None, False

    def service():
        relay = TeamsRelay(SimpleNamespace(for_agent=lambda agent_id: None), {RELAY: "native-a"}, c.records,
                           hitl=c.app.state.native_hitl, card_notice=True, follow=True, approval_buttons=True,
                           clock=lambda: c.now.timestamp())
        relay._scope = lambda agent_id: SimpleNamespace(tenant_id=TENANT, team_id=c.agent.team, human_oid=HUMAN_OID)
        relay._read, relay._submit = read, submit
        return relay

    def post(activity, text, *, personal=True, steps=False, one_card=False, ahead=False):
        return service().turn(RELAY, RelayTurn(activity_id=activity, chat_id=CHAT, user_oid=HUMAN_OID, text=text),
                              catch_up=personal, steps=steps or one_card, one_card=one_card, ahead=ahead)

    c.post = post
    c.press = lambda activity, qid, pick, one_card=False: service().answer(RELAY, RelayAnswer(
        activity_id=activity, chat_id=CHAT, user_oid=HUMAN_OID, notice=question_notice_key(qid), pick=pick),
        steps=one_card, one_card=one_card)
    c.reset = lambda: service().reset(RELAY, RelayReset(activity_id="act-reset", chat_id=CHAT, user_oid=HUMAN_OID))
    return c


def sent_as_turn(c, activity, text, conversation_id="cid-one"):
    return c.submitted == [(rid(activity), conversation_id, text)]


def test_a_typed_number_answers_the_waiting_card_and_never_reaches_the_model(chat):
    c = chat
    assert c.post("act-1", "2") == typed("blue")
    assert (saved(c).answer, saved(c).was_freeform) == ("blue", False)
    assert c.submitted == []


def test_a_choice_typed_out_answers_it_too(chat):
    c = chat
    assert c.post("act-1", "  blue ") == typed("blue")
    assert (saved(c).answer, saved(c).was_freeform) == ("blue", False)


def test_other_text_is_an_own_reply_only_where_the_question_allows_one(chat):
    c = chat
    words = "請改用 teal，而且這句話超過四十個字，回覆只引用開頭的部分就好，後面的字請省略掉。"
    assert c.post("act-1", words) == typed(words[:39] + "…")
    assert (saved(c).answer, saved(c).was_freeform) == (words, True)
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", rid="rid-two", freeform=False)
    assert report(c, c.qid).status_code == 202
    assert c.post("act-2", "Use teal").state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-2", "Use teal", "cid-rid-two")


@pytest.mark.parametrize("choices,text,answer,freeform", [
    (("7 天", "30 天"), "2", "2", True),  # 2 days: nothing numbers these choices
    (("1", "3", "7"), "3", "3", False),  # the choice 3, not the third one
    (("1", "3", "7", *"abcd"), "3", "3", False),  # also among numbered choices
    (("1", "3", "7", *"abcd"), "4", "a", False)])
def test_a_typed_number_is_a_choice_s_only_where_the_owner_sees_numbers(chat, choices, text, answer, freeform):
    c = chat
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", rid="rid-two", choices=choices)
    assert report(c, c.qid).status_code == 202
    assert c.post("act-1", text, one_card=True) == typed(answer)
    assert (saved(c).answer, saved(c).was_freeform) == (answer, freeform)


def test_a_number_nobody_showed_goes_on_as_usual_where_only_a_choice_answers(chat):
    c = chat
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", rid="rid-two", freeform=False)
    assert report(c, c.qid).status_code == 202
    assert c.post("act-1", "2", one_card=True).state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-1", "2", "cid-rid-two")


@pytest.mark.parametrize("choices,numbers", [
    ("a" * 6, False), ("a" * 7, True), (["中" * 16], False), (["中" * 16 + "a"], True), (["a" * 32, "a" * 33], True),
    (["\u202e" * 5], False), (["\u202e" * 6], True)])  # a hidden character shows as six
def test_the_api_and_the_relay_number_the_same_questions(choices, numbers):
    assert (native_teams_relay.numbered(choices), relay_source().numbered(choices)) == (numbers, numbers)


@pytest.mark.parametrize("text", ["/2", "/foundry_new_preview"])
def test_a_command_is_never_an_answer(chat, text):
    c = chat
    assert c.post("act-1", text).state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-1", text)


@pytest.mark.parametrize("text", ["3", "0", "purple"])
def test_text_naming_no_choice_of_a_question_without_own_replies_goes_on_as_usual(chat, text):
    c = chat
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", rid="rid-two", freeform=False)
    assert report(c, c.qid).status_code == 202
    assert c.post("act-1", text).state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-1", text, "cid-rid-two")


def test_after_answer_by_a_typed_message_continues_the_asking_turn_s_conversation(chat):
    c = chat
    c.now += timedelta(seconds=300)
    assert c.post("act-1", "2").state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-1", "2")
    c.now += timedelta(seconds=FOLLOW_SECONDS)
    c.submitted.clear()
    c.post("act-2", "2")
    assert sent_as_turn(c, "act-2", "2", None)


def test_a_newer_card_takes_the_chat_s_typed_answers(chat):
    c = chat
    first = c.qid
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", rid="rid-two")
    assert report(c, c.qid).status_code == 202
    assert c.chat.asked()[0] == question_notice_key(c.qid)
    assert c.chat.followed()[0] == "cid-rid-two"
    assert c.post("act-1", "1") == typed("red")
    assert saved(c).answer == "red"
    c.qid = first
    assert saved(c) is None


def test_every_poll_of_the_typed_message_gets_its_own_answer_and_any_other_message_goes_on(chat):
    c = chat
    assert c.post("act-1", "2") == typed("blue")
    first = saved(c)
    c.now += timedelta(seconds=280)
    assert c.post("act-1", "2") == typed("blue")
    assert saved(c) == first and c.submitted == []
    # The alert goes on and lists new steps; a later 「2」 is for them, not for the answered card.
    assert c.post("act-2", "2").state == "running"
    assert saved(c) == first and sent_as_turn(c, "act-2", "2")
    assert relay(c)() == answered_before("blue")


def test_a_typed_message_after_a_press_goes_on_as_usual(chat):
    c = chat
    relay(c)("1")
    assert c.post("act-1", "2").state == "running"
    assert saved(c).answer == "red" and sent_as_turn(c, "act-1", "2")


@pytest.mark.parametrize("text", ["/2", "purple"])
def test_a_message_that_is_no_answer_while_the_asking_turn_waits_brings_its_question_again(chat, text):
    """An alert's or a schedule's turn asks (``sent``: on a card of its own), and its newest question takes no other
    words. The turn's first one still open comes again, and that card answers it."""
    c, first = chat, chat.qid
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", freeform=False)
    assert report(c, c.qid).status_code == 202
    c.holder = "rid-one"
    listed, whole = c.post("act-1", text), c.post("act-1", text, one_card=True)
    assert (whole.state, whole.text, whole.question.question) == (
        "needs_approval", HELD_LEAD.strip(), "Which colour should the synthetic chart use?")
    assert (listed.state, listed.text) == ("needs_approval", HELD_LEAD + whole.question.text)
    assert whole.question.notice == listed.question.notice == question_notice_key(first)
    assert saved(c) is None and c.submitted == []
    assert c.press("press-1", first, "2", one_card=True).card == "answered" and answer_of(c, first).answer == "blue"


def test_a_message_an_earlier_poll_sent_on_never_answers_a_card_sent_since(chat):
    c = chat
    relay(c)("1")
    assert c.post("act-2", "2").state == "running" and sent_as_turn(c, "act-2", "2")
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", rid="rid-two")
    assert report(c, c.qid).status_code == 202
    c.submitted.clear()
    assert c.post("act-2", "2").state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-2", "2", "cid-rid-two")


def test_a_reset_ends_the_card_s_typed_answers(chat):
    c = chat
    assert c.reset().state == "done"
    assert c.post("act-1", "2").state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-1", "2", None)


def test_an_unreachable_card_pointer_polls_again_rather_than_send_a_possible_answer(chat):
    c = chat
    get, pointer = c.records.get, c.chat.question_key

    def offline(partition, row):
        if row == pointer:
            raise Problem(503, "TEAM_DATA_UNAVAILABLE", "offline")
        return get(partition, row)

    c.records.get = offline
    with pytest.raises(Problem) as raised:
        c.post("act-1", "2")
    assert raised.value.status == 503 and c.submitted == []
    c.records.get = get
    assert c.post("act-1", "2") == typed("blue")


def test_a_chat_where_the_relay_does_not_acknowledge_never_answers_a_card(chat):
    c = chat
    assert c.post("act-1", "2", personal=False).state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-1", "2", None)


def test_an_unreadable_card_pointer_is_skipped(chat, caplog):
    c = chat
    record = c.records.data[c.partition, c.chat.question_key]
    record.payload["until"] = "later"
    assert c.post("act-1", "2").state == "running"
    assert saved(c) is None and sent_as_turn(c, "act-1", "2")
    assert "FA_TEAMS_TYPED_ANSWER_SKIPPED code=TEAMS_CHAT_INVALID" in caplog.text


def test_a_sent_card_points_the_chat_at_itself_and_at_the_asking_turn(sent):
    c = sent
    chat = Chat.in_partition(c.records, c.partition, "native-a", RELAY, CHAT)
    answer_by = int((c.now + timedelta(seconds=300)).timestamp())
    stored = c.records.data[c.partition, chat.question_key].payload
    assert stored == {"schema": QUESTION_SCHEMA, "key": chat.question_key, "agent_id": "native-a",
                      "notice": c.notice, "until": answer_by}
    assert chat.followed()[:2] == ("cid-one", answer_by + FOLLOW_SECONDS)


def test_a_card_for_a_turn_off_the_responses_lane_points_only_at_itself(asked):
    c = asked
    c.lane = NATIVE_STATE_PROFILE
    c.qid = question(c)
    assert report(c, c.qid).status_code == 202
    chat = Chat.in_partition(c.records, c.partition, "native-a", RELAY, CHAT)
    assert chat.asked()[0] == question_notice_key(c.qid) and chat.followed()[0] is None


def test_a_failed_pointer_write_never_changes_the_delivery(asked):
    c = asked
    create = c.records.create

    def failing(partition, row, payload):
        if row.startswith(("tg-", "tf-")):
            raise Problem(503, "TEAM_DATA_UNAVAILABLE", "offline")
        return create(partition, row, payload)

    c.records.create = failing
    c.qid = question(c)
    assert report(c, c.qid).json() == {"state": "sending"}
    assert len(c.calls) == 1 and report(c, c.qid).json() == {"state": "sent"}
    assert not any(row.startswith(("tg-", "tf-")) for _, row in c.records.data)


def test_a_poll_that_loses_the_first_binding_answers_the_winners_question(chat, monkeypatch):
    c = chat
    first = c.qid
    c.qid = question(c, call_id="ask-user-local-2", request_id="question-two", rid="rid-two")
    assert report(c, c.qid).status_code == 202  # the chat's pointer now names the second card
    bind = Chat.bind

    def raced(self, message, question_id):
        bind(self, message, first)  # another poll of the same message bound it to the first card a moment earlier
        return bind(self, message, question_id)

    monkeypatch.setattr(Chat, "bind", raced)
    assert c.post("act-1", "2") == typed("blue")
    assert saved(c) is None and answer_of(c, first).answer == "blue"


# Neal 2026-12-11: the owner's own turn asks an interactive question; Teams said only 「請到工作台回答」.


def interactive_question(c, call_id, **asked):
    command = ask(c, call_id=call_id, request_id="question-" + call_id, rid=rid("act-0"), **asked)
    command = command.model_copy(update={"wait": "interactive"})
    response = hitl_post(c, "/questions", command, c.agent)
    assert response.status_code == 200, response.text
    return response.json()["result"]["question_id"]


def answer_of(c, qid):
    return NativeHitlQuestionReadback.model_validate_json(read_question(c, qid).content).answer


SHOWN = ("助理有問題要問你：\n\nWhich colour should the synthetic chart use?\n\n- red\n- blue\n\n"
         "直接回覆其中一個選項或你自己的回答就會送出，也可以到工作台回答。")


@pytest.fixture
def own(chat, monkeypatch):
    """Message act-0's own turn (Responses lane, conversation cid-one) runs and asks an interactive question."""
    c = chat
    c.status = "started"
    asking = SimpleNamespace(agent_id="native-a", conversation_id="cid-one", request_id=rid("act-0"), continuation=None,
                             command=SimpleNamespace(content="幫我畫圖", conversation_id="cid-one"),
                             environment_notice=None, failure_code=None)

    c.receipts[rid("act-0")] = lambda: SimpleNamespace(**vars(asking), status=c.status, state_profile=c.lane)
    monkeypatch.setattr(native_teams_relay, "_result", lambda gateway, owner, original: "畫好了，用藍色。")
    c.first = interactive_question(c, "own-1")
    return c


def test_an_interactive_question_is_shown_in_the_reply_and_a_typed_number_answers_it(own):
    c = own
    shown = c.post("act-0", "幫我畫圖")
    assert (shown.state, shown.text) == ("needs_approval", SHOWN)
    assert c.chat.asked()[0] == question_notice_key(c.first)
    reply = c.post("act-1", "2")
    assert reply.state == "running" and answer_of(c, c.first).answer == "blue" and c.submitted == []
    assert reply.text.startswith(typed("blue").text + "\n\n")  # the running reply still says the message answered
    c.status = "completed"
    done = c.post("act-1", "2")
    assert (done.state, done.text) == ("done", typed("blue").text + "\n\n畫好了，用藍色。") and rid("act-0") in done.confirm


def test_a_message_that_answered_never_answers_the_next_question_on_a_later_poll(own):
    c = own
    c.post("act-0", "幫我畫圖")
    assert c.post("act-1", "2").state == "running"
    second = interactive_question(c, "own-2")
    for _ in range(2):  # the relay polls again; the second poll's pointer names the new question
        reply = c.post("act-1", "2")
        assert reply.state == "needs_approval" and reply.text == typed("blue").text + "\n\n" + SHOWN
    assert answer_of(c, second) is None and c.chat.asked()[0] == question_notice_key(second)
    assert c.post("act-2", "1").state == "running" and answer_of(c, second).answer == "red"


def test_a_press_of_a_shown_choice_answers_it_and_its_polls_bring_what_the_turn_does_next(own):
    c = own
    shown = c.post("act-0", "幫我畫圖").question
    listed = relay_source().Choices.model_validate(shown.model_dump(mode="json"))  # the relay's own reading of it
    assert (listed.notice, listed.choices) == (question_notice_key(c.first), ["red", "blue"])
    reply = c.press("press-1", c.first, "2")
    assert (reply.state, reply.card) == ("running", "answered") and answer_of(c, c.first).answer == "blue"
    assert reply.text.startswith(typed("blue").text + "\n\n")
    second = interactive_question(c, "own-2")
    reply = c.press("press-1", c.first, "2")
    assert reply.text == typed("blue").text + "\n\n" + SHOWN and reply.question.notice == question_notice_key(second)
    assert answer_of(c, second) is None and c.press("press-2", second, "1").state == "running"
    turn = NativeHitlTurn(agent_id="native-a", conversation_id="cid-one", request_id=rid("act-0"))
    assert hitl_post(c, "/end", NativeHitlEnd(request_id="end-one", turn=turn), c.agent).status_code == 200
    c.status = "completed"
    done = c.press("press-2", second, "1")
    assert (done.state, done.card, done.text) == ("done", "answered", typed("red").text + "\n\n畫好了，用藍色。")
    assert rid("act-0") in done.confirm
    # The same choice pressed again: the result is not sent twice.
    assert c.press("press-3", second, "1") == answered_before("red")


def test_the_first_press_to_repeat_the_workbenchs_answer_gets_what_the_turn_does_next(own):
    c = own
    c.post("act-0", "幫我畫圖")
    reference = NativeHitlQuestionReadback.model_validate_json(read_question(c, c.first).content).reference
    assert hitl_post(c, "/answers", answer(reference.model_dump(), "blue"), c.owner).status_code == 200
    second = interactive_question(c, "own-2")
    assert c.press("other", c.first, "1") == answered_before("blue")
    reply = c.press("first", c.first, "2")
    assert (reply.state, reply.card) == ("needs_approval", "answered")
    assert reply.question.notice == question_notice_key(second)
    assert c.press("second", c.first, "2") == answered_before("blue")


# Neal 2026-12-25: a relay whose card says the question, and then the answer, gets as text only what neither says.


def test_a_relay_whose_card_says_the_question_gets_it_whole_and_no_text(own):
    c = own
    reply = c.post("act-0", "幫我畫圖", one_card=True)
    asked = relay_source().Choices.model_validate(reply.question.model_dump(mode="json"))  # the relay's own reading of it
    assert (reply.state, reply.text) == ("needs_approval", "")
    assert (asked.notice, asked.choices, asked.question, asked.allow_freeform, asked.text) == (
        question_notice_key(c.first), ["red", "blue"], "Which colour should the synthetic chart use?", True, SHOWN)


def test_a_question_whose_card_lists_numbers_has_them_in_its_text_too(own):
    c = own
    c.post("act-0", "幫我畫圖")
    c.press("press-1", c.first, "1")
    interactive_question(c, "own-2", choices=tuple("abcdefg"))
    assert "\n\n1. a\n2. b\n" in c.post("act-0", "幫我畫圖", one_card=True).question.text


def test_a_press_whose_card_says_the_answer_leaves_the_text_to_what_the_turn_does_next(own):
    c = own
    c.post("act-0", "幫我畫圖", one_card=True)
    said, press = "已送出你的回答：「{}」。".format, partial(c.press, one_card=True)
    reply = press("press-1", c.first, "2")
    assert (reply.state, reply.card, reply.card_text) == ("running", "answered", said("blue")) and "已送出" not in reply.text
    second = interactive_question(c, "own-2")
    reply = press("press-1", c.first, "2")
    assert (reply.state, reply.card_text, reply.text) == ("needs_approval", said("blue"), "")
    assert reply.question.notice == question_notice_key(second) and press("press-2", second, "1").state == "running"
    turn = NativeHitlTurn(agent_id="native-a", conversation_id="cid-one", request_id=rid("act-0"))
    assert hitl_post(c, "/end", NativeHitlEnd(request_id="end-one", turn=turn), c.agent).status_code == 200
    c.status = "completed"
    done = press("press-2", second, "1")
    assert (done.state, done.card_text, done.text) == ("done", said("red"), "畫好了，用藍色。")


def test_a_typed_answer_has_no_pressed_card_so_the_text_says_it_was_sent(own):
    c = own
    c.post("act-0", "幫我畫圖", one_card=True)
    assert c.post("act-1", "blue", one_card=True).text.startswith(typed("blue").text + "\n\n")
    interactive_question(c, "own-2")
    reply = c.post("act-1", "blue", one_card=True)
    assert (reply.state, reply.text, reply.card_text, reply.question.text) == (
        "needs_approval", typed("blue").text, None, SHOWN)


def test_a_question_without_choices_has_no_card_so_it_stays_a_text(own):
    c = own
    c.post("act-0", "幫我畫圖")
    c.press("press-1", c.first, "1")
    interactive_question(c, "own-2", choices=())
    reply = c.post("act-0", "幫我畫圖", one_card=True)
    assert reply == c.post("act-0", "幫我畫圖") and reply.question is None
    assert reply.text.endswith("\n\n直接打字回答就會送出，也可以到工作台回答。")


def test_a_group_chat_and_a_question_without_choices_get_no_buttons(own):
    c = own
    shown = c.post("act-0", "幫我畫圖", personal=False)
    assert shown.state == "needs_approval" and shown.question is None
    c.post("act-0", "幫我畫圖")
    c.press("press-1", c.first, "1")
    interactive_question(c, "own-2", choices=())
    shown = c.post("act-0", "幫我畫圖")
    assert shown.state == "needs_approval" and shown.question is None


def test_the_step_a_typed_answer_leads_to_follows_what_was_sent_and_is_on_its_card_where_the_relay_shows_it(own):
    c = own
    c.post("act-0", "幫我畫圖")
    assert c.post("act-1", "blue").state == "running"
    pending(c, "native-a", c.agent, rid("act-0"), wait="interactive")
    plain, stepped, whole = (c.post("act-1", "blue", **relay) for relay in ({}, {"steps": True}, {"one_card": True}))
    assert plain.state == stepped.state == whole.state == "needs_approval"
    sent = typed("blue").text
    assert plain.text.startswith(sent + "\n\n這一步需要你批准，") and "參數：" in plain.text
    assert stepped.text == sent + "\n\n這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。"
    assert whole.text == sent
    assert plain.approvals[0].step is None and stepped.approvals[0].step.tool == whole.approvals[0].step.tool == "shell"


def test_a_group_chat_shows_the_question_but_answers_only_in_the_workbench(own):
    c = own
    shown = c.post("act-0", "幫我畫圖", personal=False)
    assert shown.text == SHOWN.rsplit("\n\n", 1)[0] + "\n\n請到工作台回答，結果會在工作台。"
    assert (c.partition, question_notice_key(c.first)) not in c.records.data


def test_a_message_typed_after_the_follow_window_is_a_new_request_not_the_interactive_answer(own):
    """An interactive question waits a day; the chat's pointer to it lasts only as long as a followed chat does."""
    c = own
    c.post("act-0", "幫我畫圖")
    c.now += timedelta(seconds=FOLLOW_SECONDS + LEASE_SECONDS)
    assert c.post("act-1", "2").state == "running"
    assert answer_of(c, c.first) is None and [s[0] for s in c.submitted] == [rid("act-1")]


def test_a_message_held_by_the_waiting_turn_shows_the_question_again_and_typing_then_answers_it(own):
    """Past the typing window the asking turn still holds the chat's conversation: the held message's reply shows the
    question again and opens typing for it once more."""
    c = own
    c.post("act-0", "幫我畫圖")
    c.now += timedelta(seconds=FOLLOW_SECONDS + LEASE_SECONDS)
    c.chat.remember("cid-one")  # what sending act-0 wrote; this fixture reads its receipt instead
    c.holder = rid("act-0")
    held = c.post("act-1", "幫我查今天的會議")
    assert (held.state, held.text) == ("needs_approval", HELD_LEAD + SHOWN)
    assert c.submitted == [] and answer_of(c, c.first) is None
    assert c.post("act-2", "2").state == "running" and answer_of(c, c.first).answer == "blue" and c.submitted == []


def test_a_held_message_never_records_the_asking_turn_for_a_later_reply(own):
    """An alert or routine turn that asks sends its own result (ADR-0023): the held reply only leaves it out."""
    c = own
    c.chat.remember("cid-one")
    c.now += timedelta(seconds=FOLLOW_SECONDS + LEASE_SECONDS)  # the fixture's background card no longer takes text
    c.holder = rid("act-0")  # never sent from this chat
    assert c.post("act-1", "幫我查今天的會議").state == "needs_approval"
    scope = SimpleNamespace(tenant_id=TENANT, team_id=c.agent.team, human_oid=HUMAN_OID)
    pending = native_teams_relay._pending(c.records, scope, RELAY, "native-a", lambda: c.now.timestamp())
    assert rid("act-0") not in {entry["rid"] for entry in pending.entries()}


def test_a_question_ahead_of_a_message_of_another_conversation_is_answered_by_a_press_never_by_typing(
        own, attention, monkeypatch):
    """Message act-1 was taken in a conversation of its own and waits behind act-0's turn, on the same VM. What follows
    it may be typed before the owner sees the question, so it is a message, however late it comes."""
    c, words = own, "幫我查今天的會議"
    c.now += timedelta(seconds=FOLLOW_SECONDS + LEASE_SECONDS)  # the fixture's background card no longer takes text
    taken = SimpleNamespace(
        agent_id="native-a", conversation_id="cid-new", request_id=rid("act-1"), hosted_session_id="vm-one",
        status="accepted", command=SimpleNamespace(content=words, conversation_id="cid-new"))
    c.receipts[rid("act-1")] = lambda: taken
    monkeypatch.setattr(native_teams_relay, "reconcile", lambda gateway, owner, command: (taken, None))
    told = c.post("act-1", words)
    assert (told.text, told.ahead) == (NOT_STARTED, None)
    own_words = "想自己寫回答的話，請到工作台。"
    pressed = SHOWN.replace("直接回覆其中一個選項或你自己的回答就會送出，也可以到工作台回答。",
                            "按下面的選項就會送出，也可以到工作台回答。")
    shown = c.post("act-1", words, ahead=True).ahead
    assert (shown.text, shown.question.notice) == ("\n\n".join((QUEUED, pressed, own_words)), question_notice_key(c.first))
    carded = c.post("act-1", words, one_card=True, ahead=True).ahead
    assert (carded.text, carded.question.allow_freeform, carded.question.text) == (
        QUEUED + "\n\n" + own_words, False, pressed)
    for activity, text in (("act-2", "blue"), ("act-3", "順便查明天的天氣")):
        assert c.post(activity, text).state == "running" and answer_of(c, c.first) is None
        c.now += timedelta(seconds=200)
    assert [text for _, _, text in c.submitted] == ["blue", "順便查明天的天氣"]
    assert c.press("press-1", c.first, "2").state == "running" and answer_of(c, c.first).answer == "blue"


def test_stopping_a_routine_is_never_taken_as_the_answer_to_an_open_question(chat, monkeypatch):
    c = chat
    monkeypatch.setattr("shared_context.native_routines.NativeRoutineService.list",
                        lambda self, principal, agent_id, after=None: SimpleNamespace(definitions=(), next_after=None))
    assert c.post("act-1", "停用排程") == RelayReply(state="done", text="這位助理沒有生效中的排程。")
    assert saved(c) is None and c.submitted == []
