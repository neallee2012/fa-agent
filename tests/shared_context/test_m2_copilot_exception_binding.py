"""Real FA adapter, autospecced SDK 1.0.26 failures; no runtime or model I/O."""
import asyncio
import contextvars
import json
import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import create_autospec

import httpx
import pytest
from copilot import CopilotClient
from copilot.client import GetStatusResponse
from copilot.session import CopilotSession
from copilot.session_events import SessionEvent

from shared_context import m2_copilot, sdk_telemetry
from shared_context.behavior_assistant_boundary import AssistantModelBoundary
from shared_context.behavior_http_diagnostics import AssistantModelFailure
from shared_context.behavior_timing import work_timing
from shared_context.sdk_pin import RUNTIME_VERSION
from sdk_session_stub import OFFLINE_SESSION_RPC


CANARY = "OFFLINE-PRIVATE-EXCEPTION-AND-TOKEN"
SESSION = "offline-d002"
PUBLIC_ERROR = "Copilot turn failed; inspect session.error events"


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No process, token, model, or network call is allowed")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    work = tmp_path / "work"
    work.mkdir()
    runtime = tmp_path / "not-a-runtime"
    runtime.write_bytes(b"OFFLINE non-executable path-validation fixture")
    session = create_autospec(CopilotSession, instance=True)
    session.rpc = OFFLINE_SESSION_RPC
    session.session_id = SESSION
    client = create_autospec(CopilotClient, instance=True)
    client.get_status.return_value = GetStatusResponse(version=RUNTIME_VERSION, protocol_version=2)
    client.create_session.return_value = session
    client.resume_session.return_value = session
    process = SimpleNamespace(pid=4242, returncode=0, poll=lambda: 0, kill=lambda: None)  # #903: FA kills its own PID
    client._cli_process = process
    factory = create_autospec(CopilotClient, return_value=client)
    monkeypatch.setattr(m2_copilot, "CopilotClient", factory)
    boundary = AssistantModelBoundary(forbidden)
    events = []
    options = dict(
        state_dir=tmp_path / "sdk", working_directory=work,
        sdk_session_id=SESSION, resume=False, prompt="Offline ordinary failure.",
        tools=[], api_url="https://offline.invalid", token_provider=forbidden,
        on_event=events.append, timeout_seconds=3, runtime_path=runtime,
        http_transport=httpx.MockTransport(forbidden), behavior_boundary=boundary,
    )
    return SimpleNamespace(
        client=client, session=session, process=process, factory=factory,
        boundary=boundary, events=events, options=options, root=tmp_path,
        forbidden=forbidden,
    )


def fail_at(adapter, stage):
    method = (getattr(adapter.session, stage) if stage == "send_and_wait"
              else getattr(adapter.client, stage))
    method.side_effect = ValueError(CANARY)
    adapter.options["resume"] = stage == "resume_session"


def assert_no_disclosure(adapter, error, capsys, caplog):
    captured = capsys.readouterr()
    public = json.dumps({
        "exception": str(error), "diagnostic": adapter.boundary.failure,
        "events": adapter.events, "stdout": captured.out, "stderr": captured.err,
        "logs": caplog.text,
    })
    assert CANARY not in public
    assert "UnboundLocalError" not in public
    assert error.__suppress_context__
    assert not any("sdk_stop" in event or "graceful" in event for event in adapter.events)
    for path in adapter.root.rglob("*"):
        if path.is_file():
            assert CANARY.encode() not in path.read_bytes()


@pytest.mark.parametrize("stage", ["get_status", "create_session", "resume_session", "send_and_wait"])
@pytest.mark.parametrize("prior_failure", [False, True], ids=["first-sdk-error", "keep-first-provider-error"])
def test_ordinary_sdk_failure_keeps_first_safe_diagnostic_and_stops_once(
    adapter, stage, prior_failure, capsys, caplog,
):
    expected = {"upstream_error_phase": "sdk_turn", "exception_type": "ValueError"}
    if prior_failure:
        expected = adapter.boundary.record_failure(AssistantModelFailure(CANARY, {
            "provider_status": 429, "upstream_error_phase": "provider_response",
            "exception_type": "ReadError", "message": CANARY, "token": CANARY,
        }), phase="provider_response")
    fail_at(adapter, stage)
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(m2_copilot.run_copilot(**adapter.options))
    assert type(caught.value) is RuntimeError and str(caught.value) == PUBLIC_ERROR
    assert adapter.boundary.failure == expected
    adapter.factory.assert_called_once()
    adapter.client.start.assert_awaited_once_with()
    adapter.client.get_status.assert_awaited_once_with()
    adapter.client.stop.assert_awaited_once_with()
    adapter.client.force_stop.assert_not_awaited()
    adapter.session.abort.assert_not_awaited()
    adapter.session.get_events.assert_not_awaited()
    if stage == "get_status":
        adapter.client.create_session.assert_not_awaited()
        adapter.client.resume_session.assert_not_awaited()
    elif stage == "resume_session":
        adapter.client.create_session.assert_not_awaited()
        assert adapter.client.resume_session.await_count == 1
        assert adapter.client.resume_session.await_args.args == (SESSION,)
        assert adapter.client.resume_session.await_args.kwargs["continue_pending_work"] is False
    else:
        adapter.client.resume_session.assert_not_awaited()
        assert adapter.client.create_session.await_count == 1
        assert adapter.client.create_session.await_args.kwargs["session_id"] == SESSION
    if stage == "send_and_wait":
        adapter.session.send_and_wait.assert_awaited_once_with(
            adapter.options["prompt"], timeout=adapter.options["timeout_seconds"])
    else:
        adapter.session.send_and_wait.assert_not_awaited()
    assert_no_disclosure(adapter, caught.value, capsys, caplog)


@pytest.mark.parametrize("shutdown", ["stop-error", "exit-unverified"])
def test_ordinary_error_then_unverified_shutdown_preserves_first_diagnostic(
    adapter, shutdown, capsys, caplog,
):
    fail_at(adapter, "send_and_wait")
    if shutdown == "stop-error":
        adapter.client.stop.side_effect = RuntimeError(CANARY)
    else:
        adapter.process.poll = lambda: None
        adapter.process.returncode = None
    with pytest.raises(RuntimeError, match="^Assistant runtime shutdown is unverified$") as caught:
        asyncio.run(m2_copilot.run_copilot(**adapter.options))
    assert adapter.boundary.failure == {
        "upstream_error_phase": "sdk_turn", "exception_type": "ValueError",
    }
    adapter.client.stop.assert_awaited_once_with()
    adapter.client.force_stop.assert_awaited_once_with()
    adapter.session.send_and_wait.assert_awaited_once()
    adapter.session.abort.assert_not_awaited()
    adapter.session.get_events.assert_not_awaited()
    assert_no_disclosure(adapter, caught.value, capsys, caplog)


def test_non_assistant_profile_still_returns_original_public_error(adapter, capsys, caplog):
    fail_at(adapter, "create_session")
    adapter.options["behavior_boundary"] = None
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(m2_copilot.run_copilot(**adapter.options))
    assert str(caught.value) == PUBLIC_ERROR
    assert adapter.boundary.failure is None
    adapter.client.get_status.assert_not_awaited()
    adapter.client.stop.assert_awaited_once_with()
    adapter.client.force_stop.assert_not_awaited()
    assert_no_disclosure(adapter, caught.value, capsys, caplog)


def test_timeout_still_uses_abort_and_original_timeout_branch(adapter):
    adapter.session.send_and_wait.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        asyncio.run(m2_copilot.run_copilot(**adapter.options))
    adapter.session.abort.assert_awaited_once_with()
    adapter.client.stop.assert_awaited_once_with()
    adapter.client.force_stop.assert_not_awaited()
    assert adapter.boundary.failure == {
        "upstream_error_phase": "sdk_turn", "exception_type": "TimeoutError",
    }
    assert adapter.events == [{"type": "m2.aborted"}]


def test_sdk_session_error_logs_one_exportable_redacted_line_and_keeps_the_outcome(adapter, caplog):
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJlLXZhbHVl"
    message = ("Model call failed for ops@example.com at https://model.invalid/v1/responses?sig=QUERY-CANARY "
               "via HTTPS://user:PASS-CANARY@blob.invalid/c?sig=SAS-CANARY "
               f"Bearer {jwt}\n" + "x" * 100_000)  # unbounded regex work on this would stall the SDK's event task
    event = SessionEvent.from_dict({
        "id": "00000000-0000-4000-8000-000000000001", "timestamp": "2026-11-30T01:07:53Z", "type": "session.error",
        "data": {"errorType": "model_call", "message": message, "statusCode": 400, "errorCode": "invalid_request",
                 "providerErrorCode": "invalid_value", "providerErrorType": "has space", "stack": "STACK-CANARY",
                 "url": "https://u.invalid/?k=URL-CANARY", "serviceRequestId": "SRID-CANARY"}})

    def failing(*args, **kwargs):
        on_event = adapter.client.create_session.await_args.kwargs["events"]["on_event"]
        # The SDK delivers events on its own task, which never saw this turn's timing ID.
        contextvars.Context().run(on_event, event)
        raise ValueError(CANARY)

    adapter.session.send_and_wait.side_effect = failing
    caplog.set_level(logging.INFO)
    with work_timing("turnhash0001"), pytest.raises(RuntimeError) as caught:
        asyncio.run(m2_copilot.run_copilot(**adapter.options))

    # The turn's outcome is what it was without the log line.
    assert str(caught.value) == PUBLIC_ERROR
    assert adapter.boundary.failure == {"upstream_error_phase": "sdk_event", "exception_type": "UNCLASSIFIED"}
    assert adapter.events == [{"type": "session.error", "diagnostic": adapter.boundary.failure}]
    records = [r for r in caplog.records if r.getMessage().startswith("FA_NATIVE_SDK_SESSION_ERROR ")]
    assert len(records) == 1
    record = records[0]
    assert record.name in sdk_telemetry.LOG_LOGGERS and sdk_telemetry._exportable(record)
    line = json.loads(record.getMessage().removeprefix("FA_NATIVE_SDK_SESSION_ERROR "))
    logged = line.pop("message")
    assert line == {"job_id": "turnhash0001", "error_type": "model_call", "error_code": "invalid_request",
                    "status_code": 400, "provider_error_code": "invalid_value", "provider_error_type": None}
    assert len(logged) == 500
    assert logged.startswith("Model call failed for [EMAIL] at https://model.invalid/v1/responses?[REDACTED] "
                             "via HTTPS://blob.invalid/c?[REDACTED] Bearer ")
    for private in ("ops@example.com", "QUERY-CANARY", "PASS-CANARY", "SAS-CANARY", jwt, "STACK-CANARY", "URL-CANARY", "SRID-CANARY", CANARY):
        assert private not in record.getMessage()
