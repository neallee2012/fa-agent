"""Reading a conversation whose event log the runtime rotated (``COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES``, with the
preview ``max_images_retained``). Nothing here turns either on in FA: ``rotating`` stands in for the release that will.

Real pinned SDK / runtime through the public N1 host; model transport is offline. ``test_rotated_state.py`` checks the
same shape on CI from ``fixtures/rotated-runtime-1.0.129``, a state this case saved.
"""
import json
import re
import sys

import pytest

from shared_context import behavior_sdk_compaction, m2_copilot
from shared_context.behavior_sdk_files import SdkSessionFiles
import test_native_auto_compaction
from test_m2_copilot import runtime_path
from test_native_auto_compaction import (
    AUTO, FILLER, provider_double, responses_provider_double, run_turns, small_capture)
from test_native_turns import local_env

ROTATION_BYTES = 60_000
WRITTEN, TURNS = 11, 14  # the rotation in turn 11 is the first to blank a summary that later compactions replaced


def rotating(monkeypatch, on):
    """While ``on`` holds, a turn runs as the later release's would: archived logs stay readable for the runtime and are
    not saved, and the save does not expect the predecessor's events at the start of a log that was replaced."""
    runtime_env, bind = m2_copilot._runtime_env, m2_copilot._bind_turn_callbacks
    inherited = behavior_sdk_compaction.validate_inherited
    rename, read, exists = SdkSessionFiles.rename, SdkSessionFiles.read_file, SdkSessionFiles.exists
    archives = {}

    async def renamed(self, src, dest):
        await rename(self, src, dest)
        name = dest.rsplit("/", 1)[-1]
        if re.fullmatch(r"events\.\d+\.jsonl", name):
            archives[id(self), dest] = self.files.pop(name)

    async def read_file(self, path):
        found = archives.get((id(self), path))
        return await read(self, path) if found is None else found

    async def is_there(self, path):
        return (id(self), path) in archives or await exists(self, path)

    def environment(prepared):
        extra = {"COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES": str(ROTATION_BYTES)} if on else {}
        return {**runtime_env(prepared), **extra}

    def callbacks(options, *rest):
        bind(options, *rest)
        if on:
            options["state"]["max_images_retained"] = 3

    monkeypatch.setattr(SdkSessionFiles, "rename", renamed)
    monkeypatch.setattr(SdkSessionFiles, "read_file", read_file)
    monkeypatch.setattr(SdkSessionFiles, "exists", is_there)
    monkeypatch.setattr(m2_copilot, "_runtime_env", environment)
    monkeypatch.setattr(m2_copilot, "_bind_turn_callbacks", callbacks)
    monkeypatch.setattr(behavior_sdk_compaction, "validate_inherited",
                        lambda events, previous: {} if on else inherited(events, previous))


@pytest.mark.parametrize("model_provider", [None, "openai-responses"], ids=["completions", "responses"])
def test_a_rotated_conversation_goes_on_without_rotation(local_env, monkeypatch, runtime_path, model_provider):
    on = [True]
    rotating(monkeypatch, on)
    selected = small_capture({**AUTO, "provider": model_provider or "openai-completions"}, prompt=20000,
                             model_provider=model_provider)

    def captures():
        for number in range(1, TURNS + 1):
            if number > WRITTEN:
                on.clear()
            yield selected

    requests, receipts, saved, _ = run_turns(
        monkeypatch, runtime_path, "rotated-" + (model_provider or "completions"), captures(), paragraphs=100,
        cold_from=WRITTEN + 1, provider=responses_provider_double if model_provider else provider_double)
    assert [status for status, _, _ in receipts] == ["completed"] * TURNS, receipts

    logs = [[json.loads(line) for line in state.files["events.jsonl"].splitlines()] for _, state in saved]
    rotated = logs[WRITTEN - 1]
    assert rotated[0]["type"] == "session.journal_link"
    copied = [event["type"] for event in rotated if event.get("checkpoint") is True]
    assert copied == [event["type"] for event in rotated[1:len(copied) + 1]], "the copies are one block after the link"
    assert [event["data"]["summaryContent"].strip() == "" for event in rotated
            if event["type"] == "session.compaction_complete"][0], "no replaced summary was blanked"
    # The runtime resumed from the new log alone: it appended to it and still knew the summary.
    assert logs[-1][:len(rotated)] == rotated and len(logs[-1]) > len(rotated)
    first = next(request["text"] for request in requests if request["turn"] == WRITTEN + 1)
    assert "Offline summary" in first
    assert any(request["compaction"] for request in requests if request["turn"] > WRITTEN)


def test_a_replaced_failed_compaction_does_not_stop_the_conversation(local_env, monkeypatch, runtime_path):
    """Turns 2 and 3 are too long to summarize; a rotation after a later compaction cuts the failed pair to a stub."""
    on, last, total = [True], 10, 12
    rotating(monkeypatch, on)
    monkeypatch.setattr(sys.modules[__name__], "ROTATION_BYTES", 25_000)
    selected = small_capture(AUTO, prompt=4300)

    def captures():
        for number in range(1, total + 1):
            monkeypatch.setattr(test_native_auto_compaction, "FILLER", FILLER + "x " * (5 if number in (2, 3) else 0))
            if number > last:
                on.clear()
            yield selected

    _, receipts, saved, _ = run_turns(monkeypatch, runtime_path, "rotated-failure", captures(), cold_from=last + 1)
    assert [status for status, _, _ in receipts] == ["completed"] * total, receipts
    rotated = [json.loads(line) for line in saved[last - 1][1].files["events.jsonl"].splitlines()]
    failures = [event["data"].keys() for event in rotated if event["type"] == "session.compaction_complete"
                and event["data"]["success"] is False]
    assert failures == [{"success", "trigger", "compactionAttemptId"}], "no failed pair was cut to a stub"
    assert len(saved) == total, "a turn's state was not saved"
