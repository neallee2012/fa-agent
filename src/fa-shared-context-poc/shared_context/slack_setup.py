"""FA's own Slack app, made from the workbench, so nobody opens Azure for it (ADR-0006 補充 2026-12-28); API-only.

The owner pastes one app configuration token. Slack lets it make an app, answers with the app's client and signing
secrets (https://docs.slack.dev/reference/methods/apps.manifest.create), and hands out the bot token when the owner
installs the app (https://docs.slack.dev/authentication/installing-with-oauth). That token can change and delete every
app the owner has in the workspace for twelve hours, so it is used once, never kept or logged, and revoked at once.

Who holds the signing secret can press 「允許」 as the owner, so no assistant may read it. The secrets are kept in the
Slack link's row, alone in its partition, which no assistant's identity and no route but the link's reaches, sealed with ``FA_SLACK_KEY``, a
secret only the API's Container App has: what else runs under the API's identity reads the row but cannot open it. A
Foundry connection would not do: every assistant's Foundry User role may list those secrets. With another key the row
cannot be opened, and the owner sets Slack up again in the workbench.
"""

import json
from urllib.parse import urlencode

from cryptography.fernet import Fernet, InvalidToken

from .slack_api import SlackApp, SlackError, checked_app

KEY_ENV = "FA_SLACK_KEY"
# https://docs.slack.dev/authentication/tokens
CONFIG_TOKEN = "xoxe.xoxp-"
SCOPES = ("app_mentions:read", "chat:write", "im:history", "im:write", "reactions:write", "users:read")


class Vault:
    def __init__(self, key):
        try:
            self._fernet = Fernet(key)
        except ValueError:
            raise ValueError(KEY_ENV + " must be a Fernet key: 32 random bytes in URL-safe base64") from None

    def seal(self, app):
        return self._fernet.encrypt(json.dumps(app._asdict()).encode("utf-8")).decode("ascii")

    def open(self, kept):
        """The app, or None when it was sealed with another key: it has to be set up again."""
        try:
            return SlackApp(**json.loads(self._fernet.decrypt(kept.encode("ascii"))))
        except InvalidToken:
            return None


def vault(environ):
    """None when this FA does not offer Slack."""
    key = environ.get(KEY_ENV, "")
    return Vault(key) if key else None


def manifest(events, interactions, redirect):
    """https://docs.slack.dev/reference/app-manifest"""
    return {
        "display_information": {"name": "FA"},
        "features": {
            "app_home": {"home_tab_enabled": False, "messages_tab_enabled": True, "messages_tab_read_only_enabled": False},
            "bot_user": {"display_name": "FA", "always_online": True}},
        "oauth_config": {"redirect_urls": [redirect], "scopes": {"bot": list(SCOPES)}},
        "settings": {
            "event_subscriptions": {"request_url": events, "bot_events": ["app_mention", "message.im"]},
            "interactivity": {"is_enabled": True, "request_url": interactions},
            "socket_mode_enabled": False, "token_rotation_enabled": False}}


def create_app(api, token, wanted):
    """The new app, not installed yet: it has no bot token. Sent again after an unknown outcome it makes another."""
    made = api.with_token(token).call("apps.manifest.create", manifest=wanted)
    try:
        kept = made["credentials"]
        return checked_app({"app_id": made["app_id"], "bot_token": "", **{
            name: kept[name] for name in ("client_id", "client_secret", "signing_secret")}})
    except (KeyError, TypeError, ValueError):
        raise SlackError("invalid_response", True) from None  # there may be an app now


def revoke(api, token):
    """Whether Slack says ``token`` is dead now. https://docs.slack.dev/reference/methods/auth.revoke does not say whether
    it takes a configuration token."""
    try:
        return api.with_token(token).call("auth.revoke").get("revoked") is True
    except SlackError:
        return False


def install_url(app, state, redirect):
    return "https://slack.com/oauth/v2/authorize?" + urlencode({
        "client_id": app.client_id, "scope": ",".join(SCOPES), "state": state, "redirect_uri": redirect})


def installed(app, api, code, redirect):
    """``(app with its bot token, workspace, user who installed it)``, one time for this ``code``."""
    answer = api.with_token(None).call(
        "oauth.v2.access", client_id=app.client_id, client_secret=app.client_secret, code=code, redirect_uri=redirect)
    try:
        if answer["app_id"] != app.app_id:
            raise ValueError
        return (checked_app({**app._asdict(), "bot_token": answer["access_token"]}), answer["team"]["id"],
                answer["authed_user"]["id"])
    except (KeyError, TypeError, ValueError):
        raise SlackError("invalid_response", False) from None
