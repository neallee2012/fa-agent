"""One long native conversation as a newer SDK build leaves it when its release is taken back.

``converse(..., "save")`` runs it: the runtime compacts it, a screenshot joins the history, and the last turn is left
waiting for a person. ``test_native_rollback_native.py`` goes on from the saved local State store on this build.

Writes ``fixtures/native-rollback-runtime-<runtime>/<lane>/state``; run from a tree of the newer build (its own ``src``
and ``tests``), with that build's SDK installed and its runtime:
    <venv>/Scripts/python.exe -X utf8 native_rollback_local.py <empty out dir> <copilot-runtime.exe> <lane>
"""
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace

FILLER = "The quick brown fox jumps over the lazy dog near river bank number {i}. "
SUMMARY = ("<overview>Offline summary.</overview>\n<history>1. The user sent MARK-TURN-1 and filler.</history>\n"
           "<checkpoint_title>Offline filler summary</checkpoint_title>")
URL = "https://offline-fixture.services.ai.azure.com/api/projects/offline/openai/v1"
SHOT, OPEN = "playwright-browser_take_screenshot", "playwright-browser_navigate"
# lane -> (provider, how the last turn waits). "manual": the older checkpoint profile, which compacts on resume only.
LANES = {"completions": (None, "approval"), "responses": ("openai-responses", "question"), "manual": (None, None)}


def long_path(path):
    return "\\\\?\\" + str(path) if os.name == "nt" else str(path)


def capture_for(lane):
    from shared_context.behavior_capabilities import CapabilityGrant
    from shared_context.behavior_instruction_models import InstructionModel
    from shared_context.behavior_native_turn_wire import NativeTurnCapture
    from shared_context.tool_catalog import StdioEntry
    from test_native_local_capabilities import with_grants

    server = str(Path(__file__).with_name("fake_playwright_stdio_server.py"))
    grant = CapabilityGrant(
        entry_id="playwright", entry_sha256="0" * 64, kind="mcp-hosted", tools=(OPEN, SHOT), vision=True,
        launch=StdioEntry(type="stdio", command=sys.executable, args=(server,), env=(("PYTHONPATH", "FIXED"),)))
    values = with_grants(browser=grant).model_dump(mode="json")
    model = InstructionModel(id="gpt-5.4-mini" if lane == "responses" else "gpt-4.1-mini", display_name="Offline",
                             supports_image_input=True, context_window_tokens=9000, max_prompt_tokens=8000,
                             max_output_tokens=512)
    values["model"], values["model_capacity"] = (model.model_dump(mode="json"),
                                                 model.capacity_snapshot().model_dump(mode="json"))
    values["template"]["settings"].update(
        model_provider=LANES[lane][0], model_capacity_profile="fa-model-capacity-v1", checkpoint_profile={
            "name": "manual-no-custom-v1" if lane == "manual" else "auto-no-custom-v1",
            "platform": {"win32": "win32-x64", "linux": "linux-x64"}[sys.platform],
            "provider": LANES[lane][0] or "openai-completions"})
    return NativeTurnCapture.model_validate_json(json.dumps(values))


def converse(monkeypatch, runtime_path, root, lane, phase):
    """One phase over ``root/state``. Returns (every turn's receipt by RID, model requests, each checkpoint)."""
    import httpx
    from starlette.testclient import TestClient
    from sdk_checkpoint_local import sse
    from shared_context import native_sdk
    from shared_context.behavior_hosted import create_host
    from shared_context.behavior_native_turn_wire import NativeSubmit
    from shared_context.native_checkpoint import conversation_store_name, open_durable_store, verify_checkpoint
    from shared_context.native_hitl_runtime import NativeHitlRuntime
    from shared_context.native_turns import NativeTurnRuntime
    from test_instruction_responses_native import response_bytes
    from test_native_resident import track_hitl
    from test_native_turn_wire import submit
    from test_native_turns import IDENTITY, Harness

    provider, wait = LANES[lane]
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", long_path(root / "state"))
    requests, waiting, now = [], [], {}

    async def nobody_answers(self, *_args):
        waiting.append(now["rid"])
        await asyncio.Event().wait()

    async def passed_on(self, packet, handler):
        return await handler(packet)

    track_hitl(monkeypatch, nobody_answers)
    monkeypatch.setattr(NativeHitlRuntime, "permission", nobody_answers)
    monkeypatch.setattr(NativeHitlRuntime, "invoke", passed_on)

    def model(request):
        body = json.loads(request.content)
        text = json.dumps(body.get("messages") or body["input"], ensure_ascii=False)
        compaction = "Please create a detailed summary of the conversation so far" in text
        first = now["rid"] not in {item["rid"] for item in requests if not item["compaction"]}
        requests.append({"rid": now["rid"], "compaction": compaction, "text": text})
        number, tool, arguments = len(requests), None, {}
        if not compaction and first and now["rid"] == "shot":
            tool = SHOT
        elif not compaction and now["rid"] == "open":
            tool, arguments = ((OPEN, {"url": "https://example.com"}) if wait == "approval"
                               else ("ask_user", {"question": "WHICH-ONE"}))
        reply = SUMMARY if compaction else f"REPLY-{phase}-{number}"
        tokens = len(text) // 4
        if provider is not None:
            raw = response_bytes(number, tool=tool, arguments=arguments, text=None if tool else reply).decode().replace(
                '"input_tokens": 21, "output_tokens": 13, "total_tokens": 34',
                f'"input_tokens": {tokens}, "output_tokens": 13, "total_tokens": {tokens + 13}')
            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  content=raw.encode())
        return sse(request, {"content": reply} if tool is None else {"tool_calls": [{
            "index": 0, "id": f"{phase}-{number}", "type": "function",
            "function": {"name": tool, "arguments": json.dumps(arguments)}}]}, number)

    executor = native_sdk.NativeSdkExecutor(
        root=root / "native", runtime_path=runtime_path, api_url="https://api.offline.invalid", model_url=URL,
        token_provider=lambda: "OFFLINE", model_transport=httpx.MockTransport(model),
        hitl_client=SimpleNamespace() if wait else None,
        capability_providers=native_sdk.native_capability_providers("https://api.offline.invalid", None))
    runtime = NativeTurnRuntime(IDENTITY, executor, preflight=executor.preflight)
    executor.reader = runtime
    capture, receipts, saved = capture_for(lane), {}, {}

    async def until(rid, done):
        async def poll():
            while not done(value := await runtime.read(rid)):
                await asyncio.sleep(0.02)
            return value
        return await asyncio.wait_for(poll(), timeout=60)

    def ended(receipt):
        return receipt.status in {"completed", "unknown", "busy_refused"}

    async def checkpoint(receipt):
        meta, _ = await runtime._meta(receipt.conversation_id)
        async with await open_durable_store(conversation_store_name(receipt.conversation_id), create=False) as store:
            ref = (await runtime._turn(store, receipt)).checkpoints[0]
            return ref, await verify_checkpoint(
                store, runtime._scope(meta), ref,
                checkpoint_profile=receipt.capture.template.settings.checkpoint_profile)

    with TestClient(create_host(SimpleNamespace(identity=IDENTITY), native_runtime=runtime)) as client:
        harness = Harness(runtime, SimpleNamespace(controls={}), client)

        def turn(rid, text, done=ended):
            now["rid"] = rid
            cid = next(iter(receipts.values())).conversation_id if receipts else None
            accepted = harness.invoke(NativeSubmit(command=submit(rid, cid, text=text).command, capture=capture))
            assert accepted.status_code == 202, accepted.text
            receipts[rid] = harness.call(until, rid, done)
            if receipts[rid].status == "completed":
                saved[rid] = harness.call(checkpoint, receipts[rid])
            return receipts[rid]

        def filler(n):  # the manual profile does not compact within a run, so its turns stay short
            return "".join(FILLER.format(i=n * 1000 + j) for j in range(60 if wait else 5))

        if phase == "resume":
            receipts["one"] = harness.call(until, "one", ended)
            if wait:
                receipts["open"] = harness.call(until, "open", ended)
            for n in range(1, 7):
                # The first stays short: compacting before its model call would drop the screenshot from the history.
                turn(f"after-{n}", f"MARK-AFTER-{n} " + (filler(100 + n) if n > 1 else ""))
        else:
            turn("one", "MARK-TURN-1 " + filler(1))
            n = 1
            while not any(item["compaction"] for item in requests) and n < 12:
                n += 1
                turn(f"more-{n}", filler(n))
            if wait:
                turn("shot", "MARK-SHOT")
                turn("open", "MARK-OPEN", lambda _receipt: bool(waiting))
                # A lost VM closes nothing: the state is what the turn had written while it waited.
                shutil.copytree(long_path(root / "state"), long_path(root / "kept"))
    return receipts, requests, saved


def main(out, runtime, lane):
    import pytest
    from test_native_auto_compaction import isolated

    work = Path(tempfile.mkdtemp(prefix="rb-")).resolve()
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("N1_NATIVE_WORKSPACE", str(work))
        root = isolated(monkeypatch, lane)
        receipts, requests, saved = converse(monkeypatch, runtime, root, lane, "save")
    assert any(item["compaction"] for item in requests)
    assert all(receipt.status == "completed" for rid, receipt in receipts.items() if rid != "open")
    kept = root / ("kept" if (root / "kept").exists() else "state")
    shutil.copytree(long_path(kept), long_path(out / lane / "state"))
    for file in (out / lane).rglob("*.json"):
        assert "Users" not in Path(long_path(file)).read_text(encoding="utf-8"), "the state names a home folder"
    ref = list(saved.values())[-1][0]
    print(json.dumps({"lane": lane, "ref": [ref.sdk_version, ref.runtime_version, ref.codec],
                      "turns": {rid: receipt.status for rid, receipt in receipts.items()}}))
    shutil.rmtree(long_path(work), ignore_errors=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3])
