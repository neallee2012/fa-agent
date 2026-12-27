"""ADR-0020 sections 3 and 5: one ``ResultNotice`` row per background turn whose card was allowed after Teams saw it,
so its result reaches the owner's personal chat once. API-only.

The row lives in the Agent's Team partition next to ``CardNotice`` and ``TeamsPending``, keyed by the turn's RID. It is
created once and changed only by ETag compare-and-swap. ``/teams-relay/v1/decisions`` writes ``inline`` (that Teams
message's final reply carries the result) and ``/acks`` marks it ``sent`` with ``via = reply``. ``claim`` and
``settle`` are the result event's side of the same row (``native_result_event``), which sends it on its own.

The result text never goes into a log line or into the row: the row keeps only the ``shape`` the text was sent in.
"""

import hashlib
import unicodedata
from datetime import datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from .behavior_native_turn_wire import NATIVE_STATE_FULL
from .behavior_operations import _parse
from .behavior_wire import Identifier, WireModel
from .errors import Problem
from .native_alert_watch import LINES, TAIPEI, busy_left, busy_with, close_out_text, visible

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
HEADING = "你批准的工作「{message}」的結果："
# ADR-0028 step 2: the reply of the turn that carried out an allowed detached card; it may not have run the step.
EXECUTOR_HEADING = "你允許的那一步，助理的回報："
# An ADR-0018 alert turn's result (``FA_ALERT_RESULT_NOTICE``): short, so at most OPENING_BYTES of the reply.
ALERT_HEADING = "告警「{rule}」（{details}）處理結果："
ALERT_UNNAMED = "未命名規則"
ALERT_CONDITION = {"Fired": "觸發", "Resolved": "已解除"}
ALERT_OPENING = "（以上是開頭，完整內容在工作台）"
ALERT_TOO_LONG = "（結果太長，完整內容在工作台）"
ALERT_RESULT_NOTICE_ENV = "FA_ALERT_RESULT_NOTICE"
# The Agent has no memory of an alert turn that did not finish, so the owner says what to check.
ALERT_FAILED = "助理沒查完就停了，這則告警還沒有結論。{reason}請到工作台看查到哪裡；要它再查，請在這裡寫出要查什麼。"
ALERT_BUSY = "助理當時正忙，沒有處理這則告警，也不會自動補查。要它查，請在這裡寫出要查什麼。"
ALERT_WORKBENCH = "工作台："
# Every ended scheduled turn's result (``FA_NATIVE_HITL_RESULT_NOTICE``).
ROUTINE_HEADING = "排程「{message}」（{at}）的結果："
# Its last paragraph, for which ``routine_text`` keeps room: cutting a long result never drops it.
ROUTINE_STOP = "\n\n不需要這份排程時，請傳「停用排程」。"
# The clock sends each occurrence once, so nothing makes up for one that did not finish. (A handed-off run reported after
# ``HANDOFF_LIMIT`` may still resume; rare enough to leave out.)
ROUTINE_UNDONE = {"failed": "助理中途停了，這次沒有做完，也不會自動補做。{reason}要補做，請在這裡寫出要做什麼；做到哪裡，請到工作台看。",
                  "busy": "助理當時正忙，這次沒有執行，也不會自動補做。要補做，請在這裡寫出要做什麼。"}

# Before the reply of a turn that ended without saying its work is done (ADR-0029), and after a scheduled one.
UNDONE = "這次沒有做完。"
UNREPORTED = "助理沒有確認這次是不是都做完了。"
ROUTINE_AGAIN = "\n\n下次會在 {at} 執行。"
# It runs with the tools and skills of the conversation it was arranged in (README#native-routine-same-conversation).
ROUTINE_OLDER = ("\n\n這份排程用的是安排它那段對話的工具和 skill；助理後來加的，這次沒有用到。"
                 "如果沒做完和這個有關，請開新對話重新安排，並停用這一份，免得兩份都跑。")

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


def _cut(result, limit=OPENING_BYTES):
    """The whole ``result`` when it fits ``limit``, else its longest opening within it that ends at a blank line, else a
    line break, else a 「。」; never inside a line or a sentence, so "" when there is none."""
    if _size(result) <= limit:
        return result.rstrip()
    room = result.encode("utf-16-le")[:limit].decode("utf-16-le", errors="ignore")
    for mark, keep in (("\n\n", 0), ("\n", 0), ("。", 1)):
        head = room[:room.rfind(mark) + keep] if mark in room else ""
        if head.strip():
            head = head.rstrip()
            return head + "\n```" if _fenced(head) else head
    return ""


def _fence(line):
    """True when ``line`` opens or closes a code block: it starts with ``` and does not also close it on the line."""
    return line.lstrip().startswith("```") and line.count("```") % 2 == 1


def _fenced(text):
    """True when ``text`` ends inside a code block it opened."""
    return sum(map(_fence, text.split("\n"))) % 2 == 1


def result_text(message, result, workbench_url, *, heading=None, limit=MESSAGE_BYTES):
    """``(text, shape)``: the turn's result paragraph as Teams shows it, whether as the allow message's final reply or
    sent on its own (ADR-0020 section 3 「長度」). The whole result when the message fits ``limit``, else its opening and
    the workbench. ``heading`` replaces the one naming ``message``."""
    heading = heading or HEADING.format(message=opening(message))
    full = heading + "\n" + result
    if _size(full) <= limit:
        return full, "full"
    head = _cut(result)
    if not head:
        return heading + "\n" + _pointer("結果太長，", workbench_url), "summary"
    return heading + "\n" + head + "\n\n" + _pointer("以上是開頭；", workbench_url), "summary"


def teams_lines(text):
    """``text`` with every line break outside code blocks and tables a paragraph break: Teams joins lines one
    newline apart, and a blank line between table rows ends the table."""
    out, fenced = [], False
    for line in text.split("\n"):
        table = out and out[-1].lstrip().startswith("|") and line.lstrip().startswith("|")
        if not fenced and not table and out and out[-1].strip() and line.strip():
            out.append("")
        if _fence(line):
            fenced = not fenced
        out.append(line)
    return "\n".join(out)


def _because(reply):
    return "" if reply.reason is None else f"原因：{reply.reason}。"


def undone_first(outcome, reply):
    """``reply`` as the owner reads it when its turn said how it left its work: what is not done, and why, comes first.
    ``outcome`` is None for a person's turn and for an older Hosted."""
    if reply.state != "done" or outcome is None or outcome.status == "done":
        return reply
    text = (UNREPORTED if outcome.status == "unreported" else UNDONE) + "\n\n" + reply.text
    if outcome.status == "not_done" and outcome.summary not in _cut(text):  # a long reply is cut there
        text = UNDONE + outcome.summary + "\n\n" + reply.text
    return reply.model_copy(update={"text": text})


def alert_text(essentials, monitor_condition, reply, workbench_url, failure_code=None, after=""):
    """``(text, shape)``: an alert turn's result as its own Teams message. ``essentials``: ``alert_facts``;
    ``reply`` is the ended turn as Teams shows it (``ended_reply``), sent as it is. ``after``: when FA looks again by
    itself, the last line; it is all there is to say of a turn that did not finish."""
    rule, details = _named(essentials, monitor_condition)
    heading = ALERT_HEADING.format(rule=rule, details=details)
    if failure_code == NATIVE_STATE_FULL:  # "write here" would go to that same full conversation
        body, shape = reply.text, "full"
    elif reply.state != "done" and after:
        body, shape, after = "助理這一輪沒查完。" + _because(reply) + after, "full", ""
    elif reply.state != "done":
        body, shape = {"failed": ALERT_FAILED, "busy": ALERT_BUSY}[reply.state].format(reason=_because(reply)), "full"
    elif _size(reply.text) <= OPENING_BYTES:
        body, shape = reply.text, "full"
    else:
        head = _cut(reply.text)
        body, shape = head + "\n\n" + ALERT_OPENING if head else ALERT_TOO_LONG, "summary"
    text = heading + LINES + teams_lines(body) + (LINES + after if after else "")
    return (text + "\n\n" + ALERT_WORKBENCH + workbench_url if workbench_url else text), shape


def routine_text(occurrence, message, reply, workbench_url, failure_code=None, again=None, older=False):
    """``(text, shape)``: a scheduled turn's result as its own Teams message. ``message`` is the routine's instruction,
    ``occurrence`` its scheduled run, ``reply`` the ended turn as Teams shows it (``ended_reply``). Only for a run
    that is not done: ``again``, when it runs next, and ``older``, whether the assistant has newer tools or skills."""
    def local(at):
        return at.astimezone(ZoneInfo(occurrence.time_zone)).strftime("%m-%d %H:%M")

    at, stop = local(occurrence.scheduled_for), ROUTINE_STOP
    if older:
        stop = ROUTINE_OLDER + stop
    if again is not None:
        stop = ROUTINE_AGAIN.format(at=local(again)) + stop
    if reply.state == "done":
        body = teams_lines(reply.text)
    else:
        undone = reply.text if failure_code == NATIVE_STATE_FULL else ROUTINE_UNDONE[reply.state].format(
            reason=_because(reply))
        body = undone + ("\n\n" + ALERT_WORKBENCH + workbench_url if workbench_url else "")
    text, shape = result_text(message, body, workbench_url, limit=MESSAGE_BYTES - _size(stop),
                              heading=ROUTINE_HEADING.format(message=opening(message), at=at) + "\n")
    return text + stop, shape


FACTS_HEADING = "告警「{rule}」（{details}）"
FACTS_WORKING = "助理正在查原因，查完會把回覆傳給你。"
# Dev 2026-12-12: the alert turn queues behind another turn of the VM that waits for the owner (one turn at a time).
FACTS_QUEUED = ("助理在{asked} {what}，還在等你{act}；這則告警排在後面，{act}完才會開始查原因。"
                "沒{act}的話，{it}會在{expires} 過期。")
# What an open attention item waits for, by its type: what the assistant did, what the owner does, what expires.
WAITS_ON = {"question_required": ("問了你下面的問題", "回答", "問題"),
            "approval_required": ("有一步要你批准", "處理", "這一步"),
            "connect_required": ("要你完成連線", "處理", "連線要求")}
# A question this chat has shown is answered by typing here too; approvals and connections are workbench-only here.
FACTS_UNBLOCK = {"question_required": "請到工作台回答；如果這段聊天之前就問過你這個問題，直接在這裡回答也可以。"}
FACTS_UNBLOCK_CARD = "請到工作台處理。"
# How much of a question a message quotes when it is not the reply that answers it.
QUESTION_PREVIEW_CHARS = 200
# The relay's own numbers (``numbered``): Teams shows at most six buttons, and one of about this width whole.
MAX_BUTTONS, BUTTON_WIDTH = 6, 32
# Its first line under this one already says 「狀態：<how>」 (``close_out_text``).
CLOSE_OUT_HEADING = "告警「{rule}」{details}"
REFUSED = ("告警「{rule}」{details}沒有交給助理，這則不會自動補查。常見原因是助理的設定或 skill 改過，請到工作台確認；"
           "沒修好的話，之後的告警也可能送不進去。")
# Resource names the facts message lists; the trigger data keeps at most five IDs.
FACTS_RESOURCE_CHARS = 80


def _named(essentials, condition=None):
    """``(rule, details)`` of an alert's saved essentials, as its result heading names them, escaped."""
    rule = visible(" ".join(str(essentials.get("alertRule", "")).split())) or ALERT_UNNAMED
    severity = visible(" ".join(str(essentials.get("severity", "")).split())[:32])
    return rule, "，".join(filter(None, (severity, ALERT_CONDITION.get(condition, ""))))


def facts_text(essentials, ahead=None, waiting=None):
    """ADR-0023 「告警事實訊息」: what fired, the rule's own description of it, on which resources and when
    (Asia/Taipei), before the turn's result. ``waiting``: the turn's ``unopened_since_last_turn``. ``ahead``: the open
    attention item the alert turn waits behind; named, with how to clear it, instead of 「正在查原因」."""
    rule, details = _named(essentials, "Fired")
    lines = [FACTS_HEADING.format(rule=rule, details=details)]
    described = visible(" ".join(str(essentials.get("description", "")).split()))
    if described:
        lines.append("說明：" + preview(described))
    targets = essentials.get("alertTargetIDs")
    names = [visible(str(item).rstrip("/").rsplit("/", 1)[-1])[:FACTS_RESOURCE_CHARS]
             for item in (targets if isinstance(targets, list) else [])]
    count = essentials.get("alertTargetCount")
    if names:
        more = count - len(names) if isinstance(count, int) and count > len(names) else 0
        lines.append("資源：" + "、".join(names) + (f"（另有 {more} 個）" if more else ""))
    fired = essentials.get("firedDateTime")
    try:
        lines.append("觸發時間：" + datetime.fromisoformat(fired).astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")
                     + "（台北時間）")
    except (TypeError, ValueError):
        pass
    data = {} if waiting is None else {"unopened_since_last_turn": waiting}
    others = busy_with(data)
    if total := len(others) + busy_left(data):
        lines.append(f"一起查的還有 {total} 則" + ("：" if others else "")
                     + "、".join(dict.fromkeys(_named(item)[0] for item in others)))
    return LINES.join([*lines, *(_queued(ahead) if ahead is not None else (FACTS_WORKING,))])


def _taipei(moment):
    return "台北時間 " + moment.astimezone(TAIPEI).strftime("%m-%d %H:%M")


def preview(text, cut=QUESTION_PREVIEW_CHARS):
    return text if len(text) <= cut else text[:cut - 1] + "…"


def numbered(choices):
    """The relay's rule: a question shows its ``choices`` with numbers only when their buttons may not show them all,
    whole. A full-width character counts as two."""
    return len(choices) > MAX_BUTTONS or any(
        sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in visible(choice)) > BUTTON_WIDTH
        for choice in choices)


def choice_lines(choices):
    """A question's ``choices``, one a line, with numbers only where its card has them too (``numbered``): a number the
    owner sees is one they may type."""
    numbers = numbered(choices)
    return "\n".join(f"{n}. {choice}" if numbers else f"- {choice}" for n, choice in enumerate(choices, 1))


def _queued(item):
    """What the open attention ``item`` waits for (``WAITS_ON``), since when and until when, and how to clear it."""
    what, act, it = WAITS_ON[item.type]
    said = [FACTS_QUEUED.format(asked=_taipei(item.created_at), what=what, act=act, it=it,
                                expires=_taipei(item.expires_at))]
    if item.type == "question_required":
        said.append("\n".join(filter(None, ("問題：" + preview(item.text), choice_lines(item.choices)))))
    return [*said, FACTS_UNBLOCK.get(item.type, FACTS_UNBLOCK_CARD)]


def refused_message(essentials, workbench_url):
    """ADR-0028: an alert that never reached the assistant, as its own Teams message."""
    rule, details = _named(essentials, "Fired")
    text = REFUSED.format(rule=rule, details=f"（{details}）" if details else "")
    return text + "\n\n" + ALERT_WORKBENCH + workbench_url if workbench_url else text


def work_heading(essentials):
    rule, details = _named(essentials)
    return CLOSE_OUT_HEADING.format(rule=rule, details=f"（{details}）" if details else "")


def close_out_message(watch, workbench_url, stepped=False):
    """A close-out nothing else carries (``AlertWatch.standalone``), as its own Teams message. ``stepped``: the relay
    adds the steps and the workbench below it."""
    text = work_heading(watch.essentials) + LINES + close_out_text(watch, stepped)
    return text + "\n\n" + ALERT_WORKBENCH + workbench_url if workbench_url and not stepped else text


class ResultNotices:
    """The Team partition's ``ResultNotice`` rows. Every change is ``update(row) -> row`` under ETag CAS."""

    def __init__(self, records, partition):
        self.records, self.partition = records, partition

    def load(self, request_id):
        return self.read(result_key(request_id))

    def read(self, key):
        """``(row, etag)`` under ``key`` (``hr-``), or Nones."""
        try:
            record = self.records.get(self.partition, key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None
        notice = _parse(record.payload, ResultNotice)
        if result_key(notice.request_id) != key:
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
