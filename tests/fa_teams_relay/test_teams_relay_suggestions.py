"""ADR-0028 step 2: an alert result's old 「建議下一步」 card is no longer sent, but one already in a chat can still be
pressed. The relay's real ASGI app against a fake FA API and a fake Bot Connector; no Azure, Teams or model."""

import pytest

from test_teams_relay import CHAT, GROUP, relay_main
from test_teams_relay_approval_buttons import message
from test_teams_relay_invoke import CARD_MESSAGE, host  # noqa: F401 (fixture)
from test_teams_relay_notify import REFERENCE, relay  # noqa: F401 (fixture)

NOTICE_KEY = "hr-" + "a" * 40
PICKED = "【需主人批准】重啟 vm-a，恢復服務"
RETIRED = "這張建議卡已停用，按了不會做任何事。現在修復改由批准卡處理：助理要改東西時，會另外送一張批准卡給你。"


def data(pick="2", text=PICKED, **typed):
    return {"fa_suggest": NOTICE_KEY, "pick": pick, **({} if text is None else {"text": text}), **typed}


def invoke(value, *, activity="inv-1", kind="personal", conversation=CHAT, verb="fa_suggest"):
    return {"type": "invoke", "name": "adaptiveCard/action", "id": activity, "channelId": "msteams",
            "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"}, "recipient": {"id": "28:relay"},
            "conversation": {"id": conversation, "conversationType": kind, "tenantId": "t"}, "replyToId": CARD_MESSAGE,
            "value": {"action": {"type": "Action.Execute", "verb": verb, "data": value}}}


def reply(text="助理在處理。", card=None, state="running", **extra):
    return 200, {"state": state, "text": text, **({} if card is None else {"card": card}), **extra}


def test_the_relay_refuses_the_suggestions_notice(relay):
    chat = relay()
    assert chat.invoke({"kind": "suggestions", "reference": REFERENCE, "notice": NOTICE_KEY,
                        "suggestions": [{"tag": "需主人批准", "text": PICKED}]}).status_code == 422
    assert chat.teams.sent == []


@pytest.mark.parametrize("value", [
    data("other", None), data("other", None, fa_other="   "), data("4"), data("2", ""),
    {**data(), "fa_suggest": "hr-short"}, data("2", "長" * 2001), {**data(), "pick": {"2": 1}},
    {**data(), "pick": ["2"]}])
def test_an_empty_or_malformed_press_is_not_sent(host, value):
    case = host(reply())
    assert case.press(invoke(value)).json()["value"] == relay_main.TEXT_ONLY
    assert case.fake.posts == [] and case.connector.updates == []


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_press_gets_the_apis_fixed_words_and_the_card_keeps_its_buttons(host, mode):
    case = host(reply(RETIRED, state="failed"), mode=mode)
    case.press(invoke(data()) if mode == "execute" else message(value=data(), reply_to=CARD_MESSAGE))
    assert case.fake.paths == [relay_main.SUGGESTIONS_PATH]
    assert case.connector.texts() == [RETIRED] and case.connector.updates == []


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_press_outside_the_personal_chat_sends_nothing_to_the_api(host, mode):
    case = host(reply(RETIRED, state="failed"), mode=mode)
    press = (invoke(data(), kind="groupChat", conversation=GROUP) if mode == "execute"
             else message(value=data(), reply_to=CARD_MESSAGE, kind="groupChat", conversation=GROUP))
    case.press(press)
    assert case.fake.paths == [] and case.connector.updates == []
    assert case.connector.texts() == [relay_main.TEXT_ONLY]
