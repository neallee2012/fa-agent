"""ADR-0020 補充 (Neal 2026-12-06): an alert or scheduled turn's ``ask_user`` question reaches the owner's Teams.

The Hosted turn saves the question as before, then reports it here at once with ``answer_by``, the latest moment it
still waits. The API checks the question against its own records, claims the question's one ``QuestionNotice`` row and
answers 202; after the 202 it wakes the Agent's notify relay, which sends one card to the owner's personal chat. A
press comes back through ``/teams-relay/v1/answers`` (``native_teams_relay.TeamsRelay.answer``) and is written as the
owner's ordinary answer, never an approval.

Installed only with ``FA_NATIVE_HITL_CARD_NOTICE=1``, like ``native_card_notice``, and on the same Team data Table
partition, never on the HITL control guard row. A row is created once and changed only by ETag compare-and-swap; its
``answer_by`` comes from the first report and never moves. An Agent without a registered relay, or an owner without a
``TeamsReach`` row, ends ``gave_up`` with ``no_reference`` in the report itself, so the turn stops waiting at once.

Once the relay confirms the card (dev 2026-12-07), what the owner types in that chat answers it while it waits
(``Chat.ask``, read by ``TeamsRelay.turn``), and goes on in the asking turn's conversation, as after an alert result
(``follow_chat``), for FOLLOW_SECONDS past ``answer_by``. A failed write of either never changes the delivery.
"""

import hashlib
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, Field, JsonValue, model_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _log_request_failure, _principal_dependency, _response
from .behavior_native_turn_wire import NativeRead
from .behavior_operations import _parse
from .behavior_wire import Digest, Identifier, WireModel
from .errors import Problem
from .native_alert_watch import alert_facts
from .native_card_notice import (
    _LOST, CAS_ATTEMPTS, LEASE, MAX_ATTEMPTS, RELAY_BUDGET, NotifyRelayClient, Reason, keep_message, owner_reference,
)
from .native_hitl_wire import (
    CARD_NOTICE_ENV, NATIVE_HITL_ERRORS, NATIVE_HITL_PREFIX, QUESTION_NOTICE_PATH, ChoiceText, QuestionText,
    card_notice_enabled,
)
from .native_responses_wire import NATIVE_RESPONSES_PROFILE
from .native_result_event import _turns
from .native_result_notice import _named, opening
from .native_teams_reach import NOTIFY_RELAYS_ENV, notify_relays
from .native_teams_relay import CHAT_PARTITION, Chat, follow_chat, teams_relay_agents

LABEL = "FA_QUESTION_NOTICE"
# How long after its read started a card waits for the name of the alert or schedule that asks; past it the question
# goes out without one.
NAME_SECONDS = 10
_ASKING = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fa-question-asking")
log = logging.getLogger(__name__)


def question_notice_key(question_id):
    """``qn-`` + 40 hex: one per question, so a resent report never names another row."""
    return "qn-" + hashlib.sha256(question_id.encode("utf-8")).hexdigest()[:40]


class QuestionNotice(WireModel):
    """One row per question. ``relay_oid`` and ``sent_at`` exist only once sent."""

    kind: Literal["fa_question_notice"] = "fa_question_notice"
    question_id: Digest
    agent_id: Identifier
    answer_by: datetime
    state: Literal["sending", "sent", "gave_up"]
    attempts: Annotated[int, Field(ge=0)]
    lease_at: datetime | None = None
    relay_oid: Annotated[str, Field(max_length=64)] | None = None
    sent_at: datetime | None = None
    reason: Reason | None = None

    @model_validator(mode="after")
    def one_state(self):
        sent = self.state == "sent"
        if ((self.lease_at is not None) != (self.state == "sending") or (self.reason is not None) != (self.state == "gave_up")
                or any((value is not None) != sent for value in (self.relay_oid, self.sent_at))
                or self.state != "gave_up" and self.attempts == 0):
            raise ValueError("a question notice keeps only the fields of its state")
        return self


class QuestionNoticeReport(WireModel):
    question_id: Digest
    answer_by: AwareDatetime


class QuestionNoticeReply(WireModel):
    state: Literal["sending", "sent", "gave_up"]
    reason: Reason | None = Field(default=None, exclude_if=lambda value: value is None)


class RelayQuestion(WireModel):
    """The ``invocations`` body: the question as saved, after what it is about (``work_name``); the relay words the card
    itself. ``notice`` is the row's key, which a press sends back."""

    kind: Literal["question"] = "question"
    reference: dict[str, JsonValue]
    notice: str
    question: QuestionText
    choices: tuple[ChoiceText, ...]
    allow_freeform: bool
    # Absent for ``ask_owner``'s question: no turn waits for its answer.
    minutes_left: Annotated[int, Field(ge=1, le=60)] | None = Field(default=None, exclude_if=lambda value: value is None)


def work_name(turn):
    """What ``turn`` works on, to put before its question: the alert (also when it carries out a step allowed for one),
    the schedule or the step the owner allowed; "" for any other turn."""
    routine = turn.routine
    if routine is None:
        return ""
    if routine.alert is not None:
        return f"告警「{_named(alert_facts(routine.trigger_data))[0]}」："
    # An executor turn's message is FA's own instruction, not the schedule's.
    return "你允許的那一步：" if routine.executes is not None else f"排程「{opening(turn.command.content)}」："


def read_notice(records, partition, key):
    """The stored row under ``key``, or None."""
    try:
        record = records.get(partition, key)
    except Problem as error:
        if error.body["error"]["code"] != "NOT_FOUND":
            raise
        return None, None
    notice = _parse(record.payload, QuestionNotice)
    if question_notice_key(notice.question_id) != key:
        raise Problem(502, "QUESTION_NOTICE_INVALID", "the stored question notice does not match its key")
    return notice, record.etag


class QuestionNotices:
    def __init__(self, hitl, records, *, relays=None, sender=None, turns=None):
        self.hitl, self.records = hitl, records
        self.relays, self.sender, self.turns = relays or {}, sender, turns

    def _waiting(self, principal, qid, *waits):
        """The readback of a question of one of ``waits`` while the owner can still answer it."""
        view = self.hitl.read_question(principal, qid)
        if view.question.command.wait not in waits:
            raise Problem(409, "QUESTION_NOTICE_NOT_BACKGROUND", "a question of another kind is not announced here")
        if view.expired:
            raise Problem(410, "NATIVE_HITL_EXPIRED", "the original waiting window has expired")
        if view.attention is None:
            raise Problem(409, "NATIVE_HITL_STATE_CONFLICT", "the question no longer waits for the owner")
        return view

    @staticmethod
    def _partition(principal):
        return CHAT_PARTITION.format(tenant=principal.tenant_id, team=principal.team)

    def _save(self, principal, notice, etag):
        key, payload = question_notice_key(notice.question_id), notice.model_dump(mode="json")
        if etag is None:
            self.records.create(self._partition(principal), key, payload)
        else:
            self.records.replace(self._partition(principal), key, payload, etag)

    def _reference(self, principal, agent_id):
        relay = self.relays.get(agent_id)
        return relay, None if relay is None else owner_reference(self.hitl, self.records, principal, relay, agent_id)

    def report(self, principal, qid, answer_by):
        """(reply, the attempt this call claimed or 0). Without a relay or an address the claim gives up at once."""
        self.hitl._authorize(principal, write=True)
        if principal.kind != "agent":
            raise Problem(403, "NATIVE_HITL_AGENT_ONLY", "only the Agent waiting on the question reports it")
        return self._claim(principal, qid, self._waiting(principal, qid, "background"), answer_by)

    def announce(self, owner, qid):
        """Every tick while an ``ask_owner`` question waits: sends it until the relay took it.
        True once nothing more is owed (sent, no address, or no longer waiting)."""
        try:
            view = self._waiting(owner, qid, "detached")
        except Problem as error:
            if error.status not in {409, 410}:
                raise
            return True
        reply, attempt = self._claim(owner, qid, view, view.question.expires_at)
        if attempt:
            self.deliver(owner, qid, attempt)
            reply, _ = read_notice(self.records, self._partition(owner), question_notice_key(qid))
        return reply.state != "sending"

    def _claim(self, principal, qid, view, answer_by):
        now = view.observed_at
        answer_by = min(answer_by, view.question.expires_at)
        if answer_by <= now:
            raise Problem(422, "QUESTION_NOTICE_INVALID", "answer_by must be in the future")
        asked = view.question.command.question
        agent_id = asked.call.agent_id
        # A card with no choice and no box takes no answer: the relay refuses to show one.
        answerable = bool(asked.choices) or asked.allow_freeform
        # Work that only the owner can move on stops for good when nobody hears of it, so its question is never given up.
        tries = math.inf if view.question.command.wait == "detached" else MAX_ATTEMPTS
        key = question_notice_key(qid)
        for _ in range(CAS_ATTEMPTS):
            notice, etag = read_notice(self.records, self._partition(principal), key)
            if notice is not None and (notice.state != "sending" or now - notice.lease_at < LEASE):
                return QuestionNoticeReply(state=notice.state, reason=notice.reason), 0
            attempts = 0 if notice is None else notice.attempts
            answer_by = answer_by if notice is None else notice.answer_by
            reason = ("expired" if answer_by <= now else "failed" if attempts >= tries or not answerable
                      else "no_reference" if self._reference(principal, agent_id)[1] is None else None)
            fields = ({"state": "gave_up", "attempts": attempts, "reason": reason} if reason else
                      {"state": "sending", "attempts": attempts + 1, "lease_at": now})
            claimed = QuestionNotice(question_id=qid, agent_id=agent_id, answer_by=answer_by, **fields)
            try:
                self._save(principal, claimed, etag)
            except Problem as error:
                if error.body["error"]["code"] not in _LOST:
                    raise
                continue
            if reason:
                log.warning("%s_GAVE_UP agent_id=%s reason=%s", LABEL, agent_id, reason)
            return QuestionNoticeReply(state=claimed.state, reason=claimed.reason), claimed.attempts if not reason else 0
        raise Problem(503, "QUESTION_NOTICE_BUSY", "the question notice kept changing; report the same question again")

    def _settle(self, principal, qid, attempt, **outcome):
        """Only the claim that is still current settles the row: a later claim after this one's lease ran out owns it.
        True once this call saved ``outcome``."""
        for _ in range(CAS_ATTEMPTS):
            notice, etag = read_notice(self.records, self._partition(principal), question_notice_key(qid))
            if notice is None or notice.state != "sending" or notice.attempts != attempt:
                return False
            settled = notice.model_dump(include={"question_id", "agent_id", "answer_by", "attempts"})
            try:
                self._save(principal, QuestionNotice(**settled, **outcome), etag)
            except Problem as error:
                if error.body["error"]["code"] not in _LOST:
                    raise
                continue
            if outcome["state"] == "gave_up":
                log.warning("%s_GAVE_UP agent_id=%s reason=%s", LABEL, notice.agent_id, outcome["reason"])
            return True
        return False

    def _asking(self, call):
        """The turn that asks, read as its Agent's owner."""
        gateway, owner = self.turns(call.agent_id)
        return gateway.read(owner, NativeRead(request_id=call.request_id))[0]

    @staticmethod
    def _worded(asking, by, question):
        """``question`` after the name of what it is about; alone when that is unknown at ``by`` or leaves no room."""
        try:
            named = work_name(asking.result(timeout=by - time.monotonic())) + question
        except Exception as error:  # the question matters more than its name
            log.warning("%s_UNNAMED code=%s", LABEL, type(error).__name__)
            return question
        return named if len(named) <= 2000 else question  # QuestionText's bound

    def _point(self, asking, chat, key, answer_by):
        """Point ``chat`` at the card just sent (``key``) and at the asking turn's conversation when a Teams message
        can continue it (the Responses lane); the newest card or alert wins. Each failed write is only logged."""
        try:
            chat.ask(key, int(answer_by.timestamp()))
        except Problem as error:
            log.warning("%s_POINT_SKIPPED code=%s", LABEL, error.body["error"]["code"])
        try:
            turn = asking.result()
        except Problem as error:
            log.warning("FA_TEAMS_CHAT_FOLLOW_SKIPPED code=%s", error.body["error"]["code"])
            return
        if turn.state_profile == NATIVE_RESPONSES_PROFILE:
            follow_chat(chat, turn.conversation_id, answer_by.timestamp())

    def deliver(self, principal, qid, attempt):
        """After the 202: re-read the question, find the relay and the owner's address, wake the relay and settle on
        its answer. ``sent`` only once the relay confirms; ``blocked`` is final; anything else leaves the claim to its
        lease, so the waiting Hosted's next report claims it again."""
        try:
            try:
                view = self._waiting(principal, qid, "background", "detached")
            except Problem as error:
                if error.status not in {409, 410}:
                    raise
                self._settle(principal, qid, attempt, state="gave_up", reason="expired")
                return
            agent_id = view.question.command.question.call.agent_id
            relay, reference = self._reference(principal, agent_id)
            if reference is None:
                self._settle(principal, qid, attempt, state="gave_up", reason="no_reference")
                return
            now = view.observed_at
            key = question_notice_key(qid)
            notice, _ = read_notice(self.records, self._partition(principal), key)
            if notice is None or notice.state != "sending" or notice.attempts != attempt:
                return
            if notice.answer_by <= now:
                self._settle(principal, qid, attempt, state="gave_up", reason="expired")
                return
            asked = view.question.command.question
            timed = view.question.command.wait != "detached"
            # ``ask_owner``'s question names its work itself and belongs to no turn.
            asking = _ASKING.submit(self._asking, asked.call) if timed else None
            by = time.monotonic() + NAME_SECONDS
            token = self.sender.token(label=LABEL + "_RELAY")
            if token is None:
                return
            question = self._worded(asking, by, asked.question) if timed else asked.question
            # Both can take seconds. A call started with less than RELAY_BUDGET of lease left could overlap the next
            # claim's, and one at answer_by would show a card no answer can reach.
            now = self.hitl._now()
            if now - notice.lease_at > LEASE - RELAY_BUDGET or notice.answer_by <= now:
                return
            body = RelayQuestion(reference=reference, notice=key, question=question, choices=asked.choices,
                                 allow_freeform=asked.allow_freeform,
                                 minutes_left=min(60, math.ceil((notice.answer_by - now).total_seconds() / 60))
                                 if timed else None)
            outcome = self.sender.ask(relay.invocations_url, body, token, label=LABEL + "_RELAY")
            state = None if outcome is None else outcome.state
            log.warning("%s_WOKE agent_id=%s state=%s", LABEL, agent_id, state)
            if state == "sent":
                # A claim that lost its lease settles nothing and so points nowhere.
                # Nor does ``ask_owner``'s question: it may stay open for weeks, and what the owner types is not for it.
                settled = self._settle(principal, qid, attempt, state="sent", relay_oid=relay.relay_oid,
                                       sent_at=self.hitl._now())
                if isinstance(outcome.messages, list) and outcome.messages:
                    keep_message(self.hitl, self.records, view.question, qid, agent_id, outcome.messages[0], question)
                if settled and timed:
                    self._point(asking, Chat.in_partition(
                        self.records, self._partition(principal), agent_id, relay.relay_oid,
                        reference["conversation"]["id"]), key, notice.answer_by)
            elif state == "blocked":
                self._settle(principal, qid, attempt, state="gave_up", reason="blocked")
        except Problem as error:
            log.warning("%s_UNSETTLED code=%s", LABEL, error.body["error"]["code"])
        except Exception as error:  # the type only: a validation error's text would quote the question
            log.warning("%s_UNSETTLED code=%s", LABEL, type(error).__name__)


def install_question_notice_routes(app, composition, *, environ=None, records=None, credential=None,
                                   relay_transport=None, turns=None):
    environ = os.environ if environ is None else environ
    if not card_notice_enabled(environ):
        return
    hitl = getattr(app.state, "native_hitl", None)
    if records is None and getattr(app.state, "team_data", None) is not None:
        records = app.state.team_data.records
    if hitl is None or records is None:
        raise ValueError(CARD_NOTICE_ENV + " requires FA_NATIVE_HITL_ENABLED=1 and the Team data Table")
    relays = notify_relays(environ, teams_relay_agents(environ))
    sender = None
    if relays:
        credential = credential or getattr(composition, "credential", None)
        if credential is None:
            raise ValueError(NOTIFY_RELAYS_ENV + " requires the API managed identity")
        sender = NotifyRelayClient(credential, relay_transport)
    service = QuestionNotices(hitl, records, relays=relays, sender=sender, turns=turns or _turns(composition))
    app.state.question_notices = service  # the alert clock announces ``ask_owner``'s questions (ADR-0029)
    identity = _principal_dependency(composition.verifier)

    @app.post(NATIVE_HITL_PREFIX + QUESTION_NOTICE_PATH)
    async def report(request: Request, principal=Depends(identity)):
        command = await _body(request, QuestionNoticeReport)
        try:
            reply, attempt = await run_in_threadpool(service.report, principal, command.question_id, command.answer_by)
        except Problem as error:
            code = error.body["error"]["code"]
            if code not in NATIVE_HITL_ERRORS and not code.startswith("QUESTION_NOTICE_"):
                raise
            _log_request_failure(request, code)
            return JSONResponse(status_code=error.status, headers={"Cache-Control": "no-store"}, content={"error": {
                "code": code, "message": "The question was not reported; no one will answer it from Teams.",
                "automatic_retry": False}})
        log.warning("%s agent=%s state=%s attempt=%d", LABEL, principal.actor_id, reply.state, attempt)
        response = _response(reply)
        response.status_code = 202
        if attempt:
            response.background = BackgroundTask(service.deliver, principal, command.question_id, attempt)
        return response
