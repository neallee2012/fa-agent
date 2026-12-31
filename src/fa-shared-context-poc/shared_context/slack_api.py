"""The two ends of FA's Slack app: whether a request came from Slack, and calls to Slack's Web API; API-only.

All assistants speak through one app (``SlackApp``), which the owner makes from the workbench (``slack_setup``). Its values
never reach a log line, an error, a VM or a page.
"""

import hashlib
import hmac
import html
import json
import re
import ssl
import time
from typing import NamedTuple

import httpx
import jwt

from .errors import Problem

SLACK_API = "https://slack.com/api/"
# https://docs.slack.dev/authentication/verifying-requests-from-slack
SIGNATURE_SECONDS = 300
TIMEOUT = httpx.Timeout(connect=5, write=10, read=15, pool=5)
# For a call before Slack's own request is answered, which it gives up on after three seconds.
HURRY = httpx.Timeout(1)
RATE_SECONDS = 30
# https://docs.slack.dev/messaging/message-metadata: read by any app in the same channel, so it holds no secret.
SPOKE = "fa_assistant"
ASIDE = "（要接著問或回答它，請在這則底下回覆）"
# Slack's own answer that the same call can succeed later.
RETRY_ERRORS = frozenset({"ratelimited", "rate_limited", "internal_error", "fatal_error", "service_unavailable",
                          "request_timeout", "team_added_to_org"})
# https://docs.slack.dev/reference/methods/chat.postMessage: markdown_text takes 12,000 characters, text is best under
# 4,000.
MARKDOWN_CHARS, PLAIN_CHARS = 11_000, 3_500


class SlackApp(NamedTuple):
    app_id: str
    client_id: str
    client_secret: str
    signing_secret: str
    bot_token: str


def checked_app(app) -> SlackApp:
    """``ValueError`` when ``app`` is not one, without quoting it. No bot token: made, not installed yet."""
    shape = {"app_id": r"A[A-Z0-9]{2,63}", "client_id": r"[0-9.]{3,64}", "client_secret": r"[!-~]{16,256}",
             "signing_secret": r"[!-~]{16,256}", "bot_token": r"(?:xoxb-[!-~]{8,512})?"}
    if (not isinstance(app, dict) or set(app) != set(shape)
            or not all(isinstance(app[name], str) and re.fullmatch(pattern, app[name])
                       for name, pattern in shape.items())):
        raise ValueError("a Slack app has " + ", ".join(shape))
    return SlackApp(**app)


def verify(app: SlackApp, headers, raw: bytes, now: float) -> None:
    """Slack signed exactly these bytes less than five minutes ago, or 401."""
    stamps, signatures = headers.getlist("x-slack-request-timestamp"), headers.getlist("x-slack-signature")
    if len(stamps) == len(signatures) == 1 and re.fullmatch(r"[0-9]{1,12}", stamps[0]) and (
            abs(now - int(stamps[0])) <= SIGNATURE_SECONDS):
        signed = b"v0:" + stamps[0].encode("ascii") + b":" + raw
        expected = "v0=" + hmac.new(app.signing_secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected.encode("ascii"), signatures[0].encode("utf-8")):
            return
    raise Problem(401, "SLACK_SIGNATURE_INVALID", "a current Slack signature is required")


class SlackError(Exception):
    """``code``: Slack's error name, or the transport's. ``again``: the same call may succeed later."""

    def __init__(self, code, again):
        super().__init__(code)
        self.code, self.again = code, again


class SlackApi:
    def __init__(self, token, transport=None, sleep=time.sleep, hurry=False):
        # ``token``: also a function, for an app that can be set up or replaced while the API runs.
        self._token, self.transport, self.sleep, self.hurry = token, transport, sleep, hurry

    def with_token(self, token):
        return SlackApi(token, self.transport, self.sleep)

    def call(self, method, **fields):
        """Slack's answer to one call; ``SlackError`` when it did not succeed or is unknown. In a ``hurry`` it does not
        wait to be let in."""
        data = {name: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                for name, value in fields.items() if value is not None}
        token = self._token() if callable(self._token) else self._token
        transport = self.transport or httpx.HTTPTransport(retries=0, verify=ssl.create_default_context())
        try:
            with httpx.Client(transport=transport, timeout=HURRY if self.hurry else TIMEOUT, follow_redirects=False, trust_env=False) as http:
                for last in (False, False, True):
                    response = http.post(SLACK_API + method, data=data,
                                         headers={"Authorization": "Bearer " + token} if token else {})
                    # Slack did not take a 429 and says when to send it again; a long message goes out in several parts.
                    wait = response.headers.get("retry-after", "")
                    if self.hurry or last or response.status_code != 429 or not wait.isdecimal() or int(wait) > RATE_SECONDS:
                        break
                    self.sleep(int(wait))
            answer = response.json() if response.status_code == 200 else {"error": f"http_{response.status_code}"}
        except (httpx.HTTPError, ValueError) as error:
            raise SlackError(type(error).__name__, True) from None
        if not isinstance(answer, dict):
            raise SlackError("invalid_response", True)
        if answer.get("ok") is not True:
            code = answer.get("error")
            code = code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code) else "unknown_error"
            raise SlackError(code, code in RETRY_ERRORS or code == "http_429" or code.startswith("http_5"))
        return answer

    def post(self, channel, thread=None, **fields):
        """One message. Slack never fetches a link in it: an address the assistant wrote stays unopened."""
        return self.call("chat.postMessage", channel=channel, thread_ts=thread, unfurl_links=False, unfurl_media=False,
                         **fields)

    def plain(self, channel, text, thread=None, **fields):
        """``text`` exactly as it is: what an approval would run must not be changed by formatting."""
        for part in split(text, PLAIN_CHARS):
            self.post(channel, thread, text=escape(part), mrkdwn=False, **fields)

    def only(self, channel, user, text, thread=None):
        """``text`` for ``user`` alone, in ``channel``; Slack does not promise to deliver it."""
        self.call("chat.postEphemeral", channel=channel, user=user, thread_ts=thread, text=escape(text))

    def person(self, user):
        """``(name, time zone)`` as Slack knows this account; the ID alone when it cannot be read. The name starts with
        the workspace's own unique one: anyone may display another's."""
        try:
            found = self.call("users.info", user=user)["user"]
            profile = found.get("profile") or {}
            name = profile.get("display_name") or profile.get("real_name") or found.get("real_name") or user
            return f"@{found['name']}（{name}）", found.get("tz")
        except (SlackError, KeyError, TypeError, AttributeError):
            return user, None


def signed_in(app, api, code, nonce, workspace, redirect, now):
    """The user ID in ``workspace`` that signed in at Slack for this ``code``, one time; ``SlackError`` otherwise.
    https://docs.slack.dev/authentication/sign-in-with-slack"""
    token = api.with_token(None).call(
        "openid.connect.token", client_id=app.client_id, client_secret=app.client_secret, code=code,
        redirect_uri=redirect, grant_type="authorization_code").get("id_token")
    try:
        # Straight from Slack over TLS, which stands for the signature (OpenID Connect Core, "ID Token Validation", point 6).
        claims = jwt.decode(token, options={"verify_signature": False})
        if ((claims["iss"], claims["aud"], claims["nonce"], claims["https://slack.com/team_id"])
                == ("https://slack.com", app.client_id, nonce, workspace) and claims["exp"] > now):
            return claims["https://slack.com/user_id"]
    except (jwt.PyJWTError, KeyError, TypeError):
        pass
    raise SlackError("id_token_invalid", False)


class Speaker:
    """``api`` speaking for one assistant in the owner's direct messages. All assistants share the app, so each message
    starts with the assistant's name, and names it in its metadata: a reply under it finds the assistant again
    (``speaker_of``)."""

    def __init__(self, api, agent_id, name, aside):
        # ``aside``: what the owner types beside this message goes to another assistant.
        self.api, self.agent_id, self.title, self.aside = api, agent_id, f"【{name}】", aside

    def head(self, thread):
        return self.title + (ASIDE if self.aside and thread is None else "")

    def call(self, method, **fields):
        return self.api.call(method, **fields)

    @property
    def metadata(self):
        return {"event_type": SPOKE, "event_payload": {"agent_id": self.agent_id}}

    def post(self, channel, thread=None, **fields):
        return self.api.post(channel, thread, metadata=self.metadata, **fields)

    def markdown(self, channel, text, thread=None):
        for part in split(f"{self.head(thread)}\n\n{text}", MARKDOWN_CHARS):
            self.post(channel, thread, markdown_text=part)

    def plain(self, channel, text, thread=None):
        self.api.plain(channel, f"{self.head(thread)}\n{text}", thread, metadata=self.metadata)


def speaker_of(api, channel, thread):
    """The ``agent_id`` whose message ``thread`` of the owner's direct messages hangs under, or that answered there first
    under the owner's own; None when none did. ``SlackError`` when that is not known: the reply must not reach another
    assistant."""
    try:
        messages = api.call("conversations.replies", channel=channel, ts=thread, limit=15, include_all_metadata=True)["messages"]
        for message in messages:
            spoke = message.get("metadata") or {}
            if message.get("bot_id") and spoke.get("event_type") == SPOKE:
                return spoke["event_payload"]["agent_id"]
        if not messages[0].get("bot_id"):
            return None
    except (KeyError, IndexError, TypeError, AttributeError):
        pass
    raise SlackError("speaker_unknown", False)


def escape(text):
    """https://docs.slack.dev/messaging/formatting-message-text: these three are Slack's only control characters."""
    return html.escape(text, quote=False)


def typed(text):
    """What the owner typed, without Slack's own markup: a link keeps its address, and its label when that differs."""
    def link(match):
        address, label = match["address"], match["label"]
        shown = address.removeprefix("mailto:")
        return shown if label in (None, address, shown) or address.endswith("://" + label) else f"{label} ({shown})"

    text = re.sub(r"<(?P<address>(?:https?://|mailto:)[^|>]+)(?:\|(?P<label>[^>]*))?>", link, text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def split(text, limit):
    """``text`` in parts of at most ``limit`` characters, cut at a line where one is near enough."""
    parts = []
    while len(text) > limit:
        at = text.rfind("\n", limit // 2, limit)
        at = limit if at < 0 else at
        parts.append(text[:at])
        text = text[at:].removeprefix("\n")
    return [*parts, text] if text.strip() else parts
