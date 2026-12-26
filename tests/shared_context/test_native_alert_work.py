"""ADR-0029 §2: what an alert's work does next, from its records alone."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from shared_context.native_alert_work import WorkFacts, next_step, work_budget

T0 = datetime(2026, 12, 26, 8, tzinfo=timezone.utc)


def minute(value):
    return T0 + timedelta(minutes=value)


def facts(**changes):
    """A turn that ended at minute 0 without finishing, read ten minutes later."""
    return replace(WorkFacts(now=minute(10), status="not_done", seen_at=T0, wait=timedelta(0)), **changes)


FIXED = {"status": "done", "acted_at": minute(-5)}
ASKED = {"status": "done", "asked": "open", "asked_at": minute(1)}


@pytest.mark.parametrize("changes,step", [
    ({}, "round"),
    ({"wait": timedelta(minutes=30)}, "wait"),
    ({"affordable": False}, "ask"),
    ({"status": "done"}, "ask"),
    ({"status": "done", "wait": timedelta(minutes=30)}, "wait"),
    ({"ask": True}, "ask"),
    ({"wait": timedelta(minutes=30), "resolved_at": minute(1)}, "round"),
    ({"status": "done", "wait": timedelta(minutes=30), "resolved_at": minute(1)}, "ask"),
    # The owner or a running turn comes first.
    ({"stopped": True, "busy": True}, "stopped"),
    ({"busy": True, **ASKED}, "wait"),
    # Every card refused ends it, unless the assistant says there is more to find.
    ({"status": "done", "denied": True}, "denied"),
    ({"status": "not_done", "denied": True}, "round"),
    # After an approved action only a resolve that came later counts as fixed.
    ({**FIXED, "resolved_at": minute(-1)}, "resolved"),
    ({**FIXED, "resolved_at": minute(-9)}, "ask"),
    ({**FIXED, "wait": timedelta(minutes=30)}, "wait"),
    ({**FIXED, "wait": timedelta(minutes=30), "refired_at": minute(-1)}, "round"),
    ({"status": "done", "resolved_at": minute(1)}, "ask"),
    ({"acted_at": minute(-5), "resolved_at": minute(1)}, "round"),
    # The card waits for the owner; a new alert of the same matter makes its conclusion stale.
    (ASKED, "wait"),
    ({**ASKED, "asked": "agree"}, "agreed"),
    ({**ASKED, "asked": "go_on"}, "round"),
    ({**ASKED, "asked": "closed"}, "round"),
    ({**ASKED, "refired_at": minute(2)}, "round"),
    ({**ASKED, "refired_at": minute(0)}, "wait"),
    ({**ASKED, "refired_at": minute(2), "affordable": False}, "wait"),
    ({**ASKED, "refired_at": minute(2), "asked": "agree"}, "agreed"),
    ({**ASKED, **FIXED, "resolved_at": minute(3)}, "resolved"),
])
def test_the_first_matching_record_decides(changes, step):
    assert next_step(facts(**changes)) == step


def test_the_budget_is_whole_dollars():
    assert (work_budget({}), work_budget({"FA_ALERT_WORK_BUDGET_USD": "8"})) == (5_000_000, 8_000_000)
    for value in ("0", "5.5", "-1", ""):
        with pytest.raises(ValueError):
            work_budget({"FA_ALERT_WORK_BUDGET_USD": value})


def test_nothing_new_is_written_only_when_the_assistant_said_so():
    from shared_context.behavior_native_turn_wire import NativeOutcome
    assert "nothing_new" not in NativeOutcome(status="done").model_dump(mode="json")
    said = NativeOutcome(status="done", nothing_new=True)
    assert NativeOutcome.model_validate(said.model_dump(mode="json")) == said
