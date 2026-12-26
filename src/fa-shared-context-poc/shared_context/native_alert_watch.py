"""ADR-0023: an alert's incident to its close-out: waiting on the alert turn's approval cards, watching after a fix
until the alert's source resolves it, and one close-out message per watch.

ADR-0028: only an alert turn that raised detached approval cards opens a watch (``proposed``, ``card_step``); the reply
is never read (step 3), it goes to Teams as it is. A card that ran starts watching (``FA_ALERT_VERIFY_WINDOW_MINUTES``,
default 0 = off; needs ``FA_ALERT_RESULT_NOTICE=1``). While watching, only the source's own events decide (``closing``,
ADR-0023 resolved-only): a new Fired of the same rule reopens it, Resolved of the alert resolves it, and no Resolved by
the end of the window hands it to the owner.

The watch only reads and tells the owner. It never runs a write: another fix is a new card.
"""

import os
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import Field

from .behavior_wire import Digest, Identifier, WireModel
from .toolbox_card_targets import arm_resource_hint

WINDOW_ENV = "FA_ALERT_VERIFY_WINDOW_MINUTES"

TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")  # no daylight saving time
# Between the lines of a message FA words itself. The relay sends it without a textFormat, so Teams renders it as
# Markdown, where one line break only joins the lines (t56: a close-out arrived as one line); a blank line keeps them.
LINES = "\n\n"
CLOSED = {"resolved": "已解決", "escalated": "需要你處理", "reopened": "告警又觸發",
          "expired": "逾時未處理（沒有改任何東西）", "rejected": "已拒絕（沒有改任何東西）",
          "not_run": "批准後沒有執行（沒有改任何東西）"}
# Closed without any write by FA: the close-out says so instead of naming an action.
UNCHANGED = frozenset({"expired", "rejected", "not_run"})
NO_MORE = "我不會再自動改任何東西；要我繼續處理，直接在這裡告訴我，要改東西時會再請你批准"
OPEN = frozenset({"proposed", "verifying"})
# Card fates whose call ran or may have: their incident is never replaced and they make its 處置.
ACTED = frozenset({"executed", "uncertain"})


class AlertVerifySettings(WireModel):
    window_minutes: Annotated[int, Field(ge=1, le=24 * 60)]


def alert_verify_settings(environ=None):
    """None when off. ``FA_ALERT_VERIFY_WINDOW_MINUTES``: how long a watch waits for the source to resolve the alert
    after the fix."""
    environ = os.environ if environ is None else environ
    window = environ.get(WINDOW_ENV, "0").strip() or "0"
    if not window.isdigit():
        raise ValueError(WINDOW_ENV + " is whole minutes")
    return None if int(window) == 0 else AlertVerifySettings(window_minutes=int(window))


class AlertWatch(WireModel):
    """One per binding (the latest), named by the alert turn that raised the cards (``fix_rid``).

    ``proposed``: waiting on ``cards`` (a row saved before ADR-0028 step 2 has none and waits until ``deadline``);
    ``verifying``: since ``started_at`` (when the clock saw the fix) waiting until ``deadline`` for the source to resolve the alert.
    Every other state is closed, and its close-out goes out on its own once (``notified``). ``action``: what the cards
    that ran did, in words (``card_action``)."""
    kind: Literal["native_alert_watch"] = "native_alert_watch"
    binding_id: Identifier
    fix_rid: Identifier
    alert_id: str
    alert_rule: str
    essentials: dict
    context: str = ""
    started_at: datetime
    resolved_at: datetime | None = None
    refired_at: datetime | None = None
    # ``reported`` is only read: a watch saved before ADR-0028 step 3 that closed as report-only, its close-out sent
    # with the alert turn's result (``closed_by``), so it is never sent again.
    state: Literal["proposed", "verifying", "resolved", "reopened", "escalated", "reported", "expired",
                   "rejected", "not_run"] = "verifying"
    closed_by: Identifier | None = None
    reason: str = ""
    action: str = ""
    deadline: datetime | None = None
    notified: bool = False
    # ADR-0028 step 2: the detached approval cards the alert turn raised; the incident follows their records
    # (``card_step``). Omitted when empty, as in a row saved before step 2.
    cards: tuple[Digest, ...] = Field(default=(), exclude_if=lambda value: not value)
    # Kept by watches saved before 2026-12-09, when check turns judged the close (ADR-0023 resolved-only), and the
    # reply's 根因 kept before ADR-0028 step 3: read so those watches stay valid, never used or written; any other
    # unknown field still fails validation.
    every_seconds: int | None = Field(default=None, exclude=True)
    root_cause: str | None = Field(default=None, exclude=True)
    checks: int | None = Field(default=None, exclude=True)
    next_check: int | None = Field(default=None, exclude=True)
    verdicts: tuple[str, ...] | None = Field(default=None, exclude=True)
    criterion: str | None = Field(default=None, exclude=True)
    # Kept by watches saved while a suggestion card's follow-up turn was tracked (before ADR-0028 step 2):
    # ``followup_rid`` was that turn and ``owns_result`` whether the clock sent its result. Written back while set, so
    # a rewrite (a Resolved) keeps a tapped proposal closing as unsure; omitted when unset, so new watches keep their shape.
    followup_rid: Identifier | None = Field(default=None, exclude_if=lambda value: value is None)
    owns_result: bool | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def standalone(self):
        """Closed by no turn's end, so its close-out is a message of its own, still owed until ``notified``."""
        return self.state not in OPEN and self.closed_by is None and not self.notified


def visible(value):
    """Control, format and line separator characters written as ``\\uXXXX``, as the relay shows FA's fields."""
    return "".join(f"\\u{ord(char):04x}" if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} else char
                   for char in value)


def close_out_text(watch, stepped=False):
    """The close-out of a closed watch, one line each: how it ended and, when the owner has to act, why; when the alert
    resolved; what FA changed, last because it is the longest (Neal 2026-12-24). ``stepped``: the steps themselves
    follow it, so its last line is only their heading. Times are Asia/Taipei."""
    lines = ["狀態：" + CLOSED[watch.state]]
    if watch.state in {"escalated", "reopened", "expired", "rejected", "not_run"}:
        lines.append("原因：" + watch.reason + "。" + NO_MORE)
    if watch.resolved_at is not None:
        at = watch.resolved_at.astimezone(TAIPEI).strftime("%H:%M")
        lines.append(f"解除：{at}（台北時間）")
    else:
        lines.append("解除：還沒收到告警解除的通知")
    unchanged = watch.state in UNCHANGED or watch.cards and not watch.action
    lines.append("處置" if stepped else "處置：" + (
        "無（沒有改任何東西）" if unchanged else watch.action or "沒有記錄"))
    return LINES.join(lines)


def alert_facts(trigger_data):
    """What the owner's messages say of an alert: its saved Azure essentials, or a generic event's own key and time."""
    event = trigger_data.get("event")
    if event is None:
        return trigger_data.get("essentials", {})
    return {"alertRule": event.get("correlation_id") or event["id"], "firedDateTime": event["received_at"]}


def busy_with(trigger_data):
    """The other alerts one turn also looks at: those that came while the assistant was busy (ADR-0029 §2)."""
    waiting = trigger_data.get("unopened_since_last_turn", {})
    return [item for item in waiting.get("recent", ()) if item["reason"] == "binding_busy"]


def busy_left(trigger_data):
    """How many more there were than ``busy_with`` names. A summary of anything else (``_unopened_summary``) leaves none:
    those are records, not alerts to look into."""
    waiting = trigger_data.get("unopened_since_last_turn", {"count": 0, "recent": ()})
    busy = busy_with(trigger_data)
    return waiting["count"] - len(busy) if len(busy) == len(waiting["recent"]) else 0


def rule_of(essentials):
    """The rule as the watch compares it: the ID when sent, else the name; clipped as trigger data clips it."""
    rule = essentials.get("alertRuleId") or essentials.get("alertRule") or ""
    return " ".join(rule.split())[:200].lower()


SILENT = "處置後 {minutes} 分鐘沒有收到解除"


def closing(watch, now):
    """The verifying watch as the clock leaves it at ``now`` (ADR-0023 resolved-only), else ``watch`` itself: a new
    Fired of the same rule reopens it first, since one that came while the binding was busy is only recorded
    (``refired_at``) and the resolve of the old alert must not hide it; then Resolved resolves it; then the deadline
    hands it to the owner."""
    if watch.state != "verifying":
        return watch
    if watch.refired_at is not None:
        return watch.model_copy(update={"state": "reopened", "reason": "告警在觀察期內又觸發"})
    if watch.resolved_at is not None:
        return watch.model_copy(update={"state": "resolved"})
    # A row saved before resolved-only has no deadline; its old window still ends it.
    deadline = watch.deadline or (watch.started_at + timedelta(seconds=watch.every_seconds * watch.checks)
                                  if watch.every_seconds and watch.checks else None)
    if deadline is not None and now >= deadline:
        minutes = int((deadline - watch.started_at).total_seconds() // 60)
        return watch.model_copy(update={"state": "escalated", "reason": SILENT.format(minutes=minutes)})
    return watch


# ADR-0028 step 2 「修復結果改看卡片紀錄」: what one detached card's records say, then where its incident goes.
CARD_REASONS = {"escalated": "批准後的執行沒有確定結果，不確定有沒有改動", "rejected": "你拒絕了這次修復",
                "expired": "批准卡逾時沒有處理", "not_run": "批准卡沒有執行：被拒、逾時，或批准後沒有執行"}


def card_fate(status, now, card_expires, grant_expires, used, done, followed_until):
    """One detached card from its records alone: the state row's ``status``, the card's and the allow's expiry, whether
    a call carried it (``used``: the ``detached-use`` row) and its executor turn's final status (``done``: an
    ``ExecutorDone`` status, or None). Nothing writes ``expired`` when time runs out, so ``now`` decides that. A carried
    call whose turn the executor stopped following (``followed_until``) with no final status is ``uncertain``."""
    if status == "deny":
        return "denied"
    if status == "effect_unknown" or done == "unknown" and used:
        return "uncertain"
    if done == "completed" and used:
        return "executed"
    if status == "pending":
        return "waiting" if now < card_expires else "expired"
    if status == "expired":
        return "expired"
    if status == "allow" and done is None:
        if used:
            return "running" if now < followed_until else "uncertain"
        return "waiting" if grant_expires is not None and now < grant_expires else "unrun"
    return "unrun"


def card_step(fates, resolved):
    """The state an incident waiting on its cards moves to (``proposed`` stays): a call in flight is never ended under;
    one whose effect is unknown goes to the owner, even beside one that ran; a card still open keeps it waiting until
    the source's Resolved (ADR-0028 step 2b: a card that ran is not the fix, so a card raised after it still counts);
    with none open, a card that ran starts the wait for the source; then Resolved, and last how every card ended
    without running."""
    if "running" in fates:
        return "proposed"
    if "uncertain" in fates:
        return "escalated"
    if "waiting" in fates and not resolved:
        return "proposed"
    if "executed" in fates:
        return "verifying"
    if resolved:
        return "resolved"
    if all(fate == "denied" for fate in fates):
        return "rejected"
    return "not_run" if "unrun" in fates else "expired"


def card_action(actions):
    """The close-out's 處置 for ``NativeAlertService._ran``'s cards, in words: each one's tool, the Azure resource it acts
    on and whether it may not have run. Only a close-out that cannot show the steps themselves says it
    (``ResultEvents.close_out``)."""
    notes = ["，".join(filter(None, (arm_resource_hint(action.arguments.get("request")),
                                   "不確定有沒有執行" if unsure else ""))) for action, unsure in actions]
    return visible("；".join([*(action.tool + (f"（{note}）" if note else "") for (action, _), note in zip(actions, notes)),
                             "完整參數在工作台"])) if actions else ""
