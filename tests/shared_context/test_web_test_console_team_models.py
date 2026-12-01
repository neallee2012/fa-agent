"""Console proxy for the 模型 tab, wired to the real /team-models/v1 routes (offline, fake Foundry lister)."""

from types import SimpleNamespace

import httpx
import pytest

from web_test_console.adapter import ConsoleError
from web_test_console.team_models import MESSAGES, TEAM_MODEL_ERRORS, TeamModels
from test_m3_auth import jwk_client, signing_key  # noqa: F401
from test_team_models import FACTS, NEW, api  # noqa: F401


def console_for(api, identity="owner", mutate=None):
    token = api.headers(identity)["Authorization"].removeprefix("Bearer ")
    scopes = {"owner": {"Behavior.Read", "Behavior.Approve"}, "read_only": {"Behavior.Read"},
              "other_human": {"Behavior.Read", "Behavior.Approve"}}[identity]
    sent = []

    def forward(request):
        sent.append(request)
        response = api.client.request(request.method, request.url.path, headers=dict(request.headers),
                                      content=request.content)
        headers, content = dict(response.headers), response.content
        if mutate is not None:
            headers, content = mutate(headers, content)
        return httpx.Response(response.status_code, headers=headers, content=content)

    console = SimpleNamespace(
        config=SimpleNamespace(backend_origin="http://models-api.test"),
        backend=httpx.Client(transport=httpx.MockTransport(forward)),
        vault=SimpleNamespace(get=lambda: token, allows=lambda scope: scope in scopes),
        active=lambda: None)
    return TeamModels(console), sent


def refused(call, *args):
    with pytest.raises(ConsoleError) as error:
        call(*args)
    return error.value.code, error.value.status


def rows(view):
    return {item["deployment"]: item for item in view["deployments"]}


def test_the_view_is_read_through_and_says_whether_this_login_may_change_it(api):
    owner, sent = console_for(api)
    view = owner.deployments()
    assert [request.url.path for request in sent] == ["/team-models/v1/deployments"]
    assert view["schema_version"] == "fa-team-models-v1" and view["can_manage"] is True
    assert rows(view)[NEW]["status"] == "needs_facts" and "Decision-1" not in rows(view)
    reader, _ = console_for(api, "read_only")
    assert reader.deployments()["can_manage"] is False


@pytest.mark.parametrize("mutate", [
    lambda headers, content: (headers, content.replace(b'"fa-team-models-v1"', b'"fa-team-models-v9"')),
    lambda headers, content: (headers, content.replace(b'"needs_facts"', b'"maybe"')),
    lambda headers, content: ({**headers, "cache-control": "max-age=60"}, content),
])
def test_a_malformed_view_is_refused(api, mutate):
    owner, _ = console_for(api, mutate=mutate)
    assert refused(owner.deployments) == ("TEAM_MODEL_RESPONSE_INVALID", 502)


def test_the_first_enable_sends_no_if_match_and_later_ones_send_the_row_etag(api):
    owner, sent = console_for(api)
    enabled = owner.decide(NEW, {"decision_id": "d1", "action": "enable", "facts": FACTS})
    assert "if-match" not in sent[-1].headers
    saved = {key: value for key, value in enabled["row"]["facts"]["facts"].items() if value is not None}
    assert enabled["row"]["enabled"] is True and saved == FACTS
    assert enabled["decision_id"] == "d1" and enabled["original_request_resent"] is False and enabled["etag"]
    assert rows(owner.deployments())[NEW]["etag"] == enabled["etag"]
    disabled = owner.decide(NEW, {"decision_id": "d2", "action": "disable", "etag": enabled["etag"]})
    assert sent[-1].headers["if-match"] == enabled["etag"]
    assert disabled["row"]["enabled"] is False and disabled["etag"] != enabled["etag"]
    resent = owner.decide(NEW, {"decision_id": "d2", "action": "disable", "etag": enabled["etag"]})
    assert resent["etag"] == disabled["etag"], "the same decision ID resent returns the current row, not a 412"


@pytest.mark.parametrize("mutate", [
    lambda headers, content: ({key: value for key, value in headers.items() if key != "etag"}, content),
    lambda headers, content: (headers, content.replace(b'"d1"', b'"d9"')),
    lambda headers, content: (headers, content.replace(NEW.encode(), b"other-deployment-1")),
])
def test_a_decision_reply_without_its_etag_decision_or_deployment_is_refused(api, mutate):
    owner, sent = console_for(api, mutate=mutate)
    assert refused(owner.decide, NEW, {"decision_id": "d1", "action": "enable", "facts": FACTS}) == (
        "TEAM_MODEL_RESPONSE_INVALID", 502)
    assert len(sent) == 1


@pytest.mark.parametrize("name,body", [
    ("bad name", {"decision_id": "d1", "action": "disable"}),
    ("-leading", {"decision_id": "d1", "action": "disable"}),
    (NEW, {"action": "disable"}),
    (NEW, {"decision_id": "d1", "action": "delete"}),
    (NEW, {"decision_id": "d1", "action": "enable", "facts": {**FACTS, "input_microusd_per_million": 0}}),
    (NEW, {"decision_id": "d1", "action": "enable", "facts": {**FACTS, "model_name": "spoofed"}}),
    (NEW, {"decision_id": "d1", "action": "disable", "etag": ""}),
    (NEW, {"decision_id": "d1", "action": "disable", "etag": "a\nb"}),
    (NEW, {"decision_id": "d1", "action": "disable", "etag": 5}),
    (NEW, ["not", "an", "object"]),
])
def test_a_bad_name_or_body_is_refused_before_anything_is_sent(api, name, body):
    owner, sent = console_for(api)
    assert refused(owner.decide, name, body) == ("TEAM_MODEL_INPUT_INVALID", 400)
    assert sent == []


def test_api_refusals_keep_their_code_and_have_a_message(api):
    owner, _ = console_for(api)
    assert refused(owner.decide, "never-enabled", {"decision_id": "d1", "action": "disable"}) == (
        "TEAM_MODEL_DECISION_INVALID", 422)
    enabled = owner.decide(NEW, {"decision_id": "d1", "action": "enable", "facts": FACTS})
    assert refused(owner.decide, NEW, {"decision_id": "d2", "action": "disable"}) == ("ETAG_REQUIRED", 428)
    assert refused(owner.decide, NEW, {"decision_id": "d2", "action": "disable", "etag": 'W/"stale"'}) == (
        "ETAG_CONFLICT", 412)
    assert refused(owner.decide, NEW, {"decision_id": "d1", "action": "disable", "etag": enabled["etag"]}) == (
        "TEAM_MODEL_DECISION_CONFLICT", 409)
    assert refused(owner.decide, "gpt-5.4-mini", {"decision_id": "d3", "action": "disable"}) == (
        "TEAM_MODEL_DEFAULT_REQUIRED", 422)
    assert refused(owner.decide, "kimi-new", {"decision_id": "d4", "action": "enable", "facts": FACTS}) == (
        "TEAM_MODEL_NOT_DEPLOYED", 422)
    api.foundry.fail = True
    assert refused(owner.decide, "other", {"decision_id": "d5", "action": "enable", "facts": FACTS}) == (
        "TEAM_MODELS_LIST_FAILED", 502)
    for code in TEAM_MODEL_ERRORS - {"ETAG_CONFLICT", "ETAG_REQUIRED", "ALREADY_EXISTS", "TEAM_MODELS_UNAVAILABLE"}:
        assert MESSAGES[code], code


def test_only_the_team_owner_reads_and_only_an_approving_login_writes(api):
    stranger, _ = console_for(api, "other_human")
    assert refused(stranger.deployments) == ("TEAM_MODELS_OWNER_ONLY", 403)
    reader, sent = console_for(api, "read_only")
    assert refused(reader.decide, NEW, {"decision_id": "d1", "action": "enable", "facts": FACTS}) == (
        "TEAM_MODELS_OWNER_ONLY", 403)
    assert sent == [], "a login without Behavior.Approve sends no write"


def test_an_api_without_the_routes_is_not_configured(api):
    owner, _ = console_for(SimpleNamespace(
        headers=api.headers, client=SimpleNamespace(request=lambda *args, **kwargs: httpx.Response(
            404, headers={"content-type": "application/json"}, content=b'{"detail":"Not Found"}'))))
    assert refused(owner.deployments) == ("TEAM_MODELS_NOT_CONFIGURED", 409)
