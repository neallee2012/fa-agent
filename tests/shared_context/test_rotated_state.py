"""A conversation whose event log the runtime rotated is read, continued and saved; offline, so CI runs it.

``fixtures/rotated-runtime-1.0.129/state.json`` is the state ``test_native_rotated_state_native`` saved after its last
rotation (completions lane, filler text only), with its random ids replaced by counted ones.
"""
import asyncio
import json
from pathlib import Path

import pytest

from shared_context.backup_models import MAX_BACKUP_BYTES
from shared_context.behavior_sdk_files import LARGE_RESULT_RESERVE_BYTES, SdkSessionFiles
from shared_context.behavior_sdk_state import AUTO_PROFILE, MAX_STATE_BYTES, CheckpointProfile, SdkState, local_platform
from shared_context.errors import Problem
from shared_context.native_user_images import require_state_room

ROTATED = (Path(__file__).parent / "fixtures" / "rotated-runtime-1.0.129" / "state.json").read_bytes()
LOG = "/session-state/events.jsonl"


def events():
    return [json.loads(line) for line in json.loads(ROTATED)["files"]["events.jsonl"].splitlines()]


def state(log):
    value = json.loads(ROTATED)
    value["files"]["events.jsonl"] = "".join(json.dumps(event) + "\n" for event in log)
    return SdkState.model_validate_json(json.dumps(value))


def restored(saved):
    profile = CheckpointProfile(name=AUTO_PROFILE, platform=local_platform())
    return SdkSessionFiles(saved.sdk_session_id, saved, checkpoint_profile=profile)


def summaries(log):
    return [event for event in log if event["type"] == "session.compaction_complete"]


def test_a_rotated_state_is_continued_and_saved():
    saved = SdkState.model_validate_json(ROTATED)
    assert not summaries(events())[0]["data"]["summaryContent"].strip()
    files = restored(saved)
    asyncio.run(files.append_file(LOG, json.dumps({**events()[-1], "id": "next"}) + "\n"))
    assert files.snapshot().files["events.jsonl"].startswith(saved.files["events.jsonl"])


def fail(log, number):
    """That pair as rotation (runtime 1.0.129) copies a failed one that a later compaction replaced."""
    data = summaries(log)[number]["data"]
    summaries(log)[number]["data"] = {
        "success": False, "trigger": data["trigger"], "compactionAttemptId": data["compactionAttemptId"]}


def test_a_replaced_failure_among_the_rotation_copies_is_saved():
    log = events()
    fail(log, 0)
    assert restored(state(log)).snapshot().files["events.jsonl"].count('"success": false') == 1


def fail_the_newest(log):
    fail(log, -1)


def fail_another_attempt(log):
    fail(log, 0)
    summaries(log)[0]["data"]["compactionAttemptId"] = "another"


def fail_outside_the_copies(log):
    fail(log, 0)
    blank_outside_the_copies(log)


def unknown_link(log):
    log[0]["data"]["version"] = 2


def blank_the_newest(log):
    summaries(log)[-1]["data"]["summaryContent"] = " "


def blank_outside_the_copies(log):
    del summaries(log)[0]["checkpoint"]


def no_link(log):
    del log[0]


def unknown_mark(log):
    summaries(log)[0]["checkpoint"] = False


def failed_copy(log):
    summaries(log)[0]["data"]["success"] = False


@pytest.mark.parametrize("change,code", [
    (blank_the_newest, "SDK_STATE_SOURCE_UNVERIFIED"), (blank_outside_the_copies, "SDK_STATE_SOURCE_UNVERIFIED"),
    (no_link, "SDK_STATE_SOURCE_UNVERIFIED"), (unknown_mark, "SDK_STATE_UNSUPPORTED_FORMAT"),
    (failed_copy, "SDK_STATE_SOURCE_UNVERIFIED"), (fail_the_newest, "SDK_STATE_SOURCE_UNVERIFIED"),
    (fail_another_attempt, "SDK_STATE_SOURCE_UNVERIFIED"), (fail_outside_the_copies, "SDK_STATE_SOURCE_UNVERIFIED"),
    (unknown_link, "SDK_STATE_UNSUPPORTED_FORMAT")])
def test_only_a_replaced_pair_among_the_rotation_copies_may_be_a_stub(change, code):
    log = events()
    change(log)
    files = restored(state(log))
    with pytest.raises(Problem) as refused:
        files.snapshot()
    assert refused.value.body["error"]["code"] == code


def grown(size):
    log = events()
    log.append({**log[-1], "id": "large", "type": "user.message", "data": {"content": "x" * size}})
    return state(log)


def test_a_turn_writes_what_every_release_reads_unless_the_saved_state_is_already_larger():
    small, large = restored(SdkState.model_validate_json(ROTATED)), restored(grown(MAX_BACKUP_BYTES))
    assert (small.bound, large.bound) == (MAX_BACKUP_BYTES, MAX_STATE_BYTES)
    assert large.reserve_large_result("shot") == "reserved"
    assert len(large.snapshot().encoded()) > MAX_BACKUP_BYTES
    require_state_room(MAX_BACKUP_BYTES + 1, [LARGE_RESULT_RESERVE_BYTES], large.bound)
    with pytest.raises(ValueError):
        asyncio.run(small.append_file(LOG, "x" * MAX_BACKUP_BYTES))
    assert small.full
    with pytest.raises(ValueError):
        grown(MAX_STATE_BYTES)
