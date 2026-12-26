"""A message that waits behind another conversation's turn, which waits for the owner: the relay sends what that turn waits
for at once and goes on polling, so the message's own reply still comes by itself. The relay's real ASGI app against a
fake FA API and a fake Bot Connector; no Azure, Teams or model."""

import pytest

from test_teams_relay import GROUP, NOT_DISPATCHED, press, running, streams
from test_teams_relay_approval_buttons import HEAD, STEP_LINES, message, messages, refusing, rows
from test_teams_relay_invoke import host  # fixture
from test_teams_relay_one_card import FINAL, LINES, approves, asks

QUEUED = "這則收到了。助理在等你處理另一個對話的事（在下面），那件事做完才會輪到這則。"
REPLY = 200, {"state": "done", "text": "三件事。", "confirm": ["tr-1"]}


def queued(ahead):
    return 200, {**running()[1], "ahead": ahead}


@pytest.mark.parametrize("ahead, card", [
    (approves(QUEUED)[1], [HEAD, *STEP_LINES]),
    (asks(QUEUED, allow_freeform=False)[1], ["助理有問題要問你", *LINES])], ids=["approval", "question"])
def test_what_the_owner_has_to_do_first_comes_at_once_and_the_reply_later_by_itself(host, capsys, ahead, card):
    case = host(NOT_DISPATCHED, queued(ahead), queued(ahead), REPLY)
    case.press(message("今天的待辦？"))
    said, asked, reply = messages(case)
    assert (said.text, streams(said)) == (QUEUED, FINAL)  # it ends the status line
    assert rows(asked.attachments[0].content) == card
    assert (reply.text, streams(reply)) == ("三件事。", [])
    # Asked for until a reply says the message was taken, so it comes once.
    assert case.fake.aheads == [["1"], ["1"], [], [], []] and case.fake.paths[-1].endswith("/acks")
    [timing] = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FA_RELAY_TIMING ")]
    times = dict(part.split("=", 1) for part in timing.split()[1:])
    assert int(times["sent_ms"]) >= int(times["api_final_ms"])  # the reply, not what came before it


def test_what_starts_to_wait_after_the_message_was_taken_is_left_to_its_own_card(host):
    """A background card comes with its notice, and one of a turn this chat waits for with that turn's reply."""
    case = host(running(), queued(approves(QUEUED)[1]), REPLY)
    case.press(message("今天的待辦？"))
    assert [item.text for item in messages(case)] == ["三件事。"] and case.fake.aheads == [["1"], [], [], []]


@pytest.mark.parametrize("refused", [lambda item: item.text == QUEUED, lambda item: item.attachments,
                                     lambda item: item.text != "三件事。"], ids=["text", "card", "both"])
def test_a_teams_that_does_not_take_it_never_costs_the_message_its_reply(host, refused):
    case = host(queued(approves(QUEUED)[1]), REPLY)
    refusing(case, refused)
    case.press(message("今天的待辦？"))
    assert messages(case)[-1].text == "三件事。" and case.fake.paths[-1].endswith("/acks")


@pytest.mark.parametrize("ahead", [{"state": "needs_approval"}, {"text": QUEUED}, ["1"], QUEUED])
def test_a_malformed_one_is_left_out(host, ahead):
    case = host(queued(ahead), REPLY)
    case.press(message("今天的待辦？"))
    assert [item.text for item in messages(case)] == ["三件事。"]


@pytest.mark.parametrize("sent", [
    message("今天的待辦？", kind="groupChat", conversation=GROUP), message("允許 123456"), message(value=press()),
    message("/foundry_new_preview")], ids=["group", "typed-approval", "press", "new-chat"])
def test_only_an_ordinary_message_in_a_one_to_one_chat_asks_for_it(host, sent):
    case = host(queued(approves(QUEUED)[1]), (200, {"state": "done", "text": "好。"}))
    case.press(sent)
    assert not any(case.fake.aheads) and [item.text for item in messages(case)] == ["好。"]
