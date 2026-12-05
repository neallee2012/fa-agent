"""ADR-0020 section 3 「誰觸發」: a background turn that raised an approval card has ended. Hosted reports the turn; the API
decides whether its result goes to the owner's Teams personal chat and sends it there at most once (``ResultNotice``).

Installed only with ``FA_NATIVE_HITL_RESULT_NOTICE=1`` beside ``FA_NATIVE_HITL_CARD_NOTICE=1`` (both default off). The
body names the ended turn only. The API reads the turn, its cards and their notices itself, and words the result as
``/teams-relay/v1/decisions`` does. A continuation's result is the root turn's row. The send wakes the notify relay the
card notice uses (``kind: result``) through the same ``NotifyRelayClient``.

The result text never goes into a log line or into a row. With ``FA_ALERT_SUGGESTION_CARD=1`` an alert result whose reply
ends with 「建議下一步」 items is followed by one more invocation (``kind: suggestions``) the relay shows as a button card;
an older relay refuses that body, and the result itself was already sent.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Literal

from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field, JsonValue
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _log_request_failure, _principal_dependency, _response
from .behavior_auth import BehaviorPrincipal
from .behavior_native_turn_api import NativeTurnGateway, configured_native_turns, continuation_owns_outcome
from .behavior_native_turn_wire import NativeRead, continuation_request_id
from .behavior_team_registry import resolve_agent_scope
from .behavior_wire import WireModel
from .errors import Problem
from .native_card_notice import RELAY_BUDGET, CardNotices, NotifyRelayClient, workbench_url
from .native_continuation_wire import MAX_AUTOMATIC_CONTINUATIONS
from .native_hitl_wire import (
    CARD_NOTICE_ENV, NATIVE_HITL_ERRORS, NATIVE_HITL_PREFIX, RESULT_NOTICE_ENV, RESULT_NOTICE_PATH,
    NativeHitlPendingQuery, NativeHitlTurn, _switch, card_notice_enabled, result_notice_enabled,
)
from .native_result_notice import (
    ALERT_RESULT_NOTICE_ENV, ResultNotices, Suggestion, alert_text, result_key, result_root, result_text, suggestions,
    suggestion_card_enabled,
)
from .native_teams_reach import NOTIFY_RELAYS_ENV, TeamsReach, notify_relays, reach_key
from .native_teams_relay import CHAT_PARTITION, TERMINAL, ended_reply, teams_relay_agents

# A workbench "allow by rule" is the owner's allow too.
ALLOWED = frozenset({"allow_once", "allow_rule"})
log = logging.getLogger(__name__)


class ResultNoticeReply(WireModel):
    state: Literal["not_needed", "inline", "sending", "sent", "gave_up"]
    reason: Literal["no_reference", "blocked", "failed"] | None = Field(
        default=None, exclude_if=lambda value: value is None)


class RelayResult(WireModel):
    """The ``invocations`` body: the API's words for the result, which the relay sends as they are."""

    kind: Literal["result"] = "result"
    reference: dict[str, JsonValue]
    text: str


class RelaySuggestions(WireModel):
    """The ``invocations`` body after an alert result was sent: its 「建議下一步」 items for one button card. ``notice``
    is the result's ``hr-`` key, which a press sends back."""

    kind: Literal["suggestions"] = "suggestions"
    reference: dict[str, JsonValue]
    notice: str
    suggestions: tuple[Suggestion, ...]


def _partition(principal):
    return CHAT_PARTITION.format(tenant=principal.tenant_id, team=principal.team)


def _same_agent(notice, turn):
    """The row is keyed by RID alone in the Team partition: another Agent's row is never claimed or sent for this turn."""
    if notice.agent_id != turn.agent_id:
        raise Problem(403, "NATIVE_HITL_SCOPE_DENIED", "the result notice belongs to another Agent")


def _chain(ended):
    """The root RID and every RID of the ended turn's continuation chain, root first."""
    root = result_root(ended)
    attempts = 0 if ended.continuation is None else ended.continuation.attempt
    return root, (root, *(continuation_request_id(ended.agent_id, ended.conversation_id, root, attempt)
                          for attempt in range(1, attempts + 1)))


def _outcome(gateway, owner, receipt):
    """The ended receipt that carries the turn's result: ``receipt``, or the last continuation Hosted handed its
    ``unknown`` to (at most MAX_AUTOMATIC_CONTINUATIONS deep); None while a continuation owns it and has not ended."""
    for _ in range(MAX_AUTOMATIC_CONTINUATIONS):
        if receipt.status != "unknown" or not continuation_owns_outcome(
                receipt, lambda command: gateway.read(owner, command)[0]):
            return receipt
        attempt = 1 if receipt.continuation is None else receipt.continuation.attempt + 1
        try:
            receipt, _ = gateway.read(owner, NativeRead(request_id=continuation_request_id(
                receipt.agent_id, receipt.conversation_id, result_root(receipt), attempt)))
        except Problem as error:
            if error.body["error"]["code"] != "NATIVE_RID_MISSING":
                raise
            return None
        if receipt.status not in TERMINAL:
            return None
    return receipt


class ResultEvents:
    def __init__(self, hitl, records, turns, clock, *, relays=None, sender=None, workbench=None,
                 suggestion_card=False):
        self.hitl, self.records, self.turns, self.clock = hitl, records, turns, clock
        self.relays, self.sender, self.workbench = relays or {}, sender, workbench
        self.suggestion_card = suggestion_card

    def _ended(self, turn):
        gateway, owner = self.turns(turn.agent_id)
        ended, _ = gateway.read(owner, NativeRead(request_id=turn.request_id))
        if (ended.agent_id, ended.conversation_id) != (turn.agent_id, turn.conversation_id):
            raise Problem(409, "RESULT_NOTICE_TURN_MISMATCH", "the reported turn differs from the saved one")
        if ended.status not in TERMINAL:
            raise Problem(409, "RESULT_NOTICE_NOT_ENDED", "the reported turn has not ended")
        return gateway, owner, ended

    def report(self, principal, turn):
        """ADR-0020 section 3 steps 1-5: (reply, the attempt this call claimed or 0)."""
        if principal.kind != "agent":
            raise Problem(403, "NATIVE_HITL_AGENT_ONLY", "only the Agent whose turn ended reports it")
        # HITL refuses another Agent's or another Team's turn before the turn itself is read.
        self.hitl.pending(principal, NativeHitlPendingQuery(turn=turn))
        _, _, ended = self._ended(turn)
        root, rids = _chain(ended)
        notices = ResultNotices(self.records, _partition(principal))
        first, existing = None, notices.load(root)[0]
        if existing is not None:
            _same_agent(existing, turn)
        else:
            relay_oid = self._allowed_after_notice(principal, turn, rids)
            if relay_oid is None:
                return ResultNoticeReply(state="not_needed"), 0
            first = (turn.agent_id, relay_oid)
        notice, attempt = notices.claim(root, self.clock(), first)
        return ResultNoticeReply(state=notice.state, reason=notice.reason), attempt

    def _allowed_after_notice(self, principal, turn, rids):
        """The relay that sent the notice of a card of this turn (or its chain) the owner then allowed, from Teams or
        the workbench; None when no card was both (ADR-0020 section 3, 「什麼時候送」)."""
        cards = CardNotices(self.hitl, self.records)
        for rid in rids:
            query, after = turn.model_copy(update={"request_id": rid}), 0
            while True:
                page = self.hitl.pending(principal, NativeHitlPendingQuery(turn=query, after=after))
                for reference in page.references:
                    notice, _ = cards._load(principal, reference.pending_id)
                    if notice is None or notice.state != "sent":
                        continue
                    decision = self.hitl.read(principal, reference.pending_id).decision
                    if decision is not None and decision.choice in ALLOWED:
                        return notice.relay_oid
                if page.next_after is None:
                    break
                after = page.next_after
        return None

    def _reference(self, partition, notice, owner):
        """The relay to wake and the owner's personal-chat address with it, or None: the Agent's notify relay must
        still be the one the row names."""
        relay = self.relays.get(notice.agent_id)
        if relay is None or relay.relay_oid != notice.relay_oid:
            return None, None
        stored, _ = TeamsReach(self.records, partition, notice.agent_id,
                               reach_key(relay.relay_oid, notice.agent_id, owner.oid)).load()
        return relay, None if stored is None else stored["reference"]

    def deliver(self, principal, turn, attempt):
        """After the 202: word the result, wake the relay and settle on its answer. ``sent`` only once the relay
        confirms; ``blocked`` and a missing relay or address are final; anything else leaves the claim to its lease,
        so Hosted's next report claims it again."""
        self._send(_partition(principal), turn, attempt,
                   lambda ended, reply: (*result_text(ended.command.content, reply.text, self.workbench), ()))

    def _send(self, partition, turn, attempt, compose, label="FA_RESULT_NOTICE"):
        """Claim ``attempt``'s send: ``compose(ended, reply) -> (text, shape, suggestions)`` words it; the suggestions
        follow as a card once the text is sent. Never raises."""
        notices = ResultNotices(self.records, partition)
        try:
            gateway, owner, ended = self._ended(turn)
            root = result_root(ended)
            notice = notices.current(root, attempt, self.clock(), RELAY_BUDGET)
            if notice is None:
                log.warning("%s_LEASE_SPENT attempt=%d", label, attempt)
                return
            _same_agent(notice, turn)
            relay, reference = self._reference(partition, notice, owner)
            if reference is None:
                self._give_up(notices, root, attempt, "no_reference", label)
                return
            text, shape, items = compose(ended, ended_reply(gateway, owner, ended))
            token = self.sender.token(label=label + "_RELAY")
            if token is None:
                return
            if notices.current(root, attempt, self.clock(), RELAY_BUDGET) is None:
                log.warning("%s_LEASE_SPENT attempt=%d", label, attempt)
                return
            state = self.sender.send(relay.invocations_url, RelayResult(reference=reference, text=text), token,
                                     label=label + "_RELAY")
            log.warning("%s_WOKE agent_id=%s attempt=%d shape=%s state=%s", label, notice.agent_id, attempt,
                        shape, state)
            if state == "sent":
                if notices.settle(root, attempt, self.clock(), shape=shape) and items:
                    card = self.sender.send(relay.invocations_url, RelaySuggestions(
                        reference=reference, notice=result_key(root), suggestions=items), token, label=label + "_CARD")
                    log.warning("%s_CARD agent_id=%s count=%d state=%s", label, notice.agent_id, len(items), card)
            elif state == "blocked":
                self._give_up(notices, root, attempt, "blocked", label)
        except Problem as error:
            log.warning("%s_UNSETTLED code=%s", label, error.body["error"]["code"])
        except Exception as error:  # the type only: an error's text could quote the result
            log.warning("%s_UNSETTLED code=%s", label, type(error).__name__)

    def _give_up(self, notices, root, attempt, reason, label="FA_RESULT_NOTICE"):
        if notices.settle(root, attempt, self.clock(), reason=reason):
            log.warning("%s_GAVE_UP attempt=%d reason=%s", label, attempt, reason)

    def alert_ended(self, intent, receipt):
        """An ADR-0018 alert turn has a final receipt: True once nothing more is owed to Teams (no notify relay, or
        the turn's row is ``sent`` or ``gave_up``), so the binding may be freed; False keeps it in flight for the
        clock's next tick. The alert's RID is a root RID, so a card of the same turn shares this row. A root Hosted
        handed to a continuation is not final yet: the last continuation's result is sent once it ends."""
        agent_id = receipt.agent_id
        relay = self.relays.get(agent_id)
        if relay is None:
            return True
        gateway, owner = self.turns(agent_id)
        partition, rid = _partition(owner), intent.request_id
        notices = ResultNotices(self.records, partition)
        existing, _ = notices.load(rid)
        if existing is not None and existing.agent_id != agent_id:
            log.warning("FA_ALERT_RESULT_NOTICE_SCOPE agent_id=%s", agent_id)
            return True
        last = _outcome(gateway, owner, receipt)
        if last is None:
            return False
        notice, attempt = notices.claim(rid, self.clock(), (agent_id, relay.relay_oid))
        if notice.state == "gave_up" and existing is not None and existing.state == "sending":
            log.warning("FA_ALERT_RESULT_NOTICE_GAVE_UP attempt=%d reason=%s", notice.attempts, notice.reason)
        if attempt:
            turn = NativeHitlTurn(agent_id=agent_id, conversation_id=last.conversation_id,
                                  request_id=last.request_id)
            self._send(partition, turn, attempt, lambda ended, reply: (*alert_text(
                intent.trigger_data["essentials"], intent.monitor_condition, reply, self.workbench),
                suggestions(reply.text) if self.suggestion_card and reply.state == "done" else ()),
                label="FA_ALERT_RESULT_NOTICE")
            notice, _ = notices.load(rid)
        return notice.state in {"sent", "gave_up"}


def _turns(composition):
    """``agent_id -> (gateway, owner)``: the Agent's turns read as its Team owner, as the Teams relay reads them."""

    def turns(agent_id):
        scope = resolve_agent_scope(composition.runtime.store, composition.config, agent_id)
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read"}))
        return NativeTurnGateway(composition.for_agent(agent_id), enabled=configured_native_turns()), owner

    return turns


def install_alert_result_notice(service, app, composition, *, environ=None, records=None, credential=None,
                                relay_transport=None, turns=None, clock=None):
    """``FA_ALERT_RESULT_NOTICE=1`` (default off, API only): an alert turn's end sends its result to the owner's Teams
    chat through the Agent's notify relay. Off, or no notify relay registered, ``service.result_notice`` stays None."""
    environ = os.environ if environ is None else environ
    suggestion_card = suggestion_card_enabled(environ)
    if not _switch(ALERT_RESULT_NOTICE_ENV, environ):
        return
    if card_notice_enabled(environ) and not result_notice_enabled(environ):
        # A Teams allow of a card would carry the result inline with no row to mark it, so this would send it again.
        raise ValueError(ALERT_RESULT_NOTICE_ENV + "=1 with " + CARD_NOTICE_ENV + "=1 requires " + RESULT_NOTICE_ENV
                         + "=1")
    if records is None and getattr(app.state, "team_data", None) is not None:
        records = app.state.team_data.records
    if records is None:
        raise ValueError(ALERT_RESULT_NOTICE_ENV + " requires the Team data Table")
    relays = notify_relays(environ, teams_relay_agents(environ))
    if not relays:
        return
    credential = credential or getattr(composition, "credential", None)
    if credential is None:
        raise ValueError(NOTIFY_RELAYS_ENV + " requires the API managed identity")
    service.result_notice = ResultEvents(
        None, records, turns or _turns(composition), clock or (lambda: datetime.now(timezone.utc)), relays=relays,
        sender=NotifyRelayClient(credential, relay_transport), workbench=workbench_url(environ),
        suggestion_card=suggestion_card)


def install_result_notice_routes(app, composition, *, environ=None, records=None, credential=None,
                                 relay_transport=None, turns=None, clock=None):
    environ = os.environ if environ is None else environ
    if not result_notice_enabled(environ):
        return
    if not card_notice_enabled(environ):
        raise ValueError(RESULT_NOTICE_ENV + " requires " + CARD_NOTICE_ENV + "=1")
    hitl = getattr(app.state, "native_hitl", None)
    if records is None and getattr(app.state, "team_data", None) is not None:
        records = app.state.team_data.records
    if hitl is None or records is None:
        raise ValueError(RESULT_NOTICE_ENV + " requires FA_NATIVE_HITL_ENABLED=1 and the Team data Table")
    relays = notify_relays(environ, teams_relay_agents(environ))
    sender = None
    if relays:
        credential = credential or getattr(composition, "credential", None)
        if credential is None:
            raise ValueError(NOTIFY_RELAYS_ENV + " requires the API managed identity")
        sender = NotifyRelayClient(credential, relay_transport)
    service = ResultEvents(hitl, records, turns or _turns(composition), clock or hitl._now, relays=relays,
                           sender=sender, workbench=workbench_url(environ))
    identity = _principal_dependency(composition.verifier)

    @app.post(NATIVE_HITL_PREFIX + RESULT_NOTICE_PATH)
    async def report(request: Request, principal=Depends(identity)):
        turn = await _body(request, NativeHitlTurn)
        try:
            reply, attempt = await run_in_threadpool(service.report, principal, turn)
        except Problem as error:
            code = error.body["error"]["code"]
            if code not in NATIVE_HITL_ERRORS and not code.startswith("RESULT_NOTICE_"):
                raise
            _log_request_failure(request, code)
            return JSONResponse(status_code=error.status, headers={"Cache-Control": "no-store"}, content={"error": {
                "code": code, "message": "The result was not reported; the turn is unchanged.",
                "automatic_retry": False}})
        log.warning("FA_RESULT_NOTICE agent=%s state=%s attempt=%d", principal.actor_id, reply.state, attempt)
        response = _response(reply)
        response.status_code = 202
        if attempt:
            response.background = BackgroundTask(service.deliver, principal, turn, attempt)
        return response
