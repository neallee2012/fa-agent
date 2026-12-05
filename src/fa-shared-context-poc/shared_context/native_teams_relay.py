"""Teams chat relay route (docs/teams-chat-design.md, N2 T1); installed only with ``FA_TEAMS_RELAY_ENABLED=1``.

An allowlisted relay identity forwards one Teams message and the platform's ``x-agent-user-id``. The API compares that
oid with the Agent's Team owner, then runs the owner's ordinary Responses turn: Hosted's ``rid:<RID>`` create-or-read
is the only dedup, and the one new row is ``TeamsChat`` (platform conversation -> FA CID, created once).

For a relay that sends ``X-FA-Relay-Ack: 1``, a reply it stopped waiting for is recorded in a ``TeamsPending`` row of
its own (the ``TeamsChat`` row never changes shape) and added to the owner's next final reply through that relay, also
in a new conversation; the relay acknowledges what it received and only then is the record cleared
(docs/teams-chat-design.md, 「補上先前的回覆」). A relay without the header gets exactly the replies it always got.

The relay sends Teams' ``/foundry_new_preview`` to ``/resets``: the chat's next message opens a new FA conversation. A
``TeamsChatReset`` row of its own records it, and each reset gives the chat a new ``TeamsChat`` key.

A ``TeamsChatLatest`` row (``tq-``, per ``TeamsChat`` key) names the chat's newest message sent, so the next one waits
until Hosted has admitted it (docs/teams-chat-design.md rule 7).

With ``FA_TEAMS_RELAY_IMAGES=1`` (docs/adr/0021-teams-reply-images.md) a message's own completed reply names the
screenshots its turn delivered, and ``/images`` hands their bytes to the relay that sent that message, in that chat.
An approval decision's final reply names the decided turn's screenshots too, and a suggestion press's its turn's, each
with that turn's ``request_id``, which ``/images`` then reads for the Agent's owner (the ADR's 2026-12-05 addendum: a
wider read than one message's turn).

With ``FA_TEAMS_RELAY_APPROVAL_BUTTONS=1`` (ADR-0020 補充) a reply waiting for interactive approval cards also lists
their codes (``approvals``) so a one-to-one chat can show buttons, and only the Teams message that decided a card gets
its turn's reply; any other decision on it is already handled.

With ``FA_ALERT_SUGGESTION_CARD=1`` (ADR-0020 補充) ``/suggestions`` takes a press on an alert result's suggestion card: the
owner's choice, or what the owner typed, becomes the owner's next turn in that alert's conversation, found from the
result's ``ResultNotice`` row, never from the body. A ``SuggestionUse`` row, created once by the first press, makes the
card one-shot; the turn's RID comes from the notice, so that press's polls resolve to the same turn.
"""

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from functools import partial
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Request
from pydantic import Field, ValidationError, model_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _response
from .behavior_assistant_wire import InstructionSubmit
from .behavior_auth import BehaviorPrincipal
from .behavior_foundry import MAX_NATIVE_TURN_HTTP_BYTES
from .behavior_native_responses_api import reconcile
from .behavior_native_turn_api import (
    NativeTurnGateway, _BeforeAdmission, configured_native_turns, continuation_owns_outcome,
)
from .behavior_native_turn_wire import (
    RELAY_PREFIX, SLOT_NOTICE_KINDS, NativeConversationRead, NativeEnvironmentNotice, NativeRead, NativeResult,
    NativeTurnStatusRead,
)
from .behavior_team_registry import resolve_agent_scope
from .behavior_wire import WireModel
from .errors import Problem
from .models import ID_PATTERN
from .native_hitl_attention import approval_code, find_approval_ids
from .native_hitl_wire import (
    CARD_NOTICE_ENV, RESULT_NOTICE_ENV, NativeHitlDecision, NativeHitlPendingQuery, NativeHitlTurn, _switch,
    card_notice_enabled, result_notice_enabled,
)
from .native_image_wire import MAX_TURN_IMAGES, EncodedImage, ImageVersion, NativeImageRead, NativeImagesRead
from .native_result_notice import ResultNotices, opening, result_root, result_text, suggestion_card_enabled
from .native_teams_reach import RelayReference, TeamsReach, notify_relays, reach_key
from .toolbox_card_targets import arm_resource_hint
from .native_responses_wire import NATIVE_RESPONSES_PROFILE

ENABLED_ENV = "FA_TEAMS_RELAY_ENABLED"
# {"<relay agent instance identity oid>": "<FA agent_id>"}; one relay speaks for exactly one Agent. Two relays may speak
# for the same Agent (an old and a new relay side by side); every row and RID key includes the relay oid.
AGENTS_ENV = "FA_TEAMS_RELAY_AGENTS"
PATH = "/teams-relay/v1/turns"
DECISIONS_PATH = "/teams-relay/v1/decisions"
ACKS_PATH = "/teams-relay/v1/acks"
RESETS_PATH = "/teams-relay/v1/resets"
IMAGES_ENV = "FA_TEAMS_RELAY_IMAGES"
IMAGES_PATH = "/teams-relay/v1/images"
APPROVAL_BUTTONS_ENV = "FA_TEAMS_RELAY_APPROVAL_BUTTONS"
SUGGESTIONS_PATH = "/teams-relay/v1/suggestions"
# What a suggestion card press names: the alert result's ``ResultNotice`` key.
NOTICE_KEY = r"^hr-[0-9a-f]{40}$"
# What the owner may type under 「其他」, in characters; the turn's text must fit InstructionSubmit's transport.
OTHER_CHARS = 2_000
# The relay's promise to acknowledge carried replies. Without it nothing is recorded or added: an older relay never acks,
# so a record would be offered again with every later message.
ACK_HEADER = "x-fa-relay-ack"
CHAT_PARTITION = "teams-chat-v1-{tenant}-{team}"
CHAT_SCHEMA = "fa-teams-chat-v1"
CHAT_KEYS = frozenset({"schema", "key", "agent_id", "conversation_id"})
PENDING_SCHEMA = "fa-teams-pending-v1"
PENDING_KEYS = frozenset({"schema", "key", "agent_id", "pending"})
RESET_SCHEMA = "fa-teams-chat-reset-v1"
RESET_KEYS = frozenset({"schema", "key", "agent_id", "resets"})
LATEST_SCHEMA = "fa-teams-chat-latest-v1"
LATEST_KEYS = frozenset({"schema", "key", "agent_id", "rid", "at"})
USE_SCHEMA = "fa-alert-suggestion-use-v1"
USE_KEYS = frozenset({"schema", "key", "agent_id", "by"})
# A message named newest holds the next one until Hosted's slot names it. While it has no receipt its relay refreshes
# ``at`` on each poll (at most every LATEST_REFRESH_SECONDS); a name older than LATEST_STALE_SECONDS no longer holds
# anyone. Each Hosted call is bounded at 120 s (behavior_foundry), so a live relay normally polls well inside it; one
# poll that runs longer (several calls in a row) can lose its place, and then Hosted may still refuse it as busy.
LATEST_REFRESH_SECONDS = 10
LATEST_STALE_SECONDS = 150
# The newest reset decides the chat's conversation; older ones are kept only so a late resend of one changes nothing.
RESETS_MAX = 8
# Defaults, Neal can change: at most 8 earlier replies wait per owner (the oldest is dropped, it stays in the workbench);
# a reply handed to one message is not handed to another for 300 s (a relay waits at most 280 s, so a message whose
# final reply was lost still gets the same text when it polls again, then acknowledges at once).
PENDING_MAX = 8
LEASE_SECONDS = 300
# A record not carried (or recorded) for a day is dropped from Teams; the reply stays in the workbench.
PENDING_MAX_AGE = 24 * 3600
CAS_ATTEMPTS = 4
TERMINAL = frozenset({"completed", "unknown", "busy_refused"})
_WAIT = object()  # TeamsRelay._claim: an earlier message of the chat goes first
# Conservative bound for one Teams reply with earlier replies added, counted as UTF-16 bytes like Teams does; the lowest
# published Teams message size is 28 KB (incoming webhooks), so this keeps a margin for the platform's envelope.
REPLY_UTF16_BYTES = 24_000
CUT_MIN_UTF16_BYTES = 400
CATCH_UP_HEADING = "先前的回覆（剛完成）："
WAITING_HEADING = "先前的訊息還在等你處理："
CATCH_UP_SEPARATOR = "——"
CATCH_UP_CUT = "……（太長，完整內容在工作台）"

TEXT = {
    "refused": "這個助理只回應它的主人。",
    "retired": "這個助理已經退役，這則訊息沒有送給它。",
    "running": "這一輪還在跑，完成後結果在工作台。",
    "running_catch_up": "這一輪還在跑；完成後，回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。",
    "question": "助理有問題要問你，請到工作台回答，結果會在工作台。",
    "connect": "需要連線，請到工作台處理，結果會在工作台。",
    "busy": "Agent 正在忙，請稍後再傳。",
    "busy_waiting": "前一則還在等你處理（請到工作台，或回「允許 代碼」）；這則沒有送出，處理完後請再傳一次。",
    "failed": "這一輪沒有完成，請到工作台查看。",
    "approval_workbench": "這一步需要你批准，請到工作台處理，批准後結果會在工作台。",
    "background_workbench": "這一步需要你批准，請到工作台處理。",
    "approval_again": "這一輪又有一步需要你批准，內容和代碼會另外送到這裡；也可以到工作台處理。",
    "no_chat": "找不到這段對話的待批准項目，請到工作台處理。",
    "no_card": "這個代碼沒有對應的待批准項目（可能已處理或過期）。",
    "duplicate": "代碼重複，請到工作台處理。",
    "handled": "這個項目已處理過。",
    "expired": "這個項目已過期。",
    "retry": "這次沒有送成，請再傳一次同樣的指令。",
    "denied": "已拒絕，這一步沒有執行。",
    "result_later": "已允許，這一輪還在跑；完成後結果會送到這段聊天，也可以先到工作台看。",
    "result_workbench": "已允許，這一輪還在跑，完成後結果在工作台。",
    "result_elsewhere": "已允許。結果另外送到這段聊天。",
    "earlier_failed": "（這一則沒有完成，請到工作台查看。）",
    "earlier_busy": "（當時助理在忙，這一則沒有執行；需要的話請再傳一次。）",
    "earlier_more": "還有更早的回覆，會附在你下一則訊息的回覆裡，也可以到工作台查看。",
    "new_chat": "已開新對話，下一則訊息會從新的對話開始；先前的對話留在工作台。",
    "suggestion_used": "這張卡已經用過（每張只能選一次）；要再交代，請到工作台的這段告警對話。",
    "suggestion_busy": "Agent 正在忙，這次沒有處理；這張卡已經用過，要再交代，請到工作台的這段告警對話。",
    "suggestion_gone": "找不到這張卡對應的告警結果，請到工作台處理。",
}
# The owner's turn in the alert's conversation, as the owner chose or typed it on the card.
PICKED = {"pick": "我選擇建議：{text}", "other": "我不採用上面的建議，我的指示：{text}"}
# ADR-0009 §8 sentences, kept exactly as written there (three await Neal's confirmation; the workbench page holds the
# same literals). The relay forwards only ``text``, so the API adds the sentence to a final reply's text.
NOTICE_TEXT = {
    "environment_updated": "助理已更新到新版本，工作檔也一起帶過來了。",
    "environment_switched_without_files": "上次換環境時沒有搬工作檔，當時舊環境的檔案不會出現在現在的環境。",
    "environment_source_retired": "上次換環境時，舊環境已失效或被平台刪除，沒有搬工作檔；之前 VM 裡的工作檔可能已經不在了。",
    "environment_rolled_back": "助理已退回先前的版本；剛才中斷的訊息請再送一次。",  # Neal 2026-10-19
    "earlier_version_unfinished": "這則訊息是較早的版本接下的，目前環境無法接續；請用新訊息再送一次。",
}
log = logging.getLogger(__name__)
_IDENTIFIER = re.compile(ID_PATTERN)


def notice_text(notice):
    """The §8 sentence Teams shows for ``notice``, or None. A compatible same-session drift
    (``platform_version_changed``) and U3's veto (``environment_upgrade_vetoed``) have none: ADR-0009 M4.2/M4.6 show
    them only in the workbench status field, never in chat text (a Teams user never knew an update was pending), so
    Teams neither shows nor clears them. 已退回 without its work files adds the no-files sentence (M4 #1)."""
    sentence = NOTICE_TEXT.get(notice.kind)
    if sentence is not None and notice.without_files:
        sentence += NOTICE_TEXT["environment_switched_without_files"]
    return sentence


def _this_chat(message):
    """A relay sends ``reference`` only from a personal chat (``FA_TEAMS_RELAY_SEND_REFERENCE``); it is that chat's."""
    if message.reference is not None and message.reference.conversation.id != message.chat_id:
        raise ValueError("reference must address the chat the message came from")
    return message


class RelayTurn(WireModel):
    """One Teams message; the relay sends the same body on every poll."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    text: Annotated[str, Field(min_length=1)]
    reference: RelayReference | None = None

    _chat = model_validator(mode="after")(_this_chat)


class RelayDecision(WireModel):
    """One Teams approval command (「允許 123456」 / 「拒絕 123456」); the relay sends the same body on every poll.

    Only an approval choice exists here: no rule text, question answer or Connect decision can be expressed."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    choice: Literal["allow_once", "deny"]
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    reference: RelayReference | None = None

    _chat = model_validator(mode="after")(_this_chat)


class RelayPick(WireModel):
    """One press on an alert result's suggestion card: ``pick`` a listed item (its text as the card showed it) or
    ``other`` with what the owner typed. The relay sends the same body on every poll; the conversation comes from the
    notice, never from here."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    notice: Annotated[str, Field(pattern=NOTICE_KEY)]
    pick: Literal["1", "2", "3", "other"]
    text: Annotated[str, Field(min_length=1, max_length=OTHER_CHARS)]
    reference: RelayReference | None = None

    _chat = model_validator(mode="after")(_this_chat)

    @property
    def content(self):
        return PICKED["other" if self.pick == "other" else "pick"].format(text=self.text)


class RelayAck(WireModel):
    """The relay received a final reply that carried these request IDs; their records in this chat can go."""

    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    request_ids: Annotated[tuple[Annotated[str, Field(pattern=ID_PATTERN)], ...],
                           Field(min_length=1, max_length=PENDING_MAX + 1)]


class RelayReset(WireModel):
    """One Teams 「/foundry_new_preview」: this chat's next message opens a new FA conversation."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None


class RelayImageRead(WireModel):
    """One screenshot of the turn a Teams message started: the same ``activity_id`` and ``chat_id`` the relay sent.

    ``request_id``: a decision's reply names the turn it decided, and a suggestion press's the turn it started, neither
    of them this message's, so the relay sends the ``request_id`` the reply gave and the read follows it (ADR-0021
    addendum); without it the turn is the one this message started."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    version_id: ImageVersion
    request_id: Annotated[str, Field(pattern=ID_PATTERN)] | None = None


class RelayImage(WireModel):
    version_id: ImageVersion
    media_type: Literal["image/png"]
    byte_length: Annotated[int, Field(ge=1)]
    # Only on a decision's or a suggestion press's reply: the turn the image belongs to, which the relay sends back to
    # ``IMAGES_PATH``.
    request_id: Annotated[str, Field(pattern=ID_PATTERN)] | None = Field(
        default=None, exclude_if=lambda value: value is None)


class RelayImageContent(WireModel):
    version_id: ImageVersion
    media_type: Literal["image/png"]
    png_base64: EncodedImage


class RelayAckResult(WireModel):
    cleared: int


class RelayApproval(WireModel):
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    summary: str


class RelayReply(WireModel):
    state: Literal["done", "running", "needs_approval", "busy", "refused", "failed"]
    text: str
    # Request IDs whose reply this text carries and that this chat still records; the relay acknowledges them.
    confirm: tuple[str, ...] | None = Field(default=None, exclude_if=lambda value: value is None)
    # ADR-0009 §4 end: a final owner reply carries the Agent's pending switch notice (its sentence is also the last
    # line of ``text``, which is all the relay forwards); the route clears it after this reply is written. Never the
    # drift notice: M4.2 shows that only in the workbench status field.
    environment_notice: NativeEnvironmentNotice | None = Field(default=None, exclude_if=lambda value: value is None)
    # This poll took nothing (a ``_BeforeAdmission``), so the relay never counts it as running: no poll's answer proves
    # an earlier poll's send was not taken, so a message no poll confirmed ends unconfirmed. An older relay ignores it.
    not_dispatched: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    # What a pressed button card now is, so the relay can mark it: a decision's card (ADR-0020 §3), or a suggestion
    # card (``sent``: this press's turn is the card's; ``used``: another press's is). None means nothing was decided on
    # a card (no card, retry, refused, ...) and the buttons stay usable. An older relay ignores it.
    card: Literal["allowed", "denied", "handled", "expired", "sent", "used"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    # ``FA_TEAMS_RELAY_IMAGES``: only on a completed turn's reply or an approval decision's, in the turn's order; the relay fetches each
    # through IMAGES_PATH. ``workbench_url`` comes with them when configured. An older relay ignores both.
    images: Annotated[tuple[RelayImage, ...], Field(min_length=1, max_length=MAX_TURN_IMAGES)] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    workbench_url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # ``FA_TEAMS_RELAY_APPROVAL_BUTTONS``: only on a reply of this message's own turn (never a carried earlier one), the
    # interactive cards whose command pairs ``text`` already shows, in its order. An older relay ignores it.
    approvals: tuple[RelayApproval, ...] | None = Field(default=None, exclude_if=lambda value: value is None)


HANDLED = RelayReply(state="failed", text=TEXT["handled"], card="handled")
USED = RelayReply(state="failed", text=TEXT["suggestion_used"], card="used")
EXPIRED = RelayReply(state="failed", text=TEXT["expired"], card="expired")


def teams_relay_agents(environ) -> dict[str, str] | None:
    """None when off; otherwise the strict relay oid -> agent_id map (fails startup when malformed)."""
    enabled = environ.get(ENABLED_ENV, "")
    if enabled in {"", "0"}:
        return None
    if enabled != "1":
        raise ValueError(ENABLED_ENV + " must be absent, 0 or 1")
    try:
        agents = json.loads(environ[AGENTS_ENV])
    except (KeyError, ValueError):
        raise ValueError(AGENTS_ENV + " must be a JSON object of relay oid to agent_id") from None
    if not isinstance(agents, dict) or not agents or not all(
            isinstance(oid, str) and str(UUID(oid)) == oid and isinstance(agent, str)
            and _IDENTIFIER.fullmatch(agent) for oid, agent in agents.items()):
        raise ValueError(AGENTS_ENV + " needs canonical relay oids, each mapped to an agent_id")
    return agents


def _id(prefix, *parts):
    """``tr-``/``tc-``/``tp-`` + 40 hex: 43 characters, inside ``models.ID_PATTERN``."""
    return prefix + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:40]


def _pending(records, scope, relay_oid, agent_id, clock):
    """The owner's late replies for this relay: ``tp-`` + relay, Agent and owner, never another owner's or Team's."""
    return Pending(records, scope, agent_id, _id("tp-", relay_oid, agent_id, scope.human_oid), clock)


def _recorded(pending):
    """The request IDs this owner's relay records; an unreadable record only means a code matches by conversation."""
    try:
        return frozenset(entry["rid"] for entry in pending.entries())
    except Problem as error:
        log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
        return frozenset()


def _instruction(rid, conversation_id, text):
    """The Hosted turn of a Teams message or card press; 422 when its text is not one bounded text turn."""
    try:
        return InstructionSubmit(request_id=rid, content=text, conversation_id=conversation_id)
    except ValidationError:
        raise Problem(422, "NATIVE_REQUEST_INVALID", "the Teams message is not one bounded text turn") from None


def _pick_rid(relay_oid, notice):
    """The one turn a suggestion card can start: every press of it names this RID."""
    return _id(RELAY_PREFIX, relay_oid, notice)


def _decision_id(pid, command, revision, etag):
    """One decision ID per Teams message and rules version: polls repeat it, a rules change or a message typed again
    makes a new one."""
    return _id("td-", pid, command.chat_id, command.activity_id, command.choice, str(revision), etag or "")


def _summary(pending):
    tool = " ".join(str(pending.command.action.tool).split())[:60]
    arguments = getattr(pending.command.action, "arguments", None)
    request = arguments.get("request") if isinstance(arguments, dict) else None
    hint = " ".join(arm_resource_hint(request).split())[:120]
    body = "，".join(part for part in (tool, hint) if part)
    return "（" + body + "）" if body else ""


class TeamsRelay:
    def __init__(self, composition, agents, records, hitl=None, clock=time.time, notify=None, card_notice=False,
                 result_notice=False, workbench=None, images=False, approval_buttons=False):
        self.composition, self.agents, self.records, self.hitl = composition, agents, records, hitl
        self.clock, self.notify, self.card_notice = clock, notify or {}, card_notice
        self.result_notice, self.workbench, self.images = result_notice, workbench, images
        self.approval_buttons = approval_buttons

    def _reach(self, scope, relay_oid, agent_id, reference):
        """After the owner check: keep the owner's personal-chat address for the Agent's registered notify relay only.
        True when the row holds this message's address, so a result can be sent here unprompted. A failed write never
        changes this message's reply; the next message writes it again."""
        relay = self.notify.get(agent_id)
        if reference is None or relay is None or relay.relay_oid != relay_oid:
            return False
        reach = TeamsReach(self.records, CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id), agent_id,
                           reach_key(relay_oid, agent_id, scope.human_oid))
        try:
            reach.remember(reference, int(self.clock()))
        except Problem as error:
            log.warning("FA_TEAMS_REACH_SKIPPED code=%s", error.body["error"]["code"])
            return False
        return True

    def _scope(self, agent_id):
        """The Agent's scope, or None when it was retired: the relay then answers in words, not with a raw 410."""
        try:
            return resolve_agent_scope(self.composition.runtime.store, self.composition.config, agent_id)
        except Problem as error:
            if error.body["error"]["code"] != "AGENT_RETIRED":
                raise
            return None

    def turn(self, relay_oid, turn: RelayTurn, *, catch_up=False) -> RelayReply:
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if turn.user_oid is None or turn.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        self._reach(scope, relay_oid, agent_id, turn.reference)
        # The accepted trust edge: the allowlisted relay vouches for the platform oid, which equals the Team owner.
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read", "submit"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        chat = Chat(self.records, scope, agent_id, relay_oid, turn.chat_id)
        rid = _id(RELAY_PREFIX, relay_oid, turn.chat_id, turn.activity_id)
        submitted = False
        try:
            original, _ = self._read(gateway, owner, rid)
        except Problem as error:
            # NATIVE_SESSION_CHANGED: the selected version has no session yet, so nothing was read. The submit of the
            # same deterministic RID answers it (503 not_dispatched: the relay polls and sends it again).
            if error.body["error"]["code"] not in {"NATIVE_RID_MISSING", "NATIVE_SESSION_CHANGED"}:
                raise
            conversation_id = chat.conversation_id()
            previous = self._claim(gateway, owner, chat, rid, conversation_id)
            if previous is _WAIT:
                return RelayReply(state="running", text=TEXT["running"], not_dispatched=True)
            slotted = previous is not None and (previous.status in {"started", "completed"} or (
                previous.status == "accepted" and previous.dispatch is not None
                and previous.dispatch.inflight_request_id == previous.request_id))
            if conversation_id is None and slotted and previous.command.conversation_id is None:
                # The chat's first message is admitted but has not written TeamsChat yet: its conversation, not a new one.
                # The row is written here too, since this message's later polls no longer read that receipt.
                conversation_id = previous.conversation_id
                chat.remember(conversation_id)
            held = self._held(gateway, owner, conversation_id, rid)
            if held is not None and held.state == "running":
                return held
            if held is not None:
                # A final reply like any other: it carries earlier replies, their approval codes and a notice. The
                # owner sends again later, so this unsent message no longer holds the next one.
                self._release(chat, rid)
                pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
                return self._noticed(gateway, agent_id, self._settle(gateway, owner, pending, rid, held, None, True,
                                                                     catch_up=catch_up))
            try:
                original, submitted = self._submit(gateway, owner, rid, conversation_id, turn.text)
            except Problem as error:
                if error.status < 500:
                    # Refused before admission, never sent again: the next message need not wait for it.
                    self._release(chat, rid)
                raise
            if original is None:
                # Nothing taken now; "running" keeps the relay resending this RID. Neither code proves no earlier poll's
                # send was taken (NATIVE_RID_MISSING "does not prove nonacceptance"; a moved session hides the RID), so
                # Teams never says to resend here (rule 7).
                return RelayReply(state="running", text=TEXT["running"], not_dispatched=True)
        else:
            if original.command.content != turn.text:
                raise Problem(409, "NATIVE_RID_CONFLICT", "the Teams message differs from its original turn")
            if original.status == "accepted":
                # A Responses POST that the first attempt could not confirm is sent again with the same RID.
                original, _ = reconcile(gateway, owner, original.command)
        if original.command.conversation_id is None and original.status != "busy_refused":
            # A later poll repairs a crash between admission and this write (the receipt keeps the CID it opened), but
            # only in a chat never reset: after /foundry_new_preview it would bind the new conversation to this one.
            if submitted:
                chat.remember(original.conversation_id)
            else:
                chat.repair(original.conversation_id)
        reply = self._reply(gateway, owner, original)
        reply = self._with_images(gateway, owner, original, reply)
        reply = self._settle(gateway, owner, _pending(self.records, scope, relay_oid, agent_id, self.clock), rid, reply,
                             original.request_id, original.status in TERMINAL, catch_up=catch_up)
        return self._noticed(gateway, agent_id, reply)

    def suggestion(self, relay_oid, command: RelayPick, *, catch_up=False) -> RelayReply:
        """A press on an alert result's suggestion card: the owner's turn in that alert's conversation, answered like a
        message's turn (``card`` ``sent``, or ``used`` when Hosted refused it as busy), once per card. Another press of
        the same card gets ``USED`` and nothing is sent. A press while the conversation's turn still runs waits, as a
        message does, before the card is used."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if command.user_oid is None or command.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        self._reach(scope, relay_oid, agent_id, command.reference)
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read", "submit"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        partition = CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id)
        notice, _ = ResultNotices(self.records, partition).read(command.notice)
        # Only a result this relay sent for this Agent: its RID names the alert's conversation.
        if notice is None or notice.state != "sent" or (notice.agent_id, notice.relay_oid) != (agent_id, relay_oid):
            return RelayReply(state="failed", text=TEXT["suggestion_gone"])
        use = SuggestionUse(self.records, partition, agent_id, command.notice)
        key = _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id)
        rid = _pick_rid(relay_oid, command.notice)
        holder = use.holder()
        if holder not in {None, key}:
            return USED
        try:
            original, _ = self._read(gateway, owner, rid)
        except Problem as error:
            if error.body["error"]["code"] == "NATIVE_SESSION_CHANGED":
                # The selected version has no session yet, so the alert's receipt cannot be read either: the relay
                # polls again, and the card stays unused until the session is there.
                return RelayReply(state="running", text=TEXT["running"], not_dispatched=True)
            if error.body["error"]["code"] != "NATIVE_RID_MISSING":
                raise
            alert, _ = self._read(gateway, owner, notice.request_id)
            if alert.state_profile != NATIVE_RESPONSES_PROFILE:
                # A Teams turn runs only on the Responses lane (_submit, reconcile): the card stays unused.
                return RelayReply(state="failed", text=TEXT["suggestion_gone"])
            held = self._held(gateway, owner, alert.conversation_id, rid)
            if held is not None and held.state == "running":
                return held
            if held is not None:
                pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
                return self._noticed(gateway, agent_id, self._settle(gateway, owner, pending, key, held, None, True,
                                                                     catch_up=catch_up))
            # Words Hosted would refuse are refused before the card is used, so the owner can type them again.
            _instruction(rid, alert.conversation_id, command.content)
            if holder is None and not use.claim(key):
                return USED
            original, _ = self._submit(gateway, owner, rid, alert.conversation_id, command.content)
            if original is None:
                return RelayReply(state="running", text=TEXT["running"], not_dispatched=True)
        else:
            if holder is None and not use.claim(key):
                return USED
            if original.command.content != command.content:
                raise Problem(409, "NATIVE_RID_CONFLICT", "the press differs from the card's original turn")
            if original.status == "accepted":
                original, _ = reconcile(gateway, owner, original.command)
        reply = self._reply(gateway, owner, original)
        if original.status == "busy_refused":
            # Hosted did not take the pick, yet its RID is spent: the card is used, not sent.
            reply = reply.model_copy(update={"text": TEXT["suggestion_busy"]})
        reply = self._with_images(gateway, owner, original, reply, named=True)
        reply = self._settle(gateway, owner, _pending(self.records, scope, relay_oid, agent_id, self.clock), key, reply,
                             original.request_id, original.status in TERMINAL, catch_up=catch_up)
        card = "used" if original.status == "busy_refused" else "sent"
        return self._noticed(gateway, agent_id, reply).model_copy(update={"card": card})

    def _with_images(self, gateway, owner, original, reply, *, named=False):
        """``reply`` naming the screenshots ``original`` delivered. Their read never changes the text reply: without
        it Teams gets the text alone, as a relay without image support does, and the workbench still has them.

        ``named``: ``reply`` answers an approval decision or a suggestion press, whose turn is not the one this message
        started, so each image names the turn it belongs to (``request_id``) for ``image``."""
        if not self.images or original.status != "completed" or named and reply.state != "done":
            return reply
        try:
            listing, _ = gateway.read(owner, NativeImagesRead(
                conversation_id=original.conversation_id, request_id=original.request_id))
        except Problem as error:
            log.warning("FA_TEAMS_RELAY_IMAGES_SKIPPED code=%s", error.body["error"]["code"])
            return reply
        if not listing.entries:
            return reply
        images = tuple(RelayImage(version_id=entry.version_id, media_type=entry.media_type,
                                  byte_length=entry.byte_length, request_id=original.request_id if named else None)
                       for entry in listing.entries)
        return reply.model_copy(update={"images": images, "workbench_url": self.workbench})

    def image(self, relay_oid, command: RelayImageRead) -> RelayImageContent:
        """One screenshot of a completed turn. Without ``request_id`` it is the turn this relay's message started in
        this chat: the RID comes from the caller's own oid and the chat it names, so a relay reads only its own
        messages' turns. With ``request_id`` (an approval decision's or a suggestion press's reply) the RID comes from
        the body: any completed turn of this Agent, for its owner only (ADR-0021 addendum)."""
        agent_id = self.agents[relay_oid]
        scope = resolve_agent_scope(self.composition.runtime.store, self.composition.config, agent_id)
        if command.user_oid is None or command.user_oid != scope.human_oid:
            raise Problem(403, "TEAMS_RELAY_NOT_OWNER", "only the owner's chat screenshots can be read")
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        rid = _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id) if command.request_id is None else (
            command.request_id)
        original, _ = self._read(gateway, owner, rid)
        if original.agent_id != agent_id:
            # The gateway already reads only this Agent's records; checked again because the RID now comes from the body.
            raise Problem(404, "NATIVE_RID_MISSING", "no such original turn")
        if original.status != "completed":
            raise Problem(409, "TEAMS_RELAY_IMAGE_NOT_READY", "the turn has not completed")
        content, _ = gateway.read(owner, NativeImageRead(
            conversation_id=original.conversation_id, request_id=rid, version_id=command.version_id))
        return RelayImageContent(version_id=content.entry.version_id, media_type=content.entry.media_type,
                                 png_base64=content.png_base64)

    @staticmethod
    def _read(gateway, owner, rid):
        """The original receipt. A read that lost its CAS race (412, which the API marks ``automatic_retry``; its RID-keyed
        usage entry) is read again with the same RID: the next read finds the winner's commit. A 409 is a real conflict,
        and other errors are not retried here (the relay polls a 5xx again itself)."""
        for attempt in range(CAS_ATTEMPTS):
            try:
                return gateway.read(owner, NativeRead(request_id=rid))
            except Problem as error:
                if error.status != 412 or error.body["error"]["code"] != "BEHAVIOR_CONFLICT" or attempt == CAS_ATTEMPTS - 1:
                    raise

    @staticmethod
    def _noticed(gateway, agent_id, reply):
        """ADR-0009 §4 end: only a final reply (the one Teams shows) carries the pending switch notice, read from the
        binding row here, on the read path too; a running poll's text is never shown, so it carries nothing. A drift
        notice has no Teams sentence (M4.2) and stays pending for the workbench."""
        if reply.state in {"running", "refused"}:
            return reply
        notice = gateway.owner_notice(agent_id)
        sentence = None if notice is None else notice_text(notice)
        if sentence is None:
            return reply
        return reply.model_copy(update={"text": reply.text + "\n\n" + sentence, "environment_notice": notice})

    def clear_notice(self, relay_oid, notice):
        """After the final reply carrying ``notice`` was written to the relay (ADR-0009 §4 end)."""
        agent_id = self.agents[relay_oid]
        NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns()).clear_notice(
            agent_id, notice)

    def _held(self, gateway, owner, conversation_id, rid):
        """A reply that keeps this message unsent while Hosted would refuse it, else None (send it now).

        Neal 2026-12-02: a second Teams message waits for the first instead of 「正在忙」. Hosted refuses a human turn
        while a Responses holder of the current session has not ended (``turn_order``'s ``slot:``), so only then is
        this message held; the relay polls the same body and it goes out on the first poll after the holder ends.
        A holder another session left is accepted behind by Hosted, so this message is sent. An owner's holder not
        sent yet is sent again first (``reconcile``, as its own poll does), since a held message no longer advances it
        through Hosted's refusal. A holder waiting for the owner (a card or a question) does not end by itself, so
        that answers at once."""
        if conversation_id is None:
            return None
        try:
            conversation, _ = gateway.read(owner, NativeConversationRead(conversation_id=conversation_id))
            current, holder_id = conversation.execution_hosted_session_id, conversation.inflight_request_id
            if current is None or holder_id is None:
                return None
            holder, _ = gateway.read(owner, NativeRead(request_id=holder_id))
            if holder.hosted_session_id != current or holder.status not in {"accepted", "started"}:
                return None
            if holder.status == "accepted":
                if not holder.human_origin:
                    return None  # sent as before: Hosted's refusal path advances a peer or routine holder
                try:
                    reconcile(gateway, owner, holder.command)
                except Problem as error:
                    # A 5xx (e.g. the platform took it but Hosted has not confirmed yet) still holds; the next poll
                    # tries again. A 4xx is a real conflict: send as before.
                    if error.status < 500:
                        return None
        except Problem:
            return None  # the submit answers as it did before this check
        if self._waiting(owner, holder) is not None:
            return RelayReply(state="busy", text=TEXT["busy_waiting"])
        # Not sent, so nothing confirms receipt: past the wait bound the relay says so rather than promise anything.
        return RelayReply(state="running", text=TEXT["running"], not_dispatched=True)

    def _claim(self, gateway, owner, chat, rid, conversation_id):
        """Name this message the chat's newest before it is sent; ``_WAIT`` until Hosted's slot names the one before.

        Dev 2026-12-02 (run 4942): Hosted took the first message's slot ~3 s after its relay poll began, so a second
        message 1 s later still read the ended turn before it in ``_held`` and Hosted refused it. This row closes that
        gap: once the earlier message has a receipt, ``_held`` decides as before. The earlier message's own polls keep
        its name fresh; a name left by a relay that stopped polling no longer holds anyone (``LATEST_STALE_SECONDS``).
        Returns the earlier message's receipt (None when there is none or it was not read) once this one may go on;
        a stale name in a chat with a conversation is not read (``_held`` covers a turn still running there)."""
        for _ in range(CAS_ATTEMPTS):
            named, at, etag = chat.latest()
            now = int(self.clock())
            previous = None
            if named == rid:
                if now - at < LATEST_REFRESH_SECONDS or chat.mark(rid, now, etag):
                    return None
                continue
            if named is not None and (now - at < LATEST_STALE_SECONDS or conversation_id is None):
                try:
                    previous, _ = self._read(gateway, owner, named)
                except Problem as error:
                    # A moved session hides a RID too: not admitted there yet, so it still goes first.
                    if error.body["error"]["code"] not in {"NATIVE_RID_MISSING", "NATIVE_SESSION_CHANGED"}:
                        raise
                    if now - at < LATEST_STALE_SECONDS:
                        return _WAIT
                else:
                    # Hosted writes the receipt before the slot names it (native_turns ``_submit_locked``), and refuses
                    # by the slot; a receipt queued behind a left holder never takes it soon, hence the same bound.
                    if (previous.status == "accepted" and now - at < LATEST_STALE_SECONDS
                            and (previous.dispatch is None or previous.dispatch.inflight_request_id != named)):
                        return _WAIT
            if chat.mark(rid, now, etag):
                return previous
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing; send the same request again")

    @staticmethod
    def _release(chat, rid):
        """Unname ``rid`` (``at`` 0 is stale) if it is still the newest; a failure only makes the next message wait."""
        try:
            named, _, etag = chat.latest()
            if named == rid:
                chat.mark(rid, 0, etag)
        except Problem as error:
            log.warning("FA_TEAMS_RELAY_LATEST_KEPT code=%s", error.body["error"]["code"])

    @staticmethod
    def _submit(gateway, owner, rid, conversation_id, text):
        """The receipt and whether this send admitted it (a concurrent send may have, with another generation's CID)."""
        command = _instruction(rid, conversation_id, text)
        try:
            # The first poll's reply is rarely final: the slot notice is added to the final reply instead (_noticed).
            original, _ = gateway.submit(owner, command, state_profile=NATIVE_RESPONSES_PROFILE)
        except _BeforeAdmission as error:
            # Nothing was admitted; the relay's next poll sends the same RID and body again.
            if error.status >= 500 or error.server_following:
                return None, False
            raise
        except Problem as error:
            # A concurrent first send of this message was admitted first, maybe already with this chat's new CID.
            if error.body["error"]["code"] != "NATIVE_RID_CONFLICT":
                raise
            original, _ = gateway.read(owner, NativeRead(request_id=rid))
            if original.command.content != text:
                raise
            return original, False
        return original, True

    def decision(self, relay_oid, command: RelayDecision, *, catch_up=False) -> RelayReply:
        """Approve or deny one approval card by its code; never reaches the model, never changes rules."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if command.user_oid is None or command.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        reached = self._reach(scope, relay_oid, agent_id, command.reference)
        approver = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                     frozenset({"read", "approve"}))
        conversation_id = Chat(self.records, scope, agent_id, relay_oid, command.chat_id).conversation_id()
        pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
        # A code shown with an earlier message (another conversation's card, carried here) works where it is shown.
        recorded = _recorded(pending) if catch_up else frozenset()
        # A notified background card is found without this chat's conversation (an alert opens its own).
        if self.hitl is None or (conversation_id is None and not recorded and not self.card_notice):
            return RelayReply(state="failed", text=TEXT["no_chat"])
        result, background = self._decide(approver, agent_id, conversation_id, command, recorded, relay_oid,
                                          personal=catch_up)
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read", "submit"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        key = _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id)
        if isinstance(result, RelayReply):
            # A fixed answer about the code (no card, duplicate, handled, expired) stays exactly that.
            return result
        reply = self._decided(gateway, owner, pending, scope, relay_oid, key, result, background, reached, command,
                              catch_up=catch_up)
        # This choice is saved on the card, whatever its turn does next.
        return reply.model_copy(update={"card": "allowed" if command.choice == "allow_once" else "denied"})

    def _decided(self, gateway, owner, pending, scope, relay_oid, key, result, background, reached, command, *,
                 catch_up):
        """The reply once ``command``'s choice is saved on the card of ``result``'s turn."""
        if background and command.choice == "deny":
            # ADR-0020 §3: a background deny never carries the turn's result, even one that already ended.
            return RelayReply(state="done", text=TEXT["denied"])
        original, _ = gateway.read(owner, NativeRead(request_id=result.request_id))
        reply, done = self._reply(gateway, owner, original), original.status in TERMINAL
        if background:
            # Never recorded in TeamsPending: a background result is not held for the owner's next message.
            if self.result_notice and catch_up:
                return self._inline(gateway, owner, pending, scope, relay_oid, key, original, reply, done, reached)
            if reply.state == "running":
                return reply
            reply = self._with_images(gateway, owner, original, reply, named=True)
            return self._settle(gateway, owner, pending, key, reply, original.request_id if done else None, done,
                                catch_up=catch_up, first=True)
        if command.choice == "deny" and reply.state == "running":
            reply, done = RelayReply(state="done", text=TEXT["denied"]), False
        reply = self._with_images(gateway, owner, original, reply, named=True)
        return self._settle(gateway, owner, pending, key, reply, original.request_id, done, catch_up=catch_up,
                            first=True)

    def _inline(self, gateway, owner, pending, scope, relay_oid, key, original, reply, done, reached):
        """ADR-0020 section 3 「不重複」: a Teams allow of a background card waits for the turn's result as this
        message's final reply (``ResultNotice`` ``inline``), and the relay's acknowledgement of ``confirm`` marks it sent.
        Running past the relay's wait, the text says where the result will come; ending without it (another card
        waits) releases the row at once. A row the result event already took means the result comes on its own."""
        notices = ResultNotices(self.records, CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id))
        now, rid = datetime.fromtimestamp(self.clock(), timezone.utc), result_root(original)
        notices.hold(rid, original.agent_id, relay_oid, key, now)
        # A handed-off turn reads ``unknown`` while its continuation still owns the result (ADR-0020 N18).
        if reply.state == "running" or continuation_owns_outcome(
                original, lambda command: gateway.read(owner, command)[0]):
            return RelayReply(state="running", text=TEXT["result_later" if reached else "result_workbench"])
        if not done:
            notices.release(rid, key, now)
            return self._settle(gateway, owner, pending, key, reply, None, False, catch_up=True, first=True)
        text, shape = result_text(original.command.content, reply.text, self.workbench)
        carry, notice = notices.reply(rid, shape, relay_oid, now)
        state = None if notice is None else notice.state
        if carry or state not in {"inline", "sending", "sent"}:
            reply = self._with_images(gateway, owner, original, reply.model_copy(update={"text": text}), named=True)
        else:
            # Sent or being sent on its own, or held past its window or by another relay: the result event owns it.
            reply = RelayReply(state="done", text=TEXT["result_elsewhere"])
        log.warning("FA_RESULT_NOTICE_REPLY agent_id=%s state=%s shape=%s carry=%s", original.agent_id, state, shape,
                    carry)
        reply = self._settle(gateway, owner, pending, key, reply, None, False, catch_up=True, first=True)
        if not carry:
            return reply
        return reply.model_copy(update={"confirm": (rid, *(reply.confirm or ()))})

    def reset(self, relay_oid, command: RelayReset) -> RelayReply:
        """Point this chat at a new FA conversation from its next message on; the old one stays in the workbench.

        Sending the same reset again changes nothing and gets the same reply."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if command.user_oid is None or command.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        Chat(self.records, scope, agent_id, relay_oid, command.chat_id).reset(
            _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id))
        return RelayReply(state="done", text=TEXT["new_chat"])

    def ack(self, relay_oid, command: RelayAck) -> RelayAckResult:
        """Clear the records of replies the relay received; IDs this owner's relay does not record are ignored."""
        agent_id = self.agents[relay_oid]
        scope = resolve_agent_scope(self.composition.runtime.store, self.composition.config, agent_id)
        if command.user_oid is None or command.user_oid != scope.human_oid:
            raise Problem(403, "TEAMS_RELAY_NOT_OWNER", "only the owner's chat records can be acknowledged")
        pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
        cleared = []

        def clear(entries):
            kept = [entry for entry in entries if entry["rid"] not in command.request_ids]
            cleared[:] = [entry["rid"] for entry in entries if entry["rid"] in command.request_ids]
            return kept

        pending.change(clear)
        marked = 0
        if self.result_notice:
            # A background turn's result carried by a final reply (``_inline``) is never in TeamsPending.
            notices = ResultNotices(self.records, CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id))
            now = datetime.fromtimestamp(self.clock(), timezone.utc)
            marked = sum(notices.acknowledge(rid, relay_oid, now) for rid in command.request_ids if rid not in cleared)
        return RelayAckResult(cleared=len(cleared) + marked)

    def _settle(self, gateway, owner, pending, key, reply, main_rid, main_done, *, catch_up, first=False):
        """Record a turn whose reply Teams has not got; add the earlier replies that ended to a final reply.

        ``key`` is the Teams message being answered (its ``tr-`` ID) and ``main_rid`` the turn whose state ``reply``
        shows. The relay shows a running text only when it stops waiting, so a ``running`` reply carries nothing; it
        says the reply comes with the next message. ``catch_up`` is false for a relay that never acknowledges: it gets
        ``reply`` unchanged and nothing is recorded. ``reply`` comes first (``first``, a decision's result) or when it
        asks for approval, so its codes stay at the top; otherwise the earlier replies come first, in time order.

        Extra reads are bounded without more state: a running poll reads nothing more; a final reply (once per Teams
        message, again only when its response was lost) reads at most ``PENDING_MAX`` recorded turns, skipping those
        handed to another message in the last ``LEASE_SECONDS``: one receipt read each, plus the result pages of an
        ended one or the card reads of a waiting one.
        """
        if not catch_up or reply.state == "refused":
            return reply
        now = int(self.clock())
        recorded = True
        if main_rid is not None and not main_done:
            try:
                pending.record(main_rid, key, now)
            except Problem as error:
                # The turn and its reply are unaffected; only catching up on it later may not happen.
                log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
                recorded = False
        if reply.state == "running":
            # Promise the next message only when this turn is recorded; otherwise the plain text (workbench) holds.
            return reply.model_copy(update={"text": TEXT["running_catch_up"]}) if recorded else reply
        try:
            entries = pending.entries()
        except Problem as error:
            # Nothing is cleared without this read: the reply goes out alone and every record stays for later.
            log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
            return reply
        main = main_rid if main_done and any(entry["rid"] == main_rid for entry in entries) else None
        first = first or reply.state == "needs_approval"
        ready, waiting = [], []
        for entry in entries:
            # Only an ended reply is ever handed to a message, so one handed elsewhere recently is not read again.
            item = (self._earlier(gateway, owner, entry["rid"])
                    if entry["rid"] != main_rid and _available(entry, key, now) else None)
            if item is not None:
                (ready if item[3] else waiting).append(item[:3])
        _, shown = _compose(ready, waiting, reply.text, first=first)
        wanted = set(shown) | ({main} if main else set())
        granted = set()

        def lease(entries):
            granted.clear()
            leased = []
            for entry in entries:
                if entry["rid"] in wanted and (entry["rid"] == main or _available(entry, key, now)):
                    granted.add(entry["rid"])
                    entry = {**entry, "to": key, "at": now}
                leased.append(entry)
            return leased

        if wanted:
            try:
                pending.change(lease)
            except Problem as error:
                # The earlier replies wait for a later message; this message's own reply still goes out.
                log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
                granted.clear()
        text, shown = _compose([item for item in ready if item[0] in granted], waiting, reply.text, first=first,
                               more=len(wanted - {main}) < len(ready))
        confirm = tuple(rid for rid in (main, *shown) if rid in granted)
        if text == reply.text and not confirm:
            return reply
        return reply.model_copy(update={"text": text, **({"confirm": confirm} if confirm else {})})

    def _earlier(self, gateway, owner, rid):
        """``(rid, message, text, ended)`` for a recorded turn that ended or waits for the owner, else None.

        An ended turn's text is its reply. A waiting one's is its approval (or question / Connect) text: never in
        ``confirm``, so it stays recorded and is shown again until it is handled and its reply comes."""
        try:
            original, _ = gateway.read(owner, NativeRead(request_id=rid))
            ended = original.status in TERMINAL
            if original.status == "completed":
                body = _result(gateway, owner, original)
            elif ended:
                body = TEXT["earlier_failed" if original.status == "unknown" else "earlier_busy"]
            else:
                waiting = self._waiting(owner, original)
                if waiting is None:
                    return None
                body = _approval_text(self._approvals(owner, original)) if waiting == "needs_approval" else TEXT[
                    waiting]
        except Problem as error:
            # An unreadable earlier turn never blocks this message's reply; the next final reply tries it again.
            log.warning("FA_TEAMS_RELAY_CATCH_UP_UNREADABLE code=%s", error.body["error"]["code"])
            return None
        return rid, opening(original.command.content), body, ended

    def _decide(self, approver, agent_id, conversation_id, command, recorded=frozenset(), relay_oid=None, *,
                personal):
        """``(outcome, background)``: the original turn once this choice is recorded on the one matching card, else a
        fixed refusal reply; ``background`` when card notices are on and that card is a background one.

        An interactive card matches when it is this Agent's and belongs to this chat's conversation or to a turn this
        owner's relay records (``recorded``): its code was shown with a later message, maybe in a new conversation.
        With card notices on, a background card matches only when this relay sent its notice with the code shown
        (ADR-0020 §3), wherever its turn runs, and only from a one-to-one chat (``personal``: the relay acknowledges
        only there); any other is answered from the workbench."""
        found, hidden = [], False
        for pid in find_approval_ids(self.hitl, approver, command.code):
            readback = self.hitl.read(approver, pid)
            call = readback.approval.call
            if call.agent_id != agent_id:
                continue
            if self.card_notice and readback.pending.command.wait == "background":
                if personal and self._notified(approver, pid, relay_oid):
                    found.append(readback)
                else:
                    hidden = True
            elif call.conversation_id == conversation_id or call.request_id in recorded:
                found.append(readback)
        if not found:
            text = ("background_workbench" if hidden else
                    "no_chat" if conversation_id is None and not recorded else "no_card")
            return RelayReply(state="failed", text=TEXT[text]), False
        if len(found) > 1:
            return RelayReply(state="failed", text=TEXT["duplicate"]), False
        readback = found[0]
        background = self.card_notice and readback.pending.command.wait == "background"
        # A button and the typed command decide the same card: only the message that decided it gets the turn's reply.
        # Buttons are only in a one-to-one chat; a group chat or channel keeps answering a repeat with the turn.
        once = self.approval_buttons and personal and not background
        return self._choose(approver, readback, command, once), background

    def _notified(self, approver, pid, relay_oid):
        """Whether ``relay_oid`` sent this card's notice to the owner with its code shown (ADR-0020 §5)."""
        from .native_card_notice import CardNotices  # it imports CHAT_PARTITION from this module

        notice, _ = CardNotices(self.hitl, self.records)._load(approver, pid)
        return notice is not None and notice.state == "sent" and notice.shown is True and notice.relay_oid == relay_oid

    def _choose(self, approver, readback, command, once=False):
        """Record ``command``'s choice on the matched card: its original turn, else a fixed refusal reply."""
        if readback.pending.command.action.category == "routine":
            # An allow on a routine card also writes its definition (the workbench route does that); not here.
            return RelayReply(state="failed", text=TEXT["approval_workbench"])
        for attempt in range(2):
            outcome = self._settled(readback, command, once)
            if outcome is not None:
                return outcome
            rules = self.hitl.rules(approver)
            pid = readback.approval.pending_id
            lost = False
            try:
                self.hitl.submit(approver, NativeHitlDecision(
                    request_id=_decision_id(pid, command, rules.revision, rules.etag),
                    pending_id=pid, pending_digest=readback.approval.pending_digest, choice=command.choice,
                    expected_rules_revision=rules.revision, expected_rules_etag=rules.etag))
            except Problem as error:
                # A concurrent decision or a rules change: read the card again and judge its saved state.
                code = error.body["error"]["code"]
                lost = error.status == 412 and code == "BEHAVIOR_CONFLICT"
                if not (code.startswith("NATIVE_HITL_") or lost) or (attempt and not lost):
                    raise
            readback = self.hitl.read(approver, pid)
            if lost and self._settled(readback, command, once) is None:
                # Another write won the same commit and nothing was saved; this message's ID stays read-only.
                return RelayReply(state="failed", text=TEXT["retry"])
        return self._settled(readback, command, once) or HANDLED

    @staticmethod
    def _settled(readback, command, once=False):
        """None while the card still waits; its original turn when this same choice is saved; else a fixed reply.

        The saved choice decides, so a card that Hosted later closed as expired still answers its first choice.
        ``once``: only when this Teams message saved it; another message's (or the workbench's) is already handled."""
        decision = readback.decision
        saved = decision.choice if decision is not None else None
        if saved is not None:
            mine = not once or decision.request_id == _decision_id(
                readback.approval.pending_id, command, decision.expected_rules_revision, decision.expected_rules_etag)
            # A workbench "allow by rule" answers a Teams 「允許」 like an allow once.
            if {"allow_rule": "allow_once"}.get(saved, saved) != command.choice or not mine:
                # The card shows the choice the store holds, never one taken from the request.
                card = {"deny": "denied", "allow_once": "allowed", "allow_rule": "allowed"}.get(saved, "handled")
                return HANDLED.model_copy(update={"card": card})
            call = readback.approval.call
            return NativeHitlTurn(agent_id=call.agent_id, conversation_id=call.conversation_id,
                                  request_id=call.request_id)
        if readback.status == "pending":
            return EXPIRED if readback.expired or readback.turn_closed else None
        if readback.status in ("expired", "interrupted"):
            return EXPIRED
        # effect_unknown or allow without a decision: a rule already let the call run.
        return HANDLED

    def _reply(self, gateway, owner, original):
        if original.status in TERMINAL:
            return ended_reply(gateway, owner, original)
        waiting = self._waiting(owner, original)
        if waiting != "needs_approval":
            return RelayReply(state="running", text=TEXT["running"]) if waiting is None else RelayReply(
                state="needs_approval", text=TEXT[waiting])
        cards = self._approvals(owner, original)
        approvals = tuple(RelayApproval(code=code, summary=summary) for code, summary in cards or ())
        return RelayReply(state="needs_approval", text=_approval_text(cards),
                          approvals=approvals if self.approval_buttons and approvals else None)

    def _waiting(self, owner, original):
        """The TEXT key of an open approval card, question or Connect card on this turn, else None."""
        if self.hitl is None:
            return None
        query = NativeHitlPendingQuery(turn=NativeHitlTurn(
            agent_id=original.agent_id, conversation_id=original.conversation_id, request_id=original.request_id))
        reads = (("needs_approval", self.hitl.pending), ("question", self.hitl.questions),
                 ("connect", self.hitl.consents))
        return next((key for key, read in reads if read(owner, query).attention), None)

    def _approvals(self, owner, original):
        """``(code, summary)`` of each open interactive approval card on this turn; routine cards stay workbench-only.
        None when one is a background card: its code is shown only in its notice, with the card's full content
        (ADR-0020 §3)."""
        query = NativeHitlPendingQuery(turn=NativeHitlTurn(
            agent_id=original.agent_id, conversation_id=original.conversation_id, request_id=original.request_id))
        cards = []
        for item in self.hitl.pending(owner, query).attention:
            pid = item.approval.pending_id
            pending = self.hitl.read(owner, pid).pending
            if pending.command.action.category == "routine":
                continue
            if self.card_notice and pending.command.wait == "background":
                return None
            cards.append((approval_code(pid), _summary(pending)))
        return cards


def _approval_text(cards):
    """One command pair per card of ``TeamsRelay._approvals``."""
    if cards is None:
        return TEXT["approval_again"]
    return "\n".join(f"這一步需要你批准{summary}。允許請回覆「允許 {code}」，拒絕請回覆「拒絕 {code}」；也可以到工作台處理。"
                     for code, summary in cards) or TEXT["approval_workbench"]


def _available(entry, key, now):
    """A recorded reply this message may carry: already handed to it, or not handed to another one recently."""
    return entry["to"] == key or now - entry["at"] >= LEASE_SECONDS


def _size(text):
    return len(text.encode("utf-16-le"))


def _compose(items, waiting, reply, *, first=False, more=False):
    """Earlier messages still waiting for the owner, then each earlier reply under its message in recorded order (with a
    heading each), a separator and this message's reply; with ``first`` this message's reply leads instead.

    Returns the text and the request IDs of the replies it carries. Earlier replies that do not fit within
    ``REPLY_UTF16_BYTES`` wait for the next message (``more`` says some already do); one that alone is too long is cut
    with a workbench pointer. Waiting texts are short and always shown whole."""
    held = "\n".join([WAITING_HEADING, "\n\n".join("「" + message + "」\n" + body for _, message, body in waiting)]
                     ) if waiting else ""
    budget = REPLY_UTF16_BYTES - _size("\n".join((held, "", CATCH_UP_HEADING, "", TEXT["earlier_more"], "",
                                                  CATCH_UP_SEPARATOR, reply)))
    blocks, shown = [], []
    for rid, message, body in items:
        block = "「" + message + "」\n" + body
        if _size(block) + 4 > budget:
            room = budget - _size("「" + message + "」\n" + CATCH_UP_CUT) - 4
            if blocks or room < CUT_MIN_UTF16_BYTES:
                break
            cut = body.encode("utf-16-le")[:room - room % 2].decode("utf-16-le", errors="ignore")
            block = "「" + message + "」\n" + cut + CATCH_UP_CUT
        blocks.append(block)
        shown.append(rid)
        budget -= _size(block) + 4
    more = ["", TEXT["earlier_more"]] if more or len(blocks) < len(items) else []
    sections = [held] if held else []
    if blocks:
        sections.append("\n".join([CATCH_UP_HEADING, "\n\n".join(blocks), *more]))
    if not sections:
        return reply, []
    earlier = "\n\n".join(sections)
    if first:
        return "\n".join([reply, "", CATCH_UP_SEPARATOR, earlier]), shown
    return "\n".join([earlier, "", CATCH_UP_SEPARATOR, reply]), shown


class Chat:
    """``TeamsChat``: one platform conversation -> one FA CID until the next reset, each row created once in the
    Agent's Team partition and never changed, so every row keeps the shape every API version reads.

    ``TeamsChatReset``, a row of its own, lists the chat's ``/foundry_new_preview`` messages (their ``tr-`` IDs), newest
    last; the current ``TeamsChat`` key adds the newest one, so a chat never reset keeps its first key. A turn reads
    the reset row once: a submit writes the conversation it opened under the key it read."""

    def __init__(self, records, scope, agent_id, relay_oid, chat_id):
        self.records, self.agent_id, self.chat = records, agent_id, (relay_oid, chat_id)
        self.partition = CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id)
        self.reset_key = _id("tn-", relay_oid, chat_id)
        self._resets = None

    def _load_resets(self):
        """The chat's reset IDs and the row's ETag; ``[], None`` for a chat never reset."""
        try:
            record = self.records.get(self.partition, self.reset_key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return [], None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != RESET_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (RESET_SCHEMA, self.reset_key, self.agent_id)
                or not isinstance(stored["resets"], list) or not 0 < len(stored["resets"]) <= RESETS_MAX
                or not all(isinstance(rid, str) and _IDENTIFIER.fullmatch(rid) for rid in stored["resets"])):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored Teams chat reset does not match its key")
        return list(stored["resets"]), record.etag

    def _resets_now(self):
        if self._resets is None:
            self._resets, _ = self._load_resets()
        return self._resets

    @property
    def key(self):
        return _id("tc-", *self.chat, *self._resets_now()[-1:])

    def conversation_id(self):
        try:
            stored = self.records.get(self.partition, self.key).payload
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None
        if (not isinstance(stored, dict) or set(stored) != CHAT_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (CHAT_SCHEMA, self.key, self.agent_id)
                or not isinstance(stored["conversation_id"], str)
                or not _IDENTIFIER.fullmatch(stored["conversation_id"])):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored Teams chat does not match its key")
        return stored["conversation_id"]

    def remember(self, conversation_id):
        try:
            self.records.create(self.partition, self.key, {
                "schema": CHAT_SCHEMA, "key": self.key, "agent_id": self.agent_id, "conversation_id": conversation_id})
        except Problem as error:
            # The first message of this chat (or a later repair) already wrote it; the original row stays.
            if error.body["error"]["code"] != "ALREADY_EXISTS":
                raise

    def repair(self, conversation_id):
        """``remember`` for a poll after the submit, only in a chat never reset: the turn may predate the reset."""
        if not self._resets_now():
            self.remember(conversation_id)

    @property
    def latest_key(self):
        """``tq-``: the newest message of this chat (since its last reset) that is about to be sent."""
        return _id("tq-", self.key)

    def latest(self):
        """``(rid, at, etag)`` of that message, or Nones before the first one."""
        try:
            record = self.records.get(self.partition, self.latest_key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None, None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != LATEST_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (LATEST_SCHEMA, self.latest_key, self.agent_id)
                or not isinstance(stored["rid"], str) or not _IDENTIFIER.fullmatch(stored["rid"])
                or type(stored["at"]) is not int):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored newest Teams message does not match its key")
        return stored["rid"], stored["at"], record.etag

    def mark(self, rid, at, etag):
        """Name ``rid`` the newest by compare-and-swap on ``etag`` (None: the first); False when another wrote first."""
        payload = {"schema": LATEST_SCHEMA, "key": self.latest_key, "agent_id": self.agent_id, "rid": rid, "at": at}
        try:
            if etag is None:
                self.records.create(self.partition, self.latest_key, payload)
            else:
                self.records.replace(self.partition, self.latest_key, payload, etag)
        except Problem as error:
            if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                raise
            return False
        return True

    def reset(self, rid):
        """Make ``rid`` (a reset message) the newest reset by compare-and-swap; a known one changes nothing."""
        for _ in range(CAS_ATTEMPTS):
            resets, etag = self._load_resets()
            if rid in resets:
                return
            payload = {"schema": RESET_SCHEMA, "key": self.reset_key, "agent_id": self.agent_id,
                       "resets": [*resets, rid][-RESETS_MAX:]}
            try:
                if etag is None:
                    self.records.create(self.partition, self.reset_key, payload)
                else:
                    self.records.replace(self.partition, self.reset_key, payload, etag)
            except Problem as error:
                # Another reset of this chat wrote first: read it again and add this one after it.
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing; send the same request again")


class SuggestionUse:
    """``SuggestionUse``: which press used an alert result's suggestion card (its ``tr-`` key), keyed by the result's
    ``hr-`` key in the Agent's Team partition. Created once before that press's turn is sent and never changed, so any
    other press finds it taken; the same press's later polls find it theirs."""

    def __init__(self, records, partition, agent_id, notice):
        self.records, self.partition, self.agent_id = records, partition, agent_id
        self.key = _id("hs-", notice)

    def holder(self):
        """The press that used the card, or None while it is unused."""
        try:
            stored = self.records.get(self.partition, self.key).payload
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None
        if (not isinstance(stored, dict) or set(stored) != USE_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (USE_SCHEMA, self.key, self.agent_id)
                or not isinstance(stored["by"], str) or not _IDENTIFIER.fullmatch(stored["by"])):
            raise Problem(502, "TEAMS_SUGGESTION_INVALID", "the stored suggestion card use does not match its key")
        return stored["by"]

    def claim(self, by):
        """True when the card is ``by``'s: this call created the row, or it already names ``by``."""
        try:
            self.records.create(self.partition, self.key, {
                "schema": USE_SCHEMA, "key": self.key, "agent_id": self.agent_id, "by": by})
        except Problem as error:
            if error.body["error"]["code"] != "ALREADY_EXISTS":
                raise
            return self.holder() == by
        return True


class Pending:
    """``TeamsPending``: the turns whose reply the owner's Teams has not got yet, for one relay and its Agent.

    A row of its own next to ``TeamsChat`` (same Team partition), so a ``TeamsChat`` row keeps the shape every API
    version reads. Keyed by relay, Agent and owner rather than by platform conversation, so a late reply still comes
    with the next message after ``/foundry_new_preview`` started a new conversation. ``pending`` keeps recorded order:
    ``rid``, the Teams message ``to`` that last carried (or waited for) it and ``at`` when. It changes only by ETag
    compare-and-swap; once created the row stays (an empty list when nothing waits)."""

    def __init__(self, records, scope, agent_id, key, clock=time.time):
        self.records, self.agent_id, self.key, self.clock = records, agent_id, key, clock
        self.partition = CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id)

    def _load(self):
        try:
            record = self.records.get(self.partition, self.key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != PENDING_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (PENDING_SCHEMA, self.key, self.agent_id)
                or not _valid_pending(stored["pending"])):
            raise Problem(502, "TEAMS_PENDING_INVALID", "the stored Teams pending replies do not match their key")
        # Not carried or recorded for PENDING_MAX_AGE (e.g. kept through a relay rollback): no longer 「剛完成」, and the
        # workbench has had it all along. A row written under a higher cap keeps its newest, as recording does. The
        # next change writes the shorter list.
        now = int(self.clock())
        kept = [entry for entry in stored["pending"] if now - entry["at"] < PENDING_MAX_AGE][-PENDING_MAX:]
        if len(kept) < len(stored["pending"]):
            # Repeats on every read until a change writes the shorter list, so info; record() warns once per drop.
            log.info("FA_TEAMS_RELAY_PENDING_TRIMMED count=%d", len(stored["pending"]) - len(kept))
            stored = {**stored, "pending": kept}
        return stored, record.etag

    def entries(self):
        stored, _ = self._load()
        return [] if stored is None else [dict(entry) for entry in stored["pending"]]

    def change(self, update):
        """Replace ``pending`` with ``update(pending)`` by compare-and-swap, creating the row on its first change."""
        for _ in range(CAS_ATTEMPTS):
            stored, etag = self._load()
            before = [] if stored is None else [dict(entry) for entry in stored["pending"]]
            after = update([dict(entry) for entry in before])
            if after == before:
                return after
            payload = {"schema": PENDING_SCHEMA, "key": self.key, "agent_id": self.agent_id, "pending": after}
            try:
                if stored is None:
                    self.records.create(self.partition, self.key, payload)
                else:
                    self.records.replace(self.partition, self.key, payload, etag)
            except Problem as error:
                # Another poll, message or acknowledgement wrote first: read it again and redo the change.
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return after
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing; send the same request again")

    def record(self, rid, key, now):
        """Keep ``rid`` until a reply carrying it is acknowledged; ``key`` is the message waiting for it now."""

        def add(entries):
            if any(entry["rid"] == rid for entry in entries):
                return entries
            entries.append({"rid": rid, "to": key, "at": now})
            if len(entries) > PENDING_MAX:
                # Bounded row: the oldest waiting reply is dropped from Teams; it stays in the workbench.
                log.warning("FA_TEAMS_RELAY_PENDING_DROPPED count=%d", len(entries) - PENDING_MAX)
            return entries[-PENDING_MAX:]

        self.change(add)


def _valid_pending(entries):
    """Shape only: the cap can change between writes, so a longer list is trimmed on read rather than refused."""
    return (isinstance(entries, list)
            and len({entry.get("rid") for entry in entries if isinstance(entry, dict)}) == len(entries)
            and all(isinstance(entry, dict) and set(entry) == {"rid", "to", "at"}
                    and all(isinstance(entry[name], str) and _IDENTIFIER.fullmatch(entry[name]) for name in ("rid", "to"))
                    and type(entry["at"]) is int for entry in entries))


def ended_reply(gateway, owner, original):
    """An ended turn as Teams shows it: its result, or the fixed text the workbench also shows for it."""
    if original.status == "unknown" and (original.environment_notice is not None
                                         and original.environment_notice.kind == "earlier_version_unfinished"):
        # ADR-0009 §7a (e): say why and that a new message is needed, as the workbench does.
        return RelayReply(state="failed", text=NOTICE_TEXT["earlier_version_unfinished"])
    state = {"busy_refused": "busy", "unknown": "failed", "completed": "done"}[original.status]
    return RelayReply(state=state, text=_result(gateway, owner, original) if state == "done" else TEXT[state])


def _result(gateway, owner, original):
    status, _ = gateway.read(owner, NativeTurnStatusRead(
        conversation_id=original.conversation_id, request_id=original.request_id))
    if status.text is not None:
        return status.text
    parts, part = [], 0
    while part is not None:
        page, _ = gateway.read(owner, NativeResult(
            conversation_id=original.conversation_id, request_id=original.request_id, part=part))
        parts.append(page.text)
        part = page.next_part
    text, result = "".join(parts), status.receipt.result
    raw = text.encode("utf-8")
    if len(raw) != result.text_bytes or hashlib.sha256(raw).hexdigest() != result.text_sha256:
        raise Problem(502, "NATIVE_RESULT_INCOMPLETE", "the complete original result length or hash differs")
    return text


def _acknowledges(request):
    return request.headers.getlist(ACK_HEADER) == ["1"]


def install_teams_relay_routes(app, composition, *, environ=None, records=None, clock=time.time) -> None:
    environ = os.environ if environ is None else environ
    agents = teams_relay_agents(environ)
    # Parsed even with relays off, so a map naming a relay that is not allowlisted stops startup either way.
    notify = notify_relays(environ, agents)
    suggestions = suggestion_card_enabled(environ)
    if agents is None:
        return
    if records is None and getattr(app.state, "team_data", None) is not None:
        records = app.state.team_data.records
    if records is None or composition.runtime.work_policy is None:
        raise ValueError(ENABLED_ENV + " requires native turns and the Team data Table")
    card_notice, result_notice, workbench = card_notice_enabled(environ), result_notice_enabled(environ), None
    images, approval_buttons = _switch(IMAGES_ENV, environ), _switch(APPROVAL_BUTTONS_ENV, environ)
    if result_notice and not card_notice:
        raise ValueError(RESULT_NOTICE_ENV + " requires " + CARD_NOTICE_ENV + "=1")
    if result_notice or images:
        from .native_card_notice import workbench_url  # it imports CHAT_PARTITION from this module

        workbench = workbench_url(environ)
    service = TeamsRelay(composition, agents, records, hitl=getattr(app.state, "native_hitl", None), clock=clock,
                         notify=notify, card_notice=card_notice, result_notice=result_notice, workbench=workbench,
                         images=images, approval_buttons=approval_buttons)
    tokens = composition.verifier.tokens

    async def relay_identity(request):
        if len(request.headers.getlist("authorization")) != 1:
            raise Problem(401, "BEHAVIOR_UNAUTHENTICATED", "one authorization header is required")
        claims = await run_in_threadpool(tokens.verified_claims, request)
        relay_oid = claims["oid"]
        if relay_oid not in agents or "scp" in claims or claims.get("idtyp", "app") != "app":
            log.warning("FA_TEAMS_RELAY_DENIED")
            raise Problem(403, "TEAMS_RELAY_DENIED", "an allowlisted app-only relay identity is required")
        return relay_oid

    @app.post(PATH)
    async def relay_turn(request: Request):
        relay_oid = await relay_identity(request)
        turn = await _body(request, RelayTurn)
        reply = await run_in_threadpool(partial(service.turn, catch_up=_acknowledges(request)), relay_oid, turn)
        log.warning("FA_TEAMS_RELAY agent_id=%s state=%s", agents[relay_oid], reply.state)
        response = _response(reply)
        if reply.environment_notice is not None and reply.environment_notice.kind in SLOT_NOTICE_KINDS:
            # Starlette runs it only after the whole reply was sent to the relay (先送、後清).
            response.background = BackgroundTask(service.clear_notice, relay_oid, reply.environment_notice)
        return response

    @app.post(DECISIONS_PATH)
    async def relay_decision(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayDecision)
        reply = await run_in_threadpool(partial(service.decision, catch_up=_acknowledges(request)), relay_oid, command)
        log.warning("FA_TEAMS_RELAY_DECISION agent_id=%s choice=%s state=%s", agents[relay_oid], command.choice, reply.state)
        return _response(reply)

    if suggestions:
        @app.post(SUGGESTIONS_PATH)
        async def relay_suggestion(request: Request):
            relay_oid = await relay_identity(request)
            command = await _body(request, RelayPick)
            reply = await run_in_threadpool(partial(service.suggestion, catch_up=_acknowledges(request)), relay_oid,
                                            command)
            log.warning("FA_TEAMS_RELAY_SUGGESTION agent_id=%s pick=%s state=%s card=%s", agents[relay_oid],
                        command.pick, reply.state, reply.card)
            response = _response(reply)
            if reply.environment_notice is not None and reply.environment_notice.kind in SLOT_NOTICE_KINDS:
                response.background = BackgroundTask(service.clear_notice, relay_oid, reply.environment_notice)
            return response

    @app.post(RESETS_PATH)
    async def relay_reset(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayReset)
        reply = await run_in_threadpool(service.reset, relay_oid, command)
        log.warning("FA_TEAMS_RELAY_RESET agent_id=%s state=%s", agents[relay_oid], reply.state)
        return _response(reply)

    @app.post(ACKS_PATH)
    async def relay_ack(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayAck)
        result = await run_in_threadpool(service.ack, relay_oid, command)
        log.warning("FA_TEAMS_RELAY_ACK agent_id=%s cleared=%d", agents[relay_oid], result.cleared)
        return _response(result)

    if not images:
        return

    @app.post(IMAGES_PATH)
    async def relay_image(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayImageRead)
        content = await run_in_threadpool(service.image, relay_oid, command)
        log.warning("FA_TEAMS_RELAY_IMAGE agent_id=%s", agents[relay_oid])
        # A 512 KiB screenshot in base64 exceeds the default reply bound; the workbench's image read uses this one.
        return _response(content, max_bytes=MAX_NATIVE_TURN_HTTP_BYTES)

