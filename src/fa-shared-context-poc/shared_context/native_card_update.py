"""ADR-0020 補充 2026-12-26: a Teams card that a notice sent (an alert's, a routine's or background work's) shows its
result, without buttons, once it is decided in the workbench or by a typed command, run by a rule, or can no longer be
decided. So does the card of a question a notice sent, once it is answered or its alert work went on without an answer.

``NativeHitlService`` says when a card was decided, run or closed, right after that is saved, and the detached executor's
minute pass, which reads those cards anyway, when one expired. ``changed`` only queues the card for a thread of its own,
so nothing here can hold up, fail or change a decision. The relay remembers no card for longer than its container lives,
so the API keeps where Teams has it (``NoticeMessage``) and wakes the relay with that, by the notice's own connection and
identity. A card pressed in Teams is written once more.

shortcut: the queue is in memory. A killed process loses it; a card that then expires within the executor's lookback is caught
there, any other stays as it was sent, and a press of it still says what became of the step.
"""

from concurrent.futures import ThreadPoolExecutor
import logging
import time
from typing import Annotated, Literal

from pydantic import Field, JsonValue

from .behavior_auth import BehaviorPrincipal
from .behavior_operations import _parse
from .behavior_wire import WireModel
from .errors import Problem
from .native_card_notice import _LOST, MAX_ATTEMPTS, NoticeMessage, message_key, owner_reference
from .native_hitl import NativeHitlPending
from .native_hitl_attention import approval_code
from .native_hitl_wire import NativeHitlQuestionPending, QuestionText
from .native_question_notice import question_notice_key, read_notice
from .native_teams_relay import CHAT_PARTITION, TEXT, RelayStep, TeamsRelay, _on_card, detached_reply

# Between two tries of one card.
PAUSE_SECONDS = 10
LABEL = "FA_CARD_UPDATE_RELAY"
log = logging.getLogger(__name__)


class RelayCardUpdate(RelayStep):
    """The ``invocations`` body; ``text`` is what the card then says, None for ``state``'s own line."""

    kind: Literal["card_update"] = "card_update"
    reference: dict[str, JsonValue]
    message: str
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    state: Literal["allowed", "denied", "handled", "expired"]
    text: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RelayQuestionUpdate(WireModel):
    """The ``invocations`` body for a question's card, which then says ``text`` above its question."""

    kind: Literal["question_update"] = "question_update"
    reference: dict[str, JsonValue]
    message: str
    question: QuestionText
    state: Literal["answered", "expired"]
    text: str


def settled_question(view):
    """As ``settled_card``, for a question."""
    if view.attention is not None:
        return None
    if view.answer is not None:  # not 助理會接著做: the workbench also takes an answer the turn no longer waits for
        return "answered", _on_card("answered_card", view.answer.answer)
    return "expired", TEXT["question_moved_on" if view.question.command.wait == "detached" else "expired"]


def settled_card(hitl, view):
    """``(state, text)`` as the press that decided it would have left the card, or None while it still waits for the
    owner. Only a background step that was allowed has no words: what came of it is its turn's result, a message of its
    own."""
    if view.decision is None:
        reply = TeamsRelay._settled(view, None)
    elif view.pending.command.wait == "detached" or view.decision.choice == "deny":
        reply = detached_reply(hitl, view.decision.choice)
    else:
        return "allowed", None
    return None if reply is None else (reply.card, reply.text)


class CardUpdates:
    def __init__(self, notices, *, sleep=time.sleep):
        self.notices, self.hitl, self.records, self.sleep = notices, notices.hitl, notices.records, sleep
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fa-card-update")
        self.queued = set()  # an expired card comes up every minute

    def changed(self, pid, *, question=False):
        """Card or question ``pid`` may no longer wait for the owner. Never blocks or raises."""
        if pid in self.queued:
            return
        self.queued.add(pid)
        try:
            self.pool.submit(self.run_logged, pid, question)
        except RuntimeError:  # the process is ending
            log.warning("FA_CARD_UPDATE_DEFERRED card=%s code=stopping", pid[:8])

    def run_logged(self, pid, question):
        self.queued.discard(pid)  # before the card is read: what changes from here on queues it again
        try:
            self.run(pid, question)
        except Exception as error:  # the type only: a validation error's text would quote the card's arguments
            log.warning("FA_CARD_UPDATE_DEFERRED card=%s code=%s", pid[:8],
                        error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__)

    def run(self, pid, question):
        """Writes the card once, if a notice sent it and it no longer waits."""
        saved = self.hitl.store.read_record(pid)
        if saved is None:  # a call that never had a card was authorized
            return
        pending = self.hitl._load(saved, pid, NativeHitlQuestionPending if question else NativeHitlPending)
        partition = CHAT_PARTITION.format(tenant=pending.tenant_id, team=pending.team_id)
        try:
            record = self.records.get(partition, message_key(pid))
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return
        row = _parse(record.payload, NoticeMessage)
        if row.state != "open":
            return
        scope = self.hitl.resolve_agent(row.agent_id)
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read"}))
        view = self.hitl.read_question(owner, pid) if question else self.hitl.read(owner, pid)
        settled = settled_question(view) if question else settled_card(self.hitl, view)
        if settled is None:
            return
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if attempt > 1:
                self.sleep(PAUSE_SECONDS)
            sent = self._send(owner, row, view, *settled)
            log.warning("FA_CARD_UPDATE agent_id=%s card=%s now=%s attempt=%d sent=%s", row.agent_id, pid[:8],
                        settled[0], attempt, sent)
            if sent:
                break
        try:
            self.records.replace(partition, message_key(pid), row.model_copy(
                update={"state": "done" if sent else "gave_up"}).model_dump(mode="json"), record.etag)
        except Problem as error:
            # Another API replica wrote the same card meanwhile; it shows the same.
            if error.body["error"]["code"] not in _LOST:
                raise

    def _relay(self, owner, row):
        """The one that sent the card: the owner may have moved notices since, and no other knows its message."""
        relays = self.notices.relays
        if not hasattr(relays, "sent_by"):  # without Slack there is one place only
            return relays.get(row.agent_id)
        if row.question is None:
            notice, _ = self.notices._load(owner, row.pending_id)
        else:
            notice, _ = read_notice(self.records, CHAT_PARTITION.format(tenant=owner.tenant_id, team=owner.team),
                                    question_notice_key(row.pending_id))
        if notice is None or notice.relay_oid is None:  # it was sent, but that could not be saved
            return relays.get(row.agent_id)
        return relays.sent_by(row.agent_id, notice.relay_oid)

    def _send(self, owner, row, view, state, text):
        relay, sender = self._relay(owner, row), self.notices.sender
        reference = None if relay is None else owner_reference(self.hitl, self.records, owner, relay, row.agent_id)
        token = None if reference is None else sender.token(label=LABEL)
        if token is None:
            return False
        fields = {"reference": reference, "message": row.message, "state": state, "text": text}
        body = (self.notices.step(view.pending, RelayCardUpdate, code=approval_code(row.pending_id), **fields)
                if row.question is None else RelayQuestionUpdate(question=row.question, **fields))
        return sender.send(relay.invocations_url, body, token, label=LABEL) == "sent"
