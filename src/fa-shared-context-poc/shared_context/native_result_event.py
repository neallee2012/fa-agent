"""ADR-0020 section 3 「誰觸發」: a background turn that raised an approval card has ended. Hosted reports the turn; the API
decides whether its result goes to the owner's Teams personal chat and sends it there at most once (``ResultNotice``).

Installed only with ``FA_NATIVE_HITL_RESULT_NOTICE=1`` beside ``FA_NATIVE_HITL_CARD_NOTICE=1`` (both default off). The
body names the ended turn only. The API reads the turn, its cards and their notices itself, and words the result as
``/teams-relay/v1/decisions`` does. A continuation's result is the root turn's row. The send wakes the notify relay the
card notice uses (``kind: result``) through the same ``NotifyRelayClient``.

The result text never goes into a log line or into a row.
"""

import logging
import os
from typing import Literal

from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field, JsonValue
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _log_request_failure, _principal_dependency, _response
from .behavior_auth import BehaviorPrincipal
from .behavior_native_turn_api import NativeTurnGateway, configured_native_turns
from .behavior_native_turn_wire import NativeRead, continuation_request_id
from .behavior_team_registry import resolve_agent_scope
from .behavior_wire import WireModel
from .errors import Problem
from .native_card_notice import RELAY_BUDGET, CardNotices, NotifyRelayClient, workbench_url
from .native_hitl_wire import (
    CARD_NOTICE_ENV, NATIVE_HITL_ERRORS, NATIVE_HITL_PREFIX, RESULT_NOTICE_ENV, RESULT_NOTICE_PATH,
    NativeHitlPendingQuery, NativeHitlTurn, card_notice_enabled, result_notice_enabled,
)
from .native_result_notice import ResultNotices, result_root, result_text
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


class ResultEvents:
    def __init__(self, hitl, records, turns, clock, *, relays=None, sender=None, workbench=None):
        self.hitl, self.records, self.turns, self.clock = hitl, records, turns, clock
        self.relays, self.sender, self.workbench = relays or {}, sender, workbench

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

    def _reference(self, principal, notice, owner):
        """The relay to wake and the owner's personal-chat address with it, or None: the Agent's notify relay must
        still be the one the row names."""
        relay = self.relays.get(notice.agent_id)
        if relay is None or relay.relay_oid != notice.relay_oid:
            return None, None
        stored, _ = TeamsReach(self.records, _partition(principal), notice.agent_id,
                               reach_key(relay.relay_oid, notice.agent_id, owner.oid)).load()
        return relay, None if stored is None else stored["reference"]

    def deliver(self, principal, turn, attempt):
        """After the 202: word the result, wake the relay and settle on its answer. ``sent`` only once the relay
        confirms; ``blocked`` and a missing relay or address are final; anything else leaves the claim to its lease,
        so Hosted's next report claims it again."""
        notices = ResultNotices(self.records, _partition(principal))
        try:
            gateway, owner, ended = self._ended(turn)
            root = result_root(ended)
            notice = notices.current(root, attempt, self.clock(), RELAY_BUDGET)
            if notice is None:
                log.warning("FA_RESULT_NOTICE_LEASE_SPENT attempt=%d", attempt)
                return
            _same_agent(notice, turn)
            relay, reference = self._reference(principal, notice, owner)
            if reference is None:
                self._give_up(notices, root, attempt, "no_reference")
                return
            text, shape = result_text(ended.command.content, ended_reply(gateway, owner, ended).text, self.workbench)
            token = self.sender.token(label="FA_RESULT_NOTICE_RELAY")
            if token is None:
                return
            if notices.current(root, attempt, self.clock(), RELAY_BUDGET) is None:
                log.warning("FA_RESULT_NOTICE_LEASE_SPENT attempt=%d", attempt)
                return
            state = self.sender.send(relay.invocations_url, RelayResult(reference=reference, text=text), token,
                                     label="FA_RESULT_NOTICE_RELAY")
            log.warning("FA_RESULT_NOTICE_WOKE agent_id=%s attempt=%d shape=%s state=%s", notice.agent_id, attempt,
                        shape, state)
            if state == "sent":
                notices.settle(root, attempt, self.clock(), shape=shape)
            elif state == "blocked":
                self._give_up(notices, root, attempt, "blocked")
        except Problem as error:
            log.warning("FA_RESULT_NOTICE_UNSETTLED code=%s", error.body["error"]["code"])
        except Exception as error:  # the type only: an error's text could quote the result
            log.warning("FA_RESULT_NOTICE_UNSETTLED code=%s", type(error).__name__)

    def _give_up(self, notices, root, attempt, reason):
        if notices.settle(root, attempt, self.clock(), reason=reason):
            log.warning("FA_RESULT_NOTICE_GAVE_UP attempt=%d reason=%s", attempt, reason)


def _turns(composition):
    """``agent_id -> (gateway, owner)``: the Agent's turns read as its Team owner, as the Teams relay reads them."""

    def turns(agent_id):
        scope = resolve_agent_scope(composition.runtime.store, composition.config, agent_id)
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read"}))
        return NativeTurnGateway(composition.for_agent(agent_id), enabled=configured_native_turns()), owner

    return turns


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
