"""ADR-0018 first version: an Azure Monitor secure webhook opens one read-only turn per alert of an owner's binding.

``FA_ALERT_INGRESS=1`` (default off) also needs ``FA_NATIVE_ROUTINE_CLOCK=api``: the webhook saves the alert's intent
and answers 202 before any Hosted call; the turn is sent right after the reply and, if the API restarts first, by the
routine clock's next tick. Every send goes through ``submit_native_turn`` as a routine turn of the binding (fixed
``rid:<RID>``, Hosted ``/routine/check``), in its own new conversation. The binding's rows live in the Team's store,
keyed by binding ID, because the webhook URL names nothing else.

``FA_ALERT_RESULT_NOTICE=1`` (default off) also sends each ended alert turn's result to the owner's Teams chat through
the Agent's notify relay (``native_result_event.install_alert_result_notice``); the binding stays busy until it is sent
or given up.
"""

import hashlib
import json
import logging
import os
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID

from fastapi import BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from .behavior_native_turn_wire import NativeAgentCommand, NativeConversationRead, NativeRoutineSubmit, material_digest
from .behavior_operations import control_key
from .behavior_routine_wire import RoutineOccurrence
from .behavior_store import ControlChanges, ControlRequest, ControlWrite
from .behavior_wire import Digest, Identifier, WireModel
from .config import validate_api_audience
from .errors import Problem
from .native_alert_watch import (
    ACTED, CARD_REASONS, AlertWatch, alert_facts, busy_left, busy_with, card_action, card_step, closing,
    rule_of)
from .native_alert_work import ROUND_CONTENT, AlertWorkService, going_on, resolved_times, subject_of
from .native_hitl_wire import NativeHitlTurn
from .native_result_notice import _named
from .native_routine_auth import routine_clock_enabled
from .native_routine_wire import NativeAlertOccurrence, NativeRoutineCurrent, NativeRoutineOrigin, native_alert_request_id

ENV, AUDIENCE_ENV, AZNS_OID_ENV = "FA_ALERT_INGRESS", "FA_ALERT_AUDIENCE", "FA_ALERT_AZNS_OID"
RETRY_CAP_ENV = "FA_ALERT_RETRY_BACKOFF_MAX_SECONDS"
WEBHOOK_ROLE = "ActionGroupsSecureWebhook"
# The first-party "AZNS AAD Webhook" app every action group sends as (ADR-0018 §1): never a generic sender.
AZNS_APP_ID = "461e8683-5575-4561-ac7f-899cc907d62a"
WEBHOOK_PREFIX = "/alerts/v1/bindings/"
# A log alert's payload is at most 256 KB (Azure Monitor docs, ADR-0018 §5).
MAX_ALERT_BYTES = 320 * 1024
MAX_LIST_BYTES = 512 * 1024
TRIGGER_DATA_BYTES = 8192
UNOPENED_KEPT = 20
FINAL = frozenset({"completed", "unknown", "busy_refused"})
# A binding's in-flight alert the clock keeps failing to send: the first retry is the next tick, then 60, 120, 240 ...
# seconds up to the cap. The cap should reach the deployment's ``hosted_idle_timeout_seconds`` (dev 900 s; stage and azd
# 3600): the idea is that a stuck RID's reads then leave the old session idle long enough for a release to follow
# [推論, #1399]. ``FA_ALERT_RETRY_BACKOFF_MAX_SECONDS`` sets it (default 900, the dev value; ci_deploy refuses an
# ingress profile whose cap is below its idle timeout). The slack keeps a retry from slipping a whole tick because the
# wait is counted from the start of the failed try.
RETRY_STEP_SECONDS, RETRY_SLACK_SECONDS = 60, 10
RETRY_CAP_DEFAULT, RETRY_CAP_MIN, RETRY_CAP_MAX = 900, RETRY_STEP_SECONDS, 86400
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class AlertIngressSettings:
    audience: str
    # None: only generic bindings (ADR-0028 第 5 步); Azure Monitor bindings then refuse every sender.
    azns_oid: str | None
    retry_cap_seconds: int = RETRY_CAP_DEFAULT


def retry_cap_seconds(environ=None):
    """``FA_ALERT_RETRY_BACKOFF_MAX_SECONDS``: whole seconds from RETRY_CAP_MIN to RETRY_CAP_MAX; unset is 900."""
    environ = os.environ if environ is None else environ
    value = environ.get(RETRY_CAP_ENV)
    if value is None:
        return RETRY_CAP_DEFAULT
    if re.fullmatch(r"[1-9][0-9]{0,5}", value) is None or not RETRY_CAP_MIN <= int(value) <= RETRY_CAP_MAX:
        raise Problem(503, "ALERT_INGRESS_DISABLED",
                      f"{RETRY_CAP_ENV} must be whole seconds from {RETRY_CAP_MIN} to {RETRY_CAP_MAX}")
    return int(value)


def alert_ingress_settings(environ=None):
    """None while off. On: the audience app's identifier URI and, optionally, this tenant's AZNS AAD Webhook object
    ID, which Azure Monitor bindings need (ADR-0028 第 5 步)."""
    environ = os.environ if environ is None else environ
    value = environ.get(ENV)
    if value not in (None, "0", "1"):
        raise Problem(503, "ALERT_INGRESS_DISABLED", "FA_ALERT_INGRESS must be 0 or 1")
    if value != "1":
        return None
    try:
        clock = routine_clock_enabled(environ)
    except Problem:
        clock = False
    if not clock:
        raise Problem(503, "ALERT_INGRESS_DISABLED", "FA_ALERT_INGRESS=1 requires FA_NATIVE_ROUTINE_CLOCK=api")
    audience, oid = environ.get(AUDIENCE_ENV, ""), environ.get(AZNS_OID_ENV) or None
    try:
        validate_api_audience(audience)
        if oid is not None and str(UUID(oid)) != oid:
            raise ValueError
    except ValueError:
        raise Problem(503, "ALERT_INGRESS_DISABLED",
                      "FA_ALERT_AUDIENCE (api://<appId>) is required; FA_ALERT_AZNS_OID, when set, is a canonical "
                      "UUID") from None
    return AlertIngressSettings(audience, oid, retry_cap_seconds(environ))


# --- What Azure Monitor sends (common alert schema); only the fields FA reads, everything else is ignored. ---

class _Sent(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class AlertEssentials(_Sent):
    alertId: Annotated[str, Field(min_length=1, max_length=512)]
    alertRule: str = ""
    # ADR-0018 spells it alertRuleId; accept the capitalised ID too. Absent on some payloads (e.g. the action
    # group test); when present it must also be in scope.
    alertRuleId: str | None = Field(default=None, validation_alias=AliasChoices("alertRuleId", "alertRuleID"))
    severity: str = ""
    signalType: str = ""
    monitorCondition: Literal["Fired", "Resolved"]
    monitoringService: str = ""
    alertTargetIDs: tuple[str, ...] = ()
    firedDateTime: datetime
    description: str = ""

    @field_validator("firedDateTime")
    @classmethod
    def utc_instant(cls, value):
        # The routine occurrence it becomes accepts only UTC; a naive time names no instant at all.
        if value.tzinfo is None:
            raise ValueError("firedDateTime needs an offset")
        return value.astimezone(timezone.utc)


class AlertData(_Sent):
    essentials: AlertEssentials
    alertContext: JsonValue = None


class CommonAlert(_Sent):
    schemaId: Literal["azureMonitorCommonAlertSchema"]
    data: AlertData


# --- What FA keeps. ---

_SCOPE = re.compile(
    r"/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(/resourcegroups/[-\w.()]{0,89}[-\w()])?")
# An ARM ID as Azure writes it: no empty, "." or ".." segment and no control, query or fragment characters, so a
# prefix match cannot be walked out of the scope.
_ARM_ID = re.compile(r"(/(?!\.\.?(?:/|$))[^/?#\\\x00-\x1f\x7f]+)+")


class AlertBindingChange(WireModel):
    """The owner's request. No ``binding_id`` creates a binding with a random one; with it, a new version.

    Exactly one of ``scopes`` (Azure Monitor alerts under these ARM scopes) and ``senders`` (generic events from these
    Entra object IDs, ADR-0028 第 5 步). An empty one stays out of the binding's bytes, so a binding saved before
    ``senders`` existed keeps its ``sha256``."""
    request_id: Identifier
    binding_id: Identifier | None = None
    expected_version_id: Identifier | None = None
    conversation_id: Identifier
    content: str
    scopes: Annotated[tuple[str, ...], Field(max_length=10, exclude_if=lambda value: not value)] = ()
    senders: Annotated[tuple[str, ...], Field(max_length=10, exclude_if=lambda value: not value)] = ()
    enabled: bool = False

    @field_validator("content")
    @classmethod
    def bounded_content(cls, value):
        from .behavior_assistant_wire import InstructionSubmit
        return InstructionSubmit.transport_text(value)

    @field_validator("scopes")
    @classmethod
    def arm_scopes(cls, value):
        scopes = tuple(sorted({item.rstrip("/").lower() for item in value}))
        if not all(_SCOPE.fullmatch(item) for item in scopes):
            raise ValueError("each scope is /subscriptions/<id> or /subscriptions/<id>/resourceGroups/<name>")
        return scopes

    @field_validator("senders")
    @classmethod
    def object_ids(cls, value):
        try:
            return tuple(sorted({str(UUID(item)) for item in value}))
        except ValueError:
            raise ValueError("each sender is an Entra object ID") from None

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.scopes) == bool(self.senders):
            raise ValueError("a binding names either scopes or senders, not both")
        return self


class AlertBinding(AlertBindingChange):
    binding_id: Identifier
    tenant_id: Identifier
    team_id: Identifier
    agent_id: Identifier
    owner_oid: Identifier
    approved_at: datetime

    @property
    def sha256(self):
        return material_digest(self)

    def covers(self, essentials):
        """ADR-0018 §2: every target (and the rule, when named) under one of the scopes; no targets is refused."""
        named = (*essentials.alertTargetIDs, *((essentials.alertRuleId,) if essentials.alertRuleId else ()))
        return bool(essentials.alertTargetIDs) and all(
            _ARM_ID.fullmatch(item) and item == item.strip()
            and any(item.lower() == scope or item.lower().startswith(scope + "/") for scope in self.scopes)
            for item in named)


class AlertUnopened(WireModel):
    request_id: Identifier
    alert_id: str
    alert_rule: str
    monitor_condition: Literal["Fired", "Resolved"]
    fired_at: datetime
    reason: Literal["binding_busy", "resolved", "refused"]
    code: str | None = Field(default=None, exclude_if=lambda value: value is None)


class AlertBindingHead(WireModel):
    """``in_flight``: the one Fired whose turn has no final receipt yet (ADR-0018 §4). ``unopened``: the latest alerts
    that got no turn, newest last; the last ``unopened_count`` of them came after the last opened turn, which the next
    one summarises, and looks into those that found the binding busy (ADR-0029 §2)."""
    kind: Literal["native_alert_binding_head"] = "native_alert_binding_head"
    binding_id: Identifier
    agent_id: Identifier
    version_id: Identifier
    in_flight: Identifier | None = None
    unopened_count: int = 0
    unopened: Annotated[tuple[AlertUnopened, ...], Field(max_length=UNOPENED_KEPT)] = ()

    @property
    def since(self):
        return self.unopened[-self.unopened_count:] if self.unopened_count else ()

    def without(self, rids):
        """The alerts ``rids`` that now have a turn or a work; those of them since the last turn no longer count."""
        return self.model_copy(update={
            "unopened": tuple(item for item in self.unopened if item.request_id not in rids),
            "unopened_count": self.unopened_count - sum(item.request_id in rids for item in self.since)})

    def keep(self, item):
        """``item`` added; over the limit the oldest record goes first, and an alert that still waits only when all do."""
        kept = self.model_copy(update={"unopened_count": self.unopened_count + 1, "unopened": (*self.unopened, item)})
        if len(kept.unopened) <= UNOPENED_KEPT:
            return kept
        waiting = {entry.request_id for entry in kept.since if entry.reason == "binding_busy"}
        record = next((entry.request_id for entry in kept.unopened if entry.request_id not in waiting), None)
        return kept.model_copy(update={"unopened": kept.unopened[1:]}) if record is None else kept.without({record})


class AlertBindingView(WireModel):
    """What the owner reads of a binding. ``in_flight`` and ``watch_state`` say its incident is still open: an alert
    turn that has not ended, its fix waiting on approval (``proposed``) or being watched (``verifying``), or its work
    not ended (``working``, ADR-0029)."""
    binding: AlertBinding
    binding_sha256: Digest
    webhook_path: str
    in_flight: Identifier | None
    watch_state: Literal["proposed", "verifying", "working"] | None
    unopened_count: int
    unopened: tuple[AlertUnopened, ...]


class AlertBindingList(WireModel):
    bindings: tuple[AlertBindingView, ...]


class AlertIntent(WireModel):
    """One per RID. Only ``dispatch`` is ever sent; the other outcomes are a record, except that the oldest
    ``binding_busy`` becomes the next ``dispatch`` as the binding frees (``_settle``). ``joined``: it belongs to an open
    work (ADR-0029 §7). ``round``: a later turn of a work, in the work's own ``conversation_id``."""
    kind: Literal["native_alert_intent"] = "native_alert_intent"
    request_id: Identifier
    binding_id: Identifier
    version_id: Identifier
    alert_id: str
    monitor_condition: Literal["Fired", "Resolved"]
    fired_at: datetime
    payload_sha256: Digest
    trigger_data: dict[str, JsonValue]
    outcome: Literal["dispatch", "binding_busy", "resolved", "joined"]
    round: int | None = Field(default=None, exclude_if=lambda value: value is None)
    conversation_id: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)


class AlertSend(WireModel):
    """Create-only, written once before the alert's first send: every later send repeats exactly this submission, so
    a model change in the approval conversation or a second Responses conversation can never alter the RID's bytes."""
    kind: Literal["native_alert_send"] = "native_alert_send"
    submission: NativeRoutineSubmit


class AlertIndex(WireModel):
    kind: Literal["native_alert_index"] = "native_alert_index"
    binding_ids: tuple[Identifier, ...] = ()


class AlertAccepted(WireModel):
    """``ignored``: a generic ``resolved`` event that matched no open event; nothing was saved (ADR-0028 第 5 步)."""
    purpose: Literal["alert-intent-saved-not-turn-result"] = "alert-intent-saved-not-turn-result"
    binding_id: Identifier
    request_id: Identifier
    outcome: Literal["dispatch", "binding_busy", "resolved", "joined", "ignored"]


@dataclass(frozen=True)
class AlertDelivery:
    """One notification as ``_reserve`` saves it, whichever parser read it. ``title``: the name the owner's unopened
    list keeps; ``rule``: what a verifying watch compares to reopen (``rule_of``), "" never reopens; ``trigger_data``:
    the turn's data block from the unopened summary."""
    alert_id: str
    condition: Literal["Fired", "Resolved"]
    fired_at: datetime
    title: str
    rule: str
    payload_sha256: str
    trigger_data: Callable[[dict | None], dict]

    @property
    def event(self):
        return "event" in self.trigger_data(None)

    @property
    def subject(self):
        return subject_of(self.trigger_data(None))


def _azure_delivery(alert, now):
    essentials, fired = alert.data.essentials, alert.data.essentials.monitorCondition == "Fired"
    return AlertDelivery(
        # A Resolved repeats when its alert fired; what FA keeps is when it was resolved.
        alert_id=essentials.alertId, condition=essentials.monitorCondition,
        fired_at=essentials.firedDateTime if fired else now,
        title=_clip(essentials.alertRule),
        rule=rule_of({"alertRuleId": essentials.alertRuleId, "alertRule": essentials.alertRule}),
        payload_sha256=material_digest({"payload": alert.model_dump(mode="json", by_alias=True)}),
        trigger_data=lambda unopened: alert_trigger_data(alert, unopened))


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


def _clip(text, limit=200):
    return text if len(text) <= limit else text[:limit] + "…"


def alert_trigger_data(alert, unopened):
    """The turn's data block (≤8192 bytes): essentials first, then what fits of the rest, in this order.

    Only strings and small integers, never null (``store_stable``): Azure's alertContext is carried as its JSON text,
    because Hosted saves this block under its receipt digest in a store that rewrites JSON nulls and numbers."""
    essentials = alert.data.essentials
    data = {"essentials": {
        "alertId": essentials.alertId, "alertRule": _clip(essentials.alertRule),
        **({"alertRuleId": _clip(essentials.alertRuleId, 512)} if essentials.alertRuleId else {}),
        "severity": _clip(essentials.severity, 32), "signalType": _clip(essentials.signalType, 32),
        "monitorCondition": essentials.monitorCondition, "monitoringService": _clip(essentials.monitoringService, 64),
        "firedDateTime": essentials.firedDateTime.isoformat(), "alertTargetCount": len(essentials.alertTargetIDs)}}
    optional = [
        ("alertTargetIDs", [_clip(item, 512) for item in essentials.alertTargetIDs[:5]]),
        ("unopened_since_last_turn", unopened),
        ("description", _clip(essentials.description, 1024)),
    ]
    for name, value in optional:
        if value and _size({**data, "essentials": {**data["essentials"], name: value}}) <= TRIGGER_DATA_BYTES:
            target = data if name == "unopened_since_last_turn" else data["essentials"]
            target[name] = value
    if alert.data.alertContext is not None:
        with_json_text(data, "alertContext", alert.data.alertContext)
    return data


def with_json_text(data, key, value):
    """Adds ``value`` under ``key`` as its JSON text, or under ``key + "Excerpt"`` the part of that text that fits."""
    _with_text(data, key, json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")))


def _with_text(data, key, raw):
    if _size({**data, key: raw}) <= TRIGGER_DATA_BYTES:
        data[key] = raw
        return
    room = TRIGGER_DATA_BYTES - _size({**data, key + "Excerpt": ""}) - 16
    excerpt = raw.encode("utf-8")[:max(room, 0)].decode("utf-8", "ignore")
    while excerpt and _size({**data, key + "Excerpt": excerpt}) > TRIGGER_DATA_BYTES:
        excerpt = excerpt[:-64]
    # No room left: an empty excerpt key alone could pass the bound the routine origin refuses on every send.
    if excerpt:
        data[key + "Excerpt"] = excerpt


def stable_trigger_data(data):
    """An intent's data in ``alert_trigger_data``'s current form; one saved before 2026-12-04 kept Azure's alertContext
    as JSON and ``alertRuleId: null``, which Hosted now refuses (ADR-0018 實作). Current data, and a generic event's
    (ADR-0028 第 5 步, never saved in another form), comes back unchanged."""
    if "essentials" not in data:
        return data
    stable = {key: value for key, value in data.items() if key != "alertContext"}
    stable["essentials"] = {key: value for key, value in data["essentials"].items() if value is not None}
    context = data.get("alertContext")
    if isinstance(context, str):
        stable["alertContext"] = context
    elif context is not None:
        with_json_text(stable, "alertContext", context)
    return stable


def _unopened_summary(head):
    if not head.unopened_count:
        return None
    return {"count": head.unopened_count, "recent": [
        {"alertId": item.alert_id, "alertRule": _clip(item.alert_rule, 100), "monitorCondition": item.monitor_condition,
         "firedDateTime": item.fired_at.isoformat(), "reason": item.reason}
        for item in head.since[-5:]]}


def _with_busy(data, resolved_at, others, dropped):
    """``data`` of the alert that now gets its turn, with the ``others`` that turn also looks into, each with when it was
    resolved meanwhile, or None (``resolved_at``: its own). They come before its own long text (``alertContext``,
    ``details``), which keeps the room left. ``count`` also counts those that do not fit and the ``dropped`` ones the binding no longer lists."""
    texts = {key: data[name] for key in ("alertContext", "details") for name in (key, key + "Excerpt") if name in data}
    data = {name: value for name, value in data.items() if name.removesuffix("Excerpt") not in texts}
    if resolved_at is not None:
        data["resolvedDateTime"] = resolved_at.isoformat()
    recent = []
    count = len(others) + dropped
    for intent, resolved_at in others:
        essentials = alert_facts(intent.trigger_data)
        item = {"alertId": intent.alert_id, "alertRule": _clip(essentials.get("alertRule", ""), 100),
                "monitorCondition": "Fired", "firedDateTime": intent.fired_at.isoformat(), "reason": "binding_busy",
                **{name: essentials[name] for name in ("severity", "alertTargetIDs") if name in essentials},
                **({"resolvedDateTime": resolved_at.isoformat()} if resolved_at is not None else {})}
        if "event" in intent.trigger_data:
            text = intent.trigger_data.get("details") or intent.trigger_data.get("detailsExcerpt")
            item.update({"detailsExcerpt": _clip(text, 500)} if text else {})
        if _size({**data, "unopened_since_last_turn": {"count": count, "recent": [*recent, item]}}) > TRIGGER_DATA_BYTES:
            break
        recent.append(item)
    if count:
        data["unopened_since_last_turn"] = {"count": count, "recent": recent}
    for key, raw in texts.items():
        _with_text(data, key, raw)
    return data


# Refusals before the first send that the next tick would meet again close an alert (ADR-0028): a 413 or 422, these
# conflicts, and the binding's own authority check. Anything else (another 403 such as a platform role still being
# granted, 412, 429, other 409s, 5xx), or anything once a send may have reached Hosted, keeps the binding busy.
_CLOSING = frozenset({"NATIVE_CONVERSATION_MISSING", "PROFILE_SELECTION_SOURCES_CHANGED"})


class _AuthorityRefused(Problem):
    """The binding, its owner or the Agent's policy no longer permits this alert (raised by ``current``)."""


def _closing(error):
    return (isinstance(error, _AuthorityRefused) or error.status in {413, 422}
            or error.body["error"]["code"] in _CLOSING)


def _alert_conversation(control, rid):
    """The alert turn's own conversation: what Hosted names a command without one (ADR-0018 §2)."""
    from .behavior_instruction import conversation_id
    return conversation_id(control.policy, SimpleNamespace(conversation_id=None, request_id=rid))


def _read(record, model):
    if record is None:
        return None
    try:
        return model.model_validate_json(json.dumps(record.payload["data"], allow_nan=False))
    except (ValueError, KeyError, TypeError):
        raise Problem(409, "ALERT_BINDING_INVALID", "the saved alert binding metadata is invalid") from None


def _write(key, value, record):
    return ControlWrite(row_id=key, mode="create" if record is None else "replace", data=value.model_dump(mode="json"))


def _watch_seen(watch, delivery, now, dispatched):
    """The watch after Azure Monitor sent this alert, or None when it does not change: Resolved of the alert is
    recorded while the watch is open; a new Fired of the same rule reopens a verifying watch (ADR-0023), and its
    close-out goes out on its own at the next tick, since the new alert's own turn starts the binding's next watch.
    When that Fired opens no turn (the binding is busy), only the time is kept and the clock reopens it (``closing``),
    so the owner still hears it."""
    if watch.state not in {"proposed", "verifying"}:
        return None
    if delivery.condition == "Resolved" and delivery.alert_id == watch.alert_id:
        return None if watch.resolved_at is not None else watch.model_copy(update={"resolved_at": now})
    if (watch.state == "verifying" and delivery.condition == "Fired" and delivery.alert_id != watch.alert_id
            and delivery.rule and delivery.rule == watch.alert_rule):
        if not dispatched:
            return None if watch.refired_at is not None else watch.model_copy(update={"refired_at": now})
        return watch.model_copy(update={"refired_at": now, "state": "reopened", "closed_by": None,
                                        "reason": "告警在觀察期內又觸發"})
    return None


class NativeAlertService:
    """Owner bindings, the webhook's saved intent, and sending that intent as a routine turn of the binding."""

    def __init__(self, routines, settings):
        self.routines, self.settings = routines, settings
        self.owner = routines.owner
        self.store = self.owner.runtime.store
        identity = self.owner.config.identity
        self.tenant_id, self.team_id = identity.tenant_id, identity.team_id
        # binding_id -> (rid, consecutive failed ticks, monotonic time of the next try). Memory only: a restart starts over.
        self._stalled = {}
        self.result_notice = None
        # ADR-0023 (FA_ALERT_VERIFY_WINDOW_MINUTES): watching an incident after an approved fix; None is off.
        self.verify = None
        # The Team's HITL service (``app.state.native_hitl``), installed after these routes, so it is read per use.
        self.hitl = lambda: None
        self._now = lambda: datetime.now(timezone.utc)
        self.work = AlertWorkService(self)

    def key(self, kind, identifier):
        return control_key("native-alert-" + kind, self.tenant_id, self.team_id, identifier)

    def _head(self, binding_id):
        return _read(self.store.read_record(self.key("head", binding_id)), AlertBindingHead)

    def _version(self, version_id):
        value = _read(self.store.read_record(self.key("version", version_id)), AlertBinding)
        if value is not None and (value.request_id, value.tenant_id, value.team_id) != (
                version_id, self.tenant_id, self.team_id):
            raise Problem(409, "ALERT_BINDING_INVALID", "the alert binding differs from its original key")
        return value

    def _intent(self, rid):
        value = _read(self.store.read_record(self.key("intent", rid)), AlertIntent)
        if value is not None and value.request_id != rid:
            raise Problem(409, "ALERT_BINDING_INVALID", "the alert intent differs from its original key")
        return value

    def _current(self, binding_id):
        """The binding's head and its current version; None when it does not exist."""
        head = self._head(binding_id)
        if head is None:
            return None, None
        return head, self._version(head.version_id)

    # --- Owner side ---

    def view(self, head, binding):
        watch = self._open_watch(binding.binding_id)
        return AlertBindingView(
            binding=binding, binding_sha256=binding.sha256, webhook_path=WEBHOOK_PREFIX + binding.binding_id,
            in_flight=head.in_flight, watch_state=watch.state if watch is not None else "working" if any(
                item.subjects for item in self.work.open(binding.binding_id)) else None,
            unopened_count=head.unopened_count, unopened=head.unopened).model_dump(mode="json")

    def read(self, principal, agent_id, binding_id):
        self.routines._context(principal, agent_id)
        head, binding = self._current(binding_id)
        if head is None or binding.agent_id != agent_id:
            raise Problem(404, "ALERT_BINDING_MISSING", "the alert binding is unavailable")
        return self.view(head, binding)

    def list(self, principal, agent_id):
        # shortcut: reads every binding of the Team and answers in one page of at most MAX_LIST_BYTES, page it when an
        # Agent keeps about 50. The saved alerts of each binding stay in `read`; here only their count.
        self.routines._context(principal, agent_id)
        index = _read(self.store.read_record(self.key("index", "bindings")), AlertIndex) or AlertIndex()
        heads = [self._head(binding_id) for binding_id in index.binding_ids]
        return {"bindings": [{**self.view(head, self._version(head.version_id)), "unopened": []} for head in heads
                             if head.agent_id == agent_id]}

    def publish(self, principal, agent_id, command):
        from .behavior_native_turn_api import NativeTurnGateway

        if self.settings.azns_oid in command.senders:
            # ADR-0018 §1: every action group in the tenant sends as this one identity, and senders skip the scopes.
            raise Problem(422, "ALERT_SENDER_REFUSED", "Azure Monitor's identity is bound by scopes, not as a sender")
        composition, control = self.routines._context(principal, agent_id, write=True)
        version_key = self.key("version", command.request_id)
        prior = self._version(command.request_id)
        if prior is not None:
            fields = set(AlertBindingChange.model_fields) - ({"binding_id"} if command.binding_id is None else set())
            if (prior.agent_id != agent_id or prior.model_dump(mode="json", include=fields)
                    != command.model_dump(mode="json", include=fields)):
                raise Problem(409, "ALERT_BINDING_CONFLICT", "the original binding request names different content")
            return self.view(self._head(prior.binding_id), prior)
        # The approval conversation must exist: it gives every alert turn its model and Hosted session. A disabled
        # binding opens no turn, so the owner can stop one whose conversation is gone or while Hosted is down.
        if command.enabled:
            NativeTurnGateway(composition, enabled=self.routines.enabled).read(
                principal, NativeConversationRead(conversation_id=command.conversation_id))
        template = control.policy.template
        if (template.tenant_id, template.team_id) != (self.tenant_id, self.team_id):
            raise Problem(403, "ALERT_BINDING_SCOPE", "the Agent belongs to another Team")
        binding_id = command.binding_id or secrets.token_hex(16)
        binding = AlertBinding(**{**command.model_dump(), "binding_id": binding_id}, tenant_id=template.tenant_id,
                               team_id=template.team_id, agent_id=agent_id, owner_oid=principal.oid,
                               approved_at=control.runtime._now())
        head_key, index_key = self.key("head", binding_id), self.key("index", "bindings")
        request = ControlRequest(
            request_id=self.key("publish", command.request_id),
            request_digest=material_digest({"owner": principal.oid, "agent": agent_id,
                                            "command": command.model_dump(mode="json")}),
            read_set=(head_key, version_key, index_key))
        # The authority rows live in the Agent's store, not the Team's, so they are read just before the write.
        self.routines._current(control, write=True)

        def changes(rows):
            head = _read(rows[head_key], AlertBindingHead)
            if head is not None and head.agent_id != agent_id:
                raise Problem(403, "ALERT_BINDING_SCOPE", "the alert binding belongs to another Agent")
            if (None if head is None else head.version_id) != command.expected_version_id:
                raise Problem(409, "ALERT_BINDING_CHANGED", "read the current binding version before changing it")
            if rows[version_key] is not None:
                raise Problem(409, "ALERT_BINDING_CONFLICT", "this binding version already exists")
            index = _read(rows[index_key], AlertIndex) or AlertIndex()
            head = (AlertBindingHead(binding_id=binding_id, agent_id=agent_id, version_id=command.request_id)
                    if head is None else head.model_copy(update={"version_id": command.request_id}))
            return ControlChanges(writes=(
                _write(version_key, binding, None), _write(head_key, head, rows[head_key]),
                _write(index_key, AlertIndex(binding_ids=tuple(sorted({*index.binding_ids, binding_id}))),
                       rows[index_key])), result={"binding_id": binding_id})

        self.store.transact(request, changes)
        saved = self._version(command.request_id)
        return self.view(self._head(saved.binding_id), saved)

    # --- Webhook side: no Hosted call before the reply. ---

    def admit(self, binding_id, claims):
        """The binding these verified token ``claims`` may post to, read before the body (ADR-0028 第 5 步). A malformed
        or missing binding ID, a disabled binding, an Agent no longer served and a sender the binding does not name all
        raise the same 403, so a token holder cannot tell bindings apart."""
        from .behavior_team_registry import resolve_agent_scope

        binding = None
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", binding_id):
            _, binding = self._current(binding_id)
        roles = claims.get("roles")
        azns = AZNS_APP_ID in (claims.get("appid"), claims.get("azp")) or claims["oid"] == self.settings.azns_oid
        sender = ("scp" not in claims and isinstance(roles, list) and WEBHOOK_ROLE in roles
                  and binding is not None and (claims["oid"] in binding.senders and not azns if binding.senders
                                               else claims["oid"] == self.settings.azns_oid))
        reason = "missing" if binding is None else "inactive" if not binding.enabled else "" if sender else "sender"
        if not reason:
            try:
                resolve_agent_scope(self.store, self.owner.config, binding.agent_id)
                return binding
            except Problem as error:
                if error.status not in {403, 410}:
                    raise
                reason = "agent"
        _LOG.warning("FA_ALERT_SOURCE_DENIED reason=%s", reason)
        raise Problem(403, "ALERT_SOURCE_DENIED", "this sender may not post to this alert binding")

    def accept(self, binding, alert):
        """An Azure Monitor notification for ``binding`` (``admit``): raises before saving anything when it does not
        cover the alert (403)."""
        essentials = alert.data.essentials
        if not binding.covers(essentials):
            raise Problem(403, "ALERT_SCOPE_DENIED", "the alert's resources are outside the binding's scopes")
        rid = native_alert_request_id(self.tenant_id, self.team_id, binding.agent_id, binding.binding_id,
                                      essentials.alertId, essentials.monitorCondition)
        return self._accept(binding, rid, _azure_delivery(alert, self._now()))

    def accept_event(self, binding, event):
        """A generic event for ``binding`` (ADR-0028 第 5 步). A new event is a Fired named by its ``id``; ``resolved``
        is the Resolved of the open event with its ``correlation_id`` (``_opened``), and is ignored, saving nothing, when
        there is none."""
        from .native_alert_event import event_delivery, resolved_delivery

        now = self._now()
        if not event.resolved:
            rid = native_alert_request_id(self.tenant_id, self.team_id, binding.agent_id, binding.binding_id,
                                          event.id, "Fired")
            return self._accept(binding, rid, event_delivery(event, now))
        opened = self._opened(binding.binding_id, event.correlation_id)
        if opened is None:
            return AlertAccepted(binding_id=binding.binding_id, outcome="ignored", request_id=native_alert_request_id(
                self.tenant_id, self.team_id, binding.agent_id, binding.binding_id, event.id, "Resolved")), False
        rid = native_alert_request_id(self.tenant_id, self.team_id, binding.agent_id, binding.binding_id,
                                      opened.alert_id, "Resolved")
        return self._accept(binding, rid, resolved_delivery(event, opened, rid, now))

    def _opened(self, binding_id, correlation_id):
        """The open event of ``correlation_id``: one of an open work, the newest that waits for the busy binding, its
        in-flight one, or the one its open watch follows, each with those its turn also looked into. One not resolved
        yet comes first: a matter can resolve and fire again within one turn's batch. Read before the save: an event
        that ends meanwhile records its Resolved late, as Azure's own Resolved can be."""
        if correlation_id is None:
            return None
        head = self._head(binding_id)
        rids = [self.work.waiting(binding_id, head.agent_id, subject_of({"event": {"correlation_id": correlation_id}})),
                *(item.request_id for item in reversed(head.since) if item.reason == "binding_busy")]
        watch = self._open_watch(binding_id)
        for lead in filter(None, (head.in_flight, None if watch is None else watch.fix_rid)):
            intent = self._intent(lead)
            rids += [lead, *(() if intent is None else self._looked(head, intent))]
        intents = [intent for rid in filter(None, rids) if (intent := self._intent(rid)) is not None
                   and intent.trigger_data.get("event", {}).get("correlation_id") == correlation_id]
        return next((intent for intent in intents
                     if self.store.read_record(self._resolved_key(head.agent_id, intent)) is None),
                    intents[0] if intents else None)

    def _looked(self, head, intent):
        """The RIDs of the other alerts ``intent``'s turn also looks into."""
        return [native_alert_request_id(self.tenant_id, self.team_id, head.agent_id, head.binding_id, item["alertId"],
                                        "Fired") for item in busy_with(intent.trigger_data)]

    def _open_watch(self, binding_id):
        watch = None if self.verify is None else _read(self.store.read_record(self.key("watch", binding_id)), AlertWatch)
        return watch if watch is not None and watch.state in {"proposed", "verifying"} else None

    def _accept(self, binding, rid, delivery):
        """Saves this notification's intent once and says what it became, and whether this call saved it."""
        saved, new = self._intent(rid), False
        if saved is None:
            saved, new = self._reserve(binding, rid, delivery)
        if saved.payload_sha256 != delivery.payload_sha256:
            raise Problem(409, "ALERT_CONFLICT", "this alert notification was already saved with other content")
        return AlertAccepted(binding_id=binding.binding_id, request_id=rid, outcome=saved.outcome), new

    def _reserve(self, binding, rid, delivery):
        """``binding``: the version that admitted this delivery; the write requires it to still be current.
        Returns the saved intent and whether this call wrote it (only that call sends right after the reply)."""
        binding_id = binding.binding_id
        head_key, intent_key = self.key("head", binding_id), self.key("intent", rid)
        watch_key = self.key("watch", binding_id) if self.verify is not None else None
        request = ControlRequest(request_id=self.key("reserve", rid), request_digest=delivery.payload_sha256,
                                 read_set=(head_key, intent_key) + ((watch_key,) if watch_key else ()))
        works = self.work.keys(binding_id, delivery)
        wrote = []

        def changes(rows):
            head = _read(rows[head_key], AlertBindingHead)
            if head.version_id != binding.request_id:
                raise Problem(503, "ALERT_UNCONFIRMED", "the binding changed while this alert was checked; send it again")
            if rows[intent_key] is not None:
                return ControlChanges(result={"request_id": rid})
            reached = self.work.seen(rows, binding_id, delivery)
            outcome = ("resolved" if delivery.condition == "Resolved" else "joined" if reached else
                       "binding_busy" if head.in_flight is not None else "dispatch")
            wrote.append(rid)
            intent = AlertIntent(
                request_id=rid, binding_id=binding_id, version_id=binding.request_id, alert_id=delivery.alert_id,
                monitor_condition=delivery.condition, fired_at=delivery.fired_at,
                payload_sha256=delivery.payload_sha256, outcome=outcome,
                trigger_data=delivery.trigger_data(_unopened_summary(head) if outcome == "dispatch" else None))
            if outcome == "dispatch":
                # The owner's list keeps its last entries; only the count since the last opened turn restarts.
                head = head.model_copy(update={"in_flight": rid, "unopened_count": 0})
            elif outcome != "joined":
                head = head.keep(AlertUnopened(
                    request_id=rid, alert_id=delivery.alert_id, alert_rule=delivery.title,
                    monitor_condition=delivery.condition, fired_at=delivery.fired_at, reason=outcome))
            writes = [_write(intent_key, intent, None), _write(head_key, head, rows[head_key]), *reached]
            watch = None if watch_key is None else _read(rows[watch_key], AlertWatch)
            seen = None if watch is None else _watch_seen(watch, delivery, self._now(), outcome == "dispatch")
            if seen is not None:
                writes.append(_write(watch_key, seen, rows[watch_key]))
            return ControlChanges(writes=tuple(writes), result={"request_id": rid})

        try:
            self.store.transact(request, changes, extra_read_set=works)
            saved = self._intent(rid)
        except Problem as error:
            if error.body["error"]["code"].startswith("ALERT_"):
                raise
            saved = None
        except Exception:
            saved = None
        if saved is None:
            # Not saved: 503 is one of the codes Azure Monitor retries (ADR-0018 §3).
            raise Problem(503, "ALERT_UNCONFIRMED", "the alert was not saved; send it again")
        return saved, bool(wrote)

    def dispatch_after_reply(self, rid):
        try:
            self.dispatch(rid)
        except Exception as error:
            code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
            _LOG.warning("FA_ALERT_DISPATCH_DEFERRED rid=%s code=%s", rid[:8], code)

    # --- Sending: the webhook right after its reply, and every clock tick for a binding's in-flight alert. ---

    def dispatch(self, rid):
        """Sends a saved ``dispatch`` intent at most once (Hosted ``rid:<RID>``) and returns its receipt status. A final
        receipt frees the binding; so does a refusal known to repeat, but only while Hosted holds nothing for the RID
        and before any send was attempted."""
        intent = self._intent(rid)
        if intent is None or intent.outcome != "dispatch":
            return None
        agent_id = self._version(intent.version_id).agent_id

        def refused(code, tell):
            if not tell or self.result_notice is None or self.result_notice.refused(intent, agent_id):
                self._settle(rid, refused=code, intent=intent)

        original = self._send(intent, refused)
        if original is None:
            return "unknown"
        if original.status not in FINAL:
            if self.result_notice is not None and self.verify is not None:
                # ADR-0023 「告警事實訊息」: once per alert while its turn runs (its own row); it never raises.
                self.result_notice.facts(intent, agent_id, original)
        elif self.result_notice is None:
            self._settle(rid)
        elif self.work.on and original.outcome is not None and self.work.room(intent.binding_id):
            # ADR-0029: a turn that says how it left its work opens one; a turn of an older Hosted keeps the watch.
            last, cards = self.result_notice.last(original), self.result_notice.cards(original)
            if last is not None and self.result_notice.alert_ended(intent, original, going_on(last, cards, self._now())):
                self._settle(rid, intent=intent, ended=(last, cards))
        # A result still owed to Teams keeps the binding busy, so the next tick drives its retry (ADR-0020 補充).
        elif self._watch_ended(intent, original) and self.result_notice.alert_ended(intent, original):
            self._settle(rid)
        return original.status

    def _send(self, intent, refused):
        """Sends ``intent``'s turn at most once (Hosted ``rid:<RID>``); its receipt. A refusal every resend would meet
        calls ``refused(code, tell)`` (``tell``: an alert that never reached the assistant, which its owner is told); it is
        raised, except a receipt Hosted can no longer read (None)."""
        from .behavior_native_responses_api import submit_native_turn
        from .behavior_native_turn_api import NativeTurnGateway
        from .behavior_team_registry import resolve_agent_scope
        from .native_agent_api import NativeAgentRelayGateway

        rid, binding = intent.request_id, self._version(intent.version_id)

        def current():
            try:
                self.routines._current(control, write=True)
            except Problem as error:
                # Only a 403 says the authority is gone; a read failure or conflict (5xx, 412) is retried next tick.
                if error.status != 403:
                    raise
                raise _AuthorityRefused(error.status, error.body["error"]["code"], "the owner's authority is gone") from None
            if self._superseded(intent):
                raise _AuthorityRefused(403, "NATIVE_ROUTINE_INACTIVE", "the alert binding changed after this alert")

        scope = resolve_agent_scope(self.store, self.owner.config, binding.agent_id)
        composition, raw_client = NativeAgentRelayGateway(self.owner, enabled=self.routines.enabled)._client(
            scope, prepared=False)
        control = composition.runtime.work_policy
        client = self.routines._session_now(composition, raw_client, binding.agent_id, current, rid, "ALERT_UNCONFIRMED")
        try:
            original = self.routines._original(client, rid)
        except Problem as error:
            if not (error.status == 409 and error.body["error"].get("receipt_undecodable") is True):
                raise
            # Only Hosted's dead-receipt mark: an accepted receipt whose material no longer matches its digests, which
            # every Hosted start path decodes first, so it never ran and never will. Any other 409 may be a live turn.
            _LOG.warning("FA_ALERT_UNREADABLE_SETTLED rid=%s", rid[:8])
            refused("NATIVE_STATE_INVALID", False)
            return None
        if original is None or original.status == "accepted":
            try:
                current()
                conversation = None if intent.round is None else NativeTurnGateway._invoke(
                    client, NativeConversationRead(conversation_id=intent.conversation_id))[0]
                submission = self._submission(rid, lambda: self._first_submission(
                    intent, binding, composition, control, client, current, conversation))
            except Problem as error:
                if original is None and _closing(error):
                    refused(error.body["error"]["code"], not isinstance(error, _AuthorityRefused))
                raise
            try:
                original, _ = submit_native_turn(
                    composition, client, submission.command,
                    submission.capture if original is None else original.capture,
                    routine=submission.routine, original=original, before_send=current, conversation=conversation)
            except Problem as error:
                # Hosted refuses trigger data it could not read back, only when it has no rid:<RID> (``not_dispatched``);
                # the saved submission is create-only, so every resend would be refused the same way.
                if (original is None and (error.status, error.body["error"]["code"]) == (422, "NATIVE_ROUTINE_INVALID")
                        and error.body["error"].get("not_dispatched") is True):
                    refused("NATIVE_ROUTINE_INVALID", False)
                raise
        NativeTurnGateway._accounted(control, (original, None), composition)
        return original

    def _superseded(self, intent):
        """Whether the owner's binding no longer permits ``intent``'s turn: disabled, or changed after the alert. A round
        carries none of the binding's text (``ROUND_CONTENT``, in its work's own conversation), so only disabling the
        binding stops one."""
        head, active = self._current(intent.binding_id)
        return not active.enabled or intent.round is None and head.version_id != intent.version_id

    def _submission(self, rid, build):
        """The alert's saved first submission; ``build`` runs only when none is saved. Two concurrent first sends save
        one: the second call replays the same request, writes nothing and reads the winner back."""
        key = self.key("send", rid)
        saved = _read(self.store.read_record(key), AlertSend)
        if saved is None:
            value = AlertSend(submission=build())
            self.store.transact(
                ControlRequest(request_id=self.key("send-request", rid), request_digest=material_digest({"rid": rid}),
                               read_set=(key,)),
                lambda rows: ControlChanges(writes=() if rows[key] is not None else (_write(key, value, None),),
                                            result={"request_id": rid}))
            saved = _read(self.store.read_record(key), AlertSend)
        return saved.submission

    @staticmethod
    def _first_submission(intent, binding, composition, control, client, current, conversation):
        """Model and settings from the approval conversation; the turn opens its own conversation (ADR-0018 §2): on
        the Responses lane a platform conversation the API opens now, as a 2026-10-23..12-01 routine run did;
        otherwise the ID Hosted gives a command without one, derived from the RID. A round goes on in its work's own
        ``conversation``, with that one's settings, as an executor turn does."""
        from .behavior_native_capture import resolve_routine_capture
        from .behavior_native_responses_api import open_conversation, platform_client, turn_profile
        from .behavior_native_turn_api import NativeTurnGateway
        from .native_responses_wire import NATIVE_RESPONSES_PROFILE

        rid = intent.request_id
        home = conversation or NativeTurnGateway._invoke(
            client, NativeConversationRead(conversation_id=binding.conversation_id))[0]
        command = NativeAgentCommand(request_id=rid, conversation_id=intent.conversation_id, model=home.capture.model.id,
                                     content=binding.content if conversation is None else ROUND_CONTENT)
        capture = resolve_routine_capture(
            control, composition.assistant.authority, command.model_copy(
                update={"conversation_id": home.conversation_id}), conversation=home, authorize=current,
            current_skills=conversation is None)
        profile = turn_profile(capture, conversation=conversation)
        conversation_id = intent.conversation_id or (open_conversation(platform_client(composition, client), before_send=current)
                           if profile == NATIVE_RESPONSES_PROFILE else _alert_conversation(control, rid))
        origin = NativeRoutineOrigin(
            tenant_id=binding.tenant_id, team_id=binding.team_id, owner_oid=binding.owner_oid,
            agent_id=binding.agent_id, conversation_id=conversation_id,
            occurrence=RoutineOccurrence(
                routine_id=binding.binding_id, approved_version=binding.request_id, time_zone="UTC",
                scheduled_for=intent.fired_at, definition_sha256=binding.sha256),
            content_sha256=hashlib.sha256(command.content.encode("utf-8")).hexdigest(),
            trigger_data=stable_trigger_data(intent.trigger_data), alert=NativeAlertOccurrence(
                binding_id=binding.binding_id, alert_id=intent.alert_id, monitor_condition=intent.monitor_condition,
                round=intent.round))
        return NativeRoutineSubmit(command=command, capture=capture, routine=origin, state_profile=profile)

    def _settle(self, rid, *, refused=None, intent=None, ended=None):
        """Frees the binding from this alert; a refusal before sending is also kept in the unopened list. ``ended``: its
        turn's last receipt and cards, which open its work. In the same write the alerts that found the binding busy
        join that work, or the oldest gets the binding, as its owner has it now, and its turn looks into the others too
        (ADR-0029 §2); those a refused alert was to look into wait with them again."""
        intent = intent or self._intent(rid)
        head_key = self.key("head", intent.binding_id)
        head = self._head(intent.binding_id)
        busy = [item.request_id for item in head.since if item.reason == "binding_busy"]
        looked = self._looked(head, intent)
        resolved = {item: self._resolved_key(head.agent_id, self._intent(item)) for item in (rid, *looked, *busy)}
        extra = {*resolved.values(), *(self.key("intent", item) for item in resolved)}
        if ended is not None:
            extra |= {self.work.open_key(intent.binding_id), self.work.key(rid)}
        request = ControlRequest(request_id=self.key("settle", rid), request_digest=material_digest({"rid": rid}),
                                 read_set=(head_key,))

        def changes(rows):
            head = _read(rows[head_key], AlertBindingHead)
            # Already settled by a concurrent send of the same alert.
            if head.in_flight != rid:
                return ControlChanges(result={"request_id": rid})
            if [item.request_id for item in head.since if item.reason == "binding_busy"] != busy:
                raise Problem(503, "ALERT_UNCONFIRMED", "another alert came while this one ended")
            saved = {item: _read(rows[self.key("intent", item)], AlertIntent) for item in resolved}
            over = resolved_times(saved, {item: _read(rows[key], AlertIntent) for item, key in resolved.items()})
            waiting, writes = busy if refused is None else [*looked, *busy], []
            dropped = head.unopened_count - len(head.since)
            head = head.model_copy(update={"in_flight": None})
            if ended is not None:
                joined, writes = self.work.opened(rows, [saved[item] for item in (rid, *looked)],
                                                  [saved[item] for item in busy], over, *ended)
                waiting = [item for item in busy if item not in joined]
                head = head.without(joined)
            if refused is not None:
                head = head.keep(AlertUnopened(
                    request_id=rid, alert_id=intent.alert_id,
                    alert_rule=alert_facts(intent.trigger_data).get("alertRule", ""),
                    monitor_condition=intent.monitor_condition, fired_at=intent.fired_at, reason="refused",
                    code=refused))
            if waiting:
                first, *others = waiting
                first_key = self.key("intent", first)
                next_ = saved[first].model_copy(update={
                    "outcome": "dispatch", "version_id": head.version_id, "trigger_data": _with_busy(
                        saved[first].trigger_data, over[first], [(saved[item], over[item]) for item in others], dropped)})
                writes.append(_write(first_key, next_, rows[first_key]))
                head = head.without({first, *self._looked(head, next_)}).model_copy(
                    update={"in_flight": first, "unopened_count": 0})
            return ControlChanges(writes=(_write(head_key, head, rows[head_key]), *writes), result={"request_id": rid})

        self.store.transact(request, changes, extra_read_set=tuple(sorted(extra)))

    def tick(self, note, deadline, clock=monotonic):
        """The routine clock's pass over every binding's in-flight alert, watch and works; one failure never blocks
        another."""
        index = _read(self.store.read_record(self.key("index", "bindings")), AlertIndex) or AlertIndex()
        for binding_id in index.binding_ids:
            if clock() >= deadline:
                return
            try:
                head = self._head(binding_id)
            except Exception as error:
                code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
                note(("alert", binding_id), code, "FA_ALERT_CLOCK_REFUSED binding=%s code=%s", binding_id[:8], code)
                continue
            if self.verify is not None:
                self._watch_due(binding_id, head.agent_id)
            if head.in_flight is None:
                self._stalled.pop(("binding", binding_id), None)
            else:
                self.paced("binding", binding_id, head.in_flight, self.dispatch, note, clock)
            for work_id in self.work.due(binding_id):
                if clock() >= deadline:
                    return
                self.paced("work", work_id, work_id, self.work.step, note, clock)

    def paced(self, name, identity, rid, run, note, clock):
        """``run(rid)`` for the clock's binding or work ``identity``. One that keeps failing is tried less and less often
        (``_stalled``), so it does not keep reading the same RID from Hosted every minute."""
        key = (name, identity)
        stalled = self._stalled.get(key)
        if stalled is not None and stalled[0] != rid:
            # A new alert holds the binding: its first try is not owed the old RID's wait.
            del self._stalled[key]
            stalled = None
        if stalled is not None and clock() < stalled[2]:
            return
        started, noted = clock(), ("alert" if name == "binding" else name, identity)
        try:
            status = run(rid)
        except Exception as error:
            code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
            note(noted, code, "FA_ALERT_CLOCK_REFUSED " + name + "=%s code=%s", identity[:8], code)
            failures = 1 if stalled is None else stalled[1] + 1
            wait = 0 if failures == 1 else min(self.settings.retry_cap_seconds, RETRY_STEP_SECONDS * 2 ** (failures - 2))
            self._stalled[key] = (rid, failures, started + wait - RETRY_SLACK_SECONDS)
            if wait:
                _LOG.warning("FA_ALERT_CLOCK_BACKOFF " + name + "=%s failures=%d next_in=%d", identity[:8], failures, wait)
            return
        self._stalled.pop(key, None)
        note(noted, status, "FA_ALERT_CLOCK_DISPATCH " + name + "=%s rid=%s status=%s", identity[:8], rid[:8], status,
             settled=status in FINAL)

    # --- ADR-0023: the incident after the alert turn: proposal, approved fix, watch, close-out ---

    def _resolved_key(self, agent_id, intent):
        return self.key("intent", native_alert_request_id(
            self.tenant_id, self.team_id, agent_id, intent.binding_id, intent.alert_id, "Resolved"))

    def _others_resolved(self, intent):
        """Whether the source resolved every other alert ``intent``'s turn also looked into; no, when some are known by
        count only."""
        unnamed = busy_left(intent.trigger_data)
        if unnamed or not busy_with(intent.trigger_data):
            return not unnamed
        head = self._head(intent.binding_id)
        looked = {rid: self._intent(rid) for rid in (intent.request_id, *self._looked(head, intent))}
        ends = {rid: _read(self.store.read_record(self._resolved_key(head.agent_id, item)), AlertIntent)
                for rid, item in looked.items()}
        return None not in resolved_times(looked, ends).values()

    def _whole(self, watch):
        """``watch``, which records its first alert's Resolved, as not resolved while another alert its turn looked into
        still fires."""
        intent = None if watch.resolved_at is None else self._intent(watch.fix_rid)
        return watch if intent is None or self._others_resolved(intent) else watch.model_copy(update={"resolved_at": None})

    def _watch_ended(self, intent, receipt):
        """Whether the ended alert turn's result is readable: False while a continuation still owns it, so the clock
        tries again. ADR-0028: a turn that raised detached approval cards makes them the binding's next incident
        (``_cards_raised``); one with none opens nothing (step 3: the reply is never read). Another fix's verifying or
        acting incident is never replaced, nor one of another matter whose cards still wait for the owner: these cards
        then have no incident, and each one's own result tells the owner."""
        if self.verify is None:
            return True
        cards = self.result_notice.cards(receipt) if self._executor() is not None else ()
        if cards is None:
            return False
        if not cards:
            return True
        current = _read(self.store.read_record(self.key("watch", intent.binding_id)), AlertWatch)
        if current is not None and current.fix_rid != intent.request_id and (
                current.state == "verifying" or self._acting(current)
                or current.state == "proposed" and not self._same_matter(current, intent)):
            return True
        if not self._close_replaced(current, intent.request_id):
            self._cards_raised(intent, receipt, cards)
        return True

    def _same_matter(self, watch, intent):
        older = self._intent(watch.fix_rid)
        return older is None or subject_of(older.trigger_data) == subject_of(intent.trigger_data)

    # --- ADR-0028 step 2: an incident follows its detached cards' records ---

    def _executor(self):
        hitl = self.hitl()
        return None if hitl is None else hitl.detached_executor

    def _acting(self, watch):
        """Whether ``watch`` waits on cards of which one ran, runs or may have: it is not replaced, like a verifying
        one, and ``_cards_due`` moves it."""
        executor = self._executor()
        return (watch.state == "proposed" and executor is not None
                and any(executor.fate(pid) in ACTED | {"running"} for pid in watch.cards))

    def _incident(self, watch):
        """ADR-0028 step 2b: every card of ``watch``'s incident, each with the card whose executor turn raised it (None:
        the alert turn's own), and each card's fate as read once here: a card is looked under only after its fate says
        it carried its call (Hosted raises nothing before), so a card raised later is found at the next read and never
        ends the incident under it. ``_acting`` and ``_close_replaced`` keep reading ``watch.cards``: a card raised
        under one means that one acted."""
        executor, parents, fates = self._executor(), dict.fromkeys(watch.cards), {}
        todo = list(watch.cards) if executor is not None else []
        while todo:
            pid = todo.pop(0)
            fates[pid] = executor.fate(pid)
            if fates[pid] in ACTED | {"running"}:
                for card in executor.raised(pid):
                    if card not in parents:
                        parents[card] = pid
                        todo.append(card)
        return parents, fates

    def _close_replaced(self, current, rid):
        """Alert ``rid``'s turn is about to replace ``current``, an older incident still waiting on its cards: those
        close first. True: a call landed before its card
        closed, so ``current`` is kept, as ``_cards_due`` keeps an incident whose call lands while it closes."""
        if current is not None and current.state == "proposed" and current.fix_rid != rid:
            for pid in current.cards:
                self.hitl().end_detached(pid)
            return self._acting(current)
        return False

    def _cards_raised(self, intent, receipt, cards):
        """The binding's watch becomes this alert's incident, waiting on ``cards`` (待批准)."""
        rid, now = intent.request_id, self._now()
        resolved_key = self._resolved_key(receipt.agent_id, intent)
        essentials = intent.trigger_data.get("essentials", {})

        def update(watch, rows):
            if watch is not None and (watch.fix_rid == rid or watch.state == "verifying"):
                return watch
            return AlertWatch(
                binding_id=intent.binding_id, fix_rid=rid, alert_id=intent.alert_id, alert_rule=rule_of(essentials),
                essentials=alert_facts(intent.trigger_data), context=intent.trigger_data.get("alertContext", "") if isinstance(
                    intent.trigger_data.get("alertContext"), str) else "", started_at=now,
                resolved_at=now if rows[resolved_key] is not None else None, state="proposed", cards=cards)

        watch = self._watch_change(intent.binding_id, "watch-carded", rid, update, (resolved_key,))
        _LOG.warning("FA_ALERT_WATCH binding=%s rid=%s state=%s cards=%d", intent.binding_id[:8], rid[:8],
                     watch.state, len(cards))
        return watch

    def _cards_due(self, watch):
        """The clock's read of a waiting incident's cards (no polling of its own): where ``card_step`` sends it.
        Leaving 待批准 closes every card of the incident first, then reads them again, so a call that got in between
        is never ended under; a crash anywhere is derived again from the records at the next tick."""
        hitl, executor = self.hitl(), self._executor()
        if executor is None:
            return watch
        resolved = self._whole(watch).resolved_at is not None
        parents, fates = self._incident(watch)
        # Cards one turn raised are alternatives: once one ran or runs, the others close (step 2b).
        for pid, parent in parents.items():
            if fates[pid] not in ACTED | {"running"} and any(
                    fates[other] in ACTED | {"running"} for other, of in parents.items() if of == parent):
                hitl.end_detached(pid)
                fates[pid] = executor.fate(pid)
        step = card_step(list(fates.values()), resolved)
        if step == "proposed":
            return watch
        for pid in parents:
            hitl.end_detached(pid)
        fates = {pid: executor.fate(pid) for pid in parents}
        if card_step(list(fates.values()), resolved) != step:
            return watch
        now, due = self._now(), watch
        action = card_action([(command.action, unsure) for command, unsure in self._ran(fates)])
        update = {"state": step, "action": action, "reason": CARD_REASONS.get(step, ""), "deadline": None}
        if step == "verifying":
            update.update(started_at=now, deadline=now + timedelta(minutes=self.verify.window_minutes))

        def moved(current, rows):
            if current is None or (current.fix_rid, current.state) != (due.fix_rid, "proposed"):
                return current
            return current.model_copy(update=update)

        watch = self._watch_change(watch.binding_id, "watch-cards", material_digest(
            {"fix": due.fix_rid, "step": step}), moved)
        _LOG.warning("FA_ALERT_WATCH binding=%s rid=%s state=%s from=cards", watch.binding_id[:8],
                     watch.fix_rid[:8], watch.state)
        return watch

    def _ran(self, fates):
        """``(command, whether it may not have run)`` of the cards of ``fates`` that ran or may have, in their order."""
        hitl = self.hitl()
        return [(hitl.card_command(pid), fate == "uncertain")
                for pid, fate in fates.items() if fate in ACTED]

    def _card_watch(self, pid):
        """The watch of detached card ``pid``'s alert incident; None for a card of no incident (a scheduled turn's, or
        one whose incident a newer alert replaced and closed)."""
        if self.verify is None:
            return None
        index = _read(self.store.read_record(self.key("index", "bindings")), AlertIndex) or AlertIndex()
        for binding_id in index.binding_ids:
            watch = _read(self.store.read_record(self.key("watch", binding_id)), AlertWatch)
            if watch is not None and watch.cards and pid in self._incident(watch)[0]:
                return watch
        return None

    def card_ended(self, pid):
        """``DetachedExecutor.ended``: whether detached card ``pid``'s alert incident has ended, so its allow opens no
        executor turn: it no longer waits on its cards, or Azure Monitor resolved it."""
        watch = self._card_watch(pid)
        if watch is None:
            return self.verify is not None and self._unwatched_ended(pid)
        return watch.state != "proposed" or self._whole(watch).resolved_at is not None

    def card_named(self, pid):
        """``DetachedExecutor.named``; from FA's own records, so it never wakes the assistant's computer."""
        intent = self._intent(self._executor().origin(pid))
        if intent is None:
            return ""
        rule, total = _named(alert_facts(intent.trigger_data))[0], 1 + len(busy_with(intent.trigger_data)) + busy_left(
            intent.trigger_data)
        return f"告警「{rule}」" + (f"等 {total} 則：" if total > 1 else "：")

    def _unwatched_ended(self, pid):
        """The same for a card without an incident, because cards of another matter held the binding's one watch when
        its turn ended (``_watch_ended``): its alerts were resolved, or an alternative its turn raised ran or runs. A card
        of an ``AlertWork`` is that work's to close."""
        executor, call = self._executor(), self.hitl().card_command(pid).action.call
        rid = executor.origin(pid)
        intent = self._intent(rid)
        if (intent is None or intent.round is not None or self._head(intent.binding_id).in_flight == rid
                or self.work.load(rid) is not None):
            return False
        turn = NativeHitlTurn(agent_id=call.agent_id, conversation_id=call.conversation_id, request_id=call.request_id)
        resolved = self.store.read_record(self._resolved_key(call.agent_id, intent)) is not None
        return resolved and self._others_resolved(intent) or any(
            executor.fate(other) in ACTED | {"running"}
            for other in self.hitl().detached_cards(self.tenant_id, self.team_id, turn) if other != pid)

    def card_followed(self, pid, call):
        """``DetachedExecutor.followed``: whether the alert of card ``pid``, which ``call`` raised, has an incident, or
        is sure to get one when its turn, still in flight, ends (no other is open); and the close-out can reach the
        owner."""
        if self._card_watch(pid) is None:
            intent = None if self.verify is None else self._intent(call.request_id)
            if (intent is None or self._head(intent.binding_id).in_flight != intent.request_id
                    or self._open_watch(intent.binding_id) is not None):
                return False
        return self.result_notice.reaches(call.agent_id)

    def _watch_change(self, binding_id, kind, identity, update, read_set=()):
        """One CAS on the binding's watch under its own request (``kind``, ``identity``), so a replay changes nothing:
        ``update(watch, rows)`` returns the new watch, or the same one to leave it. Returns the watch as saved."""
        watch_key = self.key("watch", binding_id)
        request = ControlRequest(request_id=self.key(kind, identity),
                                 request_digest=material_digest({"kind": kind, "identity": identity}),
                                 read_set=(watch_key, *read_set))

        def changes(rows):
            watch = _read(rows[watch_key], AlertWatch)
            updated = update(watch, rows)
            if updated == watch:
                return ControlChanges(result={"request_id": identity})
            return ControlChanges(writes=(_write(watch_key, updated, rows[watch_key]),), result={"request_id": identity})

        self.store.transact(request, changes)
        return _read(self.store.read_record(watch_key), AlertWatch)

    def _watch_due(self, binding_id, agent_id):
        """The clock's pass over a binding's watch: move one waiting on cards (``_cards_due``), close a proposal saved
        before ADR-0028 step 2 once past its deadline, close a verifying watch as Azure Monitor left it (``closing``),
        and send a close-out nothing else carries (``AlertWatch.standalone``) once. Never raises."""
        try:
            watch = _read(self.store.read_record(self.key("watch", binding_id)), AlertWatch)
            if watch is not None and watch.state == "proposed" and watch.cards:
                watch = self._cards_due(watch)
            # Only a text proposal saved before ADR-0028 step 2 has a deadline while proposed; one waiting on cards
            # never does, and ends by ``_cards_due``.
            if (watch is not None and watch.state == "proposed" and watch.deadline is not None
                    and self._now() >= watch.deadline):
                due = watch
                minutes = int((due.deadline - due.started_at).total_seconds() // 60)
                # A tap's follow-up turn is no longer followed, so whether it changed anything is unknown.
                update = ({"state": "escalated", "reason": "按了建議，但之後的回合不再追蹤，不確定有沒有改動"}
                          if due.followup_rid is not None else {"state": "expired", "reason": f"{minutes} 分鐘內沒有批准"})

                def expire(current, rows):
                    if current is None or (current.fix_rid, current.state, current.deadline) != (
                            due.fix_rid, "proposed", due.deadline):
                        return current
                    return current.model_copy(update=update)

                watch = self._watch_change(binding_id, "watch-expire", material_digest(
                    {"fix": due.fix_rid, "deadline": due.deadline.isoformat()}), expire)
            whole = None if watch is None else self._whole(watch)
            if watch is not None and closing(whole, self._now()) != whole:
                now, started = self._now(), watch.started_at

                def close(current, rows):
                    if current is None or (current.state, current.started_at) != ("verifying", started):
                        return current
                    return closing(current if whole is watch else current.model_copy(update={"resolved_at": None}), now)

                watch = self._watch_change(binding_id, "watch-close", material_digest(
                    {"fix": watch.fix_rid, "started_at": started.isoformat()}), close)
                _LOG.warning("FA_ALERT_WATCH binding=%s rid=%s state=%s", binding_id[:8], watch.fix_rid[:8], watch.state)
            if watch is not None and watch.standalone and self.result_notice.close_out(
                    self._whole(watch), agent_id, lambda: self._ran(self._incident(watch)[1])):
                told = watch

                def notified(current, rows):
                    if current is None or (current.fix_rid, current.state, current.notified) != (
                            told.fix_rid, told.state, False):
                        return current
                    return current.model_copy(update={"notified": True})

                self._watch_change(binding_id, "watch-notified", material_digest(
                    {"fix": told.fix_rid, "state": told.state}), notified)
        except Exception as error:
            code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
            _LOG.warning("FA_ALERT_WATCH_TICK_REFUSED binding=%s code=%s", binding_id[:8], code)

    # --- Hosted's /routine/check for an alert turn ---

    def check(self, control, agent_id, command):
        intent = self._intent(command.request_id)
        if intent is None or intent.outcome != "dispatch":
            raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the original registered occurrence is required")
        binding = self._version(intent.version_id)
        sent = _read(self.store.read_record(self.key("send", command.request_id)), AlertSend)
        origin = None if sent is None else sent.submission.routine
        if (origin is None or binding.agent_id != agent_id or origin.agent_id != agent_id
                or (origin.conversation_id, origin.occurrence.definition_sha256) != (
                    command.conversation_id, command.definition_sha256)):
            raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the alert turn differs from its saved submission")
        if self._superseded(intent):
            raise Problem(403, "NATIVE_ROUTINE_INACTIVE", "the alert binding changed after this alert")
        self.routines._current(control, write=True)
        return NativeRoutineCurrent(**command.model_dump())


def install_alert_routes(app, composition, routines, settings, clock):
    """Called only when ``alert_ingress_settings`` is on; the API clock (``clock``) re-sends what the reply did not."""
    from .behavior_api import _body, _principal_dependency, _response
    from .native_result_event import install_alert_result_notice

    service = NativeAlertService(routines, settings)
    install_alert_result_notice(service, app, composition)
    clock.alerts = service
    service.hitl = lambda: getattr(app.state, "native_hitl", None)
    service.work.questions = lambda: getattr(app.state, "question_notices", None)
    tokens = composition.verifier.tokens
    identity = _principal_dependency(composition.verifier)

    def webhook_claims(request: Request):
        if len(request.headers.getlist("authorization")) != 1:
            raise Problem(401, "ALERT_UNAUTHENTICATED", "one authorization header is required")
        return tokens.verified_claims(request, audience=settings.audience)

    def refused(error):
        # The app's handler folds unknown codes into generic ones; the alert codes say what Azure or the owner hit.
        code = error.body["error"]["code"]
        if not code.startswith("ALERT_"):
            raise error
        return JSONResponse(error.body, status_code=error.status, headers={"Cache-Control": "no-store"})

    @app.post(WEBHOOK_PREFIX + "{binding_id}")
    async def receive(request: Request, binding_id: str, background: BackgroundTasks):
        from .native_alert_event import GenericEvent

        try:
            # ADR-0028 第 5 步: token, binding, sender, and only then the body.
            claims = await run_in_threadpool(webhook_claims, request)
            binding = await run_in_threadpool(service.admit, binding_id, claims)
            if binding.senders:
                event = await _body(request, GenericEvent, max_body_bytes=MAX_ALERT_BYTES)
                accepted, new = await run_in_threadpool(service.accept_event, binding, event)
            else:
                alert = await _body(request, CommonAlert, max_body_bytes=MAX_ALERT_BYTES)
                accepted, new = await run_in_threadpool(service.accept, binding, alert)
        except Problem as error:
            return refused(error)
        # Only the call that saved it sends; a resend reads back the receipt and the clock retries what failed.
        if new and accepted.outcome == "dispatch":
            background.add_task(run_in_threadpool, service.dispatch_after_reply, accepted.request_id)
        response = _response(accepted)
        response.status_code = 202
        return response

    prefix = "/alerts/v1/agents/{agent_id}/bindings"

    @app.post(prefix)
    async def publish(request: Request, agent_id: str, principal=Depends(identity)):
        command = await _body(request, AlertBindingChange, max_body_bytes=24 * 1024)
        try:
            return _response(await run_in_threadpool(service.publish, principal, agent_id, command))
        except Problem as error:
            return refused(error)

    @app.get(prefix)
    async def listing(agent_id: str, principal=Depends(identity)):
        try:
            return _response(await run_in_threadpool(service.list, principal, agent_id), max_bytes=MAX_LIST_BYTES)
        except Problem as error:
            return refused(error)

    @app.get(prefix + "/{binding_id}")
    async def read(agent_id: str, binding_id: str, principal=Depends(identity)):
        try:
            return _response(await run_in_threadpool(service.read, principal, agent_id, binding_id))
        except Problem as error:
            return refused(error)

    return service
