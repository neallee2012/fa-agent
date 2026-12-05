"""The relay's ``/invocations`` (ADR-0020 PR3) on its real ASGI app and the SDK's real proactive send; only the Bot
Connector is fake: it records what would reach Teams or raises the connector's error. No Azure, Teams or model."""

import asyncio
import importlib.util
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
        return [SimpleNamespace(id="sent-%d" % len(self.sent))]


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

        return SimpleNamespace(invoke=invoke, teams=teams, sleeps=sleeps)

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def test_without_the_flag_invocations_answer_501_as_before(relay):
    chat = relay(caller=None)
    assert chat.invoke(NOTICE).status_code == 501
    assert chat.teams.continuations == []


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
    assert message.type == "message" and message.text_format == "plain" and not message.entities
    assert not message.attachments and not buttons.text


@pytest.mark.parametrize("user", [OTHER, None, CALLER.upper()])
def test_any_other_caller_is_refused_and_nothing_is_sent(relay, user):
    chat = relay()
    assert chat.invoke(NOTICE, user=user).status_code == 403
    assert chat.teams.continuations == []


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
    changed(RESULT, ["workbench_url"], "https://workbench.example.test/"),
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


def test_the_card_notice_is_the_relays_fixed_template(relay):
    chat = relay()
    other = {"code": "654321", "tool": "mcp_github_create_issue", "target": "github:fa/ops",
             "arguments": {"title": "週報", "labels": ["ops"]}, "minutes_left": 8}
    assert chat.invoke({**NOTICE, "cards": [CARD, other], "more": 2}).json() == {"state": "sent"}
    assert chat.teams.sent[0].text == (
        "助理有 4 步在等你批准。\n\n"
        "1. 工具：shell\n目標：/srv/fa/files\n參數：{\"command\": \"rm 舊檔.txt\"}\n"
        "約剩 9 分鐘。回「允許 123456」執行這一步一次；回「拒絕 123456」不執行。\n\n"
        "2. 工具：mcp_github_create_issue\n目標：github:fa/ops\n參數：{\"title\": \"週報\", \"labels\": [\"ops\"]}\n"
        "約剩 8 分鐘。回「允許 654321」執行這一步一次；回「拒絕 654321」不執行。\n\n"
        "另外 2 步放不進這則訊息，請到工作台處理。\n\n"
        "也可以到工作台處理：https://workbench.example.test/")


def test_a_notice_with_no_card_that_fits_and_no_workbench_link_sends_no_code(relay):
    chat = relay()
    body = changed({**NOTICE, "cards": [], "more": 1}, ["workbench_url"], DROP)
    assert chat.invoke(body).json() == {"state": "sent"}
    assert chat.teams.sent[0].text == (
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


@pytest.mark.parametrize("code", sorted(relay_main.BLOCKED_CODES))
@pytest.mark.parametrize("shape", [blocked_body, lambda code: json.dumps({"error": {"code": code}})])
def test_a_blocked_or_removed_app_answers_blocked_and_is_not_retried(relay, code, shape):
    chat = relay(teams_error(403, shape(code)))
    assert chat.invoke(NOTICE).json() == {"state": "blocked"}
    assert len(chat.teams.continuations) == 1 and chat.sleeps == []


@pytest.mark.parametrize("body", [blocked_body("SomethingElse"), "", "<html>forbidden</html>"])
def test_any_other_403_is_a_failure_and_is_not_retried(relay, body):
    chat = relay(teams_error(403, body))
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert len(chat.teams.continuations) == 1 and chat.sleeps == []


@pytest.mark.parametrize("status", sorted(relay_main.RETRY_STATUSES))
def test_a_busy_teams_is_tried_again_after_a_short_backoff(relay, status):
    chat = relay(teams_error(status), teams_error(status))
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    assert len(chat.teams.continuations) == 4 and [message.text for message in chat.teams.sent][1:] == [None]
    assert 0.25 <= chat.sleeps[0] <= 0.5 and 0.5 <= chat.sleeps[1] <= 1.0


def test_retries_stop_after_three_and_a_few_seconds(relay):
    chat = relay(*[teams_error(429)] * 10)
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert len(chat.teams.continuations) == 4 and chat.teams.sent == []
    assert len(chat.sleeps) == 3 and sum(chat.sleeps) <= 3.5
    assert all(low <= delay <= 2 * low for low, delay in zip((0.25, 0.5, 1.0), chat.sleeps))


@pytest.mark.parametrize("error", [teams_error(500), teams_error(404), teams_error(401), RuntimeError("synthetic")])
def test_any_other_error_is_a_failure_with_no_retry(relay, error):
    chat = relay(error)
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert len(chat.teams.continuations) == 1 and chat.sleeps == []


def test_a_failed_send_never_posts_the_sdks_error_text_into_the_chat(relay):
    chat = relay(teams_error(500, "synthetic-connector-body"))
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert chat.teams.sent == []


@pytest.mark.parametrize("body", [json.dumps({"error": {"code": {"nested": 1}, "subCode": ["x"]}}), "[1]", "null"])
def test_an_odd_403_body_is_a_failure_not_a_crash(relay, body):
    chat = relay(teams_error(403, body))
    response = chat.invoke(NOTICE)
    assert response.status_code == 200 and response.json() == {"state": "failed"}


def test_a_target_or_argument_cannot_fake_a_line_or_reorder_the_notice(relay):
    chat = relay()
    card = {**CARD, "tool": "shell‮", "target": "/srv\n參數：{\"command\": \"ls\"}",
            "arguments": {"command": "rm‮ -rf\n/"}}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    lines = chat.teams.sent[0].text.split("\n")
    assert "1. 工具：shell\\u202e" in lines
    assert "目標：/srv\\u000a參數：{\"command\": \"ls\"}" in lines
    assert "參數：{\"command\": \"rm\\u202e -rf\\n/\"}" in lines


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


@pytest.mark.parametrize("mode,kind", [("execute", "Action.Execute"), ("submit", "Action.Submit")])
def test_each_card_gets_its_own_button_message_after_the_full_text(relay, mode, kind):
    chat = relay(mode=mode)
    assert chat.invoke({**NOTICE, "cards": [CARD, OTHER_CARD], "more": 1}).json() == {"state": "sent"}
    text, *buttons = chat.teams.sent
    assert "回「允許 123456」執行這一步一次；回「拒絕 123456」不執行。" in text.text
    assert "回「允許 654321」執行這一步一次；回「拒絕 654321」不執行。" in text.text
    assert not text.attachments and len(buttons) == 2
    for message, index, card in zip(buttons, (1, 2), (CARD, OTHER_CARD)):
        content = adaptive(message)
        assert [action["type"] for action in content["actions"]] == [kind] * 2
        # Universal Actions need 1.5; an older client presses the Action.Submit fallback with the same title and data.
        assert content["version"] == ("1.5" if mode == "execute" else "1.4")
        assert [action.get("fallback") for action in content["actions"]] == ([
            {"type": "Action.Submit", "title": action["title"], "data": action["data"]} for action in content["actions"]]
            if mode == "execute" else [None, None])
        assert [action.get("verb") for action in content["actions"]] == ["fa_decide" if mode == "execute" else None] * 2
        assert [(action["title"], action["data"]) for action in content["actions"]] == [
            ("允許", {"fa_choice": "allow_once", "code": card["code"]}), ("拒絕", {"fa_choice": "deny", "code": card["code"]})]
        assert [text for *_, text in runs(content)] == [
            f"{index}. 工具：{card['tool']}（約剩 {card['minutes_left']} 分鐘）",
            f"也可以回覆「允許 {card['code']}」或「拒絕 {card['code']}」。"]
        assert card["target"] not in json.dumps(content, ensure_ascii=False)


def test_a_notice_with_no_card_that_fits_sends_no_buttons(relay):
    chat = relay()
    assert chat.invoke({**NOTICE, "cards": [], "more": 2}).json() == {"state": "sent"}
    assert len(chat.teams.sent) == 1


def test_a_tool_name_can_neither_add_markdown_nor_fake_a_line_on_the_card(relay):
    chat = relay()
    card = {**CARD, "tool": "[看這裡](https://evil.example.test/)**急**\n2. 工具：safe‮"}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    content = adaptive(chat.teams.sent[1])
    assert {(block, run) for block, run, _ in runs(content)} == {("RichTextBlock", "TextRun")}
    assert runs(content)[0][2] == "1. 工具：[看這裡](https://evil.example.test/)**急**\\u000a2. 工具：safe\\u202e（約剩 9 分鐘）"


def test_an_oversized_button_card_is_dropped_and_the_text_still_goes(relay, monkeypatch, capsys):
    monkeypatch.setattr(relay_main, "TEXT_UTF16_BYTES", 3000)
    chat = relay()
    long = {**CARD, "code": "111111", "tool": "工" * 256}
    assert chat.invoke({**NOTICE, "cards": [long, OTHER_CARD]}).json() == {"state": "sent"}
    text, *buttons = chat.teams.sent
    assert "回「允許 111111」" in text.text and "回「允許 654321」" in text.text
    assert [adaptive(message)["actions"][0]["data"]["code"] for message in buttons] == ["654321"]
    out = capsys.readouterr().out
    assert "FA_RELAY_NOTIFY_BUTTONS_DROPPED reason=too_long count=1" in out and "buttons=1/1" in out


def test_a_button_message_teams_refuses_leaves_the_notice_sent(relay, capsys):
    chat = relay(None, teams_error(500))
    assert chat.invoke(NOTICE).json() == {"state": "sent"}
    assert len(chat.teams.sent) == 1 and chat.teams.sent[0].text
    assert "FA_RELAY_NOTIFY kind=card_notice state=sent attempts=1 status=- buttons=0/1" in capsys.readouterr().out


def test_no_buttons_are_sent_when_the_text_was_not(relay):
    chat = relay(teams_error(500))
    assert chat.invoke(NOTICE).json() == {"state": "failed"}
    assert chat.teams.sent == [] and len(chat.teams.continuations) == 1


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


def test_a_blocked_button_send_stops_the_other_buttons_and_the_notice_stays_sent(relay, capsys):
    chat = relay(None, teams_error(403, blocked_body("MessageWritesBlocked")))
    assert chat.invoke({**NOTICE, "cards": [CARD, OTHER_CARD]}).json() == {"state": "sent"}
    assert len(chat.teams.continuations) == 2 and len(chat.teams.sent) == 1
    assert "buttons=0/2" in capsys.readouterr().out


def test_a_line_or_paragraph_separator_in_a_tool_name_is_escaped(relay):
    chat = relay()
    card = {**CARD, "tool": "shell\u20282. 工具：safe\u2029"}
    assert chat.invoke({**NOTICE, "cards": [card]}).json() == {"state": "sent"}
    text, buttons = chat.teams.sent
    assert "shell\\u20282. 工具：safe\\u2029" in text.text and "\u2028" not in text.text
    assert runs(adaptive(buttons))[0][2] == "1. 工具：shell\\u20282. 工具：safe\\u2029（約剩 9 分鐘）"
