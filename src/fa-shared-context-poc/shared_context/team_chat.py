"""One chat window for all of a Team's assistants, wherever it is (Slack today): who they are, and which one the owner is
talking to there; API-only."""

import hashlib
from typing import Annotated, Literal

from pydantic import Field

from .behavior_operations import _parse
from .behavior_team_registry import agent_display_name, registered_agent_ids, retired_agent_ids, team_recipient_ids
from .behavior_wire import WireModel
from .errors import Problem
from .models import ID_PATTERN

CAS_ATTEMPTS = 6


class Row:
    """The one ``model`` row of its ``owner``, ``{field: ID}``, changed by compare-and-swap."""

    def __init__(self, records, partition, prefix, model, **owner):
        self.records, self.partition, self.model, self.owner = records, partition, model, owner
        [self.id] = owner.values()
        self.key = prefix + hashlib.sha256(self.id.encode("utf-8")).hexdigest()[:40]

    def load(self):
        try:
            record = self.records.get(self.partition, self.key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return self.model(**self.owner), None
        stored = _parse(record.payload, self.model)
        if any(getattr(stored, name) != value for name, value in self.owner.items()):
            raise Problem(502, "CHAT_ROW_INVALID", "the stored row does not match its key")
        return stored, record.etag

    def change(self, update):
        """The row after ``update(row)``; an unchanged row is not written."""
        for _ in range(CAS_ATTEMPTS):
            before, etag = self.load()
            after = update(before)
            if after == before:
                return after
            payload = after.model_dump(mode="json")
            try:
                if etag is None:
                    self.records.create(self.partition, self.key, payload)
                else:
                    self.records.replace(self.partition, self.key, payload, etag)
            except Problem as error:
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return after
        raise Problem(503, "CHAT_ROW_BUSY", "the row kept changing; send the same request again")


class ChosenAssistant(WireModel):
    kind: Literal["fa_chosen_assistant"] = "fa_chosen_assistant"
    window: Annotated[str, Field(pattern=ID_PATTERN)]
    agent_id: Annotated[str, Field(pattern=ID_PATTERN)] | None = None


class Assistants:
    """The served Team's assistants in ``window``, a name such as ``slack``: each window keeps its own choice."""

    def __init__(self, composition, records, partition, window):
        self.store, self.config = composition.runtime.store, composition.config
        self.row = Row(records, partition, "ca-", ChosenAssistant, window=window)

    def ids(self):
        """Those the Team has, one still being set up included: ``for_agent`` refuses that one."""
        return tuple(dict.fromkeys((*(target.agent_id for target in self.config.targets),
                                    *registered_agent_ids(self.store, self.config))))

    def ever(self):
        """``ids`` and the retired ones, which the window may still hold something of."""
        return tuple(dict.fromkeys((*self.ids(), *retired_agent_ids(self.store, self.config))))

    def ready(self):
        """``{agent_id: name}`` of those a message can go to."""
        return dict(team_recipient_ids(self.store, self.config, sender_oid=None, team_id=self.config.identity.team_id))

    def require_ready(self, agent_id):
        if agent_id not in self.ready():
            raise Problem(409, "CHAT_ASSISTANT_NOT_READY", "this assistant is still being set up")

    def name(self, agent_id):
        """What the owner calls this assistant; None when the Team has it no more, or never had."""
        try:
            return agent_display_name(self.store, self.config, agent_id)
        except Problem as error:
            if error.body["error"]["code"] not in {"AGENT_RETIRED", "AGENT_SCOPE_DENIED"}:
                raise
            return None

    def chosen(self):
        """Whom a message goes to that says it to no one else; None before the first choice."""
        return self.row.load()[0].agent_id

    def choose(self, agent_id):
        self.require_ready(agent_id)
        self.row.change(lambda row: row.model_copy(update={"agent_id": agent_id}))
