"""ADR-0020 補充: a waiting reply's own interactive cards get the card notice's buttons in a one-to-one chat. The relay's
real ASGI app against a fake FA API and a fake Bot Connector; no Azure, Teams or model."""

import asyncio
import re
import time
from types import SimpleNamespace

import httpx
import pytest
from microsoft_agents.activity import Activity

from test_teams_relay import API, AUDIENCE, CHAT, GROUP, OWNER, TENANT, Credential, card_buttons, card_lines, decided, \
    relay_main
from test_teams_relay_invoke import (  # fixture
    ALLOWED, CARD_MESSAGE, DECISION, USER, Bot, SlowApi, direct, drain, host, invoke_body, lines, start)

TURNS, DECISIONS = relay_main.PATH, relay_main.DECISIONS_PATH
LINE = "這一步需要你批准（shell）。允許請回覆「允許 {code}」，拒絕請回覆「拒絕 {code}」；也可以到工作台處理。"
HANDLED = "這個項目已處理過。"


def waiting(*codes, listed=True):
    """A needs_approval reply for ``codes``; ``listed`` false is an API without the flag (or older)."""
    return 200, {"state": "needs_approval", "text": "\n".join(LINE.format(code=code) for code in codes),
                 **({"approvals": [{"code": code, "summary": "（shell）"} for code in codes]} if listed else {})}


def message(text=None, *, activity="act-1", kind="personal", conversation=CHAT, value=None, reply_to=None):
    return {"type": "message", "id": activity, **({} if text is None else {"text": text}), "channelId": "msteams",
            "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"}, "recipient": {"id": "28:relay"},
            "conversation": {"id": conversation, "conversationType": kind, "tenantId": TENANT},
            **({} if value is None else {"value": value}), **({} if reply_to is None else {"replyToId": reply_to})}


def messages(case):
    return [activity for activity in case.connector.sent if activity.type == "message"]


def approval_card(activity, code, mode="execute"):
    [attachment] = activity.attachments
    assert activity.text is None and attachment.content_type == relay_main.CARD_TYPE
    assert lines(attachment.content) == [f"這一步需要你批准（shell）（代碼 {code}）。"]
    actions = attachment.content["actions"]
    assert [(action["type"], action.get("verb")) for action in actions] == [
        ("Action.Execute", relay_main.VERB) if mode == "execute" else ("Action.Submit", None)] * 2
    assert card_buttons(activity) == [(title, {"fa_choice": choice, "code": code}) for title, choice in relay_main.BUTTONS]


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_one_to_one_reply_waiting_for_cards_sends_its_text_then_one_button_card_each(host, mode, capsys):
    case = host(waiting("301355", "066836"), mode=mode)
    case.press(message("寄信給 Neal"))
    text, first, second = messages(case)
    assert text.text == LINE.format(code="301355") + "\n" + LINE.format(code="066836") and not text.attachments
    approval_card(first, "301355", mode)
    approval_card(second, "066836", mode)
    assert "FA_RELAY_APPROVAL_CARDS count=2 sent=2" in capsys.readouterr().out


def test_a_long_url_on_a_card_can_wrap_so_the_cut_summary_keeps_its_ellipsis(host):
    """Dev 2026-12-15: an unbroken URL ran past the card's edge and took the summary's 「…」 with it."""
    url = "https://example.com/" + "aB3x9Qz7" * 10
    summary = f"（排程：每天 09:10（Asia/Taipei）執行：查看 {url}…）"
    status, reply = waiting("301355")
    case = host((status, {**reply, "approvals": [{"code": "301355", "summary": summary}]}))
    case.press(message("每天看文章"))
    _, card = messages(case)
    [line] = lines(card.attachments[0].content)
    assert max(len(run) for run in re.findall(r"[!-~]+", line)) == 32
    assert line.replace("\u200b", "") == f"這一步需要你批准{summary}（代碼 301355）。"
    assert card_buttons(card) == [(title, {"fa_choice": choice, "code": "301355"}) for title, choice in relay_main.BUTTONS]


@pytest.mark.parametrize("kind,conversation", [("groupChat", GROUP), ("channel", GROUP)])
def test_a_group_chat_or_channel_gets_the_text_only(host, kind, conversation):
    case = host(waiting("301355"))
    case.press(message("寄信給 Neal", kind=kind, conversation=conversation))
    assert [(activity.text, activity.attachments) for activity in messages(case)] == [(LINE.format(code="301355"), None)]


def test_a_reply_from_an_api_without_the_flag_is_its_text_only(host):
    case = host(waiting("301355", listed=False))
    case.press(message("寄信給 Neal"))
    assert [activity.text for activity in messages(case)] == [LINE.format(code="301355")]


def test_past_the_cap_the_text_alone_carries_the_other_commands(host):
    codes = ["100001", "100002", "100003", "100004"]
    case = host(waiting(*codes))
    case.press(message("寄信給 Neal"))
    text, *cards = messages(case)
    assert all(LINE.format(code=code) in text.text for code in codes)
    assert [card_buttons(item)[0][1]["code"] for item in cards] == codes[:relay_main.MAX_APPROVAL_CARDS]


@pytest.mark.parametrize("listed", [[{"code": "12345", "summary": "x"}], "301355", [{"code": "301355"}]])
def test_a_malformed_list_sends_the_text_only(host, listed):
    status, reply = waiting("301355")
    case = host((status, {**reply, "approvals": listed}))
    case.press(message("寄信給 Neal"))
    assert [activity.text for activity in messages(case)] == [LINE.format(code="301355")]


def unsent(*codes):
    return "\n".join(relay_main.CARD_UNSENT.format(summary="（shell）", code=code) for code in codes)


def test_cards_teams_refused_are_followed_by_their_typed_commands(host, capsys):
    case = host(waiting("301355", "066836"))
    send = case.adapter.send_activities

    async def refuse_cards(context, activities):
        if any(activity.attachments for activity in activities):
            raise RuntimeError("synthetic Teams refusal")
        return await send(context, activities)

    case.adapter.send_activities = refuse_cards
    case.press(message("寄信給 Neal"))
    assert [activity.text for activity in messages(case)] == [
        LINE.format(code="301355") + "\n" + LINE.format(code="066836"), unsent("301355", "066836")]
    out = capsys.readouterr().out
    assert "FA_RELAY_APPROVAL_CARDS count=2 sent=0" in out and "FA_RELAY_SEND_FAILED" not in out


def test_when_the_typed_commands_cannot_go_either_the_reply_text_stays_and_it_is_logged(host, capsys):
    case = host(waiting("301355"))
    send = case.adapter.send_activities

    async def refuse_cards_and_typed(context, activities):
        if any(activity.attachments or (activity.text or "") == unsent("301355") for activity in activities):
            raise RuntimeError("synthetic Teams refusal")
        return await send(context, activities)

    case.adapter.send_activities = refuse_cards_and_typed
    case.press(message("寄信給 Neal"))
    assert [activity.text for activity in messages(case)] == [LINE.format(code="301355")]
    out = capsys.readouterr().out
    assert "FA_RELAY_APPROVAL_TYPED_FAILED" in out and "FA_RELAY_SEND_FAILED" not in out


def test_only_the_card_that_failed_gets_its_typed_commands(host):
    case = host(waiting("100001", "100002", "100003"))
    send = case.adapter.send_activities

    async def refuse_second(context, activities):
        if any(card_buttons(activity)[0][1]["code"] == "100002" for activity in activities if activity.attachments):
            raise RuntimeError("synthetic Teams refusal")
        return await send(context, activities)

    case.adapter.send_activities = refuse_second
    case.press(message("寄信給 Neal"))
    _, first, third, typed = messages(case)
    approval_card(first, "100001")
    approval_card(third, "100003")
    assert typed.text == unsent("100002") and not typed.attachments


def test_cards_cut_off_by_the_time_limit_get_their_typed_commands(host, monkeypatch):
    monkeypatch.setattr(relay_main, "BUTTON_SECONDS", 0.2)
    case = host(waiting("100001", "100002", "100003"))
    send = case.adapter.send_activities

    async def stall_after_first(context, activities):
        if any(activity.attachments and card_buttons(activity)[0][1]["code"] != "100001" for activity in activities):
            await asyncio.sleep(1)
        return await send(context, activities)

    case.adapter.send_activities = stall_after_first
    case.press(message("寄信給 Neal"))
    _, first, typed = messages(case)
    approval_card(first, "100001")
    assert typed.text == unsent("100002", "100003")


def test_three_cards_are_the_most_a_reply_gets_and_all_three_go(host, capsys):
    codes = ["100001", "100002", "100003"]
    case = host(waiting(*codes))
    case.press(message("寄信給 Neal"))
    _, *cards = messages(case)
    for item, code in zip(cards, codes, strict=True):
        approval_card(item, code)
    assert "FA_RELAY_APPROVAL_CARDS count=3 sent=3" in capsys.readouterr().out


def test_a_press_sends_the_typed_commands_body(host):
    case = host(decided("allowed", "好。"))
    case.press(message("允許 123456", activity="inv-1"))
    case.press(invoke_body())
    case.press(message(activity="inv-1", value={"fa_choice": "allow_once", "code": "123456"}, reply_to="card-msg-2"))
    assert case.fake.paths == [DECISIONS] * 3
    assert [body for _, body in case.fake.posts] == [DECISION] * 3


def test_the_continued_turn_waiting_again_comes_once_with_its_new_card(host):
    case = host((200, {**waiting("066836")[1], "card": "allowed"}))
    case.press(invoke_body())
    text, new = messages(case)
    assert text.text == LINE.format(code="066836")
    approval_card(new, "066836")
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED]
    assert len(case.fake.posts) == 1


def test_the_continued_turns_result_comes_once_after_a_press(host):
    case = host(decided("allowed", "三件事。"))
    case.press(invoke_body())
    assert case.connector.texts() == ["三件事。"]
    assert [card_lines(update) for update in case.connector.updates] == [ALLOWED]


def test_a_press_after_the_typed_command_says_handled_and_shows_the_saved_choice(host):
    case = host(decided("denied", HANDLED, "failed"))
    case.press(invoke_body("allow_once"))
    assert case.connector.texts() == [HANDLED]
    assert [card_lines(update) for update in case.connector.updates] == [["⛔ 已拒絕（代碼 123456）"]]
    # Sticky: the same press again reads the board, never the API, and the card never flips.
    body = case.press(invoke_body("allow_once", activity="inv-2")).json()
    assert lines(body["value"]) == ["⛔ 已拒絕（代碼 123456）"] and len(case.fake.posts) == 1


def test_the_command_typed_after_a_press_gets_the_already_handled_text_and_no_card(host):
    case = host(decided("allowed", HANDLED, "failed"))
    case.press(message("允許 123456", activity="act-9"))
    assert [(activity.text, activity.attachments) for activity in messages(case)] == [(HANDLED, None)]
    assert case.connector.updates == []


# Directly on on_message and on_invoke: presses of one card joined on one in-flight decision, with a slow API.
class Logged(list):
    """A Bot's sent or updates list that also records each write, in order, in one log shared by every writer."""

    def __init__(self, kind, log):
        super().__init__()
        self.kind, self.log = kind, log

    def append(self, item):
        super().append(item)
        self.log.append((self.kind, item))


class Chat:
    """An on_message context in the one-to-one chat; its sends and card updates go to the shared log."""

    def __init__(self, body, log):
        self.activity = Activity.model_validate(body)
        self.sent, self.updates = Logged("send", log), Logged("update", log)
        self.streaming_response = SimpleNamespace(is_streaming_channel=False)

    async def send_activity(self, activity):
        self.sent.append(activity)

    async def update_activity(self, activity):
        self.updates.append(activity)


def submit_press(api, board, activity, log):
    USER.set(OWNER)
    body = message(activity=activity, value={"fa_choice": "allow_once", "code": "123456"}, reply_to=CARD_MESSAGE)
    fa = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(api))
    return asyncio.ensure_future(relay_main.on_message(fa, Chat(body, log), board=board, mode="submit",
                                                       clock=time.monotonic, sleep=lambda _: asyncio.sleep(0)))


def new_cards(log):
    return [item for kind, item in log if kind == "send" and item.type == "message" and item.attachments]


def first_decided(log):
    return next(index for index, (kind, item) in enumerate(log) if kind == "update" and card_lines(item) == ALLOWED)


def test_two_joined_submit_presses_send_the_next_card_once_after_the_pressed_card_shows_its_decision(direct):
    async def scenario():
        api, board, log = SlowApi((200, {**waiting("066836")[1], "card": "allowed"})), relay_main.Board(), []
        presses = [submit_press(api, board, activity, log) for activity in ("inv-1", "inv-2")]
        await asyncio.sleep(0.05)
        api.gate.set()
        await asyncio.gather(*presses)
        assert len(api.posts) == 1
        [new] = new_cards(log)
        approval_card(new, "066836", "submit")
        assert first_decided(log) < next(index for index, (_, item) in enumerate(log) if item is new)

    direct(scenario)


def test_an_execute_press_joined_by_its_submit_fallback_sends_the_next_card_once(direct):
    async def scenario():
        api, board, log = SlowApi((200, {**waiting("066836")[1], "card": "allowed"})), relay_main.Board(), []
        bot = Bot()
        bot.sent, bot.updates = Logged("send", log), Logged("update", log)
        executed, _ = start(api, board, bot, invoke_body(activity="inv-1"))
        await executed
        submitted = submit_press(api, board, "inv-2", log)
        await asyncio.sleep(0.05)
        api.gate.set()
        await submitted
        await drain(board)
        assert len(api.posts) == 1
        [new] = new_cards(log)
        approval_card(new, "066836", "execute")
        assert first_decided(log) < next(index for index, (_, item) in enumerate(log) if item is new)

    direct(scenario)
