"""Who may speak to an Agent from Slack: Slack's signature, the owner's confirmed link, and what each refuses."""

import json

import pytest

from instruction_flow_helpers import instruction_models
from slack_helpers import SECRET, USER, WORKBENCH, slack_case, slack_environ
from shared_context.native_card_notice import WORKBENCH_URL_ENV
from shared_context.slack_entry import TEXT, install_slack_routes
from test_conversation_transfer_startup import synthetic_standing_v1
from test_m3_auth import jwk_client, signing_key
from test_native_responses_api import responses_api
from test_native_teams_relay import relay, submits
from test_native_turn_api import native_api


@pytest.fixture
def slack(relay, signing_key):
    return slack_case(relay, signing_key)


def inbox(slack):
    return [row.payload["items"] for (_, key), row in slack.relay.records.data.items() if key.startswith("si-")]


def test_only_what_slack_signed_just_now_is_read(slack):
    raw = json.dumps({"type": "event_callback", "event": {}}).encode()
    assert slack.signed("/events", raw).status_code == 200
    for refused in (slack.signed("/events", raw, secret=SECRET + "x"),
                    slack.signed("/events", raw, at=slack.relay.now[0] - 301),
                    slack.signed("/events", raw, at=slack.relay.now[0] + 301),
                    slack.env.case.client.post("/slack/v1/events", content=raw)):
        assert refused.status_code == 401


def test_a_changed_or_oversized_body_is_refused(slack, monkeypatch):
    slack.link()
    client, sent = slack.env.case.client, {}
    post = client.post
    monkeypatch.setattr(client, "post", lambda url, **options: sent.update(url=url, **options) or post(url, **options))
    assert slack.message("今天的待辦？", ts="1.5").status_code == 200
    tampered = sent["content"].replace(USER.encode(), b"U0OTHER")
    assert post(sent["url"], content=tampered, headers=sent["headers"]).status_code == 401
    assert post(sent["url"], content=b"x" * (512 * 1024 + 1), headers=sent["headers"]).status_code == 413


def test_nobody_is_answered_by_the_assistant_before_the_owner_confirms(slack):
    assert slack.message("今天的待辦？").status_code == 200
    [told] = slack.fake.of("chat.postMessage")
    [go] = json.loads(told["blocks"])[1]["elements"]
    assert TEXT["stranger"] in told["text"] and go["url"] == WORKBENCH + "#slack"  # the link holds nothing of theirs
    url = slack.owner({"action": "offer"}).json()["url"]
    assert "url" not in slack.owner().json()
    state = url.split("state=")[1].split("&")[0]
    assert state not in json.dumps([row.payload for row in slack.relay.records.data.values()])
    waiting = slack.complete(slack.sign_in(url)).json()
    assert waiting["linked"] is None and waiting["offer"]["person"] == {"user": USER, "name": "@neal（Neal）"}
    slack.message("今天的待辦？")  # signed in at Slack, not confirmed yet
    slack.tick()
    assert not inbox(slack) and not submits(slack.env)
    linked = slack.owner({"action": "confirm", "user": USER}).json()
    assert linked["linked"]["user"] == USER and linked["offer"] is None and slack.fake.said()[-1] == TEXT["linked"]
    slack.message("今天的待辦？")
    slack.tick()
    assert len(submits(slack.env)) == 1


def refused(slack, response):
    return response.status_code == 409 and slack.owner().json()["linked"] is None


def test_a_sign_in_the_owner_did_not_start_brings_no_account_in(slack):
    """Someone gets the owner to open the end of their own sign-in."""
    slack.owner({"action": "offer"})
    theirs = WORKBENCH + "#slack=" + "A" * 43 + ".1.2.3"
    assert refused(slack, slack.complete(theirs)) and not slack.fake.of("openid.connect.token")
    assert refused(slack, slack.owner({"action": "confirm", "user": USER}))


def test_a_sign_in_the_owner_started_ends_only_in_the_owners_workbench(slack):
    """Someone passes the owner's own link on: another person's browser cannot finish it, nor can another account's
    ``code`` be put under it."""
    url = slack.owner({"action": "offer"}).json()["url"]
    location = slack.sign_in(url, "U0OTHER")
    assert slack.complete(location, oid="0e0e0e0e-0000-4000-8000-000000000009").status_code == 403
    other = slack.owner({"action": "offer"}).json()["url"]  # the owner starts again
    assert refused(slack, slack.complete(location))
    own, foreign = slack.sign_in(other), location.split(".", 3)[3]
    assert refused(slack, slack.complete(own.split(".1.2.")[0] + ".1.2." + foreign))  # Slack's answer has the old nonce
    assert refused(slack, slack.complete(own))  # one use, also when it failed


@pytest.mark.parametrize("claims", [
    {"nonce": "x"}, {"aud": "1.1"}, {"iss": "https://evil.invalid"}, {"https://slack.com/team_id": "T0OTHER"}, {"exp": 1}])
def test_slacks_answer_must_be_for_this_sign_in_and_workspace(slack, claims):
    assert refused(slack, slack.complete(slack.sign_in(slack.owner({"action": "offer"}).json()["url"], **claims)))


def test_a_sign_in_lasts_ten_minutes_and_the_owner_confirms_the_account_shown(slack):
    location = slack.sign_in(slack.owner({"action": "offer"}).json()["url"], "U0OTHER")
    assert slack.complete(location).json()["offer"]["person"]["user"] == "U0OTHER"
    assert refused(slack, slack.owner({"action": "confirm", "user": USER}))
    late = slack.sign_in(slack.owner({"action": "offer"}).json()["url"])
    slack.relay.now[0] += 600
    assert refused(slack, slack.complete(late))


@pytest.mark.parametrize("query", [{}, {"error": "access_denied", "state": "A" * 43}, {"code": "1", "state": "short"},
                                   {"code": "1#x", "state": "A" * 43}])
def test_what_slack_brings_back_goes_nowhere_but_the_workbench(slack, query):
    back = slack.env.case.client.get("/slack/v1/oauth", params=query, follow_redirects=False)
    assert (back.status_code, back.headers["location"]) == (302, WORKBENCH + "#slack")
    assert (back.headers["cache-control"], back.headers["referrer-policy"]) == ("no-store", "no-referrer")


def test_only_the_teams_owner_may_link(slack):
    for changed in ({"scp": "Behavior.Read"}, {"oid": "0e0e0e0e-0000-4000-8000-000000000009"}):
        assert slack.owner({"action": "offer"}, **changed).status_code == 403
    assert slack.env.case.client.get(f"/slack/v1/{slack.agent}/link").status_code == 401
    assert slack.owner({"action": "offer"}, agent="another-agent").status_code == 404
    link = slack.entry.links.load()
    assert (link.offer, link.owner) == (None, None)


def test_someone_else_in_the_workspace_is_never_the_owner(slack):
    slack.link()
    for who in ({"user": "U0OTHER"}, {"channel": "D0OTHER"}, {"team": "T0OTHER"}):
        slack.message("刪掉全部資源", **who)
        assert "只回應主人" in slack.fake.said()[-1]
    slack.press(("1.1", "card", "fa_allow_once", "123456"), user="U0OTHER")
    slack.tick()
    assert not any(inbox(slack)) and not submits(slack.env)


def test_unlinking_stops_what_was_sent_but_not_started(slack):
    slack.link()
    slack.message("今天的待辦？")
    assert slack.owner({"action": "unlink"}).json()["linked"] is None
    slack.tick()
    assert not submits(slack.env) and inbox(slack) == [[]]


def test_the_apps_own_messages_edits_and_other_events_are_no_turns(slack):
    slack.link()
    for extra in ({"bot_id": "B1"}, {"subtype": "bot_message"}, {"subtype": "message_changed"},
                  {"subtype": "message_deleted"}, {"channel_type": "channel"}, {"type": "app_mention", "bot_id": "B1"}):
        assert slack.message("嗨", **extra).status_code == 200
    assert not any(inbox(slack)) and not slack.fake.calls


def test_the_workbench_address_is_needed_to_link(slack):
    environ = {name: value for name, value in slack_environ().items() if name != WORKBENCH_URL_ENV}
    with pytest.raises(ValueError, match=WORKBENCH_URL_ENV):
        install_slack_routes(slack.env.case.client.app, slack.entry.composition, environ=environ, records=slack.entry.records)
