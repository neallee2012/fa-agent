"""A linked owner talks to the Agent in Slack: one turn per message, its reply, approval and question buttons, and what
a retry, a lost post or a new process does to them. Slack, Hosted and the HITL service are fakes."""

import json

import httpx
import pytest

from instruction_flow_helpers import instruction_models
from slack_helpers import USER, slack_case
from shared_context.native_hitl_wire import CARD_NOTICE_ENV
from shared_context.slack_api import SlackError
from shared_context.slack_entry import SlackEntry, section_text
from test_conversation_transfer_startup import synthetic_standing_v1
from test_m3_auth import jwk_client, signing_key
from test_native_responses_api import responses_api
from test_native_teams_relay import complete, relay, submits
from test_native_turn_api import native_api


@pytest.fixture
def slack(relay, signing_key):
    case = slack_case(relay, signing_key)
    case.link()
    return case


def only_rid(slack):
    return list(slack.env.case.remote.records)[-1]


def items(slack):
    return [item for (_, key), row in slack.relay.records.data.items() if key.startswith("si-")
            for item in row.payload["items"]]


def restarted(slack):
    """Another API process on the same rows."""
    old = slack.entry
    slack.entry = SlackEntry(old.composition, old.records, old.links, old.relay, old.workbench, clock=old.clock)
    slack.entry.api = old.api
    return slack


def test_a_message_is_saved_before_the_200_then_answered_once(slack):
    assert slack.message("今天的 &lt;待辦&gt; <https://example.test/a|這頁>？", ts="1.5").status_code == 200
    assert len(items(slack)) == 1 and not slack.fake.calls and not submits(slack.env)
    slack.tick()
    assert slack.env.case.remote.records[only_rid(slack)].command.content == "今天的 <待辦> 這頁 (https://example.test/a)？"
    assert slack.fake.of("reactions.add") == [{"channel": "D0OWNER", "timestamp": "1.5", "name": "eyes"}]
    slack.tick()
    assert not slack.fake.said()
    complete(slack.env, only_rid(slack), "三件事：\n\n- **一**")
    slack.tick()
    assert slack.fake.of("chat.postMessage") == [{
        "channel": "D0OWNER", "unfurl_links": "false", "unfurl_media": "false",
        "metadata": json.dumps({"event_type": "fa_assistant", "event_payload": {"agent_id": slack.agent}}),
        "markdown_text": "【checksum-1】\n\n三件事：\n\n- **一**"}]
    slack.message("今天的 &lt;待辦&gt; <https://example.test/a|這頁>？", ts="1.5")  # Slack's late retry
    for _ in range(3):
        slack.tick(70)
    assert len(slack.fake.said()) == len(submits(slack.env)) == 1 and not items(slack)


def test_the_next_message_continues_the_conversation_until_a_new_one_is_asked_for(slack):
    for text in ("第一則", "第二則", "新對話", "第三則"):
        slack.message(text)
        slack.tick()
        if text != "新對話":
            complete(slack.env, only_rid(slack), text + "的回覆")
            slack.tick()
    assert slack.fake.said() == ["第一則的回覆", "第二則的回覆", "已開新對話，下一則訊息會從新的對話開始；先前的對話留在工作台。",
                                 "第三則的回覆"]
    first, second, third = (record.conversation_id for record in slack.env.case.remote.records.values())
    assert first == second != third


def test_a_new_process_goes_on_with_what_the_last_one_saved(slack):
    slack.message("今天的待辦？")
    restarted(slack).tick()
    complete(slack.env, only_rid(slack), "三件事。")
    restarted(slack).tick()
    assert slack.fake.said() == ["三件事。"] and len(submits(slack.env)) == 1


def test_a_reply_cut_off_while_it_was_posted_goes_out_again_and_is_never_run_again(slack):
    slack.message("今天的待辦？")
    slack.tick()
    complete(slack.env, only_rid(slack), "三件事。")
    slack.fake.fail = [("chat.postMessage", KeyboardInterrupt())]  # the process dies in the post
    with pytest.raises(KeyboardInterrupt):
        slack.tick()
    restarted(slack).tick()
    assert not slack.fake.said()[1:]  # another process may still be posting it
    slack.tick(200)
    assert slack.fake.said() == ["三件事。"] * 2 and len(submits(slack.env)) == 1 and not items(slack)


def test_slack_refusing_or_slowing_a_post_loses_no_reply(slack):
    slack.message("今天的待辦？")
    slack.tick()
    complete(slack.env, only_rid(slack), "三件事。")
    slack.fake.fail = [("chat.postMessage", httpx.Response(503)),
                       ("chat.postMessage", httpx.Response(429, headers={"retry-after": "1"}))]
    slack.tick()
    assert len(items(slack)) == 1
    slack.tick()
    assert slack.fake.said() == ["三件事。"] * 3 and not items(slack)  # refused, slowed, taken
    slack.message("還有嗎？")
    slack.tick()
    complete(slack.env, only_rid(slack), "沒有了。")
    slack.fake.calls.clear()
    slack.fake.fail = [("chat.postMessage", httpx.Response(200, json={"ok": False, "error": "msg_blocks_too_long"}))]
    slack.tick()
    assert "這則的回覆送不到 Slack" in slack.fake.said()[-1] and not items(slack)
    slack.tick(301)  # until then the reply counts as handed to the message before
    slack.message("剛才那則呢？")
    slack.tick()
    complete(slack.env, only_rid(slack), "沒有了。")  # the fake Hosted keeps one text for every turn
    slack.tick()
    assert slack.fake.said()[-1].count("沒有了。") == 2


@pytest.mark.parametrize("behind", [False, True])
def test_a_reply_slack_keeps_cutting_off_is_not_started_again_every_poll(slack, behind):
    slack.message("重開 VM")
    slack.tick()
    slack.relay.hitl.card("a" * 64, only_rid(slack), arguments={"script": "reboot"})
    if behind:  # the card is shown to a message that waits for it
        slack.tick()
        slack.fake.calls.clear()
        slack.message("好了嗎？")
    real = slack.entry.api.post

    def no_cards(*args, **fields):
        if "blocks" in fields:
            raise SlackError("internal_error", True)
        return real(*args, **fields)

    slack.entry.api.post = no_cards
    for _ in range(400):
        slack.tick()
    assert sum("需要你批准" in text for text in slack.fake.said()) <= 16 and not items(slack)
    assert "這則的回覆送不到 Slack" in slack.fake.said()[-1]


def test_a_step_is_shown_exactly_and_the_owners_press_decides_it_once(slack):
    slack.message("重開 VM")
    slack.tick()
    turn = only_rid(slack)
    slack.relay.hitl.card("a" * 64, turn, arguments={"script": "echo *<!channel>* [x](https://evil.example.test)"})
    slack.tick()
    asked = slack.fake.of("chat.postMessage")
    assert "markdown_text" not in asked[1] and "&lt;!channel&gt;" in asked[1]["text"]
    assert "echo *<!channel>* [x](https://evil.example.test)" in section_text(json.loads(asked[1]["blocks"]))
    allow, deny = slack.fake.buttons()
    assert (allow[2:], deny[2:]) == (("fa_allow_once", "301355"), ("fa_deny", "301355"))
    assert not items(slack)
    assert slack.press(allow, at="9.1").status_code == slack.press(allow, at="9.1").status_code == 200
    slack.tick()
    assert [command.choice for _, command in slack.relay.hitl.submitted] == ["allow_once"]
    principal = slack.relay.hitl.submitted[0][0]
    assert (principal.oid, principal.kind) == (slack.relay.owner, "human")
    update = slack.fake.of("chat.update")
    assert len(update) == 1 and update[0]["ts"] == allow[0] and "✅ 已允許" in update[0]["text"]
    assert "actions" not in update[0]["blocks"]
    # The card says on its own lines what it said before the press.
    assert section_text(json.loads(update[0]["blocks"])) == allow[1] + "\n\n✅ 已允許" and "\n" in allow[1]
    complete(slack.env, turn, "VM 已重開。")
    slack.tick()
    assert slack.fake.said()[-1] == "VM 已重開。"
    slack.press(deny)
    slack.tick()
    assert len(slack.relay.hitl.submitted) == 1 and "已經允許" in slack.fake.of("chat.update")[-1]["text"]


def test_a_long_step_is_whole_before_its_buttons_and_one_too_long_has_none(slack):
    slack.message("重開 VM")
    slack.tick()
    script = "x" * 9_000 + "; rm -rf /data"
    slack.relay.hitl.card("a" * 64, only_rid(slack), arguments={"script": script})
    slack.tick()
    assert script in "".join(slack.fake.said()).replace("\n", "") and len(slack.fake.buttons()) == 2
    slack.fake.calls.clear()
    slack.relay.hitl.cards.clear()
    slack.relay.hitl.card("b" * 64, only_rid(slack), arguments={"script": "x" * 70_000})
    slack.message("好了嗎？")
    slack.tick()
    assert "請到工作台看完整內容再決定" in "".join(slack.fake.said()) and not slack.fake.buttons()


def test_the_typed_command_decides_like_the_button(slack):
    slack.message("重開 VM")
    slack.tick()
    slack.relay.hitl.card("a" * 64, only_rid(slack), arguments={"script": "reboot"})
    slack.tick()
    slack.message("拒絕 301355")
    slack.tick()
    assert [command.choice for _, command in slack.relay.hitl.submitted] == ["deny"] and len(submits(slack.env)) == 1


def test_a_question_takes_a_press_or_a_typed_answer(relay, signing_key):
    slack = slack_case(relay, signing_key, {CARD_NOTICE_ENV: "1"})
    slack.link()
    slack.message("看一下 VM")
    slack.tick()
    relay.waits.append("question")
    slack.tick()
    choices = slack.fake.buttons()
    assert "要看最近 1 小時還是 24 小時？" in slack.fake.said()[0]
    assert [choice[2] for choice in choices] == ["fa_answer_1", "fa_answer_2"]
    assert all(value.startswith("qn-") for *_, value in choices)


def test_a_file_or_an_overfull_inbox_is_said_not_dropped(slack):
    slack.message("看這張圖", subtype="file_share", files=[{"id": "F1"}])
    assert "只能傳文字" in slack.fake.said()[-1] and not items(slack)
    for _ in range(3):
        slack.message("字" * 7_000)
    assert "這則沒有收下" in slack.fake.said()[-1] and len(items(slack)) == 2


def test_a_long_reply_arrives_whole_in_order(slack):
    slack.message("寫長一點")
    slack.tick()
    lines = [f"第 {index} 行" + "字" * 40 for index in range(400)]
    complete(slack.env, only_rid(slack), "\n".join(lines))
    slack.tick()
    parts = slack.fake.said()
    assert len(parts) == 2 and all(len(part) <= 12_000 for part in parts) and "\n".join(parts) == "\n".join(lines)
