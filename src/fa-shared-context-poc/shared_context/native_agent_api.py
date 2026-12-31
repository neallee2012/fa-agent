"""Native-only Agent relay. The receiver's own N1 RID is its acceptance and execution authority."""

from __future__ import annotations

import logging
import os
from time import monotonic

from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTasks
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _log_request_failure, _principal_dependency, _response
from .behavior_agent_message_wire import AgentMessageRecipient
from .behavior_auth import BehaviorPrincipal
from .behavior_foundry import FoundryHttpClient, MAX_NATIVE_TURN_HTTP_BYTES
from .behavior_native_capture import resolve_agent_capture
from .behavior_native_agent_wire import (
    NATIVE_AGENT_PREFIX as PREFIX, NativePeerDirectory, NativeRelayAcceptance,
    NativeRelayReadResult, NativeRelayResult, NativeRelaySend, NativeSourceTasks, NativeSourceTasksRead,
    relay_acceptance_scope,
)
from .behavior_native_turn_api import NativeTurnGateway, continuation_owns_outcome, follow_older_image
from .behavior_native_responses_api import submit_native_turn
from .behavior_native_sessions import native_sessions
from .behavior_native_turn_wire import (
    NativeAgentCommand, NativeAgentReceive, NativeConversationRead, NativeRead, NativeReceipt, NativeResult,
)
from .behavior_server_config import ServerAgentScope
from .behavior_team_registry import resolve_agent_scope, team_recipient_ids, team_recipient_ready
from .behavior_work_target import selected_targets
from .errors import Problem
from .native_agent_relay import (
    message_identifier, message_material_digest, outcome_reference, prepare_outcome, prepare_request, prepare_result,
    queued_command_matches, queued_request_matches,
)
from .native_relay_quota import NativeRelayQuota
from .native_task_observer import NativeTaskObserver
from .storage import TableRepository


def _wake_request_differs(receipt, original, result, request):
    source, sent = receipt.source, request.source
    return (result.conversation_id != source.sender.conversation_id
            or sent.message_id != source.in_reply_to
            or message_material_digest(request) != original.payload_sha256
            or sent.sender.agent_id != receipt.agent_id
            or sent.sender.conversation_id != receipt.conversation_id
            or source.continuation is not None and source.continuation != sent.sender
            or sent.root_id != source.root_id or sent.root != source.root)


def _wake_result_differs(source, result):
    if source.kind == "agent_result":
        return result.status != "completed" or result.delegation is not None or result.result != source.result
    return source.kind == "agent_notice" and outcome_reference(result) != source.outcome


def _is_final_turn(command, sender, completed):
    if (sender is None or sender.conversation_id != command.conversation_id
            or sender.delegation is not None or sender.queued_relay is not None):
        return False
    if completed:
        return sender.status == "completed" and sender.result is not None
    return sender.status in {"unknown", "busy_refused"}


def _member_refused(error):
    """Hosted refuses a lane it has not enabled with 403 before creating any receipt; the API's own platform 403
    (no automatic_retry flag) is a credential problem, not a member refusal."""
    code = error.body["error"]["code"]
    return (error.status == 409 and code in {"NATIVE_TURNS_DISABLED", "NATIVE_SESSION_CHANGED"}
            or error.status == 403 and code == "NATIVE_TURNS_DISABLED"
            and error.body["error"].get("automatic_retry") is False)


class NativeAgentRelayGateway:
    def __init__(self, composition, *, enabled, repository=None):
        self.owner = getattr(composition, "_agent_message_owner", None) or composition
        self.enabled, self.repository = enabled, repository

    def _sender_scope(self, principal: BehaviorPrincipal) -> ServerAgentScope:
        if not self.enabled:
            raise Problem(503, "NATIVE_TURNS_DISABLED", "native Agent messaging is not enabled")
        principal.require(principal.team, "submit")
        config = self.owner.config
        if principal.kind != "agent" or principal.tenant_id != str(config.identity.tenant_id):
            raise Problem(403, "NATIVE_AGENT_SOURCE_INVALID", "a verified Agent identity is required")
        target = next((target for target in config.targets if target.agent_oid == principal.oid), None)
        identifier = target.agent_id if target is not None else principal.actor_id
        scope = resolve_agent_scope(self.owner.runtime.store, config, identifier)
        if (str(scope.identity.oid) != principal.oid or scope.identity.actor != principal.actor_id
                or scope.team_id != principal.team):
            raise Problem(403, "NATIVE_AGENT_SOURCE_INVALID", "the verified Agent differs from its server scope")
        return scope

    def _client(self, scope, *, prepared=True, dispatch=False):
        """``dispatch``: work is delivered to this Agent's session, so (like an owner submit) the endpoint selector
        is read in this request rather than reused from the last ``SELECTOR_CHECK_SECONDS``."""
        composition = self.owner.for_agent(scope.target.agent_id)
        control = composition.runtime.work_policy
        targets = selected_targets(control.store, composition.config, agent_id=scope.target.agent_id)
        if len(targets) != 1 or targets[0].agent_oid != scope.identity.oid:
            raise Problem(403, "NATIVE_STATE_SCOPE", "one original server-selected Agent target is required")
        clients = [client for client in composition.clients
                   if isinstance(client, FoundryHttpClient) and client.target.executor_id == targets[0].executor_id]
        if len(clients) != 1:
            raise Problem(503, "NATIVE_EXECUTION_UNAVAILABLE", "the original native transport is unavailable")
        original = clients[0].for_target(targets[0])
        if not prepared:
            return composition, original
        return composition, native_sessions(composition).current(
            original, checked_since=monotonic() if dispatch else None)

    def _quota(self, principal):
        repository = self.repository
        if repository is None:
            repository = TableRepository(self.owner.clients[0])
        quota = NativeRelayQuota(repository, tenant_id=principal.tenant_id, team_id=principal.team)
        if quota.partition_key == self.owner.config.table.scope.partition_key:
            raise Problem(503, "NATIVE_RELAY_QUOTA_INVALID", "relay metadata must not share the legacy inventory partition")
        return quota

    def _original_source(self, principal, receipt, *, client=None):
        if receipt.continuation is not None:
            if client is None:
                _, client = self._client(self._sender_scope(principal))
            return self._original_source(principal, self._recovery_source(receipt, client), client=client)
        source = receipt.source
        if source is None:
            return
        identifier = source.message_id if source.kind == "agent_request" else source.in_reply_to
        original = self._reservation(self._quota(principal), source.root_id, identifier)
        if original is None:
            raise Problem(403, "AGENT_MESSAGE_ROOT_DENIED", "the inherited root has no original relay reservation")
        if source.kind == "agent_request":
            if original.payload_sha256 != message_material_digest(receipt):
                raise Problem(403, "AGENT_MESSAGE_ROOT_DENIED", "the received request differs from its original reservation")
        else:
            self._require_original_wake(principal, receipt, original)

    def _require_original_wake(self, principal, receipt, original):
        """Ask the peer itself: a wake only stands for the request this Agent reserved and the peer's own final turn."""
        source = receipt.source
        peer = self._recipient(principal, source.sender.agent_id)
        _, client = self._client(peer)
        result = self._original(client, source.sender.request_id)
        request = None if result is None else self._reply_request(result, client)
        if (result is None or request is None or _wake_request_differs(receipt, original, result, request)
                or _wake_result_differs(source, result)):
            raise Problem(403, "AGENT_MESSAGE_ROOT_DENIED", "the wake must retain its original request and result")

    @staticmethod
    def _reservation(quota, root_id, message_id):
        return next((item for item in quota.read(root_id).messages if item.message_id == message_id), None)

    def _recipient(self, principal, agent_id):
        # Only this recipient's rows: the whole Team is read for directory(), never per message.
        return team_recipient_ready(self.owner.runtime.store, self.owner.config, agent_id,
                                    sender_oid=principal.oid, team_id=principal.team)

    def directory(self, principal):
        self._sender_scope(principal)
        return NativePeerDirectory(agents=tuple(
            AgentMessageRecipient(agent_id=identifier, display_name=name)
            for identifier, name in team_recipient_ids(
                self.owner.runtime.store, self.owner.config, sender_oid=principal.oid, team_id=principal.team)))

    @staticmethod
    def _original(client, rid):
        try:
            return NativeTurnGateway._invoke(client, NativeRead(request_id=rid))[0]
        except Problem as error:
            if error.status == 404 and error.body["error"]["code"] == "NATIVE_RID_MISSING":
                return None
            raise

    def _recovery_source(self, receipt, client):
        from .behavior_native_turn_wire import check_continuation_link
        from .native_continuation_wire import MAX_AUTOMATIC_CONTINUATIONS
        current = receipt
        for _ in range(MAX_AUTOMATIC_CONTINUATIONS):
            if current.continuation is None:
                return current
            original = self._original(client, current.continuation.continuation_of)
            if original is None:
                raise Problem(409, "NATIVE_CONTINUATION_CONFLICT", "the original continuation source is missing")
            check_continuation_link(current, original)
            current = original
        if current.continuation is not None:
            raise Problem(409, "NATIVE_CONTINUATION_LIMIT", "the original continuation chain exceeds its bound")
        return current

    @staticmethod
    def _continuation_pending(receipt, client):
        return continuation_owns_outcome(receipt, lambda command: NativeTurnGateway._invoke(client, command)[0])

    def _reply_request(self, receipt, client):
        """Walk only this Agent/CID's verified delegation continuations, not a new conversation or task."""
        current, seen = self._recovery_source(receipt, client), set()
        while current.source is not None and current.source.kind != "agent_request":
            link = current.source.continuation
            if link is None:
                return None
            if (link.agent_id != receipt.agent_id or link.conversation_id != receipt.conversation_id
                    or link.request_id in seen):
                raise Problem(403, "AGENT_MESSAGE_REPLY_DENIED", "the original delegation continuation differs")
            seen.add(link.request_id)
            previous = self._original(client, link.request_id)
            if (previous is None or previous.conversation_id != receipt.conversation_id
                    or previous.delegation is None
                    or previous.delegation.message_id != current.source.in_reply_to
                    or previous.delegation.recipient_agent_id != current.source.sender.agent_id
                    or previous.delegation.conversation_id != current.source.sender.conversation_id):
                raise Problem(403, "AGENT_MESSAGE_REPLY_DENIED", "the result has no original delegation receipt")
            current = self._recovery_source(previous, client)
        return current if current.source is not None and current.source.kind == "agent_request" else None

    @staticmethod
    def _accepted(receipt: NativeReceipt, *, source=None):
        return NativeRelayAcceptance(
            message_id=receipt.request_id, recipient_agent_id=receipt.agent_id,
            conversation_id=receipt.conversation_id, submit_digest=receipt.submit_digest, status=receipt.status,
            state_profile=receipt.state_profile, response_id=receipt.response_id, dispatch=receipt.dispatch,
            source_conversation_id=None if source is None else source.conversation_id,
            source_request_id=None if source is None else source.request_id)

    def _sender_command(self, principal, command):
        scope = self._sender_scope(principal)
        changed = None
        try:
            composition, client = self._client(scope)
        except Problem as error:
            if error.body["error"]["code"] != "NATIVE_SESSION_CHANGED":
                raise
            changed = error
            composition, base = self._client(scope, prepared=False)
            client = native_sessions(composition).reader(base)
        NativeTurnGateway._legacy(composition.runtime.work_policy, command.conversation_id)
        sender = self._original(client, command.request_id)
        if sender is None or sender.conversation_id != command.conversation_id:
            raise Problem(403, "NATIVE_AGENT_SOURCE_INVALID", "the original native sender turn is required")
        if not queued_command_matches(sender, command):
            if changed is not None:
                raise changed
            NativeTurnGateway._same_session(client, sender)
        self._original_source(principal, sender, client=client)
        return scope, client, sender

    @staticmethod
    def _waiting(call):
        """ADR-0009 2d-i (``FA_NATIVE_SESSION_GUARD_ENFORCE``): an Agent-to-Agent delivery that meets the recipient's
        switch (503 ``AGENT_VERSION_FOLLOWING``/``NATIVE_ADMISSION_PENDING``, nothing accepted) is resent in this
        request (``wait_in_request``) before the sender is told to retry only the original message."""
        from .behavior_native_turn_api import wait_in_request
        from .native_binding import session_guard_enforced
        return wait_in_request(call, enforce=session_guard_enforced())

    def send(self, principal: BehaviorPrincipal, command: NativeRelaySend, *, defer=None) -> NativeRelayAcceptance:
        """``defer`` takes B's first Responses POST to run after this acceptance reply; A's follow stays the fallback."""
        return self._waiting(lambda: self._send(principal, command, defer=defer))

    def _send_target(self, principal, command, sender, identifier):
        """This message's recipient and saved receipt. Every refusal here means nothing was delivered by this attempt."""
        try:
            recipient = self._recipient(principal, command.message.recipient_agent_id)
            peer, client = self._client(recipient, dispatch=True)
            original = self._original(client, identifier)
            if sender.queued_relay is not None and original is None and not queued_request_matches(sender, command):
                raise Problem(403, "NATIVE_AGENT_SOURCE_INVALID", "only the original queued command may be delivered")
            if sender.delegation is not None and (
                    original is None
                    or relay_acceptance_scope(sender.delegation) != relay_acceptance_scope(self._accepted(original))):
                raise Problem(503, "NATIVE_RELAY_OUTCOME_UNKNOWN",
                              "the retained acceptance requires its original receiver record; never send another message")
        except Problem as error:
            code = error.body["error"]["code"]
            if code == "NATIVE_SESSION_CHANGED":
                raise Problem(503, "AGENT_VERSION_FOLLOWING",
                              "the recipient needs its published environment; retain the original message") from None
            if code not in {
                "AGENT_MESSAGE_RECIPIENT_NOT_READY",
                "NATIVE_TURNS_DISABLED", "NATIVE_EXECUTION_UNAVAILABLE",
            }:
                raise
            logging.getLogger(__name__).warning("NATIVE_RELAY_RECIPIENT_UNAVAILABLE cause=%s", code)
            raise Problem(
                error.status, "NATIVE_RELAY_RECIPIENT_UNAVAILABLE",
                "the recipient cannot currently receive; this attempt added no delivery; prior outcomes remain unconfirmed",
            ) from None
        return recipient, peer, client, original

    @staticmethod
    def _group_request(principal, quota, message):
        if os.environ.get("FA_NATIVE_GROUPS_ENABLED") != "1":
            return None
        from .native_groups import NativeGroupStore
        groups = NativeGroupStore(quota.repository, tenant_id=principal.tenant_id, team_id=principal.team)
        groups.relay_request(message)
        return groups

    def _send(self, principal: BehaviorPrincipal, command: NativeRelaySend, *, defer=None) -> NativeRelayAcceptance:
        command = NativeRelaySend.model_validate_json(command.model_dump_json())
        sender_scope, sender_client, sender = self._sender_command(principal, command)
        identifier = message_identifier(principal, sender, command.tool_call_id)
        recipient, peer, client, original = self._send_target(principal, command, sender, identifier)
        if original is None:
            client = native_sessions(peer).admission(client, request_id=identifier, resolved=True)
        quota = self._quota(principal)

        def dispatch(retained):
            capture = (retained.capture if retained is not None else resolve_agent_capture(
                peer.runtime.work_policy, peer.assistant.authority, principal, recipient,
                NativeAgentCommand(request_id=identifier, content=command.message.content)))
            message = prepare_request(principal, sender_scope, sender, recipient, capture, command.message,
                                      tool_call_id=command.tool_call_id, original=retained)
            material = message_material_digest(message)
            if retained is None:
                quota.reserve_message(message.source.root_id, identifier, material)
            else:
                allowed = self._reservation(quota, message.source.root_id, identifier)
                if allowed is None or allowed.payload_sha256 != material:
                    raise Problem(403, "AGENT_MESSAGE_ROOT_DENIED", "the original relay allowance must name this message")
                if retained.status != "accepted":
                    # A resend is the retry of a usage write that failed on an earlier send (idempotent per RID).
                    NativeTurnGateway._accounted(peer.runtime.work_policy, (retained, None), peer)
                    return self._accepted(retained)
            groups = self._group_request(principal, quota, message)
            try:
                received, _ = submit_native_turn(
                    peer, client, message.command, message.capture, source=message.source, original=retained,
                    defer=defer if retained is None else None,
                    before_send=lambda: principal.require(recipient.team_id, "submit"))
            except Problem as error:
                code = error.body["error"]["code"]
                if (groups is not None and retained is None and _member_refused(error)
                        and self._original(client, identifier) is None):
                    groups.refused_request(message, code)
                if code == "NATIVE_EXECUTION_UNAVAILABLE" and error.body["error"].get("not_dispatched") is True:
                    # The recipient waits for an earlier SDK runtime to exit: the sender waits and resends this message.
                    logging.getLogger(__name__).warning("NATIVE_RELAY_RECIPIENT_UNAVAILABLE cause=%s", code)
                    raise Problem(503, "NATIVE_RELAY_RECIPIENT_UNAVAILABLE",
                                  "the recipient cannot currently receive; this attempt added no delivery") from None
                follow_older_image(peer, peer.runtime.work_policy, client, error)
                raise
            NativeTurnGateway._accounted(peer.runtime.work_policy, (received, None), peer)
            return self._accepted(received)

        try:
            return dispatch(original)
        except Problem as error:
            if (original is not None or error.status != 409
                    or error.body["error"]["code"] != "NATIVE_RID_CONFLICT"):
                raise
            retained = self._original(client, identifier)
            if retained is None:
                raise
            return dispatch(retained)

    def environment(self, principal, command, *, observe=False):
        from .native_environment_sync import automatic_environment_command

        command = NativeRelaySend.model_validate_json(command.model_dump_json())
        _sender_scope, _sender_client, sender = self._sender_command(principal, command)
        if ((sender.status != "started" or sender.queued_relay is not None)
                and not queued_request_matches(sender, command) or sender.cancel_requested):
            raise Problem(403, "NATIVE_AGENT_SOURCE_INVALID", "the original queued sender is no longer executing")
        recipient = self._recipient(principal, command.message.recipient_agent_id)
        peer, client = self._client(recipient, prepared=False)
        sessions = native_sessions(peer)
        operation = automatic_environment_command(client.target, sessions.selected_version(client))

        def current():
            self._sender_scope(principal)
            if self._recipient(principal, command.message.recipient_agent_id) != recipient:
                raise Problem(403, "NATIVE_STATE_SCOPE", "the original recipient scope changed")
            policy = peer.runtime.work_policy.installed()
            if policy != peer.runtime.work_policy.policy or not policy.active or not policy.read_enabled:
                raise Problem(403, "WORK_POLICY_REVOKED", "the recipient's original policy is no longer active")

        current()
        view = (sessions.observe_automatic(client, operation, before_send=current) if observe else
                sessions.advance(client, operation, before_send=current))
        if not observe and view.state == "ready" and view.files_manifest_sha256 is not None:
            current()
            try:
                # A ready handoff delivers work: the selector is read in this request.
                NativeTurnGateway._signal_ready_handoffs(sessions.current(client, checked_since=monotonic()), view)
            except Problem as error:
                logging.getLogger(__name__).warning(
                    "NATIVE_CONTINUATION_HANDOFF_PENDING code=%s", error.body["error"]["code"])
        return view

    def continue_original(self, principal, command: NativeRelayResult):
        return self._waiting(lambda: self._continued(principal, command))

    def _continued(self, principal, command: NativeRelayResult):
        from .behavior_native_capture import resolve_continuation_capture
        from .behavior_native_turn_wire import NativeContinuationRead
        from .native_continuation_wire import CONTINUATION_STOP_STATUS

        scope = self._sender_scope(principal)
        composition, client = self._client(scope, dispatch=True)
        control = composition.runtime.work_policy
        NativeTurnGateway._legacy(control, command.conversation_id)
        source = self._original(client, command.request_id)
        if source is None or source.conversation_id != command.conversation_id or source.status != "unknown":
            raise Problem(409, "NATIVE_CONTINUATION_CONFLICT", "the original interrupted input is required")
        view, _ = NativeTurnGateway._invoke(client, NativeContinuationRead(request_id=source.request_id))
        if (view.state == "blocked" or view.request_id is None or view.continuation is None
                or view.continuation.source_submit_digest != source.submit_digest):
            raise Problem(CONTINUATION_STOP_STATUS.get(view.failure_code, 409),
                          view.failure_code or "NATIVE_CONTINUATION_CONFLICT",
                          "the original recovery intent does not permit a new input")
        existing = self._original(client, view.request_id)
        if existing is not None and existing.status != "accepted":
            return NativeTurnGateway._accounted(control, (existing, None), composition)[0]
        conversation, _ = NativeTurnGateway._invoke(client, NativeConversationRead(
            conversation_id=source.conversation_id))
        resumed = source.command.model_copy(update={
            "request_id": view.request_id, "conversation_id": source.conversation_id})
        fresh = resolve_continuation_capture(
            control, composition.assistant.authority, principal, source, resumed, conversation)

        def current():
            self._sender_scope(principal)
            policy = control.installed()
            if policy != control.policy or not policy.active or not policy.read_enabled:
                raise Problem(403, "WORK_POLICY_REVOKED", "the original Agent policy is no longer active")
            if source.routine is not None:
                from .native_routine_wire import NativeRoutineCheck
                from .native_routines import NativeRoutineService
                NativeRoutineService(self.owner, enabled=self.enabled).check(principal, NativeRoutineCheck(
                    request_id=source.routine.request_id, conversation_id=source.conversation_id,
                    definition_sha256=source.routine.occurrence.definition_sha256))

        try:
            submitted = submit_native_turn(
                composition, client, resumed, existing.capture if existing is not None else fresh,
                source=source.source, routine=source.routine, continuation=view.continuation,
                original=existing, conversation=conversation, before_send=current)
        except Problem as error:
            follow_older_image(composition, control, client, error)
            raise
        return NativeTurnGateway._accounted(control, submitted, composition)[0]

    def result(self, principal: BehaviorPrincipal, command: NativeRelayResult, *, defer=None) -> NativeRelayAcceptance:
        return self._return_outcome(principal, command, completed=True, defer=defer)

    def outcome(self, principal: BehaviorPrincipal, command: NativeRelayResult, *, defer=None) -> NativeRelayAcceptance:
        return self._return_outcome(principal, command, completed=False, defer=defer)

    def _return_outcome(self, principal, command, *, completed, defer=None):
        return self._waiting(lambda: self._returned(principal, command, completed=completed, defer=defer))

    def _admitted_request(self, principal, sender, sender_client):
        """The upstream request this turn answers, only if the relay really admitted that exact request."""
        request = self._reply_request(sender, sender_client)
        if request is None:
            raise Problem(403, "AGENT_MESSAGE_REPLY_DENIED", "this outcome has no upstream peer request")
        source = request.source
        admitted = self._reservation(self._quota(principal), source.root_id, source.message_id)
        if admitted is None or admitted.payload_sha256 != message_material_digest(request):
            raise Problem(403, "AGENT_MESSAGE_ROOT_DENIED", "the result must belong to the original relayed request")
        return request

    def _publish_group_outcome(self, principal, command):
        """A group is published before the asker is resolved; a failed publication leaves the outcome returnable."""
        if os.environ.get("FA_NATIVE_GROUPS_ENABLED") == "1":
            from .native_group_api import NativeGroupGateway
            try:
                NativeGroupGateway(self.owner, enabled=True, repository=self.repository).complete(principal, command)
            except Problem as error:
                logging.getLogger(__name__).warning(
                    "NATIVE_GROUP_PUBLICATION_PENDING code=%s", error.body["error"]["code"])

    @staticmethod
    def _admit_return(principal, recipient, target, client, source):
        """The first return of an outcome: a new turn in the asker's conversation, under a fresh capture."""
        client = native_sessions(target).admission(client, request_id=source.message_id, resolved=True)
        conversation = NativeTurnGateway._invoke(
            client, NativeConversationRead(conversation_id=source.sender.conversation_id))[0]
        NativeTurnGateway._same_session(client, conversation)
        capture = resolve_agent_capture(
            target.runtime.work_policy, target.assistant.authority, principal, recipient,
            NativeAgentCommand(request_id=source.message_id, conversation_id=source.sender.conversation_id,
                               model=conversation.capture.model.id, content="Original peer result notification."),
            conversation=conversation)
        return client, conversation, capture

    def _returned(self, principal, command, *, completed, defer=None):
        command = NativeRelayResult.model_validate_json(command.model_dump_json())
        scope = self._sender_scope(principal)
        sender_composition, sender_client = self._client(scope)
        NativeTurnGateway._legacy(sender_composition.runtime.work_policy, command.conversation_id)
        sender = self._original(sender_client, command.request_id)
        if not _is_final_turn(command, sender, completed):
            raise Problem(403, "AGENT_MESSAGE_REPLY_DENIED", "the original final peer outcome is required")
        if not completed and self._continuation_pending(sender, sender_client):
            raise Problem(409, "NATIVE_CONTINUATION_PENDING", "the original result awaits its bounded continuation")
        request = self._admitted_request(principal, sender, sender_client)
        self._publish_group_outcome(principal, command)
        source = request.source
        recipient = self._recipient(principal, source.sender.agent_id)
        target, client = self._client(recipient, dispatch=True)
        NativeTurnGateway._legacy(target.runtime.work_policy, source.sender.conversation_id)
        original = self._original(client, source.message_id)
        conversation = None
        if original is None:
            client, conversation, capture = self._admit_return(principal, recipient, target, client, source)
        else:
            capture = original.capture
        if completed:
            page = NativeTurnGateway._invoke(
                sender_client, NativeResult(conversation_id=sender.conversation_id, request_id=sender.request_id))[0]
            if page.result != sender.result:
                raise Problem(409, "NATIVE_RESULT_INCOMPLETE", "the result page differs from the completed original turn")
            message = prepare_result(principal, scope, sender, recipient, capture, sender.result,
                                     page.text if page.complete else None, request=request)
        else:
            message = prepare_outcome(principal, scope, sender, recipient, capture, request=request)
        try:
            received, _ = submit_native_turn(
                target, client, message.command, message.capture, source=message.source,
                original=original, conversation=conversation, defer=defer if original is None else None,
                before_send=lambda: principal.require(recipient.team_id, "submit"))
        except Problem as error:
            follow_older_image(target, target.runtime.work_policy, client, error)
            raise
        # Also on a resend of a finished original: it is the retry of a usage write that failed earlier.
        NativeTurnGateway._accounted(target.runtime.work_policy, (received, None), target)
        return self._accepted(received, source=sender)

    def read_result(self, principal: BehaviorPrincipal, command: NativeRelayReadResult):
        command = NativeRelayReadResult.model_validate_json(command.model_dump_json())
        scope = self._sender_scope(principal)
        composition, client = self._client(scope)
        NativeTurnGateway._legacy(composition.runtime.work_policy, command.conversation_id)
        turn = self._original(client, command.request_id)
        if (turn is None or turn.conversation_id != command.conversation_id or turn.source is None
                or turn.source.kind != "agent_result" or command.part >= turn.source.result.text_parts):
            raise Problem(403, "AGENT_MESSAGE_READ_DENIED", "only this turn's original peer result is readable")
        self._original_source(principal, turn)
        source = turn.source
        peer_scope = self._recipient(principal, source.sender.agent_id)
        _, peer_client = self._client(peer_scope)
        page = NativeTurnGateway._invoke(peer_client, NativeResult(
            conversation_id=source.sender.conversation_id, request_id=source.sender.request_id, part=command.part))[0]
        if page.result != source.result:
            raise Problem(409, "NATIVE_RESULT_INCOMPLETE", "the original received result reference changed")
        return page

    def dispatch_waiting(self, principal: BehaviorPrincipal, command: NativeRelayResult):
        """ADR-0009 §7a (s): the Agent's own Hosted session asks for the Responses request of one of
        its accepted messages that just took its conversation slot in Hosted (one that waited behind a left receipt,
        or an adopted one). Hosted can not send a Responses request to itself, and a caller such as the Teams relay
        stops polling after 110 s, so without this the message would wait at ``needs_response`` until the next touch.

        Sent exactly as the owner's reconcile sends it: the same RID and original bytes, through the same
        ``_send_response``, only while Hosted reports ``needs_response`` for this Agent's current session; anything
        else (already sent, started, ended, another session) is returned as read, with nothing sent.

        Like every owner send (``NativeTurnGateway._context(..., "submit")``), the Agent's current
        owner work policy is read again before the billable POST (and once more right before it); a revoked or
        inactive policy is 403 ``WORK_POLICY_REVOKED`` with nothing sent; Hosted leaves the message ``accepted``,
        as an owner send under that policy does, and it is sent once the policy is restored."""
        from .behavior_native_responses_api import _send_response, platform_client
        from .native_responses_wire import NATIVE_RESPONSES_PROFILE

        command = NativeRelayResult.model_validate_json(command.model_dump_json())
        scope = self._sender_scope(principal)
        composition, client = self._client(scope)
        control = composition.runtime.work_policy

        def current():
            self._sender_scope(principal)
            policy = control.installed()
            if policy != control.policy or not policy.active or not policy.read_enabled:
                raise Problem(403, "WORK_POLICY_REVOKED", "the original Agent policy is no longer active")

        original, _ = NativeTurnGateway._invoke(client, NativeRead(request_id=command.request_id))
        if (original.agent_id != scope.target.agent_id or original.conversation_id != command.conversation_id
                or original.state_profile != NATIVE_RESPONSES_PROFILE):
            raise Problem(409, "NATIVE_STATE_SCOPE", "only this Agent's own waiting Responses message is sent")
        NativeTurnGateway._same_session(client, original)
        if original.status != "accepted" or original.dispatch is None or original.dispatch.state != "needs_response":
            return original
        current()
        observed, _ = _send_response(client, platform_client(composition, client), original, before_send=current)
        logging.getLogger(__name__).warning("NATIVE_WAITING_RESPONSE_SENT rid_prefix=%s status=%s",
                                            original.request_id[:8], observed.status)
        return NativeTurnGateway._accounted(composition.runtime.work_policy, (observed, None), composition)[0]

    async def source_tasks(self, principal, command):
        """ADR-0009: whether the calling Agent's old session still has work, read with the API's identity because
        Foundry refuses the new session's own read. The Agent comes from the verified caller, never the body."""
        _, client = await run_in_threadpool(lambda: self._client(self._sender_scope(principal), prepared=False))

        async def token():
            return await run_in_threadpool(client._bearer_token)

        observer = NativeTaskObserver(client.target.project_endpoint, client.target, token)
        return NativeSourceTasks(quiet=await observer.quiet(
            command.source_session_id, task_id=command.task_id, include_responses=command.include_responses))


def install_native_agent_routes(app, composition, *, enabled, repository=None):
    from .realtime_push import agent_id_of, realtime_publisher
    gateway = NativeAgentRelayGateway(composition, enabled=enabled, repository=repository)
    identity = _principal_dependency(composition.verifier)
    publisher = realtime_publisher(composition)

    def relayed(principal, event_type):
        """Hint after the recipient's original turn is admitted (send) or the peer's terminal outcome woke the
        original sender (result/outcome); IDs only, both Agents in the verified sender's Team."""
        if publisher is None:
            return None

        def after(accepted):
            ids = dict(agent_id=accepted.recipient_agent_id, conversation_id=accepted.conversation_id,
                       request_id=accepted.message_id, sender_agent_id=agent_id_of(composition, principal))
            if event_type == "agent.received":
                publisher.notify(principal.team, event_type, **ids, status=accepted.status)
            else:
                publisher.notify(principal.team, event_type, **ids, source_request_id=accepted.source_request_id)
        return after

    async def reply(call, *, accepted=False, after=None, background=None):
        try:
            result = await run_in_threadpool(call)
        except Problem as error:
            code = error.body["error"]["code"]
            if error.status == 503 and code == "NATIVE_RESPONSE_UNCONFIRMED":
                logging.getLogger(__name__).warning("NATIVE_AGENT_RESPONSE_UNCONFIRMED")
                return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"}, content={"error": {
                    "code": code, "message": "The original Responses handoff is unconfirmed.",
                    "reconcile_original": True, "automatic_retry": False,
                }})
            if error.status != 503 or code not in {"AGENT_VERSION_FOLLOWING", "NATIVE_ADMISSION_PENDING"}:
                raise
            logging.getLogger(__name__).warning("NATIVE_AGENT_VERSION_PENDING code=%s", code)
            return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"}, content={"error": {
                "code": code,
                "message": "The recipient is changing environments; retry only the original message.",
                "accepted": False, "automatic_retry": False,
            }})
        response = _response(result, max_bytes=MAX_NATIVE_TURN_HTTP_BYTES)
        response.headers["Cache-Control"] = "no-store"
        response.status_code = 202 if accepted else 200
        if after is not None:
            after(result)
        if background is not None and background.tasks:
            # Starlette runs these only after the whole acceptance body was sent.
            response.background = background
        return response

    @app.get(PREFIX + "/recipients")
    async def directory(principal=Depends(identity)):
        return await reply(lambda: gateway.directory(principal))

    @app.post(PREFIX + "/send")
    async def send(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeRelaySend, max_body_bytes=16 * 1024)
        after_reply = BackgroundTasks()
        try:
            return await reply(lambda: gateway.send(principal, command, defer=after_reply.add_task), accepted=True,
                               after=relayed(principal, "agent.received"), background=after_reply)
        except Problem as error:
            code = error.body["error"]["code"]
            if error.status == 409 and code == "NATIVE_GROUP_REPLY_REQUIRED":
                from .native_group_wire import NATIVE_GROUP_FAILURE_GUIDANCE
                _log_request_failure(request, code)
                return JSONResponse(status_code=409, headers={"Cache-Control": "no-store"}, content={"error": {
                    "code": code, "message": NATIVE_GROUP_FAILURE_GUIDANCE[code],
                    "automatic_retry": False, "reconcile_original": True,
                }})
            if code != "NATIVE_RELAY_RECIPIENT_UNAVAILABLE":
                raise
            return JSONResponse(status_code=error.status, headers={"Cache-Control": "no-store"}, content={"error": {
                "code": code,
                "message": "The recipient cannot currently receive; this attempt added no delivery. "
                           "Reconcile the same message ID; prior outcomes are unconfirmed.",
                "automatic_retry": False, "reconcile_original": True,
            }})

    @app.post(PREFIX + "/continue")
    async def continue_original(request: Request, principal=Depends(identity)):
        from .native_continuation_wire import CONTINUATION_STOP_STATUS
        command = await _body(request, NativeRelayResult)
        try:
            return await reply(lambda: gateway.continue_original(principal, command), accepted=True)
        except Problem as error:
            code = error.body["error"]["code"]
            if error.status != CONTINUATION_STOP_STATUS.get(code):
                raise
            _log_request_failure(request, code)
            return JSONResponse(status_code=error.status, headers={"Cache-Control": "no-store"}, content={"error": {
                "code": code, "message": "The original continuation was refused; reconcile its original admission.",
                "automatic_retry": False, "reconcile_original": True,
            }})

    @app.post(PREFIX + "/environment")
    async def recipient_environment(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeRelaySend, max_body_bytes=16 * 1024)
        return await reply(lambda: gateway.environment(principal, command))

    @app.post(PREFIX + "/environment/observe")
    async def observe_recipient_environment(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeRelaySend, max_body_bytes=16 * 1024)
        return await reply(lambda: gateway.environment(principal, command, observe=True))

    @app.post(PREFIX + "/result")
    async def result(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeRelayResult)
        after_reply = BackgroundTasks()
        return await reply(lambda: gateway.result(principal, command, defer=after_reply.add_task), accepted=True,
                           after=relayed(principal, "agent.replied"), background=after_reply)

    @app.post(PREFIX + "/outcome")
    async def outcome(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeRelayResult)
        after_reply = BackgroundTasks()
        return await reply(lambda: gateway.outcome(principal, command, defer=after_reply.add_task), accepted=True,
                           after=relayed(principal, "agent.replied"), background=after_reply)

    @app.post(PREFIX + "/read-result")
    async def read_result(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeRelayReadResult)
        return await reply(lambda: gateway.read_result(principal, command))

    @app.post(PREFIX + "/source-tasks")
    async def source_tasks(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeSourceTasksRead, max_body_bytes=1024)
        return _response(await gateway.source_tasks(principal, command))

    @app.post(PREFIX + "/waiting-dispatch")
    async def waiting_dispatch(request: Request, principal=Depends(identity)):
        command = await _body(request, NativeRelayResult, max_body_bytes=1024)
        try:
            return await reply(lambda: gateway.dispatch_waiting(principal, command))
        except Problem as error:
            code = error.body["error"]["code"]
            if (error.status, code) not in {(409, "NATIVE_SESSION_CHANGED"), (409, "NATIVE_STATE_SCOPE"),
                                            (403, "WORK_POLICY_REVOKED")}:
                raise
            # Named, so Hosted can tell "not caught up with the switch yet" (ask again) and "the owner's work policy
            # is revoked" (the message ends with that code) from a refusal; nothing was sent.
            _log_request_failure(request, code)
            return JSONResponse(status_code=error.status, headers={"Cache-Control": "no-store"}, content={"error": {
                "code": code, "message": "Nothing was sent for the original message.", "automatic_retry": False,
            }})
