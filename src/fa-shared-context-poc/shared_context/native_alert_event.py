"""ADR-0028 第 5 步: the generic event a ``senders`` binding receives from any platform (a ticket system, CI).

FA reads only ``id`` (this delivery, deduplicated), ``correlation_id`` (the matter; ``resolved`` finds its event by
it), ``status`` (``resolved`` clears it; anything else is a new event) and ``details`` (any JSON). ``details`` reaches
the model as its JSON text, clipped to the turn's data bound: untrusted, opaque, maybe no longer valid JSON. The State
store rewrites JSON nulls and numbers (``store_stable``), so FA never keeps it as JSON.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .behavior_native_turn_wire import material_digest
from .native_alerts import TRIGGER_DATA_BYTES, AlertDelivery, _clip, _size, with_json_text

Key = Annotated[str, Field(min_length=1, max_length=256)]


class GenericEvent(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: Key
    correlation_id: Key | None = None
    status: Annotated[str, Field(max_length=64)] | None = None
    details: JsonValue = None

    @property
    def resolved(self):
        return (self.status or "").strip().lower() == "resolved"


def event_trigger_data(event, received_at, unopened):
    """The turn's data block (≤8192 bytes): the event's keys, then the unopened summary and ``details`` as fit."""
    data = {"event": {"id": event.id, **({"correlation_id": event.correlation_id} if event.correlation_id else {}),
                      **({"status": event.status} if event.status else {}), "received_at": received_at.isoformat()}}
    if unopened and _size({**data, "unopened_since_last_turn": unopened}) <= TRIGGER_DATA_BYTES:
        data["unopened_since_last_turn"] = unopened
    if event.details is not None:
        with_json_text(data, "details", event.details)
    return data


def event_delivery(event, received_at):
    """A new event, named by its ``id``; it happened when FA received it."""
    return AlertDelivery(
        alert_id=event.id, condition="Fired", fired_at=received_at, title=_clip(event.correlation_id or event.id), rule="",
        payload_sha256=material_digest({"event": event.model_dump(mode="json")}),
        trigger_data=lambda unopened: event_trigger_data(event, received_at, unopened), retry_when_busy=True)


def resolved_delivery(event, opened, rid, received_at):
    """``resolved`` of the open intent ``opened``, saved as that event's Resolved (``rid``). Its digest names only that
    RID, so every later ``resolved`` of the same event, whatever its ``id`` or ``details``, reads the first back."""
    return AlertDelivery(
        alert_id=opened.alert_id, condition="Resolved", fired_at=received_at, title=_clip(event.correlation_id),
        rule="", payload_sha256=material_digest({"resolved": rid}),
        trigger_data=lambda unopened: event_trigger_data(event, received_at, None))
