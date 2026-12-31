"""A notice card that waits for the owner can be decided or answered somewhere else (the workbench, another chat, its
deadline). The API can then put the outcome on that Teams card only if the relay's answer to the notice says which
message has it (``messages``). #1616 did that for the approval notice; the question and close-out card stayed
pressable after they were answered elsewhere until #1649, though #1616 already listed them as to do. This sends one
notice of every kind the relay takes, through a fake Teams, and requires ``messages`` from each that came with a button
to press. No Azure, Teams or model."""

import pytest

from test_teams_relay_notify import NOTICE, REFERENCE, RESULT, relay, relay_main  # relay: fixture

QUESTION = {"kind": "question", "reference": REFERENCE, "notice": "qn-" + "d" * 40, "question": "可以結案嗎？",
            "choices": ["同意結案", "繼續查"], "allow_freeform": False, "minutes_left": 9}
STEP = {"tool": "shell", "target": "/srv/fa/files", "arguments": {"command": "rm 舊檔.txt"}}
# One of each kind the API asks the relay to send; a kind ending in _update changes a card already sent.
SENT = {
    "card_notice": NOTICE,
    "question": QUESTION,
    "result": RESULT,
    "result with steps": {**RESULT, "text": "已處理告警。\n\n做了這些：", "steps": [STEP]},
}
PRESSABLE = {"Action.Submit", "Action.Execute"}


def kinds():
    return [kind for kind in relay_main.NOTICE.json_schema()["discriminator"]["mapping"] if not kind.endswith("_update")]


def test_every_kind_of_notice_is_sent_here():
    missing = sorted(set(kinds()) - {body["kind"] for body in SENT.values()})
    assert not missing, f"add a notice of kind {missing} to SENT, so this file checks its card can be updated"


def pressable(activity):
    found = set()

    def walk(value):
        if isinstance(value, dict):
            found.update({value.get("type")} & PRESSABLE)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    walk([attachment.content for attachment in activity.attachments or []])
    return found


@pytest.mark.parametrize("name", SENT)
def test_a_notice_with_a_button_to_press_says_where_teams_has_it(relay, name):
    sent = relay()
    sent.teams.ids = True
    answer = sent.invoke(SENT[name]).json()
    assert answer.get("state") == "sent", answer
    buttons = set().union(*map(pressable, sent.teams.sent))
    if buttons:
        assert answer.get("messages"), (
            f"a {SENT[name]['kind']} card has {sorted(buttons)} but the answer has no messages: once it is decided "
            "elsewhere the API cannot change it. Add its kind to the condition in on_invocation that returns messages")
