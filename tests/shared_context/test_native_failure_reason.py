"""One public cause for a turn that ended without its answer: Teams, FA's own messages and the workbench share it."""
from types import SimpleNamespace

import pytest

from shared_context.native_failure_reason import failure_reason, provider_refusal_text
from shared_context.native_result_notice import OPENING_BYTES, alert_text, routine_text, undone_first
from shared_context.native_teams_relay import RelayReply, ended_reply

LIMITED = "Model provider refused: status=429 code=rate_limit_exceeded"


def step(summary, kind="error"):
    return SimpleNamespace(kind=kind, summary=summary)


def ended(code, status="unknown"):
    return SimpleNamespace(status=status, failure_code=code, environment_notice=None, conversation_id="cid",
                           request_id="rid", capture=SimpleNamespace(model=SimpleNamespace(id="gpt-x")))


@pytest.mark.parametrize("summary,text", [
    (LIMITED, "目前限流"),
    ("Model provider refused: status=400 code=unsupported_parameter param=reasoning.effort", "不支援 reasoning.effort"),
    ("Model provider refused: status=400 code=unsupported_value param=text", "不支援 text 的這個值"),
    ("Model provider refused: status=403 code=forbidden", "HTTP 403，forbidden"),
    ("Model provider refused: status=401", "HTTP 401"),
    ("Model provider refused: status=400 code=<b>", None), ("SDK reported an unresolved error", None), (None, None)])
def test_a_provider_refusal_is_told_from_its_fixed_public_step(summary, text):
    assert provider_refusal_text(summary) == text


@pytest.mark.parametrize("code,steps,reason", [
    ("NATIVE_TURN_UNKNOWN", [step(LIMITED), step("done", "stage")], "模型服務拒絕了這次請求（gpt-x：目前限流）"),
    ("NATIVE_MODEL_REFUSED", [], "模型服務拒絕了這次請求（gpt-x）"),
    ("NATIVE_TURN_UNKNOWN", [step("MODEL_CALL_LIMIT_REACHED")], "這一輪呼叫模型的次數到了上限"),
    ("NATIVE_TURN_TIMEOUT", [], "這一輪超過時間上限"),
    ("NATIVE_TURN_CANCELLED", [step(LIMITED)], "你停止了這一輪"),  # its own code says more than an earlier step
    ("SDK_STATE_INCOMPLETE", [step("whatever")], "系統沒有記到主因（細節在工作台那則訊息的「詳細」）")])
def test_the_cause_comes_from_the_code_or_the_last_error_or_says_there_is_none(code, steps, reason):
    assert failure_reason(ended(code), steps) == reason


def test_only_a_turn_without_its_answer_has_a_cause():
    assert failure_reason(ended(None, "completed")) is None and failure_reason(ended("X", "busy_refused")) is None


def test_every_message_about_the_turn_says_the_same_cause_and_the_relay_gets_no_new_field():
    from datetime import datetime, timezone

    gateway = SimpleNamespace(read=lambda owner, command: (
        SimpleNamespace(progress=SimpleNamespace(events=[step(LIMITED)])), None))
    reply, cause = ended_reply(gateway, None, ended("NATIVE_TURN_UNKNOWN")), "原因：模型服務拒絕了這次請求（gpt-x：目前限流）。"
    occurrence = SimpleNamespace(scheduled_for=datetime(2026, 12, 26, tzinfo=timezone.utc), time_zone="Asia/Taipei")
    assert cause in reply.text and "reason" not in reply.model_dump(mode="json")
    assert cause in alert_text({"alertRule": "cpu"}, "Fired", reply, "")[0]
    assert cause in alert_text({"alertRule": "cpu"}, "Fired", reply, "", after="我會再查。")[0]
    assert cause in routine_text(occurrence, "日報", reply, "")[0]


@pytest.mark.parametrize("receipt,cause", [
    (ended("NATIVE_MODEL_OUTPUT_LIMIT"), "原因：寫回覆時停不下來，被系統停掉。"),
    (SimpleNamespace(status="unknown", environment_notice=SimpleNamespace(kind="earlier_version_unfinished")),
     "原因：這則是較早的版本接下的，目前環境無法接續。")])
def test_a_reply_with_its_own_fixed_text_still_gives_fas_messages_the_cause(receipt, cause):
    from datetime import datetime, timezone

    reply = ended_reply(None, None, receipt)
    occurrence = SimpleNamespace(scheduled_for=datetime(2026, 12, 26, tzinfo=timezone.utc), time_zone="Asia/Taipei")
    assert cause in routine_text(occurrence, "日報", reply, "")[0]
    assert cause in alert_text({"alertRule": "cpu"}, "Fired", reply, "", after="我會再查。")[0]


def test_why_a_long_reply_is_not_done_is_never_cut_away():
    outcome = SimpleNamespace(status="not_done", summary="來源回 HTTP 402，額度用完了。")
    long = RelayReply(state="done", text="查到的內容。\n\n" * 400 + outcome.summary)
    assert outcome.summary in alert_text({"alertRule": "cpu"}, "Fired", undone_first(outcome, long), "")[0]
    for size in range(OPENING_BYTES // 2 - 20, OPENING_BYTES // 2 + 1):  # just fits before its own opening line
        edge = RelayReply(state="done", text="字" * (size - len(outcome.summary) - 2) + "\n\n" + outcome.summary)
        assert outcome.summary in alert_text({"alertRule": "cpu"}, "Fired", undone_first(outcome, edge), "")[0]
    short = RelayReply(state="done", text="查到的內容。\n\n" + outcome.summary)
    assert undone_first(outcome, short).text.count(outcome.summary) == 1
