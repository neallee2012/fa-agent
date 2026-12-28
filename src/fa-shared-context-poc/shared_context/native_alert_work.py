"""ADR-0029: an alert is one piece of work that goes on until its owner agrees to stop.

A work starts when the alert's first turn ends; a turn without an ``outcome`` counts as ``unreported``. Its turns are
rounds: the alert turn, each turn the API clock opens to go on, and
each executor turn of a card the owner allowed. ``next_step`` alone decides what comes next, from the records;
``AlertWorkService`` reads them and carries it out, once a minute.
"""

import logging
import os
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field

from .behavior_native_turn_wire import (
    NATIVE_STATE_FULL, NativeOutcome, continuation_request_id, material_digest)
from .behavior_store import ControlChanges, ControlRequest
from .behavior_wire import Digest, Identifier, WireModel
from .errors import Problem
from .native_alert_watch import ACTED, LINES, action_name, alert_facts, busy_left, card_action, rule_of, taipei
from .native_continuation_wire import MAX_AUTOMATIC_CONTINUATIONS
from .native_hitl_wire import NativeHitlTurn
from .native_result_notice import ALERT_OPENING, MESSAGE_BYTES, _cut
from .native_routine_wire import native_alert_request_id

BUDGET_ENV = "FA_ALERT_WORK_BUDGET_USD"
# A round costs at least this share of the budget, so rounds that fail free, went unmeasured or stay cheap end too.
ROUND_SHARE = 5
# What the closing message says of the results; the rest of it, the actions' names above all, needs the other half.
RESULTS_BYTES = MESSAGE_BYTES // 2
# Open alerts of one work kept by ID: as many as fit its row.
ALERTS_KEPT = 40
# The clock reads every open work of a binding each minute, and their list is one row. With this many, an alert's turn
# ends without opening one, as a turn without an ``outcome`` does.
OPEN_KEPT = 24
AGREE, GO_ON = "同意結案", "繼續查"
ROUND_CONTENT = (
    "這則告警還沒處理完，請在這段對話接著做，直到知道根因，並已提出怎麼修或怎麼避免。先看前面查到哪裡，換一個方法，"
    "不要重複查過的查詢。trigger_data 的 work 是平台自己的紀錄，寫上一輪之後的新狀況，可以直接當事實：cards 的 ran 是那個動作"
    "有沒有執行（yes 不代表成功，unknown 才是不確定）。主人選了繼續查，而提過的動作沒有執行、現在還需要，就再提一次。")
_LOG = logging.getLogger(__name__)

End = Literal["stopped", "resolved", "agreed", "denied"]


def work_budget(environ=None):
    """One work's budget in micro-USD (``FA_ALERT_WORK_BUDGET_USD``, whole dollars, default 5)."""
    value = (os.environ if environ is None else environ).get(BUDGET_ENV, "5")
    if not value.isdigit() or not 1 <= int(value) <= 1000:
        raise ValueError(BUDGET_ENV + " is whole US dollars from 1 to 1000")
    return int(value) * 1_000_000


def subject_of(trigger_data):
    """What a notification is about, from the data its intent keeps: a generic event's ``correlation_id``, or an Azure
    alert's rule and resources (the first five and their count); one that names neither is only about itself."""
    event = trigger_data.get("event")
    if event is not None:
        named = ["event", event.get("correlation_id") or event["id"]]
    else:
        essentials = trigger_data["essentials"]
        rule = rule_of(essentials)
        named = ["azure", rule, sorted(item.lower() for item in essentials.get("alertTargetIDs", ())),
                 essentials.get("alertTargetCount")] if rule else ["azure", essentials["alertId"]]
    return material_digest({"subject": named})


def resolved_times(alerts, ends):
    """When each saved alert (RID -> intent) was resolved, or None. ``ends``: its own Resolved. One ``resolved`` event
    covers every event of its matter that came before it."""
    def covers(end, other, alert):
        return end is not None and end.fired_at >= alert.fired_at and (
            other is alert or "event" in alert.trigger_data
            and subject_of(other.trigger_data) == subject_of(alert.trigger_data))

    return {rid: max((ends[item].fired_at for item, other in alerts.items() if covers(ends[item], other, alert)),
                     default=None) for rid, alert in alerts.items()}


class WorkTurn(WireModel):
    """A turn of a work as it ended. ``outcome`` without its summary: the text stays in the turn's own receipt."""
    request_id: Identifier
    outcome: NativeOutcome
    cards: tuple[Digest, ...] = ()
    failed: bool = False
    cancelled: bool = False


def work_turn(rid, last, cards):
    """Turn ``rid`` as its last receipt (its own or a continuation's) says it ended."""
    return WorkTurn(
        request_id=rid, cards=cards, failed=last.status != "completed",
        outcome=(last.outcome or NativeOutcome(status="unreported")).model_copy(update={"summary": ""}),
        cancelled=last.cancel_requested or last.failure_code == "NATIVE_TURN_CANCELLED")


class WorkAlert(WireModel):
    alert_id: str
    subject: Digest


class AlertWork(WireModel):
    """``work_id``: the RID of its first turn. ``unresolved``: its alerts whose source has not resolved them (``more``:
    others did not fit, so it never counts as resolved). ``turn``: the last turn the clock opened, as it ended;
    ``running``: the one it opened since. ``refused``: that one can never be sent, or
    ``turn`` left the conversation full, so the next could not be kept (``AlertWorkService._full``). ``seen``: the last
    turn the clock saw end, executor turns included, and when. ``spent``, ``limit``: micro-USD of the turns before
    ``turn``, and in all; ``acted``: the cards those turns ran or may have."""
    kind: Literal["native_alert_work"] = "native_alert_work"
    work_id: Identifier
    revision: Annotated[int, Field(ge=1)] = 1
    binding_id: Identifier
    agent_id: Identifier
    conversation_id: Identifier
    alert_id: str
    fired_at: datetime
    essentials: dict
    unresolved: tuple[WorkAlert, ...]
    more: bool = False
    resolved_at: datetime | None = None
    refired_at: datetime | None = None
    turn: WorkTurn
    running: Identifier | None = None
    refused: bool = False
    rounds: Annotated[int, Field(ge=1)] = 1
    seen: Identifier
    seen_at: datetime
    spent: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1)]
    acted: tuple[Digest, ...] = ()
    asked: Digest | None = None
    asked_at: datetime | None = None
    told_resolved: datetime | None = None
    told_refired: Digest | None = None
    ended: End | None = None

    def fired(self, alert_id, subject, at):
        kept = len(self.unresolved) < ALERTS_KEPT
        return self.model_copy(update={
            "unresolved": (*self.unresolved, WorkAlert(alert_id=alert_id, subject=subject)) if kept else self.unresolved,
            "more": self.more or not kept, "resolved_at": None, "refired_at": at})

    def cleared(self, alert_id, subject, at):
        """``alert_id``'s Resolved; ``subject``: every alert of that matter, or None for this one alone."""
        left = tuple(item for item in self.unresolved if item.alert_id != alert_id and item.subject != subject)
        done = bool(self.unresolved) and not left and not self.more
        return self.model_copy(update={"unresolved": left, "resolved_at": at if done else self.resolved_at})


class OpenWork(WireModel):
    """``subjects`` (``subject_of``): a new alert of one joins this work; none once it ended and only owes a message."""
    work_id: Identifier
    subjects: tuple[Digest, ...]


class OpenWorks(WireModel):
    """The binding's works that have not ended, oldest first."""
    kind: Literal["native_alert_works"] = "native_alert_works"
    open: tuple[OpenWork, ...] = ()

    def about(self, subject):
        return next((item.work_id for item in self.open if subject in item.subjects), None)


@dataclass(frozen=True)
class WorkFacts:
    """What the records say of a work now. ``status``: how its last turn left it. ``ask``: it needs the owner whatever
    the status says (an action that may or may not have run, a round that can never be sent). ``acted_at``: when the
    owner allowed the action that turn carried out."""
    now: datetime
    status: Literal["done", "not_done", "unreported"]
    seen_at: datetime
    wait: timedelta = timedelta(0)
    stopped: bool = False
    busy: bool = False
    denied: bool = False
    ask: bool = False
    acted_at: datetime | None = None
    resolved_at: datetime | None = None
    refired_at: datetime | None = None
    asked: Literal["open", "closed", "agree", "go_on"] | None = None
    asked_at: datetime | None = None
    affordable: bool = True


def next_step(facts):
    """ADR-0029 §2, first match wins. It reads the last turn only, so the same records always give the same step."""
    def news(at, since):
        return at is not None and at > since

    if facts.stopped:
        return "stopped"
    if facts.busy:
        return "wait"
    if facts.status == "done" and facts.acted_at is not None and news(facts.resolved_at, facts.acted_at):
        return "resolved"
    refired = news(facts.refired_at, facts.asked_at or facts.acted_at or facts.seen_at)
    if facts.asked is not None:
        if facts.asked == "agree":
            return "agreed"
        # "closed": the clock closed the card to go on and stopped before it saved the round.
        go_on = facts.asked in {"go_on", "closed"} or refired and facts.affordable
        return "round" if go_on else "wait"
    if facts.denied and facts.status != "not_done":
        return "denied"
    if not refired and not news(facts.resolved_at, facts.seen_at) and facts.now < facts.seen_at + facts.wait:
        return "wait"
    ask = facts.ask or facts.status == "done" and not refired
    return "ask" if ask or not facts.affordable else "round"


@dataclass(frozen=True)
class WorkChain:
    """A work's last platform turn followed through the cards the owner allowed. ``turn``: the last one that ended;
    ``rids``: every turn since the platform's; ``fates``: ``turn``'s cards; ``acted``: ``(pid, unsure)`` of each card
    that ran or may have; ``acted_at``: when the one ``turn`` carried out was allowed."""
    turn: WorkTurn
    rids: tuple[str, ...]
    fates: dict
    acted: tuple
    acted_at: datetime | None

    @property
    def busy(self):
        return any(fate in {"running", "waiting"} for fate in self.fates.values())

    @property
    def unsure(self):
        return bool(self.acted) and self.acted[-1][1]


def going_on(last, cards, now):
    """The last line of the alert's first reply when FA goes on by itself; "" when the owner is asked next."""
    turn = work_turn(last.request_id, last, cards)
    if cards or turn.cancelled or last.failure_code == NATIVE_STATE_FULL:
        return ""
    if turn.outcome.wait_minutes:
        return f"我會在{taipei(now + timedelta(minutes=turn.outcome.wait_minutes))} 左右再看一次。"
    return "" if turn.outcome.status == "done" else "我會接著查。"


class _Moved(Exception):
    """The work changed after it was read; the next tick reads it again."""


class AlertWorkService:
    """The works of ``alerts`` (``NativeAlertService``), in the same store and under the same bindings."""

    def __init__(self, alerts):
        self.alerts, self.budget = alerts, work_budget()
        # The sender of the owner's question cards (``QuestionNotices``), installed later; None: the workbench alone.
        self.questions = lambda: None
        self.owed = []  # (owner, question) of this tick's waiting cards, sent as the tick ends (``send_owed``)

    @property
    def on(self):
        return self.alerts.result_notice is not None and self.alerts.hitl() is not None

    def key(self, work_id):
        return self.alerts.key("work", work_id)

    def open_key(self, binding_id):
        return self.alerts.key("works", binding_id)

    def _read(self, key, model):
        from .native_alerts import _read
        return _read(self.alerts.store.read_record(key), model)

    def open(self, binding_id):
        """The binding's open works, those that only owe their closing message included."""
        return (self._read(self.open_key(binding_id), OpenWorks) or OpenWorks()).open if self.on else ()

    def room(self, binding_id):
        """Whether an ended turn can open one more work."""
        if len(self.open(binding_id)) < OPEN_KEPT:
            return True
        _LOG.warning("FA_ALERT_WORK_FULL binding=%s", binding_id[:8])
        return False

    def load(self, work_id):
        return self._read(self.key(work_id), AlertWork)

    def _save(self, work, **changes):
        """``work`` with ``changes`` under CAS on its revision; ending it also takes it off the binding's open list."""
        from .native_alerts import _read, _write
        updated = work.model_copy(update={**changes, "revision": work.revision + 1})
        key, open_key, wrote = self.key(work.work_id), self.open_key(work.binding_id), []

        def decide(rows):
            if _read(rows[key], AlertWork) != work:
                return ControlChanges(result={"work_id": work.work_id})
            wrote.append(updated)
            writes = [_write(key, updated, rows[key])]
            if updated.ended is not None:
                works = _read(rows[open_key], OpenWorks)
                writes.append(_write(open_key, works.model_copy(update={"open": tuple(
                    item if item.work_id != work.work_id else item.model_copy(update={"subjects": ()})
                    for item in works.open)}), rows[open_key]))
            return ControlChanges(writes=tuple(writes), result={"work_id": work.work_id})

        digest = material_digest({"work": updated.model_dump(mode="json")})
        self.alerts.store.transact(ControlRequest(
            request_id=self.alerts.key("work-save", digest), request_digest=digest, read_set=(key, open_key)), decide)
        if not wrote:
            raise _Moved
        return updated

    # --- the binding's notifications, in the write that saves or settles them (``rows``) ---

    def keys(self, binding_id, delivery):
        """What ``seen`` reads: the open list and the work about this matter."""
        work_id = OpenWorks(open=self.open(binding_id)).about(delivery.subject)
        return (self.open_key(binding_id), *((self.key(work_id),) if work_id else ())) if self.on else ()

    def seen(self, rows, binding_id, delivery):
        """The write by which ``delivery`` reaches the open work about its matter, if any: a Fired joins it, a Resolved
        clears the alert there."""
        from .native_alerts import _read, _write
        works = _read(rows.get(self.open_key(binding_id)), OpenWorks)
        work_id = None if works is None else works.about(delivery.subject)
        if work_id is None:
            return []
        key = self.key(work_id)
        if key not in rows:
            raise Problem(503, "ALERT_UNCONFIRMED", "the alert's work opened meanwhile; send it again")
        work, now = _read(rows[key], AlertWork), self.alerts._now()
        updated = (work.fired(delivery.alert_id, delivery.subject, now) if delivery.condition == "Fired" else
                   work.cleared(delivery.alert_id, delivery.subject if delivery.event else None, now))
        return [] if updated == work else [
            _write(key, updated.model_copy(update={"revision": work.revision + 1}), rows[key])]

    def waiting(self, binding_id, agent_id, subject):
        """The RID of the newest alert about ``subject`` that an open work still waits to see resolved."""
        work_id = OpenWorks(open=self.open(binding_id)).about(subject)
        open_ = () if work_id is None else [item for item in self.load(work_id).unresolved if item.subject == subject]
        return None if not open_ else native_alert_request_id(
            self.alerts.tenant_id, self.alerts.team_id, agent_id, binding_id, open_[-1].alert_id, "Fired")

    def opened(self, rows, alerts, waiting, over, last, cards):
        """The work of ``alerts`` (the binding's and those its turn also looked into) as that turn ends (``last``,
        ``cards``), joined by the ``waiting`` ones of the same matters. ``over``: when each RID was resolved, or None.
        Returns the joined RIDs and the writes."""
        from .native_alerts import _read, _write
        first, now = alerts[0], self.alerts._now()
        matters = {subject_of(item.trigger_data) for item in alerts}
        joined = [item for item in waiting if subject_of(item.trigger_data) in matters]
        ends = [over[item.request_id] for item in (*alerts, *joined)]
        work = AlertWork(
            work_id=first.request_id, binding_id=first.binding_id, agent_id=last.agent_id,
            conversation_id=last.conversation_id, alert_id=first.alert_id, fired_at=first.fired_at,
            essentials=alert_facts(first.trigger_data), more=busy_left(first.trigger_data) > 0,
            unresolved=tuple(WorkAlert(alert_id=item.alert_id, subject=subject_of(item.trigger_data))
                             for item, end in zip((*alerts, *joined), ends) if end is None),
            refired_at=now if joined else None, turn=work_turn(first.request_id, last, cards), seen=first.request_id,
            seen_at=now, limit=self.budget, refused=last.failure_code == NATIVE_STATE_FULL)
        if None not in ends and not work.more:
            work = work.model_copy(update={"resolved_at": max(ends)})
        key, open_key = self.key(work.work_id), self.open_key(work.binding_id)
        works = _read(rows[open_key], OpenWorks) or OpenWorks()
        return {item.request_id for item in joined}, [_write(key, work, rows[key]), _write(open_key, OpenWorks(
            open=(*works.open, OpenWork(work_id=work.work_id, subjects=tuple(sorted(matters))))), rows[open_key])]

    # --- the clock ---

    def due(self, binding_id):
        try:
            return [item.work_id for item in self.open(binding_id)]
        except Exception as error:
            _LOG.warning("FA_ALERT_WORK_UNREAD binding=%s code=%s", binding_id[:8], _code(error))
            return []

    def step(self, work_id):
        """The next step of work ``work_id`` (``next_step``), carried out; what it was."""
        try:
            return self._step(self.load(work_id))
        except _Moved:
            return "moved"

    def _step(self, work):
        if work.ended is not None:
            return self._finish(work)
        now, gone = self.alerts._now(), self._gone(work)
        if work.running is not None and not gone:
            work = self._follow(work)
        chain = self._chain(work.turn)
        # A round that runs is followed to its end first, so the cards it raises close with the work.
        if gone or work.running is None and not self.alerts._current(work.binding_id)[1].enabled:
            return self._end(work, chain, "stopped")
        if chain.turn.request_id != work.seen:
            work = self._save(work, seen=chain.turn.request_id, seen_at=now)
        facts = self._facts(work, chain, now)
        if facts.asked in {"agree", "go_on"}:
            # How often the owner overrules a "done" (ADR-0029 section 1); a retried tick repeats the line.
            _LOG.warning("FA_ALERT_WORK_ANSWERED work=%s round=%d status=%s answer=%s cards=%s", work.work_id[:8],
                         work.rounds, facts.status, facts.asked, ",".join(sorted(chain.fates.values())))
        step = next_step(facts)
        if step == "round" and facts.asked != "go_on":
            # The cost is read only when a round is due. A full conversation has no room for one: the owner is asked.
            facts = replace(facts, affordable=not self._full(work) and (
                self._left(work, chain) >= self.budget // ROUND_SHARE))
            step = next_step(facts)
        if step == "ask":
            work = self._ask(work, chain, facts)
        elif step == "round":
            return self._go_on(work, chain, facts)
        elif step != "wait":
            return self._end(work, chain, step)
        if work.asked is not None:
            self._keep_asking(work)
        self._news(work, chain)
        return step

    def _chain(self, turn):
        executor, rids, acted, acted_at = self.alerts._executor(), [turn.request_id], [], None
        while True:
            fates = {pid: executor.fate(pid) for pid in turn.cards} if executor is not None else {}
            ended = {pid: done for pid in fates if (done := executor.done(pid)) is not None}
            ran = {pid for pid in fates if pid in ended or fates[pid] in ACTED | {"running"}}
            # Cards one turn raised are alternatives: once one ran or runs, the others close (ADR-0028 step 2b).
            for pid in fates if ran else ():
                if pid not in ran and fates[pid] == "waiting":
                    self.alerts.hitl().end_detached(pid)
                    fates[pid] = executor.fate(pid)
            acted.extend((pid, fate == "uncertain") for pid, fate in fates.items() if fate in ACTED)
            if not ended or any(fate in {"running", "waiting"} for fate in fates.values()):
                return WorkChain(turn, tuple(rids), fates, tuple(acted), acted_at)
            # Usually one; two allowed within the same minute both ran, and both are followed.
            pid = [*ended][-1]
            turn = WorkTurn(request_id=executor.rid(pid), outcome=ended[pid].outcome or NativeOutcome(status="unreported"),
                            cards=tuple(card for each in ended for card in executor.raised(each)),
                            cancelled=ended[pid].cancelled, failed=ended[pid].status != "completed")
            rids.extend(executor.rid(each) for each in ended)
            acted_at = executor.allowed_at(pid) if fates[pid] in ACTED else None

    def _facts(self, work, chain, now):
        turn, asked = chain.turn, None
        wait = timedelta(minutes=turn.outcome.wait_minutes or 0)
        if turn.failed and not wait:
            wait = timedelta(seconds=min(self.alerts.settings.retry_cap_seconds, 60 * 2 ** min(work.rounds - 1, 10)))
        if work.asked is not None:
            view = self._question(work)
            asked = (None if view.answer is None else {AGREE: "agree", GO_ON: "go_on"}[view.answer.answer]) or (
                "open" if view.attention is not None else "closed")
        return WorkFacts(
            now=now, status=turn.outcome.status, seen_at=work.seen_at,
            wait=timedelta(0) if work.refused and not self._full(work) else wait,
            stopped=turn.cancelled, busy=work.running is not None or chain.busy,
            denied=bool(chain.fates) and all(fate == "denied" for fate in chain.fates.values()),
            ask=work.refused or chain.unsure, acted_at=chain.acted_at, resolved_at=work.resolved_at,
            refired_at=work.refired_at, asked=asked, asked_at=work.asked_at)

    def _gone(self, work):
        """Whether the Agent was retired or left the Team: nothing can be read of it or sent for it any more."""
        from .behavior_team_registry import resolve_agent_scope
        try:
            resolve_agent_scope(self.alerts.store, self.alerts.owner.config, work.agent_id)
        except Problem as error:
            if error.status not in {403, 410}:
                raise
            return True
        return False

    def _question(self, work):
        return self.alerts.hitl().read_question(self.alerts.result_notice.turns(work.agent_id)[1], work.asked)

    # --- cost ---

    def _cost(self, work, chain):
        """Micro-USD of ``chain``'s turns, each with its continuations; each counts at least one round's share."""
        from .behavior_instruction_cost import agent_turn_metered
        control = self.alerts.result_notice.turns(work.agent_id)[0].composition.runtime.work_policy
        return sum(max(self.budget // ROUND_SHARE, sum(agent_turn_metered(control, rid) for rid in (
            root, *(continuation_request_id(work.agent_id, work.conversation_id, root, attempt)
                    for attempt in range(1, MAX_AUTOMATIC_CONTINUATIONS + 1))))) for root in chain.rids)

    def _left(self, work, chain):
        return work.limit - work.spent - self._cost(work, chain)

    # --- the next round ---

    def _go_on(self, work, chain, facts):
        """Closes the owner's card first, then saves the round and its intent; the next tick sends it."""
        if work.asked is not None and facts.asked != "go_on":
            self.alerts.hitl().end_question(work.asked)
            view = self._question(work)
            if view.answer is not None:
                # The owner answered just before it closed; that answer decides.
                return self._step(work)
        from .native_alerts import AlertIntent, _write
        number, (_, binding) = work.rounds + 1, self.alerts._current(work.binding_id)
        spent = work.spent + self._cost(work, chain)
        rid = self._round_id(work, number)
        root = self.alerts._intent(work.work_id)
        data = {key: value for key, value in root.trigger_data.items() if key in {"essentials", "event"}}
        data["work"] = {"round": number, **{name: at.isoformat() for name, at in (
            ("resolved_at", work.resolved_at), ("fired_again_at", work.refired_at)) if at is not None},
            **({"cards": self._cards_said(chain)} if chain.fates or chain.acted else {}),
            **({"owner": GO_ON} if facts.asked == "go_on" else {})}
        intent = AlertIntent(
            request_id=rid, binding_id=work.binding_id, version_id=binding.request_id, alert_id=work.alert_id,
            monitor_condition="Fired", fired_at=work.fired_at, payload_sha256=material_digest({"work": data}),
            trigger_data=data, outcome="dispatch", round=number, conversation_id=work.conversation_id)
        key = self.alerts.key("intent", rid)
        self.alerts.store.transact(
            ControlRequest(request_id=self.alerts.key("work-round", rid), request_digest=rid, read_set=(key,)),
            lambda rows: ControlChanges(writes=() if rows[key] is not None else (_write(key, intent, None),),
                                        result={"request_id": rid}))
        self._save(work, running=rid, rounds=number, refused=False, asked=None, asked_at=None, spent=spent,
                   acted=(*work.acted, *(pid for pid, _ in chain.acted)),
                   limit=spent + self.budget if facts.asked == "go_on" else work.limit)
        return "round"

    def _round_id(self, work, number):
        return native_alert_request_id(self.alerts.tenant_id, self.alerts.team_id, work.agent_id, work.binding_id,
                                       work.alert_id, "Fired", number)

    def _full(self, work):
        """Whether ``refused`` is for a full conversation: the last round did run. One that was never sent did not.
        shortcut: an executor turn that found it full does not say so and costs one more round; keep its failure code
        in ``ExecutorDone`` if that happens."""
        return work.refused and work.turn.request_id == (
            work.work_id if work.rounds == 1 else self._round_id(work, work.rounds))

    def _cards_said(self, chain):
        """What became of the cards since the last platform turn, for the model: at most the ten newest."""
        hitl, acted = self.alerts.hitl(), dict(chain.acted)
        fates = {**{pid: "uncertain" if unsure else "executed" for pid, unsure in acted.items()}, **chain.fates}
        ran = {"executed": "yes", "uncertain": "unknown"}
        return [{"tool": hitl.card_command(pid).action.tool, "result": fate, "ran": ran.get(fate, "no")}
                for pid, fate in [*fates.items()][-10:]]

    def _follow(self, work):
        """Sends or follows the running round; the work with it ended, refused for good, or as it was."""
        from .native_alerts import FINAL
        intent, refused = self.alerts._intent(work.running), []
        try:
            receipt = self.alerts._send(intent, lambda code, _: refused.append(code))
        except Problem:
            if not refused:
                raise
        if refused:
            _LOG.warning("FA_ALERT_WORK_ROUND_REFUSED work=%s rid=%s code=%s", work.work_id[:8], work.running[:8], refused[0])
            return self._save(work, running=None, refused=True)
        results = self.alerts.result_notice
        last = results.last(receipt) if receipt.status in FINAL else None
        if last is None:
            return work
        return self._save(work, running=None, turn=work_turn(work.running, last, results.cards(receipt)),
                          refused=last.failure_code == NATIVE_STATE_FULL,
                          seen=work.running, seen_at=self.alerts._now())

    # --- the owner ---

    def _summary(self, work, rid, wait=0):
        """What the assistant said as turn ``rid`` ended, ``wait`` minutes before its work goes on. The owner hears
        without it once it stays unreadable."""
        try:
            return self.alerts.result_notice.summary(work.agent_id, rid)
        except Problem as error:
            due = work.seen_at + timedelta(minutes=wait)
            if self.alerts._now() < due + timedelta(seconds=self.alerts.settings.retry_cap_seconds):
                raise
            _LOG.warning("FA_ALERT_WORK_SUMMARY_UNREAD work=%s code=%s", work.work_id[:8], _code(error))
            return "這次讀不到助理的說明，請到工作台看這段對話。"

    def _ask(self, work, chain, facts):
        """The conclusion card: why the owner is asked, then what the assistant says."""
        dollars, full = f"US${self.budget // 1_000_000}", self._full(work)
        why = ("批准的動作不確定有沒有做成，要請你確認。" if chain.unsure else
               "下一輪送不出去，常見原因是助理的設定或 skill 改過，請到工作台確認。" if work.refused and not full else
               "助理說查到原因，也提出了處理動作。最後提出的動作沒有執行（批准卡過期，或批准後沒有跑成）。"
               + ("" if full else f"要再處理，請選「{GO_ON}」，會再用最多 {dollars}。")
               if facts.status == "done" and {"expired", "unrun"} & {*chain.fates.values()} else
               "助理說這件事做完了。" if facts.status == "done" else "" if full else
               f"費用用到上限了，這件事還沒做完。選「{GO_ON}」會再用最多 {dollars}。") + (
               "這段對話存的內容滿了，沒辦法在這裡接著查。要繼續，請傳「/foundry_new_preview」開新對話，附上告警名稱和要查什麼。"
               if full else "")
        text = LINES.join(filter(None, (
            self.alerts.result_notice.work_heading(work.essentials)[:300], why + "要結案嗎？",
            f"告警已在{taipei(work.resolved_at)} 解除。" if work.resolved_at is not None else "",
            self._summary(work, chain.turn.request_id, chain.turn.outcome.wait_minutes or 0))))
        asked = self.alerts.hitl().ask_owner(
            NativeHitlTurn(agent_id=work.agent_id, conversation_id=work.conversation_id, request_id=work.work_id),
            material_digest({"work": work.work_id, "round": work.rounds}), text,
            (AGREE,) if full else (AGREE, GO_ON))
        return self._save(work, asked=asked, asked_at=self.alerts._now(), told_resolved=work.resolved_at)

    def _keep_asking(self, work):
        """The card stays on the owner's list, and is owed to Teams until the relay took it."""
        view = self._question(work)
        if view.attention is not None:
            self.alerts.hitl().keep_listed(view.question)
            if self.questions() is not None:
                self.owed.append((self.alerts.result_notice.turns(work.agent_id)[1], work.asked))

    def send_owed(self, note, clock):
        """The clock's last step, bounded as ``NativeRoutineService.send_owed`` is: a relay that hangs delays the next
        tick, never what this one still had to do. A card not reached is owed again next tick."""
        from .native_routines import SEND_BUDGET_SECONDS
        owed, self.owed, deadline = self.owed, [], clock() + SEND_BUDGET_SECONDS
        for owner, qid in owed:
            if clock() >= deadline:
                return
            try:
                self.questions().announce(owner, qid)
            except Exception as error:
                note(("question", qid), _code(error), "FA_ALERT_WORK_QUESTION question=%s code=%s", qid[:8], _code(error))

    def _news(self, work, chain):
        """Tells the owner once that the source resolved the alert, and once per card that it fired again while the
        card waits; the work goes on either way."""
        waiting = [pid for pid, fate in chain.fates.items() if fate == "waiting"]
        card = work.asked or (waiting[0] if waiting else None)
        since = work.asked_at or work.seen_at
        if work.resolved_at is not None and work.resolved_at != work.told_resolved:
            said, told = f"這則告警在{taipei(work.resolved_at)} 解除了。", {"told_resolved": work.resolved_at}
        elif card and card != work.told_refired and work.refired_at is not None and work.refired_at > since:
            said, told = f"這則告警在{taipei(work.refired_at)} 又觸發了。", {"told_refired": card}
        else:
            return
        after = ("要不要結案，還在等你決定。" if work.asked is not None else
                 "修復建議還在等你決定：" + self._actions([(pid, False) for pid in waiting]) if waiting else
                 "我會接著處理，直到知道根因。")
        if self.alerts.result_notice.work_message(work, material_digest({key: str(value) for key, value in told.items()}),
                                                  said + after):
            self._save(work, **told)

    def _actions(self, cards):
        hitl = self.alerts.hitl()
        return card_action([(hitl.card_command(pid).action, unsure) for pid, unsure in cards])

    # --- the end ---

    def _end(self, work, chain, step):
        hitl = self.alerts.hitl()
        if work.asked is not None:
            hitl.end_question(work.asked)
        for pid, fate in chain.fates.items():
            if fate == "waiting":
                hitl.end_detached(pid)
        _LOG.warning("FA_ALERT_WORK binding=%s work=%s ended=%s rounds=%d", work.binding_id[:8], work.work_id[:8], step,
                     work.rounds)
        return self._finish(self._save(work, ended=step))

    def _finish(self, work):
        """The closing message, unless the Agent is gone, then the work leaves the binding's list."""
        if self._gone(work):
            self._drop(work)
            return work.ended
        chain, executor = self._chain(work.turn), self.alerts._executor()
        # One still running when the binding is disabled may change something yet: named, as not known.
        # The newest first, so what a long message leaves to the workbench is the oldest.
        acted = [(pid, executor.fate(pid) != "executed") for pid in reversed(dict.fromkeys((
            *work.acted, *(pid for pid, _ in chain.acted), *(pid for pid, fate in chain.fates.items() if fate == "running"))))]
        unsure = chain.busy or any(unsure for _, unsure in acted)
        said = {
            "resolved": "狀態：已解決", "agreed": "狀態：你同意結案" + (
                "" if chain.turn.outcome.status == "done" else "，還沒查完就停下"),
            "denied": "狀態：你拒絕了建議的動作，到此結案",
            "stopped": "狀態：已停止（" + ("你取消了這一輪" if chain.turn.cancelled else "告警綁定已停用") + "）"}[work.ended]
        acts, last = self._actions(acted), chain.turn.request_id
        turns = {executor.rid(pid): f"「{action_name(self.alerts.hitl().card_command(pid).action)}」的結果：" + LINES
                 for pid, _ in acted if executor.done(pid) is not None}
        if acts and not chain.busy or work.ended == "resolved":
            turns = {last: "", **turns}
        results = LINES.join(whose + (self._summary(work, rid) or "助理沒有說結果，請到工作台看這段對話。")
                             for rid, whose in turns.items()).rstrip()
        told = _cut(results, RESULTS_BYTES)
        text = LINES.join(filter(None, (
            said, f"解除：{taipei(work.resolved_at)}" if work.resolved_at is not None else "解除：還沒收到告警解除的通知",
            # FA records that the call went out, never whether the change worked: the assistant's words say that.
            "處置：" + ("批准後送出" + ("（新的在前）" if len(acted) > 1 else " ") + acts if acts else "無（沒有執行需要你批准的動作）"),
            "有批准的動作不確定有沒有做成，請到工作台確認。" if unsure else "",
            told, ALERT_OPENING if told != results else "",
            "" if work.ended == "resolved" or self._full(work) else "要我繼續處理，直接在這裡告訴我。")))
        if self.alerts.result_notice.work_message(work, "end", text, about=work.work_id):
            self._drop(work)
        return work.ended

    def _drop(self, work):
        from .native_alerts import _read, _write
        key = self.open_key(work.binding_id)

        def decide(rows):
            works = _read(rows[key], OpenWorks)
            return ControlChanges(writes=(_write(key, OpenWorks(open=tuple(
                item for item in works.open if item.work_id != work.work_id)), rows[key]),), result={"work_id": work.work_id})

        self.alerts.store.transact(ControlRequest(request_id=self.alerts.key("work-drop", work.work_id),
                                                  request_digest=work.work_id, read_set=(key,)), decide)


def _code(error):
    return error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
