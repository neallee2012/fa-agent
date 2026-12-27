"""ADR-0020 補充 2026-12-26: a card notice's answer says where Teams has each card, and a ``card_update`` puts the result
of a card decided somewhere else, or expired, on that message. The relay's real ASGI app and the SDK's real proactive
turn; only the Bot Connector is fake. No Azure, Teams or model."""

import pytest

from test_teams_relay import card_lines
from test_teams_relay_notify import CARD, NOTICE, REFERENCE, relay, teams_error  # fixture

CHAT = REFERENCE["conversation"]["id"]
SECOND = {**CARD, "code": "654321", "arguments": {"command": "df -h"}}
HUGE = {**CARD, "code": "111111", "arguments": {"command": "x" * 4_000}}
UPDATE = {"kind": "card_update", "reference": REFERENCE, "message": "teams-1", "state": "allowed",
          **{key: value for key, value in CARD.items() if key != "minutes_left"}}


@pytest.fixture
def chat(relay):
    """``updates``: what each card update put where; ``refusals``: errors the next ones raise."""
    made = relay()
    made.updates, made.refusals, made.teams.ids = [], [], True

    async def update(context, activity):
        if made.refusals:
            raise made.refusals.pop(0)
        made.updates.append((context.activity.conversation.id, activity))

    made.host.adapter.update_activity = update
    return made


@pytest.mark.parametrize("cards, errors, messages", [
    ([CARD, SECOND], [], ["sent-1", "sent-2"]),
    # The one that does not fit whole has its buttons on a message of their own, after the text.
    ([HUGE, SECOND], [], ["sent-3", "sent-1"]),
    # Teams took neither the second card nor its buttons.
    ([CARD, SECOND], [None, teams_error(400), None, teams_error(400)], ["sent-1", None])],
    ids=["whole", "buttons", "refused"])
def test_the_answer_to_a_notice_says_which_message_has_each_cards_buttons(chat, cards, errors, messages):
    chat.teams.errors = list(errors)
    assert chat.invoke({**NOTICE, "cards": cards}).json() == {"state": "sent", "messages": messages}


@pytest.mark.parametrize("state, text, head", [
    ("allowed", None, ["✅ 已允許"]),
    ("allowed", "已允許，助理會試著做這一步。結果會送到這段聊天。", ["✅ 已允許，助理會試著做這一步。", "結果會送到這段聊天。"]),
    ("denied", "已拒絕，這一步沒有執行。", ["⛔ 已拒絕，這一步沒有執行。"]),
    ("expired", "這張卡已經過期，沒有生效。", ["這張卡已經過期，沒有生效。"])])
def test_a_card_update_puts_the_result_and_the_step_on_the_cards_message_without_buttons(chat, state, text, head):
    body = {**UPDATE, "state": state, **({} if text is None else {"text": text})}
    assert chat.invoke(body).json() == {"state": "sent"}
    [(conversation, update)] = chat.updates
    assert (conversation, update.id, chat.teams.sent) == (CHAT, "teams-1", [])
    lines = [line.replace("\u200b", "") for line in card_lines(update)]
    assert "\n".join(lines).startswith("\n".join(head))
    assert "".join(lines).endswith("command：rm 舊檔.txt")
    assert not [action for action in update.attachments[0].content.get("actions", ())
                if action["type"] != "Action.ShowCard"]


def test_a_step_that_does_not_fit_leaves_its_name_on_the_updated_card(chat):
    body = {**UPDATE, "arguments": {"command": "x" * 12_000}}
    assert chat.invoke(body).json() == {"state": "sent"}
    assert card_lines(chat.updates[0][1]) == ["✅ 已允許（shell）"]


def test_a_card_teams_does_not_change_is_answered_failed_after_a_second_try(chat, capsys):
    chat.refusals = [teams_error(502), teams_error(502)]
    assert chat.invoke(UPDATE).json() == {"state": "failed"}
    assert chat.updates == [] and chat.refusals == []
    out = capsys.readouterr().out
    assert "FA_RELAY_CARD_WRITE state=allowed phase=elsewhere ok=False" in out
    assert "teams-1" not in out and CHAT not in out


@pytest.mark.parametrize("change", [{"state": "answered"}, {"message": ""}, {"code": "12345"}, {"minutes_left": 3}])
def test_a_card_update_of_another_shape_is_refused(chat, change):
    assert chat.invoke({**UPDATE, **change}).status_code == 422
    assert chat.updates == []


ASKED = {"kind": "question", "reference": REFERENCE, "notice": "qn-" + "b" * 40, "question": "可以結案嗎？",
         "choices": ["同意結案", "繼續查"], "allow_freeform": False}
ANSWERED = {"kind": "question_update", "reference": REFERENCE, "message": "teams-1", "question": ASKED["question"],
            "state": "answered", "text": "已送出你的回答：「同意結案」。"}


def test_the_answer_to_a_question_says_which_message_has_its_card(chat):
    assert chat.invoke(ASKED).json() == {"state": "sent", "messages": ["sent-1"]}


@pytest.mark.parametrize("change, head", [
    ({}, "✅ 已送出你的回答：「同意結案」。"),
    ({"state": "expired", "text": "這件事有新的進展，這張卡不用回答了。"}, "這件事有新的進展，這張卡不用回答了。")])
def test_a_question_update_puts_the_answer_and_the_question_on_its_message_without_buttons(chat, change, head):
    assert chat.invoke({**ANSWERED, **change}).json() == {"state": "sent"}
    [(conversation, update)] = chat.updates
    assert (conversation, update.id, chat.teams.sent) == (CHAT, "teams-1", [])
    assert card_lines(update) == [head, "可以結案嗎？"]
    assert "actions" not in update.attachments[0].content
