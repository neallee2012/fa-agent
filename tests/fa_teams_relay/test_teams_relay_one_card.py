"""Neal 2026-12-25: a question or an approval of the owner's own turn is one card, and so is what became of it; a message
says only what no card does. The relay's real ASGI app against a fake FA API and a fake Bot Connector; no Azure, Teams or
model."""

import asyncio

import pytest

from test_teams_relay import NO_NEWS, card_buttons, decided, relay_main, streams
from test_teams_relay_approval_buttons import (
    BELOW, HEAD, STEP, STEP_LINES, message, messages, refusing, rows, text_lines)
from test_teams_relay_invoke import (  # fixtures
    CARD_MESSAGE, Bot, Later, SlowApi, direct, drain, host, start, teams_error)
from test_teams_relay_questions import KEY, body, data, invoke

TEXT = ("助理有問題要問你：\n\n要先停 **vm-a** 嗎？\n\n停了網站會斷線。\n\n- 先停 vm-a\n- 等明天\n\n"
        "直接回覆其中一個選項或你自己的回答就會送出，也可以到工作台回答。")
QUESTION = {"notice": KEY, "choices": ["先停 vm-a", "等明天"], "question": "要先停 **vm-a** 嗎？\n\n停了網站會斷線。",
            "allow_freeform": True, "text": TEXT}
SHOWN = {key: QUESTION[key] for key in ("question", "choices", "allow_freeform")}
LINES = ["要先停 vm-a 嗎？", "停了網站會斷線。"]
SAID = "已送出你的回答：「先停 vm-a」。"
FINAL = [("final", None, "sent-1")]


def waits(text="", **listed):
    return 200, {"state": "needs_approval", "text": text, **listed}


def asks(text="", **change):
    return waits(text, question={**QUESTION, **change})


def approves(text="", **change):
    return waits(text, approvals=[{"code": "301355", "summary": "（shell）", "step": STEP, **change}])


def answered(text, state="done", **extra):
    return 200, {"state": state, "text": text, "card": "answered", "card_text": SAID, **extra}


def pressed(pick="1", shown=SHOWN, **typed):
    return {**data(pick, **typed), "fa_shown": shown}


def updates(case):
    return [rows(update.attachments[0].content) for update in case.connector.updates]


@pytest.mark.parametrize("mode", ["execute", "submit"])
@pytest.mark.parametrize("asking, going_on, card, working, done", [
    (asks(), answered("還在跑。", "running"), ["助理有問題要問你", *LINES, "也可以直接打字回答。"],
     ["正在送出你的回答：「先停 vm-a」…", *LINES, NO_NEWS], ["✅ " + SAID, *LINES]),
    (approves(), decided("allowed", "還在跑。", "running"), [HEAD, *STEP_LINES],
     ["處理中…", *STEP_LINES, NO_NEWS], ["✅ 已允許", *STEP_LINES])], ids=["question", "approval"])
def test_one_card_asks_and_says_what_became_of_it_and_the_only_message_is_the_result(
        host, mode, asking, going_on, card, working, done):
    case = host(asking, going_on, (200, {**going_on[1], "state": "done", "text": "停好了。"}), mode=mode)
    case.press(message("要停哪一台？"))
    [sent] = messages(case)
    content = sent.attachments[0].content
    assert (sent.text, streams(sent)) == ("", FINAL)  # it ends the status line's stream, with no text beside it
    assert rows(content) == card and content["fallbackText"] == "這張卡在這裡顯示不出來，請到工作台處理。"
    first = content["actions"][0]
    if mode == "execute":
        answer = case.press(invoke(first["data"], verb=first["verb"])).json()["value"]
    else:
        case.press(message(value=first["data"], reply_to=CARD_MESSAGE, activity="act-2"))
        answer = case.connector.updates.pop(0).attachments[0].content
    assert rows(answer) == working and not any("data" in action for action in answer.get("actions", ()))
    assert updates(case) and all(update == done for update in updates(case))
    assert relay_main.LATE_ANSWER_SECONDS not in case.clock.sleeps  # the result does not wait for the card
    assert case.connector.texts() == ["", "停好了。"]
    assert "fa_shown" not in case.fake.posts[-1][1]


def test_a_question_shows_its_code_as_code_and_loses_no_mark_that_is_not_one_of_a_pair(host):
    plain = ["會空出 2**3 GB。", "算法是 (a+b)**2，不是 (a-b)**2。", "`", "ls", "`"]
    case = host(asks(question="\n".join(["要刪 `**/tmp/**` 裡的 **舊檔 `a.log`** 嗎？", *plain])))
    case.press(message("空間不夠"))
    [sent] = messages(case)
    assert [[(run.pop("text"), run.pop("type") and run) for run in block["inlines"]]
            for block in sent.attachments[0].content["body"][1:-1]] == [
        [("要刪 ", {}), ("**/tmp/**", {"fontType": "Monospace"}), (" 裡的 ", {}), ("舊檔 ", {"weight": "Bolder"}),
         ("a.log", {"weight": "Bolder", "fontType": "Monospace"}), (" 嗎？", {})], *([(line, {})] for line in plain)]


def test_a_question_card_has_its_bold_words_plain_choices_and_a_line_for_the_notification(host):
    case = host(asks())
    case.press(message("要停哪一台？"))
    [sent] = messages(case)
    assert sent.summary == "助理有問題要問你：要先停 vm-a 嗎？"
    assert [(run["text"], run.get("weight")) for run in sent.attachments[0].content["body"][1]["inlines"]] == [
        ("要先停 ", None), ("vm-a", "Bolder"), (" 嗎？", None)]
    assert card_buttons(sent) == [("先停 vm-a", pressed()), ("等明天", pressed("2"))]
    assert [action["fallback"]["data"] for action in sent.attachments[0].content["actions"]] == [data(), data("2")]


@pytest.mark.parametrize("choices, numbers", [
    (list("abcdef"), False), (list("abcdefg"), True), (["長" * 16, "b"], False), (["長" * 16 + "a", "b"], True)])
def test_a_question_lists_its_choices_with_numbers_only_when_its_buttons_may_not_show_them_whole(host, choices, numbers):
    case = host(asks(choices=choices, allow_freeform=False))
    case.press(message("要哪一個？"))
    [sent] = messages(case)
    listed = [f"{n}. {choice}" for n, choice in enumerate(choices, 1)]
    assert rows(sent.attachments[0].content)[3:] == (listed if numbers else [])
    assert [title for title, _ in card_buttons(sent)] == (listed if numbers else choices)


@pytest.mark.parametrize("asking, words", [(asks(), None), (approves(), [HEAD, *STEP_LINES, BELOW])],
                         ids=["question", "approval"])
def test_when_teams_takes_no_card_its_words_end_the_stream(host, asking, words):
    case = host(asking)
    refusing(case, lambda item: item.attachments)
    case.press(message("要停哪一台？"))
    [sent] = messages(case)
    assert streams(sent) == FINAL
    assert sent.text == relay_main.bold(TEXT) if words is None else text_lines(sent) == words


@pytest.mark.parametrize("change, refused, titles", [
    ({}, True, ["先停 vm-a", "等明天"]),
    ({"question": "問" * 2_000, "choices": ["長" * 199 + str(n) for n in range(10)]}, False,
     [f"{n}. ".ljust(relay_main.TITLE_CHARS - 1, "長") + "…" for n in range(1, 11)])], ids=["refused", "too-large"])
def test_a_question_that_does_not_go_on_one_card_goes_as_text_with_its_buttons_after_it(host, change, refused, titles):
    case = host(asks(**change))
    refusing(case, lambda item: refused and item.summary)
    case.press(message("要停哪一台？"))
    said, buttons = messages(case)
    assert (said.text, streams(said), streams(buttons)) == (relay_main.bold(TEXT), FINAL, [])
    assert rows(buttons.attachments[0].content) == ["按一下就會送出你的回答："]
    assert [title for title, _ in card_buttons(buttons)] == titles


@pytest.mark.parametrize("asking, words", [(asks(), None), (approves(), [HEAD, *STEP_LINES, BELOW])],
                         ids=["question", "approval"])
def test_the_words_in_place_of_a_card_wait_for_teams_longer_than_a_card_does(host, monkeypatch, asking, words):
    monkeypatch.setattr(relay_main, "BUTTON_SECONDS", 0.05)
    case = host(asking)
    send = case.adapter.send_activities

    async def slow(context, activities):
        await asyncio.sleep(0.1)
        return await send(context, activities)

    case.adapter.send_activities = slow
    case.press(message("要停哪一台？"))
    [sent] = messages(case)
    assert sent.text == relay_main.bold(TEXT) if words is None else text_lines(sent) == words


def test_a_card_whose_stream_teams_closed_goes_out_on_its_own(host, capsys):
    case = host(asks())
    case.connector.fail = {"final"}
    case.press(message("要停哪一台？"))
    [sent] = messages(case)
    assert (sent.text, streams(sent)) == (None, []) and rows(sent.attachments[0].content)[1:3] == LINES
    assert "FA_RELAY_STREAM_CLOSED error=RuntimeError" in capsys.readouterr().out


@pytest.mark.parametrize("earlier", ["", "先前的回覆（剛完成）：\n\n「查天氣」\n\n晴天。"])
def test_an_earlier_reply_goes_first_and_what_the_reply_confirms_is_acknowledged_without_one_too(host, earlier):
    status, reply = asks(earlier)
    case = host((status, {**reply, "confirm": ["tm-1"]}), (200, {"cleared": 1}))
    case.press(message("要停哪一台？"))
    first, *rest = messages(case)
    assert (first.text, streams(first)) == (earlier, FINAL)
    assert [rows(item.attachments[0].content)[1:3] for item in ([first] if not earlier else rest)] == [LINES]
    assert case.fake.paths == [relay_main.PATH, relay_main.ACKS_PATH]


@pytest.mark.parametrize("listed", [
    {}, {"question": {**QUESTION, "choices": []}}, {"question": {**QUESTION, "later": 1}},
    {"approvals": [{"code": "1", "summary": "", "step": STEP}]}])
def test_a_reply_left_to_a_card_the_relay_cannot_draw_still_says_where_to_go(host, listed):
    case = host(waits(**listed))
    case.press(message("要停哪一台？"))
    assert case.connector.texts() == ["助理在等你處理，但這裡顯示不出來，請到工作台處理。"]


@pytest.mark.parametrize("card_taken", [True, False])
@pytest.mark.parametrize("reply, message_left", [
    (answered("停好了。"), ["停好了。"]),
    # The turn asks again: its card is all that follows.
    (asks("", notice="qn-" + "c" * 40), [])], ids=["result", "next-question"])
def test_the_message_says_which_answer_was_sent_only_when_the_card_does_not(host, card_taken, reply, message_left):
    case = host((200, {**reply[1], "card": "answered", "card_text": SAID}))
    case.connector.fail = set() if card_taken else {"update"}
    case.press(invoke(pressed()))
    assert [text for text in case.connector.texts() if text] == (
        message_left if card_taken else ["\n\n".join(["✅ " + SAID, *message_left])])
    assert len([item for item in messages(case) if item.attachments]) == (not message_left)


def test_what_follows_a_press_does_not_wait_until_teams_takes_the_pressed_card(direct, monkeypatch, capsys):
    monkeypatch.setattr(relay_main, "UPDATE_SECONDS", 0.05)
    refusals, take = [teams_error(429, "30")], Later.update_activity  # longer than ``direct`` lets a test run

    async def throttled(later, activity):
        if refusals:
            raise refusals.pop()
        await take(later, activity)

    monkeypatch.setattr(Later, "update_activity", throttled)

    async def scenario():
        api, board, bot = SlowApi(answered("", "needs_approval", question=QUESTION)), relay_main.Board(), Bot()
        api.gate.set()
        await start(api, board, bot, invoke(pressed()))[0]
        await drain(board)
        said, asked = bot.sent
        assert (said.text, said.attachments) == ("✅ " + SAID, None)  # the card could not say it in time
        assert rows(asked.attachments[0].content)[1:3] == LINES
        assert [rows(update.attachments[0].content) for update in bot.updates] == [["✅ " + SAID, *LINES]]

    direct(scenario)
    assert [line for line in capsys.readouterr().out.splitlines() if line.startswith("FA_RELAY_CARD_WRITE")] == [
        f"FA_RELAY_CARD_WRITE state=answered phase=confirm ok={ok}" for ok in (False, True)]


def test_a_later_press_of_another_choice_never_says_that_one_was_sent(host):
    handled = 200, {"state": "failed", "text": "這張卡已經處理過了。", "card": "handled", "card_only": True}
    case = host(answered("停好了。"), handled)
    case.press(invoke(pressed()))
    again = case.press(invoke(pressed("2"), activity="inv-2")).json()["value"]
    assert rows(again) == ["✅ " + SAID, *LINES] and len(case.fake.posts) == 1
    case.board.slots.clear()  # another replica of the relay
    case.press(invoke(pressed("2"), activity="inv-3"))
    assert updates(case)[-1] == ["這張卡已經處理過了。", *LINES] and case.connector.texts() == ["停好了。"]


def test_an_answer_that_was_not_saved_gets_its_question_and_buttons_back(host):
    case = host(asks(), (200, {"state": "failed", "text": "這次沒有送成，請再試一次。"}))
    case.press(message("要停哪一台？"))
    [sent] = messages(case)
    case.press(invoke(sent.attachments[0].content["actions"][0]["data"]))
    assert case.connector.updates[-1].attachments[0].content == sent.attachments[0].content
    assert case.connector.texts() == ["", "這次沒有送成，請再試一次。"]


@pytest.mark.parametrize("typed, quoted", [("先查\n  記憶體", "先查 記憶體"), ("長" * 201, "長" * 199 + "…")])
def test_an_alert_s_card_quotes_the_owners_own_answer_and_then_says_all_the_api_does(host, typed, quoted):
    said = f"已送出你的回答：「{quoted}」，助理會接著做。"
    case = host((200, {"state": "done", "text": said, "card": "answered", "card_only": True}))
    answer = case.press(invoke(pressed("other", {**SHOWN, "minutes_left": 7}, fa_answer_text=typed))).json()["value"]
    assert rows(answer) == [f"正在送出你的回答：「{quoted}」…", *LINES, NO_NEWS]
    assert updates(case) == [["✅ " + said, *LINES]] * 2 and case.connector.texts() == []
    assert case.fake.posts[0][1] == body("other", typed)


@pytest.mark.parametrize("shown", [
    None, "要先停 vm-a 嗎？", {}, {"question": "要先停 vm-a 嗎？"}, {**SHOWN, "choices": "ab"}, {**SHOWN, "choices": []},
    {**SHOWN, "later": 1}])
def test_what_a_button_carries_is_only_drawn_again_and_an_unreadable_one_counts_as_none(host, shown):
    case = host(answered("停好了。"))
    answer = case.press(invoke(pressed(shown=shown))).json()
    assert answer["value"] == relay_main.WORKING and case.fake.posts[0][1] == body()
    assert updates(case) == [["✅ " + SAID]] and case.connector.texts() == ["停好了。"]
