"""ADR-0020 section 3 「誰觸發」: a background turn that raised an approval card has ended. Hosted reports the turn; the API
decides whether its result goes to the owner's Teams personal chat and sends it there at most once (``ResultNotice``).

Installed only with ``FA_NATIVE_HITL_RESULT_NOTICE=1`` beside ``FA_NATIVE_HITL_CARD_NOTICE=1`` (both default off). The
body names the ended turn only. The API reads the turn, its cards and their notices itself, and words the result as
``/teams-relay/v1/decisions`` does. A continuation's result is the root turn's row. The send wakes the notify relay the
card notice uses (``kind: result``) through the same ``NotifyRelayClient``.

With the API's routine clock on, every ended scheduled turn also sends its result through here, card or not
(``routine_ended``, at the end of a tick), unless it raised no card and says it has nothing new
(``NativeReceipt.nothing_new``); the row they share keeps it to one message.

The result text never goes into a log line or into a row.
"""

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field, JsonValue
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _log_request_failure, _principal_dependency, _response
from .behavior_auth import BehaviorPrincipal
from .behavior_native_turn_api import NativeTurnGateway, configured_native_turns, continuation_owns_outcome
from .behavior_native_turn_wire import NATIVE_MODEL_OUTPUT_LIMIT, NativeRead, continuation_request_id
from .behavior_team_registry import resolve_agent_scope
from .behavior_wire import WireModel
from .errors import Problem
from .native_alert_watch import LINES, alert_facts, alert_verify_settings
from .native_card_notice import RELAY_BUDGET, CardNotices, NotifyRelayClient, owner_reference, workbench_url
from .native_continuation_wire import MAX_AUTOMATIC_CONTINUATIONS
from .native_hitl_wire import (
    CARD_NOTICE_ENV, NATIVE_HITL_ERRORS, NATIVE_HITL_PREFIX, RESULT_NOTICE_ENV, RESULT_NOTICE_PATH,
    NativeHitlPendingQuery, NativeHitlTurn, _switch, card_notice_enabled, result_notice_enabled,
)
from .native_hitl_attention import turn_ahead
from .native_result_notice import (
    ALERT_RESULT_NOTICE_ENV, ALERT_WORKBENCH, EXECUTOR_HEADING, ResultNotices, alert_text, close_out_message,
    facts_text, refused_message, result_root, result_text, routine_text, undone_first, work_heading,
)
from .native_teams_reach import NOTIFY_RELAYS_ENV, TeamsReach, notify_relays, reach_key
from .native_responses_wire import NATIVE_RESPONSES_PROFILE
from .native_teams_relay import (
    CHAT_PARTITION, TERMINAL, TEXT, Chat, RelayStep, ended_reply, follow_chat, relay_step, teams_relay_agents,
)

# A workbench "allow by rule" is the owner's allow too.
ALLOWED = frozenset({"allow_once", "allow_rule"})
# How long an ended routine run waits while nothing works on it: its continuation never starts, or a read keeps failing.
# Hosted retries that handoff for about 1.9 h (``NativeTurnRuntime._notification_retry``), then only after a VM restart.
HANDOFF_LIMIT = timedelta(hours=3)
# Checks further apart than this start that wait again: nobody looked in between. A slow tick takes about two minutes.
CHECK_GAP = timedelta(minutes=5)
log = logging.getLogger(__name__)


class ResultNoticeReply(WireModel):
    state: Literal["not_needed", "inline", "sending", "sent", "gave_up"]
    reason: Literal["no_reference", "blocked", "failed"] | None = Field(
        default=None, exclude_if=lambda value: value is None)


class RelayDone(RelayStep):
    """An action a result says was carried out, or may have been (``uncertain``)."""

    uncertain: bool = Field(default=False, exclude_if=lambda value: not value)


class RelayResult(WireModel):
    """The ``invocations`` body: the API's words for the result, which the relay sends as they are, then ``steps`` (an
    alert's close-out), which it shows as an approval card does, under the text's last paragraph as their heading."""

    kind: Literal["result"] = "result"
    reference: dict[str, JsonValue]
    text: str
    steps: tuple[RelayDone, ...] | None = Field(default=None, exclude_if=lambda value: value is None)
    workbench_url: str | None = Field(default=None, exclude_if=lambda value: value is None)


def _partition(principal):
    return CHAT_PARTITION.format(tenant=principal.tenant_id, team=principal.team)


def _same_agent(notice, turn):
    """The row is keyed by RID alone in the Team partition: another Agent's row is never claimed or sent for this turn."""
    if notice.agent_id != turn.agent_id:
        raise Problem(403, "NATIVE_HITL_SCOPE_DENIED", "the result notice belongs to another Agent")


def message_id(kind, *parts):
    """The ``ResultNotice`` RID of an alert message that is no turn's result (``facts``, ``close``): ``<kind>-`` + hex,
    an ``Identifier`` no turn RID (64 hex, or ``resume-``/``tr-`` + hex) ever equals."""
    return kind + "-" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:63 - len(kind)]


def _chain(ended):
    """The root RID and every RID of the ended turn's continuation chain, root first."""
    root = result_root(ended)
    attempts = 0 if ended.continuation is None else ended.continuation.attempt
    return root, (root, *(continuation_request_id(ended.agent_id, ended.conversation_id, root, attempt)
                          for attempt in range(1, attempts + 1)))


def _outcome(gateway, owner, receipt):
    """The ended receipt that carries the turn's result: ``receipt``, or the last continuation Hosted handed its
    ``unknown`` to (at most MAX_AUTOMATIC_CONTINUATIONS deep). A continuation that has not ended is returned as it is;
    None while the one that owns the outcome has no receipt yet."""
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
            return receipt
    return receipt


class ResultEvents:
    def __init__(self, hitl, records, turns, clock, *, relays=None, sender=None, workbench=None, hitl_of=None):
        self.hitl, self.records, self.turns, self.clock = hitl, records, turns, clock
        # The alert routes are installed before the HITL service, so the alert path looks it up when it reads cards.
        self.hitl_of = hitl_of or (lambda: None)
        self.relays, self.sender, self.workbench = relays or {}, sender, workbench
        # Routine run -> (since when nothing has worked on it, last checked) (``HANDOFF_LIMIT``).
        # shortcut: in memory, so an API restart starts the wait again; persist it if restarts come closer than the limit.
        self._stuck = {}
        # ``NativeRoutineService.outlook`` where the routine clock runs: what ``routine_text`` adds to a run not done.
        self.outlook = lambda ended, occurrence: {}

    def _routine_text(self, occurrence, message, ended, reply):
        undone = ended.outcome is not None and ended.outcome.status == "not_done"
        return routine_text(occurrence, message, reply, self.workbench, ended.failure_code,
                            **(self.outlook(ended, occurrence) if undone else {}))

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

        def words(ended, reply):
            routine = ended.routine
            if routine is not None and routine.executes is not None:  # its message is FA's own instruction
                return result_text("", reply.text, self.workbench, heading=EXECUTOR_HEADING)
            if routine is None or routine.alert is not None:
                return result_text(ended.command.content, reply.text, self.workbench)
            return self._routine_text(routine.occurrence, ended.command.content, ended, reply)

        self._send(_partition(principal), turn, attempt, words)

    def _send(self, partition, turn, attempt, compose, label="FA_RESULT_NOTICE"):
        """Claim ``attempt``'s send: ``compose(ended, reply) -> (text, shape)`` words it; once sent, the chat follows the
        turn (``_follow``). Never raises."""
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
            text, shape = compose(ended, undone_first(ended.outcome, ended_reply(gateway, owner, ended)))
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
                settled = notices.settle(root, attempt, self.clock(), shape=shape)
                if settled:
                    self._follow(partition, notice.agent_id, relay, reference, ended)
            elif state == "blocked":
                self._give_up(notices, root, attempt, "blocked", label)
        except Problem as error:
            log.warning("%s_UNSETTLED code=%s", label, error.body["error"]["code"])
        except Exception as error:  # the type only: an error's text could quote the result
            log.warning("%s_UNSETTLED code=%s", label, type(error).__name__)

    def _follow(self, partition, agent_id, relay, reference, receipt):
        """Neal 2026-12-11: after a message the API sent to the owner's chat about a turn that ended (not an alert's
        facts), what the owner types there next continues that turn's conversation; the newest message wins. Only the
        Responses lane takes a Teams message."""
        if receipt.state_profile == NATIVE_RESPONSES_PROFILE:
            chat = Chat.in_partition(self.records, partition, agent_id, relay.relay_oid,
                                     reference["conversation"]["id"])
            follow_chat(chat, receipt.conversation_id, self.clock().timestamp())

    def reaches(self, agent_id):
        """Whether ``_send_text`` has somewhere to send: the Agent's notify relay and the owner's chat with it."""
        relay = self.relays.get(agent_id)
        return relay is not None and owner_reference(
            self.hitl_of(), self.records, self.turns(agent_id)[1], relay, agent_id) is not None

    def _send_text(self, rid, agent_id, compose, label, about=None):
        """``compose(gateway, owner)``'s message to the owner's chat once under its own ``ResultNotice`` row ``rid``: the
        ``RelayResult`` fields, then those an older relay takes when it refuses them. Claimed, leased and settled as
        ``_send`` does, with no ended turn to read; composed only while the row is not
        settled; once sent, the chat follows turn ``about``. True once nothing more is owed (sent, given up, or no notify relay
        for the Agent); False leaves it to the next call. Never raises."""
        relay = self.relays.get(agent_id)
        if relay is None:
            return True
        try:
            gateway, owner = self.turns(agent_id)
            partition = _partition(owner)
            notices = ResultNotices(self.records, partition)
            existing, _ = notices.load(rid)
            if existing is not None and existing.agent_id != agent_id:
                log.warning("%s_SCOPE agent_id=%s", label, agent_id)
                return True
            if existing is not None and existing.state in {"sent", "gave_up"}:
                return True
            # Composed before the claim: reads it makes never spend the lease the send needs (``RELAY_BUDGET``).
            forms = compose(gateway, owner)
            notice, attempt = notices.claim(rid, self.clock(), (agent_id, relay.relay_oid))
            if attempt:
                self._wake(notices, partition, gateway, owner, rid, attempt, forms, label, about)
                notice, _ = notices.load(rid)
            return notice.state in {"sent", "gave_up"}
        except Problem as error:
            log.warning("%s_UNSETTLED code=%s", label, error.body["error"]["code"])
        except Exception as error:  # the type only: an error's text could quote the alert or the reply
            log.warning("%s_UNSETTLED code=%s", label, type(error).__name__)
        return False

    def _wake(self, notices, partition, gateway, owner, rid, attempt, forms, label, about):
        """Claim ``attempt``'s send of ``forms``: settled on the relay's answer as in ``_send``."""
        notice = notices.current(rid, attempt, self.clock(), RELAY_BUDGET)
        if notice is None:
            log.warning("%s_LEASE_SPENT attempt=%d", label, attempt)
            return
        relay, reference = self._reference(partition, notice, owner)
        if reference is None:
            self._give_up(notices, rid, attempt, "no_reference", label)
            return
        token = self.sender.token(label=label + "_RELAY")
        if token is None:
            return
        if notices.current(rid, attempt, self.clock(), RELAY_BUDGET) is None:
            log.warning("%s_LEASE_SPENT attempt=%d", label, attempt)
            return
        body, *words = (RelayResult(reference=reference, **form) for form in forms)
        older = {"older": lambda: words[0] if notices.current(
            rid, attempt, self.clock(), RELAY_BUDGET) is not None else None} if words else {}
        state = self.sender.send(relay.invocations_url, body, token, label=label + "_RELAY", **older)
        log.warning("%s_WOKE agent_id=%s attempt=%d state=%s", label, notice.agent_id, attempt, state)
        if state == "sent":
            if notices.settle(rid, attempt, self.clock(), shape="full") and about is not None:
                try:
                    receipt, _ = gateway.read(owner, NativeRead(request_id=about))
                except Problem as error:
                    log.warning("FA_TEAMS_CHAT_FOLLOW_SKIPPED code=%s", error.body["error"]["code"])
                    return
                self._follow(partition, notice.agent_id, relay, reference, receipt)
        elif state == "blocked":
            self._give_up(notices, rid, attempt, "blocked", label)

    def facts(self, intent, agent_id, original):
        """ADR-0023 「告警事實訊息」: what fired, sent once per alert before its turn's result; True once settled.
        ``original``: the alert turn's receipt as sent."""
        return self._send_text(message_id("facts", intent.request_id), agent_id, lambda gateway, owner: [{
            "text": self._facts(gateway, owner, alert_facts(intent.trigger_data), original,
                                intent.trigger_data.get("unopened_since_last_turn"))}], "FA_ALERT_FACTS")

    def _facts(self, gateway, owner, essentials, original, waiting):
        """The facts text, naming the open card (question, approval or Connect) of another live turn in the same Hosted
        session that the still ``accepted`` alert turn ``original`` waits behind: a VM runs one turn at a time. With
        none, or any failure to read or word it, the facts say 「正在查原因」 as before."""
        hitl = self.hitl if self.hitl is not None else self.hitl_of()
        if hitl is None:
            return facts_text(essentials, waiting=waiting)
        try:
            return facts_text(essentials, turn_ahead(hitl, gateway, owner, original)[0], waiting)
        except Exception as error:  # the old line beats losing the facts message to one unreadable card
            code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
            log.warning("FA_ALERT_FACTS_AHEAD_UNREAD code=%s", code)
        return facts_text(essentials, waiting=waiting)

    def refused(self, intent, agent_id):
        """ADR-0028: an alert refused before its first send, in a way every resend would meet, ends and says so once;
        True once settled."""
        return self._send_text(message_id("refused", intent.request_id), agent_id,
                               lambda *_: [{"text": refused_message(alert_facts(intent.trigger_data),
                                                                    self.workbench)}], "FA_ALERT_REFUSED")

    def close_out(self, watch, agent_id, ran):
        """ADR-0023 「結案通知」 of a watch no turn's result closed, once per watch and closing state. ``ran()``: its
        cards that ran or may have (``NativeAlertService._ran``), each shown in full. Without them (none ran, a card that
        cannot be read, an older relay) the message says ``watch.action``."""

        def forms(*_):
            try:
                steps = tuple(relay_step(command, RelayDone, uncertain=unsure) for command, unsure in ran())
            except Exception as error:  # the words beat losing the close-out to one unreadable card
                code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
                log.warning("FA_ALERT_CLOSE_OUT_STEPS_UNREAD code=%s", code)
                steps = ()
            words = {"text": close_out_message(watch, self.workbench)}
            return [{"text": close_out_message(watch, self.workbench, stepped=True), "steps": steps,
                     "workbench_url": self.workbench}, words] if steps else [words]

        return self._send_text(message_id("close", watch.fix_rid, watch.state), agent_id, forms, "FA_ALERT_CLOSE_OUT",
                               watch.fix_rid)

    def executor_result(self, rid, agent_id, ran=False):
        """ADR-0028 step 2 (Neal 2026-12-11): the reply of an allowed detached card's executor turn ``rid`` to the
        owner's chat once, under that turn's own row. A turn not ended yet, or a send not settled, is left to the next
        call. ``ran``: its card's fate is ``executed``. Never raises."""
        label = "FA_DETACHED_RESULT"
        relay = self.relays.get(agent_id)
        if relay is None:
            return
        try:
            gateway, owner = self.turns(agent_id)
            partition = _partition(owner)
            notices = ResultNotices(self.records, partition)
            existing, _ = notices.load(rid)
            if existing is not None and existing.agent_id != agent_id:
                log.warning("%s_SCOPE agent_id=%s", label, agent_id)
                return
            if existing is not None and existing.state in {"sent", "gave_up"}:
                return
            try:
                receipt, _ = gateway.read(owner, NativeRead(request_id=rid))
            except Problem as error:
                if error.body["error"]["code"] != "NATIVE_RID_MISSING":
                    raise
                return
            last = _outcome(gateway, owner, receipt) if receipt.status in TERMINAL else None
            if last is None or last.status not in TERMINAL:
                return
            _, attempt = notices.claim(rid, self.clock(), (agent_id, relay.relay_oid))
            if attempt:
                turn = NativeHitlTurn(agent_id=agent_id, conversation_id=last.conversation_id,
                                      request_id=last.request_id)
                self._send(partition, turn, attempt, lambda ended, reply: result_text(
                    "", TEXT["output_limit_ran"]
                    if ran and ended.failure_code == NATIVE_MODEL_OUTPUT_LIMIT else reply.text,
                    self.workbench, heading=EXECUTOR_HEADING), label=label)
        except Problem as error:
            log.warning("%s_UNSETTLED code=%s", label, error.body["error"]["code"])
        except Exception as error:  # the type only: an error's text could quote the reply
            log.warning("%s_UNSETTLED code=%s", label, type(error).__name__)

    def _give_up(self, notices, root, attempt, reason, label="FA_RESULT_NOTICE"):
        if notices.settle(root, attempt, self.clock(), reason=reason):
            log.warning("%s_GAVE_UP attempt=%d reason=%s", label, attempt, reason)

    def last(self, receipt):
        """The ended turn ``receipt``'s last receipt, its own or a continuation's; None while a continuation owns it."""
        last = _outcome(*self.turns(receipt.agent_id), receipt)
        return last if last is not None and last.status in TERMINAL else None

    def summary(self, agent_id, rid):
        """What turn ``rid`` said of its work as it ended (ADR-0029); "" when it did not."""
        gateway, owner = self.turns(agent_id)
        try:
            last = self.last(gateway.read(owner, NativeRead(request_id=rid))[0])
        except Problem as error:
            if error.body["error"]["code"] != "NATIVE_RID_MISSING":
                raise
            return ""
        return "" if last is None or last.outcome is None else last.outcome.summary

    def work_heading(self, essentials):
        return work_heading(essentials)

    def work_message(self, work, name, text, about=None):
        """A message of the alert work ``work`` once under its ``name``; True once nothing more is owed. ``about``: the
        turn whose conversation the chat then follows."""
        said = LINES.join(filter(None, (work_heading(work.essentials), text,
                                        ALERT_WORKBENCH + self.workbench if self.workbench else "")))
        return self._send_text(message_id("work", work.work_id, name), work.agent_id, lambda *_: [{"text": said}],
                               "FA_ALERT_WORK", about)

    def cards(self, receipt):
        """ADR-0028 step 2: the detached approval cards the ended turn ``receipt`` and its continuations raised;
        None while a continuation still owns the turn, () when HITL is off. A read that fails raises."""
        hitl = self.hitl if self.hitl is not None else self.hitl_of()
        if hitl is None:
            return ()
        last = self.last(receipt)
        if last is None:
            return None
        _, owner = self.turns(receipt.agent_id)
        return tuple(pid for rid in _chain(last)[1] for pid in hitl.detached_cards(
            owner.tenant_id, owner.team, NativeHitlTurn(agent_id=last.agent_id, conversation_id=last.conversation_id,
                                                        request_id=rid)))

    def alert_ended(self, intent, receipt, after=""):
        """An ADR-0018 alert turn has a final receipt: ``_root_ended``; False keeps the binding in flight. ``after``:
        when FA looks at it again by itself."""
        return self._root_ended(intent.request_id, receipt, lambda ended, reply: alert_text(
            alert_facts(intent.trigger_data), intent.monitor_condition, reply, self.workbench,
            ended.failure_code, after),
            "FA_ALERT_RESULT_NOTICE")

    def _quiet(self, ended):
        """The assistant says a scheduled run has nothing new, and it raised no card: a card's own notice is tried once,
        so when that failed the run's message is how the owner hears of it. Cards that cannot be read count as raised."""
        if not ended.nothing_new:
            return False
        try:
            return not self.cards(ended)
        except Exception as error:
            code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
            log.warning("FA_ROUTINE_RESULT_NOTICE_CARDS_UNREAD code=%s", code)
            return False

    def routine_ended(self, receipt, *, send=True):
        """A scheduled turn has a final receipt: ``_root_ended``. Its wait ends: after ``HANDOFF_LIMIT`` with nothing
        running the root's own ``unknown`` is the result, and a run whose row still cannot be read is done unsent.
        A run with nothing new and no approval card sends nothing: its reply stays in its conversation."""
        rid, label, now = receipt.request_id, "FA_ROUTINE_RESULT_NOTICE", self.clock()
        since, checked = self._stuck.get(rid, (now, now))
        if now - checked > CHECK_GAP:
            since = now
        self._stuck[rid] = (since, now)
        overdue = now - since >= HANDOFF_LIMIT

        def outcome(gateway, owner, receipt):
            try:
                last = _outcome(gateway, owner, receipt)
            except Exception:
                if not overdue:
                    raise
                last = None
            if last is None and overdue:
                log.warning("%s_HANDOFF_LOST rid=%s", label, rid[:8])
                return receipt
            if last is not None and last.status not in TERMINAL:
                self._stuck[rid] = (now, now)
            return last

        try:
            done = self._root_ended(rid, receipt, lambda ended, reply: self._routine_text(
                receipt.routine.occurrence, receipt.command.content, ended, reply), label, send=send,
                outcome=outcome, unsent=self._quiet)
        except Exception as error:
            if not overdue:
                raise
            log.warning("%s_DROPPED rid=%s code=%s", label, rid[:8], type(error).__name__)
            done = True
        if done:
            self._stuck.pop(rid, None)
        return done

    def _root_ended(self, rid, receipt, compose, label, *, send=True, outcome=_outcome, unsent=lambda ended: False):
        """The root turn ``rid`` of a clock-driven event has a final receipt: True once nothing more is owed to Teams
        (no notify relay, or the turn's row is ``sent`` or ``gave_up``); False asks for the clock's next tick.
        ``send=False`` only reads the row. A card of the same turn shares it. A root Hosted handed to a continuation is
        not final yet: the last continuation's result is sent once it ends. ``unsent(ended)``: that result is not worth
        a message; a row that exists already is a card's, whose owner waits for the result, so it is sent all the same."""
        agent_id = receipt.agent_id
        relay = self.relays.get(agent_id)
        if relay is None:
            return True
        gateway, owner = self.turns(agent_id)
        partition = _partition(owner)
        notices = ResultNotices(self.records, partition)
        existing, _ = notices.load(rid)
        if existing is not None and existing.agent_id != agent_id:
            log.warning("%s_SCOPE agent_id=%s", label, agent_id)
            return True
        if not send:
            return existing is not None and existing.state in {"sent", "gave_up"}
        last = outcome(gateway, owner, receipt)
        if last is None or last.status not in TERMINAL:
            return False
        if existing is None and unsent(last):
            log.warning("%s_UNSENT rid=%s reason=nothing_new", label, rid[:8])
            return True
        notice, attempt = notices.claim(rid, self.clock(), (agent_id, relay.relay_oid))
        if notice.state == "gave_up" and existing is not None and existing.state == "sending":
            log.warning("%s_GAVE_UP attempt=%d reason=%s", label, notice.attempts, notice.reason)
        if attempt:
            turn = NativeHitlTurn(agent_id=agent_id, conversation_id=last.conversation_id,
                                  request_id=last.request_id)
            self._send(partition, turn, attempt, compose, label=label)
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
    verify = alert_verify_settings(environ)
    if not _switch(ALERT_RESULT_NOTICE_ENV, environ):
        if verify is not None:
            raise ValueError("FA_ALERT_VERIFY_WINDOW_MINUTES requires " + ALERT_RESULT_NOTICE_ENV + "=1")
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
        hitl_of=lambda: getattr(app.state, "native_hitl", None))
    service.verify = verify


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
    routine_clock = getattr(app.state, "native_routine_clock", None)
    if routine_clock is not None:
        routine_clock.service.results, service.outlook = service, routine_clock.service.outlook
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
