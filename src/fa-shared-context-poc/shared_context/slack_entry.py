"""Talking to the assistants from Slack (ADR-0006 補充 2026-12-27); API-only, off unless ``FA_SLACK_KEY`` is set.

Slack calls the API itself (Events API and interactivity), so this is an entry of its own beside the Teams relay, with
Slack's signature and the owner's confirmed link (``slack_link``) in place of an Entra token. Everything after that
check is ``TeamsRelay``, called in process: the same deduplication, order, conversations, approvals and late replies.

Slack wants its 2xx within three seconds, and a turn takes minutes. So a request only saves what the owner sent
(``SlackInbox``, before the 200: Slack sends again what got none), and one loop asks ``TeamsRelay`` about each saved item
until its reply is final, posts it, then acknowledges it. Nothing is lost with the process: the next one reads the rows.
A reply is posted at least once: one cut off between the post and its record goes out again.

All assistants of the Team share one Slack app, so one direct-message channel. A message there goes to the assistant the
owner chose in the workbench; a reply under an assistant's message, and a press on its card, go to that one.

In a channel only the owner commands an assistant, by mentioning the app. Each channel thread is an FA chat of its own,
and stays with the assistant that first answered it. The
turn's own result goes straight into that thread (Neal 2026-12-27), under a fixed sentence that says how far it is
(``PROGRESS``). Everything else a reply may hold is the owner's alone and goes to a thread of the owner's direct messages
(``SlackRoom``): approvals, questions, notices and the replies of other conversations.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
import re
import time
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlencode

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import Field, ValidationError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .behavior_api import _body, _principal_dependency, _response
from .behavior_native_turn_wire import SLOT_NOTICE_KINDS, owner_time_zone
from .behavior_wire import WireModel
from .errors import Problem
from .models import ID_PATTERN
from .native_background import BackgroundLoop
from .native_card_notice import WORKBENCH_URL_ENV, step_json, workbench_url
from .native_hitl_wire import _switch, card_notice_enabled, result_notice_enabled
from .native_result_notice import ALERT_RESULT_NOTICE_ENV
from .native_teams_reach import RelayReference, TeamsReach, notify_relays, reach_key
from .native_teams_relay import (
    CHAT_PARTITION, MAX_CARD_ROUTINES, RELAY_PREFIX, TEXT as RELAY_TEXT, Chat, RelayAck, RelayAnswer, RelayDecision,
    RelayReply, RelayReset, RelayRoutineStop, RelayTurn, TeamsRelay, _id, teams_relay_agents, visible,
)
from .slack_api import (
    MARKDOWN_CHARS, SlackApi, SlackError, Speaker, escape, signed_in, speaker_of, split, typed, verify,
)
from .slack_link import (
    STATE, LinkChange, LinkedAccount, LinkOffer, Links, LinkView, Person, ShownAccount, SlackId, nonce,
)
from .slack_setup import CONFIG_TOKEN, KEY_ENV, create_app, install_url, installed, manifest, revoke, vault
from .team_chat import Assistants, Row
from .team_mcp import authorize_team_owner

PREFIX = "/slack/v1"
CALLBACK = PREFIX + "/oauth"
LINK_PARTITION = "slack-link-v1-{tenant}-{team}"
# Opens the workbench at its Slack page; what a sign-in brought back follows after ``=``.
PAGE = "#slack"
MAX_REQUEST_BYTES = 512 * 1024
POLL_SECONDS, SLOW_POLL_SECONDS, SLOW_AFTER_SECONDS = 2, 15, 300
# Every Agent's row is read again this often, for what another API process saved while this one started.
SCAN_SECONDS = 60
# A post still running holds its item this long; past it the process that was posting is gone.
SENDING_SECONDS = 180
# How long an item is tried without one answer from FA, or without Slack taking its reply.
GIVE_UP_SECONDS = 600
MAX_AGE_SECONDS = 24 * 3600
RECENT, ROOMS = 64, 32
NEW_CHAT = "新對話"
# What the relay's texts offer besides the buttons.
COMMAND = re.compile(r"(允許|拒絕)\s+([0-9]{6})")
BUTTON_CHARS, SECTION_CHARS = 75, 2_900
TEXT = {
    "stranger": "這裡的助理只回應主人。你就是主人的話，按「連結帳號」到工作台連結這個 Slack 帳號，就能在這裡找助理。",
    "linked": "連結好了。直接在這裡打字就會找我；要換一位助理，請到工作台那位助理的「設定 → Slack」。",
    "gone": "這位助理已經停用，這則沒有送出。要找別的助理，請到工作台那位助理的「設定 → Slack」，按「讓 Slack 找這位助理」。",
    "retired": "這位助理已經停用，這則不會再有回覆。",
    "unplaced": "看不出這一串是哪位助理的，這則沒有送出。請直接在對話裡傳，不要回在這則底下。",
    "text_only": "這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。",
    "full": "這則沒有收下：可能太長，或前面還有很多訊息在處理。請縮短，或等助理回覆後再傳一次。",
    "unconfirmed": "暫時無法確認助理有沒有收到；請先到工作台查看，再決定要不要重傳。",
    "unposted": "這則的回覆送不到 Slack，請到工作台查看。",
    "aged": "這件事超過一天還沒有結果，這裡不再等它；請到工作台查看。",
    "channel_stranger": "這個助理在頻道裡只聽主人的，所以你的訊息沒有送給它；它貼在這裡的進度和結果你都看得到。"
                        "你就是主人的話，請先私訊我，按「連結帳號」。",
    "channel_empty": "請在 @FA 的同一則訊息裡寫要助理做什麼。",
    "room": "你在 <#{channel}> 找我：{text}\n要你批准或回答的都在這一串，之後的結果會貼到頻道。你在這裡接著問，回答只會出現在這裡；"
            "但這裡和頻道是同一段對話，之後在頻道 @FA，它可能會提到這裡說過的事。",
    "unshared": "上面的結果貼不到頻道。請確認助理還在那個頻道裡；要分享的話，請自己複製過去。",
    "routines": "目前生效中的排程在下面，按「停用」就會停用那一份。",
    "routines_more": "一次最多列出 {count} 份；停用一些之後再傳一次「停用排程」，就會看到其他的。",
}
# What a channel sees besides results: nothing in them comes from the turn.
PROGRESS = {
    "running": "收到，正在處理。需要批准的步驟只會問主人。",
    "needs_approval": "做到一半，有一步要由主人決定。",
    "held": "這則還沒開始：主人要先處理前一件事，再 @ 一次。",
    "done": "處理完了，結果在下面。",
    "ended": "這則沒有結果可以貼在這裡，細節在主人的私訊或工作台。",
}
# Goes with a channel's message to the Agent, which cannot see otherwise who reads its answer.
CHANNEL_NOTE = "\n\n（這則來自 Slack 頻道。你的回覆會直接貼在頻道的討論串，其他人也看得到。）"
CARD_STATES = {"allowed": "✅ 已允許", "denied": "已拒絕", "handled": "已經處理過", "expired": "已過期", "answered": "✅ 已回答"}
log = logging.getLogger(__name__)


class SlackItem(WireModel):
    """One message or press the owner sent, until its reply is in Slack. ``channel`` and ``thread`` are always in the
    owner's direct messages; ``chat`` is the FA chat it belongs to. ``source`` and ``source_thread``: the channel and its
    thread, for a message that stands there."""

    id: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    kind: Literal["message", "decision", "answer", "routine"]
    at: int
    user: SlackId
    channel: SlackId
    chat: Annotated[str, Field(max_length=512)]
    thread: str | None = None
    source: SlackId | None = None
    source_thread: str | None = None
    # The message itself, or the one whose button was pressed and what that one says.
    ts: str
    text: str
    value: str = ""
    seen: bool = False
    # What the pressed card says already, and whether what this message waits behind was shown.
    card: str | None = None
    ahead: bool = False
    sending_at: int | None = None


class SlackRoom(WireModel):
    """One ``turn`` the owner started in a channel's thread (``chat``). ``ts``: the thread in the owner's direct messages
    ``home`` that holds what only the owner may see of that channel thread, once there is any."""

    chat: Annotated[str, Field(max_length=512)]
    channel: SlackId
    thread: str
    home: SlackId
    ts: str | None = None
    turn: Annotated[str, Field(pattern=ID_PATTERN)]
    # The channel's message that says how far the turn is (``PROGRESS``), and how many parts of its result stand there.
    status: str | None = None
    sent: int = 0


class SlackInbox(WireModel):
    kind: Literal["fa_slack_inbox"] = "fa_slack_inbox"
    agent_id: Annotated[str, Field(pattern=ID_PATTERN)]
    items: tuple[SlackItem, ...] = ()
    # Finished ones, so a late retry of Slack's is not answered twice.
    recent: tuple[str, ...] = ()
    # The newest turns of channel threads; a thread with none left here gets a new one in the direct messages.
    rooms: tuple[SlackRoom, ...] = ()

    def room(self, home, **fields):
        """A turn of the owner's ``home`` with these ``fields``."""
        return next((one for one in self.rooms if one.home == home
                     and all(getattr(one, name) == value for name, value in fields.items())), None)

    def with_rooms(self, fields, **update):
        """This row with ``update`` in every room that has these ``fields``."""
        return self.model_copy(update={"rooms": tuple(
            one.model_copy(update=update) if all(getattr(one, name) == value for name, value in fields.items()) else one
            for one in self.rooms)})


def slack_key(agent_id):
    """What stands for this Agent in Slack where a Teams relay has its Entra ``oid``; never one (not a UUID)."""
    return "slack-" + hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:40]


def slack_chat(person, thread=None):
    """The FA chat of ``person``'s channel; in a channel others read, each ``thread`` is one."""
    return ":".join(filter(None, ("slack", person.workspace, person.channel, thread)))


def item_id(kind, channel, ts, value="", sent=""):
    return hashlib.sha256("|".join((kind, channel, ts, value, sent)).encode("utf-8")).hexdigest()[:40]


def slack_reference(app_id, person):
    """``person``'s direct messages as the address a notice is sent to."""
    return RelayReference.model_validate({
        "serviceUrl": "https://slack.com", "bot": {"id": app_id},
        "conversation": {"id": slack_chat(person), "tenantId": person.workspace, "conversationType": "personal"}})


def team_links(records, identity, clock, environ):
    """shortcut: an API serves one Team, so a Slack request needs no lookup of whose it is; with more Teams, index the
    links by Slack account."""
    own, chats = (partition.format(tenant=identity.tenant_id, team=identity.team_id)
                  for partition in (LINK_PARTITION, CHAT_PARTITION))
    return Links(records, own, chats, identity.team_id, clock, vault(environ))


def teams_reached(links, teams, agent_id, human_oid):
    """Whether FA can write to the owner in Teams as this assistant: it has a relay in ``teams`` (``notify_relays``) and
    the owner has written there."""
    relay = teams.get(agent_id)
    return relay is not None and TeamsReach(links.row.records, links.chats, agent_id, reach_key(
        relay.relay_oid, agent_id, human_oid)).load()[0] is not None


def in_slack(links, owner, teams, agent_id):
    """Whether this assistant's notices come to the linked ``owner``'s Slack. Notices that arrive somewhere stay there
    until the owner moves them, and a place that cannot be reached yet gets none."""
    return agent_id not in owner.notices or not teams_reached(links, teams, agent_id, owner.human_oid)


def slack_assistants(composition, links):
    return Assistants(composition, links.row.records, links.chats, "slack")


def followable(chat, conversation_id):
    """Whether ``chat``, a ``Chat``, may continue this conversation of another: a channel's thread continues none, and
    none continues a channel's thread, whose next answer there would know what was said in private."""
    if chat.chat[1].count(":") == 3:
        return False
    rooms = Row(chat.records, chat.partition, "si-", SlackInbox, agent_id=chat.agent_id).load()[0].rooms
    return all(Chat.in_partition(chat.records, chat.partition, chat.agent_id, chat.chat[0], thread).conversation_id()
               != conversation_id for thread in {room.chat for room in rooms})


def shown_error(error):
    return error.body["error"]["code"] if isinstance(error, Problem) else getattr(error, "code", type(error).__name__)


def section(text):
    """``text`` as it is, line by line. Not ``plain_text``: Slack shows its line breaks as spaces (dev 2026-12-28)."""
    return {"type": "rich_text", "elements": [
        {"type": "rich_text_section", "elements": [{"type": "text", "text": text[:SECTION_CHARS]}]}]}


def section_text(blocks):
    """What ``section`` was given, from a message Slack sends back."""
    return "".join(part["text"] for block in blocks if block["type"] == "rich_text"
                   for line in block["elements"] for part in line["elements"])


def title(text):
    """Whose card it is, apart from what the card asks."""
    return {"type": "context", "elements": [{"type": "plain_text", "text": text, "emoji": False}]}


def button(label, action, value, style=None):
    label = label if len(label) <= BUTTON_CHARS else label[:BUTTON_CHARS - 1] + "…"
    return {"type": "button", "text": {"type": "plain_text", "text": label, "emoji": False}, "action_id": action,
            "value": value, **({"style": style} if style else {})}


def step_text(step):
    """What an approval would run, exactly and in full."""
    return "\n".join(filter(None, [
        step_json(step), step.subject and "資源：" + visible(step.subject),
        getattr(step, "schedule", None) and "排程：" + visible(step.schedule),
        "不確定有沒有執行。" if getattr(step, "uncertain", False) else ""]))


def post_card(api, channel, thread, text, buttons, above=""):
    """``text`` over its ``buttons``; the message's ``ts``. A text longer than a card holds goes out whole right before
    a card that says ``above``."""
    if len(text) > SECTION_CHARS:
        api.plain(channel, text, thread)
        text = above
    head = api.head(thread)
    # The press comes back with this ``block_id``.
    actions = [{"type": "actions", "block_id": api.agent_id, "elements": buttons}] if buttons else []
    return api.post(channel, thread, text=escape(f"{head}\n{text}"), blocks=[title(head), section(text), *actions])["ts"]


def close_card(api, channel, ts, text, state):
    """The card ``ts`` without its buttons, saying ``state``."""
    text = f"{text[:SECTION_CHARS - len(state) - 2]}\n\n{state}"
    api.call("chat.update", channel=channel, ts=ts, text=escape(f"{api.title}\n{text}"),
             blocks=[title(api.title), section(text)])


def slack_words(text):
    """Slack takes what starts with ``/`` for a command of its own and never sends it to FA."""
    return text.replace("/foundry_new_preview", NEW_CHAT)


def approval_buttons(code):
    return [button("允許", "fa_allow_once", code, "primary"), button("拒絕", "fa_deny", code, "danger")]


def choice_buttons(notice, choices):
    return [button(f"{index}. {choice}", f"fa_answer_{index}", f"{notice}:{index}")
            for index, choice in enumerate(choices, 1)]


class SlackEntry(BackgroundLoop):
    def __init__(self, composition, records, links, relay, workbench, *, teams=None, clock=time.time,
                 transport=None, sleep=time.sleep):
        self.composition, self.records, self.links, self.relay = composition, records, links, relay
        self.workbench = workbench
        self.identity = composition.config.identity
        self.assistants = slack_assistants(composition, self.links)
        # The Agents with a relay that can send notices into Teams.
        self.teams, self.clock = teams or {}, clock
        self.api = SlackApi(links.bot_token, transport, sleep)
        self.hurry = SlackApi(links.bot_token, transport, sleep, hurry=True)
        self._task = self._executor = None
        self._stopping = False
        # In memory: which rows to look at, when each item is asked about next and since when it got no answer.
        self._open, self._scan_at, self._next, self._failing = set(), 0, {}, {}

    def owner(self):
        return self.links.owner(self.identity.human_oid)

    def inbox(self, agent_id):
        return Row(self.records, self.links.chats, "si-", SlackInbox, agent_id=agent_id)

    # What Slack sent, after its signature was checked.

    def event(self, payload, last=False):
        """Save the owner's message; the reply to post now, as ``say`` takes it, or None. ``last``: Slack will not send
        it again."""
        event = payload.get("event")
        if (payload.get("type") != "event_callback" or not isinstance(event, dict) or event.get("bot_id")):
            return None
        if event.get("type") == "app_mention":
            return self._mention(payload, event)
        if (event.get("type") != "message" or event.get("channel_type") != "im"
                or event.get("subtype") not in (None, "file_share", "thread_broadcast")):
            return None  # never the app's own message, an edit or a deletion: each would be a turn
        person, ts, text = _person(payload.get("team_id"), event.get("user"), event.get("channel")), event.get("ts"), event.get("text")
        if person is None or not isinstance(ts, str) or not isinstance(text, str):
            return None
        thread = event.get("thread_ts") if isinstance(event.get("thread_ts"), str) else None
        owner = self.owner()
        if owner is None or owner.person != person:
            return person.channel, thread, TEXT["stranger"], None, True
        if event.get("files") or event.get("subtype") == "file_share":
            return person.channel, thread, TEXT["text_only"]
        if not text.strip():
            return None
        try:
            agent_id = (thread and speaker_of(self.hurry, person.channel, thread)
                        or self._holder(item_id("message", person.channel, ts), thread=thread) or self.assistants.chosen())
        except SlackError as error:
            log.warning("FA_SLACK_SPEAKER_UNKNOWN code=%s", error.code)
            if error.again and not last:
                raise Problem(503, "SLACK_UNAVAILABLE", "Slack did not say whose thread this is") from None
            return person.channel, thread, TEXT["unplaced"]
        return self._accept(agent_id, person, "message", ts, typed(text), thread=thread)

    def _mention(self, payload, event):
        """Someone wrote @FA in a channel. Only the owner's becomes a turn, and only that message is read: what others
        wrote in the thread is neither fetched nor sent to the assistant."""
        channel, user, ts, text = (event.get(name) for name in ("channel", "user", "ts", "text"))
        person = _person(payload.get("team_id"), user, channel)
        if person is None or not isinstance(ts, str) or not isinstance(text, str):
            return None
        thread = event.get("thread_ts") if isinstance(event.get("thread_ts"), str) else None
        owner = self.owner()
        if owner is None or (owner.person.workspace, owner.person.user) != (person.workspace, person.user):
            return channel, thread, TEXT["channel_stranger"], user
        if event.get("files"):
            return owner.person.channel, None, TEXT["text_only"]
        bots = {one.get("user_id") for one in payload.get("authorizations") or () if isinstance(one, dict)}
        text = re.sub(r"<@(\w+)(?:\|[^>]*)?>", lambda match: "" if match[1] in bots else match[0], text).strip()
        if not text:
            return channel, thread, TEXT["channel_empty"], user
        root = thread or ts
        chat = slack_chat(person, root)
        agent_id = self._holder(item_id("message", channel, ts), chat) or self.assistants.chosen()
        return self._accept(agent_id, owner.person, "message", ts, typed(text), thread=None,
                            source=channel, source_thread=root, chat=chat)

    def press(self, payload):
        """Save the owner's press of a button; the reply to post now, or None."""
        action = (payload.get("actions") or [None])[0]
        message = payload.get("message")
        if (payload.get("type") != "block_actions"
                or not isinstance(action, dict) or not isinstance(message, dict)):
            return None
        person = _person(*((payload.get(name) or {}).get("id") for name in ("team", "user", "channel")))
        name, value, at, agent_id, ts = (*map(action.get, ("action_id", "value", "action_ts", "block_id")), message.get("ts"))
        if person is None or not all(isinstance(item, str) for item in (name, value, at, agent_id, ts)):
            return None
        kind = ("decision" if name in {"fa_allow_once", "fa_deny"} else "answer" if name.startswith("fa_answer_") else
                "routine" if name.startswith("fa_stop_") else None)
        if kind is None:
            return None
        owner = self.owner()
        thread = message.get("thread_ts") if isinstance(message.get("thread_ts"), str) else None
        if owner is None or owner.person != person:
            return person.channel, thread, TEXT["stranger"], None, True
        try:
            shown = section_text(message["blocks"])
        except (KeyError, TypeError):
            shown = ""
        shown = shown or message.get("text")
        value = f"{name.removeprefix('fa_')}:{value}" if kind == "decision" else value
        return self._accept(agent_id, person, kind, ts, shown if isinstance(shown, str) else "", thread=thread,
                            value=value, sent=at)

    def _holder(self, item, chat=None, thread=None):
        """The assistant that already has the message ``item``, which Slack sent again after the owner chose another one,
        the channel's thread ``chat``, or an open message in ``thread`` of the direct messages; None when none has."""
        for agent_id in self.assistants.ever():
            inbox, _ = self.inbox(agent_id).load()
            if (item in inbox.recent or any(one.id == item or one.chat == chat or thread and one.thread == thread for one in inbox.items)
                    or any(room.chat == chat for room in inbox.rooms)
                    or chat and Chat.in_partition(self.records, self.links.chats, agent_id, slack_key(agent_id),
                                                  chat).conversation_id()):
                return agent_id
        return None

    def _accept(self, agent_id, person, kind, ts, text, *, thread, value="", sent="", source=None,
                source_thread=None, chat=None):
        """``person``: the linked account in its direct messages."""
        if self.assistants.name(agent_id) is None:
            return person.channel, thread, TEXT["gone"]
        inbox = self.inbox(agent_id)
        if chat is None:
            room = inbox.load()[0].room(person.channel, ts=thread) if thread else None
            chat = slack_chat(person) if room is None else room.chat
        item = SlackItem(
            id=item_id(kind, source or person.channel, ts, value, sent), kind=kind, at=int(self.clock()),
            user=person.user, channel=person.channel, chat=chat, thread=thread, source=source, source_thread=source_thread, ts=ts, text=text, value=value)

        def add(inbox):
            if item.id in inbox.recent or any(known.id == item.id for known in inbox.items):
                return inbox
            return inbox.model_copy(update={"items": (*inbox.items, item)})

        try:
            inbox.change(add)
        except Problem as error:
            if error.body["error"]["code"] != "STATE_TOO_LARGE":
                raise
            # shortcut: one 48 KiB row holds every open item of an Agent, about 16,000 Chinese characters; give each
            # item a row of its own when owners meet this.
            return person.channel, thread, TEXT["full"]
        self._open.add(agent_id)
        log.warning("FA_SLACK_ACCEPTED agent_id=%s kind=%s item=%s", agent_id, kind, item.id[:12])
        return None

    def say(self, channel, thread, text, only=None, link=False, api=None):
        """``text`` in ``channel``, or there to the account ``only`` alone; with a button to the workbench's page when
        ``link``. The button holds no secret: whoever opens it still needs the owner's Entra sign-in."""
        try:
            if link:
                go = {**button("連結帳號", "fa_link", "link", "primary"), "url": self.workbench + PAGE}
                self.api.post(channel, thread, text=escape(text), blocks=[
                    section(text), {"type": "actions", "elements": [go]}])
            elif only is None:
                (api or self.api).plain(channel, text, thread)
            else:
                self.api.only(channel, only, text, thread)
        except SlackError as error:
            log.warning("FA_SLACK_POST_FAILED code=%s", error.code)

    # The loop.

    def start(self):
        if self._task is None:
            self._stopping = False
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fa-slack")
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self):
        loop = asyncio.get_running_loop()
        while not self._stopping:
            try:
                await loop.run_in_executor(self._executor, self.tick)
            except Exception as error:
                log.error("FA_SLACK_TICK_FAILED exception_type=%s", type(error).__name__)
            await asyncio.sleep(POLL_SECONDS)

    def tick(self):
        """Ask about every open item once. shortcut: one thread for every Agent's items; one per Agent when many
        assistants are used from Slack at the same time."""
        now = self.clock()
        if now >= self._scan_at:
            self._open.update(self.assistants.ever())
            self._scan_at = now + SCAN_SECONDS
        for agent_id in sorted(self._open):
            if self._stopping:
                return
            self._open.discard(agent_id)  # first: an item accepted from here on puts it back
            try:
                left = self._work(agent_id)
            except Exception as error:
                log.warning("FA_SLACK_INBOX_FAILED agent_id=%s code=%s", agent_id, shown_error(error))
                left = True
            if left:
                self._open.add(agent_id)

    def _work(self, agent_id):
        inbox = self.inbox(agent_id)
        items = inbox.load()[0].items
        if not items:
            return False
        owner, name = self.owner(), self.assistants.name(agent_id)
        api = Speaker(self.api, agent_id, name or "已停用的助理", agent_id != self.assistants.chosen())
        self.relay.agents[slack_key(agent_id)] = agent_id
        for item in items:
            now = self.clock()
            if item.sending_at is not None and now - item.sending_at < SENDING_SECONDS or now < self._next.get(item.id, 0):
                continue
            self._next[item.id] = now + (POLL_SECONDS if now - item.at < SLOW_AFTER_SECONDS else SLOW_POLL_SECONDS)
            if owner is None or (owner.person.user, owner.person.channel) != (item.user, item.channel):
                self._finish(inbox, item)  # unlinked since: neither run nor answered
                self._ended(api, inbox, item)
                continue
            if name is None:
                self._finish(inbox, item)
                self.say(item.channel, item.thread, TEXT["retired"], api=api)
                self._ended(api, inbox, item)
                continue
            try:
                self._step(api, inbox, item, owner)
            except Exception as error:
                since = self._failing.setdefault(item.id, now)
                # Later each time: a reply that is cut off half way starts again from its first part.
                self._next[item.id] = now + min(max(POLL_SECONDS, now - since), 60)
                log.warning("FA_SLACK_ITEM_FAILED agent_id=%s item=%s code=%s", agent_id, item.id[:12], shown_error(error))
                if now - since >= GIVE_UP_SECONDS or isinstance(error, SlackError) and not error.again:
                    # Not acknowledged, so a reply that did exist comes with the owner's next message.
                    self._finish(inbox, item)
                    try:
                        item = self._private(api, inbox, item)
                    except SlackError:
                        pass  # said outside a thread then, if at all
                    self.say(item.channel, item.thread,
                             TEXT["unposted" if isinstance(error, SlackError) else "unconfirmed"], api=api)
                    self._ended(api, inbox, item)
        return bool(items)

    def _set(self, inbox, item, **fields):
        """``item`` with ``fields``, saved while its row still has it."""
        inbox.change(lambda row: row.model_copy(update={"items": tuple(
            one.model_copy(update=fields) if one.id == item.id else one for one in row.items)}))
        return item.model_copy(update=fields)

    def _finish(self, inbox, item):
        inbox.change(lambda row: row.model_copy(update={
            "items": tuple(one for one in row.items if one.id != item.id),
            "recent": (*(one for one in row.recent if one != item.id), item.id)[-RECENT:]}))
        self._next.pop(item.id, None)
        self._failing.pop(item.id, None)

    def _announce(self, api, inbox, item, rid):
        """Tell the channel once that the turn ``rid`` its message ``item`` starts was taken."""
        if item.source is None or item.seen or inbox.load()[0].room(item.channel, turn=rid) is not None:
            return
        try:
            status = self.api.post(item.source, item.source_thread, text=escape(api.title) + PROGRESS["running"])["ts"]
        except SlackError as error:  # the turn goes on, only the channel does not see how far it is
            log.warning("FA_SLACK_PROGRESS_FAILED code=%s", error.code)
            status = None
        room = SlackRoom(chat=item.chat, channel=item.source, thread=item.source_thread, home=item.channel, turn=rid,
                         status=status)
        inbox.change(lambda row: row.model_copy(update={"rooms": (*row.rooms, room)[-ROOMS:]}))

    def _private(self, api, inbox, item):
        """``item`` with the thread for what only the owner may see: a channel thread's opens with the first of it."""
        if item.source is None or item.thread is not None:
            return item
        ts = next((one.ts for one in inbox.load()[0].rooms if one.home == item.channel and one.chat == item.chat
                   and one.ts is not None), None)
        if ts is None:
            shown = item.text if len(item.text) <= 300 else item.text[:300] + "…"
            ts = api.post(item.channel, text=escape(api.title) + TEXT["room"].format(
                channel=item.source, text=escape(shown)))["ts"]
        inbox.change(lambda row: row.with_rooms({"home": item.channel, "chat": item.chat}, ts=ts))
        return self._set(inbox, item, thread=ts)

    def _share(self, inbox, room, text):
        """The turn's result in its channel's thread; whether it stands there. Cut off, it goes on after the last part
        that arrived. A mention in it reaches no one."""
        parts = split(re.sub(r"<(?=[!@#])", "<\u200b", text), MARKDOWN_CHARS)
        try:
            for sent, part in enumerate(parts[room.sent:], room.sent + 1):
                self.api.post(room.channel, room.thread, markdown_text=part)
                inbox.change(lambda row: row.with_rooms({"home": room.home, "turn": room.turn}, sent=sent))
        except SlackError as error:
            if error.again:
                raise
            log.warning("FA_SLACK_CHANNEL_FAILED code=%s", error.code)
            return False
        return True

    @staticmethod
    def _progress(api, room, state):
        """The channel's own message says ``PROGRESS[state]``."""
        if room.status is None:
            return
        try:
            api.call("chat.update", channel=room.channel, ts=room.status, text=escape(api.title) + PROGRESS[state])
        except SlackError as error:
            log.warning("FA_SLACK_PROGRESS_FAILED code=%s", error.code)

    def _ended(self, api, inbox, item):
        """Nothing more comes for the turn ``item`` started in a channel, if it did."""
        room = inbox.load()[0].room(item.channel, turn=self._rid(api.agent_id, item))
        if room is not None and not room.sent:
            self._progress(api, room, "ended")

    @staticmethod
    def _rid(agent_id, item):
        return _id(RELAY_PREFIX, slack_key(agent_id), item.chat, item.id)

    def _step(self, api, inbox, item, owner):
        agent_id = api.agent_id
        rid = self._rid(agent_id, item)
        self._announce(api, inbox, item, rid)
        if not item.seen and item.kind == "message":
            try:
                api.call("reactions.add", channel=item.source or item.channel, timestamp=item.ts, name="eyes")
            except SlackError as error:  # the owner misses only the sign that it arrived
                log.warning("FA_SLACK_REACTION_FAILED agent_id=%s code=%s", agent_id, error.code)
            item = self._set(inbox, item, seen=True)
        try:
            reply = self._ask(agent_id, item, owner)
        except (Problem, ValidationError) as error:
            if isinstance(error, Problem) and error.status >= 500:
                raise
            log.warning("FA_SLACK_REFUSED agent_id=%s item=%s code=%s", agent_id, item.id[:12], shown_error(error))
            reply = RelayReply(state="failed", text=TEXT["unconfirmed"])
        if reply.state == "running" and self.clock() - item.at >= MAX_AGE_SECONDS:
            reply = RelayReply(state="failed", text=TEXT["aged"])
        if reply.state == "running":
            if reply.ahead is not None and not item.ahead:
                item = self._private(api, inbox, item)
                self._post(api, item, reply.ahead)
                item = self._set(inbox, item, ahead=True)
            self._mark(api, inbox, item, reply)
            self._failing.pop(item.id, None)
            return
        carried = {rid, *(reply.confirm or ())}
        results = {one: self.relay.result(slack_key(agent_id), one.chat, owner.human_oid, one.turn)
                   for one in inbox.load()[0].rooms if one.home == item.channel and one.turn in carried}
        item = self._set(inbox, item, sending_at=int(self.clock()))
        try:
            on_card = self._mark(api, inbox, item, reply)
            shared = {one: text is not None and self._share(inbox, one, text) for one, text in results.items()}
            # A mention's reply that is only its own result stands in the channel already.
            answered = item.source is not None and any(shared[one] and text == reply.text for one, text in results.items())
            if not (reply.card_only and on_card or answered):
                item = self._private(api, inbox, item)
                self._post(api, item, reply)
            if any(text is not None and not shared[one] for one, text in results.items()):
                api.plain(item.channel, TEXT["unshared"], item.thread)
        except SlackError:
            self._set(inbox, item, sending_at=None)
            raise
        if reply.confirm:
            try:
                self.relay.ack(slack_key(agent_id), RelayAck(
                    chat_id=item.chat, user_oid=owner.human_oid, request_ids=reply.confirm))
            except Problem as error:  # it stays recorded and comes again with a later message
                log.warning("FA_SLACK_ACK_FAILED agent_id=%s code=%s", agent_id, shown_error(error))
        self._finish(inbox, item)
        waits = "held" if RELAY_TEXT["held"] in reply.text else "needs_approval"
        for one in results:
            self._progress(api, one, "done" if shared[one] else
                           waits if one.turn == rid and reply.state == "needs_approval" else "ended")
        notice = reply.environment_notice
        if notice is not None and notice.kind in SLOT_NOTICE_KINDS:
            self.relay.clear_notice(slack_key(agent_id), notice)
        log.warning("FA_SLACK_REPLIED agent_id=%s kind=%s item=%s state=%s", agent_id, item.kind, item.id[:12], reply.state)

    def _ask(self, agent_id, item, owner):
        """``TeamsRelay``'s reply to ``item``: the same call on every poll. ``user_oid`` is the owner this account was
        linked by, which ``TeamsRelay`` compares with the Team's owner now."""
        key = slack_key(agent_id)
        sender = {"activity_id": item.id, "chat_id": item.chat, "user_oid": owner.human_oid}
        if item.kind == "decision":
            choice, code = item.value.split(":")
            return self.relay.decision(key, RelayDecision(**sender, choice=choice, code=code), catch_up=True, steps=True)
        if item.kind == "answer":
            notice, pick = item.value.split(":")
            return self.relay.answer(key, RelayAnswer(**sender, notice=notice, pick=pick), steps=True)
        if item.kind == "routine":
            return self.relay.stop_routines(key, RelayRoutineStop(**sender, routines=(item.value,)))
        if command := COMMAND.fullmatch(item.text.strip()):
            return self.relay.decision(key, RelayDecision(
                **sender, choice="allow_once" if command[1] == "允許" else "deny", code=command[2]), catch_up=True, steps=True)
        if item.text.strip() == NEW_CHAT:
            return self.relay.reset(key, RelayReset(**sender))
        return self.relay.turn(key, RelayTurn(**sender, text=item.text), note=CHANNEL_NOTE if item.source else "", catch_up=True, steps=True, ahead=True,
                               time_zone=owner_time_zone([owner.time_zone] if owner.time_zone else []))

    def _mark(self, api, inbox, item, reply):
        """The pressed card says what became of it, once; whether it does. A routine's card has other buttons to keep."""
        state = CARD_STATES.get(reply.card)
        if item.kind not in {"decision", "answer"} or state is None:
            return False
        if item.card == reply.card:
            return True
        try:
            close_card(api, item.channel, item.ts, item.text, reply.text if reply.card_only else state)
        except SlackError as error:
            if error.again:
                raise
            log.warning("FA_SLACK_CARD_KEPT code=%s", error.code)
            return False
        self._set(inbox, item, card=reply.card)
        return True

    @staticmethod
    def _post(api, item, reply):
        """``reply`` in the item's chat: the text, then the buttons it speaks of. A step to approve is shown exactly as
        it is, never as Markdown, which could hide a part of it."""
        text = slack_words(reply.text)
        at = item.channel, item.thread
        if reply.routines is not None:
            items = reply.routines.items
            more = [TEXT["routines_more"].format(count=len(items))] if len(items) == MAX_CARD_ROUTINES else []
            api.plain(at[0], "\n\n".join([TEXT["routines"], *more]), at[1])
            for index, routine in enumerate(items):
                post_card(api, *at, routine.title, [button("停用", f"fa_stop_{index}", routine.key, "danger")])
            return
        if reply.approvals or reply.question is not None:
            api.plain(at[0], text, at[1])
        else:
            api.markdown(at[0], text, at[1])
        for approval in reply.approvals or ():
            head = f"要你批准的步驟（代碼 {approval.code}）"
            if approval.step is None:
                api.plain(at[0], "有一步要你批准，但太長，這裡放不下；請到工作台看完整內容再決定。", at[1])
            else:
                post_card(api, *at, f"{head}\n{step_text(approval.step)}", approval_buttons(approval.code),
                          head + "的完整內容在上一則。")
        if reply.question is not None:
            post_card(api, *at, "也可以直接按選項：", choice_buttons(reply.question.notice, reply.question.choices))

    # The owner's side, from the workbench.

    def view(self, agent_id, url=None, token_revoked=None):
        links, owner, chosen = self.links, self.owner(), self.assistants.chosen()
        link, app, new_app = links.load(), links.app(), links.new_app()
        offer = link.offer if link.offer is not None and self.clock() < link.offer.expires_at else None

        def shown(person):
            return {"user": person.user, "name": self.api.person(person.user)[0]}

        return LinkView(
            agent_id=agent_id, app_id=app and app.app_id,
            broken=self._broken() if app else link.app is not None, token_revoked=token_revoked,
            new_app_id=new_app and new_app.app_id,
            teams=agent_id in self.teams, url=url,
            teams_reached=teams_reached(links, self.teams, agent_id, self.identity.human_oid),
            linked=None if owner is None else LinkedAccount(
                **shown(owner.person), linked_at=owner.linked_at, chosen=chosen == agent_id,
                chosen_name=self.assistants.name(chosen), notices=in_slack(links, owner, self.teams, agent_id)),
            offer=None if offer is None else LinkOffer(
                expires_at=offer.expires_at, person=None if offer.person is None else ShownAccount(**shown(offer.person))))

    def _broken(self):
        """Whether Slack refuses the app: removed from the workspace, deleted or its token revoked."""
        try:
            self.api.call("auth.test")
        except SlackError as error:
            log.warning("FA_SLACK_APP_REFUSED code=%s", error.code)
            return not error.again
        return False

    def _create(self, agent_id, token, redirect):
        """Make the app at Slack; where the owner installs it, and whether ``token`` is revoked."""
        base = redirect.removesuffix(CALLBACK) + PREFIX
        token, revoked = token.get_secret_value(), False
        if not token.startswith(CONFIG_TOKEN):  # revoking another kind would cut off whatever uses it
            raise Problem(422, "SLACK_TOKEN_REFUSED", "not an app configuration token")
        try:
            try:
                app = create_app(self.api, token, manifest(base + "/events", base + "/interactions", redirect))
            finally:
                revoked = revoke(self.api, token)
                log.warning("FA_SLACK_TOKEN_REVOKED revoked=%s", revoked)
        except SlackError as error:
            log.warning("FA_SLACK_CREATE_FAILED code=%s", error.code)
            if error.again:
                raise Problem(503, "SLACK_UNAVAILABLE", "Slack did not say whether it made the app") from None
            raise Problem(422, "SLACK_TOKEN_REFUSED", "Slack did not make the app with this token") from None
        state = self.links.offer(self.identity.human_oid, agent_id, None, new_app=self.links.vault.seal(app))
        return install_url(app, state, redirect), revoked

    def _install(self, agent_id, redirect):
        app = self.links.new_app()
        if app is None:
            raise Problem(409, "SLACK_LINK_CHANGED", "no app is waiting to be installed")
        return install_url(app, self.links.offer(self.identity.human_oid, agent_id, None), redirect)

    def _installed(self, code, redirect):
        """Who installed the app, and the row's new ``app``."""
        app = self.links.new_app()
        if app is None:
            raise SlackError("app_not_set_up", False)
        app, workspace, user = installed(app, self.api, code, redirect)
        channel = self.api.with_token(app.bot_token).call("conversations.open", users=user)["channel"]["id"]
        return Person(workspace=workspace, user=user, channel=channel), {
            "app": self.links.vault.seal(app), "new_app": None}

    def _sign_in(self, agent_id, redirect):
        """Where the owner signs in at Slack, in the app's own workspace."""
        try:
            workspace = self.api.call("auth.test")["team_id"]
        except (SlackError, KeyError) as error:
            if isinstance(error, SlackError) and not error.again:
                raise Problem(409, "SLACK_LINK_CHANGED", "Slack refuses the app") from None
            raise Problem(503, "SLACK_UNAVAILABLE", "Slack did not say which workspace the app is in") from None
        state = self.links.offer(self.identity.human_oid, agent_id, workspace)
        return "https://slack.com/openid/connect/authorize?" + urlencode({
            "response_type": "code", "scope": "openid", "client_id": self.links.app().client_id, "state": state,
            "nonce": nonce(state), "team": workspace, "redirect_uri": redirect})

    def _signed_in(self, command, redirect):
        """The account that signed in, in its direct messages with the app, and what else of the row changes."""
        def person(offer):
            try:
                if offer.workspace is None:
                    return self._installed(command.code, redirect)
                user = signed_in(self.links.app(), self.api, command.code, nonce(command.state), offer.workspace, redirect,
                                 self.clock())
                channel = self.api.call("conversations.open", users=user)["channel"]["id"]
                return Person(workspace=offer.workspace, user=user, channel=channel), {}
            except (SlackError, KeyError, TypeError, ValidationError) as error:
                log.warning("FA_SLACK_SIGN_IN_FAILED code=%s", shown_error(error))
                raise Problem(409, "SLACK_LINK_CHANGED", "Slack did not confirm this sign-in") from None

        return person

    def change(self, agent_id, command, redirect):
        links, url, revoked = self.links, None, None
        if command.action == "offer":
            self.assistants.require_ready(agent_id)  # confirming may choose it
            url = self._sign_in(agent_id, redirect)
        elif command.action in ("create", "install"):
            if command.action == "create" and command.token is None:
                raise Problem(422, "SLACK_LINK_INVALID", "create needs Slack's token")
            self.assistants.require_ready(agent_id)
            if command.action == "install":
                url = self._install(agent_id, redirect)
            else:
                url, revoked = self._create(agent_id, command.token, redirect)
        elif command.action == "complete":
            if command.state is None or command.code is None:
                raise Problem(422, "SLACK_LINK_INVALID", "complete needs what Slack's sign-in brought back")
            links.complete(command.state, self.identity.human_oid, self._signed_in(command, redirect))
        elif command.action == "cancel":
            links.cancel()
        elif command.action == "unlink":
            links.unlink()
        elif command.action == "choose":
            self.assistants.choose(agent_id)
        elif command.action == "notices":
            if command.on is None:
                raise Problem(422, "SLACK_LINK_INVALID", "notices needs on")
            links.notices(agent_id, command.on)
        else:
            if command.user is None:
                raise Problem(422, "SLACK_LINK_INVALID", "confirm needs the shown Slack account")
            offer = links.load().offer
            oid = self.identity.human_oid
            in_teams = tuple(sorted(one for one in self.assistants.ids() if teams_reached(links, self.teams, one, oid)))
            owner = links.confirm(command.user, oid, self.api.person(command.user)[1], in_teams).owner
            chosen = self.assistants.chosen()
            if self.assistants.name(chosen) is None:
                chosen = agent_id if offer is None else offer.agent_id
                self.assistants.choose(chosen)
            if offer is not None:
                self.say(owner.person.channel, None, TEXT["linked"], api=Speaker(
                    self.api, chosen, self.assistants.name(chosen), False))
        log.warning("FA_SLACK_LINK agent_id=%s action=%s", agent_id, command.action)
        return self.view(agent_id, url, revoked)


def _person(workspace, user, channel):
    try:
        return Person(workspace=workspace, user=user, channel=channel)
    except ValidationError:
        return None


async def _raw(request):
    """The exact bytes Slack signed, bounded before the signature is checked."""
    chunks, total = [], 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_REQUEST_BYTES:
                raise Problem(413, "SLACK_REQUEST_TOO_LARGE", "the request exceeds the byte limit")
            chunks.append(chunk)
    except ClientDisconnect:
        raise Problem(400, "SLACK_REQUEST_INVALID", "incomplete request") from None
    return b"".join(chunks)


def _json_object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise Problem(400, "SLACK_REQUEST_INVALID", "one JSON object is required")
    return value


def install_slack_routes(app, composition, *, environ=None, records=None, clock=time.time, transport=None,
                         sleep=time.sleep):
    environ = os.environ if environ is None else environ
    if vault(environ) is None:
        return
    if records is None and getattr(app.state, "team_data", None) is not None:
        records = app.state.team_data.records
    if records is None or composition.runtime.work_policy is None:
        raise ValueError(KEY_ENV + " requires native turns and the Team data Table")
    workbench = workbench_url(environ, local=True)
    if workbench is None:
        raise ValueError(KEY_ENV + " requires " + WORKBENCH_URL_ENV + ", where the owner links the account")
    card_notice = card_notice_enabled(environ)
    relay = TeamsRelay(
        composition, {}, records, hitl=getattr(app.state, "native_hitl", None), clock=clock, card_notice=card_notice, result_notice=result_notice_enabled(environ), approval_buttons=True,
        follow=card_notice or _switch(ALERT_RESULT_NOTICE_ENV, environ),
        followable=followable, proposals=getattr(app.state, "routine_proposals", None))
    links = team_links(records, composition.config.identity, clock, environ)
    entry = SlackEntry(composition, records, links, relay, workbench, clock=clock, transport=transport, sleep=sleep,
                       teams=notify_relays(environ, teams_relay_agents(environ)))
    app.state.slack_entry = entry
    identity = _principal_dependency(composition.verifier)

    async def signed(request, raw):
        app = await run_in_threadpool(links.app)
        if app is None:
            raise Problem(404, "SLACK_NOT_SET_UP", "no Slack app is set up")
        verify(app, request.headers, raw, clock())
        return raw

    def answered(reply):
        return Response(status_code=200, background=None if reply is None else BackgroundTask(entry.say, *reply))

    @app.post(PREFIX + "/events")
    async def events(request: Request):
        raw = await _raw(request)
        payload = _json_object(raw)
        # Slack may ask before it has told us the new app's signing secret, and saying it back tells nobody anything.
        if payload.get("type") == "url_verification":
            return JSONResponse({"challenge": str(payload.get("challenge"))[:512]})
        await signed(request, raw)
        last = request.headers.get("x-slack-retry-num") == "3"  # https://docs.slack.dev/apis/events-api/#retries
        return answered(await run_in_threadpool(entry.event, payload, last))

    @app.post(PREFIX + "/interactions")
    async def interactions(request: Request):
        form = parse_qs((await signed(request, await _raw(request))).decode("utf-8", "replace"))
        payload = _json_object((form.get("payload") or [""])[0])
        return answered(await run_in_threadpool(entry.press, payload))

    @app.get(CALLBACK)
    async def signed_in_at_slack(code: str = "", state: str = ""):
        """Slack sends the owner's browser here: only an https address can be registered with it, and a local workbench
        has none. Nothing is decided here; the workbench brings ``state`` and ``code`` back signed in as someone. They
        go in the fragment, which no server on the way logs."""
        back = f"={state}.{code}" if re.fullmatch(STATE, state) and re.fullmatch(r"[A-Za-z0-9._-]{1,512}", code) else ""
        return Response(status_code=302, headers={
            "Location": workbench + PAGE + back, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    def owned(agent_id, principal, *, write=False):
        authorize_team_owner(composition.verifier, principal, write=write)
        if (entry.identity.team_id, entry.identity.human_oid) != (principal.team, principal.oid):
            raise Problem(403, "SLACK_LINK_OWNER_ONLY", "only the Team's owner may link Slack")
        if entry.assistants.name(agent_id) is None:
            raise Problem(404, "SLACK_AGENT_MISSING", "the Team has no such Agent")

    @app.get(PREFIX + "/{agent_id}/link")
    async def link(agent_id: str, principal=Depends(identity)):
        def read():
            owned(agent_id, principal)
            return entry.view(agent_id)

        return _response(await run_in_threadpool(read))

    @app.post(PREFIX + "/{agent_id}/link")
    async def change(agent_id: str, request: Request, principal=Depends(identity)):
        command = await _body(request, LinkChange)

        def write():
            owned(agent_id, principal, write=True)
            # The address the owner's workbench reached this API at; Slack refuses any that is not registered with it.
            return entry.change(agent_id, command, f"https://{request.headers['host']}{CALLBACK}")

        return _response(await run_in_threadpool(write))
