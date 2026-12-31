"""The owner makes FA's Slack app from the workbench: one pasted token, one 「允許」, one confirmation; no Azure. Slack is a
fake; the rows are real ones."""

import json
import logging

import httpx
import pytest
from cryptography.fernet import Fernet

from instruction_flow_helpers import instruction_models
from slack_helpers import APP, BOT, CLIENT_SECRET, CONFIG_TOKEN, SECRET, USER, slack_case, slack_environ
from shared_context.behavior_auth import BehaviorPrincipal
from shared_context.errors import Problem
from shared_context.slack_api import checked_app
from shared_context.slack_notice import NoticeRelays
from shared_context.slack_setup import KEY_ENV, Vault, vault
from shared_context.team_data_relay import RECORD_KINDS, TeamDataRelay
from test_conversation_transfer_startup import synthetic_standing_v1
from test_m3_auth import jwk_client, signing_key, token
from test_native_responses_api import responses_api
from test_native_teams_relay import relay, submits
from test_native_turn_api import native_api

CREATE = {"action": "create", "token": CONFIG_TOKEN}


@pytest.fixture
def slack(relay, signing_key):
    return slack_case(relay, signing_key, made=False)


def set_up(slack):
    made = slack.owner(CREATE)
    assert made.status_code == 200, made.text
    shown = slack.complete(slack.sign_in(made.json()["url"]))
    assert shown.status_code == 200, shown.text
    return made.json(), shown.json()


def test_one_token_one_allow_and_one_confirmation_connect_slack(slack):
    before = slack.owner().json()
    assert (before["app_id"], before["linked"]) == (None, None)
    assert slack.message("嗨").status_code == 404  # nothing can be signed yet
    made, shown = set_up(slack)
    assert (made["new_app_id"], made["app_id"], made["token_revoked"]) == (APP, None, True)
    wanted = json.loads(slack.fake.of("apps.manifest.create")[0]["manifest"])
    api = wanted["oauth_config"]["redirect_urls"][0].removesuffix("/slack/v1/oauth")
    assert api.startswith("https://") and wanted["settings"]["event_subscriptions"]["request_url"] == api + "/slack/v1/events"
    # Whoever pressed 「允許」 is only proposed: nobody is linked before the owner says it is their account.
    assert (shown["app_id"], shown["new_app_id"], shown["linked"], shown["offer"]["person"]["user"]) == (APP, None, None, USER)
    slack.message("今天的待辦？")
    slack.tick()
    assert not submits(slack.env)
    assert slack.owner({"action": "confirm", "user": USER}).json()["linked"]["user"] == USER
    slack.message("今天的待辦？")
    slack.tick()
    assert len(submits(slack.env)) == 1


def test_no_secret_is_logged_answered_or_stored_in_the_clear(slack, caplog):
    caplog.set_level(logging.DEBUG)
    slack.fake.fail = [("apps.manifest.create", httpx.Response(200, json={"ok": False, "error": "invalid_auth"}))]
    texts = [slack.owner(CREATE).text, slack.owner({**CREATE, "token": CONFIG_TOKEN + "\n" * 2000}).text]
    texts += [json.dumps(view) for view in set_up(slack)]
    texts += [caplog.text, json.dumps([row.payload for row in slack.relay.records.data.values()])]
    for text in texts:
        assert not [secret for secret in (CONFIG_TOKEN, CLIENT_SECRET, SECRET, BOT) if secret in text]


def test_the_token_is_revoked_whatever_came_of_it_and_a_refusal_is_told_apart(slack):
    for response, status in ((httpx.Response(200, json={"ok": False, "error": "token_expired"}), 422),
                             (httpx.Response(200, json={"ok": True, "app_id": APP}), 503),
                             (httpx.ReadTimeout("x"), 503)):
        slack.fake.fail = [("apps.manifest.create", response)]
        assert slack.owner(CREATE).status_code == status
    assert len(slack.fake.of("auth.revoke")) == 3 and slack.owner().json()["new_app_id"] is None
    slack.fake.fail = [("auth.revoke", httpx.Response(200, json={"ok": False, "error": "not_allowed_token_type"}))]
    assert slack.owner(CREATE).json()["token_revoked"] is False


def test_a_token_of_another_kind_never_reaches_slack(slack):
    """Trying it would end with it revoked, and whatever uses it cut off."""
    for other in ("xoxb-of-another-app", "xoxp-of-another-app", "xoxe-1-refresh-token"):
        assert slack.owner({**CREATE, "token": other}).status_code == 422
    assert not slack.fake.calls


def test_only_the_signed_in_owner_sets_up_or_replaces_the_app(slack):
    url = slack.owner(CREATE).json()["url"]
    back = slack.sign_in(url)
    slack.fake.calls.clear()
    for changed in ({"oid": "99999999-9999-4999-8999-999999999999"}, {"scp": "Behavior.Read"}):
        for body in (CREATE, {"action": "install"}):
            assert slack.owner(body, **changed).status_code == 403
        assert slack.complete(back, **changed).status_code == 403
    assert not slack.fake.calls
    # A sign-in at Slack someone else started, or the owner's own earlier one, installs nothing.
    assert slack.owner({"action": "complete", "state": "x" * 43, "code": "1.2.3"}).status_code == 409
    slack.owner({"action": "install"})
    assert slack.complete(back).status_code == 409 and slack.owner().json()["app_id"] is None


def test_another_app_than_the_one_made_is_not_taken(slack):
    back = slack.sign_in(slack.owner(CREATE).json()["url"])
    slack.fake.fail = [("oauth.v2.access", httpx.Response(200, json={
        "ok": True, "app_id": "A0OTHER", "access_token": BOT, "team": {"id": "T0OTHER"}, "authed_user": {"id": USER}}))]
    assert slack.complete(back).status_code == 409
    assert slack.owner().json()["app_id"] is None
    # The app is still there to be installed, for instance after an administrator allowed it.
    again = slack.owner({"action": "install"}).json()["url"]
    assert slack.complete(slack.sign_in(again)).json()["app_id"] == APP


def test_the_app_there_is_goes_on_until_the_new_one_is_installed(slack):
    set_up(slack)
    slack.owner({"action": "confirm", "user": USER})
    url = slack.owner(CREATE).json()["url"]
    assert slack.owner().json()["linked"]["user"] == USER
    slack.owner({"action": "cancel"})
    assert slack.owner().json()["new_app_id"] is None and slack.owner().json()["linked"]["user"] == USER
    assert slack.complete(slack.sign_in(url)).status_code == 409


def test_a_link_made_with_another_app_is_not_used(slack):
    set_up(slack)
    slack.owner({"action": "confirm", "user": USER})
    links = slack.entry.links
    newer = links.vault.seal(links.app()._replace(app_id="A0NEWER"))
    links.row.change(lambda link: link.model_copy(update={"app": newer}))
    assert slack.entry.owner() is None and slack.owner().json()["linked"] is None
    assert slack.entry.links.load().owner is not None


def test_what_slack_answers_is_an_app_or_refused_without_quoting_it():
    app = {"app_id": APP, "client_id": "12345.67890", "client_secret": CLIENT_SECRET, "signing_secret": SECRET, "bot_token": ""}
    assert checked_app(app).app_id == APP
    for changed in ({"signing_secret": "short"}, {"bot_token": "xoxp-" + BOT}, {"client_id": 1}, {"other": "x"}):
        with pytest.raises(ValueError) as error:
            checked_app({**app, **changed})
        assert "xox" not in str(error.value) and CLIENT_SECRET not in str(error.value)


def test_after_the_key_changed_the_owner_sets_it_up_again_in_the_workbench(slack):
    set_up(slack)
    slack.owner({"action": "confirm", "user": USER})
    slack.entry.links.vault = Vault(Fernet.generate_key())
    assert slack.entry.owner() is None  # notices go where they went before Slack
    broken = slack.owner().json()
    assert broken["broken"] is True
    assert slack.message("嗨").status_code == 404
    set_up(slack)
    assert slack.owner({"action": "confirm", "user": USER}).json()["broken"] is False


def test_no_assistant_reads_the_row_the_app_is_kept_in(slack, signing_key):
    """Through the route that gives an assistant a stored row by name, and the owner's own."""
    set_up(slack)
    [(partition, key)] = [name for name in slack.relay.records.data if name[1].startswith("sl-")]
    # No route but the link's builds this partition's name, and nothing else is kept in it.
    assert [name for name in slack.relay.records.data if name[0] == partition] == [(partition, key)]
    assert partition != slack.entry.links.chats
    data = TeamDataRelay(slack.relay.records, None, slack.entry.identity.tenant_id)
    agent = BehaviorPrincipal(
        slack.entry.identity.tenant_id, "agent-oid", slack.entry.identity.team_id, "agent", slack.agent, frozenset())
    # The route does read this Team's rows for it, and the app's row is not among them.
    data.write_record(agent, "memory", "own", {"a": 1})
    assert data.read_record(agent, "memory", "own")["data"] == {"a": 1}
    for kind in (*RECORD_KINDS, "sl", "slack"):
        for name in (key, key.removeprefix("sl-"), partition + "/" + key):
            with pytest.raises(Problem) as refused:
                data.read_record(agent, kind, name)
            assert refused.value.status in {404, 422}, refused.value
    case = slack.env.case
    headers = {"Authorization": "Bearer " + token(signing_key, {
        "oid": case.c.control.policy.template.agent_oid, "idtyp": "app", "roles": ["Behavior.Agent"]}, remove=("scp",))}
    link = f"/slack/v1/{slack.agent}/link"
    for refused in (case.client.get(link, headers=headers), case.client.post(link, json=CREATE, headers=headers)):
        assert refused.status_code == 403


def test_an_app_removed_from_slack_is_shown_as_broken(slack):
    set_up(slack)
    gone = ("auth.test", httpx.Response(200, json={"ok": False, "error": "account_inactive"}))
    slack.fake.fail = [gone]
    assert slack.owner().json()["broken"] is True
    slack.fake.fail = [gone]
    assert slack.owner({"action": "offer"}).status_code == 409
    slack.fake.fail = [("auth.test", httpx.Response(503))]
    assert slack.owner().json()["broken"] is False


def test_slacks_address_check_is_answered_before_its_secret_is_known(slack):
    raw = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    assert slack.env.case.client.post("/slack/v1/events", content=raw).json() == {"challenge": "abc"}


def test_notices_have_nowhere_to_go_in_slack_before_there_is_an_app(slack):
    relays = NoticeRelays(slack.entry.composition, slack.relay.records, slack_environ(), {})
    assert relays.get(slack.agent) is None
    set_up(slack)
    slack.owner({"action": "confirm", "user": USER})
    assert relays.get(slack.agent) is not None and relays.links.bot_token() == BOT


def test_a_malformed_key_stops_startup_and_none_turns_slack_off():
    with pytest.raises(ValueError, match=KEY_ENV):
        vault({KEY_ENV: "short"})
    assert vault({}) is None and isinstance(vault(slack_environ()), Vault)
