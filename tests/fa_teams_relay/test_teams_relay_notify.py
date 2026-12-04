"""The relay's ``/invocations`` (ADR-0020 PR3) on its real ASGI app and the SDK's real proactive send; only the Bot
Connector is fake: it records what would reach Teams or raises the connector's error. No Azure, Teams or model."""

import asyncio
import importlib.util
import json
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
    and the app ID it claims; as ``send_activities`` it records each activity, or raises the next queued error."""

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
        if self.errors:
            raise self.errors.pop(0)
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

    def start(*errors, caller=CALLER):
        teams, sleeps = Teams(*errors), []

        async def sleep(seconds):
            sleeps.append(seconds)

        host = relay_main.build_app(None, caller=caller, sleep=sleep)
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
    [continuation] = chat.teams.continuations
    assert chat.teams.app_ids == [CLIENT_ID]
    assert str(continuation.channel_id) == "msteams"
    assert continuation.service_url == REFERENCE["serviceUrl"]
    assert continuation.recipient.id == "28:relay"
    assert (continuation.conversation.id, continuation.conversation.tenant_id,
            continuation.conversation.conversation_type) == ("a:teams-chat", TENANT, "personal")
    [message] = chat.teams.sent
    assert message.type == "message" and message.text_format == "plain" and not message.entities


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
    assert len(chat.teams.continuations) == 3 and len(chat.teams.sent) == 1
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
    assert len(chat.teams.sent) == 1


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
