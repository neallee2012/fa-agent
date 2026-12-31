"""A fake Slack on both ends: requests signed as Slack signs them, and its Web API recorded."""

import base64
import hashlib
import hmac
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt

from shared_context.native_card_notice import WORKBENCH_URL_ENV
from shared_context.native_teams_reach import NotifyRelay, RelayReference, TeamsReach, reach_key
from shared_context.slack_api import ASIDE, SlackApp
from shared_context.slack_entry import install_slack_routes, section_text
from shared_context.slack_setup import KEY_ENV, SCOPES
from test_m3_auth import token

SECRET, BOT = "synthetic-signing-secret-1", "xoxb-synthetic-bot-token"
CLIENT, CLIENT_SECRET, WORKBENCH = "12345.67890", "synthetic-client-secret-1", "https://workbench.offline.invalid"
APP, TEAM, USER, DM, CHANNEL, BOT_USER = "A0SLACKAPP", "T0WORK", "U0OWNER", "D0OWNER", "C0ROOM", "U0BOT"
# What the owner pastes to have the app made.
CONFIG_TOKEN = "xoxe.xoxp-synthetic-config-token"
KEY = base64.urlsafe_b64encode(b"synthetic-slack-key-0123456789ab").decode()


def untitled(text):
    """``text`` without the assistant's name every message starts with."""
    return re.sub(rf"\A【[^】]*】(?:{ASIDE})?\n*", "", text)


class FakeSlack:
    def __init__(self):
        self.calls, self.fail, self.messages = [], [], {}
        # What the next sign-in's ``id_token`` holds, by the ``code`` it hands out.
        self.sign_ins = {}

    def __call__(self, request):
        method = request.url.path.removeprefix("/api/")
        assert request.url.host == "slack.com" and request.headers.get("authorization") == (
            None if method in {"openid.connect.token", "oauth.v2.access"} else
            "Bearer " + (CONFIG_TOKEN if method in {"apps.manifest.create", "auth.revoke"} else BOT))
        fields = {name: value[0] for name, value in parse_qs(request.content.decode(), keep_blank_values=True).items()}
        self.calls.append((method, fields))
        for index, (name, response) in enumerate(self.fail):
            if name == method:
                del self.fail[index]
                if isinstance(response, BaseException):
                    raise response
                return response
        if method == "users.info":
            return httpx.Response(200, json={"ok": True, "user": {
                "name": "neal", "tz": "Asia/Taipei", "profile": {"display_name": "Neal"}}})
        if method == "auth.test":
            return httpx.Response(200, json={"ok": True, "team_id": TEAM})
        if method == "conversations.open":
            return httpx.Response(200, json={"ok": True, "channel": {"id": "D0" + fields["users"].removeprefix("U0")}})
        if method == "auth.revoke":
            return httpx.Response(200, json={"ok": True, "revoked": True})
        if method == "apps.manifest.create":
            return httpx.Response(200, json={"ok": True, "app_id": APP, "credentials": {
                "client_id": CLIENT, "client_secret": CLIENT_SECRET, "signing_secret": SECRET, "verification_token": "x"}})
        if method == "oauth.v2.access":
            sign_in = self.sign_ins.pop(fields["code"], None)
            if sign_in is None or (fields["client_secret"], fields["redirect_uri"]) != (CLIENT_SECRET, sign_in["redirect"]):
                return httpx.Response(200, json={"ok": False, "error": "invalid_code"})
            return httpx.Response(200, json={"ok": True, "app_id": APP, "access_token": BOT, "token_type": "bot",
                                             "team": {"id": TEAM}, "authed_user": {"id": sign_in["user"]}})
        if method == "openid.connect.token":
            sign_in = self.sign_ins.pop(fields["code"], None)  # a code works once, and only as it was asked for
            if sign_in is None or (fields["client_secret"], fields["redirect_uri"]) != (CLIENT_SECRET, sign_in["redirect"]):
                return httpx.Response(200, json={"ok": False, "error": "invalid_code"})
            return httpx.Response(200, json={"ok": True, "id_token": jwt.encode(sign_in["claims"], "x" * 32)})
        if method == "conversations.replies":  # the root is the owner's own message unless the app posted it
            posted = [{"bot_id": "B0FA", "metadata": json.loads(one.get("metadata", "{}"))}
                      for ts, one in self.messages.items() if fields["ts"] in (ts, one.get("thread_ts"))]
            return httpx.Response(200, json={"ok": True, "messages": [
                *([] if fields["ts"] in self.messages else [{"user": USER}]), *posted]})
        ts = fields.get("ts") or f"1800000000.{len(self.messages) + 1:06d}"
        if method == "chat.postMessage":
            self.messages[ts] = fields
        return httpx.Response(200, json={"ok": True, "ts": ts})

    def of(self, method):
        return [fields for name, fields in self.calls if name == method]

    def said(self):
        """What every message the app posted says, in order."""
        return [untitled(fields.get("markdown_text") or fields["text"]) for fields in self.of("chat.postMessage")]

    def seen_in(self, channel):
        """Every text the app put into ``channel`` for everyone there, in order."""
        return [untitled(fields.get("markdown_text") or fields.get("text")) for method, fields in self.calls
                if fields.get("channel") == channel and method in {"chat.postMessage", "chat.update"}]

    def buttons(self):
        """``(message ts, card text, action_id, value)`` of every button posted."""
        return [(ts, section_text(blocks), item["action_id"], item["value"])
                for ts, fields in self.messages.items() if fields in self.of("chat.postMessage")
                for blocks in [json.loads(fields.get("blocks", "[]"))]
                for block in blocks if block["type"] == "actions" for item in block["elements"]]


def teams_chat(slack, agent_id=None, teams=None, *, relay=True):
    """The owner writes to this assistant in Teams, so its notices can go there. ``teams``: the map that has its relay,
    ``slack.entry``'s without one; ``relay``: give it one."""
    agent_id, links = agent_id or slack.agent, slack.entry.links
    teams = slack.entry.teams if teams is None else teams
    if relay:
        teams[agent_id] = NotifyRelay("00000000-0000-4000-8000-000000000001", "https://relay.invalid/teams")
    TeamsReach(links.row.records, links.chats, agent_id, reach_key(
        teams[agent_id].relay_oid, agent_id, slack.entry.identity.human_oid)).remember(RelayReference.model_validate({
            "serviceUrl": "https://smba.trafficmanager.net/teams/", "bot": {"id": "28:bot"},
            "conversation": {"id": "19:owner", "tenantId": "tenant", "conversationType": "personal"}}), 1)


def slack_environ():
    return {WORKBENCH_URL_ENV: WORKBENCH, KEY_ENV: KEY}


def slack_case(relay, signing_key, environ=None, *, made=True):
    """The Slack routes next to ``relay_case``'s Teams ones, on the same app and rows. The loop runs by ``tick``. ``made``:
    the owner already made and installed the Slack app."""
    env, fake = relay.env, FakeSlack()
    agent, client = env.case.remote.target.agent_id, env.case.client
    environ = {**slack_environ(), **(environ or {})}
    install_slack_routes(client.app, env.case.composition, environ=environ, records=relay.records,
                         clock=lambda: relay.now[0], transport=httpx.MockTransport(fake), sleep=lambda _: None)
    entry = client.app.state.slack_entry
    if made:
        app = SlackApp(APP, CLIENT, CLIENT_SECRET, SECRET, BOT)
        entry.links.row.change(lambda link: link.model_copy(update={"app": entry.links.vault.seal(app)}))
    base, stamps = "/slack/v1", iter(range(1, 10_000))

    def signed(path, raw, *, secret=SECRET, at=None, content_type="application/json", retry=None):
        at = str(relay.now[0] if at is None else at)
        signature = "v0=" + hmac.new(secret.encode(), f"v0:{at}:".encode() + raw, hashlib.sha256).hexdigest()
        return client.post(base + path, content=raw, headers={
            "content-type": content_type, "x-slack-request-timestamp": at, "x-slack-signature": signature,
            **({"x-slack-retry-num": str(retry)} if retry else {})})

    def message(text, *, user=USER, channel=DM, team=TEAM, ts=None, retry=None, **extra):
        ts = ts or f"1799999999.{next(stamps):06d}"
        event = {"type": "message", "channel_type": "im", "user": user, "channel": channel, "text": text, "ts": ts,
                 **extra}
        return signed("/events", json.dumps({
            "type": "event_callback", "team_id": team, "api_app_id": APP, "event": event,
            "authorizations": [{"team_id": team, "user_id": BOT_USER, "is_bot": True}]}).encode(), retry=retry)

    def mention(text, **extra):
        """@助理 in a channel, as https://docs.slack.dev/reference/events/app_mention shows it."""
        return message(f"<@{BOT_USER}> {text}", type="app_mention", channel_type=None,
                       **{"channel": CHANNEL, "ts": "1700000000.000100", **extra})

    def press(button, *, user=USER, channel=DM, at=None, thread=None):
        ts, _, action, value = button
        blocks = json.loads(fake.messages[ts]["blocks"]) if ts in fake.messages else [{"type": "actions", "block_id": agent}]
        payload = {"type": "block_actions", "api_app_id": APP, "team": {"id": TEAM}, "user": {"id": user},
                   "channel": {"id": channel}, "message": {"ts": ts, "thread_ts": thread, "blocks": blocks},
                   "actions": [{"action_id": action, "value": value, "block_id": blocks[-1]["block_id"],
                                "action_ts": at or f"1.{next(stamps)}"}]}
        return signed("/interactions", urlencode({"payload": json.dumps(payload)}).encode(),
                      content_type="application/x-www-form-urlencoded")

    claims = {**jwt.decode(env.case.headers["Authorization"].split()[1], options={"verify_signature": False}),
              "scp": "Behavior.Read Behavior.Approve"}

    def owner(body=None, agent=agent, **changed):
        path = f"{base}/{agent}/link"
        headers = {"Authorization": "Bearer " + token(signing_key, {**claims, **changed})}
        return client.get(path, headers=headers) if body is None else client.post(path, json=body, headers=headers)

    def sign_in(url, user=USER, **claims):
        """What the browser holds after ``user`` allowed the sign-in or the install at ``url``: the workbench's address."""
        asked = {name: value for name, [value] in parse_qs(urlsplit(url).query).items()}
        code = f"1.2.{next(stamps)}"
        fake.sign_ins[code] = {"redirect": asked["redirect_uri"], "user": user}
        if url.startswith("https://slack.com/oauth/v2/authorize?"):
            assert asked["scope"] == ",".join(SCOPES)
        else:
            assert url.startswith("https://slack.com/openid/connect/authorize?") and asked["scope"] == "openid"
            fake.sign_ins[code]["claims"] = {
                "iss": "https://slack.com", "aud": asked["client_id"], "nonce": asked["nonce"], "exp": relay.now[0] + 300,
                "https://slack.com/team_id": asked["team"], "https://slack.com/user_id": user, **claims}
        back = client.get(asked["redirect_uri"], params={"code": code, "state": asked["state"]}, follow_redirects=False)
        assert back.status_code == 302 and back.headers["location"].startswith(entry.workbench + "#slack")
        return back.headers["location"]

    def complete(location, **changed):
        state, code = location.split("#slack=")[1].split(".", 1)
        return owner({"action": "complete", "state": state, "code": code}, **changed)

    def link(user=USER):
        offered = owner({"action": "offer"})
        assert offered.status_code == 200, offered.text
        shown = complete(sign_in(offered.json()["url"], user))
        assert shown.status_code == 200 and shown.json()["offer"]["person"]["user"] == user, shown.text
        done = owner({"action": "confirm", "user": user})
        assert done.status_code == 200, done.text
        fake.calls.clear()
        fake.messages.clear()
        return done.json()

    def tick(seconds=2):
        relay.now[0] += seconds
        entry.tick()

    return SimpleNamespace(relay=relay, env=env, fake=fake, entry=entry, agent=agent, signed=signed, message=message, mention=mention,
                           press=press, owner=owner, sign_in=sign_in, complete=complete, link=link, tick=tick)
