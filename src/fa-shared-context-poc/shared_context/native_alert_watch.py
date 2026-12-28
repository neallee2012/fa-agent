"""What an alert's saved records say, in the words the owner reads: its facts, the other alerts of its turn, and what
became of its approval cards. ``native_alert_work`` decides from them (ADR-0029); nothing here writes."""

import unicodedata
from datetime import timedelta, timezone

from .toolbox_card_targets import arm_resource_hint

TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")  # no daylight saving time
# Between the lines of a message FA words itself. The relay sends it without a textFormat, so Teams renders it as
# Markdown, where one line break only joins the lines (t56: a close-out arrived as one line); a blank line keeps them.
LINES = "\n\n"
# Card fates whose call ran or may have.
ACTED = frozenset({"executed", "uncertain"})


def taipei(at):
    """A wait lasts up to a day and a card longer, so the date is always there."""
    return "台北時間 " + at.astimezone(TAIPEI).strftime("%m-%d %H:%M")


# As long as any ``taipei``, for what is measured before the time is known.
TAIPEI_TIME = "台北時間 00-00 00:00"


def visible(value):
    """Control, format and line separator characters written as ``\\uXXXX``, as the relay shows FA's fields."""
    return "".join(f"\\u{ord(char):04x}" if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} else char
                   for char in value)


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
    """The rule as two alerts are compared by it: the ID when sent, else the name; clipped as trigger data clips it."""
    rule = essentials.get("alertRuleId") or essentials.get("alertRule") or ""
    return " ".join(rule.split())[:200].lower()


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


def action_name(action, unsure=False):
    """An action in words: its tool, the Azure resource it acts on and whether it may not have run."""
    note = "，".join(filter(None, (arm_resource_hint(action.arguments.get("request")), "不確定有沒有執行" if unsure else "")))
    return visible(action.tool + (f"（{note}）" if note else ""))


def card_action(actions):
    """Some cards' actions in words (``action_name``), and where their whole arguments are."""
    return "；".join([*(action_name(*each) for each in actions), "完整參數在工作台"]) if actions else ""
