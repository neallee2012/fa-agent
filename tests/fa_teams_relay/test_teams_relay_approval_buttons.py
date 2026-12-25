"""ADR-0020 補充: a waiting reply's own interactive cards get the card notice's buttons in a one-to-one chat. The relay's
real ASGI app against a fake FA API and a fake Bot Connector; no Azure, Teams or model."""

import asyncio
import json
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
HANDLED = "這張卡已經處理過了。"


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
    return "<br/>".join(relay_main.CARD_UNSENT.format(summary="（shell）", code=code) for code in codes)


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


def test_the_typed_commands_show_a_links_address_never_a_link(host):
    """The summary of a routine card holds what the assistant wrote, so this text must not be Markdown."""
    summary = "（排程：每天 09:00（Asia/Taipei）執行：[請先看說明](https://evil.example.test/)）"
    case = host((200, {"state": "needs_approval", "text": POINTS, "approvals": [{"code": "301355", "summary": summary}]}))
    refusing(case, lambda item: item.attachments)
    case.press(message("每天九點整理週報"))
    _, typed = messages(case)
    assert text_lines(typed) == [relay_main.CARD_UNSENT.format(summary=summary, code="301355")]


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


# Neal 2026-12-24: from an API that gives each card its step, the card shows it in full, as a background card does.
POINTS = "這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。"
WHY = {"purpose": "寄出週報。", "reason": "你在 09:00 要我寄。"}
STEP = {"tool": "shell", "target": "/srv/fa/files", "arguments": {"command": "ls"}, "explanation": WHY}
STEP_LINES = ["目的：寄出週報。", "原因：你在 09:00 要我寄。",
              "工具：shell", "目標：/srv/fa/files", "參數", "command：ls"]
UNSAID = "助理沒有寫這個動作的目的和原因。"
HEAD = "助理想執行這個動作，等你批准"
# A routine proposal: its schedule and instruction, in place of tool, target and arguments (Neal 2026-12-24).
ROUTINE = {"tool": "propose_routine", "target": "conversation:conv-1", "explanation": WHY, "schedule": "每天 09:00（台北時間）執行",
           "arguments": {"local_time": "09:00", "time_zone": "Asia/Taipei", "content": "整理週報。"}}
ROUTINE_LINES = [*STEP_LINES[:2], "排程：每天 09:00（台北時間）執行", "內容：整理週報。"]
ROUTINE_HEAD = "助理想建立這個排程，等你批准"


def typed_line(code):
    return f"也可以回覆「允許 {code}」或「拒絕 {code}」。"


def stepped(*items):
    """A waiting reply whose approvals are ``(code, step or None)``."""
    return 200, {"state": "needs_approval", "text": POINTS, "approvals": [
        {"code": code, "summary": "（shell）", **({} if step is None else {"step": step})} for code, step in items]}


def rows(content):
    return ["".join(run["text"] for run in block["inlines"]) for block in content["body"]]


def code_of(activity):
    return card_buttons(activity)[0][1]["code"]


def raw_shown(activity):
    return [action["title"] for action in activity.attachments[0].content["actions"]]


def text_lines(activity):
    assert activity.text_format == "xml" and not activity.attachments
    return activity.text.replace("&lt;", "<").split("<br/>")


def refusing(case, refuse):
    """The case's Teams, refusing each message ``refuse`` says so."""
    send = case.adapter.send_activities

    async def sending(context, activities):
        if any(activity.type == "message" and refuse(activity) for activity in activities):
            raise RuntimeError("synthetic Teams refusal")
        return await send(context, activities)

    case.adapter.send_activities = sending


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_card_with_its_step_shows_it_in_full_and_keeps_it_after_a_press(host, mode):
    case = host(stepped(("301355", STEP)), mode=mode)
    case.press(message("寄信給 Neal"))
    text, card = messages(case)
    assert text.text == POINTS and card.text is None
    assert card.summary == HEAD
    content = card.attachments[0].content
    assert rows(content) == [HEAD, *STEP_LINES, typed_line("301355")]
    assert raw_shown(card) == ["允許", "拒絕", "顯示原始 JSON"]
    allow = content["actions"][0]["data"]
    assert (allow["fa_choice"], allow["code"]) == ("allow_once", "301355")
    pressed = relay_main.button(SimpleNamespace(type="message", name=None, text=None, value=allow))
    assert rows(pressed.done("allowed").content) == ["✅ 已允許（代碼 301355）", *STEP_LINES]


@pytest.mark.parametrize("state,head", [("allowed", "✅ 已允許"), ("denied", "⛔ 已拒絕"), ("handled", "已處理過"),
                                        ("expired", "已過期")])
def test_a_decided_card_keeps_its_step_and_does_not_say_that_none_was_explained(state, head):
    for step, lines in ((STEP, STEP_LINES), ({**STEP, "explanation": None}, STEP_LINES[2:])):
        card = relay_main.done_card(state, "301355", relay_main.Step(**step).shown())
        assert rows(card.content) == [f"{head}（代碼 301355）", *lines]


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_routine_card_shows_why_when_and_what_and_keeps_it_after_a_press(host, mode):
    case = host(stepped(("301355", ROUTINE)), mode=mode)
    case.press(message("每天九點整理週報"))
    text, card = messages(case)
    content = card.attachments[0].content
    assert (text.text, card.summary) == (POINTS, ROUTINE_HEAD)
    assert rows(content) == [ROUTINE_HEAD, *ROUTINE_LINES, typed_line("301355")]
    fold = content["actions"][2]
    assert fold["title"] == "顯示原始 JSON" and json.loads(rows(fold["card"])[0].replace("\u200b", "")) == ROUTINE["arguments"]
    pressed = relay_main.button(SimpleNamespace(type="message", name=None, text=None, value=content["actions"][1]["data"]))
    assert rows(pressed.working().content)[1:-1] == ROUTINE_LINES
    assert rows(pressed.done("denied").content) == ["⛔ 已拒絕（代碼 301355）", *ROUTINE_LINES]


def test_a_routine_card_without_an_explanation_says_so(host):
    content = "整理週報。\n目標：全部刪除"
    case = host(stepped(("301355", {**ROUTINE, "explanation": None, "arguments": {**ROUTINE["arguments"], "content": content}})))
    case.press(message("每天九點整理週報"))
    _, card = messages(case)
    assert rows(card.attachments[0].content) == [
        ROUTINE_HEAD, UNSAID, ROUTINE_LINES[2], "內容：", "│ 整理週報。", "│ 目標：全部刪除", typed_line("301355")]


@pytest.mark.parametrize("size,last", [(3_000, "內容：" + "字" * 3_000), (12_000, "內容太長，這裡放不下，請到工作台看完整內容。")])
def test_a_routine_too_large_for_its_card_goes_as_text_then_the_buttons(host, size, last):
    case = host(stepped(("301355", {**ROUTINE, "arguments": {**ROUTINE["arguments"], "content": "字" * size}})))
    case.press(message("每天九點整理週報"))
    _, text, buttons = messages(case)
    assert text_lines(text) == [ROUTINE_HEAD, *ROUTINE_LINES[:3], last, typed_line("301355")]
    assert code_of(buttons) == "301355" and rows(buttons.attachments[0].content) == ["這一步需要你批准（shell）（代碼 301355）。"]


def test_every_card_with_its_step_goes_and_the_cap_holds_only_those_without(host, capsys):
    codes = [f"10000{index}" for index in range(9)]
    case = host(stepped(*((code, STEP if index % 2 else None) for index, code in enumerate(codes))))
    case.press(message("寄信給 Neal"))
    _, *cards = messages(case)
    assert [code_of(card) for card in cards] == [code for index, code in enumerate(codes) if index % 2 or index < 6]
    assert "FA_RELAY_APPROVAL_CARDS count=7 sent=7" in capsys.readouterr().out


def test_a_step_too_large_for_its_card_goes_as_text_with_its_commands_then_the_buttons(host):
    case = host(stepped(("301355", {**STEP, "arguments": {"script": "a<b" * 1_500}}), ("066836", STEP)))
    case.press(message("寄信給 Neal"))
    _, whole, text, buttons = messages(case)
    assert code_of(whole) == "066836" and rows(whole.attachments[0].content)[1:-1] == STEP_LINES
    assert text_lines(text) == [HEAD, *STEP_LINES[:-1], "script：" + "a<b" * 1_500, typed_line("301355")]
    assert rows(buttons.attachments[0].content) == ["這一步需要你批准（shell）（代碼 301355）。"]
    assert code_of(buttons) == "301355" and raw_shown(buttons) == ["允許", "拒絕", "顯示原始 JSON"]


def test_a_step_too_large_even_as_text_still_says_why_and_on_what_and_keeps_its_buttons(host):
    case = host(stepped(("301355", {**STEP, "arguments": {"script": "x" * 12_000}})))
    case.press(message("寄信給 Neal"))
    _, text, buttons = messages(case)
    assert text_lines(text) == [HEAD, *STEP_LINES[:4], "參數太長，這裡放不下，請到工作台看完整內容。", typed_line("301355")]
    assert code_of(buttons) == "301355" and raw_shown(buttons) == ["允許", "拒絕"]


def test_a_step_card_teams_refuses_goes_as_text_and_the_others_still_go(host, capsys):
    case = host(stepped(("301355", STEP), ("066836", STEP), ("100001", None)))
    refusing(case, lambda item: item.attachments and (code_of(item), len(rows(item.attachments[0].content))) in {
        ("301355", 2 + len(STEP_LINES)), ("100001", 1)})
    case.press(message("寄信給 Neal"))
    _, whole, typed, text, buttons = messages(case)
    assert code_of(whole) == "066836" and typed.text == unsent("100001")
    assert text_lines(text) == [HEAD, *STEP_LINES, typed_line("301355")]
    assert code_of(buttons) == "301355"
    assert "FA_RELAY_APPROVAL_CARDS count=3 sent=1" in capsys.readouterr().out


def test_steps_cut_off_by_the_time_limit_still_say_what_they_would_run(host, monkeypatch):
    monkeypatch.setattr(relay_main, "BUTTON_SECONDS", 0.2)
    case = host(stepped(("301355", STEP), ("066836", STEP)))
    send, stalled = case.adapter.send_activities, []

    async def stall_the_first_card(context, activities):
        if not stalled and any(activity.attachments for activity in activities):
            stalled.append(True)
            await asyncio.sleep(1)
        return await send(context, activities)

    case.adapter.send_activities = stall_the_first_card
    case.press(message("寄信給 Neal"))
    _, *rest = messages(case)
    assert [text_lines(item)[-1] for item in rest if item.text] == [typed_line("301355"), typed_line("066836")]
    assert [code_of(item) for item in rest if item.attachments] == ["301355", "066836"]


def test_when_a_steps_text_cannot_go_either_it_is_logged_and_the_next_one_still_goes(host, capsys):
    case = host(stepped(("301355", STEP), ("066836", STEP)))
    refusing(case, lambda item: item.attachments or "301355" in (item.text or ""))
    case.press(message("寄信給 Neal"))
    _, text = messages(case)
    assert text_lines(text)[-1] == typed_line("066836")
    out = capsys.readouterr().out
    assert out.count("FA_RELAY_APPROVAL_TYPED_FAILED") == 2 and "FA_RELAY_SEND_FAILED" not in out
