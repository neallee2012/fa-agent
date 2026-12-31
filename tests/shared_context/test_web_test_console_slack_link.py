"""The Slack tab's bridge routes against the real link API (offline, signed tokens; Slack is a fake)."""

from types import SimpleNamespace

import httpx
import pytest

from conftest import InMemoryRepository
from instruction_flow_helpers import instruction_models
from slack_helpers import APP, CONFIG_TOKEN, USER, slack_case, teams_chat
from test_conversation_transfer_startup import synthetic_standing_v1  # fixture
from test_m3_auth import jwk_client, signing_key  # fixture
from test_native_turn_api import native_api  # fixture
from test_web_test_console_native import first, native_console, post, send  # fixture

PATH = "/api/slack-link"


@pytest.fixture
def console(native_console, signing_key):
    case = native_console
    case.api.headers.update(case.c.h.headers(signing_key, "Behavior.Read Behavior.Approve"))
    assert post(case, "/api/authenticate").status_code == 200
    assert send(case, first(case)).status_code == 200
    return case


@pytest.fixture
def linked(console, signing_key):
    env = SimpleNamespace(case=console.api)
    console.slack = slack_case(SimpleNamespace(env=env, records=InMemoryRepository(), now=[1_800_000_000]), signing_key)
    return console


def refused(response):
    return response.status_code, response.json()["error"]["code"]


def test_the_owner_links_chooses_where_notices_go_and_unlinks(linked):
    case = linked
    view = case.ui.client.get(PATH).json()
    assert (view["linked"], view["offer"], view["can_manage"]) == (None, None, True)
    url = post(case, PATH, {"action": "offer"}).json()["url"]
    assert "url" not in case.ui.client.get(PATH).json()
    state, code = case.slack.sign_in(url).split("#slack=")[1].split(".", 1)
    person = post(case, PATH, {"action": "complete", "state": state, "code": code}).json()["offer"]["person"]
    assert person["user"] == USER and person["name"]
    done = post(case, PATH, {"action": "confirm", "user": USER}).json()
    assert done["linked"]["user"] == USER and done["offer"] is None
    assert (done["linked"]["notices"], done["teams_reached"]) == (True, False)
    teams_chat(case.slack)
    moved = post(case, PATH, {"action": "notices", "on": False}).json()
    assert (moved["linked"]["notices"], moved["teams_reached"]) == (False, True)
    assert post(case, PATH, {"action": "notices", "on": True}).json()["linked"]["notices"] is True
    assert post(case, PATH, {"action": "unlink"}).json()["linked"] is None


def test_the_pasted_token_reaches_slack_whole_and_no_answer_repeats_it(console, signing_key):
    case, env = console, SimpleNamespace(case=console.api)
    slack = slack_case(SimpleNamespace(env=env, records=InMemoryRepository(), now=[1_800_000_000]), signing_key, made=False)
    made = post(case, PATH, {"action": "create", "token": CONFIG_TOKEN})
    assert made.json()["new_app_id"] == APP and CONFIG_TOKEN not in made.text  # the fake Slack takes no other token
    state, code = slack.sign_in(made.json()["url"]).split("#slack=")[1].split(".", 1)
    assert post(case, PATH, {"action": "complete", "state": state, "code": code}).json()["app_id"] == APP
    slack.fake.fail = [("apps.manifest.create", httpx.Response(200, json={"ok": False, "error": "invalid_auth"}))]
    again = post(case, PATH, {"action": "create", "token": CONFIG_TOKEN})
    assert refused(again) == (409, "SLACK_TOKEN_REFUSED") and CONFIG_TOKEN not in again.text


def test_an_expired_or_other_account_is_refused_by_its_own_code(linked):
    assert refused(post(linked, PATH, {"action": "confirm", "user": USER})) == (409, "SLACK_LINK_CHANGED")


def test_a_login_without_approve_reads_but_changes_nothing(linked, signing_key):
    linked.api.headers.update(linked.c.h.headers(signing_key, "Behavior.Read"))
    assert post(linked, "/api/authenticate").status_code == 200
    assert linked.ui.client.get(PATH).json()["can_manage"] is False
    sent = len(linked.calls)
    assert refused(post(linked, PATH, {"action": "offer"})) == (403, "SLACK_LINK_OWNER_ONLY")
    assert len(linked.calls) == sent


def test_bad_input_is_not_sent_and_an_agent_without_a_slack_app_says_so(console):
    sent = len(console.calls)
    assert refused(post(console, PATH, {"action": "steal"})) == (400, "SLACK_LINK_INPUT_INVALID")
    assert len(console.calls) == sent
    assert refused(console.ui.client.get(PATH)) == (409, "SLACK_UNAVAILABLE")
