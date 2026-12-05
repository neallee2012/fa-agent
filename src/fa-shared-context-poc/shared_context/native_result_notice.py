"""ADR-0020 sections 3 and 5: one ``ResultNotice`` row per background turn whose card was allowed after Teams saw it,
so its result reaches the owner's personal chat once. API-only.

The row lives in the Agent's Team partition next to ``CardNotice`` and ``TeamsPending``, keyed by the turn's RID. It is
created once and changed only by ETag compare-and-swap. ``/teams-relay/v1/decisions`` writes ``inline`` (that Teams
message's final reply carries the result) and ``/acks`` marks it ``sent`` with ``via = reply``. ``claim`` and
``settle`` are the result event's side of the same row (``native_result_event``), which sends it on its own.

The result text never goes into a log line or into the row: the row keeps only the ``shape`` the text was sent in.
"""

import hashlib
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .behavior_operations import _parse
from .behavior_wire import Identifier, WireModel
from .errors import Problem

# The Activity relay polls one Teams message for at most 280 s from when it received it (src/fa-teams-relay WAIT_SECONDS),
# which is before the API first sees it, so past ``until`` that message no longer polls.
INLINE = timedelta(seconds=280)
# After ``until``: room for the relay's final reply and its one 5 s acknowledgement before the event takes over.
GRACE = timedelta(seconds=30)
LEASE = timedelta(seconds=120)
MAX_ATTEMPTS = 3
CAS_ATTEMPTS = 4
_LOST = frozenset({"ETAG_CONFLICT", "ALREADY_EXISTS"})

# The relay's conservative bound for one Teams message, counted as UTF-16 bytes like Teams does.
MESSAGE_BYTES = 24_000
# A result too long for one message sends its opening: at most this much, readable on a phone (ADR-0020 section 3).
OPENING_BYTES = 4_000
HEADING = "先前批准的背景工作已完成（「{message}」）："
# An ADR-0018 alert turn's result (``FA_ALERT_RESULT_NOTICE``): short, so at most OPENING_BYTES of the reply.
ALERT_HEADING = "告警「{rule}」（{details}）處理結果："
ALERT_UNNAMED = "未命名規則"
ALERT_CONDITION = {"Fired": "觸發", "Resolved": "已解除"}
ALERT_OPENING = "（以上是開頭，完整內容在工作台）"
ALERT_TOO_LONG = "（結果太長，完整內容在工作台）"
ALERT_FAILED = "這次處理沒有完成，請到工作台查看。"
ALERT_BUSY = "助理當時正忙，這次告警沒有處理。"
ALERT_WORKBENCH = "工作台："

Shape = Literal["full", "summary"]
# The fields each state keeps; every other optional field is absent. ``shape`` is set once the text is composed and is
# required only once sent.
FIELDS = {
    "inline": frozenset({"until", "by"}),
    "sending": frozenset({"lease_at"}),
    "sent": frozenset({"via", "sent_at", "shape"}),
    "gave_up": frozenset({"reason"}),
}


class ResultNotice(WireModel):
    """One row per background turn (ADR-0020 section 5)."""

    kind: Literal["fa_result_notice"] = "fa_result_notice"
    request_id: Identifier
    agent_id: Identifier
    relay_oid: Annotated[str, Field(max_length=64)]
    state: Literal["inline", "sending", "sent", "gave_up"]
    attempts: Annotated[int, Field(ge=0, le=MAX_ATTEMPTS)] = 0
    until: datetime | None = None
    by: Identifier | None = None
    lease_at: datetime | None = None
    via: Literal["reply", "proactive"] | None = None
    shape: Shape | None = None
    sent_at: datetime | None = None
    reason: Literal["no_reference", "blocked", "failed"] | None = None

    @model_validator(mode="after")
    def one_state(self):
        kept = FIELDS[self.state]
        if (any((getattr(self, name) is not None) != (name in kept) for name in ("until", "by", "lease_at", "via",
                                                                                "sent_at", "reason"))
                or self.state == "sent" and self.shape is None
                or (self.state == "sending" or self.via == "proactive") and self.attempts == 0):
            raise ValueError("a result notice keeps only the fields of its state")
        return self


def result_key(request_id):
    """``hr-`` + 40 hex: one per turn, no time in it, a prefix of its own beside ``CardNotice``'s ``hn-``."""
    return "hr-" + hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:40]


def result_root(receipt):
    """The RID a turn's row is keyed by: a continuation's root turn, so a handed-off turn has one result row (N18)."""
    return receipt.request_id if receipt.continuation is None else receipt.continuation.root_request_id


def opening(content):
    """A Teams message named by its first 30 characters, as the relay's earlier replies are."""
    message = " ".join(content.split())
    return message if len(message) <= 30 else message[:30] + "…"


def _size(text):
    return len(text.encode("utf-16-le"))


def _pointer(lead, workbench_url):
    return "（" + lead + "完整內容在工作台" + ("：" + workbench_url if workbench_url else "") + "）"


def _cut(result):
    """The longest opening within ``OPENING_BYTES`` that ends at a blank line, else a line break, else a 「。」; never
    inside a line or a sentence, so "" when there is none."""
    room = result.encode("utf-16-le")[:OPENING_BYTES].decode("utf-16-le", errors="ignore")
    for mark, keep in (("\n\n", 0), ("\n", 0), ("。", 1)):
        head = room[:room.rfind(mark) + keep] if mark in room else ""
        if head.strip():
            return head.rstrip()
    return ""


def result_text(message, result, workbench_url):
    """``(text, shape)``: the turn's result paragraph as Teams shows it, whether as the allow message's final reply or
    sent on its own (ADR-0020 section 3 「長度」). The whole result when the message fits ``MESSAGE_BYTES``, else its
    opening and the workbench."""
    heading = HEADING.format(message=opening(message))
    full = heading + "\n" + result
    if _size(full) <= MESSAGE_BYTES:
        return full, "full"
    head = _cut(result)
    if not head:
        return heading + "\n" + _pointer("結果太長，", workbench_url), "summary"
    return heading + "\n" + head + "\n\n" + _pointer("以上是開頭；", workbench_url), "summary"


def alert_text(essentials, monitor_condition, reply, workbench_url):
    """``(text, shape)``: an alert turn's result as its own Teams message. ``essentials`` is the alert's saved
    ``trigger_data["essentials"]``; ``reply`` is the ended turn as Teams shows it (``ended_reply``)."""
    severity = " ".join(essentials.get("severity", "").split())
    heading = ALERT_HEADING.format(rule=" ".join(essentials.get("alertRule", "").split()) or ALERT_UNNAMED,
                                   details="，".join(filter(None, (severity, ALERT_CONDITION[monitor_condition]))))
    if reply.state != "done":
        body, shape = {"failed": ALERT_FAILED, "busy": ALERT_BUSY}[reply.state], "full"
    elif _size(reply.text) <= OPENING_BYTES:
        body, shape = reply.text, "full"
    else:
        head = _cut(reply.text)
        body, shape = (head + "\n\n" + ALERT_OPENING if head else ALERT_TOO_LONG), "summary"
    text = heading + "\n" + body
    return (text + "\n\n" + ALERT_WORKBENCH + workbench_url if workbench_url else text), shape


class ResultNotices:
    """The Team partition's ``ResultNotice`` rows. Every change is ``update(row) -> row`` under ETag CAS."""

    def __init__(self, records, partition):
        self.records, self.partition = records, partition

    def load(self, request_id):
        try:
            record = self.records.get(self.partition, result_key(request_id))
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None
        notice = _parse(record.payload, ResultNotice)
        if notice.request_id != request_id:
            raise Problem(502, "RESULT_NOTICE_INVALID", "the stored result notice does not match its key")
        return notice, record.etag

    def _change(self, request_id, update):
        """``(row before, row after)`` of the ``update`` that won; nothing is written when it returns the same row."""
        for _ in range(CAS_ATTEMPTS):
            notice, etag = self.load(request_id)
            changed = update(notice)
            if changed == notice:
                return notice, notice
            payload = changed.model_dump(mode="json")
            try:
                if etag is None:
                    self.records.create(self.partition, result_key(request_id), payload)
                else:
                    self.records.replace(self.partition, result_key(request_id), payload, etag)
            except Problem as error:
                if error.body["error"]["code"] not in _LOST:
                    raise
                continue
            return notice, changed
        raise Problem(503, "RESULT_NOTICE_BUSY", "the result notice kept changing; send the same request again")

    def hold(self, request_id, agent_id, relay_oid, by, now):
        """A Teams allow (``by``, its ``tr-`` key) waits for the turn's result: create ``inline`` until ``now`` + 280 s;
        an ``inline`` row held by another message moves to this one. Any other state is left as it is."""

        def update(notice):
            if notice is None:
                return ResultNotice(request_id=request_id, agent_id=agent_id, relay_oid=relay_oid, state="inline",
                                    until=now + INLINE, by=by)
            if notice.state == "inline" and (notice.by != by or notice.relay_oid != relay_oid):
                # The relay that now carries the result is the one whose ack marks it sent.
                return notice.model_copy(update={"until": now + INLINE, "by": by, "relay_oid": relay_oid})
            return notice

        return self._change(request_id, update)[1]

    def release(self, request_id, by, now):
        """``by`` ended without the result: the event may take the row over at once instead of after ``until``."""

        def update(notice):
            if notice is not None and notice.state == "inline" and notice.by == by and notice.until + GRACE > now:
                return notice.model_copy(update={"until": now - GRACE})
            return notice

        return self._change(request_id, update)[1]

    def reply(self, request_id, shape, relay_oid, now):
        """Before a Teams reply carries the result: True when it may, recording the ``shape`` on the ``inline`` row.
        Only the relay that holds the row, and only until ``until``: past it (released, or a slow last poll) the
        result event may already be taking the row, so the reply must not carry the result too."""

        def carries(notice):
            return (notice is not None and notice.state == "inline" and notice.relay_oid == relay_oid
                    and now <= notice.until)

        def update(notice):
            if carries(notice) and notice.shape != shape:
                return notice.model_copy(update={"shape": shape})
            return notice

        notice = self._change(request_id, update)[1]
        return carries(notice), notice

    def acknowledge(self, request_id, relay_oid, now):
        """The relay sent a reply carrying the result: ``inline`` -> ``sent`` (``via = reply``). True when this call
        marked it; another relay's row, or one in any other state, is left alone."""

        def update(notice):
            if (notice is None or notice.state != "inline" or notice.shape is None
                    or notice.relay_oid != relay_oid):
                return notice
            return ResultNotice(request_id=request_id, agent_id=notice.agent_id, relay_oid=relay_oid, state="sent",
                                attempts=notice.attempts, via="reply", shape=notice.shape, sent_at=now)

        before, after = self._change(request_id, update)
        return after != before

    def claim(self, request_id, now, first=None):
        """The result event (ADR-0020 section 3 steps 1-5): ``(row, attempt)``, ``attempt`` > 0 when this call claimed a
        send. No row: ``first`` (``(agent_id, relay_oid)``, the event found a reason to send) creates it ``sending``,
        else nothing is written and the row is None. ``inline`` before ``until`` + 30 s stays the Teams reply's; after
        it, or a ``sending`` claim older than its lease, is claimed again up to three times."""

        def update(notice):
            if notice is None:
                return None if first is None else ResultNotice(
                    request_id=request_id, agent_id=first[0], relay_oid=first[1], state="sending", attempts=1,
                    lease_at=now)
            if notice.state in {"sent", "gave_up"}:
                return notice
            if notice.state == "inline":
                if now < notice.until + GRACE:
                    return notice
                attempts = 0
            elif now - notice.lease_at < LEASE:
                return notice
            else:
                attempts = notice.attempts
            base = {"request_id": request_id, "agent_id": notice.agent_id, "relay_oid": notice.relay_oid,
                    "shape": notice.shape}
            if attempts >= MAX_ATTEMPTS:
                return ResultNotice(**base, state="gave_up", attempts=attempts, reason="failed")
            return ResultNotice(**base, state="sending", attempts=attempts + 1, lease_at=now)

        before, after = self._change(request_id, update)
        return after, after.attempts if after != before and after.state == "sending" else 0

    def current(self, request_id, attempt, now, budget):
        """The ``sending`` row while claim ``attempt`` still owns it with at least ``budget`` of its lease left, else
        None: a send that could outlive its lease would overlap the next claim's."""
        notice, _ = self.load(request_id)
        if (notice is None or notice.state != "sending" or notice.attempts != attempt
                or now - notice.lease_at > LEASE - budget):
            return None
        return notice

    def settle(self, request_id, attempt, now, *, shape=None, reason=None):
        """Claim ``attempt``'s outcome: ``sent`` (``via = proactive``) with ``shape``, or ``gave_up`` with ``reason``.
        True when this call wrote it; a later claim that took the row over after this one's lease owns it."""

        def update(notice):
            if notice is None or notice.state != "sending" or notice.attempts != attempt:
                return notice
            base = {"request_id": request_id, "agent_id": notice.agent_id, "relay_oid": notice.relay_oid,
                    "attempts": attempt}
            if reason is not None:
                return ResultNotice(**base, state="gave_up", shape=notice.shape, reason=reason)
            return ResultNotice(**base, state="sent", via="proactive", shape=shape, sent_at=now)

        before, after = self._change(request_id, update)
        return after != before
