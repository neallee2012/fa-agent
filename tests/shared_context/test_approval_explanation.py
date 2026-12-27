"""ADR-0020 (Neal 2026-12-24): every approval card says what its action is for and why now. The assistant writes both in
the call itself; only the owner's card gets them. The SDK callbacks, the approval gate and the HITL API are real; the
Table, the model and the toolbox are fakes. One test also runs the pinned SDK runtime."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject

from shared_context.behavior_assistant_boundary import AssistantModelBoundary
from shared_context.behavior_capabilities import McpToolResult
from shared_context.behavior_capability_prompt import CapabilitySession
from shared_context.behavior_sdk_files import SdkSessionFiles
from shared_context.behavior_shell_capability import CommandResult
from shared_context.m2_copilot import ToolFailure, ToolOutput, ToolSpec, run_copilot
from shared_context.native_capabilities import guard_native_tool
from shared_context.native_effects import NativeEffects
from shared_context.native_hitl_runtime import _Call, _names_its_own
from shared_context.native_hitl_wire import (
    EXPLANATION_FIELDS, EXPLANATION_MISSING, NATIVE_HITL_FAILURE_GUIDANCE, NativeHitlExplanation, NativeHitlReadback,
)
from shared_context.native_operations import NativeOperationGuard
from shared_context.native_result_event import RelayDone, RelayResult
from shared_context.native_routine_proposal_tool import propose_routine_tool
from shared_context.native_teams_relay import relay_step
from relay_source import relay_source
from responses_bytes_helpers import response_bytes
from test_m2_copilot import runtime_path, workspace  # fixtures
from test_m3_auth import jwk_client, signing_key  # fixtures
from test_native_card_notice_send import ARM, REFERENCE
from test_native_hitl import hitl, post, proposal, read  # fixture
from test_native_hitl_detached_executor_runtime import executor_gate
from test_native_hitl_detached_runtime import REQUESTED, cards, detached, paths, shell  # fixture
from test_native_hitl_h2 import SID, EffectRuntime, human_decide, pending_view, permission_request, setup_gate, verdict
from test_native_routine_hitl import as_routine, routine_gate
from test_native_toolbox import Toolbox, approving
from test_native_toolbox_approval import ARGUMENTS, packet, platform, setup  # fixture
from test_run_copilot_handlers import harness  # fixture

SAID = {"fa_purpose": "查出這一季的數字。", "fa_reason": "主人 15:40 要我整理報告；手上只有上一季的，來源還沒有確認。"}
WRITTEN = {"purpose": SAID["fa_purpose"], "reason": SAID["fa_reason"]}
UNCLEAR = {"purpose": "沒有寫清楚要做什麼。", "reason": "沒有寫清楚為什麼要做。"}
COMMAND = {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"],
           "additionalProperties": False}


def granted(name):
    return CapabilitySession(custom_tools=(name,), mcp_servers={}, mcp_tools=(), builtin_tools=(), custom_agents=(),
                             vision=False, image_tools=frozenset(), permitted_mcp=frozenset())


def in_a_turn(harness, case, spec, scenario):
    """Run ``scenario(schema, ask, run)`` in one SDK turn that offers ``spec``: its schema as the model gets it, the
    permission callback, and the tool call itself."""
    async def turn(options):
        [tool] = options["tools"]["definitions"]

        async def ask(call_id, arguments):
            packet = {"tool_name": spec.name, "tool_call_id": call_id, "arguments": arguments}
            return await options["permissions"]["on_request"](permission_request(packet), {"session_id": SID})

        async def run(call_id, arguments):
            return await tool.handler(SimpleNamespace(
                session_id=SID, tool_name=spec.name, tool_call_id=call_id, arguments=arguments))
        return await scenario(tool.parameters, ask, run)
    return harness.run(turn, sdk_session_id=SID, tools=[spec], native_hitl=case.context.hitl,
                       capability_session=granted(spec.name))[0]


def toolbox(hitl, tmp_path, approval, **options):
    case = setup(hitl, tmp_path, approval, **options)
    return case, asyncio.run(case.bind())["WebIQ-web"]


def shell_tool(case):
    ran = []

    async def handler(packet):
        ran.append(packet["arguments"])
        return ToolOutput("done")
    return guard_native_tool(case.context, ToolSpec("run_command", "Fixture", COMMAND, handler)), ran


async def offered(schema, _ask, _run):
    return schema


def routine_proposal(hitl, tmp_path):
    case, tool = setup_gate(hitl, tmp_path), propose_routine_tool()
    case.gate.ask_owner_to_schedule(tool.name)
    return case, guard_native_tool(case.context, tool)


@pytest.mark.parametrize("offer", [lambda *args: toolbox(*args, "always"), routine_proposal])
def test_both_are_required_where_every_call_asks_the_owner(hitl, tmp_path, harness, offer):
    case, tool = offer(hitl, tmp_path)
    schema = in_a_turn(harness, case, tool, offered)
    assert schema == {**tool.parameters, "properties": {**tool.parameters["properties"], **EXPLANATION_FIELDS},
                      "required": [*tool.parameters.get("required", ()), "fa_purpose", "fa_reason"]}


@pytest.mark.parametrize("approval,options", [("never", {}), ("never", {"hitl_on": False})])
def test_a_tool_that_never_asks_the_owner_keeps_its_own_schema(hitl, tmp_path, harness, approval, options):
    case, web = toolbox(hitl, tmp_path, approval, **options)
    assert in_a_turn(harness, case, web, offered) == web.parameters


def test_a_tool_that_never_asks_the_owner_does_not_get_them_when_the_assistant_writes_them_anyway(
        hitl, tmp_path, harness):
    case, web = toolbox(hitl, tmp_path, "never")

    async def scenario(_schema, ask, run):
        assert isinstance(await ask("call-one", {**ARGUMENTS, **SAID}), PermissionDecisionApproveOnce)
        await run("call-one", {**ARGUMENTS, **SAID})
    in_a_turn(harness, case, web, scenario)
    assert case.toolbox.calls == [{"name": "WebIQ___web", "arguments": ARGUMENTS}]


def test_only_the_card_gets_what_the_assistant_wrote(hitl, tmp_path, harness):
    case, web = toolbox(hitl, tmp_path, "always")

    async def scenario(_schema, ask, run):
        waiting = asyncio.create_task(ask("call-one", {**ARGUMENTS, **SAID}))
        view = await pending_view(case)
        assert view.pending.command.explanation.model_dump() == WRITTEN
        assert view.pending.command.action.arguments == ARGUMENTS
        human_decide(case, view)
        assert isinstance(await waiting, PermissionDecisionApproveOnce)
        await run("call-one", {**ARGUMENTS, **SAID})
    in_a_turn(harness, case, web, scenario)
    assert case.toolbox.calls == [{"name": "WebIQ___web", "arguments": ARGUMENTS}]


@pytest.mark.parametrize("said", [{}, {"fa_purpose": SAID["fa_purpose"]}, {**SAID, "fa_reason": " \n"},
                                  {**SAID, "fa_purpose": "字" * 201}, {**SAID, "fa_reason": 7}])
def test_a_call_without_both_goes_back_once_and_then_the_owner_gets_the_card_anyway(
        hitl, tmp_path, harness, said):
    case, web = toolbox(hitl, tmp_path, "always")

    async def scenario(_schema, ask, _run):
        refused = await ask("call-one", {**ARGUMENTS, **said})
        assert isinstance(refused, PermissionDecisionReject)
        # The whole text: nothing after it tells the assistant not to send the call again.
        assert refused.feedback == f"[{EXPLANATION_MISSING}] {NATIVE_HITL_FAILURE_GUIDANCE[EXPLANATION_MISSING]}"
        assert paths(case, "/pending") == []
        waiting = asyncio.create_task(ask("call-two", {**ARGUMENTS, **said}))
        view = await pending_view(case)
        assert view.pending.command.explanation.model_dump() == UNCLEAR
        human_decide(case, view, "deny")
        assert "NATIVE_HITL_HUMAN_DENIED" in (await waiting).feedback
    in_a_turn(harness, case, web, scenario)
    assert case.toolbox.calls == []


def always(*args):
    return toolbox(*args, "always")


DAILY = {"local_time": "15:30", "time_zone": "Asia/Taipei", "content": "整理今天的文章。"}


@pytest.mark.parametrize("offer,arguments,purpose,fits", [
    (always, ARM, "啟動VM-1，讓網站恢復。", True), (always, ARM, "啟動 vm-10，讓網站恢復。", False),
    (routine_proposal, DAILY, "每天下午 3:30 整理。", True), (routine_proposal, DAILY, "每天上午 3:30 整理。", False)])
def test_a_purpose_that_names_another_target_or_time_goes_back_once_and_never_reaches_the_card(
        hitl, tmp_path, harness, offer, arguments, purpose, fits):
    case, tool = offer(hitl, tmp_path)

    async def scenario(_schema, ask, _run):
        call = {**arguments, **SAID, "fa_purpose": purpose}
        if not fits:
            assert EXPLANATION_MISSING in (await ask("call-one", call)).feedback
        waiting = asyncio.create_task(ask("call-two", call))
        view = await pending_view(case)
        assert view.pending.command.explanation.model_dump() == ({**WRITTEN, "purpose": purpose} if fits else UNCLEAR)
        human_decide(case, view, "deny")
        await waiting
    in_a_turn(harness, case, tool, scenario)


@pytest.mark.parametrize("own,purpose,fits", [
    ("09:00", "每天早上九點整理（UTC+08:00）。", True), ("09:00", "每天早上九點整理（UTC-05:00）。", True),
    ("09:10", "每天 9：10 整理昨天 18:00 以後的文章。", True), ("09:10", "每天 9:30 整理。", False),
    ("09:10", "每天 21:10 整理。", False), ("09:10", "每天晚上 9:10 整理。", False), ("21:10", "每天 9:10 整理。", True),
    ("00:00", "每天晚上 12:00 備份。", True), ("00:00", "每天 24:00 備份。", True), ("12:00", "每天 00:00 備份。", False),
    ("11:30", "每天中午 11:30 提醒。", True), ("04:00", "每天半夜 4:00 備份。", True), ("06:00", "每天傍晚 6:00 提醒。", False)])
def test_a_time_in_the_purpose_is_the_schedules_own(own, purpose, fits):
    assert _names_its_own(purpose, SimpleNamespace(category="routine", arguments={"local_time": own})) is fits


ALERT = {"fa_purpose": "啟動 vm-1，讓網站恢復。", "fa_reason": "15:47 的告警說它停了。"}


@pytest.mark.parametrize("found,read,said", [
    (None, False, ALERT), (None, False, {}),
    ({"content": [{"type": "text", "text": "vm-1 not found"}], "isError": True}, False, ALERT),
    ({"content": [{"type": "text", "text": "NAME\nvm-1 stopped"}]}, True, ALERT),
    ({"content": [{"type": "text", "text": "x" * 70_000}]}, True, ALERT)])
def test_an_alert_or_scheduled_turn_reads_the_target_first_or_its_card_says_it_did_not(
        hitl, tmp_path, detached, found, read, said):
    """The last one is cut before it could name the target: FA cannot tell, so the card does not say it was not read."""
    source = Toolbox()
    web, browse = source.tools[:2]
    source.tools = [*approving([web], "always"), browse]
    source.reply = lambda body: httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": found})
    case = as_routine(hitl, setup(hitl, tmp_path, "always", toolbox=source))

    async def ask(call_id, tool, arguments, explanation=None):
        request = permission_request({**packet(call_id, arguments), "tool_name": tool})
        request.explanation = explanation
        return await case.gate.permission(request, {"session_id": SID})

    async def scenario():
        tools = await case.bind()
        if found is not None:
            assert await ask("look", "WebIQ-browse", {}) == (True, None)
            await tools["WebIQ-browse"].handler({**packet("look", {}), "tool_name": "WebIQ-browse"})
        if not read:
            assert await ask("call-one", "WebIQ-web", ARM, said) == (False, EXPLANATION_MISSING)
        assert await ask("call-two", "WebIQ-web", ARM, said) == REQUESTED
        [view] = await cards(case)
        await case.gate.close()
        return view.pending.command.explanation
    shown, words = asyncio.run(scenario()), {key.removeprefix("fa_"): text for key, text in said.items()} or UNCLEAR
    assert shown.purpose == words["purpose"]
    assert shown.reason == ("" if read else "提出這個動作之前，沒有查到 vm-1 目前的狀態。") + words["reason"]


@pytest.mark.parametrize("code,output,read", [
    (0, "stopped", True), (1, "ERROR: az login required", False), (1, "vm-10 stopped", False),
    (1, "stopped\tvm-1\nERROR: vm-2 not found", True), (1, r"\u0027vm-1\u0027 stopped", True)])
def test_a_failed_command_shows_only_the_names_it_printed(code, output, read):
    result = CommandResult(exit_code=code, output=output, output_bytes=len(output), truncated=False)
    record = SimpleNamespace(status="done", result={"text": result.model_dump_json()})
    action = SimpleNamespace(category="shell", arguments={"command": "az vm show -g rg-1 -n vm-1"})
    assert _Call(action, {}, SimpleNamespace(record=record), None).may_show(("vm-1",)) is read


@pytest.mark.parametrize("category,state", [
    ("desktop", {}), ("delegation", {"dispatched": True}), ("mcp", {"dispatched": True, "external_sdk": True})])
def test_a_lookup_fa_cannot_read_itself_still_counts(category, state):
    """A screenshot, a sub-assistant and a tool the SDK connects to: the card must not say that nothing was looked up."""
    record = SimpleNamespace(status="done", result={"text": "{}", "image": "PNG"})
    action = SimpleNamespace(category=category, arguments={})
    assert _Call(action, {}, SimpleNamespace(record=record if not state else None), None, **state).may_show(("vm-1",))


def test_a_turn_that_goes_on_after_a_sub_assistant_is_never_told_it_has_not_looked(hitl, tmp_path, detached):
    gate, start = routine_gate(hitl, tmp_path).gate, SimpleNamespace(arguments=ARM)
    assert gate._unread(start) == "vm-1"
    gate.context.receipt = gate.context.receipt.model_copy(update={"continuation": object()})
    assert gate._unread(start) is None


def test_on_the_pinned_sdk_the_model_reads_why_its_call_came_back_and_the_tool_gets_only_its_own_arguments(
        hitl, tmp_path, workspace, runtime_path):
    case, web = toolbox(hitl, tmp_path, "always")
    requests, calls_again = [], asyncio.Event()

    def model(request):
        requests.append(json.loads(request.content))
        call = {1: ARGUMENTS, 2: {**ARGUMENTS, **SAID}}.get(len(requests))
        if len(requests) == 2:
            calls_again.set()
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"}, content=response_bytes(
            len(requests), tool=None if call is None else web.name, arguments=call, text="done"))

    async def current(_digest):
        return None

    async def scenario():
        turn = asyncio.create_task(run_copilot(
            state_dir=workspace / "state", working_directory=workspace / "work", sdk_session_id=SID, resume=False,
            prompt="Search the quarterly numbers.", tools=[web], api_url="https://context.invalid", instruction=True,
            token_provider=lambda: "OFFLINE", on_event=lambda _: None, timeout_seconds=60, runtime_path=runtime_path,
            http_transport=httpx.MockTransport(model), model="gpt-5.4-mini", model_provider="openai-responses",
            session_files=SdkSessionFiles(SID, model_provider="openai-responses"), native_hitl=case.context.hitl,
            capability_session=granted(web.name), behavior_boundary=AssistantModelBoundary(
                current, text_reply=True, streaming=True, capability_results={web.name: McpToolResult})))
        await asyncio.wait_for(calls_again.wait(), 60)
        view = await pending_view(case)
        assert view.pending.command.explanation.model_dump() == WRITTEN
        human_decide(case, view)
        assert (await turn)["final_message"] == "done"
    asyncio.run(scenario())
    [offered_web] = [tool for tool in requests[0]["tools"] if tool["name"] == web.name]
    assert {*ARGUMENTS, *EXPLANATION_FIELDS} == offered_web["parameters"]["properties"].keys()
    [sent_back], [_, answered] = ([item["output"] for item in request["input"] if item["type"] == "function_call_output"]
                                  for request in requests[1:])
    # Runtime 1.0.129 checks required arguments itself, before FA's gate: it names the two fields and quotes their schema.
    assert "missing required arguments" in sent_back and all(name in sent_back for name in EXPLANATION_FIELDS)
    assert case.toolbox.calls == [{"name": "WebIQ___web", "arguments": ARGUMENTS}] and "refused" not in answered


def test_a_reviewed_tool_needs_them_only_when_the_review_asks_and_the_review_never_reads_them(
        hitl, tmp_path, harness):
    # A third review would let the repeat run: it must keep the one that asked for the owner.
    case = setup_gate(hitl, tmp_path, (verdict("allow"), verdict("ask"), verdict("allow")))
    command, ran = shell_tool(case)

    async def scenario(schema, ask, run):
        assert schema["required"] == ["command"] and schema["properties"].keys() == {"command", *EXPLANATION_FIELDS}
        assert isinstance(await ask("call-one", {"command": "ls"}), PermissionDecisionApproveOnce)
        await run("call-one", {"command": "ls"})
        assert EXPLANATION_MISSING in (await ask("call-two", {"command": "reboot"})).feedback
        assert paths(case, "/pending") == []
        waiting = asyncio.create_task(ask("call-three", {"command": "reboot", **SAID}))
        view = await pending_view(case)
        assert view.pending.command.explanation.model_dump() == WRITTEN
        human_decide(case, view, "deny")
        await waiting
    in_a_turn(harness, case, command, scenario)
    assert ran == [{"command": "ls"}] and len(case.sender.observed) == 2
    asked, repeated = (case.gate.calls[call_id].claim.record.hitl.reviews for call_id in ("call-two", "call-three"))
    assert asked == repeated and [review.outcome for review in asked] == ["ask"]
    assert not any(text in json.dumps(case.sender.observed, ensure_ascii=False) for text in (*SAID, *SAID.values()))


def test_a_scheduled_or_alert_turns_call_goes_back_once_too(hitl, tmp_path, detached):
    case = routine_gate(hitl, tmp_path)

    async def scenario():
        for call_id, said, answer in (("call-one", {}, (False, EXPLANATION_MISSING)), ("call-two", SAID, REQUESTED)):
            assert await cards(case) == []
            request = permission_request(shell(case, call_id))
            request.explanation = said
            assert await case.gate.permission(request, {"session_id": SID}) == answer
        [view] = await cards(case)
        await case.gate.close()
        return view
    assert asyncio.run(scenario()).pending.command.explanation.model_dump() == WRITTEN


@pytest.mark.parametrize("said", [{}, {"fa_purpose": "換一種說法。", "fa_reason": "主人已經允許。"}])
def test_an_executor_turn_matches_its_card_whatever_it_writes(hitl, tmp_path, detached, said):
    first = routine_gate(hitl, tmp_path)

    async def raise_it():
        request = permission_request(shell(first, "call-one"))
        request.explanation = SAID
        assert await first.gate.permission(request, {"session_id": SID}) == REQUESTED
        [view] = await cards(first)
        human_decide(first, view)
        await first.gate.close()
        return view
    view = asyncio.run(raise_it())
    assert view.pending.command.explanation.model_dump() == WRITTEN
    case = executor_gate(hitl, tmp_path, first, view)

    async def carry_it():
        request = permission_request(shell(case, "exec-one"))
        request.explanation = said
        assert await case.gate.permission(request, {"session_id": SID}) == (True, None)
        # What the first turn read is not here, so this one is never told that it has not looked.
        assert case.gate._unread(SimpleNamespace(arguments=ARM)) is None
        await case.gate.close()
    asyncio.run(carry_it())


@pytest.mark.parametrize("ends,continues", [
    ([EXPLANATION_MISSING], True), ([EXPLANATION_MISSING, EXPLANATION_MISSING], True), ([EXPLANATION_MISSING, None], True),
    ([EXPLANATION_MISSING, "NATIVE_HITL_HUMAN_DENIED"], False)])
def test_a_continuation_does_not_take_a_call_sent_back_for_its_explanation_for_the_action_itself(
        hitl, tmp_path, ends, continues):
    case = setup_gate(hitl, tmp_path)

    async def scenario():
        guard = NativeOperationGuard(case.context.effects, {"run_command": "a" * 64})
        await guard.start()
        for number, code in enumerate(ends):
            packet = {**case.packet, "tool_call_id": f"call-{number}"}
            await guard.prepare(packet)
            if code is not None:
                await guard.refused(packet, code)
        later = EffectRuntime(case.context.receipt.model_copy(update={"request_id": "rid-two"}))
        later.store = case.runtime.store
        again = NativeOperationGuard(NativeEffects(later, later.receipt), {"run_command": "a" * 64},
                                     prior=await case.context.effects.operation_records())
        await again.start()
        return await again.prepare({**case.packet, "tool_call_id": "call-later"})
    if continues:
        assert asyncio.run(scenario()) == "execute"
    else:
        with pytest.raises(ToolFailure):
            asyncio.run(scenario())


def test_the_owners_decision_covers_the_explanation_and_a_card_without_one_keeps_its_bytes(hitl):
    command = proposal(hitl).model_copy(update={"explanation": NativeHitlExplanation(**WRITTEN)})
    card = post(hitl, "/pending", command, hitl.agent).json()["result"]
    pending = NativeHitlReadback.model_validate_json(read(hitl, card["pending_id"]).content).pending
    assert (pending.command, pending.sha256) == (command, card["pending_digest"])
    plain = pending.model_copy(update={"command": command.model_copy(update={"explanation": None})})
    assert plain.sha256 != pending.sha256 and "explanation" not in plain.model_dump_json()


@pytest.mark.parametrize("explanation,shown", [(None, ("", "")), (WRITTEN, tuple(WRITTEN.values()))])
def test_a_close_outs_step_carries_what_its_card_said(hitl, explanation, shown):
    command = proposal(hitl).model_copy(
        update={"explanation": None if explanation is None else NativeHitlExplanation(**explanation)})
    body = RelayResult(reference=REFERENCE, text="狀態：已解決", steps=(relay_step(command, RelayDone),))
    [step] = relay_source().NOTICE.validate_json(body.model_dump_json()).steps
    assert (step.shown().purpose, step.shown().reason) == shown
