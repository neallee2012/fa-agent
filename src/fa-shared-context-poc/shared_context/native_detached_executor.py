"""ADR-0028 step 2: after the owner allows a detached card, the API opens the one executor turn that carries it out.

``FA_NATIVE_HITL_DETACHED_EXECUTOR=1`` (API only, default off; needs the API routine clock and native HITL). The
owner's allow (workbench ``/decisions`` and Teams both go through ``NativeHitlService.submit``) queues ``run`` for the
card; the routine clock's tick runs it again for every recent card, so a crash between the decision and the send is
recovered. The executor turn's RID is fixed by the card, its submission is saved create-only before the first send
and Hosted creates or reads ``rid:<RID>``, so no repeat ever opens a second turn. The turn continues the card's own
conversation with the original turn's ``routine`` (still unattended) and never takes an alert binding's
``in_flight``; on the Responses lane it waits behind the assistant's running turn instead of being refused, while on
the Invocations lane a steering queue that stays full ends it ``busy_refused`` (not run; the grant just lapses).
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone
import hashlib
import json
import logging
import os
from time import monotonic
from typing import Literal

from pydantic import Field, ValidationError

from .behavior_native_turn_wire import (
    NATIVE_MODEL_OUTPUT_LIMIT, FailureCode, NativeAgentCommand, NativeConversationRead, NativeOutcome, NativeRead,
    NativeRoutineSubmit,
    continuation_request_id,
)
from .behavior_operations import control_key
from .behavior_store import ControlChanges, ControlRequest, ControlWrite
from .behavior_wire import WireModel
from .errors import Problem
from .native_alert_watch import TAIPEI_TIME, card_fate, taipei
from .native_hitl import OPEN_CARD_PREFIX, _OpenCard, _State
from .native_continuation_wire import MAX_AUTOMATIC_CONTINUATIONS
from .native_hitl_wire import NativeHitlOnceGrant, NativeHitlPending, NativeHitlTurn, hitl_key
from .native_routine_wire import NativeDetachedCard, NativeRoutineCurrent, native_executor_request_id

EXECUTOR_ENV = "FA_NATIVE_HITL_DETACHED_EXECUTOR"
FINAL = frozenset({"completed", "unknown", "busy_refused"})
# How long the clock follows an executor turn after its card's allow can last no longer.
FOLLOW = timedelta(hours=3)
_LOG = logging.getLogger(__name__)


def executor_enabled(environ=None):
    value = (os.environ if environ is None else environ).get(EXECUTOR_ENV, "")
    if value not in {"", "0", "1"}:
        raise ValueError(EXECUTOR_ENV + " must be absent, 0 or 1")
    return value == "1"


def _code(error):
    return error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__


def executor_content(action, raised=TAIPEI_TIME, allowed=TAIPEI_TIME, resolved=TAIPEI_TIME):
    """The executor turn's message: when the card was raised and allowed, when its alert resolved (None: not yet, or no
    alert), the card's exact tool, target and arguments, and what its reply is for; None when it cannot be sent. The
    defaults make the longest message, so a card that passes ``/pending`` always fits."""
    shown = json.dumps({"tool": action.tool, "target": action.target, "arguments": action.arguments},
                       ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    content = (f"主人已在批准卡上允許下面這一個動作（{raised} 提出，{allowed} 允許"
               + (f"；這則告警已在{resolved} 解除" if resolved else "") + "）。先用不需要批准的唯讀工具確認它還需要、還適用；"
               "是就照這個工具、目標與參數呼叫一次（不要改參數），不是就不要執行，並說明原因。"
               "再依結果接著處理這段對話；之後要批准的動作照常用工具提出。最後的回覆像傳簡訊給主人：結果怎樣、他要不要做什麼。\n" + shown)
    try:
        return NativeAgentCommand(request_id="size-check", content=content).content
    except ValidationError:
        return None


class ExecutorSend(WireModel):
    """Create-only, written before the first send: every resend repeats this submission, and Hosted's
    ``/routine/check`` finds the executor turn by its RID here."""
    kind: Literal["native_detached_executor_send"] = "native_detached_executor_send"
    submission: NativeRoutineSubmit


class ExecutorDone(WireModel):
    """Create-only; the clock stops here. Either the executor turn reached a final receipt and its usage was accounted,
    or (``refused``) a refusal before the first send that every resend would meet again. ``reason``: why the card's
    action did not run (Hosted's ``busy_refused`` failure code, or that refusal's code), or that an ``unknown`` turn only
    lost its reply (``NATIVE_MODEL_OUTPUT_LIMIT``)."""
    kind: Literal["native_detached_executor_done"] = "native_detached_executor_done"
    status: Literal["completed", "unknown", "busy_refused", "refused"]
    reason: FailureCode | None = Field(default=None, exclude_if=lambda value: value is None)
    # ADR-0029, kept only from a turn that has an ``outcome``: how it says it left its work (without the summary), and
    # whether the owner cancelled it. Its ``status`` is then the last continuation's.
    outcome: NativeOutcome | None = Field(default=None, exclude_if=lambda value: value is None)
    cancelled: bool = Field(default=False, exclude_if=lambda value: not value)


def _read(record, model):
    return None if record is None else model.model_validate_json(json.dumps(record.payload["data"]))


def _window(pending):
    """How long a detached card waits for the owner, and its allow for its turn."""
    return pending.expires_at - pending.created_at


def _open_key(at):
    return OPEN_CARD_PREFIX + at.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")


class DetachedExecutor:
    def __init__(self, routines, turns):
        """``turns(agent_id)``: (gateway, the owner's read principal), as the alert result notice reads turns. ``hitl``
        is the Team's HITL service, installed after the routine routes; None leaves the executor idle."""
        self.routines, self.turns, self.hitl = routines, turns, None
        self.owner = routines.owner
        self.store = self.owner.runtime.store
        identity = self.owner.config.identity
        self.tenant_id, self.team_id = identity.tenant_id, identity.team_id
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fa-detached-exec")
        # ``ended(pid)``: the card's alert work has ended (``NativeAlertService.card_ended``), so no turn opens.
        self.ended = lambda pid: False
        # ``named(pid)``: the alert the card is for, in front of its purpose (``NativeAlertService.card_named``), or "".
        self.named = lambda pid: ""
        # ``resolved(pid)``: when that alert's source said it was over, or None.
        self.resolved = lambda pid: None
        # Cards the clock has nothing left to do for. shortcut: in memory, so a restart reads each once more.
        self._over = set()
        # ``results()``: the alert result notice's sender (``ResultEvents``), or None while Teams gets no result.
        self.results = lambda: None

    def key(self, kind, rid):
        return control_key("native-detached-exec-" + kind, self.tenant_id, self.team_id, rid)

    # --- the owner's allow ---

    def allowed(self, pid):
        """``NativeHitlService.submit`` after an allow is saved; never blocks or fails the owner's decision."""
        self.pool.submit(self.run_logged, pid)

    def run_logged(self, pid):
        try:
            status = self.run(pid)
        except Exception as error:
            _LOG.warning("FA_DETACHED_EXECUTOR_DEFERRED card=%s code=%s", pid[:8], _code(error))
            return None
        if status is not None:
            _LOG.warning("FA_DETACHED_EXECUTOR_SENT card=%s status=%s", pid[:8], status)
        return status

    def rid(self, pid):
        call = self.hitl.card_command(pid).action.call
        return native_executor_request_id(self.tenant_id, self.team_id, call.agent_id, pid)

    def done(self, pid):
        """How card ``pid``'s executor turn ended; None before that."""
        return _read(self.store.read_record(self.key("done", self.rid(pid))), ExecutorDone)

    def allowed_at(self, pid):
        """When the owner allowed card ``pid``: its allow lasts as long as the card did, from the click."""
        grant = _read(self.store.read_record(hitl_key("grant", self.tenant_id, self.team_id, pid)), NativeHitlOnceGrant)
        return grant.expires_at - _window(self.hitl._load(self.store.read_record(pid), pid, NativeHitlPending))

    def fate(self, pid):
        """What the card's records say happened (``native_alert_watch.card_fate``), read on its own rows only."""
        pending = self.hitl._load(self.store.read_record(pid), pid, NativeHitlPending)
        state = _read(self.store.read_record(hitl_key("state", self.tenant_id, self.team_id, pid)), _State)
        grant = _read(self.store.read_record(hitl_key("grant", self.tenant_id, self.team_id, pid)), NativeHitlOnceGrant)
        used = self.store.read_record(hitl_key("detached-use", self.tenant_id, self.team_id, pid)) is not None
        rid = native_executor_request_id(pending.tenant_id, pending.team_id, pending.command.action.call.agent_id, pid)
        done = _read(self.store.read_record(self.key("done", rid)), ExecutorDone)
        followed = pending.expires_at + _window(pending) + FOLLOW
        # A turn stopped at its output limit had its calls' answers, as a completed one does: only its reply is missing.
        ended = (None if done is None else "completed" if done.reason == NATIVE_MODEL_OUTPUT_LIMIT else done.status)
        return card_fate(state.status, self.hitl._now(), pending.expires_at, None if grant is None else grant.expires_at,
                         used, ended, followed)

    def origin(self, pid):
        """The RID of the alert or scheduled turn card ``pid`` goes back to, through the executor turns between."""
        while True:
            rid = self.hitl.card_command(pid).action.call.request_id
            saved = _read(self.store.read_record(self.key("send", rid)), ExecutorSend)
            if saved is None:
                return rid
            pid = saved.submission.routine.executes.pending_id

    def raised(self, pid):
        """ADR-0028 step 2b: the detached cards card ``pid``'s executor turn and its continuations raised, in order;
        read from their turn index rows only, so () before that turn raised any. A continuation's card is found too, so
        once its work ended (a handed-off executor turn is ``uncertain``) ``card_ended`` still refuses it."""
        pending = self.hitl._load(self.store.read_record(pid), pid, NativeHitlPending)
        return self._raised_by(pending, native_executor_request_id(
            pending.tenant_id, pending.team_id, pending.command.action.call.agent_id, pid))

    def _raised_by(self, pending, root):
        """The detached cards the turn ``root`` of ``pending``'s conversation and its continuations raised, in order."""
        call = pending.command.action.call
        rids = (root, *(continuation_request_id(call.agent_id, call.conversation_id, root, attempt)
                        for attempt in range(1, MAX_AUTOMATIC_CONTINUATIONS + 1)))
        return tuple(card for rid in rids for card in self.hitl.detached_cards(
            pending.tenant_id, pending.team_id,
            NativeHitlTurn(agent_id=call.agent_id, conversation_id=call.conversation_id, request_id=rid)))

    def _asked_anew(self, pending):
        """Whether ``pending`` is a routine's card and its latest run has raised a card of its own since."""
        later = self.routines.later_run(pending.command.action.call.agent_id, self.origin(pending.pending_id))
        return later is not None and any(
            self.hitl._load(self.store.read_record(pid), pid, NativeHitlPending).created_at > pending.created_at
            for pid in self._raised_by(pending, later))

    # --- sending ---

    def run(self, pid):
        """Sends or follows the card's executor turn; its receipt status, or None when there is nothing to do. Sends
        only while the owner's allow is live; a turn Hosted already holds is followed to its end. A card that can never
        have more to do joins ``_over``."""
        pending = self.hitl._load(self.store.read_record(pid), pid, NativeHitlPending)
        if pending.command.wait != "detached":
            self._over.add(pid)
            return None
        call = pending.command.action.call
        rid = native_executor_request_id(pending.tenant_id, pending.team_id, call.agent_id, pid)
        done = _read(self.store.read_record(self.key("done", rid)), ExecutorDone)
        if done is not None:
            if self._report(call.agent_id, rid, done.status, pid):
                self._over.add(pid)
            return None
        saved = _read(self.store.read_record(self.key("send", rid)), ExecutorSend)
        if saved is None:
            # Denied, expired or closed, with nothing sent: skipped on one read, not the card's full view.
            state = _read(self.store.read_record(hitl_key("state", self.tenant_id, self.team_id, pid)), _State)
            undecided = state is not None and state.status == "pending"
            if not undecided and (state is None or state.status != "allow"):
                self._over.add(pid)
                return None
            if self.hitl._now() < pending.expires_at:
                # The owner is not asked for what can no longer run, nor for what a routine's later run asked anew.
                if self.ended(pid):
                    self.hitl.end_detached(pid)
                    return None
                if undecided and self._asked_anew(pending):
                    self.hitl.end_detached(pid, undecided=True)
                    return None
            elif undecided:
                self._over.add(pid)
            if undecided:
                return None
        _, owner = self.turns(call.agent_id)
        view = self.hitl.read(owner, pid)
        live = view.status == "allow" and view.grant is not None and self.hitl._now() < view.grant.expires_at
        if saved is None and not live:
            self._over.add(pid)
            return None
        return self._send(call, view, rid, saved, live)

    def _send(self, call, view, rid, saved, live):
        from .behavior_native_responses_api import submit_native_turn
        from .behavior_native_turn_api import NativeTurnGateway
        from .behavior_team_registry import resolve_agent_scope
        from .native_agent_api import NativeAgentRelayGateway
        from .native_alerts import _closing

        scope = resolve_agent_scope(self.store, self.owner.config, call.agent_id)
        composition, raw_client = NativeAgentRelayGateway(self.owner, enabled=self.routines.enabled)._client(
            scope, prepared=False)
        control = composition.runtime.work_policy

        def current():
            self.routines._current(control, write=True)

        client = self.routines._session_now(composition, raw_client, call.agent_id, current, rid,
                                           "NATIVE_ROUTINE_UNCONFIRMED")
        original = self.routines._original(client, rid)
        if original is None and (not live or self.ended(view.approval.pending_id)):
            # The allow ended before Hosted took the turn (e.g. an image that refuses ``executes`` with 422), or its
            # alert incident ended (the alert clock then closes the card): never sent after it.
            return None
        if original is None or original.status == "accepted":
            try:
                current()
                conversation, _ = NativeTurnGateway._invoke(
                    client, NativeConversationRead(conversation_id=call.conversation_id))
                submission = saved.submission if saved is not None else self._save(
                    rid, self._submission(client, view, rid, composition, control, conversation, current))
            except Problem as error:
                # Not when another sender saved this turn meanwhile: it may already be running.
                if original is None and _closing(error) and self.store.read_record(self.key("send", rid)) is None:
                    self._refused(rid, view, error)
                raise
            try:
                original, _ = submit_native_turn(
                    composition, client, submission.command,
                    submission.capture if original is None else original.capture,
                    routine=submission.routine, original=original, conversation=conversation, before_send=current)
            except Problem as error:
                # As an alert's: trigger data Hosted could not read back, refused before rid:<RID> every time.
                if (original is None and (error.status, error.body["error"]["code"]) == (422, "NATIVE_ROUTINE_INVALID")
                        and error.body["error"].get("not_dispatched") is True):
                    self._refused(rid, view, error)
                raise
        NativeTurnGateway._accounted(control, (original, None), composition)
        if original.status in FINAL:
            work = {}
            if original.outcome is not None and (results := self.results()) is not None:
                last = results.last(original)
                if last is None:  # a continuation still owns it
                    return original.status
                original, work = last, {
                    "outcome": (last.outcome or original.outcome).model_copy(update={"summary": ""}),
                    "cancelled": last.cancel_requested or last.failure_code == "NATIVE_TURN_CANCELLED"}
            # busy_refused (Invocations lane, steering queue still full after its retries): the turn never started, so
            # the card stays allowed and unused until its grant lapses (approved, not executed).
            reason = (original.failure_code if original.status == "busy_refused"
                      or original.failure_code == NATIVE_MODEL_OUTPUT_LIMIT else None)
            self._create("done", rid, ExecutorDone(status=original.status, reason=reason, **work))
            if original.status == "busy_refused":
                _LOG.warning("FA_DETACHED_EXECUTOR_NOT_RUN card=%s rid=%s reason=%s",
                             view.approval.pending_id[:8], rid[:8], reason)
            self._report(call.agent_id, rid, original.status, view.approval.pending_id)
        return original.status

    def _report(self, agent_id, rid, status, pid):
        """Neal 2026-12-11: the reply of an executor turn that ran (``completed``, or ``unknown`` after it started) goes
        to the owner's Teams chat once. Only after ``done`` is saved, so ``fate`` never waits on it; a send that has
        not settled is tried again by the clock's next ``run`` of the card, within the tick's lookback. True once nothing
        more is owed."""
        results = self.results()
        return (results is None or status not in {"completed", "unknown"}
                or results.executor_result(rid, agent_id, self.fate(pid) == "executed"))

    def _refused(self, rid, view, error):
        code = error.body["error"]["code"]
        self._create("done", rid, ExecutorDone(status="refused", reason=code))
        _LOG.warning("FA_DETACHED_EXECUTOR_NOT_RUN card=%s rid=%s reason=%s", view.approval.pending_id[:8], rid[:8],
                     code)

    def _submission(self, client, view, rid, composition, control, conversation, current):
        """The original turn's routine, carrying this card, with the settings of the card's conversation checked as
        current as a routine's are; content is the card's action."""
        from .behavior_native_capture import resolve_routine_capture
        from .behavior_native_responses_api import turn_profile
        from .behavior_native_turn_api import NativeTurnGateway

        action = view.pending.command.action
        content = executor_content(action, taipei(view.pending.created_at),
                                   taipei(view.grant.expires_at - _window(view.pending)),
                                   self._resolved(view.approval.pending_id))
        if content is None:  # a card saved before the executor's /pending bound
            raise Problem(413, "NATIVE_HITL_CARD_TOO_LARGE", "the card's action does not fit one turn's message")
        first, _ = NativeTurnGateway._invoke(client, NativeRead(request_id=action.call.request_id))
        # An executor turn's own card (ADR-0028 step 2b) opens the next one: its routine with this card in executes.
        if first.routine is None:
            raise Problem(409, "NATIVE_ROUTINE_INVALID", "a detached card comes only from an unattended original turn")
        routine = first.routine.model_copy(update={
            "executes": NativeDetachedCard(pending_id=view.approval.pending_id,
                                           pending_digest=view.approval.pending_digest),
            "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()})
        if routine.request_id != rid:
            raise Problem(409, "NATIVE_ROUTINE_INVALID", "the executor turn differs from its card")
        command = NativeAgentCommand(request_id=rid, conversation_id=action.call.conversation_id, content=content,
                                     model=first.command.model)
        capture = resolve_routine_capture(control, composition.assistant.authority, command,
                                          conversation=conversation, authorize=current)
        return NativeRoutineSubmit(command=command, capture=capture, routine=routine,
                                   state_profile=turn_profile(capture, conversation=conversation))

    def _resolved(self, pid):
        """``resolved`` in words. Only a help to the turn, so a failure to read it never holds up what was allowed."""
        try:
            at = self.resolved(pid)
        except Exception as error:
            _LOG.warning("FA_DETACHED_EXECUTOR_RESOLVED_UNREAD card=%s code=%s", pid[:8], _code(error))
            return None
        return None if at is None else taipei(at)

    def _save(self, rid, submission):
        self._create("send", rid, ExecutorSend(submission=submission))
        return _read(self.store.read_record(self.key("send", rid)), ExecutorSend).submission

    def _create(self, kind, rid, value):
        """Create-only; a concurrent first write wins and this one writes nothing."""
        key = self.key(kind, rid)
        self.store.transact(
            ControlRequest(request_id=self.key(kind + "-request", rid),
                           request_digest=hashlib.sha256(key.encode()).hexdigest(), read_set=(key,)),
            lambda rows: ControlChanges(
                writes=() if rows[key] is not None else (
                    ControlWrite(row_id=key, mode="create", data=value.model_dump(mode="json")),),
                result={"request_id": key}))

    # --- the routine clock ---

    def tick(self, note, deadline, clock=monotonic):
        """Recent detached cards only, not a full scan: open-card rows (keyed by the card's expiry) from the oldest whose
        executor turn is still followed (``fate``) up to the latest expiry a detached card created now can have. An
        allowed one with no executor receipt yet is sent; one whose turn is not final is followed; one with nothing left
        to do is skipped (``_over``). ``note`` logs each card's status or failure once, not every minute."""
        if self.hitl is None:
            return
        # At least a day: after the setting is shortened, the cards raised before it still wait and run as they said.
        window = max(timedelta(seconds=self.hitl.wait_seconds["detached"]), timedelta(days=1))
        now = self.hitl._now()
        key_range = (_open_key(now - window - FOLLOW), _open_key(now + window + timedelta(seconds=1)))
        listed = set()
        after = None
        while clock() < deadline:
            rows, after = self.store.read_record_page(limit=20, continuation=after, key_range=key_range)
            for identifier, record in rows:
                row = _OpenCard.model_validate_json(json.dumps(record.payload["data"]))
                if ((row.tenant_id, row.team_id, row.card_kind) != (self.tenant_id, self.team_id, "native_hitl_pending")
                        or clock() >= deadline):
                    continue
                listed.add(row.card_id)
                if now - FOLLOW < row.expires_at <= now and self.hitl.card_updates is not None:
                    # Nobody waits on a detached card, so nothing else says that it expired undecided.
                    self.hitl.card_updates.changed(row.card_id)
                if row.card_id in self._over:
                    continue
                key = ("detached", row.card_id)
                try:
                    status = self.run(row.card_id)
                except Exception as error:
                    note(key, _code(error), "FA_DETACHED_EXECUTOR_DEFERRED card=%s code=%s", row.card_id[:8],
                         _code(error))
                    continue
                if status is not None:
                    note(key, status, "FA_DETACHED_EXECUTOR_SENT card=%s status=%s", row.card_id[:8], status,
                         settled=status in FINAL)
            if after is None:
                self._over &= listed
                return

    # --- Hosted's /routine/check for an executor turn ---

    def check(self, control, agent_id, command):
        """None when ``command`` names no executor turn."""
        saved = _read(self.store.read_record(self.key("send", command.request_id)), ExecutorSend)
        if saved is None:
            return None
        origin = saved.submission.routine
        if (origin.agent_id != agent_id or origin.request_id != command.request_id
                or (origin.conversation_id, origin.occurrence.definition_sha256) != (
                    command.conversation_id, command.definition_sha256)):
            raise Problem(403, "NATIVE_ROUTINE_SCOPE", "the executor turn differs from its saved submission")
        self.routines._current(control, write=True)
        return NativeRoutineCurrent(**command.model_dump())
