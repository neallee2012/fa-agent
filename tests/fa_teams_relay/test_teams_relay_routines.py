"""The 停用排程 card (Neal 2026-12-24): a checkbox per routine, one button, no code to type. The relay's real ASGI app
against a fake FA API and a fake Bot Connector; no Azure, Teams or model."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import re
import time

import httpx
import pytest

from test_teams_relay import API, AUDIENCE, CHAT, GROUP, OWNER, Credential, card_lines, relay_main, streams
from test_teams_relay_approval_buttons import message, messages
from test_teams_relay_invoke import (  # fixtures
    CARD_MESSAGE, OTHER_USER, Bot, SlowApi, direct, drain, host, is_working_message, lines, start)

DAILY, HOURLY = "daily-summary:definition-1", "hourly:definition-2"
ITEMS = [{"key": DAILY, "title": "每天 09:10（台北時間）執行：整理 [文件](https://x)"},
         {"key": HOURLY, "title": "全天每 60 分鐘，從 00:00 起算（台北時間）執行：看信箱"}]
PICK = "目前有 2 份生效中的排程，請在下面的卡片選擇要停用的。卡片沒出現時，請到工作台處理。"
# The API's replies to a press, and the same as the pressed card shows them: a mark first, one line each.
DONE = ("已停用 2 份排程：\n\n- 每天 09:10（台北時間）執行：整理\n- 每天 18:00（台北時間）執行：看信箱\n\n"
        "之後不會再執行。如果有一輪正在跑，它會跑完，結果請到工作台看。")
KEPT = "有 1 份沒有停用，因為列出之後改過：\n\n- 每天 09:10（台北時間）執行：整理\n\n傳「停用排程」可以看現在的內容，再決定要不要停用。"
UNREAD = "現在讀不到這位助理的排程，請到工作台處理。"
WORKING = ["正在停用勾選的排程…如果一直沒有更新，請再傳一次「停用排程」確認。"]
STOPPED = ["✅ 已停用 2 份排程：", "- 每天 09:10（台北時間）執行：整理", "- 每天 18:00（台北時間）執行：看信箱",
           "之後不會再執行。如果有一輪正在跑，它會跑完，結果請到工作台看。"]
UNSTOPPED = ["⚠️ 有 1 份沒有停用，因為列出之後改過：", "- 每天 09:10（台北時間）執行：整理",
             "傳「停用排程」可以看現在的內容，再決定要不要停用。"]
LOST = "⚠️ 無法確認有沒有停用。傳「停用排程」可以看還有哪些生效中。"


def listing(ticked=False, items=ITEMS, **change):
    return 200, {"state": "done", "text": PICK, "routines": {"ticked": ticked, "items": items, **change}}


def outcome(card="stopped", state="done", text=DONE):
    return 200, {"state": state, "text": text, **({} if card is None else {"card": card})}


def data(*keys):
    """What Teams sends for a press: the button's data plus the input's ticked values."""
    return {"fa_stop": "1", **({"fa_routines": ",".join(keys)} if keys else {})}


def invoke(value, *, activity="inv-1", kind="personal", conversation=CHAT, verb="fa_stop"):
    return {"type": "invoke", "name": "adaptiveCard/action", "id": activity, "channelId": "msteams",
            "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"}, "recipient": {"id": "28:relay"},
            "conversation": {"id": conversation, "conversationType": kind, "tenantId": "t"}, "replyToId": CARD_MESSAGE,
            "value": {"action": {"type": "Action.Execute", "verb": verb, "data": value}}}


def body(*keys, activity="inv-1"):
    return {"activity_id": activity, "chat_id": CHAT, "user_oid": OWNER, "routines": list(keys)}


def posts(case):
    return [post for _, post in case.fake.posts]


def press(case, mode, *keys, activity="inv-1", change=lambda raw: raw):
    """One press with ``keys`` ticked, as Teams sends it for a card of ``mode``."""
    return case.press(change(invoke(data(*keys), activity=activity) if mode == "execute"
                             else message(value=data(*keys), reply_to=CARD_MESSAGE, activity=activity)))


both_modes = pytest.mark.parametrize("mode", ["execute", "submit"])
# Every way a press can end, and what its card then shows.
RESULTS = [(outcome(), STOPPED), (outcome("unstopped", "failed", KEPT), UNSTOPPED),
           (outcome(None, "failed", UNREAD), ["⚠️ " + UNREAD]), ((404, {"error": "an API without the route"}), [LOST]),
           (None, [LOST])]


@both_modes
@pytest.mark.parametrize("ticked", [False, True])
def test_the_listing_is_its_text_then_one_card_with_a_checkbox_each(host, mode, ticked):
    case = host(listing(ticked), mode=mode)
    case.press(message("停用所有排程" if ticked else "停用排程"))
    text, card = messages(case)
    assert text.text == PICK and not text.attachments and card.text is None
    [attachment] = card.attachments
    content = attachment.content
    assert content["version"] == ("1.5" if mode == "execute" else "1.4")
    boxes, note = content["body"]
    assert boxes["label"] == ("都已勾選，要保留的請取消勾選" if ticked else "勾選要停用的排程")
    assert note["inlines"] == [{"type": "TextRun", "isSubtle": True, "size": "Small",
                                "text": "停用後不會再執行，也不能直接恢復；之後要用，請助理重新建立。"}]
    assert (boxes["type"], boxes["style"], boxes["isMultiSelect"], boxes["isRequired"], boxes["errorMessage"]) == (
        "Input.ChoiceSet", "expanded", True, True, "請至少勾選一份排程。")
    # The renderer reads a title as Markdown: the zero-width space keeps the instruction's text from being a link.
    assert boxes["choices"] == [{"title": item["title"].replace("](", "]\u200b("), "value": item["key"]} for item in ITEMS]
    assert "]\u200b(" in boxes["choices"][0]["title"]
    assert boxes.get("value") == (f"{DAILY},{HOURLY}" if ticked else None)
    [action] = content["actions"]
    assert (action["type"], action.get("verb")) == (
        ("Action.Execute", "fa_stop") if mode == "execute" else ("Action.Submit", None))
    for button in (action, action.get("fallback", action)):
        assert (button["title"], button["data"]) == ("停用勾選的排程", {"fa_stop": "1"})


def test_a_long_url_in_a_title_can_wrap(host):
    url = "https://example.com/" + "aB3x9Qz7" * 8
    case = host(listing(items=[{"key": DAILY, "title": "每天 09:10（台北時間）執行：查看 " + url}]))
    case.press(message("停用排程"))
    [choice] = messages(case)[1].attachments[0].content["body"][0]["choices"]
    assert max(map(len, re.findall(r"[!-~]+", choice["title"]))) == 32
    assert choice["title"].replace("\u200b", "").endswith(url) and choice["value"] == DAILY


@pytest.mark.parametrize("change", [{"items": []}, {"items": [{"key": "a,b:c", "title": "x"}]}, {"ticked": "yes"},
                                    {"items": ITEMS * 11}])
def test_a_malformed_list_sends_the_text_only(host, change):
    case = host(listing(**change))
    case.press(message("停用排程"))
    assert [activity.text for activity in messages(case)] == [PICK]


def test_a_card_teams_refused_leaves_the_text_that_names_the_workbench(host, capsys):
    case = host(listing())
    send = case.adapter.send_activities

    async def refuse_cards(context, activities):
        if any(activity.attachments for activity in activities):
            raise RuntimeError("synthetic Teams refusal")
        return await send(context, activities)

    case.adapter.send_activities = refuse_cards
    case.press(message("停用排程"))
    assert [activity.text for activity in messages(case)] == [PICK]
    out = capsys.readouterr().out
    assert "FA_RELAY_ROUTINES_CARD_FAILED" in out and "FA_RELAY_SEND_FAILED" not in out


def test_a_group_chat_never_gets_the_card(host):
    case = host(listing())
    case.press(message("停用排程", kind="groupChat", conversation=GROUP))
    assert [activity.text for activity in messages(case)] == [PICK]


# Each takes four bytes in a card's JSON, the most any does.
widest = pytest.mark.parametrize("character", ["😀", '"', "\\"])


@both_modes
@widest
def test_the_fullest_card_the_api_sends_fits_one_message(mode, character):
    """The API's longest title: the longest schedule, 80 characters of the instruction and, for routines that look
    alike, when each was approved."""
    title = ("全天每 720 分鐘，從 00:00 起算（" + "z" * 64 + "）執行：" + character * 49 + "…" + character * 30
             + "（台北時間 12-23 09:10:05 批准）")
    items = [{"key": f"{number:064x}:{number:064x}", "title": title} for number in range(20)]
    routines = relay_main.Routines.model_validate({"ticked": True, "items": items})
    card = relay_main.Activity(type="message", attachments=[relay_main.routines_card(routines, mode)])
    assert relay_main.size(card) <= relay_main.TEXT_UTF16_BYTES


def test_the_result_sets_each_heading_apart_and_keeps_its_lines_close():
    def styles(text):
        return [(block["inlines"][0].get("weight"), block.get("spacing"))
                for block in relay_main.Stop((), text).done("unstopped").content["body"]]

    heading, line = ("Bolder", "Medium"), (None, "Small")
    assert styles("⚠️ " + KEPT + "\n\n" + DONE) == [("Bolder", None), line, line, heading, line, line, line]
    assert styles("✅ 已停用 1 份排程：\n\n- 每天 09:10（台北時間）執行：寄給：") == [("Bolder", None), line]
    assert styles(LOST) == [(None, None)]


@widest
def test_the_fullest_result_the_api_sends_fits_the_card(character):
    """20 routines share 1,600 characters of their instructions; the longest schedule; three kinds of outcome."""
    line = "- 全天每 720 分鐘，從 00:00 起算（" + "z" * 64 + "）執行：" + character * 80
    parts = [f"有 {count} 份沒有停用，因為列出之後改過：\n\n" + "\n".join([line] * count)
             + "\n\n傳「停用排程」可以看現在的內容，再決定要不要停用。" for count in (7, 7, 6)]
    shown = relay_main.Stop((), "⚠️ " + "\n\n".join(parts)).done("unstopped")
    assert len(shown.content["body"]) == 26
    assert relay_main.size(relay_main.Activity(type="message", attachments=[shown])) <= relay_main.TEXT_UTF16_BYTES


@both_modes
@pytest.mark.parametrize("reply, shown", RESULTS)
def test_a_press_sends_the_ticked_routines_and_only_its_card_shows_the_result(host, mode, reply, shown):
    case = host(reply, mode=mode)
    answer = press(case, mode, HOURLY, DAILY, HOURLY)
    assert set(case.fake.paths) == {relay_main.ROUTINES_PATH}
    assert posts(case)[0] == body(HOURLY, DAILY), "in the order Teams sent them, each once"
    cards = [card_lines(update) for update in case.connector.updates]
    if mode == "execute":
        cards.insert(0, lines(answer.json()["value"]))
        assert "actions" not in answer.json()["value"]
    if mode == "execute":  # written once more, in case 處理中 lands late
        assert cards.pop() == shown
    assert cards == [WORKING, shown] and case.connector.updates[-1].id == CARD_MESSAGE
    assert not any("actions" in update.attachments[0].content for update in case.connector.updates)
    assert messages(case) == [] and not any(map(streams, case.connector.sent)), "no message and no stream left open"


@both_modes
@pytest.mark.parametrize("reply, text", [(outcome(), "✅ " + DONE), (outcome("unstopped", "failed", KEPT), "⚠️ " + KEPT),
                                         ((404, {"error": "an API without the route"}), LOST)])
def test_a_result_teams_does_not_put_on_the_card_goes_as_one_message(host, mode, reply, text):
    case = host(reply, mode=mode)
    case.connector.fail = {"update"}
    press(case, mode, DAILY)
    assert case.connector.texts() == [text] and case.connector.updates == []


@both_modes
def test_after_that_message_the_card_is_tried_once_more_so_it_does_not_stay_on_stopping(host, mode):
    case = host(outcome(), mode=mode)
    case.connector.script = [*([] if mode == "execute" else [None]), "fail", "fail"]
    press(case, mode, DAILY)
    assert case.connector.texts() == ["✅ " + DONE] and card_lines(case.connector.updates[-1]) == STOPPED


@both_modes
def test_a_press_that_names_no_card_message_gets_its_result_as_a_message(host, mode):
    case = host(outcome(), mode=mode)
    press(case, mode, DAILY, change=lambda raw: {key: value for key, value in raw.items() if key != "replyToId"})
    assert case.connector.texts() == ["✅ " + DONE] and case.connector.updates == []


@pytest.mark.parametrize("value", [data(), {"fa_stop": "1", "fa_routines": ""}])
def test_a_press_with_nothing_ticked_asks_for_one_and_keeps_the_card(host, value):
    case = host(outcome())
    answer = case.press(invoke(value)).json()
    assert answer == {"statusCode": 200, "type": relay_main.MESSAGE_TYPE, "value": "請至少勾選一份排程。"}
    assert case.fake.posts == [] and case.connector.updates == [] and case.connector.texts() == []
    case.press(message(value=value, reply_to=CARD_MESSAGE))
    assert case.connector.texts() == ["請至少勾選一份排程。"]
    assert case.fake.posts == [] and case.connector.updates == []
    case.press(invoke(data(DAILY), activity="inv-2"))
    assert posts(case) == [body(DAILY, activity="inv-2")], "the card still takes its press"


# Teams can put a pressed card's boxes back as they were sent, so on 停用所有排程 a second press can name the routines the
# owner had unticked before the first.
@both_modes
@pytest.mark.parametrize("reply, shown", RESULTS)
def test_a_card_takes_one_press_and_a_later_one_sees_the_same_result(host, mode, reply, shown):
    case = host(reply, mode=mode)
    press(case, mode, DAILY)
    asked = len(posts(case))
    later = press(case, mode, DAILY, HOURLY, activity="inv-2")
    content = later.json()["value"] if mode == "execute" else case.connector.updates[-1].attachments[0].content
    assert lines(content) == shown and "actions" not in content
    assert len(posts(case)) == asked and posts(case)[-1] == body(DAILY) and messages(case) == []


def test_a_submit_card_teams_never_updated_takes_one_press_too(host):
    case = host(outcome(), mode="submit")
    case.connector.fail = {"update"}
    press(case, "submit", DAILY)
    case.connector.fail = set()
    press(case, "submit", DAILY, HOURLY, activity="inv-2")
    assert posts(case) == [body(DAILY)] and case.connector.texts() == ["✅ " + DONE]
    assert [card_lines(update) for update in case.connector.updates] == [STOPPED]


def test_the_first_submit_press_counts_even_when_teams_is_slower_to_take_its_typing(host):
    """The first press's typing call to Teams outlasts the second press's; the second has the box the owner unticked."""
    case = host(outcome(), mode="submit")
    send, typing = case.adapter.send_activities, {"act-1": 0.5, "act-2": 0.1}

    async def slow_typing(context, activities):
        if activities[0].type == "typing":
            await asyncio.sleep(typing[context.activity.id])
        return await send(context, activities)

    case.adapter.send_activities = slow_typing
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(case.press, message(value=data(DAILY), reply_to=CARD_MESSAGE, activity="act-1"))
        time.sleep(0.2)
        second = pool.submit(case.press, message(value=data(DAILY, HOURLY), reply_to=CARD_MESSAGE, activity="act-2"))
        assert first.result().status_code == second.result().status_code == 202
    assert posts(case) == [body(DAILY, activity="act-1")]
    assert card_lines(case.connector.updates[-1]) == STOPPED and messages(case) == []


async def submit(api, board, *keys):
    """The reply text of an Action.Submit press, which reaches the relay as a message."""
    fa = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(api))
    pressed = relay_main.Activity.model_validate(message(value=data(*keys), reply_to=CARD_MESSAGE))
    return (await relay_main.decide(fa, board, pressed, OWNER, CARD_MESSAGE, relay_main.Stop(keys)))[0]


def test_a_second_press_while_the_first_runs_is_never_sent(direct):
    async def scenario():
        api, board, bot = SlowApi(outcome()), relay_main.Board(sleep=lambda _: asyncio.sleep(0)), Bot()
        task, answers = start(api, board, bot, invoke(data(DAILY)))
        await task
        assert lines(answers[0].body["value"]) == WORKING
        task, answers = start(api, board, bot, invoke(data(DAILY, HOURLY), activity="inv-2"))
        await task
        assert is_working_message(answers[0])
        fallback = asyncio.ensure_future(submit(api, board, DAILY, HOURLY))
        await asyncio.sleep(0.05)
        api.gate.set()
        assert await fallback == "✅ " + DONE
        await drain(board)
        assert api.posts == [body(DAILY)] and bot.sent == []
        assert [card_lines(update) for update in bot.updates] == [STOPPED] * 2

    direct(scenario)


def test_a_submit_press_while_the_first_ones_card_is_still_written_finds_its_result(direct):
    async def scenario():
        api, board = SlowApi(outcome()), relay_main.Board()
        api.gate.set()
        assert await submit(api, board, DAILY) == await submit(api, board, DAILY, HOURLY) == "✅ " + DONE
        assert len(api.posts) == 1

    direct(scenario)


@pytest.mark.parametrize("state", ["stopped", "unstopped", "unconfirmed"])
def test_a_late_stopping_card_never_covers_a_recorded_outcome(direct, state):
    async def scenario():
        board, press, message, written = relay_main.Board(), relay_main.Stop((DAILY,)), (CHAT, CARD_MESSAGE), []

        async def write(activity):
            written.append(activity)

        board.settle(message, (OWNER, press.key), state)
        assert await board.show(write, message, press.working(), rank=0, state="working", phase="early") is False
        assert written == []

    direct(scenario)


@both_modes
def test_a_press_that_failed_inside_the_relay_says_only_that_it_is_unconfirmed(host, monkeypatch, mode):
    async def broken(*args, **kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(relay_main, "relay", broken)
    case = host(outcome(), mode=mode)
    press(case, mode, DAILY)
    assert card_lines(case.connector.updates[-1]) == [LOST] and messages(case) == []


def test_an_invoke_that_fails_before_it_asks_the_api_says_the_same(host, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(relay_main, "invoke_answer", broken)
    assert lines(press(host(outcome()), "execute", DAILY).json()["value"]) == [LOST]


def test_a_press_whose_shared_decision_is_given_up_says_the_same(direct):
    async def scenario():
        api, board = SlowApi(outcome()), relay_main.Board()
        waiting = asyncio.ensure_future(submit(api, board, DAILY))
        await asyncio.sleep(0.05)
        [decision] = board.flights.values()
        decision.cancel()
        assert await waiting == LOST

    direct(scenario)


def test_a_refused_press_leaves_the_card_to_its_owner(host):
    case = host(outcome(None, "refused", relay_main.NOT_OWNER), outcome())
    case.press(invoke(data(DAILY)), user=OTHER_USER)
    assert case.connector.texts() == [relay_main.NOT_OWNER] and case.connector.updates == []
    case.press(invoke(data(HOURLY), activity="inv-2"))
    assert posts(case)[1:] == [body(HOURLY, activity="inv-2")]
    assert [card_lines(update) for update in case.connector.updates] == [STOPPED] * 2


@both_modes
def test_a_press_outside_the_personal_chat_sends_nothing_to_the_api(host, mode):
    case = host(outcome(), mode=mode)
    case.press(invoke(data(DAILY), kind="groupChat", conversation=GROUP) if mode == "execute"
               else message(value=data(DAILY), reply_to=CARD_MESSAGE, kind="groupChat", conversation=GROUP))
    assert case.fake.paths == [] and case.connector.updates == []
    assert case.connector.texts() == [relay_main.TEXT_ONLY]


@pytest.mark.parametrize("value", [data("daily-summary"), data(DAILY, "x"), {**data(DAILY), "fa_stop": 1},
                                   {**data(), "fa_routines": [DAILY]}, data(*(f"r{n}:v" for n in range(21)))])
def test_a_malformed_press_is_not_sent(host, value):
    case = host(outcome())
    assert case.press(invoke(value)).json()["value"] == relay_main.TEXT_ONLY
    assert case.fake.posts == [] and case.connector.updates == []
