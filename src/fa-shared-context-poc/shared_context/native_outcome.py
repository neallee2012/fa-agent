"""ADR-0029: an unattended turn (an alert, a schedule, an approved action) says how it left its work.

``report_outcome`` ends the turn and carries the reply, so a turn that reports costs no extra model call. Every turn
offers the tool and the hook, because a tool or hook that came and went would restart the resident SDK; a turn a person
is in refuses them.
"""

import logging
from typing import Annotated, Literal

from pydantic import Field

from .behavior_capabilities import CAPABILITY_TOOL_GUIDANCE
from .behavior_native_turn_wire import NativeOutcome
from .behavior_wire import WireModel
from .m2_copilot import ToolFailure, ToolOutput, ToolSpec

REPORT_OUTCOME_TOOL = "report_outcome"
DESCRIPTION = (
    "End an alert, a scheduled run or an approved action by saying how you left its work; the call ends "
    "the turn. reply: your complete reply to the owner, unless you already wrote it as a message. status: done "
    "only when this work's goal is reached, as its instructions define it; otherwise not_done, also when a part of that goal is missing, could not be "
    "checked or was handed to someone else. Before done, read back once what this turn made or changed (a file, "
    "a sent message, a setting), compare it with what was asked and put what you read in summary; a tool that only "
    "answered success is not a read-back. Skip it when you already read it in this turn or the result is the reply itself; "
    "when it cannot be read back, say so. summary: a few sentences for the owner, in their language, on what is "
    "certain and how you know, never the reply again or that it was kept or sent. For not_done only why, as "
    "the source itself gave it, with the address where it is handled when there is one, and what the owner can do; "
    "when the root cause is not found yet, how far you got and what is missing. nothing_new: true only when the "
    "owner learns nothing from this result; a scheduled run then sends no message. wait_minutes: how long until looking "
    "again makes sense, such as data still arriving or another assistant still working. In a turn a person started, just reply.")
NOT_EXPECTED = "NATIVE_OUTCOME_NOT_EXPECTED"
CAPABILITY_TOOL_GUIDANCE[NOT_EXPECTED] = "This turn is a conversation, so there is nothing to report: just reply."
MISSING = (
    "FA: this turn is ending without report_outcome. Call it now, once, without reply: the owner already gets "
    "what you wrote. This is not a message from the owner.")


class NativeOutcomeReport(WireModel):
    reply: str = ""
    status: Literal["done", "not_done"]
    summary: Annotated[str, Field(min_length=1, max_length=1200, pattern=r"\S")]
    nothing_new: bool = False
    wait_minutes: Annotated[int, Field(ge=0, le=1440)] | None = None


class NativeOutcomeSaved(WireModel):
    status: Literal["done", "not_done"]
    saved: Literal[True] = True


class NativeOutcomeReporter:
    """One turn's report. ``reported`` is what it last said, or None; ``replies`` the replies its reports carried."""

    def __init__(self, receipt, control):
        self.receipt, self.control, self.reported, self.replies = receipt, control, None, []

    @property
    def expected(self):
        return self.receipt.routine is not None

    async def _report(self, packet):
        if not self.expected:
            raise ToolFailure(CAPABILITY_TOOL_GUIDANCE[NOT_EXPECTED], public_code=NOT_EXPECTED)
        # The SDK adapter checked the arguments against the schema first and told the model which rule they broke.
        said = NativeOutcomeReport.model_validate(packet["arguments"])
        outcome = NativeOutcome(**said.model_dump(exclude={"reply"}))
        await self.control.retain_outcome(outcome)
        self.reported = outcome
        if (reply := said.reply.strip()) and reply not in self.replies:
            self.replies.append(reply)
        return ToolOutput(NativeOutcomeSaved(status=said.status).model_dump_json())

    def tool(self):
        return ToolSpec(REPORT_OUTCOME_TOOL, DESCRIPTION, NativeOutcomeReport.model_json_schema(), self._report,
                        is_terminal=True)

    async def on_agent_stop(self, data, _context):
        """Asks once for a missing report; ``stopHookActive`` says this turn was already asked."""
        if (not self.expected or self.reported is not None or data.get("stopHookActive")
                or self.control.stop_requested()):
            return None
        # shortcut: words the model adds when asked follow its reply; drop them if real turns show it repeats itself.
        logging.getLogger(__name__).warning("FA_NATIVE_OUTCOME_ASKED rid=%s", self.receipt.request_id[:8])
        return {"decision": "block", "reason": MISSING}
