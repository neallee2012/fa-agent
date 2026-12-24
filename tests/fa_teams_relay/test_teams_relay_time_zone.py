"""The relay passes the sender's time zone, as Teams gives it, in a header beside the unchanged body."""

import httpx
import pytest
from microsoft_agents.activity import Activity
from starlette.testclient import TestClient

from test_teams_relay import API, AUDIENCE, CHAT, OWNER, Clock, Connector, Credential, FakeApi, relay_main

CLIENT_INFO = {"type": "clientInfo", "locale": "zh-TW", "country": "TW", "platform": "Windows", "timezone": "Asia/Taipei"}


@pytest.mark.parametrize("fields,zone", [
    ({"localTimezone": "Asia/Taipei"}, "Asia/Taipei"),
    ({"entities": [CLIENT_INFO]}, "Asia/Taipei"),  # the only place in Microsoft's documented received message
    ({"localTimezone": "Europe/Paris", "entities": [CLIENT_INFO]}, "Europe/Paris"),
    ({"entities": [{"type": "clientInfo", "locale": "zh-TW"}]}, None),  # some mobile clients
    ({"entities": [{"type": "other", "timezone": "Asia/Taipei"}]}, None),
    ({"localTimezone": "bad\r\nX-Other: 1", "entities": [CLIENT_INFO]}, "Asia/Taipei"),
    ({}, None),
])
def test_the_zone_is_read_from_the_activity(fields, zone):
    assert relay_main.time_zone(Activity.model_validate({"type": "message", **fields})) == zone


@pytest.mark.parametrize("entities,headers", [([CLIENT_INFO], ["Asia/Taipei"]), ([], [])])
def test_the_api_gets_it_in_a_header_and_the_same_body(monkeypatch, entities, headers):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    fake, clock, seen = FakeApi((200, {"state": "done", "text": "好"})), Clock(), []

    def answer(request):
        seen.append(request.headers.get_list("x-fa-time-zone"))
        return fake(request)

    api = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(answer))
    host = relay_main.build_app(api, clock=clock, sleep=clock.sleep)
    connector = Connector(clock)
    host.adapter.send_activities, host.adapter.update_activity = connector, connector.update
    with TestClient(host) as client:
        response = client.post("/activity/messages", headers={"x-agent-user-id": OWNER}, json={
            "type": "message", "id": "act-1", "text": "每小時檢查", "channelId": "msteams", "entities": entities,
            "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"}, "recipient": {"id": "28:relay"},
            "conversation": {"id": CHAT, "conversationType": "personal"}})
        assert response.status_code == 202, response.text
    assert seen[0] == headers  # the message's own request; acknowledgements carry none
    assert fake.posts[0][1] == {"activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER, "text": "每小時檢查"}
