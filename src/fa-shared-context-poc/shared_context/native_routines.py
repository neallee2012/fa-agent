"""Owner-approved native routine definitions on the existing metadata transaction store."""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .behavior_native_turn_api import NativeTurnGateway, older_image
from .behavior_native_capture import pinned_to, resolve_routine_capture
from .behavior_native_responses_api import submit_native_turn, turn_profile
from .behavior_native_turn_wire import (
    NativeAgentCommand, NativeConversationRead, NativeRead, NativeRoutineSubmit, material_digest,
)
from .behavior_operations import control_key
from .behavior_profile_selection import current_selection
from .behavior_routine_wire import _occurrence, latest_occurrence
from .behavior_store import ControlChanges, ControlRequest, ControlWrite
from .behavior_team_registry import IdentityRegistration, identity_key
from .behavior_wire import Identifier, WireModel
from .errors import Problem
from .native_agent_api import NativeAgentRelayGateway
from .native_routine_auth import (
    NativeRoutineApiClock, routine_clock_enabled,
)
from .native_routine_wire import (
    NativeOnceSchedule, NativeReminderQuery, NativeRoutineChange, NativeRoutineCheck, NativeRoutineCurrent, NativeRoutineDefinition, NativeRoutineDispatch, NativeRoutineDue, NativeRoutineDuePage, NativeRoutineIssue, NativeRoutineList, NativeRoutineTrigger, NativeRoutineView, NativeWorkReminder, NativeWorkReminders, native_routine_request_id, native_routines_enabled, next_daily_run, routine_origin_for, store_stable,
)

FINAL = frozenset({"completed", "unknown", "busy_refused"})
# No result send starts later than this into the clock's last step.
SEND_BUDGET_SECONDS = 30


class NativeRoutineRecord(WireModel):
    scope_ids: Annotated[tuple[Identifier, ...], Field(min_length=1, max_length=2)]
    agent_id: Identifier

    @model_validator(mode="after")
    def original_scope(self):
        if len(self.scope_ids) == 2 and self.scope_ids[1] != self.agent_id:
            raise ValueError("routine metadata must retain its original Agent scope")
        return self


class NativeRoutineIndex(NativeRoutineRecord):
    kind: Literal["native_routine_index"] = "native_routine_index"
    routine_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def unique(self):
        if self.routine_ids != tuple(sorted(set(self.routine_ids))):
            raise ValueError("routine names must be unique and sorted")
        return self


class NativeRoutineHead(NativeRoutineRecord):
    kind: Literal["native_routine_head"] = "native_routine_head"
    routine_id: Identifier
    version_id: Identifier
    pending: tuple[Identifier, ...] = Field(default=(), exclude_if=lambda value: not value)
    last_scheduled_for: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    # Deleted by its owner: off every list and the clock; the head, versions and intents stay (Neal 2026-11-22).
    deleted_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)


class NativeRoutineVersion(NativeRoutineRecord):
    kind: Literal["native_routine_version"] = "native_routine_version"
    definition: NativeRoutineDefinition


class NativeRoutineDelete(WireModel):
    """The owner removes a disabled routine from every list and from the clock; its records stay (Neal 2026-11-22).
    API-only: the workbench sends these two fields as plain JSON, so the pinned Hosted wire does not grow."""
    request_id: Identifier
    expected_version_id: Identifier


class NativeRoutineIntent(NativeRoutineRecord):
    kind: Literal["native_routine_intent"] = "native_routine_intent"
    submission: NativeRoutineSubmit


def _same_occurrence(original, submission):
    """``original`` is the receipt of this intent. The SDK start pin is not part of the occurrence: the intent keeps
    the pin it was resolved with, and ``submit_native_turn`` fills the receiving SID's version's at dispatch
    (ADR-0009 2d-i). So the intent is compared with the receipt's pin and every other byte of its submission."""
    capture = pinned_to(submission.capture, original.capture.sdk_start_code_sha256)
    return (original.submit_digest == submission.model_copy(update={"capture": capture}).sha256
            and original.routine == submission.routine)


def _check_run_conversation(submission, definition):
    """A run continues its definition's conversation, except one saved 2026-10-23..12-01, which names none (its own is
    ``routine.conversation_id``). Any other command CID is not an original run of this definition."""
    if submission.command.conversation_id not in (None, definition.conversation_id):
        raise Problem(409, "NATIVE_ROUTINE_INVALID", "the run names a conversation its routine was not approved in")


def routine_key(control, kind, identifier):
    return control_key("native-routine-" + kind, *control.policy.scope_ids, identifier)


def _read(record, model):
    if record is None:
        return None
    try:
        return model.model_validate_json(json.dumps(record.payload["data"], allow_nan=False))
    except (ValueError, KeyError, TypeError):
        raise Problem(409, "NATIVE_ROUTINE_INVALID", "the original routine metadata is invalid") from None


def _scoped(control, agent_id, record, model):
    value = _read(record, model)
    if value is not None and (value.scope_ids, value.agent_id) != (control.policy.scope_ids, agent_id):
        raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the saved routine metadata belongs to another Agent")
    return value


def _write(key, value, record):
    return ControlWrite(row_id=key, mode="create" if record is None else "replace",
                        data=value.model_dump(mode="json"))


@dataclass(frozen=True)
class _TriggeredRun:
    """One clock trigger of one occurrence; fixed once its RID is known."""
    clock: NativeRoutineApiClock
    agent_id: str
    command: NativeRoutineTrigger
    composition: object
    control: object
    raw_client: object
    rid: str


@dataclass
class _ReminderRead:
    """One read of a conversation's reminders: what it asks and the page it collects, by RID."""
    control: object
    agent_id: str
    command: NativeReminderQuery
    read_turn: object
    actionable_only: bool
    now: datetime
    values: dict = field(default_factory=dict)
    turns: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)

    def page(self):
        after = self.command.after
        selected = sorted(key for key in self.values.keys() | self.turns.keys() if after is None or key > after)
        return NativeWorkReminders(
            reminders=tuple(self.values[key] for key in selected[:20] if key in self.values),
            routine_turns=tuple(self.turns[key] for key in selected[:20] if key in self.turns),
            next_after=selected[19] if len(selected) > 20 else None,
            issues=tuple(self.issues) if after is None else ())


class NativeRoutineService:
    def __init__(self, composition, *, enabled):
        self.owner = getattr(composition, "_agent_message_owner", None) or composition
        self.enabled = enabled
        # ``ResultEvents``, set on the clock's service by ``install_result_notice_routes``; None sends no result.
        self.results = None
        # ``{rid: (control, receipt)}``: this tick's ended runs whose result ``send_owed`` has yet to look at.
        self._owed = {}

    def _context(self, principal, agent_id, *, write=False):
        if not self.enabled or not native_routines_enabled():
            raise Problem(403, "NATIVE_ROUTINES_DISABLED", "native routine definitions are not enabled")
        composition = self.owner.for_agent(agent_id)
        control = composition.runtime.work_policy
        if control is None:
            raise Problem(503, "NATIVE_ROUTINES_DISABLED", "the original Agent settings are unavailable")
        control._human(principal, "approve" if write else "read")
        self._current(control, write=write)
        return composition, control

    def _owner_key(self, control):
        binding = control.policy.template
        return (None if self.owner.verifier.teams is None else
                identity_key(binding.tenant_id, binding.human_oid))

    def _authority_keys(self, control):
        owner_key = self._owner_key(control)
        return (control.policy_key, control.revocation_key, *((owner_key,) if owner_key is not None else ()))

    def _current(self, control, *, write=False, rows=None):
        if not self.enabled or not native_routines_enabled():
            raise Problem(403, "NATIVE_ROUTINES_DISABLED", "native routines are not enabled")
        policy = control.installed(rows)
        if policy != control.policy or not policy.read_enabled or write and not policy.active:
            raise Problem(403, "WORK_POLICY_REVOKED", "the current original routine authority is required")
        teams = self.owner.verifier.teams
        if teams is not None:
            binding = policy.template
            owner = (teams.owner(binding.human_oid) if rows is None else
                     _read(rows[self._owner_key(control)], IdentityRegistration))
            if owner is None and binding.human_oid == teams.legacy_owner.oid:
                owner = teams.legacy_owner
            if owner is None or not owner.active or (owner.kind, owner.tenant_id, owner.team_id, owner.oid) != (
                    "owner", binding.tenant_id, binding.team_id, binding.human_oid):
                raise Problem(403, "NATIVE_ROUTINE_INACTIVE", "the original routine owner is no longer active")
        return policy

    @staticmethod
    def _scope(control, agent_id, definition):
        binding = control.policy.template
        if (definition.tenant_id, definition.team_id, definition.owner_oid, definition.agent_id) != (
                binding.tenant_id, binding.team_id, binding.human_oid, agent_id):
            raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the routine belongs to another original owner or Agent")
        return definition

    def _version(self, control, agent_id, version_id):
        saved = _scoped(control, agent_id, control.store.read_record(routine_key(control, "version", version_id)), NativeRoutineVersion)
        if saved is None:
            raise Problem(404, "NATIVE_ROUTINE_MISSING", "the original routine version is unavailable")
        definition = self._scope(control, agent_id, saved.definition)
        if definition.request_id != version_id:
            raise Problem(409, "NATIVE_ROUTINE_INVALID", "the version differs from its original key")
        return definition

    @staticmethod
    def _view(definition):
        return NativeRoutineView(definition=definition, definition_sha256=definition.sha256)

    def _current_definition(self, control, agent_id, routine_id):
        head = _scoped(control, agent_id, control.store.read_record(routine_key(control, "head", routine_id)), NativeRoutineHead)
        if head is None:
            raise Problem(404, "NATIVE_ROUTINE_MISSING", "the original routine is unavailable")
        definition = self._version(control, agent_id, head.version_id)
        if (head.routine_id, definition.routine_id) != (routine_id, routine_id):
            raise Problem(409, "NATIVE_ROUTINE_INVALID", "the routine differs from its original head")
        return definition

    def read(self, principal, agent_id, routine_id):
        # Still returns a deleted routine by id, so a resent delete request finds the same version and replays.
        _, control = self._context(principal, agent_id)
        return control.store.consistent_read(
            lambda: self._view(self._current_definition(control, agent_id, routine_id)))

    def list(self, principal, agent_id, after=None):
        _, control = self._context(principal, agent_id)

        def read():
            index = _scoped(control, agent_id, control.store.read_record(routine_key(control, "index", "definitions")), NativeRoutineIndex)
            identifiers = () if index is None else tuple(key for key in index.routine_ids if after is None or key > after)
            values = tuple(self._view(self._current_definition(control, agent_id, key)) for key in identifiers[:20])
            return NativeRoutineList(definitions=values, next_after=identifiers[19] if len(identifiers) > 20 else None)

        return control.store.consistent_read(read)

    def publish(self, principal, agent_id, command):
        control, request, changes = self.publication(principal, agent_id, command)
        if request is not None:
            control.store.transact(request, changes)
        return self._view(self._version(control, agent_id, command.request_id))

    def publication(self, principal, agent_id, command):
        """``(control, request, changes)`` of one definition write, not yet applied; no request when this same
        definition is already saved. A routine card's allow applies it inside its own decision transaction."""
        command = NativeRoutineChange.model_validate_json(command.model_dump_json())
        composition, control = self._context(principal, agent_id, write=True)
        version_key = routine_key(control, "version", command.request_id)
        prior = _scoped(control, agent_id, control.store.read_record(version_key), NativeRoutineVersion)
        if prior is not None:
            original = self._scope(control, agent_id, prior.definition)
            if original.model_dump(mode="json", include=set(NativeRoutineChange.model_fields)) != command.model_dump(mode="json"):
                raise Problem(409, "NATIVE_ROUTINE_CONFLICT", "the original definition request already names different content")
            return control, None, None
        # On save, not in the model: a saved definition stays readable, and Hosted refuses such runs (ADR-0018 實作).
        if not store_stable(command.trigger_data):
            raise Problem(422, "NATIVE_ROUTINE_INVALID",
                          "routine trigger data must not hold nulls, whole-number floats or integers beyond 2**53-1")
        gateway = NativeTurnGateway(composition, enabled=self.enabled)
        gateway.read(principal, NativeConversationRead(conversation_id=command.conversation_id))
        if command.related_request_id is not None:
            related, _ = gateway.read(principal, NativeRead(request_id=command.related_request_id))
            if related.conversation_id != command.conversation_id:
                raise Problem(403, "NATIVE_ROUTINE_SCOPE", "a reminder or related work must stay in its original conversation")
        now = control.runtime._now()
        if command.enabled and isinstance(command.schedule, NativeOnceSchedule) and command.schedule.scheduled_for < now:
            raise Problem(409, "ROUTINE_OCCURRENCE_STALE", "an unregistered past reminder cannot be backfilled")
        binding = control.policy.template
        definition = NativeRoutineDefinition(
            **command.model_dump(), tenant_id=binding.tenant_id, team_id=binding.team_id,
            agent_id=agent_id, owner_oid=principal.oid, approved_at=now)
        head_key = routine_key(control, "head", command.routine_id)
        index_key = routine_key(control, "index", "definitions")
        scope = {"scope_ids": control.policy.scope_ids, "agent_id": agent_id}
        request = ControlRequest(
            request_id=routine_key(control, "publish", command.request_id),
            request_digest=material_digest({"owner": principal.oid, "agent": agent_id, "command": command.model_dump(mode="json")}),
            read_set=(*self._authority_keys(control), head_key, version_key, index_key))

        def changes(rows):
            control._human(principal, "approve")
            self._current(control, write=True, rows=rows)
            head = _scoped(control, agent_id, rows[head_key], NativeRoutineHead)
            if head is not None and head.deleted_at is not None:
                raise Problem(404, "NATIVE_ROUTINE_MISSING", "a deleted routine cannot be changed or revived")
            if (None if head is None else head.version_id) != command.expected_version_id:
                raise Problem(409, "NATIVE_ROUTINE_CHANGED", "read the current routine version before changing it")
            if rows[version_key] is not None:
                raise Problem(409, "NATIVE_ROUTINE_CONFLICT", "this immutable definition request already exists")
            index = _scoped(control, agent_id, rows[index_key], NativeRoutineIndex) or NativeRoutineIndex(**scope)
            if (head is not None) != (command.routine_id in index.routine_ids):
                raise Problem(409, "NATIVE_ROUTINE_INVALID", "the original routine head and index differ")
            index = NativeRoutineIndex(**scope, routine_ids=tuple(sorted(set((*index.routine_ids, command.routine_id)))))
            return ControlChanges(
                writes=(_write(version_key, NativeRoutineVersion(**scope, definition=definition), None),
                        _write(head_key, (NativeRoutineHead(**scope, routine_id=command.routine_id, version_id=command.request_id)
                                          if head is None else head.model_copy(update={"version_id": command.request_id})),
                               rows[head_key]), _write(index_key, index, rows[index_key])),
                result={"routine_id": command.routine_id, "version_id": command.request_id})

        return control, request, changes

    def delete(self, principal, agent_id, routine_id, command):
        """Only a disabled routine (daily or interval), at the version the owner saw; a resend of the request ID replays
        its receipt."""
        command = NativeRoutineDelete.model_validate_json(command.model_dump_json())
        _, control = self._context(principal, agent_id, write=True)
        head_key = routine_key(control, "head", routine_id)
        index_key = routine_key(control, "index", "definitions")
        version_key = routine_key(control, "version", command.expected_version_id)
        request = ControlRequest(
            request_id=routine_key(control, "delete", command.request_id),
            request_digest=material_digest({"owner": principal.oid, "agent": agent_id, "routine_id": routine_id,
                                            "command": command.model_dump(mode="json")}),
            read_set=(*self._authority_keys(control), head_key, index_key, version_key))

        def changes(rows):
            control._human(principal, "approve")
            self._current(control, write=True, rows=rows)
            head = _scoped(control, agent_id, rows[head_key], NativeRoutineHead)
            if head is None or head.routine_id != routine_id:
                raise Problem(404, "NATIVE_ROUTINE_MISSING", "the original routine is unavailable")
            if head.version_id != command.expected_version_id:
                raise Problem(409, "NATIVE_ROUTINE_CHANGED", "read the current routine version before deleting it")
            result = {"routine_id": routine_id, "version_id": head.version_id}
            if head.deleted_at is not None:
                return ControlChanges(result=result)
            saved = _scoped(control, agent_id, rows[version_key], NativeRoutineVersion)
            if saved is None:
                raise Problem(409, "NATIVE_ROUTINE_INVALID", "the original routine head names no saved version")
            definition = self._scope(control, agent_id, saved.definition)
            if definition.kind != "routine" or definition.enabled:
                raise Problem(409, "NATIVE_ROUTINE_CHANGED", "only a disabled routine can be deleted")
            index = _scoped(control, agent_id, rows[index_key], NativeRoutineIndex)
            if index is None or routine_id not in index.routine_ids:
                raise Problem(409, "NATIVE_ROUTINE_INVALID", "the original routine head and index differ")
            return ControlChanges(writes=(
                _write(head_key, head.model_copy(update={"deleted_at": control.runtime._now()}), rows[head_key]),
                _write(index_key, index.model_copy(update={
                    "routine_ids": tuple(key for key in index.routine_ids if key != routine_id)}), rows[index_key]),
            ), result=result)

        version_id = control.store.transact(request, changes).payload["result"]["version_id"]
        return self._view(self._version(control, agent_id, version_id))

    def _clock(self, clock):
        if (not self.enabled or not isinstance(clock, NativeRoutineApiClock) or not routine_clock_enabled()
                or clock.tenant_id != self.owner.verifier.auth.tenant_id):
            raise Problem(403, "NATIVE_ROUTINE_PRODUCER_DENIED", "only the API's own routine clock may dispatch")

    def _active_definition(self, control, agent_id, definition, *, rows=None):
        self._current(control, write=True, rows=rows)
        key = routine_key(control, "head", definition.routine_id)
        head = _scoped(control, agent_id, control.store.read_record(key) if rows is None else rows[key], NativeRoutineHead)
        if head is None or head.version_id != definition.request_id or not definition.enabled:
            raise Problem(403, "NATIVE_ROUTINE_INACTIVE", "the original approved routine version is not active")
        self._scope(control, agent_id, definition)
        return head

    def _intent(self, control, agent_id, request_id):
        value = _scoped(control, agent_id, control.store.read_record(routine_key(control, "intent", request_id)), NativeRoutineIntent)
        if value is not None:
            source = self._scope(control, agent_id, value.submission.routine)
            if source.request_id != request_id:
                raise Problem(409, "NATIVE_ROUTINE_INVALID", "the occurrence differs from its original key")
        return value

    def later_run(self, agent_id, rid):
        """The RID of the latest run of the routine that ``rid`` is a run of; None when that is ``rid``, or no routine's."""
        control = self.owner.for_agent(agent_id).runtime.work_policy
        intent = self._intent(control, agent_id, rid)
        if intent is None:
            return None
        source = intent.submission.routine
        run = source.occurrence
        head = _scoped(control, agent_id, control.store.read_record(routine_key(control, "head", run.routine_id)),
                       NativeRoutineHead)
        if head is None or head.last_scheduled_for is None or head.last_scheduled_for <= run.scheduled_for:
            return None
        return native_routine_request_id(
            source.tenant_id, source.team_id, agent_id, run.routine_id, head.last_scheduled_for)

    _original = staticmethod(NativeAgentRelayGateway._original)

    @staticmethod
    def _dispatch(receipt):
        occurrence = receipt.routine.occurrence
        return NativeRoutineDispatch(
            routine_id=occurrence.routine_id, scheduled_for=occurrence.scheduled_for,
            request_id=receipt.request_id, conversation_id=receipt.conversation_id,
            status=receipt.status, failure_code=receipt.failure_code, cancel_requested=receipt.cancel_requested)

    def _reserve(self, control, agent_id, definition, submission):
        rid = submission.command.request_id
        intent_key = routine_key(control, "intent", rid)
        head_key = routine_key(control, "head", definition.routine_id)
        # Without the run's CID: between 2026-10-23 and 12-01 each run opened its own conversation and the second of two
        # overlapping clocks had to read back the first one's intent. Since 12-01 that CID is the definition's; kept so
        # the reserve request digest does not change.
        request = ControlRequest(
            request_id=routine_key(control, "reserve", rid),
            request_digest=material_digest(submission.model_dump(mode="json", exclude={"routine": {"conversation_id"}})),
            read_set=(*self._authority_keys(control), head_key, intent_key))

        def changes(rows):
            head = self._active_definition(control, agent_id, definition, rows=rows)
            previous = _scoped(control, agent_id, rows[intent_key], NativeRoutineIntent)
            if previous is not None:
                if previous.submission != submission:
                    raise Problem(409, "NATIVE_ROUTINE_CONFLICT", "the occurrence already names different submitted input")
                return ControlChanges(result={"request_id": rid})
            scheduled = submission.routine.occurrence.scheduled_for
            head = head.model_copy(update={
                "pending": tuple(sorted(set((*head.pending, rid)))),
                "last_scheduled_for": max(scheduled, head.last_scheduled_for or scheduled),
            })
            return ControlChanges(
                writes=(_write(intent_key, NativeRoutineIntent(
                    scope_ids=control.policy.scope_ids, agent_id=agent_id, submission=submission), None),
                        _write(head_key, head, rows[head_key])), result={"request_id": rid})

        control.store.transact(request, changes)
        retained = self._intent(control, agent_id, rid)
        if retained is None:
            raise Problem(503, "NATIVE_ROUTINE_UNCONFIRMED", "the original occurrence intent is unconfirmed", request_id=rid)
        return retained

    def _settle(self, control, receipt):
        if receipt.status not in FINAL:
            return
        rid = receipt.request_id
        head_key = routine_key(control, "head", receipt.routine.occurrence.routine_id)
        request = ControlRequest(
            request_id=routine_key(control, "settle", rid),
            request_digest=material_digest({"request_id": rid, "submit_digest": receipt.submit_digest}),
            read_set=(head_key,))

        def changes(rows):
            head = _scoped(control, receipt.agent_id, rows[head_key], NativeRoutineHead)
            if head is None:
                raise Problem(409, "NATIVE_ROUTINE_INVALID", "the original occurrence has no routine head")
            writes = ()
            if rid in head.pending:
                writes = (_write(head_key, head.model_copy(update={
                    "pending": tuple(item for item in head.pending if item != rid)}), rows[head_key]),)
            return ControlChanges(writes=writes, result={"request_id": rid})

        control.store.transact(request, changes)

    @staticmethod
    def _due_time(definition, now, issues):
        if isinstance(definition.schedule, NativeOnceSchedule):
            return definition.schedule.scheduled_for
        try:
            return latest_occurrence(definition.schedule, now)
        except Problem as error:
            code = error.body["error"]["code"]
            if code not in {"ROUTINE_LOCAL_TIME_MISSING", "ROUTINE_LOCAL_TIME_AMBIGUOUS"}:
                raise
            logging.getLogger(__name__).warning("FA_NATIVE_ROUTINE_TIME_REFUSED code=%s", code)
            issues.append(NativeRoutineIssue(routine_id=definition.routine_id, code=code))
            return None

    def due(self, clock, agent_id, after=None, skipped=None):
        """``skipped``: a list this fills with (routine ID, slot, reason) for interval slots not run, for the clock's
        log."""
        self._clock(clock)
        control = self.owner.for_agent(agent_id).runtime.work_policy
        self._current(control)
        binding = control.policy.template

        def read():
            self._current(control)
            index = _scoped(control, agent_id, control.store.read_record(routine_key(control, "index", "definitions")), NativeRoutineIndex)
            values, issues, skips = {}, [], []
            now = control.runtime._now()
            for identifier in (() if index is None else index.routine_ids):
                definition = self._current_definition(control, agent_id, identifier)
                head = _scoped(control, agent_id, control.store.read_record(routine_key(control, "head", identifier)), NativeRoutineHead)
                if not definition.enabled or definition.kind != "routine":
                    continue
                for rid in head.pending:
                    intent = self._intent(control, agent_id, rid)
                    if intent is None:
                        raise Problem(409, "NATIVE_ROUTINE_INVALID", "the pending occurrence has no original intent")
                    occurrence = intent.submission.routine.occurrence
                    if occurrence.approved_version == definition.request_id:
                        values[rid] = NativeRoutineDue(
                            routine_id=identifier, scheduled_for=occurrence.scheduled_for, request_id=rid, registered=True)
                scheduled = self._due_time(definition, now, issues)
                if scheduled is None or scheduled < definition.approved_at or (
                        head.last_scheduled_for is not None and scheduled <= head.last_scheduled_for):
                    continue
                # An interval routine only runs on time and one at a time; a skipped slot is never run later (Neal
                # 2026-12-01). A daily one still catches up its latest run, beside an open one.
                every = getattr(definition.schedule, "every_minutes", None)
                if every is not None and (head.pending or now - scheduled > timedelta(minutes=every / 2)):
                    skips.append((identifier, scheduled, "pending" if head.pending else "late"))
                    continue
                rid = native_routine_request_id(binding.tenant_id, binding.team_id, agent_id, identifier, scheduled)
                values.setdefault(rid, NativeRoutineDue(
                    routine_id=identifier, scheduled_for=scheduled, request_id=rid, registered=False))
            selected = sorted(key for key in values if after is None or key > after)
            if skipped is not None:
                skipped[:] = skips
            return NativeRoutineDuePage(
                occurrences=tuple(values[key] for key in selected[:20]),
                next_after=selected[19] if len(selected) > 20 else None,
                issues=tuple(issues) if after is None else ())

        return control.store.consistent_read(read)

    def reminders(self, principal, agent_id, command):
        command = NativeReminderQuery.model_validate_json(command.model_dump_json())
        composition, control = self._context(principal, agent_id)
        gateway = NativeTurnGateway(composition, enabled=self.enabled)
        gateway.read(principal, NativeConversationRead(conversation_id=command.conversation_id))
        return self._reminders(
            control, agent_id, command, lambda rid: gateway.read(principal, NativeRead(request_id=rid))[0])

    def agent_reminders(self, principal, command):
        command = NativeReminderQuery.model_validate_json(command.model_dump_json())
        relay = NativeAgentRelayGateway(self.owner, enabled=self.enabled)
        scope = relay._sender_scope(principal)
        composition, client = relay._client(scope)
        NativeTurnGateway._invoke(client, NativeConversationRead(conversation_id=command.conversation_id))
        return self._reminders(
            composition.runtime.work_policy, scope.target.agent_id, command,
            lambda rid: NativeTurnGateway._invoke(client, NativeRead(request_id=rid))[0], actionable_only=True)

    @staticmethod
    def _reminder_receipt(read_turn, routine_id, request_id, issues):
        try:
            return read_turn(request_id)
        except Problem as error:
            if error.status != 404 or error.body["error"]["code"] != "NATIVE_RID_MISSING":
                raise
            logging.getLogger(__name__).warning("FA_NATIVE_ROUTINE_RECEIPT_UNCONFIRMED code=NATIVE_RID_MISSING")
            issues.append(NativeRoutineIssue(
                routine_id=routine_id, request_id=request_id, code="NATIVE_RID_MISSING"))
            return None

    def _reminders(self, control, agent_id, command, read_turn, *, actionable_only=False):
        read = _ReminderRead(control, agent_id, command, read_turn, actionable_only, now=control.runtime._now())
        for definition, head in self._reminder_sources(control, agent_id):
            for rid in self._run_references(agent_id, definition, head):
                self._observe_run(read, definition, rid)
            self._project_reminder(read, definition)
        return read.page()

    def agent_routines(self, principal, command):
        """The calling Agent's own schedules, on or off, read only. Reminders share the index and are left out before the
        page is cut, so a page of them never reads as no schedules."""
        command = NativeReminderQuery.model_validate_json(command.model_dump_json())
        scope = NativeAgentRelayGateway(self.owner, enabled=self.enabled)._sender_scope(principal)
        control = self.owner.for_agent(scope.target.agent_id).runtime.work_policy
        routines = [definition for definition, _ in self._reminder_sources(control, scope.target.agent_id)
                    if definition.kind == "routine" and (command.after is None or definition.routine_id > command.after)]
        return NativeRoutineList(definitions=tuple(self._view(definition) for definition in routines[:20]),
                                 next_after=routines[19].routine_id if len(routines) > 20 else None)

    def _reminder_sources(self, control, agent_id):
        def definitions():
            self._current(control)
            index = _scoped(control, agent_id, control.store.read_record(routine_key(control, "index", "definitions")), NativeRoutineIndex)
            values = []
            for identifier in (() if index is None else index.routine_ids):
                definition = self._current_definition(control, agent_id, identifier)
                head = _scoped(control, agent_id, control.store.read_record(
                    routine_key(control, "head", identifier)), NativeRoutineHead)
                values.append((definition, head))
            return values

        return control.store.consistent_read(definitions)

    @staticmethod
    def _run_references(agent_id, definition, head):
        references = set(head.pending)
        if head.last_scheduled_for is not None:
            references.add(native_routine_request_id(
                definition.tenant_id, definition.team_id, agent_id, definition.routine_id, head.last_scheduled_for))
        return sorted(references)

    def _observe_run(self, read, definition, rid):
        """Lists one scheduled run of ``definition`` in ``read.turns`` when this conversation should see it."""
        control, agent_id, command = read.control, read.agent_id, read.command
        intent = self._intent(control, agent_id, rid)
        if intent is None:
            raise Problem(409, "NATIVE_ROUTINE_INVALID", "the original scheduled reference has no retained intent")
        submission = intent.submission
        if submission.command.conversation_id is not None:
            _check_run_conversation(submission, self._version(
                control, agent_id, submission.routine.occurrence.approved_version))
        # A run is observed in its own conversation; one without a receipt yet (it has no conversation to
        # read) stays an issue in the conversation its routine was approved in.
        if command.conversation_id not in (submission.routine.conversation_id, definition.conversation_id):
            return
        original = self._reminder_receipt(read.read_turn, definition.routine_id, rid, read.issues)
        if original is None:
            return
        if (original.agent_id != agent_id or original.conversation_id != submission.routine.conversation_id
                or not _same_occurrence(original, submission)):
            raise Problem(409, "NATIVE_ROUTINE_CONFLICT", "the scheduled observation differs from its original receipt")
        observed = self._dispatch(original)
        if original.conversation_id != command.conversation_id:
            # The owner's approval conversation also lists a run still needing attention (an approval card,
            # a question or no final state yet), naming the run's own conversation; the Agent's prompt does not.
            if read.actionable_only or not observed.needs_attention:
                return
        elif read.actionable_only and not observed.needs_attention:
            return
        read.turns[rid] = observed

    def _project_reminder(self, read, definition):
        """Keeps in ``read.values`` the latest due reminder ``definition`` raises on unfinished work."""
        agent_id, command, now = read.agent_id, read.command, read.now
        if not definition.enabled or definition.kind != "reminder" or definition.conversation_id != command.conversation_id:
            return
        due = self._due_time(definition, now, read.issues)
        if due is None or due > now or due < definition.approved_at:
            return
        original = self._reminder_receipt(read.read_turn, definition.routine_id, definition.related_request_id, read.issues)
        if original is None:
            return
        if (original.agent_id, original.conversation_id) != (agent_id, command.conversation_id):
            raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the original reminder target belongs to another conversation")
        if (original.cancel_requested or original.failure_code == "NATIVE_TURN_CANCELLED"
                or original.status in {"completed", "busy_refused"}):
            return
        if original.request_id in read.values and read.values[original.request_id].scheduled_for >= due:
            return
        read.values[original.request_id] = NativeWorkReminder(
            routine_id=definition.routine_id,
            occurrence_id=native_routine_request_id(
                definition.tenant_id, definition.team_id, agent_id, definition.routine_id, due),
            scheduled_for=due, agent_id=agent_id, conversation_id=original.conversation_id, request_id=original.request_id,
            status=original.status, failure_code=original.failure_code)

    def check(self, principal, command):
        command = NativeRoutineCheck.model_validate_json(command.model_dump_json())
        scope = NativeAgentRelayGateway(self.owner, enabled=self.enabled)._sender_scope(principal)
        principal.require(scope.team_id, "execute")
        control = self.owner.for_agent(scope.target.agent_id).runtime.work_policy
        if control.store.read_record(routine_key(control, "intent", command.request_id)) is None:
            # ADR-0028 step 2: an executor turn's RID is fixed by its card and saved by the executor, not a routine.
            executor = getattr(self.owner, "detached_executor", None)  # FA_NATIVE_HITL_DETACHED_EXECUTOR
            if executor is not None and (current := executor.check(control, scope.target.agent_id, command)) is not None:
                return current
            # ADR-0018: an alert turn is a routine turn of its binding, whose intent is in the Team's store.
            from .native_alerts import NativeAlertService, alert_ingress_settings
            settings = alert_ingress_settings()
            if settings is not None:
                return NativeAlertService(self, settings).check(control, scope.target.agent_id, command)

        def read():
            self._current(control, write=True)
            intent = self._intent(control, scope.target.agent_id, command.request_id)
            if intent is None:
                raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the original registered occurrence is required")
            source = intent.submission.routine
            if (source.conversation_id, source.occurrence.definition_sha256) != (
                    command.conversation_id, command.definition_sha256):
                raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the original occurrence scope or definition differs")
            definition = self._version(control, scope.target.agent_id, source.occurrence.approved_version)
            if source != routine_origin_for(definition, source.occurrence.scheduled_for,
                                            conversation_id=source.conversation_id):
                raise Problem(409, "NATIVE_ROUTINE_INVALID", "the occurrence no longer matches its original definition")
            _check_run_conversation(intent.submission, definition)
            self._active_definition(control, scope.target.agent_id, definition)
            return NativeRoutineCurrent(**command.model_dump())

        return control.store.consistent_read(read)

    @staticmethod
    def _switched(sessions, raw_client, command, authorize, rid):
        """ADR-0009 2d-i (``FA_NATIVE_SESSION_GUARD_ENFORCE``): a routine never follows on its own any more (M1 step
        2; no ``_destination`` and no follow ``pending``). It waits in this request like every send, running the
        in-request switch of a bound Agent between tries (``advance``, which starts no follow then), and ends this
        occurrence with 503 ``NATIVE_ROUTINE_UNCONFIRMED`` (same RID) when the Agent's session is not current within
        the wait; the clock's next tick triggers the same occurrence again."""
        from .behavior_native_turn_api import wait_in_request

        def located():
            try:
                return sessions.current(raw_client, checked_since=monotonic())
            except Problem as error:
                if error.body["error"]["code"] not in {"NATIVE_SESSION_CHANGED", "AGENT_VERSION_FOLLOWING"}:
                    error.routine_own = True  # raised as before the switch (e.g. a revoked policy)
                    raise
                # A session read, not a dispatch: nothing was sent.
                raise Problem(503, "AGENT_VERSION_FOLLOWING", "the Agent is changing environments",
                              not_dispatched=True) from None

        def switching():
            # The raw row, as ``advance`` reads it: ``bound_row`` is None for an unsupported profile, whose
            # incompatible SID is exactly what the in-request switch leaves (§7a (k)).
            found = sessions._binding_row(raw_client.target.agent_id)
            if found is not None and found[1] is not None:
                sessions.advance(raw_client, command, before_send=authorize)

        try:
            return wait_in_request(located, enforce=True, between=switching)
        except Problem as error:
            if getattr(error, "routine_own", False):
                raise
            raise Problem(503, "NATIVE_ROUTINE_UNCONFIRMED",
                          "the original environment is not ready; its routine was not resubmitted",
                          request_id=rid, environment_code=error.body["error"]["code"]) from None

    def _session_now(self, composition, raw_client, agent_id, current, rid, unconfirmed):
        """An alert's or executor turn's Agent session; after a release, moved in this request as a due routine would
        be (2d-i). Without the enforced guard a changing environment is 503 ``unconfirmed``: nothing is sent yet."""
        from .behavior_native_sessions import native_sessions
        from .behavior_native_turn_wire import NativeEnvironmentCommand

        sessions = native_sessions(composition)
        try:
            return sessions.current(raw_client, checked_since=monotonic())
        except Problem as error:
            if error.body["error"]["code"] not in {"NATIVE_SESSION_CHANGED", "AGENT_VERSION_FOLLOWING"}:
                raise
            if not sessions.guard.enforce:
                raise Problem(503, unconfirmed, "the Agent's environment is changing; not sent yet") from None
        version = sessions.selected_version(raw_client)
        command = NativeEnvironmentCommand(
            request_id=material_digest({"routine_environment": agent_id, "version": version}),
            expected_agent_version=version, idle_only=True)
        return self._switched(sessions, raw_client, command, current, rid)

    def trigger(self, clock, agent_id, command):
        from .behavior_team_registry import resolve_agent_scope
        from .behavior_native_sessions import native_sessions

        command = NativeRoutineTrigger.model_validate_json(command.model_dump_json())
        self._clock(clock)
        scope = resolve_agent_scope(self.owner.runtime.store, self.owner.config, agent_id)
        composition, raw_client = NativeAgentRelayGateway(self.owner, enabled=self.enabled)._client(scope, prepared=False)
        control = composition.runtime.work_policy
        self._current(control)
        binding = control.policy.template
        run = _TriggeredRun(clock, agent_id, command, composition, control, raw_client, native_routine_request_id(
            binding.tenant_id, binding.team_id, agent_id, command.routine_id, command.scheduled_for))
        intent = self._intent(control, agent_id, run.rid)
        sessions = native_sessions(composition)
        client, environment_command = self._located(run, sessions, intent)
        original = self._original(client, run.rid)
        if original is not None and (intent is None or not _same_occurrence(original, intent.submission)):
            raise Problem(409, "NATIVE_ROUTINE_CONFLICT", "the original native receipt has another source")
        if original is not None and original.status != "accepted":
            return self._finished(run, original)
        definition = self._run_definition(run, intent)
        if definition.kind != "routine":
            raise Problem(403, "NATIVE_ROUTINE_ATTENTION_ONLY", "reminders only project their original work; no turn is started")
        current = self._authorization(run, definition)
        current()
        # The conversation the owner approved the routine in; it still gives each run its model.
        home, _ = NativeTurnGateway._invoke(
            client, NativeConversationRead(conversation_id=definition.conversation_id))
        # Neal 2026-12-01 (甲): a new run continues the conversation the owner approved the routine in, as before
        # 2026-10-23. An intent saved 10-23..12-01 named its own conversation and keeps it, as it was submitted.
        continuing = intent is None or intent.submission.command.conversation_id is not None
        if continuing and environment_command is None:
            NativeTurnGateway._same_session(client, home)
        if intent is None:
            intent = self._new_intent(run, definition, home, current)
        submission = intent.submission
        conversation = home if continuing else None
        if environment_command is None:
            return self._submit(run, client, submission, original, conversation, current)
        return self._submit_after_environment(
            run, sessions, environment_command, submission, definition, conversation, current)

    def _submit_after_environment(self, run, sessions, command, submission, definition, conversation, current):
        """The occurrence's intent is saved: change its environment, read everything again, then send it.
        ``conversation``: the home conversation of a run that continues it, None otherwise."""
        pending = self._advance_environment(run, sessions, command, submission, current)
        if pending is not None:
            return pending
        client = sessions.current(run.raw_client, checked_since=monotonic())
        if conversation is not None:
            conversation, _ = NativeTurnGateway._invoke(
                client, NativeConversationRead(conversation_id=definition.conversation_id))
            NativeTurnGateway._same_session(client, conversation)
        original = self._original(client, run.rid)
        if original is not None and not _same_occurrence(original, submission):
            raise Problem(409, "NATIVE_ROUTINE_CONFLICT", "the occurrence changed while its environment was being prepared")
        if original is not None and original.status != "accepted":
            return self._finished(run, original)
        return self._submit(run, client, submission, original, conversation, current)

    def _run_definition(self, run, intent):
        """An intent keeps the version it was reserved under; a new occurrence takes the current one."""
        if intent is None:
            return self._current_definition(run.control, run.agent_id, run.command.routine_id)
        return self._version(run.control, run.agent_id, intent.submission.routine.occurrence.approved_version)

    def _authorization(self, run, definition):
        def current():
            self._clock(run.clock)
            self._active_definition(run.control, run.agent_id, definition)

        return current

    def _located(self, run, sessions, intent):
        """The client of the Agent's current session and, when its environment has yet to change after the intent is
        saved, the command that changes it."""
        try:
            # A routine dispatches work, so (like an owner submit) the selector is read in this request.
            return sessions.current(run.raw_client, checked_since=monotonic()), None
        except Problem as error:
            if error.body["error"]["code"] not in {"NATIVE_SESSION_CHANGED", "AGENT_VERSION_FOLLOWING"}:
                raise
            return self._switching(run, sessions, intent)

    def _switching(self, run, sessions, intent):
        from .behavior_native_turn_wire import NativeEnvironmentCommand

        definition = self._run_definition(run, intent)
        self._active_definition(run.control, run.agent_id, definition)
        version = sessions.selected_version(run.raw_client)
        command = NativeEnvironmentCommand(
            request_id=material_digest({"routine_environment": run.agent_id, "version": version}),
            expected_agent_version=version, idle_only=True)
        authorize = self._authorization(run, definition)
        if sessions.guard.enforce:
            return self._switched(sessions, run.raw_client, command, authorize, run.rid), None
        return sessions._destination(run.raw_client, version, authorize), command

    def _new_intent(self, run, definition, home, current):
        control, composition = run.control, run.composition
        scheduled = _occurrence(definition.schedule, run.command.scheduled_for, control.runtime._now())
        if scheduled < definition.approved_at:
            raise Problem(409, "ROUTINE_OCCURRENCE_STALE", "an unregistered occurrence predating approval cannot be backfilled")
        # The model the owner runs in the routine's conversation, not the project default.
        submitted = NativeAgentCommand(
            request_id=run.rid, conversation_id=definition.conversation_id, content=definition.content,
            model=home.capture.model.id)
        # Settings come from the conversation the owner approved the routine in, never the Team's current
        # new-conversation template: role, skills, capabilities and channel stay the approved ones.
        capture = resolve_routine_capture(
            control, composition.assistant.authority, submitted, conversation=home, authorize=current)
        return self._reserve(control, run.agent_id, definition, NativeRoutineSubmit(
            command=submitted, capture=capture,
            routine=routine_origin_for(definition, scheduled, conversation_id=definition.conversation_id),
            state_profile=turn_profile(capture, conversation=home)))

    def _advance_environment(self, run, sessions, command, submission, current):
        """Its progress while the environment is not ready, None once it is."""
        try:
            environment = sessions.advance(run.raw_client, command, before_send=current)
            if environment.state not in {"ready", "current"}:
                # The next minute's tick re-sends this occurrence; nothing reads a progress token any more.
                return NativeRoutineDispatch(
                    purpose="original-routine-environment-progress", routine_id=run.command.routine_id,
                    scheduled_for=run.command.scheduled_for, request_id=run.rid,
                    conversation_id=submission.routine.conversation_id, status="environment_pending")
        except Problem as error:
            raise Problem(error.status, "NATIVE_ROUTINE_UNCONFIRMED",
                          "the original environment is not ready; its routine was not resubmitted",
                          request_id=run.rid, environment_code=error.body["error"]["code"]) from None
        return None

    def _submit(self, run, client, submission, original, conversation, current):
        try:
            receipt, _ = submit_native_turn(
                run.composition, client, submission.command, submission.capture if original is None else original.capture,
                routine=submission.routine, original=original, conversation=conversation, before_send=current)
        except Problem as error:
            if error.status < 500 and not older_image(run.composition, run.control, client, error):
                raise
            raise Problem(503, "NATIVE_ROUTINE_UNCONFIRMED",
                          "read the original occurrence; do not replace its RID or replay unknown effects",
                          request_id=run.rid) from None
        return self._finished(run, receipt)

    def _finished(self, run, receipt):
        NativeTurnGateway._accounted(run.control, (receipt, None), run.composition)
        if self.results is None or receipt.status not in FINAL:
            self._settle(run.control, receipt)
        else:
            self._owed[receipt.request_id] = (run.control, receipt)
        return self._dispatch(receipt)

    def outlook(self, ended, occurrence):
        """What the owner needs after a run that is not done: when it runs next (not for a one-time routine), and whether
        the assistant got tools or skills the run did not have. Nothing when the routine is off or cannot be read."""
        try:
            control = self.owner.for_agent(ended.agent_id).runtime.work_policy
            current = self._current_definition(control, ended.agent_id, occurrence.routine_id)
            selected = current_selection(control.store, control.policy)
        except Problem:
            return {}
        if not current.enabled or isinstance(current.schedule, NativeOnceSchedule):
            return {}
        now, used = (None if selected is None else selected.command.template), ended.capture.template
        return {"again": next_daily_run(current.schedule, control.runtime._now()),
                "older": now is not None and not (set(now.settings.capabilities) <= set(used.settings.capabilities)
                                                  and set(now.skills) <= set(used.skills))}

    def send_owed(self, note, clock=monotonic):
        """The clock's last step (ADR-0020): settle each ended run that owes Teams nothing, and send the results owed
        until ``SEND_BUDGET_SECONDS`` have passed: a relay that hangs takes one send, not one per run. A result still owed keeps its occurrence pending, so the
        next tick lists it again. ``note``: the clock's log; one failure never holds up another run."""
        owed, self._owed = self._owed, {}
        deadline = clock() + SEND_BUDGET_SECONDS
        for rid, (control, receipt) in owed.items():
            try:
                if self.results.routine_ended(receipt, send=clock() < deadline):
                    self._settle(control, receipt)
            except Exception as error:
                code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
                note(("result", rid), code, "FA_NATIVE_ROUTINE_CLOCK_RESULT agent=%s rid=%s code=%s",
                     receipt.agent_id[:8], rid[:8], code)
