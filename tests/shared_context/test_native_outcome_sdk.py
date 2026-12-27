"""ADR-0029 on the pinned real SDK/runtime with the official local N1; synthetic model/API HTTP only."""

import asyncio
import json
import socket
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient

from responses_bytes_helpers import response_bytes
from shared_context.behavior_hosted import create_host
from shared_context.behavior_native_turn_wire import NativeResult, NativeSubmit, NativeTurnCapture
from shared_context.native_outcome import MISSING, REPORT_OUTCOME_TOOL
from shared_context.native_sdk import NativeSdkExecutor, _reply_text
from shared_context.native_turns import NativeTurnRuntime
from shared_context.sdk_telemetry import LOG_LOGGERS, _exportable
from test_m2_copilot import runtime_path
from test_native_routine_context import routine_client
from test_native_routine_turns import routine_request
from test_native_turn_wire import capture, submit
from test_native_turns import Harness, IDENTITY, local_env

REPORT = {"status": "not_done", "summary": "找不到那個檔案，請把路徑給我。", "wait_minutes": 5}


def run(monkeypatch, tmp_path, runtime_path, script, *, scheduled=True, then_refuses=None):
    """A person's turn, then one turn the model answers from ``script``: (receipt, reply, its model requests, control).
    ``then_refuses``: the provider's status once the script is used up; a person's next turn then has to work."""
    import _socket

    for name in ("FA_NATIVE_ROUTINES_ENABLED", "FA_NATIVE_HITL_ENABLED", "COPILOT_SKIP_CLI_DOWNLOAD"):
        monkeypatch.setenv(name, "1")
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
        path = tmp_path / name.lower()
        path.mkdir()
        monkeypatch.setenv(name, str(path))

    def loopback_only(sock, address):
        if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1"}:
            raise AssertionError("this SDK qualification cannot open external sockets")
        return _socket.socket.connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    values = capture().model_dump(mode="json")
    values["model"]["id"] = "gpt-5.4-mini"
    selected = NativeTurnCapture.model_validate_json(json.dumps(values))
    requests, terminals, controls, admitted = [], {}, [], set()

    def provider(request):
        requests.append(json.loads(request.content))
        step = ({"text": "你好"} if len(requests) == 1 else script[len(requests) - 2] if len(requests) < len(script) + 2
                else {"text": "接著做。"})
        if len(requests) >= len(script) + 2 and "human-after" not in admitted:
            assert then_refuses is not None, "one model request too many"
            return httpx.Response(then_refuses, json={"error": {"code": "refused", "message": "no", "type": "x"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=response_bytes(len(requests), **step))

    async def terminal(receipt):
        terminals[receipt.request_id] = receipt.status

    executor = NativeSdkExecutor(
        root=tmp_path / "sdk", runtime_path=runtime_path, api_url="https://api.offline.invalid",
        model_url="https://offline-fixture.services.ai.azure.com/api/projects/offline/openai/v1",
        token_provider=lambda: "OFFLINE-model-token", model_transport=httpx.MockTransport(provider),
        routine_client=routine_client())

    async def kept(receipt, scope, previous, control):
        controls.append(control)
        return await executor(receipt, scope, previous, control)

    runtime = NativeTurnRuntime(IDENTITY, kept, preflight=executor.preflight, on_terminal=terminal)
    executor.reader = runtime
    with TestClient(create_host(SimpleNamespace(identity=IDENTITY), native_runtime=runtime)) as client:
        harness = Harness(runtime, SimpleNamespace(controls={}), client)

        def finish(request):
            admitted.add(request.command.request_id)
            assert harness.invoke(request).status_code == 202

            async def wait():
                async with asyncio.timeout(90):
                    while request.command.request_id not in terminals:
                        await asyncio.sleep(0.02)

            harness.call(wait)
            receipt = harness.call(runtime.read, request.command.request_id)
            assert receipt.status == "completed", receipt.failure_code
            return receipt

        first = finish(NativeSubmit(command=submit("human-first").command, capture=selected))
        assert first.outcome is None
        request = (routine_request(first.conversation_id).model_copy(update={"capture": selected}) if scheduled else
                   NativeSubmit(command=submit("human-next", first.conversation_id).command, capture=selected))
        ended = finish(request)
        page = harness.call(runtime.result, NativeResult(
            conversation_id=ended.conversation_id, request_id=ended.request_id)).text
        if then_refuses is not None:
            finish(NativeSubmit(command=submit("human-after", first.conversation_id).command, capture=selected))
            assert page in json.dumps(requests[-1], ensure_ascii=False)
    return ended, page, requests[1:], controls[-1]


def reports(**said):
    return {"tool": REPORT_OUTCOME_TOOL, "arguments": REPORT, **said}


@pytest.mark.parametrize(("script", "reply"), [
    ([reports(said="查過三個地方都沒有。")], "查過三個地方都沒有。"),
    ([reports(arguments={"reply": "查過三個地方都沒有。" * 200, **REPORT})], "查過三個地方都沒有。" * 200),
    ([reports()], REPORT["summary"]),
    ([reports(said="整理好了：", arguments={"reply": "完整日報。", **REPORT})], "整理好了：\n\n完整日報。"),
    ([{"text": "查過三個地方都沒有。"}, reports(arguments={"reply": "查過三個地方都沒有。", **REPORT})], "查過三個地方都沒有。")],
    ids=["with-reply", "reply-in-report", "report-only", "lead-and-reply", "forgot"])
def test_a_scheduled_turn_ends_with_its_report_and_is_asked_only_when_it_forgot(
        local_env, monkeypatch, tmp_path, runtime_path, script, reply, caplog):
    ended, text, requests, control = run(monkeypatch, tmp_path, runtime_path, script)
    assert ended.outcome.model_dump() == REPORT and text == reply
    assert len(requests) == len(script)
    asked = [MISSING in json.dumps(body, ensure_ascii=False) for body in requests]
    assert asked == [False, True][:len(script)]
    assert [_exportable(item) and item.name in LOG_LOGGERS for item in caplog.records
            if "FA_NATIVE_OUTCOME_ASKED" in item.msg] == [True] * (len(script) - 1)
    assert control.steering.human_inputs() == ()  # FA's question is never taken for the owner's words


def test_no_reply_is_lost_when_a_turn_reports_twice_or_answers_after_its_report():
    reported = SimpleNamespace(summary="短摘要")
    twice = SimpleNamespace(reported=reported, replies=["完整日報。", "更正一則。"])
    assert _reply_text([None], None, twice) == "完整日報。\n\n更正一則。"
    assert _reply_text([None, "你問的那件事是這樣。"], None, twice) == "你問的那件事是這樣。\n\n完整日報。\n\n更正一則。"


def test_a_report_after_other_work_adds_its_result_to_what_was_said_on_the_way(
        local_env, monkeypatch, tmp_path, runtime_path):
    ended, text, requests, _ = run(monkeypatch, tmp_path, runtime_path, [
        {"tool": "read_work_context", "arguments": {}, "said": "我先看一下目前的狀況。"}, reports()])
    assert ended.outcome.status == "not_done" and len(requests) == 2
    assert text == "我先看一下目前的狀況。\n\n" + REPORT["summary"]


@pytest.mark.parametrize("status", [400, 429])
def test_a_reply_is_kept_when_the_provider_refuses_the_question_for_the_report(
        local_env, monkeypatch, tmp_path, runtime_path, status):
    ended, text, requests, _ = run(monkeypatch, tmp_path, runtime_path, [{"text": "完整日報。"}], then_refuses=status)
    assert (ended.status, ended.outcome.status, text) == ("completed", "unreported", "完整日報。")


def test_a_turn_that_never_reports_is_asked_once_and_says_so(local_env, monkeypatch, tmp_path, runtime_path):
    ended, text, requests, _ = run(monkeypatch, tmp_path, runtime_path, [{"text": "做完了。"}, {"text": "真的。"}])
    assert ended.outcome.status == "unreported" and len(requests) == 2
    assert text == "做完了。\n\n真的。"


def test_a_persons_turn_is_never_asked_and_its_report_is_refused(local_env, monkeypatch, tmp_path, runtime_path):
    ended, text, requests, _ = run(
        monkeypatch, tmp_path, runtime_path, [reports(), {"text": "找不到檔案。"}], scheduled=False)
    assert ended.outcome is None and text == "找不到檔案。" and len(requests) == 2
    assert "just reply" in json.dumps(requests[1]) and MISSING not in json.dumps(requests, ensure_ascii=False)
