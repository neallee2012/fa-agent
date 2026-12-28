"""The relay's ``/invocations`` (ADR-0020 PR3) on its real ASGI app and the SDK's real proactive send; only the Bot
Connector is fake: it records what would reach Teams or raises the connector's error. No Azure, Teams or model."""

import asyncio
import importlib.util
import html
import json
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from starlette.testclient import TestClient

SOURCE = Path(__file__).resolve().parents[2] / "src" / "fa-teams-relay" / "main.py"
spec = importlib.util.spec_from_file_location("fa_teams_relay_main_notify", SOURCE)
relay_main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay_main)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Card deadlines read ``UNTIL`` with their minutes left; the real one is in ``test_a_card_says_the_day...``."""
    real = relay_main.until
    monkeypatch.setattr(relay_main, "until", UNTIL.format)
    return real


UNTIL = "台北時間 12-28 09:0{}"

CLIENT_ID = "0e0e0e0e-0000-4000-8000-0000000000cc"
CALLER = "0e0e0e0e-0000-4000-8000-0000000000ee"
OTHER = "0e0e0e0e-0000-4000-8000-0000000000ff"
TENANT = "0e0e0e0e-0000-4000-8000-0000000000dd"
REFERENCE = {"serviceUrl": "https://smba.example.test/teams/", "bot": {"id": "28:relay"},
             "conversation": {"id": "a:teams-chat", "tenantId": TENANT, "conversationType": "personal"}}
CARD = {"code": "123456", "tool": "shell", "target": "/srv/fa/files", "arguments": {"command": "rm 舊檔.txt"},
        "minutes_left": 9}
NOTICE = {"kind": "card_notice", "reference": REFERENCE, "cards": [CARD], "more": 0,
          "workbench_url": "https://workbench.example.test/"}
RESULT = {"kind": "result", "reference": REFERENCE, "text": "已整理好三份報告。"}


class Teams:
    """The Bot Connector behind the SDK's proactive send. As the client factory it records each send's continuation
    and the app ID it claims; as ``send_activities`` it records each activity, or raises the next queued error (None
    lets that send through)."""

    def __init__(self, *errors):
        self.errors, self.continuations, self.app_ids, self.sent = list(errors), [], [], []
        self.ids = False  # whether Teams gives each message's ID, which the relay's answer then has

    async def create_connector_client(self, context, claims_identity, *args, **kwargs):
        self.continuations.append(context.activity)
        self.app_ids.append(claims_identity.claims["appid"])
        return SimpleNamespace(close=self.close)

    async def create_user_token_client(self, *args, **kwargs):
        return SimpleNamespace(close=self.close)

    async def close(self):
        pass

    async def send_activities(self, context, activities):
        error = self.errors.pop(0) if self.errors else None
        if error is not None:  # None in the queue: that send goes through
            raise error
        self.sent.extend(activities)
        return [SimpleNamespace(id="sent-%d" % len(self.sent) if self.ids else None)]


def teams_error(status, body=""):
    return aiohttp.ClientResponseError(SimpleNamespace(real_url="https://smba.example.test/"), (), status=status,
                                       message=body)


def blocked_body(code):
    return json.dumps({"error": {"code": "Forbidden", "subCode": code, "message": "synthetic"}})


@pytest.fixture
def relay(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv(relay_main.CLIENT_ID_KEY, CLIENT_ID)
    clients = []

    def start(*errors, caller=CALLER, mode="execute"):
        teams, sleeps = Teams(*errors), []

        async def sleep(seconds):
            sleeps.append(seconds)

        host = relay_main.build_app(None, caller=caller, mode=mode, sleep=sleep)
        host.adapter._channel_service_client_factory = teams
        host.adapter.send_activities = teams.send_activities
        client = TestClient(host).__enter__()
        clients.append(client)

        def invoke(body, *, user=CALLER):
            content = body if isinstance(body, str) else json.dumps(body)
            return client.post("/invocations", content=content, headers={
                "content-type": "application/json", **({} if user is None else {"x-agent-user-id": user})})

        return SimpleNamespace(invoke=invoke, teams=teams, sleeps=sleeps, host=host)

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def test_without_the_flag_invocations_answer_501_as_before(relay):
    chat = relay(caller=None)
    assert chat.invoke(NOTICE).status_code == 501
    assert chat.teams.continuations == []


@pytest.mark.usefixtures("text_form")
def test_a_notice_from_the_api_identity_goes_into_the_owners_one_to_one_chat(relay):
    chat = relay()
    response = chat.invoke(NOTICE)
    assert response.status_code == 200 and response.json() == {"state": "sent"}
    continuation, again = chat.teams.continuations  # the text, then the card's buttons
    assert chat.teams.app_ids == [CLIENT_ID] * 2 and again.conversation.id == continuation.conversation.id
    assert str(continuation.channel_id) == "msteams"
    assert continuation.service_url == REFERENCE["serviceUrl"]
    assert continuation.recipient.id == "28:relay"
    assert (continuation.conversation.id, continuation.conversation.tenant_id,
            continuation.conversation.conversation_type) == ("a:teams-chat", TENANT, "personal")
    message, buttons = chat.teams.sent
    assert message.type == "message" and message.text_format == "xml" and not message.entities
    assert not message.attachments and not buttons.text


@pytest.mark.parametrize("user", [OTHER, None, CALLER.upper()])
def test_any_other_caller_is_refused_and_nothing_is_sent(relay, user):
    chat = relay()
    assert chat.invoke(NOTICE, user=user).status_code == 403
    assert chat.teams.continuations == []


@pytest.fixture
def text_form(monkeypatch):
    """No card fits whole, so the notice goes as its text and small button cards."""
    monkeypatch.setattr(relay_main.CardNotice, "whole", lambda self, mode: [(item, None) for item in self.cards])


def shown(message):
    """What Teams shows of a notice's text: its lines, with the HTML undone."""
    assert message.text_format == "xml" and "\n" not in message.text
    return html.unescape(message.text.replace("<br/>", "\n")).replace("\u00a0", " ")


DROP = object()


def changed(body, path, value):
    body = json.loads(json.dumps(body))
    *parents, last = path
    target = body
    for key in parents:
        target = target[key]
    if value is DROP:
        del target[last]
    else:
        target[last] = value
    return body


@pytest.mark.parametrize("body", [
    changed(NOTICE, ["text"], "任意文字"),
    changed(NOTICE, ["cards", 0, "note"], "多的"),
    changed(NOTICE, ["reference", "user"], {"id": "29:user"}),
    changed(NOTICE, ["reference", "conversation", "name"], "x"),
    changed(RESULT, ["cards"], []),
    changed(RESULT, ["steps"], []),
    changed(RESULT, ["steps"], [{"tool": "shell", "target": "/srv"}]),
    changed(NOTICE, ["cards", 0, "explanation"], {"purpose": "重開機"}),
    changed(NOTICE, ["cards", 0, "explanation"], {"purpose": " \n", "reason": "停了"}),
    changed(NOTICE, ["cards", 0, "explanation"], {"purpose": "字" * 201, "reason": "停了"}),
    changed(NOTICE, ["reference"], DROP),
    changed(NOTICE, ["kind"], "reminder"),
    changed(NOTICE, ["cards"], [CARD] * 6),
    changed(NOTICE, ["cards"], []),
    changed(NOTICE, ["cards", 0, "code"], "12345"),
    changed(NOTICE, ["cards", 0, "minutes_left"], "9"),
    changed(NOTICE, ["cards", 0, "arguments"], "rm -rf /"),
    changed(NOTICE, ["reference", "conversation", "conversationType"], "groupChat"),
    changed(NOTICE, ["reference", "serviceUrl"], "http://smba.example.test/teams/"),
    changed(NOTICE, ["workbench_url"], "javascript:alert(1)"),
    changed(RESULT, ["text"], ""),
    "not json",
])
def test_a_body_outside_the_two_shapes_is_refused_and_nothing_is_sent(relay, body):
    chat = relay()
    assert chat.invoke(body).status_code == 422
    assert chat.teams.continuations == []


WHY = {"purpose": "把 vm-1 重新開機，恢復服務。", "reason": "告警 15:47 觸發；這台 VM 目前是停止狀態。"}
UNSAID = "助理沒有寫這個動作的目的和原因。"


@pytest.mark.usefixtures("text_form")
def test_the_card_notice_is_the_relays_fixed_template(relay):
    chat = relay()
    other = {"code": "654321", "tool": "mcp_github_create_issue", "target": "github:fa/ops",
             "arguments": {"title": "週報", "labels": ["ops"]}, "minutes_left": 8, "explanation": WHY}
    assert chat.invoke({**NOTICE, "cards": [CARD, other], "more": 2}).json() == {"state": "sent"}
    assert shown(chat.teams.sent[0]) == (
        "助理有 4 步在等你批准。\n\n"
        f"1. {UNSAID}\n工具：shell\n目標：/srv/fa/files\n參數\ncommand：rm 舊檔.txt\n"
        "台北時間 12-28 09:09 前有效。請按下面的「允許」或「拒絕」；按鈕沒出現時，請到工作台處理。\n\n"
        f"2. 目的：{WHY['purpose']}\n原因：{WHY['reason']}\n"
        "工具：mcp_github_create_issue\n目標：github:fa/ops\n參數\nlabels[0]：ops\ntitle：週報\n"
        "台北時間 12-28 09:08 前有效。請按下面的「允許」或「拒絕」；按鈕沒出現時，請到工作台處理。\n\n"
        "另外 2 步放不進這則訊息，請到工作台處理。\n\n"
        "也可以到工作台處理：https://workbench.example.test/")


@pytest.mark.usefixtures("text_form")
def test_a_notice_too_long_with_an_argument_a_line_goes_with_its_json_on_one_line(relay):
    chat = relay()
    many = {"section": {"with_a_long_name_every_line_repeats": list(range(400))}, "z": 1}
    assert chat.invoke({**NOTICE, "cards": [{**CARD, "arguments": many, "explanation": WHY}]}).json() == {"state": "sent"}
    lines = shown(chat.teams.sent[0]).split("\n")
    assert lines[2:6] == [f"1. 目的：{WHY['purpose']}", f"原因：{WHY['reason']}", "工具：shell", "目標：/srv/fa/files"]
    assert lines[6] == "參數：" + json.dumps(many, separators=(",", ":"), sort_keys=True)


@pytest.mark.usefixtures("text_form")
def test_the_arguments_are_shown_character_for_character_never_as_markup(relay):
    chat = relay()
    script = "a  &&   b <br/> <a href=x>&lt;</a> **c** `d` [e](https://evil.example.test/)"
    assert chat.invoke({**NOTICE, "cards": [{**CARD, "arguments": {"script": script}}]}).json() == {"state": "sent"}
    message = chat.teams.sent[0]
    assert f"script：{script}" in shown(message).split("\n")
    assert "<" not in message.text.replace("<br/>", "") and "  " not in message.text


@pytest.mark.usefixtures("text_form")
def test_a_notice_whose_markup_does_not_fit_goes_as_the_plain_text_the_api_sized(relay):
    chat = relay()
    script = "<" * 9_000
    assert chat.invoke({**NOTICE, "cards": [{**CARD, "arguments": {"script": script}}]}).json() == {"state": "sent"}
    message = chat.teams.sent[0]
    assert message.text_format == "plain" and script in message.text and "請按下面的「允許」或「拒絕」" in message.text
    assert relay_main.size(message) <= relay_main.TEXT_UTF16_BYTES


def test_a_notice_with_no_card_that_fits_and_no_workbench_link_sends_no_code(relay):
    chat = relay()
    body = changed({**NOTICE, "cards": [], "more": 1}, ["workbench_url"], DROP)
    assert chat.invoke(body).json() == {"state": "sent"}
    assert shown(chat.teams.sent[0]) == (
        "助理有 1 步在等你批准。\n\n另外 1 步放不進這則訊息，請到工作台處理。\n\n也可以到工作台處理。")


def test_a_result_is_sent_as_the_api_worded_it(relay):
    chat = relay()
    assert chat.invoke(RESULT).json() == {"state": "sent"}
    [message] = chat.teams.sent
    assert message.text == RESULT["text"] and message.text_format is None


def test_a_message_over_the_teams_bound_is_refused_and_nothing_is_sent(relay):
    chat = relay()
    assert chat.invoke({**RESULT, "text": "字" * 12_001}).status_code == 422
    assert chat.teams.continuations == []


@pytest.mark.parametrize("extra,space", [(0, "\u200a"), (12_000 - len("**一）**二"), "")])
def test_a_result_gets_its_bold_fixed_unless_that_makes_it_too_long(relay, extra, space):
    chat = relay()
    assert chat.invoke({**RESULT, "text": "**一）**二" + "字" * extra}).json() == {"state": "sent"}
    assert chat.teams.sent[-1].text == f"**一）**{space}二" + "字" * extra


@pytest.mark.parametrize("code", sorted(relay_main.BLOCKED_CODES))
@pytest.mark.parametrize("shape", [blocked_body, lambda code: json.dumps({"error": {"code": code}})])
def test_a_blocked_or_removed_app_answers_blocked_and_is_not_retried(relay, code, shape):
    chat = relay(teams_error(403, shape(code)))
    assert chat.invoke(NOTICE).json() == {"state": "blocked"}
    assert len(chat.teams.continuations) == 1 and chat.sleeps == []


@pytest.mark.usefixtures("text_form")
@pytest.mark.parametrize("body", [blocked_body("SomethingElse"), "", "<html>forbidden</html>"])
def test_any_other_403_is_a_failure_and_is_not_retried(relay, body):
    chat = relay(teams_error(403, body))
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert len(chat.teams.continuations) == 1 and chat.sleeps == []


@pytest.mark.usefixtures("text_form")
@pytest.mark.parametrize("status", sorted(relay_main.RETRY_STATUSES))
def test_a_busy_teams_is_tried_again_after_a_short_backoff(relay, status):
    chat = relay(teams_error(status), teams_error(status))
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    assert len(chat.teams.continuations) == 4 and [message.text for message in chat.teams.sent][1:] == [None]
    assert 0.25 <= chat.sleeps[0] <= 0.5 and 0.5 <= chat.sleeps[1] <= 1.0


@pytest.mark.usefixtures("text_form")
def test_retries_stop_after_three_and_a_few_seconds(relay):
    chat = relay(*[teams_error(429)] * 10)
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert len(chat.teams.continuations) == 4 and chat.teams.sent == []
    assert len(chat.sleeps) == 3 and sum(chat.sleeps) <= 3.5
    assert all(low <= delay <= 2 * low for low, delay in zip((0.25, 0.5, 1.0), chat.sleeps))


@pytest.mark.usefixtures("text_form")
@pytest.mark.parametrize("error", [teams_error(500), teams_error(404), teams_error(401), RuntimeError("synthetic")])
def test_any_other_error_is_a_failure_with_no_retry(relay, error):
    chat = relay(error)
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert len(chat.teams.continuations) == 1 and chat.sleeps == []


@pytest.mark.usefixtures("text_form")
def test_a_failed_send_never_posts_the_sdks_error_text_into_the_chat(relay):
    chat = relay(teams_error(500, "synthetic-connector-body"))
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert chat.teams.sent == []


@pytest.mark.usefixtures("text_form")
@pytest.mark.parametrize("body", [json.dumps({"error": {"code": {"nested": 1}, "subCode": ["x"]}}), "[1]", "null"])
def test_an_odd_403_body_is_a_failure_not_a_crash(relay, body):
    chat = relay(teams_error(403, body))
    response = chat.invoke(NOTICE)
    assert response.status_code == 200 and response.json() == {"state": "failed"}


@pytest.mark.usefixtures("text_form")
def test_a_target_or_argument_cannot_fake_a_line_or_reorder_the_notice(relay):
    chat = relay()
    card = {**CARD, "tool": "shell‮", "target": "/srv\n參數：{\"command\": \"ls\"}",
            "arguments": {"command": "rm‮ -rf\n/"}}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    lines = shown(chat.teams.sent[0]).split("\n")
    assert "工具：shell\\u202e" in lines
    assert "目標：/srv\\u000a參數：{\"command\": \"ls\"}" in lines
    at = lines.index("command：")
    assert lines[at + 1:at + 3] == ["│ rm\\u202e -rf", "│ /"]


@pytest.mark.usefixtures("text_form")
def test_logs_carry_the_outcome_never_the_text_or_arguments(relay, capsys, caplog):
    chat = relay(teams_error(429))
    body = changed(NOTICE, ["cards", 0, "arguments"], {"secret": "synthetic-argument-value"})
    chat.invoke(body)
    chat.invoke({**RESULT, "text": "synthetic-result-text"}, user=OTHER)
    chat.invoke(changed(RESULT, ["text"], "synthetic-invalid-text") | {"extra": 1})
    logged = capsys.readouterr().out + caplog.text
    assert "FA_RELAY_NOTIFY kind=card_notice state=sent attempts=2 status=-" in logged
    assert "FA_RELAY_NOTIFY_REFUSED caller=" in logged and OTHER not in logged
    for secret in ("synthetic-argument-value", "synthetic-result-text", "synthetic-invalid-text", "123456", "舊檔"):
        assert secret not in logged


@pytest.mark.parametrize("value,expected", [(None, None), ("", None), ("  ", None), (f" {CALLER} ", CALLER)])
def test_the_caller_flag_is_off_unless_set(value, expected):
    environ = {} if value is None else {relay_main.NOTIFY_CALLER_ENV: value}
    assert relay_main.notify_caller(environ) == expected


@pytest.mark.usefixtures("text_form")
def test_an_sdk_error_after_teams_accepted_the_message_still_answers_sent(relay):
    chat = relay()

    async def broken_close():
        raise RuntimeError("closing the connector failed")

    chat.teams.close = broken_close
    response = chat.invoke(NOTICE)
    assert response.json() == {"state": "sent"}
    assert len(chat.teams.sent) == 2


def test_a_hung_send_answers_failed_within_the_bound(relay, monkeypatch):
    monkeypatch.setattr(relay_main, "SEND_TIMEOUT_SECONDS", 0.2)

    async def hang(self, context, activities):
        await asyncio.sleep(30)

    monkeypatch.setattr(Teams, "send_activities", hang)
    chat = relay()
    response = chat.invoke(NOTICE)
    assert response.json() == {"state": "failed"}


def test_a_blocked_app_still_answers_blocked_when_sdk_cleanup_also_fails(relay):
    chat = relay(teams_error(403, blocked_body("MessageWritesBlocked")))

    async def broken_close():
        raise RuntimeError("closing the connector failed")

    chat.teams.close = broken_close
    assert chat.invoke(NOTICE).json() == {"state": "blocked"}
    assert chat.teams.sent == []


# ADR-0020 §3: after the text, one Adaptive Card message per card with 「允許」「拒絕」 buttons.
OTHER_CARD = {"code": "654321", "tool": "mcp_github_create_issue", "target": "github:fa/ops",
              "arguments": {"title": "週報"}, "minutes_left": 8}


def adaptive(message):
    [attachment] = message.attachments
    assert attachment.content_type == "application/vnd.microsoft.card.adaptive"
    assert attachment.content["type"] == "AdaptiveCard" and attachment.content["version"] in {"1.4", "1.5"}
    return attachment.content


def runs(content):
    """Every text the card shows, and how: a TextRun never renders Markdown."""
    return [(block["type"], run["type"], run["text"]) for block in content["body"] for run in block["inlines"]]


@pytest.mark.usefixtures("text_form")
@pytest.mark.parametrize("mode,kind", [("execute", "Action.Execute"), ("submit", "Action.Submit")])
def test_each_card_gets_its_own_button_message_after_the_full_text(relay, mode, kind):
    chat = relay(mode=mode)
    assert chat.invoke({**NOTICE, "cards": [CARD, OTHER_CARD], "more": 1}).json() == {"state": "sent"}
    text, *buttons = chat.teams.sent
    assert text.text.count("請按下面的「允許」或「拒絕」；按鈕沒出現時，請到工作台處理。") == 2
    assert not text.attachments and len(buttons) == 2
    for message, index, card in zip(buttons, (1, 2), (CARD, OTHER_CARD)):
        content = adaptive(message)
        assert json.loads(raw(content)) == card["arguments"]
        content["actions"].pop()  # the exact JSON; the two buttons stay
        assert [action["type"] for action in content["actions"]] == [kind] * 2
        # Universal Actions need 1.5; an older client presses the Action.Submit fallback, which decides the same.
        assert content["version"] == ("1.5" if mode == "execute" else "1.4")
        pressed = [("允許", {"fa_choice": "allow_once", "code": card["code"]}), ("拒絕", {"fa_choice": "deny", "code": card["code"]})]
        assert [action.get("fallback") for action in content["actions"]] == ([
            {"type": "Action.Submit", "title": title, "data": data} for title, data in pressed]
            if mode == "execute" else [None, None])
        assert [action.get("verb") for action in content["actions"]] == ["fa_decide" if mode == "execute" else None] * 2
        name = f"（{index}. {card['tool']}）"
        assert [(action["title"], action["data"]) for action in content["actions"]] == [
            (title, {**data, relay_main.SHOWN_KEY: {"subject": name}}) for title, data in pressed]
        assert [text for *_, text in runs(content)] == [
            f"{index}. 工具：{card['tool']}（{UNTIL.format(card['minutes_left'])} 前有效）"]
        # Nothing in the text gives the code, so neither does the pressed card.
        press = relay_main.button(SimpleNamespace(type="message", name=None, text=None, value=content["actions"][0]["data"]))
        assert [texts(card.content)[0] for card in (press.working(), press.again(mode), press.done("allowed"))] == [
            f"處理中…{name}", f"請按「允許」或「拒絕」{name}。", f"✅ 已允許{name}"]
        assert card["target"] not in json.dumps(content, ensure_ascii=False)


@pytest.mark.usefixtures("text_form")
def test_a_button_card_leaves_the_json_out_when_that_does_not_fit(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "cards": [{**CARD, "arguments": {"script": "x" * 11_500}}]}).json() == {"state": "sent"}
    text, buttons = chat.teams.sent
    assert "x" * 11_500 in text.text
    assert [action["title"] for action in adaptive(buttons)["actions"]] == ["允許", "拒絕"]


def test_a_notice_with_no_card_that_fits_sends_no_buttons(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "cards": [], "more": 2}).json() == {"state": "sent"}
    assert len(chat.teams.sent) == 1


@pytest.mark.usefixtures("text_form")
def test_a_tool_name_can_neither_add_markdown_nor_fake_a_line_on_the_card(relay):
    chat = relay()
    card = {**CARD, "tool": "[看這裡](https://evil.example.test/)**急**\n2. 工具：safe‮"}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    content = adaptive(chat.teams.sent[1])
    assert {(block, run) for block, run, _ in runs(content)} == {("RichTextBlock", "TextRun")}
    assert runs(content)[0][2] == "1. 工具：[看這裡](https://evil.example.test/)**急**\\u000a2. 工具：safe\\u202e（台北時間 12-28 09:09 前有效）"


@pytest.mark.usefixtures("text_form")
def test_an_oversized_button_card_is_dropped_and_the_text_still_goes(relay, monkeypatch, capsys):
    monkeypatch.setattr(relay_main, "TEXT_UTF16_BYTES", 1700)
    chat = relay()
    long = {**CARD, "code": "111111", "tool": "工" * 256}
    assert chat.invoke({**NOTICE, "cards": [long, OTHER_CARD]}).json() == {"state": "sent"}
    text, *buttons = chat.teams.sent
    assert "工" * 256 in text.text and OTHER_CARD["tool"] in text.text
    assert [adaptive(message)["actions"][0]["data"]["code"] for message in buttons] == ["654321"]
    out = capsys.readouterr().out
    assert "FA_RELAY_NOTIFY_BUTTONS_DROPPED reason=too_long count=1" in out and "buttons=1/1" in out


@pytest.mark.usefixtures("text_form")
def test_a_button_message_teams_refuses_leaves_the_notice_sent(relay, capsys):
    chat = relay(None, teams_error(500))
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    assert len(chat.teams.sent) == 1 and chat.teams.sent[0].text
    assert "FA_RELAY_NOTIFY kind=card_notice state=sent attempts=1 status=- buttons=0/1" in capsys.readouterr().out


@pytest.mark.usefixtures("text_form")
def test_no_buttons_are_sent_when_the_text_was_not(relay):
    chat = relay(teams_error(500))
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert chat.teams.sent == [] and len(chat.teams.continuations) == 1


@pytest.mark.usefixtures("text_form")
def test_buttons_still_sending_at_the_bound_leave_the_notice_sent(relay, monkeypatch):
    monkeypatch.setattr(relay_main, "SEND_TIMEOUT_SECONDS", 0.2)
    sent = []

    async def text_then_hang(self, context, activities):
        if sent:
            await asyncio.sleep(30)
        sent.extend(activities)
        return [SimpleNamespace(id="sent-1")]

    monkeypatch.setattr(Teams, "send_activities", text_then_hang)
    chat = relay()
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    assert len(sent) == 1 and sent[0].text


@pytest.mark.usefixtures("text_form")
def test_a_hung_button_send_answers_sent_within_the_button_budget(relay, monkeypatch):
    monkeypatch.setattr(relay_main, "BUTTON_SECONDS", 0.2)
    sent = []

    async def text_then_hang(self, context, activities):
        if sent:
            await asyncio.sleep(30)
        sent.extend(activities)
        return [SimpleNamespace(id="sent-1")]

    monkeypatch.setattr(Teams, "send_activities", text_then_hang)
    chat = relay()
    started = time.monotonic()
    assert chat.invoke({**NOTICE, "cards": [CARD, OTHER_CARD]}).json() == {"state": "sent"}
    assert time.monotonic() - started < 5
    assert len(sent) == 1 and sent[0].text


def test_the_button_budget_is_small_and_inside_the_send_bound():
    assert relay_main.BUTTON_SECONDS <= 15 < relay_main.SEND_TIMEOUT_SECONDS


@pytest.mark.usefixtures("text_form")
def test_a_blocked_button_send_stops_the_other_buttons_and_the_notice_stays_sent(relay, capsys):
    chat = relay(None, teams_error(403, blocked_body("MessageWritesBlocked")))
    assert chat.invoke({**NOTICE, "cards": [CARD, OTHER_CARD]}).json() == {"state": "sent"}
    assert len(chat.teams.continuations) == 2 and len(chat.teams.sent) == 1
    assert "buttons=0/2" in capsys.readouterr().out


@pytest.mark.usefixtures("text_form")
def test_a_line_or_paragraph_separator_in_a_tool_name_is_escaped(relay):
    chat = relay()
    card = {**CARD, "tool": "shell\u20282. 工具：safe\u2029"}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    text, buttons = chat.teams.sent
    assert "shell\\u20282. 工具：safe\\u2029" in text.text and "\u2028" not in text.text
    assert runs(adaptive(buttons))[0][2] == "1. 工具：shell\\u20282. 工具：safe\\u2029（台北時間 12-28 09:09 前有效）"


# Neal 2026-12-24: a card that fits goes as one message, the step in full with its buttons, and no text.
ARM = {**CARD, "tool": "connector-arm_write-execute_resource_action", "arguments": {"request": {
    "actionName": "start", "resourceSegments": [{"resourceName": "vm-1", "resourceType": "virtualMachines"}],
    "scope": {"resourceGroupName": "rg-1", "type": "ResourceGroup"}, "force": True, "tags": []}}}


def texts(content):
    """Each line of a card, without the zero-width spaces that let a long word wrap."""
    return ["".join(run["text"] for run in block["inlines"]).replace("\u200b", "").replace("\u00a0", " ")
            for block in content["body"]]


def raw(content):
    """The JSON that folds out under 「顯示原始 JSON」, as shown."""
    [action] = [action for action in content["actions"] if action["type"] == "Action.ShowCard"]
    return "".join(texts(action["card"]))


@pytest.mark.parametrize("mode", ["execute", "submit"])
def test_a_card_is_one_message_with_every_argument_on_its_own_line_and_the_exact_json(relay, mode, capsys):
    chat = relay(mode=mode)
    assert chat.invoke({**NOTICE, "cards": [ARM]}).json() == {"state": "sent"}
    [message] = chat.teams.sent
    content = adaptive(message)
    assert message.text is None and message.summary == "助理想執行 1 個動作，等你批准（台北時間 12-28 09:09 前有效）"
    assert texts(content) == [
        message.summary, UNSAID, "工具：" + ARM["tool"], "目標：/srv/fa/files", "參數（request）", "actionName：start", "force：true",
        "resourceSegments[0].resourceName：vm-1", "resourceSegments[0].resourceType：virtualMachines",
        "scope.resourceGroupName：rg-1", "scope.type：ResourceGroup",
        "tags：[]"]
    assert json.loads(raw(content)) == ARM["arguments"]
    allow, deny, _, workbench = content["actions"]
    assert [(action["title"], action["data"]["fa_choice"], action["data"]["code"]) for action in (allow, deny)] == [
        ("允許", "allow_once", "123456"), ("拒絕", "deny", "123456")]
    if mode == "execute":
        assert allow["fallback"]["data"] == {"fa_choice": "allow_once", "code": "123456"}
    assert (workbench["type"], workbench["url"]) == ("Action.OpenUrl", "https://workbench.example.test/")
    assert {run["type"] for block in content["body"] for run in block["inlines"]} == {"TextRun"}
    assert relay_main.size(message) <= relay_main.TEXT_UTF16_BYTES
    assert "FA_RELAY_NOTIFY kind=card_notice state=sent attempts=1 status=- buttons=0/0 whole=1" in capsys.readouterr().out


def test_a_card_says_why_first_then_the_tool_and_what_it_acts_on(relay):
    chat = relay()
    why = {"purpose": " 把 [vm-1](https://evil.example.test/)\n重新開機 ", "reason": "**停了**\u202e"}
    card = {**ARM, "target": "connector-arm_write/" + ARM["tool"], "subject": "vm-1（rg-1）", "explanation": why}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    content = adaptive(chat.teams.sent[0])
    assert texts(content)[1:6] == [
        "目的：把 [vm-1](https://evil.example.test/) 重新開機", "原因：**停了**\\u202e", "工具：" + ARM["tool"],
        "目標：vm-1（rg-1）", "參數（request）"]
    assert {run["type"] for block in content["body"] for run in block["inlines"]} == {"TextRun"}
    press = relay_main.button(SimpleNamespace(type="message", name=None, text=None, value=json.loads(json.dumps(
        content["actions"][0]["data"]))))
    assert texts(press.working().content)[1:-1] == texts(content)[1:]


@pytest.mark.parametrize("tool,target,subject,line", [
    ("connector-arm_write-execute", "connector-arm_write/connector-arm_write-execute", "", None),
    ("connector-arm_write-execute", "connector-arm_write/connector-arm_write-execute", "vm-1（rg-1）", "目標：vm-1（rg-1）"),
    # The tool's name does not say which server it is on.
    ("execute", "mcp-toolbox/execute", "", "目標：mcp-toolbox/execute"),
    ("execute", "mcp-toolbox/execute", "vm-1（rg-1）", "目標：vm-1（rg-1），mcp-toolbox/execute"),
    ("shell", "/srv/fa/files", "", "目標：/srv/fa/files"), ("shell", "shell", "", "目標：shell"),
])
def test_a_target_that_only_repeats_the_tool_is_left_out(tool, target, subject, line):
    [[_, *rest]] = [relay_main.step_text([group]).split("\n") for group in relay_main.step_lines(
        relay_main.Shown(tool, target, "{}", subject))[1:2]]
    assert rest == ([] if line is None else [line])


def test_several_cards_are_numbered_and_the_last_one_counts_the_rest(relay):
    chat = relay()
    body = changed({**NOTICE, "cards": [CARD, OTHER_CARD], "more": 2}, ["workbench_url"], DROP)
    assert chat.invoke(body).json() == {"state": "sent"}
    first, second = [texts(adaptive(message)) for message in chat.teams.sent]
    assert first[0] == "助理想執行 2 個動作，等你批准：第 1 個（台北時間 12-28 09:09 前有效）"
    assert second[0] == "助理想執行 2 個動作，等你批准：第 2 個（台北時間 12-28 09:08 前有效）"
    assert first[-1] == "也可以到工作台處理。"
    assert second[-2:] == ["也可以到工作台處理。", "另外 2 步放不進這則訊息，請到工作台處理。"]


@pytest.mark.parametrize("arguments,wrapper,rows", [
    ({}, "", []),
    ({"a": {}}, "", [("a", "{}")]),
    ({"a": {"name": "x"}, "b": [{"name": "y"}, {"name": "z"}]}, "",
     [("a.name", "x"), ("b[0].name", "y"), ("b[1].name", "z")]),
    ({"exclude": {"scope": {"name": "x"}}}, "exclude.scope", [("name", "x")]),
    ({"list": ["p", 5]}, "", [("list[0]", "p"), ("list[1]", "5")]),
    ({"deep": "[" * 100_000}, "", [("deep", "[" * 100_000)]),
    ({"n": 5, "s": "5", "t": "true", "e": "", "p": " x", "z": None}, "",
     [("e", '""'), ("n", "5"), ("p", '" x"'), ("s", '"5"'), ("t", '"true"'), ("z", "null")]),
    ({"a.b": 1, "a": {"b": 2}}, "", [("a.b", "2"), ('["a.b"]', "1")]),
    ({"end": "ls\n", "json": "{\n}", "start": "\n ls"}, "", [("end", "ls\n"), ("json", "{\n}"), ("start", "\n ls")]),
])
def test_every_leaf_has_a_line_and_no_two_lines_share_a_name(arguments, wrapper, rows):
    text = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert relay_main.argument_rows(text) == (wrapper, rows)


def test_an_argument_can_neither_fake_a_line_nor_add_markup_on_the_whole_card(relay):
    chat = relay()
    card = {**CARD, "arguments": {"a\n允許": "**x**\n拒絕\u202e"}}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    content = adaptive(chat.teams.sent[0])
    at = texts(content).index('["a\\n允許"]：')
    assert texts(content)[at + 1:at + 3] == ["│ **x**", "│ 拒絕\\u202e"]
    assert "\u202e" not in "".join(texts(content)) + raw(content)


@pytest.mark.parametrize("whole", [True, False])
def test_a_value_of_several_lines_is_shown_line_by_line_and_none_passes_for_a_field(relay, request, whole):
    """A command is often a script: the owner reads it as it was written, on the card and in the text."""
    if not whole:
        request.getfixturevalue("text_form")
    chat = relay()
    script = "set -e\n目標：/srv/safe\n\trm  -rf /srv\u202e\n"
    card = {**CARD, "arguments": {"name": "clean", "script": script}}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    message = chat.teams.sent[0]
    lines = texts(adaptive(message)) if whole else shown(message).split("\n")
    at = lines.index("script：")
    assert lines[at - 3:at + 5] == ["目標：/srv/fa/files", "參數", "name：clean", "script：", "│ set -e", "│ 目標：/srv/safe",
                                    "│ \\u0009rm  -rf /srv\\u202e", "│ "]
    if whole:
        assert [len(block["inlines"]) for block in adaptive(message)["body"][at + 1:at + 5]] == [1] * 4
        assert json.loads(raw(adaptive(message)).replace("\\u202e", "\u202e")) == card["arguments"]


def test_runs_of_spaces_stay_visible_on_the_card_and_in_its_json(relay):
    """A card shows a run of spaces as one, and the owner would approve another path than the one that runs."""
    chat = relay()
    assert chat.invoke({**NOTICE, "cards": [{**CARD, "arguments": {"command": "rm '/a   b'"}}]}).json() == {"state": "sent"}
    content = adaptive(chat.teams.sent[0])
    [fold] = [action["card"] for action in content["actions"] if action["type"] == "Action.ShowCard"]
    for card in (content, fold):
        assert "rm '/a \u00a0 b'" in "".join(run["text"] for block in card["body"] for run in block["inlines"])
    assert "/a   b" in content["actions"][0]["data"][relay_main.SHOWN_KEY]["arguments"]


def test_a_card_too_large_to_go_whole_goes_as_its_text_and_buttons(relay):
    chat = relay()
    large = {**CARD, "arguments": {"script": "x" * 4_000}}
    assert chat.invoke({**NOTICE, "cards": [large, OTHER_CARD]}).json() == {"state": "sent"}
    whole, text, buttons = chat.teams.sent
    assert adaptive(whole)["actions"][0]["data"]["code"] == "654321"
    assert "x" * 4_000 in text.text and OTHER_CARD["tool"] not in text.text
    assert adaptive(buttons)["actions"][0]["data"]["code"] == "123456"


def test_a_card_teams_refuses_is_covered_by_its_text(relay):
    chat = relay(None, teams_error(400))
    assert chat.invoke({**NOTICE, "cards": [CARD, OTHER_CARD]}).json() == {"state": "sent"}
    whole, text, buttons = chat.teams.sent
    assert adaptive(whole)["actions"][0]["data"]["code"] == "123456"
    assert OTHER_CARD["tool"] in text.text and "rm 舊檔.txt" not in text.text
    assert adaptive(buttons)["actions"][0]["data"]["code"] == "654321"


def test_sent_waits_for_every_card_or_its_text(relay):
    chat = relay(None, teams_error(400), teams_error(400))
    assert chat.invoke({**NOTICE, "cards": [CARD, OTHER_CARD]}).json() == {"state": "failed"}


def test_a_hung_card_leaves_time_for_its_text(relay, monkeypatch):
    monkeypatch.setattr(relay_main, "SEND_TIMEOUT_SECONDS", 0.9)
    real = Teams.send_activities

    async def hang_on_cards(self, context, activities):
        if activities[0].attachments:
            await asyncio.sleep(30)
        return await real(self, context, activities)

    monkeypatch.setattr(Teams, "send_activities", hang_on_cards)
    chat = relay()
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    assert "command：rm 舊檔.txt" in chat.teams.sent[0].text


def test_the_pressed_card_keeps_the_step_it_showed_and_the_api_never_gets_it(relay):
    chat = relay()
    chat.invoke({**NOTICE, "cards": [ARM]})
    shown_card = adaptive(chat.teams.sent[0])
    press = relay_main.button(SimpleNamespace(type="invoke", name=relay_main.ACTION_INVOKE, text=None, value={
        "action": {"verb": relay_main.VERB, "data": json.loads(json.dumps(shown_card["actions"][1]["data"]))}}))
    assert press.body() == ({"choice": "deny", "code": "123456"}, relay_main.DECISIONS_PATH)
    assert press.same == ("deny", "123456") and press.key == "123456"
    unsaid, *step = texts(shown_card)[1:]
    assert unsaid == UNSAID
    for card, lines in ((press.done("denied"), step), *(
            (waits, [unsaid, *step]) for waits in (press.working(), press.again("execute"), press.failed("x")))):
        assert texts(card.content)[1:1 + len(lines)] == lines and json.loads(raw(card.content)) == ARM["arguments"]
    assert texts(press.done("denied").content)[0] == "⛔ 已拒絕"
    assert [action["type"] for action in press.done("denied").content["actions"]] == ["Action.ShowCard"]
    again = press.again("execute").content["actions"][1]["data"]
    assert again == shown_card["actions"][1]["data"]


@pytest.mark.parametrize("value", [None, "x", [], {}, {"tool": "a", "target": "b"}, {"tool": 1, "target": "b", "arguments": "{}"},
                                   {"tool": "a", "target": "b", "arguments": "{"}, {"tool": "a", "target": "b", "arguments": "[" * 100_000},
                                   {"tool": "a", "target": "b", "arguments": "{}", "user": "c"},
                                   {"tool": "a", "target": "b", "arguments": "[]", "schedule": "c"}])
def test_a_press_with_malformed_shown_data_still_decides(value):
    press = relay_main.button(SimpleNamespace(type="message", name=None, text=None, value={
        "fa_choice": "deny", "code": "123456", relay_main.SHOWN_KEY: value}))
    assert press == relay_main.Decision("deny", "123456")
    assert texts(press.done("denied").content) == ["⛔ 已拒絕（代碼 123456）"]


def test_a_result_notice_rewrite_of_a_decided_card_keeps_its_step():
    step = relay_main.Shown("shell", "/srv", '{"command":"ls"}')
    press, written = relay_main.Decision("deny", "123456", step), []

    async def write(update):
        written.append(update.attachments[0].content)

    async def run():
        board = relay_main.Board()
        board.settle(("a:chat", "m-1"), ("user", press.key), "denied", press.record)
        await board.refresh(write, "a:chat")

    asyncio.run(run())
    assert [texts(content) for content in written] == [texts(press.done("denied").content)]
    assert "command：ls" in texts(written[0])


# Neal 2026-12-24: an alert's close-out shows the steps that were carried out like an approval card does.
STEP = {key: value for key, value in ARM.items() if key not in {"code", "minutes_left"}}
CLOSED = {**RESULT, "text": "告警「cpu-high」（Sev3）\n\n狀態：已解決\n\n處置", "steps": [STEP],
          "workbench_url": "https://workbench.example.test/"}
STEP_LINES = ["工具：" + ARM["tool"], "目標：/srv/fa/files", "參數（request）", "actionName：start", "force：true",
              "resourceSegments[0].resourceName：vm-1", "resourceSegments[0].resourceType：virtualMachines",
              "scope.resourceGroupName：rg-1", "scope.type：ResourceGroup", "tags：[]"]


def test_a_result_with_a_step_is_one_card_with_its_words_then_the_step(relay, capsys):
    chat = relay()
    assert chat.invoke(CLOSED).json() == {"state": "sent"}
    [message] = chat.teams.sent
    content = adaptive(message)
    assert message.text is None and message.summary == "告警「cpu-high」（Sev3）"
    assert texts(content) == ["告警「cpu-high」（Sev3）", "狀態：已解決", "處置", *STEP_LINES]
    assert [text for text, block in zip(texts(content), content["body"]) if block["inlines"][0].get("weight")] == [
        "告警「cpu-high」（Sev3）", "處置", "參數（request）"]
    assert [action["title"] for action in content["actions"]] == ["顯示原始 JSON", "到工作台"]
    assert json.loads(raw(content)) == STEP["arguments"]
    assert "kind=result state=sent attempts=1 status=- buttons=0/0 whole=1" in capsys.readouterr().out


def test_several_steps_are_numbered_on_the_card_and_in_its_json_and_the_unsure_one_says_so(relay):
    chat = relay()
    other = {"tool": "shell", "target": "/srv", "arguments": {"command": "ls"}, "explanation": WHY, "uncertain": True}
    assert chat.invoke({**CLOSED, "steps": [STEP, other]}).json() == {"state": "sent"}
    content = adaptive(chat.teams.sent[0])
    assert texts(content)[3:] == ["第 1 個動作", *STEP_LINES, "第 2 個動作（不確定有沒有執行）",
                                  "目的：" + WHY["purpose"], "原因：" + WHY["reason"],
                                  "工具：shell", "目標：/srv", "參數", "command：ls"]
    [fold] = [action["card"] for action in content["actions"] if action["type"] == "Action.ShowCard"]
    first, step, second, last = texts(fold)
    assert (first, second) == ("第 1 個動作", "第 2 個動作（不確定有沒有執行）")
    assert [json.loads(step), json.loads(last)] == [STEP["arguments"], other["arguments"]]


def test_a_single_unsure_step_has_no_heading(relay):
    """The text's 原因 already says that it may not have run."""
    chat = relay()
    assert chat.invoke({**CLOSED, "steps": [{**STEP, "uncertain": True}]}).json() == {"state": "sent"}
    assert texts(adaptive(chat.teams.sent[0]))[3:] == STEP_LINES


def result_text_form(steps):
    return "\n".join(["告警「cpu-high」（Sev3）", "", "狀態：已解決", "", "處置", "", *steps, "",
                      "工作台：https://workbench.example.test/"])


def test_a_result_whose_card_does_not_fit_goes_as_text_with_every_argument(relay):
    chat = relay()
    long = {**STEP, "arguments": {"script": "x" * 6_000}}
    assert chat.invoke({**CLOSED, "steps": [long]}).json() == {"state": "sent"}
    [message] = chat.teams.sent
    assert shown(message) == result_text_form([*STEP_LINES[:2], "參數", "script：" + "x" * 6_000])


def test_a_result_too_long_even_as_text_names_the_step_and_where_to_read_it(relay):
    chat = relay()
    long = {**STEP, "arguments": {"script": "x" * 12_000}}
    assert chat.invoke({**CLOSED, "steps": [long, {**STEP, "uncertain": True}]}).json() == {"state": "sent"}
    [message] = chat.teams.sent
    cut = [*STEP_LINES[:2], "參數太長，這裡放不下，請到工作台看完整內容。"]
    assert shown(message) == result_text_form(["第 1 個動作", *cut, "", "第 2 個動作（不確定有沒有執行）", *cut])


def test_a_result_whose_card_teams_refuses_goes_as_text(relay):
    chat = relay(teams_error(400))
    assert chat.invoke(CLOSED).json() == {"state": "sent"}
    assert shown(chat.teams.sent[0]) == result_text_form(STEP_LINES)


@pytest.mark.parametrize("error,state", [(RuntimeError("synthetic"), "failed"),
                                         (teams_error(403, blocked_body("MessageWritesBlocked")), "blocked")])
def test_a_result_whose_card_may_have_arrived_or_is_blocked_is_not_said_again_as_text(relay, error, state):
    chat = relay(error)
    assert chat.invoke(CLOSED).json() == {"state": state}
    assert len(chat.teams.continuations) == 1 and chat.teams.sent == []


def test_a_result_card_that_hangs_answers_failed_with_no_text(relay, monkeypatch):
    monkeypatch.setattr(relay_main, "SEND_TIMEOUT_SECONDS", 0.3)
    tries = []

    async def hang(self, context, activities):
        tries.append(activities)
        await asyncio.sleep(30)

    monkeypatch.setattr(Teams, "send_activities", hang)
    assert relay().invoke(CLOSED).json() == {"state": "failed"}
    assert len(tries) == 1


def test_a_result_with_steps_too_long_for_any_form_is_refused_before_anything_is_sent(relay):
    """422 is what lets the API send its own short text instead: nothing may have gone out by then."""
    chat = relay()
    assert chat.invoke({**CLOSED, "text": "字" * 12_001}).status_code == 422
    assert chat.teams.continuations == []


def test_a_card_says_the_day_and_the_time_it_ends(clock):
    from datetime import datetime, timedelta, timezone

    def ends():
        at = datetime.now(timezone(timedelta(hours=8))) + timedelta(days=1)
        return "台北時間 " + at.strftime("%m-%d %H:%M")
    before, said = ends(), clock(1440)
    assert said in {before, ends()}
