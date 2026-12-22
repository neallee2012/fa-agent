"""The 告警 tab's bridge routes against the real alert API (offline, signed tokens, fake Hosted transport)."""

import json

import httpx
import pytest

from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key  # fixture
from test_native_alert_ingress import ALERT_AUDIENCE, AZNS_OID, SCOPE, alert, webhook_token
from test_native_turn_api import native_api  # fixture
from test_web_test_console_native import first, native_console, post, send  # fixture

PATH = "/api/alert-bindings"
CONTENT = "只查詢：列出可能原因和建議步驟。"


@pytest.fixture
def alert_console(request, monkeypatch, signing_key):
    for name, value in {"FA_NATIVE_ROUTINES_ENABLED": "1", "FA_NATIVE_ROUTINE_CLOCK": "api", "FA_ALERT_INGRESS": "1",
                        "FA_ALERT_AUDIENCE": ALERT_AUDIENCE, "FA_ALERT_AZNS_OID": AZNS_OID}.items():
        monkeypatch.setenv(name, value)
    case = request.getfixturevalue("native_console")
    case.api.headers.update(case.c.h.headers(signing_key, "Behavior.Read Behavior.Approve"))
    assert post(case, "/api/authenticate").status_code == 200
    draft = first(case)
    assert send(case, draft).status_code == 200
    case.api.remote.completed(draft["request_id"])
    progress = case.ui.client.get("/api/instructions/progress?thread_id=" + draft["thread_id"])
    case.conversation_id = progress.json()["composer"]["conversation_id"]
    return case


def command(case, number, **changes):
    return {"request_id": f"{number:032x}", "conversation_id": case.conversation_id, "content": CONTENT,
            "scopes": [SCOPE], "enabled": True, **changes}


def refused(response):
    return response.status_code, response.json()["error"]["code"]


def listed(case):
    response = case.ui.client.get(PATH)
    assert response.status_code == 200, response.text
    return response.json()


def writes(case):
    return [json.loads(body) for method, path, body in case.calls if method == "POST" and path.endswith("/bindings")]


def test_the_owner_creates_changes_and_disables_a_binding_and_sees_its_open_alert(alert_console, signing_key):
    case = alert_console
    assert listed(case) == {"schema_version": "fa-console-alert-bindings-v1", "can_manage": True, "bindings": [],
                            "agent_id": case.api.foundry.target.agent_id}
    created = post(case, PATH, command(case, 1))
    assert created.status_code == 200, created.text
    view = created.json()
    binding_id = view["binding"]["binding_id"]
    assert view["webhook_url"] == case.config.backend_origin + "/alerts/v1/bindings/" + binding_id
    assert view["binding"]["scopes"] == [SCOPE.lower()] and view["binding"]["enabled"] is True
    assert listed(case)["bindings"] == [view]
    fired = case.api.client.post(view["webhook_path"], json=alert(), headers={
        "Authorization": "Bearer " + webhook_token(signing_key)})
    assert fired.status_code == 202, fired.text
    assert listed(case)["bindings"][0]["in_flight"] == fired.json()["request_id"]
    off = post(case, PATH, command(case, 2, binding_id=binding_id, expected_version_id=f"{1:032x}", enabled=False))
    assert off.status_code == 200, off.text
    [current] = listed(case)["bindings"]
    assert (current["binding"]["request_id"], current["binding"]["enabled"], current["webhook_url"]) == (
        f"{2:032x}", False, view["webhook_url"])


def test_a_lost_reply_is_found_in_the_list_and_the_same_body_resent_saves_nothing_more(alert_console):
    case = alert_console
    keep = case.mutate[0]

    def lose_the_reply(request, response):
        if request.method == "POST" and request.url.path.endswith("/bindings"):
            raise OSError("connection reset")
        return response

    case.mutate[0] = lose_the_reply
    assert refused(post(case, PATH, command(case, 1))) == (503, "BACKEND_OFFLINE")
    [saved] = listed(case)["bindings"]
    assert saved["binding"]["request_id"] == f"{1:032x}"
    case.mutate[0] = keep
    assert post(case, PATH, command(case, 1)).json() == saved
    assert listed(case)["bindings"] == [saved]


def test_a_change_against_an_older_version_is_refused_by_its_own_code(alert_console):
    case = alert_console
    binding_id = post(case, PATH, command(case, 1)).json()["binding"]["binding_id"]
    change = {"binding_id": binding_id, "expected_version_id": f"{1:032x}"}
    assert post(case, PATH, command(case, 2, **change)).status_code == 200
    assert refused(post(case, PATH, command(case, 3, **change))) == (409, "ALERT_BINDING_CHANGED")
    assert refused(post(case, PATH, command(case, 2, content="別的內容", **change))) == (409, "ALERT_BINDING_CONFLICT")
    assert [item["binding"]["request_id"] for item in listed(case)["bindings"]] == [f"{2:032x}"]


def test_an_api_from_before_the_list_route_says_the_ingress_is_unavailable(alert_console):
    case = alert_console
    case.mutate[0] = lambda request, response: httpx.Response(
        405, json={"error": {"code": "METHOD_NOT_ALLOWED"}}, headers={"cache-control": "no-store"})
    assert refused(case.ui.client.get(PATH))[1] == "ALERT_BINDINGS_UNAVAILABLE"


def test_a_missing_conversation_is_a_definite_refusal(alert_console):
    """The fake Hosted cannot lack a conversation, so the API's folded 404 for it is written here."""
    case = alert_console
    case.mutate[0] = lambda request, response: response if request.method == "GET" else httpx.Response(
        404, json={"error": {"code": "BEHAVIOR_NOT_FOUND"}}, headers={"cache-control": "no-store"})
    assert refused(post(case, PATH, command(case, 1))) == (409, "ALERT_BINDING_CONVERSATION_MISSING")
    # Disabling reads no conversation, so its 404 is the ingress.
    assert refused(post(case, PATH, command(case, 2, enabled=False))) == (409, "ALERT_BINDINGS_UNAVAILABLE")


@pytest.mark.parametrize("changes", [
    {"scopes": ["/providers/x"]}, {"scopes": []}, {"senders": [AZNS_OID]}, {"content": "  "}, {"content": "字" * 3000},
    {"request_id": "short"}, {"extra": 1}, {"enabled": "yes"}])
def test_bad_input_is_refused_before_anything_is_sent(alert_console, changes):
    case = alert_console
    assert refused(post(case, PATH, command(case, 1, **changes))) == (400, "ALERT_BINDING_INPUT_INVALID")
    assert writes(case) == []


def test_a_login_without_approve_reads_but_sends_no_change(alert_console, signing_key):
    case = alert_console
    assert post(case, PATH, command(case, 1)).status_code == 200
    case.api.headers.update(case.c.h.headers(signing_key, "Behavior.Read"))
    assert post(case, "/api/authenticate").status_code == 200
    sent = len(writes(case))
    view = listed(case)
    assert view["can_manage"] is False and len(view["bindings"]) == 1
    assert refused(post(case, PATH, command(case, 2))) == (403, "ALERT_BINDING_OWNER_ONLY")
    assert len(writes(case)) == sent


def test_an_environment_without_the_alert_ingress_says_so(request, monkeypatch):
    monkeypatch.setenv("FA_NATIVE_ROUTINES_ENABLED", "1")
    monkeypatch.setenv("FA_NATIVE_ROUTINE_CLOCK", "api")
    monkeypatch.delenv("FA_ALERT_INGRESS", raising=False)
    case = request.getfixturevalue("native_console")
    assert send(case, first(case)).status_code == 200
    assert refused(case.ui.client.get(PATH)) == (409, "ALERT_BINDINGS_UNAVAILABLE")


def test_an_environment_without_routines_has_no_bindings(native_console):
    assert refused(native_console.ui.client.get(PATH)) == (409, "ALERT_BINDINGS_UNAVAILABLE")
