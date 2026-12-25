"""ADR-0020 §3 Action.Execute presses (adaptiveCard/action invokes), sticky decided cards, Teams' Retry-After and the
relay's per-card memory. A fake FA API and a fake Bot Connector; no Azure, Teams or model."""

import asyncio
import contextvars
import json
import re
import time
from types import SimpleNamespace

import aiohttp
import httpx
import pytest
from microsoft_agents.activity import Activity
from starlette.testclient import TestClient

from test_teams_relay import (  # fixture
    API, AUDIENCE, CHAT, GROUP, NO_NEWS, OWNER, TENANT, Clock, Connector, Credential, FakeApi,
                              card_buttons, card_lines, chat, decided, relay_main)
from test_teams_relay_notify import Teams

OTHER_USER = "0e0e0e0e-0000-4000-8000-0000000000cc"
CARD_MESSAGE = "card-msg-1"
ALLOWED = ["✅ 已允許（代碼 123456）"]
WORKING_LINES = ["處理中…（代碼 123456）", NO_NEWS]


# The /decisions body of the 「允許」 press of invoke_body(): the same for its Action.Submit fallback.
DECISION = {"activity_id": "inv-1", "chat_id": CHAT, "user_oid": OWNER, "choice": "allow_once", "code": "123456"}


def invoke_body(choice="allow_once", code="123456", *, activity="inv-1", kind="personal", conversation=CHAT,
                verb="fa_decide", reply_to=CARD_MESSAGE):
    return {"type": "invoke", "name": "adaptiveCard/action", "id": activity, "channelId": "msteams",
            "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"}, "recipient": {"id": "28:relay"},
            "conversation": {"id": conversation, "conversationType": kind, "tenantId": TENANT},
            **({} if reply_to is None else {"replyToId": reply_to}),
            "value": {"action": {"type": "Action.Execute", "verb": verb,
                                 "data": {"fa_choice": choice, "code": code}}}}


def lines(content):
    return [run["text"] for block in content["body"] for run in block["inlines"]]


def is_working_message(answer):
    """A repeat press while the decision runs: a short message that edits no card."""
    return (answer.status == 200 and answer.body["type"] == relay_main.MESSAGE_TYPE
            and answer.body["value"] == relay_main.WORKING)


# Through the real host: the SDK routes the invoke and returns the handler's invoke response as the HTTP answer.
@pytest.fixture
def host(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv(relay_main.CLIENT_ID_KEY, "0e0e0e0e-0000-4000-8000-0000000000aa")
    clients = []

    def start(*replies, mode="execute"):
        fake, clock = FakeApi(*replies), Clock()
        connector = Connector(clock)
        api = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(fake))
        built = relay_main.build_app(api, mode=mode, clock=clock, sleep=clock.sleep)

        async def send(context, activities):
            # The SDK's own send_activities keeps an invoke response for the HTTP answer; this fake replaces it.
            for activity in activities:
                if activity.type == "invokeResponse":
                    context.turn_state[built.adapter.INVOKE_RESPONSE_KEY] = activity
            return await connector(context, [a for a in activities if a.type != "invokeResponse"] or activities)

        built.adapter.send_activities = send
        built.adapter.update_activity = connector.update
        built.adapter._channel_service_client_factory = Teams()
        client = TestClient(built).__enter__()
        clients.append(client)

        def press(body, *, user=OWNER):
            response = client.post("/activity/messages", json=body,
                                   headers={} if user is None else {"x-agent-user-id": user})
            deadline = time.monotonic() + 5
            while built.board.tasks and time.monotonic() < deadline:
                time.sleep(0.01)
            return response

        return SimpleNamespace(press=press, fake=fake, connector=connector, board=built.board, client=client,
                               adapter=built.adapter, clock=clock)

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def test_a_press_answers_processing_then_sends_the_reply_and_puts_the_decided_card(host):
    case = host(decided("allowed", "好。"))
    response = case.press(invoke_body())
    assert response.status_code == 200
    body = response.json()
    assert body["statusCode"] == 200 and body["type"] == "application/vnd.microsoft.card.adaptive"
    assert lines(body["value"]) == WORKING_LINES and "actions" not in body["value"]
    assert case.fake.paths == ["/teams-relay/v1/decisions"]
    assert case.fake.posts[0][1] == DECISION
    assert case.fake.acks == [["1"]]
    assert case.connector.texts() == ["好。"]
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED]
    assert not case.board.tasks and not case.board.flights


def test_an_invoke_without_the_platforms_user_is_refused_without_calling_the_api(host):
    case = host(decided("allowed", "unused"))
    body = case.press(invoke_body(), user=None).json()
    assert body["statusCode"] == 200 and body["value"] == "這個助理只回應它的主人。"
    assert case.fake.posts == []


@pytest.mark.parametrize("change", [{"verb": "other"}, {"code": "12345"}, {"choice": "allow_rule"}])
def test_an_invoke_with_any_other_data_sends_nothing(host, change):
    case = host(decided("allowed", "unused"))
    assert case.press(invoke_body(**change)).json()["value"] == "這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。"
    assert case.fake.posts == []


def test_a_press_the_api_refused_keeps_processing_without_buttons(host):
    case = host(decided(None, "這個助理只回應它的主人。", "refused"))
    body = case.press(invoke_body(), user=OTHER_USER).json()
    assert lines(body["value"]) == WORKING_LINES and "actions" not in body["value"]
    assert case.fake.posts[0][1]["user_oid"] == OTHER_USER
    assert case.connector.texts() == ["這個助理只回應它的主人。"] and case.connector.updates == []


def test_a_group_chat_press_decides_as_typed_answers_text_and_edits_no_card(host):
    case = host(decided("allowed", "好。"))
    body = case.press(invoke_body(kind="groupChat", conversation=GROUP)).json()
    assert body["statusCode"] == 200 and body["value"] == relay_main.WORKING
    assert case.fake.paths == ["/teams-relay/v1/decisions"] and case.connector.updates == []
    assert case.connector.texts() == ["好。"]


def test_a_press_that_decided_nothing_gets_its_buttons_back_once_in_the_current_mode(host):
    case = host(decided(None, "這次沒有送成，請再傳一次同樣的指令。", "failed"))
    assert lines(case.press(invoke_body()).json()["value"]) == WORKING_LINES
    [update] = case.connector.updates
    content = update.attachments[0].content
    assert [action["type"] for action in content["actions"]] == ["Action.Execute"] * 2
    assert {action["verb"] for action in content["actions"]} == {"fa_decide"}


def test_any_failure_inside_the_handler_still_answers_200_with_a_card(host, monkeypatch, capsys):
    async def broken(*args, **kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(relay_main, "invoke_answer", broken)
    case = host(decided("allowed", "unused"))
    response = case.press(invoke_body())
    assert response.status_code == 200 and response.json()["statusCode"] == 200
    assert lines(response.json()["value"]) == [relay_main.UNCONFIRMED]
    assert "FA_RELAY_INVOKE_FAILED error=RuntimeError" in capsys.readouterr().out
    group = case.press(invoke_body(kind="groupChat", conversation=GROUP)).json()
    assert group["statusCode"] == 200 and group["value"] == relay_main.UNCONFIRMED


def test_an_older_client_pressing_the_submit_fallback_sends_the_same_decision_as_the_execute_button(chat):
    content = relay_main.again_card("123456", "execute").content
    assert content["version"] == "1.5"
    actions = content["actions"]
    assert [action["fallback"] for action in actions] == [
        {"type": "Action.Submit", "title": action["title"], "data": action["data"]} for action in actions]
    allow = actions[0]["fallback"]["data"]
    case = chat(decided("allowed", "好。"))
    case.say(None, value=allow, reply_to=CARD_MESSAGE, activity="inv-1")
    assert case.fake.paths == ["/teams-relay/v1/decisions"] and case.fake.posts[0][1] == DECISION


def test_a_later_press_answers_the_decided_card_without_calling_the_api(host):
    case = host(decided("allowed", "好。"), decided("handled", "這張卡已經處理過了。"))
    case.press(invoke_body(activity="inv-1"))
    again = case.press(invoke_body(choice="deny", activity="inv-2")).json()["value"]
    assert lines(again) == ALLOWED
    assert case.fake.paths == ["/teams-relay/v1/decisions"]
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED]


WORDS = "已允許，助理會試著做這一步。結果會送到這段聊天；一直沒收到的話，請到工作台看有沒有執行。"
SAYS = ["✅ 已允許，助理會試著做這一步（代碼 123456）。", "結果會送到這段聊天；一直沒收到的話，請到工作台看有沒有執行。"]
DENIED, SAYS_DENIED = "已拒絕，這一步沒有執行。", ["⛔ 已拒絕，這一步沒有執行（代碼 123456）。"]


def card_only(card, text, state="done"):
    """The API's reply that says no more than what became of the pressed card."""
    status, reply = decided(card, text, state)
    return status, {**reply, "card_only": True}


@pytest.mark.parametrize("reply,shown", [
    (card_only("allowed", WORDS), SAYS), (card_only("denied", DENIED), SAYS_DENIED),
    (card_only("expired", "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。", "failed"),
     ["這張卡已經過期，沒有生效（代碼 123456）。", "還需要的話，請在這裡寫出要做什麼。"])])
def test_a_reply_that_only_says_what_became_of_the_card_is_on_the_card_and_no_message_repeats_it(host, reply, shown):
    case = host(reply)
    case.press(invoke_body())
    assert case.connector.texts() == [] and [card_lines(update) for update in case.connector.updates] == [shown] * 2
    assert lines(case.press(invoke_body(activity="inv-2")).json()["value"]) == shown and len(case.fake.posts) == 1


def test_a_typed_command_and_a_submit_press_still_get_it_as_a_message(chat):
    """A typed command has no card to say it on, and the stream a message press opened needs its final."""
    case = chat(card_only("denied", DENIED))
    assert case.say("拒絕 123456") == DENIED and case.connector.updates == []
    assert case.say(None, value={"fa_choice": "deny", "code": "123456"}, reply_to=CARD_MESSAGE, activity="act-2") == DENIED
    assert card_lines(case.connector.updates[-1]) == SAYS_DENIED


def test_a_submit_press_on_an_old_card_still_works_and_a_later_handled_never_replaces_its_decision(chat):
    case = chat(decided("denied", "已拒絕，這一步沒有執行。"), decided("handled", "這張卡已經處理過了。"))
    assert case.say(None, value={"fa_choice": "deny", "code": "123456"}, reply_to=CARD_MESSAGE,
                    activity="act-1") == "已拒絕，這一步沒有執行。"
    assert card_lines(case.connector.updates[-1]) == ["⛔ 已拒絕（代碼 123456）"]
    case.say(None, value={"fa_choice": "allow_once", "code": "123456"}, reply_to=CARD_MESSAGE, activity="act-2")
    assert [card_lines(update) for update in case.connector.updates] == [["⛔ 已拒絕（代碼 123456）"]]
    assert all(card_buttons(update) == [] for update in case.connector.updates)


# Directly on on_invoke: a slow API, concurrent presses and the follow-up task, with the request context faked.
USER = contextvars.ContextVar("user")


class SlowApi:
    def __init__(self, *replies):
        self.replies, self.posts, self.gate = list(replies), [], asyncio.Event()

    async def __call__(self, request):
        self.posts.append(json.loads(request.content))
        await self.gate.wait()
        reply = self.replies[0] if len(self.replies) == 1 else self.replies.pop(0)
        return httpx.Response(reply[0], json=reply[1])


class Later:
    def __init__(self, bot):
        self.bot = bot

    async def send_activity(self, activity):
        if self.bot.send_gate is not None:
            await self.bot.send_gate.wait()
        self.bot.sent.append(activity)

    async def update_activity(self, activity):
        if self.bot.failed_updates:
            self.bot.failed_updates -= 1
            raise RuntimeError("synthetic")
        self.bot.updates.append(activity)


class Bot:
    def __init__(self, failed_updates=0, send_gate=None):
        self.sent, self.updates, self.answers, self.failed_updates = [], [], [], failed_updates
        self.send_gate = send_gate
        self.connection_config = {relay_main.CLIENT_ID_KEY: "app"}
        self.adapter = SimpleNamespace(continue_conversation=self.continue_conversation)

    async def continue_conversation(self, app_id, continuation, callback):
        assert continuation.type == "event" and continuation.conversation.id == CHAT
        await callback(Later(self))


@pytest.fixture
def direct(monkeypatch):
    monkeypatch.setattr(relay_main, "get_request_context", lambda: SimpleNamespace(user_id=USER.get()))

    def run(scenario):
        return asyncio.run(asyncio.wait_for(scenario(), 10))

    return run


def start(api, board, bot, body, user=OWNER):
    USER.set(user)
    answers = []

    async def send_activity(activity):
        answers.append(activity.value)

    context = SimpleNamespace(activity=Activity.model_validate(body), send_activity=send_activity)
    fa = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(api))
    task = asyncio.ensure_future(relay_main.on_invoke(fa, board, bot, context, clock=time.monotonic,
                                                      sleep=lambda _: asyncio.sleep(0)))
    return task, answers


async def drain(board):
    while board.tasks:
        await asyncio.gather(*board.tasks)
        await asyncio.sleep(0)  # a done task leaves the board in a callback, which gathering done tasks never lets run


def test_what_the_card_was_to_say_is_sent_when_teams_does_not_take_the_card(direct):
    async def scenario():
        api, board, bot = SlowApi(card_only("allowed", WORDS)), relay_main.Board(), Bot(failed_updates=2)
        api.gate.set()
        await start(api, board, bot, invoke_body())[0]
        await drain(board)
        assert [activity.text for activity in bot.sent] == [WORDS]
        assert [card_lines(update) for update in bot.updates] == [SAYS]  # tried again after the message

    direct(scenario)


@pytest.mark.parametrize("choices,sent,shown", [
    (("allow_once", "deny"), ["這張卡已經處理過了。"], SAYS),
    # The card then shows the state the other press's answer named, without the words: a message has them.
    (("deny", "allow_once"), [WORDS, "這張卡已經處理過了。"], ALLOWED)])
def test_two_presses_of_one_card_lose_neither_answer_whichever_comes_first(direct, choices, sent, shown):
    async def scenario():
        replies = {"allow_once": card_only("allowed", WORDS), "deny": decided("allowed", "這張卡已經處理過了。", "failed")}
        api, board, bot = SlowApi(*map(replies.get, choices)), relay_main.Board(sleep=lambda _: asyncio.sleep(0)), Bot()
        for choice in choices:
            await start(api, board, bot, invoke_body(choice, activity=f"inv-{choice}"))[0]
            await asyncio.sleep(0.05)
        assert len(api.posts) == 2
        api.gate.set()
        await drain(board)
        assert sorted(activity.text for activity in bot.sent) == sorted(sent)
        assert {tuple(card_lines(update)) for update in bot.updates} == {tuple(shown)}

    direct(scenario)


def timings(out):
    return [re.search(r"ms=(\d+) outcome=(\w+) first=(\w+)$", line).groups()
            for line in out.splitlines() if line.startswith("FA_RELAY_INVOKE_TIMING")]


def test_a_press_answers_processing_while_the_api_still_decides_and_later_presses_never_wait(direct, capsys):
    async def scenario():
        api, board, bot = SlowApi(decided("allowed", "好。")), relay_main.Board(), Bot()
        started = time.monotonic()
        task, answers = start(api, board, bot, invoke_body(activity="inv-1"))
        await task
        assert time.monotonic() - started < 0.5
        [answer] = answers
        assert answer.status == 200 and lines(answer.body["value"]) == WORKING_LINES
        assert "actions" not in answer.body["value"]
        await asyncio.sleep(0.05)
        assert api.posts == [DECISION] and not api.gate.is_set()
        presses = [start(api, board, bot, invoke_body(activity=activity)) for activity in ("inv-2", "inv-3")]
        await asyncio.gather(*(task for task, _ in presses))
        assert all(is_working_message(answers[0]) for _, answers in presses)
        assert len(api.posts) == 1 and bot.updates == []
        api.gate.set()
        await drain(board)
        assert [activity.text for activity in bot.sent] == ["好。"]
        [update] = bot.updates
        assert update.id == CARD_MESSAGE and card_lines(update) == ALLOWED
        assert not board.tasks and not board.flights
        task, answers = start(api, board, bot, invoke_body(activity="inv-4"))
        await task
        assert lines(answers[0].body["value"]) == ALLOWED and len(api.posts) == 1 and len(bot.updates) == 1

    direct(scenario)
    rows = timings(capsys.readouterr().out)
    assert [row[1:] for row in rows] == [("working", "True"), ("working", "False"), ("working", "False"),
                                         ("cached", "False")]  # a repeat press edits no card
    assert all(int(row[0]) < 500 for row in rows)


@pytest.mark.parametrize("state,shown", [("expired", "已過期（代碼 123456）"), ("denied", "⛔ 已拒絕（代碼 123456）")])
def test_a_press_after_an_expired_or_denied_decision_answers_it_without_calling_the_api(direct, state, shown):
    async def scenario():
        api, board, bot = SlowApi(decided(state, "unused")), relay_main.Board(), Bot()
        api.gate.set()
        await start(api, board, bot, invoke_body(activity="inv-1"))[0]
        await drain(board)
        task, answers = start(api, board, bot, invoke_body(activity="inv-2"))
        await task
        assert lines(answers[0].body["value"]) == [shown] and len(api.posts) == 1
        assert [card_lines(update) for update in bot.updates] == [[shown]]

    direct(scenario)


@pytest.mark.parametrize("change,user", [({}, OTHER_USER), ({"code": "654321"}, OWNER),
                                         ({"reply_to": "card-msg-2"}, OWNER)])
def test_a_press_by_another_user_or_code_or_on_another_card_asks_the_api(direct, change, user):
    async def scenario():
        api, board, bot = SlowApi(decided("allowed", "好。")), relay_main.Board(), Bot()
        api.gate.set()
        await start(api, board, bot, invoke_body(activity="inv-1"))[0]
        await drain(board)
        task, answers = start(api, board, bot, invoke_body(activity="inv-2", **change), user=user)
        await task
        assert lines(answers[0].body["value"]) != ALLOWED
        await drain(board)
        assert len(api.posts) == 2
        assert (api.posts[1]["user_oid"], api.posts[1]["code"]) == (user, change.get("code", "123456"))

    direct(scenario)


def test_a_press_without_the_platforms_user_never_reads_a_decided_card(direct):
    async def scenario():
        api, board, bot = SlowApi(decided("allowed", "好。")), relay_main.Board(), Bot()
        api.gate.set()
        await start(api, board, bot, invoke_body(activity="inv-1"))[0]
        await drain(board)
        task, answers = start(api, board, bot, invoke_body(activity="inv-2"), user=None)
        await task
        assert answers[0].body["value"] == relay_main.NOT_OWNER and len(api.posts) == 1

    direct(scenario)


def test_duplicate_presses_of_one_user_share_one_decision_and_other_users_do_not(direct):
    async def scenario():
        api, board, bot = SlowApi(decided("allowed", "好。")), relay_main.Board(), Bot()
        first = start(api, board, bot, invoke_body(activity="inv-1"))
        second = start(api, board, bot, invoke_body(activity="inv-2"))
        other = start(api, board, bot, invoke_body(activity="inv-3"), user=OTHER_USER)
        await asyncio.gather(first[0], second[0], other[0])
        assert all(lines(answers[0].body["value"]) == WORKING_LINES for _, answers in (first, other))
        assert is_working_message(second[1][0])
        await asyncio.sleep(0.05)
        api.gate.set()
        await drain(board)
        assert sorted(post["user_oid"] for post in api.posts) == sorted([OWNER, OTHER_USER])
        assert [activity.text for activity in bot.sent] == ["好。", "好。"]
        assert {tuple(card_lines(update)) for update in bot.updates} == {tuple(ALLOWED)}
        assert not board.tasks and not board.flights

    direct(scenario)


def test_the_follow_up_is_bounded_and_leaves_no_task_or_flight(direct, monkeypatch, capsys):
    monkeypatch.setattr(relay_main, "FOLLOW_UP_SECONDS", 0.3)

    async def scenario():
        api, board, bot = SlowApi(decided("allowed", "好。")), relay_main.Board(), Bot()
        task, answers = start(api, board, bot, invoke_body())
        await task
        assert lines(answers[0].body["value"]) == WORKING_LINES
        await drain(board)
        assert not board.tasks and not board.flights and bot.sent == [] and bot.updates == []

    direct(scenario)
    assert "FA_RELAY_FOLLOW_UP_FAILED error=TimeoutError" in capsys.readouterr().out


def test_a_card_decided_while_the_turn_still_runs_is_put_in_place_once(direct):
    async def scenario():
        api = SlowApi((200, {"state": "running", "text": "還在跑。", "card": "allowed"}), decided(None, "好。"))
        api.gate.set()
        board, bot = relay_main.Board(), Bot()
        task, answers = start(api, board, bot, invoke_body())
        await task
        assert lines(answers[0].body["value"]) == WORKING_LINES
        await drain(board)
        assert [card_lines(update) for update in bot.updates] == [ALLOWED]
        assert [activity.text for activity in bot.sent] == ["好。"]

    direct(scenario)


# Board and put: Teams' Retry-After, coalescing and the sticky decided state.
def teams_error(status, retry_after=None):
    return aiohttp.ClientResponseError(SimpleNamespace(real_url="https://smba.example.test/"), (), status=status,
                                       headers={} if retry_after is None else {"Retry-After": retry_after})


class Writes:
    def __init__(self, *errors):
        self.errors, self.done = list(errors), []

    async def __call__(self, activity):
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        self.done.append(activity)


MESSAGE = (CHAT, CARD_MESSAGE)


def show(board, writes, attachment, rank):
    return board.show(writes, MESSAGE, attachment, rank=rank, state="allowed" if rank else "working", phase="early")


def test_a_decided_card_waits_out_teams_retry_after_on_429_and_503(capsys):
    clock = Clock()
    board, writes = relay_main.Board(clock, clock.sleep), Writes(teams_error(429, "3"), teams_error(503, "2"))
    assert asyncio.run(show(board, writes, relay_main.done_card("allowed", "123456"), 1))
    assert clock.sleeps == [3.0, 2.0] and len(writes.done) == 1
    out = capsys.readouterr().out
    assert "FA_RELAY_CARD_UPDATE_FAILED error=ClientResponseError status=429 retry_after=3.0 attempt=1" in out
    assert "status=503 retry_after=2.0 attempt=2" in out and "123456" not in out


def test_retry_after_is_capped_per_wait_and_by_a_total_budget():
    clock = Clock()
    board, writes = relay_main.Board(clock, clock.sleep), Writes(*[teams_error(429, "600")] * 10)
    assert not asyncio.run(show(board, writes, relay_main.done_card("allowed", "123456"), 1))
    assert clock.sleeps == [relay_main.RETRY_AFTER_CAP] * 3
    assert sum(clock.sleeps) <= relay_main.RETRY_AFTER_BUDGET and writes.done == []
    assert len(writes.errors) == 10 - 4  # the budget spent: no further immediate tries


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "0.1"])
def test_a_zero_negative_or_odd_retry_after_waits_the_default_and_stops_after_a_bounded_number_of_tries(value):
    clock = Clock()
    board, writes = relay_main.Board(clock, clock.sleep), Writes(*[teams_error(429, value)] * 100)
    assert not asyncio.run(show(board, writes, relay_main.done_card("allowed", "123456"), 1))
    assert 100 - len(writes.errors) == relay_main.UPDATE_ATTEMPTS
    assert clock.sleeps == [relay_main.RETRY_AFTER_DEFAULT] * (relay_main.UPDATE_ATTEMPTS - 1)


def test_the_processing_card_never_waits_for_retry_after():
    clock = Clock()
    board, writes = relay_main.Board(clock, clock.sleep), Writes(teams_error(429, "5"))
    assert not asyncio.run(show(board, writes, relay_main.working_card("123456"), 0))
    assert clock.sleeps == []


def test_writes_waiting_on_one_card_coalesce_to_the_latest_and_never_fall_back_to_processing():
    async def scenario():
        board, gate, done = relay_main.Board(), asyncio.Event(), []

        async def write(activity):
            if not done:
                await gate.wait()
            done.append(card_lines(activity))

        first = asyncio.ensure_future(show(board, write, relay_main.working_card("123456"), 0))
        await asyncio.sleep(0)
        again = asyncio.ensure_future(show(board, write, relay_main.again_card("123456", "execute"), 0))
        final = asyncio.ensure_future(show(board, write, relay_main.done_card("allowed", "123456"), 1))
        await asyncio.sleep(0)
        late = await show(board, write, relay_main.working_card("123456"), 0)
        gate.set()
        await asyncio.gather(first, again, final)
        return done, late

    done, late = asyncio.run(scenario())
    assert done == [WORKING_LINES, ALLOWED] and late is False


PRESS = (OWNER, "123456")


def test_a_decided_state_sticks_and_handled_only_shows_on_an_undecided_card():
    board = relay_main.Board()
    assert board.settle("m1", PRESS, "allowed") == "allowed"
    assert board.settle("m1", PRESS, "handled") == "allowed" and board.settle("m1", PRESS, "denied") == "allowed"
    assert board.settle("m2", PRESS, "handled") == "handled" and board.settle("m2", PRESS, "expired") == "expired"


@pytest.mark.parametrize("other", [(OWNER, "654321"), (OTHER_USER, "123456")])
def test_a_decided_state_sticks_only_for_the_same_user_and_code(other):
    board = relay_main.Board()
    board.settle(MESSAGE, PRESS, "allowed")
    assert board.shown(MESSAGE, other) is None
    assert board.settle(MESSAGE, other, "handled") == "handled"
    assert board.shown(MESSAGE, PRESS) == "allowed"


def test_the_board_is_bounded_by_size_and_age(monkeypatch):
    monkeypatch.setattr(relay_main, "BOARD_SIZE", 3)
    clock = Clock()
    board = relay_main.Board(clock, clock.sleep)
    for index in range(5):
        board.settle(f"m{index}", PRESS, "allowed")
    assert list(board.slots) == ["m2", "m3", "m4"]
    clock.now += relay_main.BOARD_SECONDS + 1
    assert board.shown("m4", PRESS) is None
    board.settle("m9", PRESS, "denied")
    assert list(board.slots) == ["m9"]


def test_a_full_board_skips_a_slot_being_written_and_evicts_the_next_oldest(monkeypatch):
    monkeypatch.setattr(relay_main, "BOARD_SIZE", 3)

    async def scenario():
        board = relay_main.Board()
        for index in range(3):
            board.settle(f"m{index}", PRESS, "allowed")
        async with board.slots["m0"].lock:
            board.settle("m3", PRESS, "allowed")
            board.settle("m4", PRESS, "allowed")
            return list(board.slots)

    assert asyncio.run(scenario()) == ["m0", "m3", "m4"]


@pytest.mark.parametrize("value,expected", [(None, "execute"), ("", "execute"), ("execute", "execute"),
                                            ("submit", "submit")])
def test_the_button_mode_defaults_to_execute(value, expected):
    assert relay_main.button_mode({} if value is None else {relay_main.BUTTON_MODE_ENV: value}) == expected


@pytest.mark.parametrize("value", ["Execute", "1", "both"])
def test_any_other_button_mode_stops_startup(value):
    with pytest.raises(ValueError):
        relay_main.button_mode({relay_main.BUTTON_MODE_ENV: value})


def test_the_button_mode_does_not_change_the_card_text():
    execute, submit = (relay_main.again_card("123456", mode).content for mode in ("execute", "submit"))
    assert execute["body"] == submit["body"]
    assert [action["data"] for action in execute["actions"]] == [action["data"] for action in submit["actions"]]


# The real SDK adapter in the follow-up: an error past a proactive callback would reach its on_turn_error, which posts
# "Exception caught : <error and URL>" into the chat and returns as if the send or update had worked.
def test_a_failed_follow_up_reply_is_logged_and_not_acknowledged_and_posts_no_sdk_error(host, capsys):
    case = host((200, {"state": "done", "text": "好。", "card": "allowed", "confirm": ["rid-result"]}))
    sends, errors = case.adapter.send_activities, [teams_error(502)]

    async def flaky(context, activities):
        if errors and any(activity.type == "message" for activity in activities):
            raise errors.pop(0)
        return await sends(context, activities)

    case.adapter.send_activities = flaky
    assert lines(case.press(invoke_body()).json()["value"]) == WORKING_LINES
    out = capsys.readouterr().out
    assert "FA_RELAY_SEND_FAILED error=ClientResponseError" in out
    assert case.fake.paths == ["/teams-relay/v1/decisions"]
    assert not any("Exception caught" in (text or "") for text in case.connector.texts())
    assert "smba.example.test" not in out
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED]


def test_a_throttled_follow_up_card_update_waits_out_retry_after_through_the_real_adapter(host, capsys):
    case = host(decided("allowed", "好。"))
    updates, errors = case.adapter.update_activity, [teams_error(429, "3")]

    async def throttled(context, activity):
        if errors:
            raise errors.pop(0)
        return await updates(context, activity)

    case.adapter.update_activity = throttled
    assert lines(case.press(invoke_body()).json()["value"]) == WORKING_LINES
    out = capsys.readouterr().out
    assert "FA_RELAY_CARD_UPDATE_FAILED error=ClientResponseError status=429 retry_after=3.0 attempt=1" in out
    assert case.clock.sleeps == [relay_main.INVOKE_SETTLE_SECONDS, 3.0]  # the invoke answer settles, then Retry-After
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED]
    assert case.connector.texts() == ["好。"]
    assert "smba.example.test" not in out


def test_a_refused_press_on_a_decided_card_never_shows_that_decision(host):
    case = host(decided("allowed", "好。"), decided(None, "這個助理只回應它的主人。", "refused"))
    case.press(invoke_body(activity="inv-1"))
    body = case.press(invoke_body(activity="inv-2"), user=OTHER_USER).json()
    assert lines(body["value"]) == WORKING_LINES
    assert [post[1]["user_oid"] for post in case.fake.posts] == [OWNER, OTHER_USER]
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED]


@pytest.mark.parametrize("card,shown", [("handled", "已處理過（代碼 654321）"), ("denied", "⛔ 已拒絕（代碼 654321）")])
def test_another_code_on_a_decided_card_shows_its_own_outcome_not_that_decision(host, card, shown):
    case = host(decided("allowed", "好。"), decided(card, "unused"))
    case.press(invoke_body(activity="inv-1"))
    assert lines(case.press(invoke_body(code="654321", activity="inv-2")).json()["value"]) == [
        "處理中…（代碼 654321）", NO_NEWS]
    assert [post[1]["code"] for post in case.fake.posts] == ["123456", "654321"]
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED, [shown]]


def test_a_press_landing_as_a_failed_decision_ends_gets_the_buttons_back_not_processing(direct, monkeypatch, capsys):
    async def broken(*args, **kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(relay_main, "answer", broken)

    async def scenario():
        board, bot = relay_main.Board(), Bot()
        first, first_answers = start(SlowApi(), board, bot, invoke_body(activity="inv-1"))
        # One loop turn later: the second press runs after the shared decision failed, before its flight is cleared.
        await asyncio.sleep(0)
        second, second_answers = start(SlowApi(), board, bot, invoke_body(activity="inv-2"))
        await asyncio.gather(first, second)
        await drain(board)
        assert lines(first_answers[0].body["value"]) == WORKING_LINES
        content = second_answers[0].body["value"]
        assert lines(content) == ["請按「允許」或「拒絕」（代碼 123456）。"] and len(content["actions"]) == 2
        [update] = bot.updates
        assert len(card_buttons(update)) == 2 and bot.sent == []

    direct(scenario)
    out = capsys.readouterr().out
    assert "FA_RELAY_INVOKE_FAILED error=RuntimeError" in out
    assert [row[1:] for row in timings(out)] == [("working", "True"), ("failed", "False")]


def test_a_decision_that_fails_after_processing_was_shown_gets_its_buttons_back(direct, monkeypatch):
    async def late_failure(*args, **kwargs):
        await asyncio.sleep(0.3)
        raise RuntimeError("synthetic")

    monkeypatch.setattr(relay_main, "answer", late_failure)

    async def scenario():
        board, bot = relay_main.Board(), Bot()
        task, answers = start(SlowApi(), board, bot, invoke_body())
        await task
        assert lines(answers[0].body["value"]) == WORKING_LINES
        await drain(board)
        [update] = bot.updates
        assert update.id == CARD_MESSAGE and len(card_buttons(update)) == 2 and bot.sent == []

    direct(scenario)


def test_a_follow_up_timeout_leaves_every_press_sharing_the_decision_without_buttons_and_raises_nowhere(direct,
                                                                                                         monkeypatch):
    monkeypatch.setattr(relay_main, "FOLLOW_UP_SECONDS", 0.3)

    async def scenario():
        api, board, bot = SlowApi(decided("allowed", "好。")), relay_main.Board(), Bot()
        first = start(api, board, bot, invoke_body(activity="inv-1"))
        second = start(api, board, bot, invoke_body(activity="inv-2"))
        USER.set(OWNER)
        typed = relay_main.decide(relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(api)),
                                  board, Activity.model_validate(invoke_body()), OWNER, CARD_MESSAGE,
                                  relay_main.Decision("allow_once", "123456"))
        outcomes = await asyncio.gather(first[0], second[0], typed, return_exceptions=True)
        await drain(board)
        assert outcomes[:2] == [None, None] and outcomes[2][0] == relay_main.UNCONFIRMED
        assert lines(first[1][0].body["value"]) == WORKING_LINES and is_working_message(second[1][0])
        # Given up, not failed: the decision may still land, so the card gets no buttons to press it again.
        assert bot.updates == [] and bot.sent == []
        assert len(api.posts) == 1 and not board.tasks and not board.flights

    direct(scenario)


def test_a_press_on_a_card_already_decided_answers_the_decision_without_calling_the_api(direct, monkeypatch):
    calls = []

    async def counted(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("synthetic")

    monkeypatch.setattr(relay_main, "answer", counted)

    async def scenario():
        board, bot = relay_main.Board(), Bot()
        board.settle(MESSAGE, PRESS, "allowed")
        task, answers = start(SlowApi(), board, bot, invoke_body())
        await task
        await drain(board)
        content = answers[0].body["value"]
        assert lines(content) == ALLOWED and "actions" not in content
        assert calls == [] and bot.sent == [] and bot.updates == [] and not board.flights

    direct(scenario)


def test_a_decision_that_fails_after_its_card_was_decided_still_puts_the_decided_card(direct, monkeypatch):
    async def decided_then_failed(*args, on_card, **kwargs):
        await asyncio.sleep(0.3)
        await on_card("allowed")
        raise RuntimeError("synthetic")

    monkeypatch.setattr(relay_main, "answer", decided_then_failed)

    async def scenario():
        board, bot = relay_main.Board(), Bot(failed_updates=2)
        task, answers = start(SlowApi(), board, bot, invoke_body())
        await task
        assert lines(answers[0].body["value"]) == WORKING_LINES
        await drain(board)
        [update] = bot.updates
        assert card_lines(update) == ALLOWED and card_buttons(update) == []

    direct(scenario)


def test_a_press_while_the_reply_is_still_going_out_finds_the_decision_without_another_api_call(direct):
    async def scenario():
        gate = asyncio.Event()
        api, board, bot = SlowApi(decided("allowed", "好。")), relay_main.Board(), Bot(send_gate=gate)
        api.gate.set()
        task, answers = start(api, board, bot, invoke_body(activity="inv-1"))
        await task
        # The API has decided; the follow-up is stuck sending the reply, so the flight is over but nothing was written.
        for _ in range(50):
            await asyncio.sleep(0.01)
            if not board.flights:
                break
        assert not board.flights and board.tasks and bot.sent == [] and bot.updates == []
        task, answers = start(api, board, bot, invoke_body(activity="inv-2"))
        await task
        assert lines(answers[0].body["value"]) == ALLOWED and len(api.posts) == 1
        gate.set()
        await drain(board)
        assert [activity.text for activity in bot.sent] == ["好。"] and len(api.posts) == 1
        assert [card_lines(update) for update in bot.updates] == [ALLOWED]

    direct(scenario)
