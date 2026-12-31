"""Several assistants share one Slack app: whose message, card, thread and notice is whose. Slack and ``TeamsRelay`` are
fakes; the link, the inboxes and the notices' addresses are real rows."""

import json

import httpx
import pytest

from instruction_flow_helpers import instruction_models
from slack_helpers import CHANNEL, slack_case, slack_environ, teams_chat
from shared_context import team_chat
from shared_context.errors import Problem
from shared_context.native_question_notice import RelayQuestion
from shared_context.native_teams_relay import Chat, RelayReply
from shared_context.native_teams_reach import NotifyRelay, TeamsReach, reach_key
from shared_context.slack_api import ASIDE
from shared_context.slack_entry import TEXT, slack_key
from shared_context.slack_notice import NoticeRelays, NoticeSender
from test_conversation_transfer_startup import synthetic_standing_v1
from test_m3_auth import jwk_client, signing_key
from test_native_responses_api import responses_api
from test_native_teams_relay import relay
from test_native_turn_api import native_api

B = "agent-b"


class Relay:
    """What each assistant was asked, by ``(agent, call, what)``."""

    def __init__(self, records, partition):
        self.records, self.partition, self.agents, self.asked = records, partition, {}, []

    def turn(self, key, turn, **options):
        self.asked.append((self.agents[key], "turn", turn.text))
        Chat.in_partition(self.records, self.partition, self.agents[key], key, turn.chat_id).remember("conversation-1")
        return RelayReply(state="done", text="好。")

    def answer(self, key, answer, **options):
        self.asked.append((self.agents[key], "answer", answer.pick))
        return RelayReply(state="done", text="好。", card="answered", card_only=True)

    def result(self, key, *args):
        return None


@pytest.fixture
def slack(relay, signing_key, monkeypatch):
    case = slack_case(relay, signing_key)
    case.names = {case.agent: "總管"}

    def name(store, config, agent_id):
        if agent_id not in case.names:
            raise Problem(410, "AGENT_RETIRED", "retired")
        return case.names[agent_id]

    monkeypatch.setattr(team_chat, "agent_display_name", name)
    monkeypatch.setattr(team_chat, "registered_agent_ids", lambda *_: tuple(set(case.names) - {case.agent}))
    case.unready = set()
    monkeypatch.setattr(team_chat, "team_recipient_ids", lambda *_, **__: tuple(
        (agent_id, one) for agent_id, one in case.names.items() if agent_id not in case.unready))
    monkeypatch.setattr(team_chat, "retired_agent_ids", lambda *_: () if B in case.names else (B,))
    case.link()
    case.names[B] = "巡檢"  # added after the account was linked
    case.partition = case.entry.links.chats
    case.entry.relay = Relay(relay.records, case.partition)
    case.asked = case.entry.relay.asked
    case.teams = {}
    case.relays = NoticeRelays(case.entry.composition, relay.records, slack_environ(), case.teams)

    def notice(agent, **fields):
        url = case.relays.get(agent).invocations_url
        return NoticeSender(case.relays, None, case.entry.api).ask(url, RelayQuestion(
            reference={"conversation": {"id": "slack:T0WORK:D0OWNER"}}, notice="qn-" + "a" * 40, question="重開嗎？",
            choices=("好", "不要"), allow_freeform=True, minutes_left=9), "")

    case.notice = notice
    return case


def test_a_plain_message_goes_to_the_chosen_assistant_which_the_owner_can_change(slack):
    slack.message("一")
    slack.tick()
    view = slack.owner(agent=B).json()["linked"]
    assert (view["chosen"], view["chosen_name"]) == (False, "總管")
    assert slack.owner({"action": "choose"}, agent=B).json()["linked"]["chosen"] is True
    slack.message("二")
    slack.tick()
    assert slack.asked == [(slack.agent, "turn", "一"), (B, "turn", "二")]
    assert [post["markdown_text"] for post in slack.fake.of("chat.postMessage")] == ["【總管】\n\n好。", "【巡檢】\n\n好。"]


def test_a_reply_or_a_press_under_another_assistants_notice_reaches_that_one(slack):
    [ts] = slack.notice(B).messages
    [card] = slack.fake.of("chat.postMessage")
    assert "【巡檢】" + ASIDE in card["text"] and "【巡檢】" in json.loads(card["blocks"])[0]["elements"][0]["text"]
    slack.message("為什麼？", thread_ts=ts)
    slack.press(slack.fake.buttons()[0])
    slack.message("你好")
    slack.tick()
    assert sorted(slack.asked) == sorted([(B, "turn", "為什麼？"), (B, "answer", "1"), (slack.agent, "turn", "你好")])
    answered = [post for post in slack.fake.of("chat.postMessage") if post.get("thread_ts") == ts]
    assert [post["markdown_text"] for post in answered] == ["【巡檢】\n\n好。"]
    [closed] = slack.fake.of("chat.update")
    assert "重開嗎？" in closed["text"] and "【巡檢】" in closed["text"]


def test_an_assistant_added_after_the_link_has_an_address_for_its_notices(slack):
    relay = slack.relays.get(B)
    row, _ = TeamsReach(slack.relay.records, slack.partition, B, reach_key(
        relay.relay_oid, B, slack.entry.identity.human_oid)).load()
    assert row["reference"]["conversation"]["id"] == "slack:T0WORK:D0OWNER"


def test_where_notices_go_is_chosen_for_each_assistant(slack):
    teams_chat(slack, B, slack.teams)  # set up after the link: what came to Slack stays there
    assert slack.relays.get(B).invocations_url == "slack:" + B
    slack.owner({"action": "notices", "on": False}, agent=B)
    assert slack.relays.get(B) == slack.teams[B]
    slack.link()  # the same owner links again: the choice stays
    assert slack.relays.get(B) == slack.teams[B]
    slack.teams[B] = NotifyRelay("0e0e0e0e-0000-4000-8000-000000000002", "https://relay.invalid/new")
    assert slack.relays.get(B).invocations_url == "slack:" + B  # a new relay the owner has not written to
    teams_chat(slack, B, slack.teams, relay=False)
    assert slack.relays.get(B) == slack.teams[B]
    slack.owner({"action": "notices", "on": True}, agent=B)
    assert slack.relays.get(B).invocations_url == "slack:" + B


def test_a_channel_thread_stays_with_the_assistant_that_answered_it(slack):
    slack.mention("一")
    slack.tick()
    slack.owner({"action": "choose"}, agent=B)
    slack.mention("二", ts="1700000000.000200", thread_ts="1700000000.000100")
    slack.mention("三", ts="1700000000.000300")
    slack.tick()
    assert sorted(slack.asked) == sorted([(slack.agent, "turn", "一"), (slack.agent, "turn", "二"), (B, "turn", "三")])
    assert {post["text"][:4] for post in slack.fake.of("chat.postMessage")
            if post["channel"] == CHANNEL} == {"【總管】", "【巡檢】"}


def test_what_slack_sends_again_stays_with_the_assistant_that_has_it(slack):
    """Its first 200 was late, and the owner chose another assistant in between."""
    slack.message("一", ts="9.1")
    slack.mention("二")
    slack.owner({"action": "choose"}, agent=B)
    slack.message("一", ts="9.1")
    slack.mention("二")
    slack.mention("三", ts="1700000000.000200", thread_ts="1700000000.000100")  # its thread has no conversation yet
    slack.tick()
    slack.message("一", ts="9.1")
    slack.tick()
    assert sorted(slack.asked) == sorted((slack.agent, "turn", text) for text in "一二三")


def test_a_thread_under_the_owners_own_message_stays_with_who_answered_there(slack):
    slack.message("一", thread_ts="9.1")
    slack.tick()
    slack.owner({"action": "choose"}, agent=B)
    slack.message("二", thread_ts="9.1")
    slack.message("三", thread_ts="9.2")
    slack.owner({"action": "choose"})
    slack.message("四", thread_ts="9.2")  # nobody answered there yet
    slack.tick()
    assert sorted(slack.asked) == sorted([(slack.agent, "turn", "一"), (slack.agent, "turn", "二"), (B, "turn", "三"), (B, "turn", "四")])


def test_an_assistant_still_being_set_up_cannot_be_chosen_and_stops_no_other(slack):
    slack.unready.add(B)
    for action in ("choose", "offer"):
        assert slack.owner({"action": action}, agent=B).status_code == 409
    slack.message("一")
    slack.tick()
    assert slack.asked == [(slack.agent, "turn", "一")]


def test_linking_another_account_keeps_the_chosen_assistant(slack):
    slack.owner({"action": "choose"}, agent=B)
    slack.link("U0OTHER")  # from the first assistant's page
    assert slack.owner(agent=B).json()["linked"]["chosen"] is True


def test_a_confirmation_that_came_too_late_leaves_the_chosen_assistant(slack):
    slack.complete(slack.sign_in(slack.owner({"action": "offer"}, agent=B).json()["url"]))
    slack.relay.now[0] += 600
    assert slack.owner({"action": "confirm", "user": "U0OWNER"}, agent=B).status_code == 409
    assert slack.owner().json()["linked"]["chosen"] is True


@pytest.mark.parametrize("answer", [
    {"ok": False, "error": "missing_scope"}, {"ok": True, "messages": []},
    {"ok": True, "messages": [{"bot_id": "B0FA", "text": "x"}]}])
def test_a_reply_whose_assistant_is_not_known_reaches_none(slack, answer):
    [ts] = slack.notice(B).messages
    slack.fake.fail = [("conversations.replies", httpx.Response(200, json=answer))]
    assert slack.message("就這樣做", thread_ts=ts).status_code == 200
    slack.tick()
    assert slack.fake.said()[-1] == TEXT["unplaced"] and not slack.asked


def test_slack_sends_a_reply_again_when_it_could_not_be_placed_now(slack):
    [ts] = slack.notice(B).messages
    slack.fake.fail = [("conversations.replies", httpx.Response(503))]
    assert slack.message("就這樣做", ts="9.1", thread_ts=ts).status_code == 503
    assert slack.message("就這樣做", ts="9.1", thread_ts=ts).status_code == 200
    slack.tick()
    assert slack.asked == [(B, "turn", "就這樣做")]


def test_a_reply_that_can_never_be_placed_is_said_on_slacks_last_attempt(slack):
    [ts] = slack.notice(B).messages
    waits = []
    slack.entry.hurry.sleep = waits.append
    slack.fake.fail = [("conversations.replies", httpx.Response(429, headers={"retry-after": "30"})),
                       ("conversations.replies", httpx.ReadTimeout("x"))]
    assert slack.message("就這樣做", ts="9.1", thread_ts=ts, retry=2).status_code == 503
    assert slack.message("就這樣做", ts="9.1", thread_ts=ts, retry=3).status_code == 200
    assert slack.fake.said()[-1] == TEXT["unplaced"] and not waits and not slack.asked


def test_what_a_retired_assistant_had_is_neither_lost_nor_given_to_another(slack):
    slack.owner({"action": "choose"}, agent=B)
    slack.mention("一")
    slack.tick()
    slack.message("二")
    del slack.names[B]
    slack.owner({"action": "choose"})
    slack.tick()
    assert slack.fake.said()[-1] == TEXT["retired"]
    slack.mention("三", ts="1700000000.000200", thread_ts="1700000000.000100")
    slack.tick()
    assert slack.fake.said()[-1] == TEXT["gone"] and slack.asked == [(B, "turn", "一")]


def test_a_retired_assistant_is_said_to_be_gone(slack):
    slack.owner({"action": "choose"}, agent=B)
    [ts] = slack.notice(B).messages
    button = slack.fake.buttons()[0]
    del slack.names[B]
    slack.message("你好")
    slack.press(button)
    slack.tick()
    assert slack.fake.said()[-2:] == [TEXT["gone"]] * 2 and not slack.asked
    assert slack.owner().json()["linked"]["chosen_name"] is None
