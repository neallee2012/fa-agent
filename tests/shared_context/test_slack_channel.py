"""The owner mentions the Agent in a channel others read: the turn's own result goes into that thread, everything else
to the owner's direct messages. Slack, Hosted and the HITL service are fakes."""

import httpx
import pytest

from instruction_flow_helpers import instruction_models
from slack_helpers import CHANNEL, DM, slack_case, untitled
from shared_context.native_hitl_wire import CARD_NOTICE_ENV
from shared_context.native_teams_relay import Chat
from shared_context.slack_api import SlackError
from shared_context.slack_entry import CHANNEL_NOTE, PROGRESS, TEXT, slack_key
from test_conversation_transfer_startup import synthetic_standing_v1
from test_m3_auth import jwk_client, signing_key
from test_native_responses_api import responses_api
from test_native_teams_relay import complete, relay, submits
from test_native_turn_api import native_api
from test_slack_entry import items, only_rid

@pytest.fixture
def slack(relay, signing_key):
    case = slack_case(relay, signing_key)
    case.link()
    return case


def private(slack):
    """What was posted to the owner's direct messages after linking, without the assistant's name."""
    return [{name: untitled(value) if name in {"text", "markdown_text"} else value for name, value in post.items()}
            for post in slack.fake.of("chat.postMessage") if post["channel"] == DM]


def test_a_mentions_result_stands_in_the_channels_thread_alone(slack):
    slack.mention("VM 為什麼關機？")
    slack.tick()
    turn = slack.env.case.remote.records[only_rid(slack)]
    assert turn.command.content == "VM 為什麼關機？" + CHANNEL_NOTE
    assert slack.fake.of("reactions.add")[0]["channel"] == CHANNEL
    complete(slack.env, turn.request_id, "有人手動關的。<!channel> <@U0BOSS>")
    slack.tick()
    slack.tick()
    [result] = [post for post in slack.fake.of("chat.postMessage") if "markdown_text" in post]
    assert (result["channel"], result["thread_ts"]) == (CHANNEL, "1700000000.000100")
    assert "有人手動關的。" in result["markdown_text"]
    assert "<!" not in result["markdown_text"] and "<@" not in result["markdown_text"]
    assert slack.fake.seen_in(CHANNEL)[-1] == PROGRESS["done"] and not private(slack) and not items(slack)


def test_only_the_channels_own_turns_are_shared_there(slack):
    slack.message("整理我的信")
    slack.tick()
    mail = only_rid(slack)
    slack.relay.hitl.card("a" * 64, mail, arguments={"script": "SECRET-STEP"})
    slack.tick()
    slack.mention("現在狀況？")  # waits behind the private turn, whose card is shown again
    for _ in range(3):
        slack.tick()
    allow = next(button for button in reversed(slack.fake.buttons()) if button[2] == "fa_allow_once")
    # Pressed in the channel thread's own thread: the private turn's result is the reply to a press that belongs there.
    slack.press(allow, thread=private(slack)[-1]["thread_ts"])
    slack.tick()
    complete(slack.env, mail, "SECRET-MAIL")
    for _ in range(3):
        slack.tick()
    # The fake Hosted keeps one text for every turn, so what is shared is watched before the mention's turn ends.
    assert any("SECRET-STEP" in text for text in slack.fake.said())
    assert any("SECRET-MAIL" in text for text in slack.fake.said())
    assert not any("SECRET" in text for text in slack.fake.seen_in(CHANNEL))
    for rid in list(slack.env.case.remote.records):
        if rid != mail:
            complete(slack.env, rid, "一切正常。")
    for _ in range(3):
        slack.tick(70)
    assert slack.fake.seen_in(CHANNEL).count("一切正常。") == 1


def test_a_follow_up_in_the_direct_messages_stays_there(slack):
    slack.mention("重開 VM")
    slack.tick()
    turn = only_rid(slack)
    slack.relay.hitl.card("a" * 64, turn, arguments={"script": "reboot"})
    slack.tick()
    thread = private(slack)[-1]["thread_ts"]
    slack.press(next(button for button in slack.fake.buttons() if button[2] == "fa_allow_once"), thread=thread)
    slack.tick()
    complete(slack.env, turn, "好。")
    slack.tick()
    before = slack.fake.seen_in(CHANNEL)
    assert before[-1] == PROGRESS["done"] and before.count("好。") == 1
    slack.message("只跟我說", thread_ts=thread)
    slack.tick()
    later = slack.env.case.remote.records[only_rid(slack)]
    assert (later.command.content, later.conversation_id) == ("只跟我說", slack.env.case.remote.records[turn].conversation_id)
    complete(slack.env, later.request_id, "好。")
    slack.tick()
    assert slack.fake.seen_in(CHANNEL) == before and private(slack)[-1]["thread_ts"] == thread


def test_an_approved_steps_result_is_shared_wherever_it_was_approved(slack):
    slack.mention("重開 VM")
    slack.tick()
    turn = only_rid(slack)
    slack.relay.hitl.card("a" * 64, turn, arguments={"script": "reboot"})
    slack.tick()
    assert slack.fake.seen_in(CHANNEL) == [PROGRESS["running"], PROGRESS["needs_approval"]]
    slack.press(next(button for button in slack.fake.buttons() if button[2] == "fa_allow_once"))  # outside the thread
    slack.tick()
    complete(slack.env, turn, "VM 已重開。")
    slack.tick()
    assert slack.fake.seen_in(CHANNEL)[2:] == ["VM 已重開。", PROGRESS["done"]]
    assert "VM 已重開。" in [post.get("markdown_text") for post in private(slack)]


def test_a_result_that_comes_with_a_private_reply_is_shared_without_it(slack):
    slack.mention("重開 VM")
    slack.tick()
    turn = only_rid(slack)
    slack.relay.hitl.card("a" * 64, turn, arguments={"script": "reboot"})
    slack.tick()
    complete(slack.env, turn, "VM 已重開。")  # approved in the workbench, so no press here brings the result
    slack.tick(301)  # until then the turn counts as the mention's to answer
    slack.message("今天的待辦？")
    slack.tick()
    complete(slack.env, only_rid(slack), "VM 已重開。")  # the fake Hosted keeps one text for every turn
    slack.fake.calls.clear()
    slack.tick()
    [composed] = private(slack)
    assert composed["markdown_text"].count("VM 已重開。") == 2 and "thread_ts" not in composed
    assert slack.fake.seen_in(CHANNEL) == ["VM 已重開。", PROGRESS["done"]]


def test_a_result_cut_off_in_the_channel_goes_on_where_it_stopped(slack):
    slack.mention("寫長一點")
    slack.tick()
    lines = [f"{index:03}" + "字" * 100 for index in range(200)]
    complete(slack.env, only_rid(slack), "\n".join(lines))
    api = slack.entry.api
    real, tried = api.post, []

    def second_part_fails(channel, *args, **fields):
        tried.append(channel)
        if len(tried) == 2:
            raise SlackError("internal_error", True)
        return real(channel, *args, **fields)

    api.post = second_part_fails
    for _ in range(4):
        slack.tick(70)
    parts = [post["markdown_text"] for post in slack.fake.of("chat.postMessage") if "markdown_text" in post]
    assert tried == [CHANNEL] * 3 and "\n".join(parts).split("\n") == lines and not items(slack)


def test_what_the_assistant_is_told_beside_a_mention_is_no_part_of_a_command_or_an_answer(slack, monkeypatch):
    slack.mention("停用排程")
    slack.tick()
    assert not slack.env.case.remote.records and not items(slack)
    typed = []
    slack.entry.relay.card_notice = True
    monkeypatch.setattr(slack.entry.relay, "_typed_answer", lambda *args: typed.append(args[7]))
    slack.mention("2", ts="1700000000.000200")
    slack.tick()
    assert typed == ["2"] and slack.env.case.remote.records[only_rid(slack)].command.content == "2" + CHANNEL_NOTE


def test_two_mentions_in_one_thread_each_have_their_progress_and_result(slack):
    slack.mention("第一件")
    slack.tick()
    first = only_rid(slack)
    slack.mention("第二件", ts="1700000000.000200", thread_ts="1700000000.000100")
    slack.tick()
    complete(slack.env, first, "好。")
    slack.tick()
    told = [post for post in slack.fake.of("chat.update") if post["channel"] == CHANNEL]
    assert [(post["ts"], untitled(post["text"])) for post in told] == [("1800000000.000001", PROGRESS["done"])]
    assert slack.fake.seen_in(CHANNEL).count("好。") == 1
    slack.tick()
    second = only_rid(slack)
    assert second != first
    complete(slack.env, second, "好。")
    slack.tick()
    assert slack.fake.seen_in(CHANNEL).count("好。") == 2
    assert len([post for post in slack.fake.of("chat.update") if untitled(post["text"]) == PROGRESS["done"]]) == 2


def test_the_channel_is_told_when_a_mention_was_not_started_or_given_up(slack):
    slack.env.state["response_failure"] = 409  # as test_native_teams_relay ``holding``: the turn runs and holds the next
    slack.mention("重開 VM")
    slack.tick()
    slack.env.state.update(response_failure=None, holder=only_rid(slack))
    slack.relay.hitl.card("a" * 64, only_rid(slack), arguments={"script": "reboot"})
    slack.tick()
    slack.mention("好了嗎？", ts="1700000000.000200", thread_ts="1700000000.000100")
    slack.tick()
    assert len(slack.env.case.remote.records) == 1 and slack.fake.seen_in(CHANNEL)[-1] == PROGRESS["held"]
    slack.mention("另一件", ts="1700000000.000300")
    slack.tick()
    slack.owner({"action": "unlink"})
    slack.tick()
    assert slack.fake.seen_in(CHANNEL)[-1] == PROGRESS["ended"] and not items(slack)


def test_a_colleague_in_a_channel_starts_nothing(slack):
    slack.mention("把 VM 關掉", user="U0OTHER")
    assert [(one["user"], one["text"]) for one in slack.fake.of("chat.postEphemeral")] == [
        ("U0OTHER", TEXT["channel_stranger"])]
    slack.tick()
    assert not items(slack) and not submits(slack.env) and not slack.fake.seen_in(CHANNEL)


def test_a_channel_thread_is_one_conversation(slack):
    slack.message("你好")
    slack.tick()
    first = slack.env.case.remote.records[only_rid(slack)]
    complete(slack.env, first.request_id, "你好。")
    slack.tick()
    said = []
    for thread in ({}, {"thread_ts": "1700000000.000200"}):
        slack.mention("看一下 VM", ts=f"1700000000.000{2 + len(said)}00", **thread)
        slack.tick()
        said.append(slack.env.case.remote.records[only_rid(slack)])
        complete(slack.env, said[-1].request_id, "好。")
        slack.tick()
    assert said[0].conversation_id == said[1].conversation_id != first.conversation_id


def test_a_channel_thread_and_a_private_conversation_never_continue_each_other(relay, signing_key):
    slack = slack_case(relay, signing_key, {CARD_NOTICE_ENV: "1"})
    slack.link()
    slack.message("看一下 VM")
    slack.tick()
    private = slack.env.case.remote.records[only_rid(slack)]
    complete(slack.env, private.request_id, "好。")
    slack.tick()
    slack.mention("現在狀況？")
    slack.tick()
    [item] = items(slack)
    room = slack.env.case.remote.records[only_rid(slack)]
    complete(slack.env, room.request_id, "好。")
    slack.tick()
    # What answering the private conversation's question in this thread's direct messages leaves behind.
    [(partition, _)] = [key for key in relay.records.data if key[1].startswith("si-")]
    chat = Chat.in_partition(relay.records, partition, slack.agent, slack_key(slack.agent), item["chat"])
    chat.follow(private.conversation_id, relay.now[0] + 3600)
    assert chat.followed()[0] == private.conversation_id != room.conversation_id
    slack.mention("再看一次", ts="1700000000.000200", thread_ts="1700000000.000100")
    slack.tick()
    again = slack.env.case.remote.records[only_rid(slack)]
    assert (again.command.content, again.conversation_id) == ("再看一次" + CHANNEL_NOTE, room.conversation_id)
    complete(slack.env, again.request_id, "好。")
    slack.tick()
    # What a background result of the channel's thread leaves behind in the owner's direct messages.
    workspace = item["chat"].split(":")[1]
    direct = Chat.in_partition(relay.records, partition, slack.agent, slack_key(slack.agent), f"slack:{workspace}:{DM}")
    direct.follow(room.conversation_id, relay.now[0] + 3600)
    slack.message("整理我的信")
    slack.tick()
    assert slack.env.case.remote.records[only_rid(slack)].conversation_id == private.conversation_id


def test_a_channel_the_agent_cannot_write_to_still_gets_the_owner_an_answer(slack):
    refused = httpx.Response(200, json={"ok": False, "error": "not_in_channel"})
    real = slack.entry.api.post
    slack.entry.api.post = lambda channel, *args, **fields: (
        slack.entry.api.call("chat.none") if channel == CHANNEL else real(channel, *args, **fields))
    slack.fake.fail = [("chat.none", refused)] * 3
    slack.mention("狀況？")
    slack.tick()
    complete(slack.env, only_rid(slack), "正常。")
    slack.tick()
    told = private(slack)
    assert "正常。" in [post.get("markdown_text") for post in told] and told[-1]["text"] == TEXT["unshared"]
    assert not slack.fake.seen_in(CHANNEL) and not items(slack)
