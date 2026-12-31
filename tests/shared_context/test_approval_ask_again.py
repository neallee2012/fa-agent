"""A call sent back for its explanation and never made again (dev 2026-12-28: no card ever reached the owner): the turn is
asked once before it ends. The pinned SDK runtime, the approval gate and the HITL API are real; the model is a script."""
import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from responses_bytes_helpers import response_bytes
from shared_context.behavior_assistant_boundary import AssistantModelBoundary
from shared_context.behavior_sdk_files import SdkSessionFiles
from shared_context.behavior_shell_capability import CommandResult
from shared_context.m2_copilot import ToolOutput, ToolSpec, run_copilot
from shared_context.native_capabilities import guard_native_tool
from shared_context.native_hitl_wire import EXPLANATION_MISSING, EXPLANATION_OWED
from shared_context.native_outcome import MISSING, REPORT_OUTCOME_TOOL, NativeOutcomeReporter, NativeOutcomeSaved
from shared_context.native_sdk import _on_agent_stop, _reply_text
from test_approval_explanation import COMMAND, SAID, WRITTEN, granted
from test_m2_copilot import runtime_path, workspace  # fixtures
from test_m3_auth import jwk_client, signing_key  # fixtures
from test_native_hitl import hitl  # fixture
from test_native_hitl_detached_runtime import cards, detached  # fixture
from test_native_hitl_h2 import SID, human_decide, pending_view, permission_request, setup_gate, verdict
from test_native_routine_hitl import as_routine

ASKED = EXPLANATION_OWED.format(tools="run_command")
REPORT = {"reply": "等你批准。", "status": "not_done", "summary": "還沒執行。"}


def run(command="reboot", **said):
    return {"tool": "run_command", "arguments": {"command": command, **said}}


def turn(case, workspace, runtime_path, script, *, during=None):
    """One turn whose model answers from ``script``: (its final parts, its model requests, the commands that ran)."""
    requests, ran = [], []

    async def handler(packet):
        ran.append(packet["arguments"]["command"])
        return ToolOutput(CommandResult(exit_code=0, output="ok", output_bytes=2, truncated=False).model_dump_json())
    tools = [guard_native_tool(case.context, ToolSpec("run_command", "Fixture", COMMAND, handler))]
    reporter = None
    if case.context.receipt.routine is not None:
        async def retain(_outcome):
            pass
        case.context.control.retain_outcome = retain
        reporter = NativeOutcomeReporter(case.context.receipt, case.context.control)
        tools.append(reporter.tool())

    def model(request):
        requests.append(json.loads(request.content))
        assert len(requests) <= len(script), "one model request too many"
        step = script[len(requests) - 1]
        if callable(step):
            step = step()
        if isinstance(step, int):
            return httpx.Response(step, request=request, json={"error": {"code": "refused", "message": "no", "type": "x"}})
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                              content=response_bytes(len(requests), **step))

    async def current(_digest):
        return None

    async def scenario():
        running = asyncio.create_task(run_copilot(
            state_dir=workspace / "state", working_directory=workspace / "work", sdk_session_id=SID, resume=False,
            prompt="Reboot it.", tools=tools, api_url="https://context.invalid", instruction=True,
            token_provider=lambda: "OFFLINE", on_event=lambda _: None, timeout_seconds=None, runtime_path=runtime_path,
            http_transport=httpx.MockTransport(model), model="gpt-5.4-mini", model_provider="openai-responses",
            session_files=SdkSessionFiles(SID, model_provider="openai-responses"), native_hitl=case.context.hitl,
            on_agent_stop=_on_agent_stop(case.context.control, case.context.hitl, reporter),
            capability_session=replace(granted(""), custom_tools=tuple(tool.name for tool in tools)),
            behavior_boundary=AssistantModelBoundary(current, text_reply=True, streaming=True, capability_results={
                "run_command": CommandResult, REPORT_OUTCOME_TOOL: NativeOutcomeSaved})))
        if during is not None:
            await during(running)
        return (await asyncio.wait_for(running, 60))["final_parts"]
    return asyncio.run(scenario()), requests, ran, reporter


def times_asked(requests, words=ASKED):
    return json.dumps(requests[-1], ensure_ascii=False).count(json.dumps(words, ensure_ascii=False)[1:-1])


def test_a_dropped_call_is_asked_for_once_and_the_owner_gets_the_card(hitl, tmp_path, workspace, runtime_path):
    case = setup_gate(hitl, tmp_path, (verdict("ask"),))

    async def allow(_running):
        view = await pending_view(case)
        assert view.pending.command.explanation.model_dump() == WRITTEN
        human_decide(case, view)
    parts, requests, ran, _ = turn(case, workspace, runtime_path, [
        run(), {"text": "沒有執行。"}, run(**SAID), {"text": "重開好了。"}], during=allow)
    assert ran == ["reboot"] and parts == ["沒有執行。", "重開好了。"]
    assert EXPLANATION_MISSING in json.dumps(requests[1]) and times_asked(requests) == 1


@pytest.mark.parametrize("rest", [
    [{"text": "先不重開。"}],  # not needed any more
    [run("ls"), {"text": "改看了檔案。"}]], ids=["given-up", "something-else"])
def test_a_call_the_assistant_gives_up_is_asked_for_once_and_nothing_runs(
        hitl, tmp_path, workspace, runtime_path, rest):
    case = setup_gate(hitl, tmp_path, (verdict("ask"), verdict("allow")))
    parts, requests, ran, _ = turn(case, workspace, runtime_path, [run(), {"text": "沒有執行。"}, *rest])
    assert parts == ["沒有執行。", rest[-1]["text"]] and "reboot" not in ran and times_asked(requests) == 1
    assert len(requests) == 2 + len(rest)


def test_a_call_made_again_unasked_is_never_asked_for(hitl, tmp_path, workspace, runtime_path):
    case = setup_gate(hitl, tmp_path, (verdict("ask"),))

    async def deny(_running):
        human_decide(case, await pending_view(case), choice="deny")
    parts, requests, ran, _ = turn(
        case, workspace, runtime_path, [run(), run(**SAID), {"text": "你拒絕了。"}], during=deny)
    assert parts == ["你拒絕了。"] and not ran and times_asked(requests) == 0


def test_of_several_calls_sent_back_the_one_not_made_again_is_asked_for(hitl, tmp_path, workspace, runtime_path):
    case = setup_gate(hitl, tmp_path, (verdict("ask"), verdict("ask")))

    async def allow_both(_running):
        for number in ("human-one", "human-two"):
            async with asyncio.timeout(30):
                while (view := await pending_view(case)).status != "pending":
                    await asyncio.sleep(0.005)
            human_decide(case, view, request_id=number)
    parts, requests, ran, _ = turn(case, workspace, runtime_path, [
        run("reboot"), run("shutdown"), run("reboot", **SAID), {"text": "重開好了。"},
        run("shutdown", **SAID), {"text": "也關機了。"}], during=allow_both)
    assert ran == ["reboot", "shutdown"] and parts == ["重開好了。", "也關機了。"] and times_asked(requests) == 1


def test_a_turn_the_owner_stops_is_not_asked(hitl, tmp_path, workspace, runtime_path):
    case = setup_gate(hitl, tmp_path, (verdict("ask"),))

    def stopped():
        case.context.control.cancelled = True
        return {"text": "沒有執行。"}
    parts, requests, ran, _ = turn(case, workspace, runtime_path, [run(), stopped])
    assert parts == ["沒有執行。"] and len(requests) == 2 and not ran


@pytest.mark.parametrize("ending", [{"tool": REPORT_OUTCOME_TOOL, "arguments": REPORT}, {"text": "等你批准。"}],
                         ids=["reported", "forgot-the-report-too"])
def test_a_turn_nobody_watches_leaves_the_card_for_the_owner(
        hitl, tmp_path, workspace, runtime_path, detached, ending):
    case = as_routine(hitl, setup_gate(hitl, tmp_path, (verdict("ask"),)))

    async def later():
        [view] = await cards(case)
        return view
    parts, requests, ran, reporter = turn(case, workspace, runtime_path, [
        run(), ending, run(**SAID), {"tool": REPORT_OUTCOME_TOOL, "arguments": REPORT}])
    assert not ran and reporter.reported.status == "not_done" and times_asked(requests) == 1
    assert times_asked(requests, MISSING) == ("text" in ending)
    assert asyncio.run(later()).pending.command.explanation.model_dump() == WRITTEN
    assert _reply_text(parts, None, reporter) == "等你批准。"


def test_a_round_that_fails_before_it_calls_anything_keeps_the_reply(hitl, tmp_path, workspace, runtime_path):
    case = setup_gate(hitl, tmp_path, (verdict("ask"),))
    parts, _, ran, _ = turn(case, workspace, runtime_path, [run(), {"text": "沒有執行。"}, 400])
    assert parts == ["沒有執行。"] and not ran


def test_a_round_that_fails_after_the_call_ran_does_not_keep_the_reply_that_says_it_did_not(
        hitl, tmp_path, workspace, runtime_path):
    case = setup_gate(hitl, tmp_path, (verdict("ask"),))

    async def allow(_running):
        human_decide(case, await pending_view(case))
    with pytest.raises(RuntimeError):
        turn(case, workspace, runtime_path, [run(), {"text": "沒有執行。"}, run(**SAID), 400], during=allow)


def test_two_calls_of_the_same_action_at_once_are_no_dropped_call(hitl, tmp_path):
    case = setup_gate(hitl, tmp_path, (verdict("ask"), verdict("ask")))

    async def both():
        requests = [permission_request({**case.packet, "tool_call_id": name}) for name in ("one", "two")]
        for request in requests:
            request.explanation = {}
        calls = [asyncio.create_task(case.gate.permission(request, {"session_id": SID})) for request in requests]
        await pending_view(case)
        done, _ = await asyncio.wait(calls, return_when=asyncio.FIRST_COMPLETED)
        [sent_back] = [call.result() for call in done]
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        return sent_back, case.gate.owed()
    assert asyncio.run(asyncio.wait_for(both(), 30)) == ((False, EXPLANATION_MISSING), None)
