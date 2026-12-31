"""Which Slack account is the Team's owner (ADR-0006 補充 2026-12-27); API-only.

Slack names only its own user, never the Entra account, so the owner links the two once: signed in to the workbench, the
owner starts Slack's own sign-in (Sign in with Slack), comes back to the workbench with what Slack gave the browser, and
confirms the account Slack named. Both ways to link the wrong pair fail here, whatever a page shows:

- Someone else gets the owner's link, to put their FA on the owner's Slack or to finish the owner's sign-in: starting,
  completing and confirming all need the Entra sign-in of this Team's owner.
- Someone gets the owner to press a link that would bring in their Slack account: only a ``state`` the owner's own Entra
  sign-in started counts, once, for ten minutes, and Slack's answer to it must hold the ``nonce`` made from it.

Installing FA's app (``slack_setup``) comes back the same way and is held to the same: the account that pressed 「允許」
there is the one to confirm.

The link is one row per Team in its partition, changed only by ETag compare-and-swap, and names the Entra owner and the
app it was made with, so neither a Team that changes hands nor another app keeps it.
"""

import hashlib
import hmac
import secrets
from typing import Annotated, Literal

from pydantic import Field, SecretStr

from .behavior_wire import WireModel
from .errors import Problem
from .models import ID_PATTERN
from .team_chat import Row

OFFER_SECONDS = 600
# ``secrets.token_urlsafe(32)``.
STATE = r"[A-Za-z0-9_-]{43}"

SlackId = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9]{1,63}$")]


class Person(WireModel):
    """A Slack account in its direct-message channel with FA's app."""

    workspace: SlackId
    user: SlackId
    channel: SlackId


class Offer(WireModel):
    """One sign-in at Slack that the owner started from ``agent_id``'s page. No ``workspace``: it installs ``new_app``."""

    state_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    human_oid: Annotated[str, Field(min_length=1, max_length=64)]
    agent_id: Annotated[str, Field(pattern=ID_PATTERN)]
    workspace: SlackId | None = None
    expires_at: int
    # Whether the browser came back with it, and the account that signed in, for the owner to confirm.
    used: bool = False
    person: Person | None = None


class Owner(WireModel):
    person: Person
    # The direct messages are with this app; another one cannot write there.
    app_id: str
    human_oid: Annotated[str, Field(min_length=1, max_length=64)]
    time_zone: Annotated[str, Field(max_length=64)] | None = None
    linked_at: int
    # The assistants whose alerts, schedules and background work go to Teams, because they did when this account was
    # linked or the owner moved them there; any other's come here (``slack_entry.in_slack``).
    notices: tuple[str, ...] = ()


class SlackLink(WireModel):
    kind: Literal["fa_slack_link"] = "fa_slack_link"
    team_id: Annotated[str, Field(pattern=ID_PATTERN)]
    # The app made from the workbench, and one that is not installed yet: until it is, the first goes on. Both sealed
    # (``slack_setup.Vault``).
    app: str | None = None
    new_app: str | None = None
    offer: Offer | None = None
    owner: Owner | None = None


class LinkChange(WireModel):
    """What the owner does on one assistant's Slack page in the workbench."""

    action: Literal["create", "install", "offer", "complete", "confirm", "cancel", "unlink", "notices", "choose"]
    # ``confirm``: the account the page showed. ``notices``: whether this assistant's alerts and schedules go to Slack.
    user: SlackId | None = None
    on: bool | None = None
    # ``create``: Slack's app configuration token.
    token: Annotated[SecretStr, Field(min_length=10, max_length=1024)] | None = None
    # ``complete``: what Slack's sign-in brought back.
    state: Annotated[str, Field(pattern=f"^{STATE}$")] | None = None
    code: Annotated[str, Field(min_length=1, max_length=512)] | None = None


class ShownAccount(WireModel):
    user: SlackId
    name: str


class LinkedAccount(ShownAccount):
    linked_at: int
    # Whether this assistant's notices go to Slack; whether a plain message there goes to it, and else to whom (None:
    # that one is not served any more).
    notices: bool
    chosen: bool
    chosen_name: str | None


class LinkOffer(WireModel):
    expires_at: int
    # Who signed in, for the owner to confirm; None until the browser came back.
    person: ShownAccount | None


class LinkView(WireModel):
    """What that page shows. ``teams``: this Agent has a Teams relay; ``teams_reached``: the owner has written there, so
    notices can go there too. ``url``: Slack's sign-in page, only in the reply that made it. ``app_id``: None until there
    is an app; ``broken``: Slack refuses it, or it cannot be opened any more. ``new_app_id``: made and not installed yet.
    ``token_revoked``: whether Slack revoked the token that made it, only in that reply."""

    agent_id: Annotated[str, Field(pattern=ID_PATTERN)]
    app_id: str | None
    broken: bool = False
    new_app_id: str | None = None
    token_revoked: bool | None = None
    teams: bool
    teams_reached: bool = False
    linked: LinkedAccount | None
    offer: LinkOffer | None
    url: str | None = Field(default=None, exclude_if=lambda value: value is None)


def _hash(purpose, state):
    return hashlib.sha256(f"{purpose}|{state}".encode("utf-8")).hexdigest()


def nonce(state):
    return _hash("nonce", state)


class Links:
    def __init__(self, records, partition, chats, team_id, clock, vault):
        """``partition``: this row's alone, for the secrets in it; ``chats``: the one every chat row of the Team is in.
        ``vault`` opens the app made from the workbench."""
        self.row, self.team_id, self.clock = Row(records, partition, "sl-", SlackLink, team_id=team_id), team_id, clock
        self.chats, self.vault = chats, vault

    def load(self):
        link, _ = self.row.load()
        return link

    def app(self, link=None):
        """The app everything goes through (as ``link`` has it), or None before one is installed that can be opened."""
        kept = (link or self.load()).app
        return None if kept is None else self.vault.open(kept)

    def new_app(self):
        """The app that waits to be installed, or None."""
        kept = self.load().new_app
        return None if kept is None else self.vault.open(kept)

    def bot_token(self):
        from .slack_api import SlackError  # the workbench reads this module's shapes only
        app = self.app()
        if app is None:
            raise SlackError("app_not_set_up", False)
        return app.bot_token

    def owner(self, human_oid):
        """The linked account, only while the Team's owner is still the one who linked it, with the app there is."""
        link = self.load()
        owner, app = link.owner, self.app(link)
        return owner if owner and app and (owner.human_oid, owner.app_id) == (human_oid, app.app_id) else None

    def offer(self, human_oid, agent_id, workspace, **fields):
        """A new ``state``; an earlier one stops working, a link already made stays until the new one is confirmed.
        ``fields`` of the row change with it."""
        state = secrets.token_urlsafe(32)
        offer = Offer(state_sha256=_hash("state", state), human_oid=human_oid, agent_id=agent_id, workspace=workspace,
                      expires_at=int(self.clock()) + OFFER_SECONDS)
        self.row.change(lambda link: link.model_copy(update={**fields, "offer": offer}))
        return state

    def _claimed(self, state, human_oid, came_back, row=None, **fields):
        """The offer ``state`` belongs to with ``fields`` changed, and the ``row``'s with it, if it is ``human_oid``'s, still
        open, and the browser came back with it before or not."""
        def update(link):
            offer = link.offer
            if (offer is None or offer.used is not came_back or offer.human_oid != human_oid
                    or self.clock() >= offer.expires_at
                    or not hmac.compare_digest(offer.state_sha256, _hash("state", state))):
                raise Problem(409, "SLACK_LINK_CHANGED", "this sign-in is not the owner's open one")
            return link.model_copy(update={**(row or {}), "offer": offer.model_copy(update=fields)})

        return self.row.change(update).offer

    def complete(self, state, human_oid, sign_in):
        """``sign_in(offer)`` finds the ``Person`` once for this ``state``, and what else of the row changes; the owner is
        then asked to confirm it."""
        person, row = sign_in(self._claimed(state, human_oid, False, used=True))
        self._claimed(state, human_oid, True, row, person=person)

    def confirm(self, user, human_oid, time_zone, in_teams=()):
        """Link the account that signed in; ``user`` is the one the owner saw, so a newer sign-in never swaps it.
        ``in_teams``: ``Owner.notices`` of an owner who had no account linked."""
        now = int(self.clock())

        def update(link):
            offer, app = link.offer, self.app(link)
            if offer is None and link.owner is not None and (
                    link.owner.person.user, link.owner.human_oid) == (user, human_oid):
                return link  # the same confirmation again
            if (offer is None or offer.person is None or (offer.person.user, offer.human_oid) != (user, human_oid)
                    or now >= offer.expires_at or app is None):
                raise Problem(409, "SLACK_LINK_CHANGED", "the account to confirm is not waiting any more")
            kept = link.owner.notices if link.owner is not None and link.owner.human_oid == human_oid else in_teams
            return link.model_copy(update={"offer": None, "owner": Owner(
                person=offer.person, app_id=app.app_id, human_oid=human_oid, time_zone=time_zone, linked_at=now,
                notices=kept)})

        return self.row.change(update)

    def notices(self, agent_id, on):
        def update(link):
            if link.owner is None:
                raise Problem(409, "SLACK_LINK_CHANGED", "no Slack account is linked")
            kept = {*link.owner.notices} - {agent_id} if on else {*link.owner.notices, agent_id}
            return link.model_copy(update={"owner": link.owner.model_copy(update={"notices": tuple(sorted(kept))})})

        return self.row.change(update)

    def cancel(self):
        return self.row.change(lambda link: link.model_copy(update={"offer": None, "new_app": None}))

    def unlink(self):
        return self.row.change(lambda link: link.model_copy(update={"offer": None, "owner": None}))
