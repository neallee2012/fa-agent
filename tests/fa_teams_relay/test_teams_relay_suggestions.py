"""ADR-0020 補充: an alert result's 「建議下一步」 items as one card, and a press on it. The relay's real ASGI app against a
fake FA API and a fake Bot Connector; no Azure, Teams or model."""

import asyncio
import json
import time

import httpx
import pytest

from test_teams_relay import API, AUDIENCE, CHAT, GROUP, OWNER, Credential, card_lines, relay_main
from test_teams_relay_approval_buttons import LINE, Chat, message, messages, waiting
from test_teams_relay_invoke import (  # noqa: F401 (host and direct are fixtures)
    CARD_MESSAGE, OTHER_USER, USER, Bot, SlowApi, direct, drain, host, is_working_message, start)
from test_teams_relay_notify import REFERENCE, relay  # noqa: F401 (relay is a fixture)

NOTICE_KEY = "hr-" + "a" * 40
ITEMS = [{"tag": "可直接做・唯讀", "text": "看排程紀錄，確認批次時間"}, {"tag": "需主人批准", "text": "重啟 vm-a，恢復服務"}]
NOTICE = {"kind": "suggestions", "reference": REFERENCE, "notice": NOTICE_KEY, "suggestions": ITEMS}
PICKED = "【需主人批准】重啟 vm-a，恢復服務"
SENT = ["✅ 已送出，助理的回覆會出現在這段聊天。"]
USED = "這張卡已經用過（每張只能選一次）；要再交代，請到工作台的這段告警對話。"


def data(pick="2", text=PICKED, **typed):
    return {"fa_suggest": NOTICE_KEY, "pick": pick, **({} if text is None else {"text": text}), **typed}


def invoke(value, *, activity="inv-1", kind="personal", conversation=CHAT, verb="fa_suggest"):
    return {"type": "invoke", "name": "adaptiveCard/action", "id": activity, "channelId": "msteams",
            "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"}, "recipient": {"id": "28:relay"},
            "conversation": {"id": conversation, "conversationType": kind, "tenantId": "t"}, "replyToId": CARD_MESSAGE,
            "value": {"action": {"type": "Action.Execute", "verb": verb, "data": value}}}


def reply(text="助理在處理。", card="sent", state="running", **extra):
    return 200, {"state": state, "text": text, **({} if card is None else {"card": card}), **extra}


def body(pick="2", text=PICKED, activity="inv-1"):
    return {"activity_id": activity, "chat_id": CHAT, "user_oid": OWNER, "notice": NOTICE_KEY, "pick": pick,
            "text": text}


# The card.


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_the_suggestions_notice_is_one_card_with_a_button_per_item_and_a_box_for_the_owners_words(relay, mode):
    chat = relay(mode=mode)
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    [sent] = chat.teams.sent
    [attachment] = sent.attachments
    content = attachment.content
    assert sent.text is None and attachment.content_type == relay_main.CARD_TYPE
    assert content["version"] == ("1.5" if mode == "execute" else "1.4")
    lines = [run["text"] for block in content["body"] if block["type"] == "RichTextBlock" for run in block["inlines"]]
    assert lines == [relay_main.SUGGEST_HEAD, "1. 【可直接做・唯讀】看排程紀錄，確認批次時間", "2. " + PICKED]
    [box] = [block for block in content["body"] if block["type"] == "Input.Text"]
    assert box["id"] == "fa_other" and box["isRequired"] and box["maxLength"] == 2000
    submits = [action.get("fallback", action) for action in content["actions"]]
    assert [action["type"] for action in content["actions"]] == (
        ["Action.Execute"] * 3 if mode == "execute" else ["Action.Submit"] * 3)
    assert [(action["data"], action.get("associatedInputs")) for action in submits] == [
        (data("1", "【可直接做・唯讀】看排程紀錄，確認批次時間"), "none"), (data("2"), "none"),
        ({"fa_suggest": NOTICE_KEY, "pick": "other"}, None)]
    assert submits[1]["title"] == "2. " + PICKED and submits[2]["title"] == "送出我的指示"
    if mode == "execute":
        assert {action["verb"] for action in content["actions"]} == {"fa_suggest"}


def test_a_long_item_keeps_its_whole_text_on_the_card_and_in_its_data_with_a_short_title(relay):
    chat = relay()
    long = "長" * 300
    assert chat.invoke({**NOTICE, "suggestions": [{"tag": "需主人批准", "text": long}]}).json() == {"state": "sent"}
    content = chat.teams.sent[0].attachments[0].content
    action = content["actions"][0]
    assert action["data"]["text"] == "【需主人批准】" + long and len(action["title"]) == relay_main.TITLE_CHARS
    assert action["title"].endswith("…") and "1. 【需主人批准】" + long in str(content["body"])


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_three_items_at_the_apis_bound_in_chinese_fit_one_card(relay, mode):
    chat = relay(mode=mode)
    items = [{"tag": "需主人批准", "text": "長" * 300}] * 3
    assert chat.invoke({**NOTICE, "suggestions": items}).json() == {"state": "sent"}
    assert len(chat.teams.sent[0].attachments[0].content["actions"]) == 4


@pytest.mark.parametrize("change", [
    {"suggestions": ITEMS * 2},
    {"suggestions": []},
    {"suggestions": [{"tag": "建議", "text": "x"}]},
    {"suggestions": [{"tag": "需主人批准", "text": "長" * 301}]},
    {"notice": "hr-xyz"},
    {"notice": "x" + NOTICE_KEY},
])
def test_a_notice_outside_the_apis_bounds_sends_nothing(relay, change):
    chat = relay()
    assert chat.invoke({**NOTICE, **change}).status_code == 422
    assert chat.teams.sent == []


# A press.


def test_an_item_press_starts_its_turn_and_the_card_says_sent(host):
    case = host(reply(), reply("已重啟。", state="done"))
    answer = case.press(invoke(data()))
    assert answer.json() == {"statusCode": 200, "type": relay_main.MESSAGE_TYPE, "value": relay_main.WORKING}
    assert case.fake.paths == [relay_main.SUGGESTIONS_PATH] * 2
    assert [post for _, post in case.fake.posts] == [body()] * 2
    assert case.connector.texts() == ["已重啟。"]
    assert [card_lines(update) for update in case.connector.updates][-1] == SENT
    assert "actions" not in case.connector.updates[-1].attachments[0].content


def test_other_sends_what_the_owner_typed_as_a_message_press(host):
    case = host(reply("好，我先查記憶體。", state="done"), mode="submit")
    case.press(message(value=data("other", None, fa_other="  先別重啟，查一下記憶體。 "), reply_to=CARD_MESSAGE))
    assert [post for _, post in case.fake.posts] == [
        {**body("other", "先別重啟，查一下記憶體。", "act-1")}]
    assert [item.text for item in messages(case) if item.text] == ["好，我先查記憶體。"]
    assert card_lines(case.connector.updates[-1]) == SENT


@pytest.mark.parametrize("value", [
    data("other", None), data("other", None, fa_other="   "), data("4"), data("2", ""),
    {**data(), "fa_suggest": "hr-short"}, data("2", "長" * 2001), {**data(), "pick": {"2": 1}},
    {**data(), "pick": ["2"]}])
def test_an_empty_or_malformed_press_is_not_sent(host, value):
    case = host(reply())
    assert case.press(invoke(value)).json()["value"] == relay_main.TEXT_ONLY
    assert case.fake.posts == [] and case.connector.updates == []


def test_a_used_card_says_so_and_sends_nothing_else(host):
    case = host(reply(USED, card="used", state="failed"))
    case.press(invoke(data()))
    assert case.connector.texts() == [USED]
    assert card_lines(case.connector.updates[-1]) == ["這張卡已經用過（每張只能選一次）。"]


def test_once_sent_a_press_of_any_button_answers_from_the_card_without_the_api(host):
    case = host(reply("已重啟。", state="done"))
    case.press(invoke(data()))
    posts = len(case.fake.posts)
    answer = case.press(invoke(data("1", "【可直接做・唯讀】看排程紀錄，確認批次時間"), activity="inv-2")).json()
    assert answer["type"] == relay_main.CARD_TYPE and [run["text"] for block in answer["value"]["body"]
                                                       for run in block["inlines"]] == SENT
    assert len(case.fake.posts) == posts


def test_a_refused_press_gets_the_owner_text_and_the_card_keeps_its_buttons(host):
    case = host(reply("這個助理只回應它的主人。", card=None, state="refused"))
    answer = case.press(invoke(data()), user=OTHER_USER).json()
    assert answer["type"] == relay_main.MESSAGE_TYPE
    assert case.fake.posts[0][1]["user_oid"] == OTHER_USER
    assert case.connector.texts() == ["這個助理只回應它的主人。"] and case.connector.updates == []


def test_a_press_that_started_nothing_leaves_the_card_as_it_was(host):
    case = host(reply("找不到這張卡對應的告警結果，請到工作台處理。", card=None, state="failed"))
    case.press(invoke(data()))
    assert case.connector.texts() == ["找不到這張卡對應的告警結果，請到工作台處理。"] and case.connector.updates == []


def test_its_turn_waiting_for_approval_gets_the_approval_buttons(host):
    case = host(reply(LINE.format(code="301355"), state="needs_approval", approvals=[
        {"code": "301355", "summary": "（shell）"}]))
    case.press(invoke(data()))
    texts = case.connector.texts()
    assert texts[0] == LINE.format(code="301355")
    [approval] = [item for item in case.connector.sent if item.attachments and "actions" in item.attachments[0].content]
    assert [action["data"]["code"] for action in approval.attachments[0].content["actions"]] == ["301355"] * 2
    assert card_lines(case.connector.updates[-1]) == SENT


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_its_turn_images_are_fetched_for_that_turn(host, mode):
    image = {"version_id": "b" * 32, "media_type": "image/png", "byte_length": 10, "request_id": "tr-" + "c" * 40}
    case = host(reply("已重啟。", state="done", images=[image]), mode=mode)
    press = invoke(data()) if mode == "execute" else message(value=data(), reply_to=CARD_MESSAGE)
    case.press(press)
    [fetch] = [post for path, (_, post) in zip(case.fake.paths, case.fake.posts) if path == relay_main.IMAGES_PATH]
    assert fetch["request_id"] == "tr-" + "c" * 40 and fetch["version_id"] == "b" * 32 and "notice" not in fetch
    assert any("張圖片" in (text or "") for text in case.connector.texts())


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_press_outside_the_personal_chat_sends_nothing_to_the_api(host, mode):
    case = host(reply("已重啟。", state="done"), mode=mode)
    press = (invoke(data(), kind="groupChat", conversation=GROUP) if mode == "execute"
             else message(value=data(), reply_to=CARD_MESSAGE, kind="groupChat", conversation=GROUP))
    case.press(press)
    assert case.fake.paths == [] and case.connector.updates == []
    assert case.connector.texts() == [relay_main.TEXT_ONLY]


def test_a_second_button_pressed_while_the_first_runs_shares_it_and_sends_nothing_more(direct):
    async def scenario():
        api, board, bot = SlowApi(reply("已重啟。", state="done")), relay_main.Board(), Bot()
        first = start(api, board, bot, invoke(data()))
        second = start(api, board, bot, invoke(data("1", "【可直接做・唯讀】看排程紀錄，確認批次時間"), activity="inv-2"))
        await asyncio.gather(first[0], second[0])
        assert is_working_message(second[1][0])
        api.gate.set()
        await drain(board)
        assert api.posts == [body()]
        assert [activity.text for activity in bot.sent] == ["已重啟。"]
        assert [card_lines(update) for update in bot.updates] == [SENT]
        assert not board.tasks and not board.flights

    direct(scenario)


class RunningThenSlow(SlowApi):
    """Answers its first poll at once; every later one waits for ``gate``."""

    async def __call__(self, request):
        if self.posts:
            return await super().__call__(request)
        self.posts.append(json.loads(request.content))
        status, payload = self.replies.pop(0)
        return httpx.Response(status, json=payload)


def test_two_submit_presses_on_one_card_send_its_reply_and_images_once(direct):
    async def scenario():
        image = {"version_id": "b" * 32, "media_type": "image/png", "byte_length": 10}
        api, board, log = SlowApi(reply("已重啟。", state="done", images=[image])), relay_main.Board(), []
        fa = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(api))
        USER.set(OWNER)
        presses = [asyncio.ensure_future(relay_main.on_message(
            fa, Chat(message(activity=activity, value=value, reply_to=CARD_MESSAGE), log), board=board, mode="submit",
            clock=time.monotonic, sleep=lambda _: asyncio.sleep(0)))
            for activity, value in [("act-1", data()), ("act-2", data("1", "【可直接做・唯讀】看排程紀錄，確認批次時間"))]]
        await asyncio.sleep(0.05)
        api.gate.set()
        await asyncio.gather(*presses)
        texts = [item.text for kind, item in log if kind == "send" and item.type == "message" and item.text]
        assert len([post for post in api.posts if "version_id" in post]) == 1
        assert texts.count("已重啟。") == 1 and sum("張圖片" in text for text in texts) == 1
        assert relay_main.WORKING in texts

    direct(scenario)


def test_the_card_says_sent_while_its_turn_still_runs(direct):
    async def scenario():
        api, board, bot = RunningThenSlow(reply(), reply("已重啟。", state="done")), relay_main.Board(), Bot()
        await start(api, board, bot, invoke(data()))[0]
        for _ in range(100):
            if bot.updates:
                break
            await asyncio.sleep(0.01)
        assert [card_lines(update) for update in bot.updates] == [SENT] and bot.sent == []
        api.gate.set()
        await drain(board)
        assert [activity.text for activity in bot.sent] == ["已重啟。"]

    direct(scenario)
