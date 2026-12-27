"""This build goes on with long conversations SDK 2.0.16 saved. On a 1.0.34 build that is a release taken back; here
the same states are its own release's.

Each lane's ``fixtures/native-rollback-runtime-1.0.129/<lane>/state`` is real SDK 2.0.16 output written by
``native_rollback_local.py``: a compacted conversation with a screenshot, left while a person had not answered yet.
"""
import json
from pathlib import Path
import shutil

import pytest

from native_rollback_local import LANES, converse, long_path
from shared_context.sdk_pin import RUNTIME_VERSION, SDK_VERSION
from test_m2_copilot import runtime_path
from test_native_auto_compaction import isolated

SAVED = Path(__file__).parent / "fixtures" / "native-rollback-runtime-1.0.129"


@pytest.mark.parametrize("lane", LANES)
def test_a_conversation_the_next_sdk_saved_goes_on_after_the_release_is_taken_back(monkeypatch, runtime_path, lane):
    root = isolated(monkeypatch, "rb-" + lane)
    shutil.copytree(long_path(SAVED / lane / "state"), long_path(root / "state"))
    receipts, requests, saved = converse(monkeypatch, runtime_path, root, lane, "resume")
    wait = LANES[lane][1]
    if wait:  # nobody's answer is guessed and the step is not run again: its result is unknown
        assert (receipts["open"].status, receipts["open"].failure_code) == ("unknown", "NATIVE_RESULT_MISSING")
        assert "open" not in {request["rid"] for request in requests}
    after = [receipt for rid, receipt in receipts.items() if rid.startswith("after-")]
    assert [(receipt.status, receipt.failure_code) for receipt in after] == [("completed", None)] * 6
    assert {receipt.conversation_id for receipt in after} == {receipts["one"].conversation_id}
    first = next(request["text"] for request in requests if not request["compaction"])
    assert "Offline summary" in first and "MARK-AFTER-1" in first
    if wait:
        assert "MARK-SHOT" in first and "data:image/png;base64,iVBOR" in first
        # The older runtime compacts again on top of the compactions the newer one saved.
        assert any(request["compaction"] for request in requests)
    ref, state = saved["after-6"]
    assert (ref.sdk_version, ref.runtime_version) == (SDK_VERSION, RUNTIME_VERSION)
    kinds = [json.loads(line)["type"] for line in state.files["events.jsonl"].splitlines() if line.strip()]
    assert kinds.count("session.compaction_complete") >= 1
