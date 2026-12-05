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
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID

from fastapi import BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, JsonValue, field_validator
from starlette.concurrency import run_in_threadpool

from .behavior_native_turn_wire import NativeAgentCommand, NativeConversationRead, NativeRoutineSubmit, material_digest
from .behavior_operations import control_key
from .behavior_routine_wire import RoutineOccurrence
from .behavior_store import ControlChanges, ControlRequest, ControlWrite
from .behavior_wire import Digest, Identifier, WireModel
from .config import validate_api_audience
from .errors import Problem
from .native_routine_auth import routine_clock_enabled
from .native_routine_wire import NativeAlertOccurrence, NativeRoutineCurrent, NativeRoutineOrigin, native_alert_request_id

ENV, AUDIENCE_ENV, AZNS_OID_ENV = "FA_ALERT_INGRESS", "FA_ALERT_AUDIENCE", "FA_ALERT_AZNS_OID"
RETRY_CAP_ENV = "FA_ALERT_RETRY_BACKOFF_MAX_SECONDS"
WEBHOOK_ROLE = "ActionGroupsSecureWebhook"
WEBHOOK_PREFIX = "/alerts/v1/bindings/"
# A log alert's payload is at most 256 KB (Azure Monitor docs, ADR-0018 §5).
MAX_ALERT_BYTES = 320 * 1024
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
    azns_oid: str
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
    """None while off. On: the audience app's identifier URI and this tenant's AZNS AAD Webhook object ID."""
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
    audience, oid = environ.get(AUDIENCE_ENV, ""), environ.get(AZNS_OID_ENV, "")
    try:
        validate_api_audience(audience)
        if str(UUID(oid)) != oid:
            raise ValueError
    except ValueError:
        raise Problem(503, "ALERT_INGRESS_DISABLED",
                      "FA_ALERT_AUDIENCE (api://<appId>) and FA_ALERT_AZNS_OID (canonical UUID) are required") from None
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
    """The owner's request. No ``binding_id`` creates a binding with a random one; with it, a new version."""
    request_id: Identifier
    binding_id: Identifier | None = None
    expected_version_id: Identifier | None = None
    conversation_id: Identifier
    content: str
    scopes: Annotated[tuple[str, ...], Field(min_length=1, max_length=10)]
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
    one summarises."""
    kind: Literal["native_alert_binding_head"] = "native_alert_binding_head"
    binding_id: Identifier
    agent_id: Identifier
    version_id: Identifier
    in_flight: Identifier | None = None
    unopened_count: int = 0
    unopened: Annotated[tuple[AlertUnopened, ...], Field(max_length=UNOPENED_KEPT)] = ()

    def keep(self, item):
        return self.model_copy(update={"unopened_count": self.unopened_count + 1,
                                       "unopened": (*self.unopened, item)[-UNOPENED_KEPT:]})


class AlertIntent(WireModel):
    """Create-only, one per RID. Only ``dispatch`` is ever sent; the other outcomes are a record, never a turn."""
    kind: Literal["native_alert_intent"] = "native_alert_intent"
    request_id: Identifier
    binding_id: Identifier
    version_id: Identifier
    alert_id: str
    monitor_condition: Literal["Fired", "Resolved"]
    fired_at: datetime
    payload_sha256: Digest
    trigger_data: dict[str, JsonValue]
    outcome: Literal["dispatch", "binding_busy", "resolved"]


class AlertSend(WireModel):
    """Create-only, written once before the alert's first send: every later send repeats exactly this submission, so
    a model change in the approval conversation or a second Responses conversation can never alter the RID's bytes."""
    kind: Literal["native_alert_send"] = "native_alert_send"
    submission: NativeRoutineSubmit


class AlertIndex(WireModel):
    kind: Literal["native_alert_index"] = "native_alert_index"
    binding_ids: tuple[Identifier, ...] = ()


class AlertAccepted(WireModel):
    purpose: Literal["alert-intent-saved-not-turn-result"] = "alert-intent-saved-not-turn-result"
    binding_id: Identifier
    request_id: Identifier
    outcome: Literal["dispatch", "binding_busy", "resolved"]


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
        _with_context(data, alert.data.alertContext)
    return data


def _with_context(data, context):
    """Adds Azure's alertContext as its JSON text, or the excerpt of it that fits the bound."""
    raw = json.dumps(context, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if _size({**data, "alertContext": raw}) <= TRIGGER_DATA_BYTES:
        data["alertContext"] = raw
        return
    room = TRIGGER_DATA_BYTES - _size({**data, "alertContextExcerpt": ""}) - 16
    excerpt = raw.encode("utf-8")[:max(room, 0)].decode("utf-8", "ignore")
    while excerpt and _size({**data, "alertContextExcerpt": excerpt}) > TRIGGER_DATA_BYTES:
        excerpt = excerpt[:-64]
    # No room left: an empty excerpt key alone could pass the bound the routine origin refuses on every send.
    if excerpt:
        data["alertContextExcerpt"] = excerpt


def stable_trigger_data(data):
    """An intent's data in ``alert_trigger_data``'s current form; one saved before 2026-12-04 kept Azure's alertContext
    as JSON and ``alertRuleId: null``, which Hosted now refuses (ADR-0018 實作). Current data comes back unchanged."""
    stable = {key: value for key, value in data.items() if key != "alertContext"}
    stable["essentials"] = {key: value for key, value in data["essentials"].items() if value is not None}
    context = data.get("alertContext")
    if isinstance(context, str):
        stable["alertContext"] = context
    elif context is not None:
        _with_context(stable, context)
    return stable


def _unopened_summary(head):
    if not head.unopened_count:
        return None
    return {"count": head.unopened_count, "recent": [
        {"alertId": item.alert_id, "alertRule": _clip(item.alert_rule, 100), "monitorCondition": item.monitor_condition,
         "firedDateTime": item.fired_at.isoformat(), "reason": item.reason}
        for item in head.unopened[-min(head.unopened_count, 5):]]}


# Refusals before the first send that the next tick would meet again; only these (and the binding's own authority
# check) close an alert. Anything else, or anything once a send may have reached Hosted, keeps the binding busy.
_CLOSING = frozenset({"NATIVE_CONVERSATION_MISSING"})


class _AuthorityRefused(Problem):
    """The binding, its owner or the Agent's policy no longer permits this alert (raised by ``current``)."""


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
        return {"binding": binding.model_dump(mode="json"), "binding_sha256": binding.sha256,
                "webhook_path": WEBHOOK_PREFIX + binding.binding_id, "in_flight": head.in_flight,
                "unopened_count": head.unopened_count, "unopened": [item.model_dump(mode="json") for item in head.unopened]}

    def read(self, principal, agent_id, binding_id):
        self.routines._context(principal, agent_id)
        head, binding = self._current(binding_id)
        if head is None or binding.agent_id != agent_id:
            raise Problem(404, "ALERT_BINDING_MISSING", "the alert binding is unavailable")
        return self.view(head, binding)

    def publish(self, principal, agent_id, command):
        from .behavior_native_turn_api import NativeTurnGateway

        composition, control = self.routines._context(principal, agent_id, write=True)
        version_key = self.key("version", command.request_id)
        prior = self._version(command.request_id)
        if prior is not None:
            fields = set(AlertBindingChange.model_fields) - ({"binding_id"} if command.binding_id is None else set())
            if (prior.agent_id != agent_id or prior.model_dump(mode="json", include=fields)
                    != command.model_dump(mode="json", include=fields)):
                raise Problem(409, "ALERT_BINDING_CONFLICT", "the original binding request names different content")
            return self.view(self._head(prior.binding_id), prior)
        # The approval conversation must exist: it gives every alert turn its model and Hosted session.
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

    def accept(self, binding_id, alert):
        """Saves this notification's intent once and says what it became, and whether this call saved it; raises
        before saving anything when the binding is missing (404), inactive (403) or does not cover the alert (403)."""
        from .behavior_team_registry import resolve_agent_scope

        head, binding = self._current(binding_id)
        if head is None:
            raise Problem(404, "ALERT_BINDING_MISSING", "the alert binding is unavailable")
        if not binding.enabled:
            raise Problem(403, "ALERT_BINDING_INACTIVE", "the alert binding is disabled")
        try:
            resolve_agent_scope(self.store, self.owner.config, binding.agent_id)
        except Problem as error:
            if error.status not in {403, 410}:
                raise
            raise Problem(403, "ALERT_BINDING_INACTIVE", "the bound Agent is no longer served") from None
        essentials = alert.data.essentials
        if not binding.covers(essentials):
            raise Problem(403, "ALERT_SCOPE_DENIED", "the alert's resources are outside the binding's scopes")
        rid = native_alert_request_id(self.tenant_id, self.team_id, binding.agent_id, binding_id,
                                      essentials.alertId, essentials.monitorCondition)
        digest = material_digest({"payload": alert.model_dump(mode="json", by_alias=True)})
        saved, new = self._intent(rid), False
        if saved is None:
            saved, new = self._reserve(binding, rid, alert, digest)
        if saved.payload_sha256 != digest:
            raise Problem(409, "ALERT_CONFLICT", "this alert notification was already saved with other content")
        return AlertAccepted(binding_id=binding_id, request_id=rid, outcome=saved.outcome), new

    def _reserve(self, binding, rid, alert, digest):
        """``binding``: the version whose scopes covered this alert; the write requires it to still be current.
        Returns the saved intent and whether this call wrote it (only that call sends right after the reply)."""
        binding_id, essentials = binding.binding_id, alert.data.essentials
        head_key, intent_key = self.key("head", binding_id), self.key("intent", rid)
        request = ControlRequest(request_id=self.key("reserve", rid), request_digest=digest,
                                 read_set=(head_key, intent_key))
        wrote = []

        def changes(rows):
            head = _read(rows[head_key], AlertBindingHead)
            if head.version_id != binding.request_id:
                raise Problem(503, "ALERT_UNCONFIRMED", "the binding changed while this alert was checked; send it again")
            if rows[intent_key] is not None:
                return ControlChanges(result={"request_id": rid})
            wrote.append(rid)
            outcome = ("resolved" if essentials.monitorCondition == "Resolved" else
                       "binding_busy" if head.in_flight is not None else "dispatch")
            intent = AlertIntent(
                request_id=rid, binding_id=binding_id, version_id=binding.request_id, alert_id=essentials.alertId,
                monitor_condition=essentials.monitorCondition, fired_at=essentials.firedDateTime,
                payload_sha256=digest, outcome=outcome,
                trigger_data=alert_trigger_data(alert, _unopened_summary(head) if outcome == "dispatch" else None))
            if outcome == "dispatch":
                # The owner's list keeps its last entries; only the count since the last opened turn restarts.
                head = head.model_copy(update={"in_flight": rid, "unopened_count": 0})
            else:
                head = head.keep(AlertUnopened(
                    request_id=rid, alert_id=essentials.alertId, alert_rule=_clip(essentials.alertRule),
                    monitor_condition=essentials.monitorCondition, fired_at=essentials.firedDateTime, reason=outcome))
            return ControlChanges(writes=(_write(intent_key, intent, None), _write(head_key, head, rows[head_key])),
                                  result={"request_id": rid})

        try:
            self.store.transact(request, changes)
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
        from .behavior_native_responses_api import submit_native_turn
        from .behavior_native_turn_api import NativeTurnGateway
        from .behavior_team_registry import resolve_agent_scope
        from .native_agent_api import NativeAgentRelayGateway

        intent = self._intent(rid)
        if intent is None or intent.outcome != "dispatch":
            return None
        binding = self._version(intent.version_id)

        def current():
            try:
                self.routines._current(control, write=True)
            except Problem as error:
                # Only a 403 says the authority is gone; a read failure or conflict (5xx, 412) is retried next tick.
                if error.status != 403:
                    raise
                raise _AuthorityRefused(error.status, error.body["error"]["code"], "the owner's authority is gone") from None
            head, active = self._current(binding.binding_id)
            if head.version_id != binding.request_id or not active.enabled:
                raise _AuthorityRefused(403, "NATIVE_ROUTINE_INACTIVE", "the alert binding changed after this alert")

        scope = resolve_agent_scope(self.store, self.owner.config, binding.agent_id)
        composition, raw_client = NativeAgentRelayGateway(self.owner, enabled=self.routines.enabled)._client(
            scope, prepared=False)
        control = composition.runtime.work_policy
        client = self._located(composition, raw_client, binding, current, rid)
        try:
            original = self.routines._original(client, rid)
        except Problem as error:
            if not (error.status == 409 and error.body["error"].get("receipt_undecodable") is True):
                raise
            # Only Hosted's dead-receipt mark: an accepted receipt whose material no longer matches its digests, which
            # every Hosted start path decodes first, so it never ran and never will. Any other 409 may be a live turn.
            _LOG.warning("FA_ALERT_UNREADABLE_SETTLED rid=%s", rid[:8])
            self._settle(rid, refused="NATIVE_STATE_INVALID", intent=intent)
            return "unknown"
        if original is None or original.status == "accepted":
            try:
                current()
                submission = self._submission(rid, lambda: self._first_submission(
                    intent, binding, composition, control, client, current))
            except Problem as error:
                if original is None and (isinstance(error, _AuthorityRefused)
                                         or error.body["error"]["code"] in _CLOSING):
                    self._settle(rid, refused=error.body["error"]["code"], intent=intent)
                raise
            try:
                original, _ = submit_native_turn(
                    composition, client, submission.command,
                    submission.capture if original is None else original.capture,
                    routine=submission.routine, original=original, before_send=current)
            except Problem as error:
                # Hosted refuses trigger data it could not read back, only when it has no rid:<RID> (``not_dispatched``);
                # the saved submission is create-only, so every resend would be refused the same way.
                if (original is None and (error.status, error.body["error"]["code"]) == (422, "NATIVE_ROUTINE_INVALID")
                        and error.body["error"].get("not_dispatched") is True):
                    self._settle(rid, refused="NATIVE_ROUTINE_INVALID", intent=intent)
                raise
        NativeTurnGateway._accounted(control, (original, None), composition)
        # A result still owed to Teams keeps the binding busy, so the next tick drives its retry (ADR-0020 補充).
        if original.status in FINAL and (self.result_notice is None or self.result_notice.alert_ended(intent, original)):
            self._settle(rid)
        return original.status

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
    def _first_submission(intent, binding, composition, control, client, current):
        """Model and settings from the approval conversation; the turn opens its own conversation (ADR-0018 §2): on
        the Responses lane a platform conversation the API opens now, as a 2026-10-23..12-01 routine run did;
        otherwise the ID Hosted gives a command without one, derived from the RID."""
        from .behavior_native_capture import resolve_routine_capture
        from .behavior_native_responses_api import open_conversation, platform_client, turn_profile
        from .behavior_native_turn_api import NativeTurnGateway
        from .native_responses_wire import NATIVE_RESPONSES_PROFILE

        rid = intent.request_id
        home, _ = NativeTurnGateway._invoke(client, NativeConversationRead(conversation_id=binding.conversation_id))
        command = NativeAgentCommand(request_id=rid, content=binding.content, model=home.capture.model.id)
        capture = resolve_routine_capture(
            control, composition.assistant.authority, command.model_copy(
                update={"conversation_id": binding.conversation_id}), conversation=home, authorize=current)
        profile = turn_profile(capture)
        conversation_id = (open_conversation(platform_client(composition, client), before_send=current)
                           if profile == NATIVE_RESPONSES_PROFILE else _alert_conversation(control, rid))
        origin = NativeRoutineOrigin(
            tenant_id=binding.tenant_id, team_id=binding.team_id, owner_oid=binding.owner_oid,
            agent_id=binding.agent_id, conversation_id=conversation_id,
            occurrence=RoutineOccurrence(
                routine_id=binding.binding_id, approved_version=binding.request_id, time_zone="UTC",
                scheduled_for=intent.fired_at, definition_sha256=binding.sha256),
            content_sha256=hashlib.sha256(binding.content.encode("utf-8")).hexdigest(),
            trigger_data=stable_trigger_data(intent.trigger_data), alert=NativeAlertOccurrence(
                binding_id=binding.binding_id, alert_id=intent.alert_id, monitor_condition=intent.monitor_condition))
        return NativeRoutineSubmit(command=command, capture=capture, routine=origin, state_profile=profile)

    def _located(self, composition, raw_client, binding, current, rid):
        """The Agent's current session; after a release, moved in this request as a due routine would be (2d-i)."""
        from .behavior_native_sessions import native_sessions
        from .behavior_native_turn_wire import NativeEnvironmentCommand

        sessions = native_sessions(composition)
        try:
            return sessions.current(raw_client, checked_since=monotonic())
        except Problem as error:
            if error.body["error"]["code"] not in {"NATIVE_SESSION_CHANGED", "AGENT_VERSION_FOLLOWING"}:
                raise
            if not sessions.guard.enforce:
                raise Problem(503, "ALERT_UNCONFIRMED", "the Agent's environment is changing; not sent yet") from None
        version = sessions.selected_version(raw_client)
        command = NativeEnvironmentCommand(
            request_id=material_digest({"routine_environment": binding.agent_id, "version": version}),
            expected_agent_version=version, idle_only=True)
        return self.routines._switched(sessions, raw_client, command, current, rid)

    def _settle(self, rid, *, refused=None, intent=None):
        """Frees the binding from this alert; a refusal before sending is also kept in the unopened list."""
        intent = intent or self._intent(rid)
        head_key = self.key("head", intent.binding_id)
        request = ControlRequest(request_id=self.key("settle", rid), request_digest=material_digest({"rid": rid}),
                                 read_set=(head_key,))

        def changes(rows):
            head = _read(rows[head_key], AlertBindingHead)
            # Already settled by a concurrent send of the same alert.
            if head.in_flight != rid:
                return ControlChanges(result={"request_id": rid})
            head = head.model_copy(update={"in_flight": None})
            if refused is not None:
                head = head.keep(AlertUnopened(
                    request_id=rid, alert_id=intent.alert_id,
                    alert_rule=intent.trigger_data["essentials"].get("alertRule", ""),
                    monitor_condition=intent.monitor_condition, fired_at=intent.fired_at, reason="refused",
                    code=refused))
            return ControlChanges(writes=(_write(head_key, head, rows[head_key]),), result={"request_id": rid})

        self.store.transact(request, changes)

    def tick(self, note, deadline, clock=monotonic):
        """The routine clock's pass over every binding with an in-flight alert; one failure never blocks another.
        A binding whose alert keeps failing is retried less and less often (``_stalled``), so it does not keep reading
        the same RID from Hosted every minute."""
        index = _read(self.store.read_record(self.key("index", "bindings")), AlertIndex) or AlertIndex()
        for binding_id in index.binding_ids:
            if clock() >= deadline:
                return
            rid = started = None
            try:
                head = self._head(binding_id)
                rid = head.in_flight
                if rid is None:
                    self._stalled.pop(binding_id, None)
                    continue
                stalled = self._stalled.get(binding_id)
                if stalled is not None and stalled[0] != rid:
                    # A new alert holds the binding: its first try is not owed the old RID's wait.
                    del self._stalled[binding_id]
                    stalled = None
                if stalled is not None and clock() < stalled[2]:
                    continue
                started = clock()
                status = self.dispatch(rid)
            except Exception as error:
                code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
                note(("alert", binding_id), code, "FA_ALERT_CLOCK_REFUSED binding=%s code=%s", binding_id[:8], code)
                self._back_off(binding_id, rid, started)
                continue
            self._stalled.pop(binding_id, None)
            note(("alert", binding_id), status, "FA_ALERT_CLOCK_DISPATCH binding=%s rid=%s status=%s",
                 binding_id[:8], rid[:8], status, settled=status in FINAL)

    def _back_off(self, binding_id, rid, started):
        if rid is None or started is None:
            return
        previous = self._stalled.get(binding_id)
        failures = previous[1] + 1 if previous is not None and previous[0] == rid else 1
        wait = 0 if failures == 1 else min(self.settings.retry_cap_seconds, RETRY_STEP_SECONDS * 2 ** (failures - 2))
        self._stalled[binding_id] = (rid, failures, started + wait - RETRY_SLACK_SECONDS)
        if wait:
            _LOG.warning("FA_ALERT_CLOCK_BACKOFF binding=%s failures=%d next_in=%d", binding_id[:8], failures, wait)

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
        head, active = self._current(binding.binding_id)
        if head.version_id != binding.request_id or not active.enabled:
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
    tokens = composition.verifier.tokens
    identity = _principal_dependency(composition.verifier)

    def webhook_identity(request: Request):
        if len(request.headers.getlist("authorization")) != 1:
            raise Problem(401, "ALERT_UNAUTHENTICATED", "one authorization header is required")
        claims = tokens.verified_claims(request, audience=settings.audience)
        roles = claims.get("roles")
        if (claims["oid"] != settings.azns_oid or "scp" in claims
                or not isinstance(roles, list) or WEBHOOK_ROLE not in roles):
            _LOG.warning("FA_ALERT_SOURCE_DENIED")
            raise Problem(403, "ALERT_SOURCE_DENIED", "only Azure Monitor's secure webhook identity may send alerts")

    def refused(error):
        # The app's handler folds unknown codes into generic ones; the alert codes say what Azure or the owner hit.
        if not error.body["error"]["code"].startswith("ALERT_"):
            raise error
        return JSONResponse(error.body, status_code=error.status, headers={"Cache-Control": "no-store"})

    @app.post(WEBHOOK_PREFIX + "{binding_id}")
    async def receive(request: Request, binding_id: str, background: BackgroundTasks):
        try:
            await run_in_threadpool(webhook_identity, request)
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", binding_id):
                raise Problem(404, "ALERT_BINDING_MISSING", "the alert binding is unavailable")
            alert = await _body(request, CommonAlert, max_body_bytes=MAX_ALERT_BYTES)
            accepted, new = await run_in_threadpool(service.accept, binding_id, alert)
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

    @app.get(prefix + "/{binding_id}")
    async def read(agent_id: str, binding_id: str, principal=Depends(identity)):
        try:
            return _response(await run_in_threadpool(service.read, principal, agent_id, binding_id))
        except Problem as error:
            return refused(error)

    return service
