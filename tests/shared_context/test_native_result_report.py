"""ADR-0020 PR7, Hosted side: once a background turn that raised an approval card has ended, ``notify_terminal`` starts
the result report, which tells the API through ``POST /native-hitl/v1/result-notices`` and waits out a Teams reply in a
task of its own. The HITL routes, their CAS, the result route and a scheduled turn's ``NativeHitlRuntime`` are real;
the Team data Table, the saved turn reads, the relay's HTTP, the managed identity token and the review model are
offline doubles."""

import asyncio
from datetime import timedelta
import hashlib
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from conftest import InMemoryRepository
from shared_context import native_continuations
from shared_context.behavior_native_turn_wire import (
    NativeContinuationSubmit, NativeRead, NativeReceipt, NativeResultReference, NativeTurnStatusRead,
    continuation_request_id,
)
from shared_context.errors import Problem
from shared_context.native_card_notice import CardNotice, notice_key
from shared_context.native_continuation_wire import NativeContinuation
from shared_context.native_hitl_runtime import NativeResultReport, ResultNoticePending
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, RESULT_NOTICE_ENV
from shared_context.native_result_event import install_result_notice_routes
from shared_context.native_result_notice import ResultNotices, result_key
from shared_context.native_sdk import NativeSdkExecutor
from shared_context.native_teams_reach import NOTIFY_RELAYS_ENV, RelayReference, TeamsReach, reach_key
from shared_context.native_teams_relay import AGENTS_ENV, CHAT_PARTITION, ENABLED_ENV
from test_m3_auth import HUMAN_OID, jwk_client, signing_key
from test_native_card_notice_send import REFERENCE, RELAY, URL, Token
from test_native_hitl import hitl
from test_native_hitl_h2 import human_decide, pending_view, permit, setup_gate
from test_native_routine_hitl import routine_gate

RESULT = "整理好了三件事。"
ROUTE = "/native-hitl/v1/result-notices"


class Turns:
    """The saved turns as the API's native turn gateway reads them (the turn store is the offline double)."""

    def __init__(self, owner):
        self.owner, self.receipts, self.text, self.failure = owner, {}, RESULT, None

    def __call__(self, agent_id):
        if self.failure is not None:
            raise self.failure
        return self, self.owner

    def read(self, owner, query):
        if isinstance(query, NativeRead):
            return self.receipts[query.request_id], None
        assert isinstance(query, NativeTurnStatusRead)
        return SimpleNamespace(text=self.text), None


class Reader:
    def __init__(self, *receipts):
        self.receipts = {receipt.request_id: receipt for receipt in receipts}

    async def read(self, rid):
        return self.receipts[rid]


def ended(receipt, status="completed"):
    raw = RESULT.encode("utf-8")
    update = {"status": status, **({"failure_code": "NATIVE_TURN_UNKNOWN"} if status == "unknown" else {
        "dispatch": None, "result": NativeResultReference(
            turn_number=receipt.turn_number, turn_key=f"turn:{receipt.turn_number}", result_digest="a" * 64,
            text_sha256=hashlib.sha256(raw).hexdigest(), text_bytes=len(raw), text_parts=1,
            checkpoint_sha256="b" * 64)})}
    return NativeReceipt.model_validate_json(receipt.model_copy(update=update).model_dump_json())


def environ(**extra):
    values = {CARD_NOTICE_ENV: "1", RESULT_NOTICE_ENV: "1", ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: "native-a"}),
              NOTIFY_RELAYS_ENV: json.dumps({"native-a": {"relay_oid": RELAY, "invocations_url": URL}})}
    values.update(extra)
    return {key: value for key, value in values.items() if value is not None}


def api(c, *, route=True):
    """The result route on the real HITL app; ``route=False`` is an API from before it (404)."""
    c.records, c.calls, c.answers = InMemoryRepository(), [], []
    c.partition = CHAT_PARTITION.format(tenant=c.agent.tenant_id, team=c.agent.team)
    c.turns = Turns(c.owner)

    def relay(request):
        c.calls.append(json.loads(request.content))
        return c.answers.pop(0)() if c.answers else httpx.Response(200, json={"state": "sent"})

    if route:
        install_result_notice_routes(c.app, c.composition, environ=environ(), records=c.records, credential=Token(),
                                     relay_transport=httpx.MockTransport(relay), turns=c.turns)
    TeamsReach(c.records, c.partition, "native-a", reach_key(RELAY, "native-a", HUMAN_OID)).remember(
        RelayReference.model_validate(REFERENCE), 1)
    return c


def notified(c, view):
    """The card's notice reached Teams with its code (ADR-0020 PR4)."""
    notice = CardNotice(pending_id=view.approval.pending_id, agent_id="native-a", state="sent", attempts=1,
                        relay_oid=RELAY, shown=True, sent_at=c.now)
    c.records.create(c.partition, notice_key(view.approval.pending_id), notice.model_dump(mode="json"))


async def allowed_background_card(case, *, notify=True):
    """The scheduled turn waits on a background card, Teams heard of it, and the owner allows it in the workbench."""
    waiting = asyncio.create_task(permit(case))
    view = await pending_view(case)
    assert view.pending.command.wait == "background"
    if notify:
        notified(case.c, view)
    human_decide(case, view)
    assert await waiting == (True, None)
    return view


def posts(case):
    return [body for _, path, body in case.client.observed if path == ROUTE]


@pytest.fixture
def background(hitl, tmp_path):
    case = routine_gate(hitl, tmp_path)
    api(hitl)
    return case


def test_a_scheduled_turns_result_reaches_teams_once_after_the_api_confirms_it(background, caplog):
    case = background
    caplog.set_level(logging.DEBUG)

    async def scenario():
        await allowed_background_card(case)
        receipt = ended(case.context.receipt)
        case.c.turns.receipts[receipt.request_id] = receipt
        report = NativeResultReport(case.client, Reader(receipt))
        # The first report claims the send; the API wakes the relay after its 202, so Hosted asks again later.
        with pytest.raises(ResultNoticePending):
            await report.report(receipt.request_id)
        assert posts(case) == [{"agent_id": "native-a", "conversation_id": receipt.conversation_id,
                                "request_id": receipt.request_id}]
        assert case.c.calls == [{"kind": "result", "reference": REFERENCE,
                                 "text": "排程「Please handle the synthetic wo…」（10-04 09:00）的結果：\n\n" + RESULT
                                 + "\n\n不需要這份排程時，請傳「停用排程」。"}]
        assert await report.report(receipt.request_id) == "sent"
        assert await report.report(receipt.request_id) == "sent"
        assert len(case.c.calls) == 1
        row = ResultNotices(case.c.records, case.c.partition).load(receipt.request_id)[0]
        assert row.model_dump(include={"state", "via", "shape", "attempts", "relay_oid"}) == {
            "state": "sent", "via": "proactive", "shape": "full", "attempts": 1, "relay_oid": RELAY}

    asyncio.run(scenario())
    assert not any(RESULT in record.getMessage() for record in caplog.records)


def test_a_turn_without_an_approval_card_reports_nothing(background):
    case = background

    async def scenario():
        receipt = ended(case.context.receipt)
        assert await NativeResultReport(case.client, Reader(receipt)).report(receipt.request_id) is None
        assert posts(case) == [] and case.c.records.data.get((case.c.partition, result_key(receipt.request_id))) is None

    asyncio.run(scenario())


def test_a_card_teams_never_heard_of_keeps_the_result_in_the_workbench(background):
    case = background

    async def scenario():
        await allowed_background_card(case, notify=False)
        receipt = ended(case.context.receipt)
        case.c.turns.receipts[receipt.request_id] = receipt
        assert await NativeResultReport(case.client, Reader(receipt)).report(receipt.request_id) == "not_needed"
        assert case.c.calls == [] and ResultNotices(case.c.records, case.c.partition).load(receipt.request_id) == (
            None, None)

    asyncio.run(scenario())


def test_an_api_without_the_route_is_logged_once_and_never_retried(hitl, tmp_path, caplog):
    case = routine_gate(hitl, tmp_path)
    api(hitl, route=False)

    async def scenario():
        await allowed_background_card(case)
        receipt = ended(case.context.receipt)
        assert await NativeResultReport(case.client, Reader(receipt)).report(receipt.request_id) is None

    asyncio.run(scenario())
    assert "NATIVE_HITL_RESULT_NOTICE_UNSENT status=404" in caplog.text


def test_an_unconfirmed_report_is_retried_by_its_own_task_and_stops_quietly_at_the_last_attempt(background, caplog):
    case = background

    async def scenario():
        await allowed_background_card(case)
        receipt = ended(case.context.receipt)
        case.c.turns.failure = Problem(503, "BEHAVIOR_DEPENDENCY_UNAVAILABLE", "synthetic outage")
        report = NativeResultReport(case.client, Reader(receipt))
        with pytest.raises(ResultNoticePending):
            await report.report(receipt.request_id)
        assert await report.report(receipt.request_id, last=True) is None
        assert report.retry.retry_on == (ResultNoticePending,)

    asyncio.run(scenario())
    assert "NATIVE_HITL_RESULT_NOTICE_PENDING status=503" in caplog.text
    # Only the report's own lines: never the post-turn or usage alerts of the terminal notification task.
    assert "NATIVE_POST_TURN_UNKNOWN" not in caplog.text and "FA_NATIVE_USAGE_PENDING" not in caplog.text


@pytest.mark.parametrize("failure", ["store", 412, 429])
def test_a_store_read_error_a_conflict_or_throttling_is_reported_again_later(background, caplog, failure):
    case = background

    async def scenario():
        await allowed_background_card(case)
        receipt = ended(case.context.receipt)
        reader = Reader(receipt)
        if failure == "store":
            async def unreadable(_rid):
                raise OSError("synthetic store outage")

            reader.read = unreadable
        else:
            case.c.turns.failure = Problem(failure, "BEHAVIOR_DEPENDENCY_UNAVAILABLE", "synthetic")
        with pytest.raises(ResultNoticePending):
            await NativeResultReport(case.client, reader).report(receipt.request_id)

    asyncio.run(scenario())
    assert "NATIVE_HITL_RESULT_NOTICE_PENDING status=" + ("None" if failure == "store" else str(failure)) in caplog.text


def test_a_task_store_that_cannot_start_the_report_is_logged_and_never_fails_the_turn_end(background, caplog):
    case = background

    class Unreachable:
        async def start(self, **_):
            raise OSError("synthetic task store outage")

    report = NativeResultReport(case.client, Reader())
    report.task = Unreachable()
    asyncio.run(report.start(ended(case.context.receipt)))
    assert "NATIVE_HITL_RESULT_NOTICE_UNSTARTED" in caplog.text


def test_a_report_the_api_keeps_for_a_teams_reply_waits_without_sending(background):
    case = background

    async def scenario():
        await allowed_background_card(case)
        receipt = ended(case.context.receipt)
        case.c.turns.receipts[receipt.request_id] = receipt
        ResultNotices(case.c.records, case.c.partition).hold(
            receipt.request_id, "native-a", RELAY, "tr-" + "1" * 40, case.c.now)
        report = NativeResultReport(case.client, Reader(receipt))
        for _ in range(2):
            with pytest.raises(ResultNoticePending):
                await report.report(receipt.request_id)
        assert case.c.calls == []

    asyncio.run(scenario())


# notify_terminal: the report starts only after the turn's own steps, for a background turn that did not hand off.


class Started:
    def __init__(self, log):
        self.log, self.inputs = log, []

    async def start(self, *, task_id, input):
        self.log.append("result report")
        self.inputs.append((task_id, input))


def executor(case, log, *, report=True):
    async def on_terminal(receipt, reader):
        log.append("provider on_terminal")

    provider = SimpleNamespace(accepts=lambda grant: True, on_terminal=on_terminal, approved_skills=False)
    result_report = None
    if report:
        result_report = NativeResultReport(case.client, case.runtime)
        result_report.task = Started(log)
    return SimpleNamespace(reader=case.runtime, hitl_client=case.client, capability_providers=(provider,),
                           agent_tools=None, result_report=result_report)


def test_notify_terminal_starts_the_report_after_the_turn_close_and_every_provider(background, monkeypatch):
    case, log = background, []

    async def no_handoff(_reader, _receipt):
        return False

    monkeypatch.setattr(native_continuations, "has_handoff", no_handoff)
    ran = executor(case, log)
    original = case.client.write

    async def write(path, command):
        log.append(path)
        return await original(path, command)

    case.client.write = write

    async def scenario():
        receipt = ended(case.context.receipt)
        await NativeSdkExecutor.notify_terminal(ran, receipt)
        await NativeSdkExecutor.notify_terminal(ran, receipt)
        return receipt

    receipt = asyncio.run(scenario())
    assert log == ["/end", "provider on_terminal", "result report"] * 2
    # One task ID per turn, so the rerun finds the first one.
    assert len({task_id for task_id, _ in ran.result_report.task.inputs}) == 1
    assert ran.result_report.task.inputs[0][1] == receipt.request_id


@pytest.mark.parametrize("case_name", ["human_turn", "handed_off", "flag_off"])
def test_no_report_starts_for_a_human_turn_a_handed_off_turn_or_with_the_flag_off(hitl, tmp_path, monkeypatch,
                                                                                  case_name):
    case = setup_gate(hitl, tmp_path) if case_name == "human_turn" else routine_gate(hitl, tmp_path)
    log = []

    async def handoff(_reader, _receipt):
        return case_name == "handed_off"

    monkeypatch.setattr(native_continuations, "has_handoff", handoff)
    ran = executor(case, log, report=case_name != "flag_off")
    asyncio.run(NativeSdkExecutor.notify_terminal(ran, ended(case.context.receipt)))
    assert "result report" not in log
    assert [path for _, path, _ in case.client.observed if path == ROUTE] == []


def test_the_hosted_flag_is_an_agent_environment_flag():
    from shared_context.behavior_agent_versions import _ENVIRONMENT_FLAGS, _flag_value_invalid

    assert RESULT_NOTICE_ENV in _ENVIRONMENT_FLAGS
    assert _flag_value_invalid({RESULT_NOTICE_ENV: "true"}) and not _flag_value_invalid({RESULT_NOTICE_ENV: "1"})


# N18: a continuation's result is its root turn's, whether the card was on the root or on the continuation.


def continuation_of(original):
    rid = continuation_request_id(original.agent_id, original.conversation_id, original.request_id, 1)
    ref = NativeContinuation(continuation_of=original.request_id, root_request_id=original.request_id, attempt=1,
                             source_submit_digest=original.submit_digest, checkpoint_sha256="b" * 64)
    submitted = NativeContinuationSubmit(
        command=original.command.model_copy(update={"request_id": rid}), capture=original.capture,
        routine=original.routine, continuation=ref)
    return ended(NativeReceipt(
        state_profile=submitted.state_profile, agent_id=original.agent_id, conversation_id=original.conversation_id,
        hosted_session_id=original.hosted_session_id, request_id=rid, command=submitted.command,
        capture=submitted.capture, continuation=ref, routine=original.routine, submit_digest=submitted.sha256,
        capture_digest=submitted.capture.sha256, status="started", turn_number=2))


@pytest.mark.parametrize("held", [False, True])
def test_n18_a_continuation_reports_its_root_turns_card_and_shares_the_roots_one_result(background, monkeypatch, held):
    case = background

    async def scenario():
        await allowed_background_card(case)
        root = ended(case.context.receipt, "unknown")
        resumed = continuation_of(root)
        case.c.turns.receipts[resumed.request_id] = resumed

        async def chain(_reader, receipt):
            assert receipt == resumed
            return (root,)

        monkeypatch.setattr(native_continuations, "original_chain", chain)
        results = ResultNotices(case.c.records, case.c.partition)
        if held:
            # Teams allowed the root's card and still waits for the result as that message's reply.
            results.hold(root.request_id, "native-a", RELAY, "tr-" + "1" * 40, case.c.now)
        report = NativeResultReport(case.client, Reader(root, resumed))
        with pytest.raises(ResultNoticePending):
            await report.report(resumed.request_id)
        assert posts(case)[-1]["request_id"] == resumed.request_id
        row = results.load(root.request_id)[0]
        assert row.state == ("inline" if held else "sent")
        assert results.load(resumed.request_id) == (None, None)
        assert len(case.c.calls) == (0 if held else 1)
        if not held:
            assert await report.report(resumed.request_id) == "sent" and len(case.c.calls) == 1

    asyncio.run(scenario())


def test_n18_the_root_turns_hold_expires_into_one_send_for_the_continuation(background, monkeypatch):
    case = background

    async def scenario():
        await allowed_background_card(case)
        root = ended(case.context.receipt, "unknown")
        resumed = continuation_of(root)
        case.c.turns.receipts[resumed.request_id] = resumed

        async def chain(_reader, receipt):
            return (root,)

        monkeypatch.setattr(native_continuations, "original_chain", chain)
        results = ResultNotices(case.c.records, case.c.partition)
        results.hold(root.request_id, "native-a", RELAY, "tr-" + "1" * 40, case.c.now)
        report = NativeResultReport(case.client, Reader(root, resumed))
        case.c.now += timedelta(seconds=310)
        with pytest.raises(ResultNoticePending):
            await report.report(resumed.request_id)
        assert await report.report(resumed.request_id) == "sent"
        assert len(case.c.calls) == 1 and results.load(root.request_id)[0].via == "proactive"

    asyncio.run(scenario())


@pytest.mark.parametrize("flag,on", [(None, False), ("0", False), ("1", True)])
def test_only_flag_1_gives_the_hosted_runtime_a_result_report(tmp_path, monkeypatch, flag, on):
    from shared_context import native_sdk
    from shared_context.behavior_private_memory import STORE_ENV
    from shared_context.native_team_memory import TEAM_ENV
    from shared_context.sdk_pin import PINNED_RELEASE_TEXT
    from test_native_turns import IDENTITY

    home = tmp_path / "home"
    home.mkdir()
    runtime_path = tmp_path / "OFFLINE-not-executed"
    runtime_path.write_text("OFFLINE SDK boundary only", encoding="utf-8")
    for name in (STORE_ENV, TEAM_ENV, RESULT_NOTICE_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "FA_NATIVE_TURNS": "foundry-native-v3", "FA_SDK_RELEASE": PINNED_RELEASE_TEXT, "FA_NATIVE_HITL_ENABLED": "1",
        "FOUNDRY_HOSTING_ENVIRONMENT": "OFFLINE-platform", "AGENTSERVER_TASKS_BACKEND": "hosted",
        "HOME": str(home), "BEHAVIOR_ASSISTANT_RUNTIME_PATH": str(runtime_path),
        "FOUNDRY_PROJECT_ENDPOINT": "https://offline.services.ai.azure.com/api/projects/offline",
        "FOUNDRY_AGENT_NAME": "OFFLINE-agent", **({} if flag is None else {RESULT_NOTICE_ENV: flag}),
    }.items():
        monkeypatch.setenv(name, value)
    runtime = native_sdk.native_runtime_from_environment(SimpleNamespace(
        identity=IDENTITY, root=home / ".fa-assistant-v12",
        api=SimpleNamespace(api_url="https://api.invalid", audience="api://OFFLINE")))
    report = runtime.executor.result_report
    assert isinstance(report, NativeResultReport) if on else report is None
