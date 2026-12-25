"""The pressed card's final state as the owner sees it (dev 2026-12-04 16:25Z: the card stayed on 處理中 although the
relay wrote 已允許). Teams applies an Action.Execute invoke's answer card when that answer reaches the client, so a card
update sent before then is covered by 處理中. A virtual clock, a fake FA API on it and a fake Teams chat whose card shows
whichever write landed last."""

import asyncio
import heapq
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from microsoft_agents.activity import Activity
from starlette.testclient import TestClient

from test_teams_relay import API, AUDIENCE, OWNER, Credential, card_lines, decided, relay_main
from test_teams_relay_invoke import (  # fixture
    ALLOWED, CARD_MESSAGE, DENIED, SAYS, SAYS_DENIED, USER, WORDS, WORKING_LINES, card_only, direct, invoke_body, lines,
    teams_error)
from test_teams_relay_notify import CALLER, CLIENT_ID, NOTICE, REFERENCE, RESULT, Teams
from test_teams_relay_one_card import QUESTION
from test_teams_relay_questions import data as answer, invoke as answer_body

DONE = {"allowed": ALLOWED, "denied": ["⛔ 已拒絕（代碼 123456）"], "expired": ["已過期（代碼 123456）"]}
SETTLE = relay_main.INVOKE_SETTLE_SECONDS
# The 16:25Z invoke: built at 41.41, its HTTP answer done at 42.06.
DELIVERY = 0.65


class VirtualTime:
    """A clock that only moves when every task is waiting on its ``sleep``: then it jumps to the earliest wake."""

    def __init__(self):
        self.now, self.waiters, self.count = 0.0, [], 0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        future = asyncio.get_running_loop().create_future()
        self.count += 1
        heapq.heappush(self.waiters, (self.now + max(seconds, 0.0), self.count, future))
        await future

    async def run(self, awaitable):
        task = asyncio.ensure_future(awaitable)
        while True:
            for _ in range(200):
                await asyncio.sleep(0)
            if task.done():
                return task.result()
            when, _, future = heapq.heappop(self.waiters)
            self.now = max(self.now, when)
            if not future.done():
                future.set_result(None)


class TimedApi:
    """The FA API: each call answers with its step's reply at that step's time (at once when the call comes later)."""

    def __init__(self, vt, *steps):
        self.vt, self.steps, self.posts = vt, list(steps), []

    async def __call__(self, request):
        self.posts.append(json.loads(request.content))
        at, reply = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        await self.vt.sleep(max(0.0, at - self.vt.now))
        return httpx.Response(reply[0], json=reply[1])


class TeamsChat:
    """The owner's chat and the relay host. The invoke answer lands ``lag`` after the handler sends it; a card update
    lands when Teams takes it; the card shows what landed last. ``failures``: the next card updates raise these."""

    def __init__(self, vt, lag=DELIVERY, *failures):
        self.vt, self.lag, self.failures = vt, lag, list(failures)
        self.landed, self.writes, self.texts, self.answers = [], [], [], []
        self.connection_config = {relay_main.CLIENT_ID_KEY: "app"}
        self.adapter = SimpleNamespace(continue_conversation=self.continue_conversation)

    async def continue_conversation(self, app_id, continuation, callback):
        await callback(SimpleNamespace(send_activity=self.send, update_activity=self.update))

    async def send(self, activity):
        self.texts.append((self.vt.now, activity.text))

    async def update(self, activity):
        if self.failures:
            raise self.failures.pop(0)
        self.writes.append(self.vt.now)
        self.landed.append((self.vt.now, card_lines(activity)))

    async def answer(self, activity):
        self.answers.append(activity.value)
        body = activity.value.body
        if body["type"] == relay_main.CARD_TYPE:
            self.landed.append((self.vt.now + self.lag, lines(body["value"])))

    def visible(self, at=float("inf")):
        return sorted((item for item in self.landed if item[0] <= at), key=lambda item: item[0])[-1][1]


def chat_id():
    return invoke_body()["conversation"]["id"]


def press(vt, api, board, chat, send=None, choice="allow_once", body=None):
    USER.set(OWNER)
    context = SimpleNamespace(activity=Activity.model_validate(body or invoke_body(choice)),
                              send_activity=send or chat.answer)
    fa = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(api))
    return relay_main.on_invoke(fa, board, chat, context, clock=vt, sleep=vt.sleep)


async def finish(vt, board, awaitable):
    await vt.run(awaitable)
    while board.tasks:
        await vt.run(asyncio.gather(*board.tasks))


def running(state):
    return 200, {"state": "running", "text": "還在跑。", "card": state}


def card_writes(out):
    return [line for line in out.splitlines() if line.startswith("FA_RELAY_CARD_WRITE")]


def test_the_old_ordering_leaves_the_card_on_processing_though_the_relay_wrote_the_decision(direct, monkeypatch,
                                                                                             capsys):
    # The old relay: the follow-up starts the moment the handler returns; a decided write 0.5 s later lands before the
    # invoke answer does, and the relay logs it as written.
    monkeypatch.setattr(relay_main, "INVOKE_SETTLE_SECONDS", 0.0)

    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (0.5, running("allowed")), (3.5, decided("allowed", "好。"))), \
            relay_main.Board(vt, vt.sleep), TeamsChat(vt)
        await finish(vt, board, press(vt, api, board, chat))
        return chat

    chat = direct(scenario)
    assert chat.writes[0] == 0.5 < DELIVERY
    assert chat.visible(at=3.4) == WORKING_LINES  # what the old relay left: no write after the first
    assert card_writes(capsys.readouterr().out)[0] == "FA_RELAY_CARD_WRITE state=allowed phase=early ok=True"


@pytest.mark.parametrize("state", ["allowed", "denied", "expired"])
def test_with_the_settle_every_card_write_lands_after_the_invoke_answer_and_the_card_ends_decided(direct, state):
    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (0.5, running(state)), (3.5, decided(state, "好。"))), \
            relay_main.Board(vt, vt.sleep), TeamsChat(vt)
        await finish(vt, board, press(vt, api, board, chat))
        return chat, board

    chat, board = direct(scenario)
    assert lines(chat.answers[0].body["value"]) == WORKING_LINES
    assert chat.writes and all(at >= SETTLE > DELIVERY for at in chat.writes)
    assert chat.visible() == DONE[state] and board.slots[(chat_id(), CARD_MESSAGE)].confirmed


@pytest.mark.parametrize("state", ["allowed", "denied"])
def test_the_16_25_timeline_writes_the_decided_card_once_the_answer_settles_and_confirms_it_after_the_text(
        direct, capsys, state):
    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (1.7, running(state)), (11.0, decided(state, "好。"))), \
            relay_main.Board(vt, vt.sleep), TeamsChat(vt)
        await finish(vt, board, press(vt, api, board, chat))
        return chat

    chat = direct(scenario)
    # Decided at 1.7, before the invoke answer settled: written at the settle, not when the tool run ends.
    assert chat.texts == [(11.0, "好。")] and chat.writes == [SETTLE, 11.0]
    assert chat.visible(at=SETTLE) == DONE[state] and chat.visible() == DONE[state]
    assert card_writes(capsys.readouterr().out) == [f"FA_RELAY_CARD_WRITE state={state} phase=early ok=True",
                                                    f"FA_RELAY_CARD_WRITE state={state} phase=confirm ok=True"]


@pytest.mark.parametrize("state", ["allowed", "denied"])
def test_a_decision_final_before_the_invoke_answer_lands_ends_decided_with_no_write_before_the_settle(direct, state):
    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (0.3, decided(state, "好。"))), relay_main.Board(vt, vt.sleep), TeamsChat(vt)
        await finish(vt, board, press(vt, api, board, chat))
        return chat

    chat = direct(scenario)
    assert 0.3 < DELIVERY and chat.writes == [SETTLE] and chat.visible() == DONE[state]
    # The reply text is not a card write: it goes out when the API decided.
    assert chat.texts == [(0.3, "好。")]


@pytest.mark.parametrize("lag", [DELIVERY, 3.0, 14.0])
def test_a_card_that_says_the_whole_reply_ends_on_it_however_late_processing_lands(direct, lag):
    """No message has the reply then: 處理中 on top of it would leave the owner with nothing."""
    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (0.3, card_only("denied", DENIED))), relay_main.Board(vt, vt.sleep), \
            TeamsChat(vt, lag)
        await finish(vt, board, press(vt, api, board, chat))
        return chat

    chat = direct(scenario)
    assert chat.writes == [SETTLE, SETTLE + relay_main.LATE_ANSWER_SECONDS] and chat.texts == []
    assert chat.visible(at=SETTLE) == chat.visible() == SAYS_DENIED


@pytest.mark.parametrize("at,texts", [(1.0, ["這張卡已經處理過了。"]), (5.0, [])])
def test_a_decision_that_comes_during_either_wait_of_another_press_stays_on_the_card(direct, at, texts):
    async def scenario():
        vt, handled = VirtualTime(), card_only("handled", "這張卡已經處理過了。", "failed")
        api, board, chat = TimedApi(vt, (at, card_only("allowed", WORDS)), (0.6, handled)), \
            relay_main.Board(vt, vt.sleep), TeamsChat(vt)

        async def second():
            await vt.sleep(0.5)
            await press(vt, api, board, chat, choice="deny")

        await finish(vt, board, asyncio.gather(press(vt, api, board, chat), second()))
        return chat

    chat = direct(scenario)
    # At 18 s the other press has written its card twice too.
    assert chat.visible(at=18.0) == chat.visible() == SAYS and [text for _, text in chat.texts] == texts


def test_a_result_notice_inside_the_settle_window_neither_writes_nor_confirms_the_card(direct, capsys):
    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (0.5, decided("allowed", "好。"))), relay_main.Board(vt, vt.sleep), \
            TeamsChat(vt)
        seen = []

        async def write(update):
            await relay_main.continue_once(chat.adapter, "app", None, lambda context: context.update_activity(update))

        async def notice():
            await vt.sleep(1.0)
            await board.refresh(write, chat_id())
            seen.append((list(chat.writes), board.slots[(chat_id(), CARD_MESSAGE)].confirmed))

        await finish(vt, board, asyncio.gather(press(vt, api, board, chat), notice()))
        return chat, seen

    chat, seen = direct(scenario)
    assert seen == [([], False)] and chat.writes == [SETTLE] and chat.visible() == ALLOWED
    assert "phase=result_notice" not in capsys.readouterr().out


def test_an_early_write_teams_covered_with_processing_is_written_again_when_the_follow_up_ends(direct, capsys):
    # A slow client: Teams applies the invoke answer 3 s after the handler, after the early write it took.
    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (2.5, running("allowed")), (11.0, decided("allowed", "好。"))), \
            relay_main.Board(vt, vt.sleep), TeamsChat(vt, 3.0)
        await finish(vt, board, press(vt, api, board, chat))
        return chat

    chat = direct(scenario)
    assert chat.writes == [2.5, 11.0] and chat.visible(at=10.9) == WORKING_LINES
    assert chat.texts[0][0] <= chat.writes[-1] and chat.visible() == ALLOWED
    assert card_writes(capsys.readouterr().out) == ["FA_RELAY_CARD_WRITE state=allowed phase=early ok=True",
                                                    "FA_RELAY_CARD_WRITE state=allowed phase=confirm ok=True"]


@pytest.mark.parametrize("failures,sleeps", [((RuntimeError("synthetic"), RuntimeError("synthetic")), []),
                                             ((teams_error(429, "3"),), [3.0])])
def test_a_failed_or_throttled_first_decided_write_still_ends_on_the_decided_card(direct, capsys, failures, sleeps):
    async def scenario():
        vt = VirtualTime()
        api, chat = TimedApi(vt, (2.5, running("allowed")), (11.0, decided("allowed", "好。"))), TeamsChat(vt, DELIVERY,
                                                                                                           *failures)
        slept = []

        async def sleep(seconds):
            slept.append(seconds)
            await vt.sleep(seconds)

        board = relay_main.Board(vt, sleep)
        await finish(vt, board, press(vt, api, board, chat))
        return chat, slept

    chat, slept = direct(scenario)
    assert slept == sleeps and chat.visible() == ALLOWED and chat.writes[-1] == 11.0
    out = capsys.readouterr().out
    assert "FA_RELAY_CARD_UPDATE_FAILED" in out and "123456" not in out and CARD_MESSAGE not in out
    assert card_writes(out)[-1] == "FA_RELAY_CARD_WRITE state=allowed phase=confirm ok=True"


@pytest.mark.parametrize("follows, text", [
    ({"state": "done", "text": "好。"}, "好。"), ({"state": "needs_approval", "text": "", "question": QUESTION}, None)],
    ids=["result", "next question"])
def test_what_follows_does_not_wait_for_another_write_of_the_answer_the_card_already_shows(direct, follows, text):
    async def scenario():
        vt, said = VirtualTime(), {"card": "answered", "card_text": "已送出你的回答：「等明天」。"}
        api, board, chat = TimedApi(vt, (1.7, (200, {"state": "running", "text": "還在跑。", **said})), (
            11.0, (200, {**follows, **said}))), relay_main.Board(vt, vt.sleep), TeamsChat(vt)
        take = chat.update

        async def throttled(activity):  # Teams takes the first write, and asks for a wait before the next one
            if chat.writes and vt.now < 20.0:
                raise teams_error(429, "9")
            await take(activity)

        chat.update = throttled
        await finish(vt, board, press(vt, api, board, chat, body=answer_body(answer("2"))))
        return chat

    chat = direct(scenario)
    assert chat.texts == [(11.0, text)] and chat.writes == [SETTLE, 20.0]
    assert chat.visible(at=SETTLE) == chat.visible() == ["✅ 已送出你的回答：「等明天」。"]


def test_a_failed_confirm_write_leaves_the_card_unconfirmed_and_the_result_notice_write_lands_it(direct, capsys):
    async def scenario():
        vt = VirtualTime()
        failures = [RuntimeError("synthetic")] * 2
        api, board, chat = TimedApi(vt, (3.5, decided("allowed", "好。"))), relay_main.Board(vt, vt.sleep), \
            TeamsChat(vt, DELIVERY, *failures)
        await finish(vt, board, press(vt, api, board, chat))
        slot = board.slots[(chat_id(), CARD_MESSAGE)]
        before = (chat.visible(), slot.confirmed)

        async def write(update):
            await relay_main.continue_once(chat.adapter, "app", None, lambda context: context.update_activity(update))

        await finish(vt, board, board.refresh(write, chat_id()))
        return before, chat.visible(), slot.confirmed

    before, after, confirmed = direct(scenario)
    assert before == (WORKING_LINES, False) and (after, confirmed) == (ALLOWED, True)
    assert card_writes(capsys.readouterr().out) == ["FA_RELAY_CARD_WRITE state=allowed phase=confirm ok=False",
                                                    "FA_RELAY_CARD_WRITE state=allowed phase=result_notice ok=True"]


@pytest.mark.parametrize("failure", ["raise", "cancel"])
def test_a_handler_that_raises_or_is_cancelled_still_releases_the_follow_up(direct, capsys, failure):
    async def scenario():
        vt = VirtualTime()
        api, board, chat = TimedApi(vt, (3.5, decided("allowed", "好。"))), relay_main.Board(vt, vt.sleep), TeamsChat(vt)

        async def send(activity):
            await chat.answer(activity)
            if failure == "raise":
                raise RuntimeError("synthetic")
            await asyncio.Event().wait()

        handler = asyncio.ensure_future(press(vt, api, board, chat, send))
        for _ in range(50):
            await asyncio.sleep(0)
        if failure == "cancel":
            handler.cancel()
        await finish(vt, board, asyncio.gather(handler, return_exceptions=True))
        return chat, handler

    chat, handler = direct(scenario)
    assert chat.answers[0].status == 200 and lines(chat.answers[0].body["value"]) == WORKING_LINES
    assert handler.cancelled() == (failure == "cancel")
    assert chat.texts == [(3.5, "好。")] and chat.writes == [3.5] and chat.visible() == ALLOWED
    if failure == "raise":
        assert "FA_RELAY_INVOKE_FAILED error=RuntimeError" in capsys.readouterr().out


# The result notice through the real host and SDK: /invocations from the API, the proactive update in a turn of its own.
@pytest.fixture
def notices(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv(relay_main.CLIENT_ID_KEY, CLIENT_ID)
    clients = []

    def start(*update_errors):
        teams, updates, errors = Teams(), [], list(update_errors)

        async def sleep(seconds):
            pass

        async def update(context, activity):
            if errors:
                raise errors.pop(0)
            updates.append((context.activity.conversation.id, activity))

        host = relay_main.build_app(None, caller=CALLER, sleep=sleep)
        host.adapter._channel_service_client_factory = teams
        host.adapter.send_activities = teams.send_activities
        host.adapter.update_activity = update
        client = TestClient(host).__enter__()
        clients.append(client)

        def invoke(body):
            response = client.post("/invocations", json=body, headers={"x-agent-user-id": CALLER})
            deadline = time.monotonic() + 5
            while host.board.tasks and time.monotonic() < deadline:
                time.sleep(0.01)
            return response

        return SimpleNamespace(invoke=invoke, board=host.board, updates=updates)

    yield start
    for client in clients:
        client.__exit__(None, None, None)


CHAT_ID = REFERENCE["conversation"]["id"]
PRESS = (OWNER, "123456")


def seed(board):
    board.settle((CHAT_ID, "card-a"), PRESS, "allowed")
    board.settle((CHAT_ID, "card-b"), PRESS, "handled")
    board.slot((CHAT_ID, "card-c"))
    board.settle(("a:other-chat", "card-d"), PRESS, "denied")
    board.settle((CHAT_ID, "card-e"), PRESS, "denied")
    board.slots[(CHAT_ID, "card-e")].confirmed = True


def test_a_delivered_result_notice_rewrites_each_unconfirmed_decided_card_of_its_chat_once(notices, capsys):
    chat = notices()
    seed(chat.board)
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    assert chat.updates == []  # a card notice never rewrites a card
    assert chat.invoke(RESULT).json() == {"state": "sent"}
    [(conversation, update)] = chat.updates
    assert (conversation, update.id, card_lines(update)) == (CHAT_ID, "card-a", ALLOWED)
    assert chat.board.slots[(CHAT_ID, "card-a")].confirmed
    assert chat.invoke(RESULT).json() == {"state": "sent"} and len(chat.updates) == 1
    out = capsys.readouterr().out
    assert card_writes(out) == ["FA_RELAY_CARD_WRITE state=allowed phase=result_notice ok=True"]
    assert "card-a" not in out and CHAT_ID not in out


def test_a_failed_result_notice_rewrite_leaves_the_notice_sent_and_the_card_unconfirmed(notices, capsys):
    chat = notices(teams_error(502))
    seed(chat.board)
    assert chat.invoke(RESULT).json() == {"state": "sent"} and chat.updates == []
    assert not chat.board.slots[(CHAT_ID, "card-a")].confirmed
    assert card_writes(capsys.readouterr().out) == ["FA_RELAY_CARD_WRITE state=allowed phase=result_notice ok=False"]
    assert chat.invoke(RESULT).json() == {"state": "sent"}
    assert [update.id for _, update in chat.updates] == ["card-a"]


def test_a_result_notice_rewrites_at_most_the_newest_five_cards():
    async def scenario():
        board, written = relay_main.Board(), []

        async def write(update):
            written.append(update.id)

        for index in range(7):
            board.settle((CHAT_ID, f"card-{index}"), PRESS, "allowed")
        await board.refresh(write, CHAT_ID)
        return written

    assert asyncio.run(scenario()) == [f"card-{index}" for index in range(6, 1, -1)]


def gated(written):
    """A card write that holds the message's lock until ``release`` is set."""
    release = asyncio.Event()

    async def write(update):
        written.append(card_lines(update))
        if len(written) == 1:
            await release.wait()

    return write, release


def test_a_queued_buttons_write_never_lands_after_the_decision_was_recorded():
    async def scenario():
        board, written = relay_main.Board(), []
        write, release = gated(written)
        message = (CHAT_ID, "card-a")
        first = asyncio.ensure_future(board.show(write, message, relay_main.working_card("123456"), rank=0,
                                                 state="working", phase="early"))
        await asyncio.sleep(0)
        again = asyncio.ensure_future(board.show(write, message, relay_main.again_card("123456", "execute"), rank=0,
                                                 state="again", phase="confirm"))
        await asyncio.sleep(0)
        board.settle(message, PRESS, "allowed")  # the API decided; the invoke answer has not settled yet
        release.set()
        await asyncio.gather(first, again)
        await board.refresh(write, CHAT_ID)
        return written

    assert asyncio.run(scenario()) == [WORKING_LINES, ALLOWED]


def test_a_working_write_queued_before_the_decision_is_dropped_and_the_result_notice_write_lands():
    async def scenario():
        board, written = relay_main.Board(), []
        write, release = gated(written)
        message = (CHAT_ID, "card-a")
        first = asyncio.ensure_future(board.show(write, message, relay_main.working_card("123456"), rank=0,
                                                 state="working", phase="early"))
        await asyncio.sleep(0)
        late = asyncio.ensure_future(board.show(write, message, relay_main.working_card("123456"), rank=0,
                                                state="working", phase="early"))
        await asyncio.sleep(0)  # past its check on entry: it waits on the message's lock
        board.settle(message, PRESS, "allowed")
        notice = asyncio.ensure_future(board.refresh(write, CHAT_ID))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, late, notice)
        return written, results[1], board.slots[message].confirmed

    assert asyncio.run(scenario()) == ([WORKING_LINES, ALLOWED], False, True)


def test_a_confirm_write_queued_behind_a_failed_result_notice_write_still_writes(capsys):
    async def scenario():
        board, written, release = relay_main.Board(), [], asyncio.Event()
        failures = [teams_error(502)]

        async def write(update):
            if not written:
                written.append(card_lines(update))
                await release.wait()
            elif failures:
                raise failures.pop(0)
            else:
                written.append(card_lines(update))

        message = (CHAT_ID, "card-a")
        first = asyncio.ensure_future(board.show(write, message, relay_main.working_card("123456"), rank=0,
                                                 state="working", phase="early"))
        await asyncio.sleep(0)
        board.settle(message, PRESS, "allowed")
        notice = asyncio.ensure_future(board.refresh(write, CHAT_ID))
        await asyncio.sleep(0)
        confirm = asyncio.ensure_future(board.show(write, message, relay_main.done_card("allowed", "123456"), rank=1,
                                                   state="allowed", phase="confirm"))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, notice, confirm)
        return written, results[2], board.slots[message].confirmed

    assert asyncio.run(scenario()) == ([WORKING_LINES, ALLOWED], True, True)
    assert card_writes(capsys.readouterr().out)[1:] == [
        "FA_RELAY_CARD_WRITE state=allowed phase=result_notice ok=False",
        "FA_RELAY_CARD_WRITE state=allowed phase=confirm ok=True"]


def test_an_unexpected_error_in_a_result_notice_write_is_logged_and_does_not_escape(capsys):
    async def scenario():
        board = relay_main.Board()
        board.settle((CHAT_ID, "card-a"), None, "allowed")  # no press recorded: the card cannot be built
        await board.refresh(None, CHAT_ID)
        return board.slots[(CHAT_ID, "card-a")].confirmed

    assert asyncio.run(scenario()) is False
    assert card_writes(capsys.readouterr().out) == [
        "FA_RELAY_CARD_WRITE state=allowed phase=result_notice ok=False error=TypeError"]
