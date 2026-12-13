"""A waiting alert turn's ``ask_user`` question as one card, and a press on it. The relay's real ASGI app against a fake
FA API and a fake Bot Connector; no Azure, Teams or model."""

import asyncio

import pytest

from test_teams_relay import CHAT, GROUP, OWNER, card_lines, relay_main
from test_teams_relay_approval_buttons import message
from test_teams_relay_invoke import CARD_MESSAGE, host  # fixture
from test_teams_relay_notify import REFERENCE, relay  # fixture

KEY = "qn-" + "b" * 40
CHOICES = ["先停 vm-a", "等明天‮再看"]
NOTICE = {"kind": "question", "reference": REFERENCE, "notice": KEY, "question": "要先停 vm-a 嗎？\n還是等明天？",
          "choices": CHOICES, "allow_freeform": True, "minutes_left": 7}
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
    assert lines == ["助理在告警處理中有問題要問你（約 7 分鐘內回答；沒回答時助理會先用手上的資料完成）：",
                     "要先停 vm-a 嗎？\\u000a還是等明天？", "1. 先停 vm-a", "2. 等明天\\u202e再看"]
    [box] = [block for block in content["body"] if block["type"] == "Input.Text"]
    assert (box["id"], box["isMultiline"], box["maxLength"], box["isRequired"], box["errorMessage"]) == (
        "fa_answer_text", True, 2000, True, "請先輸入你的回答。")
    assert [action["type"] for action in content["actions"]] == (
        ["Action.Execute"] * 3 if mode == "execute" else ["Action.Submit"] * 3)
    submits = [action.get("fallback", action) for action in content["actions"]]
    assert [(action["title"], action["data"], action.get("associatedInputs")) for action in submits] == [
        ("1. 先停 vm-a", data(), "none"), ("2. 等明天\\u202e再看", data("2"), "none"),
        ("送出我的回答", {"fa_answer": KEY, "pick": "other"}, None)]
    if mode == "execute":
        assert {action["verb"] for action in content["actions"]} == {"fa_answer"}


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
    assert [action["data"] for action in content["actions"]] == [{"fa_answer": KEY, "pick": "other"}]


def test_a_long_choice_is_whole_in_the_card_and_its_button_names_only_its_number(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "choices": ["長" * 200]}).json() == {"state": "sent"}
    content = sent_card(chat)
    action = content["actions"][0]
    assert action["data"] == data() and action["fallback"]["data"] == data()
    assert len(action["title"]) == relay_main.TITLE_CHARS and action["title"].endswith("…")
    assert "1. " + "長" * 200 in [run["text"] for block in content["body"] if block["type"] == "RichTextBlock"
                                  for run in block["inlines"]]


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_the_largest_question_the_api_sends_fits_one_card(relay, mode):
    chat = relay(mode=mode)
    largest = {**NOTICE, "question": "問" * 2000, "choices": ["選" * 200] * 10}
    assert chat.invoke(largest).json() == {"state": "sent"}
    assert relay_main.size(chat.teams.sent[0]) <= relay_main.TEXT_UTF16_BYTES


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


@pytest.mark.parametrize("pick, text, typed", [("2", None, {}), ("other", "先查記憶體", {"fa_answer_text": "先查記憶體"})])
def test_a_submit_press_sends_the_same_answer(host, pick, text, typed):
    case = host(reply(), mode="submit")
    case.press(message(value=data(pick, **typed), reply_to=CARD_MESSAGE))
    assert case.fake.paths == [relay_main.ANSWERS_PATH]
    assert [post for _, post in case.fake.posts] == [body(pick, text, "act-1")]
    assert card_lines(case.connector.updates[-1]) == ANSWERED


@pytest.mark.parametrize("card, lines", [("handled", ["已處理過"]), ("expired", ["已過期"])])
def test_a_late_press_gets_the_apis_text_and_the_card_says_why(host, card, lines):
    case = host(reply(card, "failed", "這個項目已過期。"))
    case.press(invoke(data()))
    assert case.connector.texts() == ["這個項目已過期。"]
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
