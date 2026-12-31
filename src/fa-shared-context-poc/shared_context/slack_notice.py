"""Alerts, schedules and background work reach the owner in Slack (ADR-0006 補充 2026-12-27); API-only.

The notices themselves stay as they are: who is told what, once, is decided and recorded by ``CardNotices``,
``QuestionNotices`` and ``ResultEvents``. They ask ``relays`` where an Agent's messages go and hand the message to
``sender``; with the Slack app these two are the ones here, and an Agent whose owner reads Slack gets a ``slack:`` address
in place of its Teams relay's URL. What is said there continues in Slack because the chat a notice points at
(``follow_chat``, ``Chat.ask``) is the one ``SlackEntry`` reads for the same owner.
"""

import logging
import time
from datetime import datetime, timedelta, timezone

from .errors import Problem
from .native_alert_watch import taipei
from .native_card_notice import NOTICE_HEAD, NOTICE_MORE, RelayOutcome
from .native_teams_reach import NotifyRelay, TeamsReach, reach_key
from .slack_api import Speaker, SlackError
from .slack_entry import (
    CARD_STATES, SECTION_CHARS, approval_buttons, choice_buttons, close_card, in_slack, post_card, shown_error,
    slack_chat, slack_assistants, slack_key, slack_reference, slack_words, step_text, team_links,
)

ADDRESS = "slack:"
UNTIL = "{until} 前可以決定。"
STEP_ABOVE = "要你批准的步驟在上一則，{until} 前可以決定。"
QUESTION_ABOVE = "問題在上一則，請選一個："
# Under the card, a reply reaches the assistant that asked, whoever the owner has chosen.
TYPED = "也可以在這則底下打字回答，{until} 前有效。"
CHOSEN = "{until} 前可以回答。"
WORKBENCH = "工作台：{url}"
log = logging.getLogger(__name__)


class NoticeRelays:
    """``get(agent_id)``: where the owner has this Agent's notices now, as a ``NotifyRelay``, or None. It reads the
    owner's choice each time, and raises when it cannot: a guess could send the same thing to both. For Slack it also
    saves the owner's address, which the sender of a notice reads."""

    def __init__(self, composition, records, environ, teams, clock=time.time):
        self.composition, self.teams, self.clock = composition, teams, clock
        self.links = team_links(records, composition.config.identity, clock, environ)
        self.assistants = slack_assistants(composition, self.links)

    def linked(self):
        """The owner's Slack account, or None."""
        return self.links.owner(self.composition.config.identity.human_oid)

    def get(self, agent_id):
        owner = self.linked()
        if owner is None or not in_slack(self.links, owner, self.teams, agent_id):
            return self.teams.get(agent_id)
        # An Agent added after the link has no address row yet.
        relay, links = NotifyRelay(slack_key(agent_id), ADDRESS + agent_id), self.links
        TeamsReach(links.row.records, links.chats, agent_id, reach_key(relay.relay_oid, agent_id, owner.human_oid)).remember(
            slack_reference(owner.app_id, owner.person), int(self.clock()))
        return relay

    def sent_by(self, agent_id, relay_oid):
        """The one that sent this Agent's earlier message, wherever its notices go now."""
        slack = NotifyRelay(slack_key(agent_id), ADDRESS + agent_id)
        return slack if relay_oid == slack.relay_oid else self.teams.get(agent_id)


class NoticeSender:
    """``NotifyRelayClient`` for both: a ``slack:`` address is posted here, any other goes to ``teams``."""

    def __init__(self, relays, teams, api):
        self.relays, self.teams, self.api = relays, teams, api

    def token(self, **options):
        """Slack needs no managed identity, so its failure ("") only stops a message to Teams."""
        return (None if self.teams is None else self.teams.token(**options)) or ""

    def send(self, url, body, token, **options):
        outcome = self.ask(url, body, token, **options)
        return None if outcome is None else outcome.state

    def ask(self, url, body, token, *, label="FA_CARD_NOTICE_RELAY", older=lambda: None):
        if not url.startswith(ADDRESS):
            return self.teams.ask(url, body, token, label=label, older=older) if token else None
        agent_id = url.removeprefix(ADDRESS)
        try:
            owner, assistants = self.relays.linked(), self.relays.assistants
            name = assistants.name(agent_id)
            # The address was read before the message was worded: it may be an account linked no more.
            if owner is None or name is None or slack_chat(owner.person) != body.reference["conversation"]["id"]:
                outcome = RelayOutcome(state="blocked")
            else:
                outcome = RelayOutcome(state="sent", messages=WORDED[body.kind](
                    Speaker(self.api, agent_id, name, agent_id != assistants.chosen()), owner.person.channel, body))
        except (SlackError, Problem) as error:
            log.warning("%s channel=slack code=%s", label, shown_error(error))
            if isinstance(error, SlackError) and not error.again:
                return RelayOutcome(state="blocked")  # Slack refuses it every time; the workbench still has it
            return None  # not known to be there: its claim's lease sends it again
        log.warning("%s channel=slack state=%s", label, outcome.state)
        return outcome


def _until(minutes):
    """A clock time, as Teams says it: the message is still there hours later."""
    return taipei(datetime.now(timezone.utc) + timedelta(minutes=minutes))


def _card_notice(api, channel, body):
    api.plain(channel, NOTICE_HEAD.format(count=len(body.cards) + body.more))
    sent = [post_card(api, channel, None, step_text(card) + "\n\n" + UNTIL.format(until=_until(card.minutes_left)),
                  approval_buttons(card.code), STEP_ABOVE.format(until=_until(card.minutes_left))) for card in body.cards]
    if body.more:
        api.plain(channel, "\n".join([NOTICE_MORE.format(more=body.more), *_workbench(body)]))
    return sent


def _question(api, channel, body):
    lines = [slack_words(body.question), "\n".join(f"{index}. {choice}" for index, choice in enumerate(body.choices, 1))]
    if body.minutes_left is not None:  # the API rounds a question's minutes up
        words = TYPED if body.allow_freeform or not body.choices else CHOSEN
        lines.append(words.format(until=_until(body.minutes_left - 1)))
    return [post_card(api, channel, None, "\n\n".join(filter(None, lines)), choice_buttons(body.notice, body.choices),
                  QUESTION_ABOVE)]


def _result(api, channel, body):
    api.markdown(channel, slack_words(body.text))


def _card_update(api, channel, body):
    text = step_text(body)
    close_card(api, channel, body.message, text if len(text) <= SECTION_CHARS else "要你批准的步驟在上一則。",
               body.text or CARD_STATES[body.state])


def _question_update(api, channel, body):
    close_card(api, channel, body.message, slack_words(body.question), body.text)


def _workbench(body):
    return [WORKBENCH.format(url=body.workbench_url)] if body.workbench_url else []


# By the body's ``kind``: posts it, and returns each card's ``ts`` where it has cards.
WORDED = {"card_notice": _card_notice, "question": _question, "result": _result, "card_update": _card_update,
          "question_update": _question_update}
