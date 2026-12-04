"""Where the API can reach an owner in Teams on its own (ADR-0020 §1 「秘密與對話位址放哪」); API-only.

``FA_TEAMS_NOTIFY_RELAYS`` names, per Agent, the one Activity relay that may send unprompted messages and its
``invocations`` URL. Only for that relay does ``/teams-relay/v1/turns`` and ``/decisions`` keep a ``TeamsReach`` row:
the owner's personal-chat address as the relay last sent it, written after the owner check, by ETag compare-and-swap,
never deleted. Unset, no row is written and nothing changes.
"""

import hashlib
import json
from typing import Annotated, Literal, NamedTuple
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field

from .behavior_wire import WireModel
from .errors import Problem

NOTIFY_RELAYS_ENV = "FA_TEAMS_NOTIFY_RELAYS"
REACH_SCHEMA = "fa-teams-reach-v1"
REACH_KEYS = frozenset({"schema", "key", "agent_id", "reference", "at"})
CAS_ATTEMPTS = 4


class NotifyRelay(NamedTuple):
    relay_oid: str
    invocations_url: str


def notify_relays(environ, agents) -> dict[str, NotifyRelay]:
    """The strict agent_id -> notify relay map, empty when unset; fails startup when malformed.

    ``agents`` is ``FA_TEAMS_RELAY_AGENTS`` (None when relays are off): each relay named here must already speak for
    the same Agent there, so this map can only narrow which allowlisted relay sends, never add one."""
    raw = environ.get(NOTIFY_RELAYS_ENV, "")
    if raw == "":
        return {}
    try:
        relays = json.loads(raw)
    except ValueError:
        relays = None
    if not isinstance(relays, dict) or not all(_entry(agent, relay, agents or {}) for agent, relay in relays.items()):
        raise ValueError(NOTIFY_RELAYS_ENV + " must map each agent_id to {relay_oid, invocations_url}, the relay_oid "
                         "allowlisted in FA_TEAMS_RELAY_AGENTS for that same agent_id")
    return {agent: NotifyRelay(relay["relay_oid"], relay["invocations_url"]) for agent, relay in relays.items()}


def _entry(agent, relay, agents):
    if not (isinstance(relay, dict) and set(relay) == {"relay_oid", "invocations_url"}
            and all(isinstance(value, str) for value in relay.values())):
        return False
    try:
        canonical = str(UUID(relay["relay_oid"])) == relay["relay_oid"]
    except ValueError:
        return False
    url = urlsplit(relay["invocations_url"])
    return (canonical and agents.get(relay["relay_oid"]) == agent and url.scheme == "https" and bool(url.hostname)
            and not url.query and not url.fragment)


class ReferenceConversation(WireModel):
    id: Annotated[str, Field(min_length=1, max_length=512)]
    tenant_id: Annotated[str, Field(min_length=1, max_length=64, alias="tenantId")]
    conversation_type: Annotated[Literal["personal"], Field(alias="conversationType")]


class ReferenceBot(WireModel):
    id: Annotated[str, Field(min_length=1, max_length=256)]


class RelayReference(WireModel):
    """The part of the SDK conversation reference a proactive send needs, in the SDK's own JSON names; none is a secret.

    Only a personal chat's: no other kind is ever stored."""

    service_url: Annotated[str, Field(pattern=r"^https://", max_length=256, alias="serviceUrl")]
    conversation: ReferenceConversation
    bot: ReferenceBot


def reach_key(relay_oid, agent_id, owner_oid):
    """``tz-`` + 40 hex: one row per relay, Agent and owner, like ``TeamsPending``."""
    return "tz-" + hashlib.sha256("|".join((relay_oid, agent_id, owner_oid)).encode("utf-8")).hexdigest()[:40]


class TeamsReach:
    """``TeamsReach``: the newest personal-chat address of one owner through one relay, in the Agent's Team partition.

    ``at`` is when the stored address was written; the same address again writes nothing. A row only ever changes by
    ETag compare-and-swap and is never deleted."""

    def __init__(self, records, partition, agent_id, key):
        self.records, self.partition, self.agent_id, self.key = records, partition, agent_id, key

    def load(self):
        """The stored row and its ETag; ``None, None`` before the first write."""
        try:
            record = self.records.get(self.partition, self.key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != REACH_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (REACH_SCHEMA, self.key, self.agent_id)
                or type(stored["at"]) is not int or not _valid_reference(stored["reference"])):
            raise Problem(502, "TEAMS_REACH_INVALID", "the stored Teams address does not match its key")
        return stored, record.etag

    def remember(self, reference: RelayReference, now: int):
        """Store ``reference`` unless the row already holds it or one written later; a concurrent writer is read again."""
        address = reference.model_dump(mode="json", by_alias=True)
        for _ in range(CAS_ATTEMPTS):
            stored, etag = self.load()
            if stored is not None and (stored["reference"] == address or stored["at"] > now):
                return
            payload = {"schema": REACH_SCHEMA, "key": self.key, "agent_id": self.agent_id, "reference": address,
                       "at": now}
            try:
                if etag is None:
                    self.records.create(self.partition, self.key, payload)
                else:
                    self.records.replace(self.partition, self.key, payload, etag)
            except Problem as error:
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return
        raise Problem(503, "TEAMS_REACH_BUSY", "the Teams address kept changing")


def _valid_reference(value):
    try:
        RelayReference.model_validate(value)
    except ValueError:
        return False
    return True
