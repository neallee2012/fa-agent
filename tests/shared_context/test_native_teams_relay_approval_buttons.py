"""ADR-0020 補充: unless ``FA_TEAMS_RELAY_APPROVAL_BUTTONS=0`` (on by default since 2026-12-08) a reply waiting for interactive cards lists their codes for
buttons, and only the Teams message that decided a card gets its turn's reply."""

import json
from types import SimpleNamespace

import pytest

from shared_context.native_hitl_wire import CARD_NOTICE_ENV, NativeHitlExplanation
from shared_context.behavior_api import MAX_RESPONSE_BYTES
from shared_context.errors import Problem
from shared_context.native_teams_relay import AGENTS_ENV, APPROVAL_BUTTONS_ENV, ENABLED_ENV, TEXT, Pending, TeamsRelay
from relay_source import relay_source
from test_m3_auth import jwk_client, signing_key
from test_native_responses_api import responses_api
from test_native_teams_relay import (
    HELD_LEAD, NO_CARD, RELAY, ROUTINE, ROUTINE_SUMMARY, complete, decided_before, holding, relay_case, rid,
)
from test_native_teams_relay_catch_up import ask, chat
from test_native_teams_relay_background import notify_route, running_turn
from test_native_turn_api import native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models

LINE = "這一步需要你批准（shell）。允許請回覆「允許 {code}」，拒絕請回覆「拒絕 {code}」；也可以到工作台處理。"
RUNNING = "助理還在做，做完的結果會在工作台。"
# Neal 2026-12-24: the assistant's own words, on one line and escaped; or that it wrote none.
SAID = NativeHitlExplanation(purpose="把服務\n恢復。", reason="15:47 告警；VM\u202e 已停止。")
WHY = "目的：把服務 恢復。\n\n原因：15:47 告警；VM\\u202e 已停止。\n\n"
UNSAID = "助理沒有寫這個動作的目的和原因。\n\n"
# A card whose arguments do not fit the reply; and one that not even this fits.
BRIEF = UNSAID + "工具：shell\n\n目標：助理的電腦\n\n參數太長，這裡放不下，請到工作台看完整內容。"
WORKBENCH_ONLY = "完整的工具、目標與參數請到工作台查看。"


def environ(env, **extra):
    return {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: env.case.remote.target.agent_id}),
            APPROVAL_BUTTONS_ENV: "1", **extra}


@pytest.fixture
def relay(responses_api, signing_key, monkeypatch):
    """The relay routes with the flag on; ``chat`` (catch-up) builds on it."""
    return relay_case(responses_api, signing_key, monkeypatch, environ=environ(responses_api))


def test_a_waiting_reply_lists_each_interactive_card_next_to_the_same_text(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    relay.hitl.card("b" * 64, rid("act-1"))
    assert relay.post().json() == {
        "state": "needs_approval", "text": LINE.format(code="301355") + "\n\n" + LINE.format(code="066836"),
        "approvals": [{"code": "301355", "summary": "（shell）"}, {"code": "066836", "summary": "（shell）"}]}


def test_in_a_one_to_one_chat_the_text_shows_what_each_button_runs_without_typed_commands(relay):
    """Neal 2026-12-08: the button cards carry the codes, so the text drops the typed commands; Neal 2026-12-14: it
    still lists each card's tool, target and arguments, so the owner sees what a press would run."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), explanation=SAID)
    relay.hitl.card("b" * 64, rid("act-1"), category="desktop")
    asking = relay.post().json()
    asking.pop("confirm", None)
    assert asking == {
        "state": "needs_approval", "text": "這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。"
        f"\n\n（代碼 301355）\n\n{WHY}工具：shell\n\n目標：助理的電腦\n\n參數：{{}}"
        f"\n\n（代碼 066836）\n\n{UNSAID}工具：shell\n\n目標：助理的電腦\n\n參數：{{}}",
        "approvals": [{"code": "301355", "summary": "（shell）"}, {"code": "066836", "summary": "（shell）"}]}


def test_the_text_shows_each_card_s_exact_material_escaped_within_one_reply_budget(relay):
    """Neal 2026-12-14: the owner judges a card by what it would run, escaped as the card notice is, so a hidden
    character cannot reorder what the owner reads; past the reply's budget only its arguments are left out."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), category="mcp", target="vm\u202e1",
                     arguments={"script": "chown fademo \u202eorders.db"})
    relay.hitl.card("b" * 64, rid("act-1"), arguments={"script": "x" * 7_000})
    relay.hitl.card("c" * 64, rid("act-1"), arguments={"script": "y" * 2_000})
    text = relay.post().json()["text"]
    assert (UNSAID + '工具：shell\n\n目標：vm\\u202e1\n\n參數：{"script":"chown fademo \\u202eorders.db"}'
            in text and "\u202e" not in text)
    assert f"（代碼 066836）\n\n{UNSAID}工具：shell" in text and "x" * 7_000 in text
    assert BRIEF in text and "y" * 100 not in text
    assert len(text.encode("utf-16-le")) <= 24_000


LINKED = "[請先看說明](https://evil.example.test/) <a href='https://evil.example.test/'>說明</a>"
PLAIN = LINKED.replace("](", "]\u200b(").replace("<", "<\u200b")


@pytest.mark.parametrize("card,shown", [
    ({"arguments": {"command": LINKED}}, f'參數：{{"command":"{PLAIN}"}}'),
    ({"category": "routine", "arguments": {**ROUTINE, "content": LINKED}}, f"內容：{PLAIN}")])
def test_what_the_assistant_wrote_never_becomes_a_link_in_the_text(relay, card, shown):
    """The reply is Markdown: a link would show the owner its words and hide where it goes."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), explanation=NativeHitlExplanation(purpose=LINKED, reason=LINKED), **card)
    text = relay.post().json()["text"]
    assert f"目的：{PLAIN}\n\n原因：{PLAIN}\n\n" in text and text.endswith(shown)
    assert "](" not in text and "<a" not in text and "</a" not in text


def test_a_group_chats_short_line_names_a_routine_without_a_link(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), category="routine", arguments={**ROUTINE, "content": LINKED})
    reply = relay.post().json()
    assert PLAIN in reply["text"] and LINKED in reply["approvals"][0]["summary"]


def test_a_group_chat_keeps_the_short_command_pairs(relay):
    """A group chat (no acknowledgement) is not the owner's alone, so it shows no arguments (Neal 2026-12-14)."""
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), arguments={"script": "chown fademo orders.db"})
    assert "chown" not in relay.post().json()["text"]


def test_past_three_cards_the_text_keeps_every_typed_command(relay):
    """The relay shows buttons for the first three only, so a fourth card's code must stay in the text."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    for pending in "abcd":
        relay.hitl.card(pending * 64, rid("act-1"), arguments={"n": pending})
    asking = relay.post().json()
    assert len(asking["approvals"]) == 4
    assert asking["text"].count("允許請回覆「允許 ") == 4
    assert all(f'參數：{{"n":"{pending}"}}\n\n允許請回覆' in asking["text"] for pending in "abcd")


def test_a_routine_card_gets_a_button_and_the_text_shows_its_schedule_in_plain_words(relay):
    """Neal 2026-12-15: a routine card is decided in Teams like any interactive card (its allow writes the schedule)."""
    relay.acks = True
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), category="routine", arguments=ROUTINE, explanation=SAID)
    asking = relay.post().json()
    asking.pop("confirm", None)
    assert asking == {
        "state": "needs_approval", "text": "這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。"
        f"\n\n（代碼 301355）\n\n{WHY}排程：每天 18:43（Asia/Taipei）執行\n\n內容：查看 Foundry 新文章，整理給我。",
        "approvals": [{"code": "301355", "summary": ROUTINE_SUMMARY}]}


def test_a_background_card_gets_no_button_here_its_notice_has_them(responses_api, signing_key, monkeypatch):
    c = relay_case(responses_api, signing_key, monkeypatch, environ=environ(responses_api, **{CARD_NOTICE_ENV: "1"}))
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"), wait="background")
    assert c.post().json() == {"state": "needs_approval",
                               "text": "又有一步需要你批准，內容會另外送到這裡；也可以到工作台處理。"}


def test_a_carried_earlier_message_waiting_for_a_card_gets_no_button(chat):
    assert chat.post("act-1", "寄信給 Neal？").json()["state"] == "running"
    chat.later()
    chat.hitl.card("a" * 64, rid("act-1"))
    reply = ask(chat, "act-2", "下一步？", "先寫測試。")
    assert reply["text"] == f"先前的訊息還在等你處理：\n\n「寄信給 Neal？」\n\n{LINE.format(code='301355')}\n\n——\n\n先寫測試。"
    assert "approvals" not in reply


@pytest.mark.parametrize("first,second", [("allow_once", "allow_once"), ("allow_once", "deny"), ("deny", "deny")])
def test_whichever_message_decides_first_gets_the_turn_and_the_other_is_already_handled(relay, first, second):
    assert relay.post().json()["state"] == "running"
    relay.acks = True  # a one-to-one chat: the only place with buttons
    relay.hitl.card("a" * 64, rid("act-1"))
    saved = "allowed" if first == "allow_once" else "denied"
    decided = relay.decide("301355", first, activity="typed").json()
    assert decided["card"] == saved and decided["state"] != "failed"
    # The other message: a press after the typed command, or the command typed after a press (the same body).
    assert relay.decide("301355", second, activity="pressed").json() == decided_before(first, second)
    # The deciding message's own polls still get its turn.
    complete(relay.env, rid("act-1"), "三件事。")
    done = relay.decide("301355", first, activity="typed").json()
    assert done.pop("confirm") and done == {"state": "done", "text": "三件事。", "card": saved}
    assert relay.decide("301355", second, activity="pressed").json() == decided_before(first, second)
    assert len(relay.hitl.submitted) == 1


def workbench_decides(relay, choice):
    """The owner decides card a in the workbench, whose decision IDs are bare digests."""
    vars(relay.hitl.cards["a" * 64]).update(
        status="deny" if choice == "deny" else "allow", decision=choice, command=SimpleNamespace(
            choice=choice, request_id="0" * 64, expected_rules_revision=0, expected_rules_etag=None))


# Stage 2026-12-25: a card allowed in the workbench was pressed in Teams seconds later. Teams only said that it was
# handled, and the turn's next cards never came there.
@pytest.mark.parametrize("started_in", ["teams", "workbench"])
def test_the_first_message_to_repeat_the_workbenchs_choice_gets_what_the_turn_does_next(relay, started_in):
    relay.acks = started_in == "teams"  # Teams keeps no record of a turn it did not start.
    waiting(relay, {})
    relay.acks = relay.steps = True
    workbench_decides(relay, "allow_rule")
    # The other choice is told which one holds, and does not count as that first message.
    assert relay.decide("301355", "deny", activity="other").json() == decided_before("allow_once", "deny")
    followed = relay.decide("301355", activity="first").json()
    assert (followed["state"], followed["card"]) == ("running", "allowed")
    relay.hitl.card("b" * 64, rid("act-1"))
    followed = relay.decide("301355", activity="first").json()
    assert (followed["state"], followed["card"], [item["code"] for item in followed["approvals"]]) == (
        "needs_approval", "allowed", ["066836"])
    # A second press brings no second copy of that card.
    assert relay.decide("301355", activity="second").json() == decided_before("allow_once", "allow_once")
    assert relay.hitl.submitted == []


def test_a_deny_repeated_after_the_workbenchs_follows_the_turn_too(relay):
    relay.acks = relay.steps = True
    waiting(relay, {})
    workbench_decides(relay, "deny")
    denied = relay.decide("301355", "deny", activity="first").json()
    assert (denied["state"], denied["card"]) == ("running", "denied")
    relay.hitl.card("b" * 64, rid("act-1"))
    denied = relay.decide("301355", "deny", activity="first").json()
    assert (denied["state"], denied["card"], [item["code"] for item in denied["approvals"]]) == (
        "needs_approval", "denied", ["066836"])
    assert relay.decide("301355", activity="other").json() == decided_before("deny", "allow_once")


@pytest.mark.parametrize("carried", [False, True])
def test_a_choice_repeated_after_the_turn_ended_brings_its_reply_only_if_teams_never_got_it(chat, carried):
    waiting(chat, {})
    workbench_decides(chat, "allow_once")
    chat.finish("act-1", "三件事。")
    if carried:
        chat.later()
        reply = ask(chat, "act-3", "下一步？", "好。")
        assert "三件事。" in reply["text"]
    else:
        reply = chat.decide("301355", activity="first").json()
        assert (reply["state"], reply["text"], reply["card"]) == ("done", "三件事。", "allowed")
    chat.ack(reply["confirm"])
    assert chat.decide("301355", activity="second").json() == decided_before("allow_once", "allow_once")


def test_a_message_that_follows_a_turn_gets_its_result_though_the_record_of_it_is_unreadable_then(chat, monkeypatch):
    waiting(chat, {})
    workbench_decides(chat, "allow_once")
    assert chat.decide("301355", activity="first").json()["state"] == "running"
    chat.finish("act-1", "三件事。")

    def unreadable(pending):
        raise Problem(503, "STORE_DOWN", "synthetic")

    monkeypatch.setattr(Pending, "entries", unreadable)
    assert chat.decide("301355", activity="first").json() == {"state": "done", "text": "三件事。", "card": "allowed"}


@pytest.mark.parametrize("status,code", [(404, "NATIVE_RID_MISSING"), (503, "HOSTED_UNAVAILABLE")])
def test_a_turn_unreadable_at_the_first_repeat_is_left_alone_or_asked_for_again(relay, monkeypatch, status, code):
    waiting(relay, {})  # Teams has no record of this turn.
    relay.acks = relay.steps = True
    workbench_decides(relay, "allow_once")

    def unreadable(gateway, owner, request_id):
        raise Problem(status, code, "synthetic")

    with monkeypatch.context() as down:
        down.setattr(TeamsRelay, "_read", staticmethod(unreadable))
        reply = relay.decide("301355", activity="first")
    if status == 404:
        assert reply.json() == decided_before("allow_once", "allow_once")
    else:
        assert reply.status_code == status  # The relay polls again.
        assert relay.decide("301355", activity="first").json()["state"] == "running"


@pytest.mark.parametrize("decided_in", ["teams", "workbench"])
def test_an_alerts_card_allowed_before_says_so_and_does_not_promise_its_result_again(
        responses_api, signing_key, monkeypatch, decided_in):
    """The result comes to the chat on its own, maybe long ago: only the message that allowed the step is told so."""
    c = relay_case(responses_api, signing_key, monkeypatch, environ=environ(responses_api, **{CARD_NOTICE_ENV: "1"}))
    running_turn(c)  # The alert's turn does not wait for the card, so it may still run.
    c.hitl.card("a" * 64, rid("act-1"), wait="detached")
    c.hitl.detached_executor = SimpleNamespace(results=lambda: object())
    notify_route(c, "a" * 64)
    if decided_in == "workbench":
        workbench_decides(c, "allow_once")
    else:
        for _ in range(2):  # its first poll and the next
            assert c.decide("301355", activity="first").json()["text"] == TEXT["detached_allowed"]
    assert c.decide("301355", activity="second").json() == decided_before("allow_once", "allow_once")


def test_with_the_flag_0_another_message_with_the_same_choice_still_gets_the_turn(responses_api, signing_key,
                                                                                  monkeypatch):
    # The buttons are on by default (2026-12-08), so the opt-out is an explicit ``0``.
    c = relay_case(responses_api, signing_key, monkeypatch,
                   environ=environ(responses_api, **{APPROVAL_BUTTONS_ENV: "0"}))
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"))
    assert c.decide("301355", activity="typed").json()["card"] == "allowed"
    assert c.decide("301355", activity="pressed").json() == {"state": "running", "text": RUNNING, "card": "allowed"}


def test_a_notified_background_card_with_both_flags_still_answers_another_message_with_the_turn(
        responses_api, signing_key, monkeypatch):
    c = relay_case(responses_api, signing_key, monkeypatch, environ=environ(responses_api, **{CARD_NOTICE_ENV: "1"}))
    running_turn(c)
    c.hitl.card("a" * 64, rid("act-1"), wait="background")
    notify_route(c, "a" * 64)
    first = c.decide("301355", activity="typed").json()
    assert first["card"] == "allowed" and first["state"] != "failed"
    assert c.decide("301355", activity="pressed").json() == first
    assert len(c.hitl.submitted) == 1


def test_with_the_flag_a_group_chat_still_answers_another_message_with_the_turn(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    first = relay.decide("301355", activity="typed").json()
    assert first["card"] == "allowed" and first["state"] != "failed"
    assert relay.decide("301355", activity="pressed").json() == first


@pytest.mark.parametrize("value,buttons", [(None, True), ("", True), ("1", True), ("0", False)])
def test_the_buttons_are_on_unless_the_flag_is_0(responses_api, signing_key, monkeypatch, value, buttons):
    env = environ(responses_api)
    if value is None:
        del env[APPROVAL_BUTTONS_ENV]
    else:
        env[APPROVAL_BUTTONS_ENV] = value
    c = relay_case(responses_api, signing_key, monkeypatch, environ=env)
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"))
    reply = c.post().json()
    assert reply["state"] == "needs_approval" and reply["text"] == LINE.format(code="301355")
    assert ("approvals" in reply) is buttons


def test_any_other_value_of_the_flag_stops_startup(responses_api, signing_key, monkeypatch):
    with pytest.raises(ValueError, match=APPROVAL_BUTTONS_ENV + " must be absent, 0 or 1"):
        relay_case(responses_api, signing_key, monkeypatch,
                   environ=environ(responses_api, **{APPROVAL_BUTTONS_ENV: "off"}))


# Neal 2026-12-24: a relay that shows a card's step itself gets its fields, and the text only points at the cards.
POINTS = "這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。"
ARM = {"request": {"scope": {"type": "ResourceGroup", "subscriptionId": "s", "resourceGroupName": "rg-1"},
                   "providerNamespace": "Microsoft.Compute",
                   "resourceSegments": [{"resourceType": "virtualMachines", "resourceName": "vm-1"}],
                   "actionName": "start"}}


def waiting(relay, *cards):
    """The reply of a one-to-one chat whose turn waits for ``cards`` (``FakeHitl.card`` fields), and the relay's own
    reading of its list."""
    assert relay.post().json()["state"] == "running"
    for pending, card in zip("abcdef", cards):
        relay.hitl.card(pending * 64, rid("act-1"), **card)
    reply = relay.post().json()
    listed = relay_source().APPROVALS.validate_python(reply["approvals"])
    assert [(item.code, item.summary) for item in listed] == [
        (item["code"], item["summary"]) for item in reply["approvals"]]
    return reply, listed


def test_a_relay_that_shows_steps_gets_each_cards_fields_and_a_text_without_them(relay):
    relay.acks = relay.steps = True
    reply, listed = waiting(relay, {"arguments": {"script": "chown fademo \u202eorders.db"}},
                            {"category": "mcp", "target": "arm/arm-execute", "arguments": ARM, "explanation": SAID})
    reply.pop("confirm", None)
    assert reply == {"state": "needs_approval", "text": POINTS, "approvals": [
        {"code": "301355", "summary": "（shell）",
         "step": {"tool": "shell", "target": "助理的電腦", "arguments": {"script": "chown fademo \u202eorders.db"}}},
        {"code": "066836", "summary": "（shell，vm-1，rg-1）",
         "step": {"tool": "shell", "target": "arm/arm-execute", "arguments": ARM, "subject": "vm-1（rg-1）",
                  "explanation": SAID.model_dump()}}]}
    assert [(item.step.shown().subject, item.step.shown().purpose) for item in listed] == [
        ("", ""), ("vm-1（rg-1）", "把服務 恢復。")]


@pytest.mark.parametrize("acks,steps", [(True, False), (False, True), (False, False)])
def test_without_both_headers_no_step_is_sent(relay, acks, steps):
    """An older relay refuses the field, and a group chat never shows arguments."""
    relay.acks, relay.steps = acks, steps
    reply, _ = waiting(relay, {"arguments": {"command": "ls"}})
    assert reply["approvals"] == [{"code": "301355", "summary": "（shell）"}]
    assert ('參數：{"command":"ls"}' in reply["text"]) is acks


def test_past_three_cards_with_their_steps_the_text_still_only_points_at_them(relay):
    relay.acks = relay.steps = True
    reply, listed = waiting(relay, *({"arguments": {"n": n}} for n in range(5)))
    assert reply["text"] == POINTS and [item.step.arguments for item in listed] == [{"n": n} for n in range(5)]


def test_a_routine_card_carries_its_schedule_in_plain_words_for_the_relay_to_show(relay):
    """Neal 2026-12-24: why the assistant wants it stands on the card, like for any other action."""
    relay.acks = relay.steps = True
    interval = {**ROUTINE, "every_minutes": 60, "time_zone": "America/New_York"}
    reply, listed = waiting(relay, {"category": "routine", "arguments": ROUTINE, "explanation": SAID},
                            {"category": "routine", "arguments": interval}, {})
    assert reply["text"] == POINTS
    assert [item["step"].get("schedule") for item in reply["approvals"]] == [
        "每天 18:43（台北時間）執行", "全天每 60 分鐘，從 18:43 起算（America/New_York）執行", None]
    drawn = relay_source()
    first, second, _ = (drawn.step_text(drawn.step_lines(item.step.shown())).split("\n") for item in listed)
    assert first == [*WHY.split("\n\n")[:2], "排程：每天 18:43（台北時間）執行", "內容：查看 Foundry 新文章，整理給我。"]
    assert second == [UNSAID.strip(), "排程：全天每 60 分鐘，從 18:43 起算（America/New_York）執行", "內容：查看 Foundry 新文章，整理給我。"]


def test_steps_past_one_replys_room_leave_only_their_arguments_to_the_workbench(relay):
    """The whole reply must stay within the API's response bound, or nothing reaches the owner."""
    relay.acks = relay.steps = True
    assert relay.post().json()["state"] == "running"
    for pending, size in zip("abcde", (40_000, 40_000, 20_000, 40_000, 40_000)):
        relay.hitl.card(pending * 64, rid("act-1"), arguments={"script": "x" * size})
    response = relay.post()
    reply = response.json()
    assert len(response.content) <= MAX_RESPONSE_BYTES
    assert ["step" in item for item in reply["approvals"]] == [True, False, True, False, False]
    assert reply["text"] == POINTS + "".join(
        f"\n\n（代碼 {item['code']}）\n\n{BRIEF}" for item in reply["approvals"] if "step" not in item)


def test_a_step_that_no_longer_fits_beside_the_others_is_in_the_text_in_full_when_that_fits(relay):
    relay.acks = relay.steps = True
    reply, listed = waiting(relay, {"arguments": {"script": "x" * 62_000}},
                            {"arguments": {"script": "中" * 2_000}, "explanation": SAID})
    assert [item.step is None for item in listed] == [False, True]
    assert reply["text"].startswith(POINTS + f"\n\n（代碼 066836）\n\n{WHY}工具：shell") and "中" * 2_000 in reply["text"]


def test_past_three_cards_without_a_step_every_typed_command_stays_in_the_text(relay):
    """The relay shows buttons for only three of those, so the text must work alone, within one message."""
    relay.acks = relay.steps = True
    assert relay.post().json()["state"] == "running"
    for pending in "abcde":
        relay.hitl.card(pending * 64, rid("act-1"), category="mcp", target="t" * 2_000, arguments={"script": "x" * 40_000})
    reply = relay.post().json()
    assert ["step" in item for item in reply["approvals"]] == [True, False, False, False, False]
    assert reply["text"].count("允許請回覆「允許 ") == 5 and len(reply["text"].encode("utf-16-le")) <= 24_000
    assert (reply["text"].count(BRIEF.replace("助理的電腦", "t" * 2_000)), reply["text"].count(WORKBENCH_ONLY)) == (3, 1)


def test_with_the_buttons_off_the_text_still_shows_what_would_run(responses_api, signing_key, monkeypatch):
    c = relay_case(responses_api, signing_key, monkeypatch,
                   environ=environ(responses_api, **{APPROVAL_BUTTONS_ENV: "0"}))
    c.acks = c.steps = True
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"), arguments={"command": "ls"})
    reply = c.post().json()
    assert "approvals" not in reply and '參數：{"command":"ls"}' in reply["text"]


# Neal 2026-12-25: a relay whose cards say the whole step gets nothing beside them.
def test_cards_that_say_the_whole_step_leave_no_text_for_a_message_or_a_decision(relay):
    relay.acks = relay.steps = relay.one_card = True
    reply, listed = waiting(relay, {"arguments": {"command": "ls"}}, {"category": "routine", "arguments": ROUTINE})
    assert (reply["state"], reply["text"]) == ("needs_approval", "") and all(item.step for item in listed)
    decided = relay.decide("301355").json()
    assert (decided["state"], decided["text"], decided["card"]) == ("needs_approval", "", "allowed")
    assert [item["code"] for item in decided["approvals"]] == ["066836"]


@pytest.mark.parametrize("acks,steps,buttons", [(True, False, "1"), (False, True, "1"), (False, False, "1"), (True, True, "0")])
def test_the_one_card_header_changes_nothing_without_the_other_two_or_the_buttons(
        responses_api, signing_key, monkeypatch, acks, steps, buttons):
    c = relay_case(responses_api, signing_key, monkeypatch,
                   environ=environ(responses_api, **{APPROVAL_BUTTONS_ENV: buttons}))
    c.acks, c.steps = acks, steps
    assert c.post().json()["state"] == "running"
    c.hitl.card("a" * 64, rid("act-1"), arguments={"command": "ls"})
    without = c.post().json()
    c.one_card = True
    assert c.post().json() == without and without["text"]


def test_one_card_without_its_step_keeps_the_text(relay):
    relay.acks = relay.steps = True
    without, listed = waiting(relay, {"arguments": {"script": "x" * 62_000}}, {"arguments": {"script": "中" * 2_000}})
    assert [item.step is None for item in listed] == [False, True] and without["text"].startswith(POINTS)
    relay.one_card = True
    assert relay.post().json() == without


def test_beside_a_card_that_says_the_rest_an_earlier_reply_is_the_whole_text(chat):
    assert chat.post("act-1", "今天的待辦？").json()["state"] == "running"
    chat.later()
    chat.finish("act-1", "三件事。")
    chat.steps = chat.one_card = True
    assert chat.post("act-2", "清一下？").json()["state"] == "running"
    chat.hitl.card("a" * 64, rid("act-2"))
    reply = chat.post("act-2", "清一下？").json()
    assert (reply["state"], reply["text"]) == ("needs_approval", "先前的回覆：\n\n「今天的待辦？」\n\n三件事。")
    assert rid("act-1") in reply["confirm"]


# Neal 2026-12-25: a message sent while a card waited was answered with a code to type, and not with what the step does.
@pytest.mark.parametrize("headers,beside", [
    (("acks", "steps", "one_card"), ""), (("acks", "steps"), POINTS),
    (("acks",), POINTS + f"\n\n（代碼 301355）\n\n{WHY}工具：shell\n\n目標：助理的電腦\n\n參數：{{}}")])
def test_a_message_held_behind_a_waiting_card_brings_the_card_again_and_the_first_press_decides(relay, headers, beside):
    for header in headers:
        setattr(relay, header, True)
    holding(relay)
    relay.hitl.card("a" * 64, rid("act-0"), explanation=SAID)
    own, held = relay.post("act-0", "先做這個").json(), relay.post("act-1", "在嗎").json()
    assert (held["state"], held["text"]) == ("needs_approval", (HELD_LEAD + beside).strip())
    assert held["approvals"] == own["approvals"] and ("step" in held["approvals"][0]) is ("steps" in headers)
    assert rid("act-1") not in relay.env.case.remote.records
    assert relay.decide("301355", "deny", activity="second-copy").json()["card"] == "denied"
    assert relay.decide("301355", activity="first-copy").json() == decided_before("deny", "allow_once")
    assert len(relay.hitl.submitted) == 1


@pytest.mark.parametrize("became,answer", [
    ({"status": "deny", "decision": "deny", "command": SimpleNamespace(
        choice="deny", request_id="earlier", expected_rules_revision=0, expected_rules_etag=None)},
     decided_before("deny", "allow_once")),
    ({"status": "expired"}, {"state": "failed", "card": "expired", "card_only": True,
                             "text": "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。"}),
    ({}, {"state": "failed", "text": NO_CARD})])
def test_a_card_of_a_conversation_the_chat_left_says_what_became_of_it_unless_it_still_waits(relay, became, answer):
    """After /foundry_new_preview the earlier cards stay on the owner's screen."""
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("c" * 64, rid("act-9"), conversation_id="conv-before")
    vars(relay.hitl.cards["c" * 64]).update(became)
    assert relay.decide("698122").json() == {"state": "failed", "text": NO_CARD}  # a group chat
    relay.acks = True
    assert relay.decide("698122").json() == answer
    # A card that waits here takes the choice, whatever an old one with the same code would say.
    relay.hitl.card("a" * 64, rid("act-1"))
    relay.hitl.collide = True
    assert relay.decide("301355").json()["card"] == "allowed"
    assert [command.pending_id for _, command in relay.hitl.submitted] == ["a" * 64]


def test_a_decision_whose_turn_waits_for_a_next_card_gives_its_step_too(relay):
    relay.acks = relay.steps = True
    waiting(relay, {})
    relay.hitl.card("b" * 64, rid("act-1"), arguments={"command": "ls"})
    reply = relay.decide("301355").json()
    assert (reply["state"], reply["text"]) == ("needs_approval", POINTS)
    assert [item["step"]["arguments"] for item in reply["approvals"]] == [{"command": "ls"}]
