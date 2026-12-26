"""A waiting alert turn's ``ask_user`` question as one card, and a press on it. The relay's real ASGI app against a fake
FA API and a fake Bot Connector; no Azure, Teams or model."""

import asyncio

import pytest

from test_teams_relay import CHAT, GROUP, OWNER, card_buttons, card_lines, relay_main
from test_teams_relay_approval_buttons import message
from test_teams_relay_invoke import CARD_MESSAGE, Bot, SlowApi, direct, drain, host, start  # fixture
from test_teams_relay_notify import REFERENCE, relay  # fixture

KEY = "qn-" + "b" * 40
CHOICES = ["先停 vm-a", "等明天‮再看"]
NOTICE = {"kind": "question", "reference": REFERENCE, "notice": KEY, "question": "要先停 vm-a 嗎？\n\n還是等\u202e明天？",
          "choices": CHOICES, "allow_freeform": True, "minutes_left": 7}
SHOWN = {key: NOTICE[key] for key in ("question", "choices", "allow_freeform", "minutes_left")}
ANSWERED = ["✅ 已送出你的回答。"]
TEXT = "已送出你的回答，助理會接著做。"


def data(pick="1", **typed):
    return {"fa_answer": KEY, "pick": pick, **typed}


def invoke(value, *, activity="inv-1", kind="personal", conversation=CHAT, verb="fa_answer"):
    return {"type": "invoke", "name": "adaptiveCard/action", "id": activity, "channelId": "msteams",
            "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"}, "recipient": {"id": "28:relay"},
            "conversation": {"id": conversation, "conversationType": kind, "tenantId": "t"}, "replyToId": CARD_MESSAGE,
            "value": {"action": {"type": "Action.Execute", "verb": verb, "data": value}}}


def reply(card="answered", state="done", text=TEXT):
    return 200, {"state": state, "text": text, **({} if card is None else {"card": card})}


def body(pick="1", text=None, activity="inv-1"):
    return {"activity_id": activity, "chat_id": CHAT, "user_oid": OWNER, "notice": KEY, "pick": pick,
            **({} if text is None else {"text": text})}


def sent_card(chat):
    [sent] = chat.teams.sent
    [attachment] = sent.attachments
    assert sent.text is None and attachment.content_type == relay_main.CARD_TYPE
    return attachment.content


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_the_question_is_one_card_with_a_button_per_choice_and_a_box_for_the_owners_answer(relay, mode):
    chat = relay(mode=mode)
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    content = sent_card(chat)
    assert content["version"] == ("1.5" if mode == "execute" else "1.4")
    lines = [run["text"] for block in content["body"] if block["type"] == "RichTextBlock" for run in block["inlines"]]
    assert lines == ["助理有問題要問你，請在約 7 分鐘內回答", "要先停 vm-a 嗎？", "還是等\\u202e明天？",
                     "沒回答的話，助理會先用手上的資料做完。"]
    [box] = [block for block in content["body"] if block["type"] == "Input.Text"]
    assert (box["id"], box["isMultiline"], box["maxLength"], box["isRequired"], box["errorMessage"]) == (
        "fa_answer_text", True, 2000, True, "請先輸入你的回答。")
    assert [action["type"] for action in content["actions"]] == (
        ["Action.Execute"] * 3 if mode == "execute" else ["Action.Submit"] * 3)
    buttons = [("先停 vm-a", data(), "none"), ("等明天\\u202e再看", data("2"), "none"),
               ("送出我的回答", {"fa_answer": KEY, "pick": "other"}, None)]
    assert [(action["title"], action["data"], action.get("associatedInputs")) for action in content["actions"]] == [
        (title, {**value, "fa_shown": SHOWN}, inputs) for title, value, inputs in buttons]
    if mode == "execute":
        assert {action["verb"] for action in content["actions"]} == {"fa_answer"}
        submits = [action["fallback"] for action in content["actions"]]
        assert [(action["title"], action["data"], action.get("associatedInputs")) for action in submits] == buttons


def test_without_a_box_the_card_has_only_the_choice_buttons(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "allow_freeform": False}).json() == {"state": "sent"}
    content = sent_card(chat)
    assert [block["type"] for block in content["body"]] == ["RichTextBlock"] * 4
    assert [action["data"]["pick"] for action in content["actions"]] == ["1", "2"]
    assert all("associatedInputs" not in action for action in content["actions"])


def test_a_question_without_choices_is_the_box_alone(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "choices": []}).json() == {"state": "sent"}
    content = sent_card(chat)
    assert [action["fallback"]["data"] for action in content["actions"]] == [{"fa_answer": KEY, "pick": "other"}]


def test_a_long_choice_is_whole_in_the_card_and_cut_on_its_button_which_sends_its_number(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "choices": ["長" * 200]}).json() == {"state": "sent"}
    content = sent_card(chat)
    action = content["actions"][0]
    assert action["data"] == {**data(), "fa_shown": {**SHOWN, "choices": ["長" * 200]}}
    assert action["fallback"]["data"] == data()
    assert len(action["title"]) == relay_main.TITLE_CHARS and action["title"].endswith("…")
    assert "1. " + "長" * 200 in [run["text"] for block in content["body"] if block["type"] == "RichTextBlock"
                                  for run in block["inlines"]]


@pytest.mark.parametrize("question", ["問" * 2000, "問\n" * 1000, "\r\n" * 900 + "問" * 200, "**問**題" * 333])
@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_the_largest_question_the_api_sends_fits_one_card(relay, mode, question):
    chat = relay(mode=mode)
    largest = {**NOTICE, "question": question, "choices": ["選" * 200] * 10}
    assert chat.invoke(largest).json() == {"state": "sent"}
    assert relay_main.size(chat.teams.sent[0]) <= relay_main.TEXT_UTF16_BYTES


def test_a_long_address_can_wrap_and_an_indent_is_kept(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "question": "這台可以重開嗎？\n    " + "a" * 40}).json() == {"state": "sent"}
    lines = [run["text"] for block in sent_card(chat)["body"] if block["type"] == "RichTextBlock"
             for run in block["inlines"]]
    assert lines[2] == " \u00a0 \u00a0" + "a" * 32 + "\u200b" + "a" * 8


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_lines_past_the_twentieth_run_on_in_the_last_one(relay, newline):
    chat = relay()
    assert chat.invoke({**NOTICE, "question": newline.join(f"第 {n} 行" for n in range(1, 24))}).json() == {"state": "sent"}
    lines = [run["text"] for block in sent_card(chat)["body"] if block["type"] == "RichTextBlock"
             for run in block["inlines"]]
    assert lines[1:21] == [f"第 {n} 行" for n in range(1, 20)] + ["第 20 行 第 21 行 第 22 行 第 23 行"]


@pytest.mark.parametrize("change", [
    {"notice": "hr-" + "b" * 40},
    {"notice": "qn-xyz"},
    {"choices": ["x"] * 11},
    {"choices": [], "allow_freeform": False},
    {"choices": [""]},
    {"choices": ["長" * 201]},
    {"question": ""},
    {"question": "長" * 2001},
    {"minutes_left": 0},
    {"minutes_left": 61},
    {"allow_freeform": "true"},
])
def test_a_question_outside_the_apis_bounds_sends_nothing(relay, change):
    chat = relay()
    assert chat.invoke({**NOTICE, **change}).status_code == 422
    assert chat.teams.sent == []
    assert chat.invoke(NOTICE).json() == {"state": "sent"}


@pytest.mark.parametrize("pick, text, typed", [("1", None, {}), ("other", "先查記憶體", {"fa_answer_text": " 先查記憶體 "})])
def test_a_press_sends_the_answer_and_the_card_says_answered(host, pick, text, typed):
    case = host(reply())
    answer = case.press(invoke(data(pick, **typed)))
    assert answer.json() == {"statusCode": 200, "type": relay_main.MESSAGE_TYPE, "value": relay_main.WORKING}
    assert case.fake.paths == [relay_main.ANSWERS_PATH]
    assert [post for _, post in case.fake.posts] == [body(pick, text)]
    assert case.connector.texts() == [TEXT]
    assert [card_lines(update) for update in case.connector.updates] == [ANSWERED]
    assert "actions" not in case.connector.updates[-1].attachments[0].content


def test_a_reply_that_only_says_the_answer_was_sent_is_on_the_card_and_no_message_repeats_it(host):
    status, said = reply()
    case = host((status, {**said, "card_only": True}))
    case.press(invoke(data()))
    assert case.connector.texts() == []
    assert [card_lines(update) for update in case.connector.updates] == [["✅ " + TEXT]] * 2


@pytest.mark.parametrize("pick, text, typed", [("2", None, {}), ("other", "先查記憶體", {"fa_answer_text": "先查記憶體"})])
def test_a_submit_press_sends_the_same_answer(host, pick, text, typed):
    case = host(reply(), mode="submit")
    case.press(message(value=data(pick, **typed), reply_to=CARD_MESSAGE))
    assert case.fake.paths == [relay_main.ANSWERS_PATH]
    assert [post for _, post in case.fake.posts] == [body(pick, text, "act-1")]
    assert card_lines(case.connector.updates[-1]) == ANSWERED


@pytest.mark.parametrize("card, lines", [("handled", ["已處理過"]), ("expired", ["已過期"])])
def test_a_late_press_gets_the_apis_text_and_the_card_says_why(host, card, lines):
    case = host(reply(card, "failed", "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。"))
    case.press(invoke(data()))
    assert case.connector.texts() == ["這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。"]
    assert card_lines(case.connector.updates[-1]) == lines


def test_once_answered_a_press_of_any_button_answers_from_the_card_without_the_api(host):
    case = host(reply())
    case.press(invoke(data()))
    answer = case.press(invoke(data("2"), activity="inv-2")).json()
    assert answer["type"] == relay_main.CARD_TYPE
    assert [run["text"] for block in answer["value"]["body"] for run in block["inlines"]] == ANSWERED
    assert len(case.fake.posts) == 1


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_press_outside_the_personal_chat_sends_nothing_to_the_api(host, mode):
    case = host(reply(), mode=mode)
    case.press(invoke(data(), kind="groupChat", conversation=GROUP) if mode == "execute"
               else message(value=data(), reply_to=CARD_MESSAGE, kind="groupChat", conversation=GROUP))
    assert case.fake.paths == [] and case.connector.updates == []
    assert case.connector.texts() == [relay_main.TEXT_ONLY]
    case.press(invoke(data()) if mode == "execute" else message(value=data(), reply_to=CARD_MESSAGE))
    assert case.fake.paths == [relay_main.ANSWERS_PATH]


@pytest.mark.parametrize("value", [
    data("11"), data("0"), data("other"), data("other", fa_answer_text="   "),
    data("other", fa_answer_text="長" * 2001), {**data(), "fa_answer": "qn-short"},
    {**data(), "fa_answer": "hr-" + "b" * 40}, {**data(), "pick": 1}])
def test_a_malformed_press_is_not_sent(host, value):
    case = host(reply())
    assert case.press(invoke(value)).json()["value"] == relay_main.TEXT_ONLY
    assert case.fake.posts == [] and case.connector.updates == []
    case.press(invoke(data(), activity="inv-2"))
    assert [post for _, post in case.fake.posts] == [body(activity="inv-2")]


def test_a_question_press_under_another_verb_is_not_sent(host):
    case = host(reply())
    assert case.press(invoke(data(), verb="fa_suggest")).json()["value"] == relay_main.TEXT_ONLY
    assert case.fake.posts == []
    case.press(invoke(data(), activity="inv-2"))
    assert case.fake.paths == [relay_main.ANSWERS_PATH]


# The owner's own turn asks (2026-12-25): the reply has the whole question, and its buttons follow it.
ASKS = {"state": "needs_approval", "text": "助理有問題要問你：\n\n要先停 vm-a 嗎？",
        "question": {"notice": KEY, "choices": CHOICES}}


def test_a_reply_that_asks_is_followed_by_a_button_per_choice(host):
    case = host((200, ASKS))
    case.press(message("要停哪一台？"))
    said, buttons = [activity for activity in case.connector.sent if activity.type == "message"]
    assert said.text == ASKS["text"] and buttons.text is None and card_lines(buttons) == ["按一下就會送出你的回答："]
    assert card_buttons(buttons) == [("1. 先停 vm-a", data()), ("2. 等明天\\u202e再看", data("2"))]


@pytest.mark.parametrize("change, chat", [
    ({"question": {"notice": "hr-" + "b" * 40, "choices": CHOICES}}, {}),
    ({"question": {"notice": KEY, "choices": []}}, {}),
    ({}, {"kind": "groupChat", "conversation": GROUP})])
def test_without_choices_the_relay_can_draw_or_in_a_group_chat_the_question_is_its_text_alone(host, change, chat):
    case = host((200, {**ASKS, **change}))
    case.press(message("要停哪一台？", **chat))
    assert case.connector.texts() == [ASKS["text"]]


def test_the_card_says_answered_while_the_turn_still_runs_and_its_next_question_has_buttons_too(direct):
    async def scenario():
        api, board, bot = SlowApi(reply(state="running", text="還在跑。")), relay_main.Board(), Bot()
        api.gate.set()
        await start(api, board, bot, invoke(data()))[0]
        while not bot.updates:
            await asyncio.sleep(0)
        assert card_lines(bot.updates[0]) == ANSWERED and bot.sent == []
        following = {"notice": "qn-" + "c" * 40, "choices": ["好"]}
        api.replies = [(200, {**ASKS, "card": "answered", "question": following, "confirm": ["tm-earlier"]})]
        await drain(board)
        said, buttons = bot.sent
        assert said.text == ASKS["text"] and api.posts[-1]["request_ids"] == ["tm-earlier"]
        assert card_buttons(buttons) == [("1. 好", {"fa_answer": following["notice"], "pick": "1"})]

    direct(scenario)


def test_the_screenshots_of_the_answered_turn_are_fetched_after_its_result(host):
    status, done = reply(text="停好了。")
    image = {"version_id": "a" * 32, "media_type": "image/png", "byte_length": 10, "request_id": "r-1"}
    case = host((status, {**done, "images": [image]}))
    case.press(invoke(data()))
    assert case.fake.paths == [relay_main.ANSWERS_PATH, relay_main.IMAGES_PATH]


def test_a_result_notice_never_rewrites_an_expired_question_card_as_an_approval():
    async def scenario():
        board, writes = relay_main.Board(), []

        async def write(update):
            writes.append(update)

        board.settle((CHAT, "question-msg"), (OWNER, KEY), "expired")
        board.settle((CHAT, "approval-msg"), (OWNER, "123456"), "allowed")
        await board.refresh(write, CHAT)
        assert [card_lines(update) for update in writes] == [["✅ 已允許（代碼 123456）"]]

    asyncio.run(scenario())


def test_a_saved_answer_stays_on_the_card_when_a_later_press_of_it_is_handled_and_refresh_never_writes_it():
    async def scenario():
        board, writes = relay_main.Board(), []

        async def write(update):
            writes.append(update)

        message = (CHAT, "question-msg")
        assert board.settle(message, (OWNER, KEY), "answered") == "answered"
        assert board.settle(message, (OWNER, KEY), "handled") == "answered"
        assert board.shown(message, (OWNER, KEY)) == "answered"
        await board.refresh(write, CHAT)
        assert writes == []

    asyncio.run(scenario())


def test_a_question_no_turn_waits_on_names_no_deadline_and_invites_no_typing(relay):
    chat = relay()
    notice = {key: value for key, value in NOTICE.items() if key != "minutes_left"}
    assert chat.invoke({**notice, "allow_freeform": False}).json() == {"state": "sent"}
    content = sent_card(chat)
    lines = [run["text"] for block in content["body"] if block["type"] == "RichTextBlock" for run in block["inlines"]]
    assert lines == ["助理有問題要問你", "要先停 vm-a 嗎？", "還是等\\u202e明天？"]
    assert len(content["actions"]) == 2
