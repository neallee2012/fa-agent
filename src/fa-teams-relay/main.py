"""Teams relay (docs/teams-chat-design.md, N2): one Teams message in, the FA Agent's reply out.

Published to Teams through Foundry as a native Activity agent. It never calls a model and stores nothing: it forwards
the message to the FA API with its own managed identity, polls the same body until the API has an answer, and sends
that answer into the chat. Teams shows the typing indicator meanwhile; a Teams one-to-one chat shows a status line
instead, which the reply replaces (a stream, E1). In a one-to-one chat it also tells the API it acknowledges replies (``X-FA-Relay-Ack: 1``); an API that then adds earlier replies the relay had stopped waiting for
lists them in ``confirm``, and the relay acknowledges them once the reply is sent.

ADR-0021: a done reply that lists screenshots (``images``) is followed, in a one-to-one chat, by one message per image
fetched from the API, and by one line pointing to the workbench when any of them did not arrive.

ADR-0020: with ``FA_TEAMS_RELAY_NOTIFY_CALLER`` set, ``/invocations`` takes a notice from that caller (the FA API's
managed identity) and sends it into the owner's one-to-one chat with a proactive message. A card notice is one Adaptive
Card message per card: the step in full with 「允許」「拒絕」 buttons. A card that does not fit, or that Teams did not take,
goes as text followed by a small button card. A press (an adaptiveCard/action invoke, or a message for an Action.Submit
card) decides with the choice and the code alone, and goes to the API exactly like the typed 「允許 123456」.
A reply in a one-to-one chat that lists ``approvals`` (an API with ``FA_TEAMS_RELAY_APPROVAL_BUTTONS``) is followed by
the same button card for each of them; its text then only points at the cards (a typed command still works), so a
card that did not go out is followed by its typed commands. A press of an alert result's old suggestion card (ADR-0028
step 2 removed them) still goes to ``/suggestions``, whose fixed reply starts nothing. A waiting alert turn's
question (``ask_user``) comes the same way, as a card with one button per choice and, when allowed, a box for the owner's
own answer; a press goes to ``/answers``, whose reply only says whether the answer reached that turn.
"""

import asyncio
import base64
import hashlib
import html
import io
import json
import logging
import math
import os
import random
import re
import sys
import time
import unicodedata
from html.parser import HTMLParser
from typing import Annotated, Literal, NamedTuple
from urllib.parse import unquote, urlsplit

import aiohttp
import httpx
from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import get_request_context
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from microsoft_agents.activity import (Activity, Attachment, ChannelAccount, ConversationAccount,
                                       ConversationReference, InvokeResponse, StreamInfo)
from microsoft_agents.hosting.core.app import TypingOptions
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError, model_validator
from starlette.responses import JSONResponse

PATH = "/teams-relay/v1/turns"
DECISIONS_PATH = "/teams-relay/v1/decisions"
ACKS_PATH = "/teams-relay/v1/acks"
RESETS_PATH = "/teams-relay/v1/resets"
IMAGES_PATH = "/teams-relay/v1/images"
SUGGESTIONS_PATH = "/teams-relay/v1/suggestions"
ANSWERS_PATH = "/teams-relay/v1/answers"
# The replies that may list images: a turn's and an approval decision's.
IMAGE_PATHS = (PATH, DECISIONS_PATH)
# ADR-0021: Teams' size limit for one activity is unverified, so each image goes as its own message within one image's
# budget; images past MAX_IMAGES, or past the phase's bound, are left to the workbench.
MAX_IMAGES, IMAGE_FETCH_SECONDS, IMAGES_SECONDS = 4, 10, 45
IMAGE_BASE64_BYTES, IMAGE_MAX_SIDE = 200_000, 1024
# Tried in order until the JPEG fits the budget.
IMAGE_SIDES, IMAGE_QUALITIES = (IMAGE_MAX_SIDE, 800, 640), (85, 70)
# Decoding allocates the whole bitmap (4 bytes a pixel as RGBA, 64 MB at this bound): a larger image is refused from its
# header (a decompression bomb). A 1280 x 12,000 full-page screenshot still fits.
IMAGE_MAX_PIXELS = 16_000_000
IMAGES_FALLBACK = "這則回覆有 {count} 張圖片，請到工作台查看。"
IMAGES_FALLBACK_URL = "這則回覆有 {count} 張圖片，請到工作台查看：{url}"
# A header, not a body field: the API's bodies are strict (an older API would refuse a new field) and it ignores headers
# it does not know, so either deploy order works. Only an API that sees it records late replies for this relay to ack.
ACK_HEADER = "X-FA-Relay-Ack"
# A header for the same reason: what the API tells the assistant about where the owner is.
TIME_ZONE_HEADER = "X-FA-Time-Zone"
TIME_ZONE = re.compile(r"[A-Za-z0-9_+/\-]{1,64}")
# Catch-up is per owner across conversations, so only a Teams one-to-one chat sends the header. The Copilot window's
# one-to-one is "groupChat" on the wire (E1, docs/teams-activity-relay-plan.md Appendix A), so it gets no catch-up.
PERSONAL = "personal"
# ADR-0020 §1: a one-to-one chat's turns and decisions also carry its conversation reference, so the API can later
# send the owner a notice there. A body field, unlike the ack header: an API older than ADR-0020 PR2 refuses it (422),
# so it stays off until that API is deployed.
SEND_REFERENCE_ENV = "FA_TEAMS_RELAY_SEND_REFERENCE"
# The API's bounds for each value (native_teams_reach.RelayReference); past one the reference is left out rather than
# the whole message refused.
REFERENCE_BOUNDS = {"service_url": 256, "conversation_id": 512, "tenant_id": 64, "bot_id": 256}
# One short try: a lost acknowledgement only means the API offers those replies again later (a rare repeat, never a loss).
ACK_SECONDS = 5
# The fixed approval command; anything else (even 「允許他吧」) is a normal message for the model.
COMMAND = re.compile(r"(允許|拒絕)\s+([0-9]{6})")
CHOICE = {"允許": "allow_once", "拒絕": "deny"}
CODE = re.compile(r"[0-9]{6}")
# ADR-0020 §3 buttons. Its data is the typed command's two values and nothing else the relay reads. "execute"
# (Action.Execute): a press is an adaptiveCard/action invoke Teams answers in place with the card the relay returns.
# "submit" (Action.Submit): a press is an ordinary message; cards already sent that way keep working in either mode.
BUTTON_MODE_ENV = "FA_TEAMS_RELAY_BUTTON_MODE"
VERB = "fa_decide"
ACTION_INVOKE = "adaptiveCard/action"
CARD_TYPE = "application/vnd.microsoft.card.adaptive"
MESSAGE_TYPE = "application/vnd.microsoft.activity.message"
FOLLOW_UP_SECONDS = 300
# Teams applies an invoke's answer card when that answer reaches the client, after the handler returns: a card update
# sent around then can be applied first and covered by the 處理中 answer (dev 2026-12-04). The follow-up waits this long
# after the handler before it touches the card.
INVOKE_SETTLE_SECONDS = 2.0
# A delivered result notice rewrites at most this many decided cards of its chat that no confirm write reached.
RESULT_NOTICE_SLOTS = 5
# Teams' 429/503 name a Retry-After; the relay waits it out, each wait between the default and the cap, within one
# budget and a bounded number of attempts per card update.
RETRY_AFTER_CAP, RETRY_AFTER_BUDGET, RETRY_AFTER_DEFAULT, UPDATE_ATTEMPTS = 15, 45, 1, 8
# What the relay last decided for each pressed card message (in memory, per replica).
BOARD_SIZE, BOARD_SECONDS = 2048, 6 * 3600
# Decided states a later 已處理過 never replaces.
STICKY = frozenset({"allowed", "denied", "expired"})
# A question card's saved answer also stays when another press of the card (any button, or the Action.Submit
# fallback) comes back 已處理過; it is not an approval card, so Board.refresh never writes it.
SETTLED = STICKY | {"answered"}
BUTTONS = (("允許", "allow_once"), ("拒絕", "deny"))
# An alert result's suggestion card, no longer sent (ADR-0028 step 2): a press of one already in a chat names the result
# (``fa_suggest``, the API's ``hr-`` key) and the item (``pick``) with its text, or ``other`` with ``fa_other``.
SUGGEST_VERB = "fa_suggest"
NOTICE_KEY = re.compile(r"^hr-[0-9a-f]{40}$")
OTHER_INPUT = "fa_other"
# A card's item count and what the owner may type.
MAX_SUGGESTIONS, OTHER_CHARS = 3, 2_000
# Teams shows a button title on one line; the card body has each item whole.
TITLE_CHARS = 40
# A waiting alert turn's question card: its data names the question (``fa_answer``, the API's ``qn-`` key) and the
# choice's number (``pick``), or ``other`` with what the owner typed in ``fa_answer_text``. Not the choice's text: the
# API maps the number to the saved choice, and ten 200-character choices twice over (Action.Execute and its fallback)
# would push a full card past TEXT_UTF16_BYTES.
ANSWER_VERB = "fa_answer"
QUESTION_KEY = re.compile(r"^qn-[0-9a-f]{40}$")
ANSWER_INPUT = "fa_answer_text"
MAX_CHOICES, QUESTION_CHARS, CHOICE_CHARS = 10, 2_000, 200
QUESTION_HEAD = "助理在告警處理中有問題要問你（約 {minutes} 分鐘內回答；沒回答時助理會先用手上的資料完成）："
ANSWER_OTHER = "輸入你自己的回答"
ANSWER_OTHER_EMPTY = "請先輸入你的回答。"
ANSWER_SEND = "送出我的回答"
ANSWER_DONE = {"answered": "✅ 已送出你的回答。"}
# A waiting turn's own cards (ADR-0020 補充): past this many the reply's text still carries every typed command.
MAX_APPROVAL_CARDS = 3
# Teams' RichTextBlock breaks a line only where the text allows it, so a long URL ran past the card's edge and took the
# summary's 「…」 with it (dev 2026-12-15). A longer run of ASCII than this gets a zero-width space every so many characters.
UNBROKEN = re.compile(r"[!-~]{32}(?=[!-~])")
CARD_APPROVAL = "這一步需要你批准{summary}（代碼 {code}）。"
CARD_TYPED = "也可以回覆「允許 {code}」或「拒絕 {code}」。"
CARD_UNSENT = "按鈕卡可能沒送到：批准{summary}請回覆「允許 {code}」，不批准請回覆「拒絕 {code}」。"
CARD_AGAIN = "代碼 {code}：請按「允許」或「拒絕」。"
CARD_WORKING = "處理中…（代碼 {code}）"
# The API's ``card`` on a decision reply: what the card now is. Anything else (none: no card, retry, error) gives the
# pressed card its buttons back.
CARD_DONE = {"allowed": "✅ 已允許", "denied": "⛔ 已拒絕", "handled": "已處理過", "expired": "已過期",
             **ANSWER_DONE}
# The Teams command that starts a new conversation. It reaches the relay as text (E1), so the relay asks the API to
# open a new FA conversation for this chat (Neal 2026-12-02, decision 4).
NEW_CHAT = "/foundry_new_preview"
POLL_SECONDS = 3
# E1: a reply must go out within ~342 s of the message before the relay session stops; Neal 2026-12-02 accepted 280.
WAIT_SECONDS = 280
# A card update is cosmetic: the decided card, two tries of 8 s; the 處理中 card before the decision, one try of 5 s.
UPDATE_SECONDS, WORKING_SECONDS = 8, 5
FINAL = frozenset({"done", "needs_approval", "busy", "refused", "failed"})
# Teams sends a typed message's formatted copy as a text/html attachment next to its text.
TEXT_ATTACHMENTS = frozenset({"text/html"})
# A long URL as Teams shows it, cut somewhere after its host (dev 2026-12-24: the message's text had only this).
SHORT_URL = re.compile(r"(https?://[^/\s]{1,255}/\S{0,2000}?)(?:…|\.{3})")
# The API's bound for a message's text, as JSON (behavior_assistant_wire.InstructionSubmit); past it the whole message is
# refused.
TURN_JSON_BYTES = 8192
# Fenced code and code spans, whose ``**`` is no bold mark, and a bold mark.
MARKDOWN_CODE = re.compile(r"^ *(```|~~~).*?(?:\1|\Z)|(?<!`)(`+)(?!`).*?(?<!`)\2(?!`)", re.DOTALL | re.MULTILINE)
BOLD_MARK = re.compile(r"(?<![*\\])\*\*(?!\*)")
# Texts for answers the API never gave; every other reply is the API's own text. At the wait bound that is its last
# running text: only an API that records late replies for this relay says they come with the next message.
UNCONFIRMED = "暫時無法確認助理有沒有收到；請先到工作台查看，再決定要不要重傳。"
TEXT_ONLY = "v1 只收文字。"
NOT_OWNER = "這個助理只回應它的主人。"
WORKING = "助理正在處理這則訊息。"
# ADR-0020: the only identity whose invocations the relay sends; unset, /invocations answers 501 as before.
NOTIFY_CALLER_ENV = "FA_TEAMS_RELAY_NOTIFY_CALLER"
# The relay's own app ID for a proactive send, as the platform sets it (E2 probe).
CLIENT_ID_KEY = "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID"
# Teams asks for a retry with these (rate-limit docs): a few short tries inside the one invocation, 3.5 s of backoff at
# most; anything still failing is left to the API's 120-second lease (ADR-0020 §5 step 6).
RETRY_STATUSES = frozenset({412, 429, 502, 504})
RETRIES, BACKOFF_SECONDS = 3, 0.25
# A 403 with one of these means the owner blocked or removed the app; sending again cannot help (ADR-0020 §2).
BLOCKED_CODES = frozenset({"MessageWritesBlocked", "ForbiddenOperationException"})
# The relay's conservative bound for one Teams message (docs/teams-chat-design.md); the API sizes notices to fit it.
TEXT_UTF16_BYTES = 24_000
# The card notice template (ADR-0020 §3). The API sizes each notice with the same template before it sends one, so a
# change here changes that size too.
NOTICE_HEAD = "助理有 {count} 步在等你批准。"
NOTICE_CARD = ("{index}. 工具：{tool}\n目標：{target}\n參數：{arguments}\n"
               "約剩 {minutes} 分鐘。回「允許 {code}」執行這一步一次；回「拒絕 {code}」不執行。")
NOTICE_MORE = "另外 {more} 步放不進這則訊息，請到工作台處理。"
NOTICE_WORKBENCH = "也可以到工作台處理：{url}"
NOTICE_WORKBENCH_NO_URL = "也可以到工作台處理。"
# The whole-card form of the same notice (Neal 2026-12-24): what waits, each argument on its own line, the exact JSON
# folded under a button, and the approval buttons. The template above stays the fallback, and the size the API measures.
CARD_HEAD = "助理想執行 1 個動作，等你批准（約剩 {minutes} 分鐘）"
CARD_HEAD_MANY = "助理想執行 {count} 個動作，等你批准：第 {index} 個（約剩 {minutes} 分鐘）"
CARD_NO_ARGUMENTS = "（沒有參數）"
CARD_RAW, CARD_WORKBENCH = "顯示原始 JSON", "到工作台"
# What a pressed card shows again, carried in its button's data next to the choice and the code. Never sent to the API.
SHOWN_KEY = "fa_shown"


class FaApi:
    def __init__(self, api_url, audience, credential, *, transport=None):
        address = urlsplit(api_url)
        if address.scheme != "https" or not address.hostname or address.path not in {"", "/"} or address.query:
            raise ValueError("BEHAVIOR_API_URL must be the HTTPS origin of the FA API")
        self.origin, self.scope, self.credential = api_url.rstrip("/"), audience + "/.default", credential
        self.http = httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False)

    async def post(self, turn, timeout, path=PATH, *, ack, zone=None):
        token = (await self.credential.get_token(self.scope)).token
        return await self.http.post(self.origin + path, json=turn, timeout=timeout, headers={
            "Authorization": "Bearer " + token, **({ACK_HEADER: "1"} if ack else {}),
            **({TIME_ZONE_HEADER: zone} if zone else {})})


class Host(ActivityAgentServerHost, InvocationAgentServerHost):
    """Serves invocations too: on dev an agent that declared only the activity protocol never reached Running (E1).
    Without ``FA_TEAMS_RELAY_NOTIFY_CALLER`` it has no handler there, so ``/invocations`` answers 501."""


def log(tag, **fields):
    line = " ".join([tag, *(f"{key}={value}" for key, value in fields.items())])
    # One write per line: the session log stream splits stdout per write.
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    # App Insights keeps logging records, not stdout (dev 2026-12-02); the perf lane reads FA_RELAY_TIMING there.
    logging.getLogger("fa_teams_relay").warning(line)


def now_ms():
    return int(time.time() * 1000)


def card_state(reply):
    card = reply.get("card")
    return card if isinstance(card, str) and card in CARD_DONE else None


def reply_images(reply):
    """The screenshots a done turn reply lists, or None. A malformed list counts as none; the text goes as it is."""
    if reply["state"] != "done" or not reply.get("images"):
        return None
    try:
        return Images.model_validate({"images": reply["images"], "workbench_url": reply.get("workbench_url")})
    except ValidationError:  # its text quotes the reply, so it is never logged
        log("FA_RELAY_IMAGES_INVALID")
        return None


def reply_approvals(reply):
    """The cards a waiting reply lists for buttons, at most ``MAX_APPROVAL_CARDS``, or None. A malformed list counts as
    none; the text goes as it is."""
    if reply["state"] != "needs_approval" or not reply.get("approvals"):
        return None
    try:
        return APPROVALS.validate_python(reply["approvals"])[:MAX_APPROVAL_CARDS]
    except ValidationError:  # its text quotes the reply, so it is never logged
        log("FA_RELAY_APPROVALS_INVALID")
        return None


async def ignore_card(card):
    pass


async def relay(api, turn, *, path=PATH, ack=False, zone=None, on_card=ignore_card, clock=time.monotonic,
                sleep=asyncio.sleep):
    """Poll one request body at ``path`` until the API answers with a final state or the wait bound passes.

    Returns the reply text, the request IDs it confirms, the decided card's state (``CARD_DONE``, else None), the
    API's final state (None at the wait bound or without an answer), for a turn, a decision or a suggestion press its
    ``Images`` (else None) and, in a one-to-one chat, the ``Approval`` cards to show buttons for (else None). Only
    ``IMAGE_PATHS`` replies can carry images; other routes' are ignored. ``ack``: this chat takes earlier replies (a
    one-to-one chat), so the requests say the relay acknowledges them. ``zone``: the sender's time zone, sent as a
    header. ``on_card`` hears a card's state as soon as a
    running poll carries one. A confirmed state sticks: a later poll without ``card`` (an older API replica) or a later
    4xx does not take it back."""
    deadline, running, card = clock() + WAIT_SECONDS, None, None
    while True:
        try:
            response = await api.post(turn, timeout=max(1.0, deadline - clock()), path=path, ack=ack,
                                      **({"zone": zone} if zone else {}))
            if response.status_code == 200:
                reply = response.json()
                if reply["state"] in FINAL:
                    # A reply that lists approval cards shows what they would run, as it is; others are Markdown.
                    text = reply["text"] if reply.get("approvals") else bold(reply["text"])
                    return (text, tuple(reply.get("confirm") or ()), card_state(reply) or card, reply["state"],
                            reply_images(reply) if path in IMAGE_PATHS else None, reply_approvals(reply) if ack else None)
                if reply.get("not_dispatched") is not True:  # a poll that took nothing confirms nothing
                    running, seen = reply["text"], card_state(reply)
                    if seen and seen != card:
                        card = seen
                        await on_card(card)
            elif 400 <= response.status_code < 500:
                # Refused before any turn (bad identity, conflict, invalid message); sending it again cannot help. After
                # a poll already confirmed the turn, the owner still gets that confirmation.
                return (UNCONFIRMED, (), None, None, None, None) if running is None else (
                    running, (), card, None, None, None)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        if clock() + POLL_SECONDS >= deadline:
            # No 2xx ever confirmed receipt: the reply may have been lost, so the owner checks the workbench before resending.
            return (UNCONFIRMED, (), None, None, None, None) if running is None else (
                running, (), card, None, None, None)
        await sleep(POLL_SECONDS)


async def acknowledge(api, turn, request_ids):
    """Tell the API this relay sent the replies of ``request_ids``; every failure is ignored and they stay recorded."""
    try:
        await api.post({"chat_id": turn["chat_id"], "user_oid": turn["user_oid"], "request_ids": list(request_ids)},
                       timeout=ACK_SECONDS, path=ACKS_PATH, ack=True)
    except Exception:  # token or network: the records stay and come again with a later message
        pass


def send_reference(environ):
    value = environ.get(SEND_REFERENCE_ENV, "")
    if value not in {"", "0", "1"}:
        raise ValueError(SEND_REFERENCE_ENV + " must be absent, 0 or 1")
    return value == "1"


def time_zone(activity):
    """The sender's time zone as Teams gives it: ``localTimezone``, else the ``clientInfo`` entity; None without either
    (some mobile clients) or when it is not a plain name. The API checks that the zone exists."""
    named = [activity.local_timezone] + [getattr(item, "timezone", None) for item in activity.entities or ()
                                         if item.type == "clientInfo"]
    return next((zone for zone in named if isinstance(zone, str) and TIME_ZONE.fullmatch(zone)), None)


def conversation_reference(activity):
    """A one-to-one chat's address in the SDK reference's JSON names, or None when a value is missing or too long.

    The same values ``get_conversation_reference()`` takes from the activity, and only those a proactive send needs."""
    values = {"service_url": activity.service_url, "conversation_id": activity.conversation.id,
              "tenant_id": getattr(activity.conversation, "tenant_id", None),
              "bot_id": activity.recipient.id if activity.recipient else None}
    if (not (values["service_url"] or "").startswith("https://")
            or not all(value and len(value) <= REFERENCE_BOUNDS[name] for name, value in values.items())):
        return None
    return {"serviceUrl": values["service_url"], "bot": {"id": values["bot_id"]}, "conversation": {
        "id": values["conversation_id"], "tenantId": values["tenant_id"], "conversationType": PERSONAL}}


def button_mode(environ):
    value = environ.get(BUTTON_MODE_ENV, "") or "execute"
    if value not in {"execute", "submit"}:
        raise ValueError(BUTTON_MODE_ENV + " must be absent, execute or submit")
    return value


class Decision(NamedTuple):
    """A typed 「允許／拒絕 代碼」 or a press of its button: the same two values either way."""

    choice: str
    code: str
    # What the pressed card showed (``Shown``), to show it again; it takes no part in the decision.
    shown: "Shown | None" = None

    @property
    def key(self):
        """The pressed card's identity in the ``Board``, with the platform user."""
        return self.code

    @property
    def same(self):
        """A press while one with these values is in flight shares its decision."""
        return self.choice, self.code

    def body(self):
        return {"choice": self.choice, "code": self.code}, DECISIONS_PATH

    def working(self):
        return working_card(self.code, self.shown)

    def again(self, mode):
        return again_card(self.code, mode, self.shown)

    def done(self, state):
        return done_card(state, self.code, self.shown)

    def failed(self, text):
        return card([text, CARD_TYPED.format(code=self.code)], shown=self.shown)

    @property
    def record(self):
        return self.shown


class Pick(NamedTuple):
    """A press on an alert result's old suggestion card: ``pick`` an item (``text`` as the card showed it) or ``other``
    with what the owner typed. The API only answers it in words (ADR-0028 step 2), so the card stays as it was and
    nothing about it says 處理中."""

    notice: str
    pick: str
    text: str
    record = None

    @property
    def key(self):
        return self.notice

    @property
    def same(self):
        # One card, one turn: a second press of any of its buttons while the first is in flight shares the first.
        return (self.notice,)

    def body(self):
        return {"notice": self.notice, "pick": self.pick, "text": self.text}, SUGGESTIONS_PATH

    def working(self):
        return None

    def again(self, mode):
        return None

    def done(self, state):
        return None

    def failed(self, text):
        return None


class Answer(Pick):
    """A press on a waiting alert turn's question card: a ``Pick`` (personal chat only, one flight per card) whose
    reply only says whether the answer reached the turn. Its card is decided by ``answered``, ``handled`` or
    ``expired``."""

    __slots__ = ()

    def body(self):
        return {"notice": self.notice, "pick": self.pick, **({"text": self.text} if self.pick == "other" else {})}, \
            ANSWERS_PATH

    def done(self, state):
        return card([CARD_DONE[state]]) if state in {*ANSWER_DONE, "handled", "expired"} else None


def action_data(activity, verb):
    """A pressed button's data: a message's ``value`` (Action.Submit), or an adaptiveCard/action invoke's
    ``value.action.data`` under ``verb`` (Action.Execute); None when it is neither."""
    value = activity.value
    if activity.type == "invoke":
        action = value.get("action") if activity.name == ACTION_INVOKE and isinstance(value, dict) else None
        value = action.get("data") if isinstance(action, dict) and action.get("verb") == verb else None
    return value if isinstance(value, dict) else None


def picked(activity, verb, key, pattern, count, typed, echoed=True):
    """``(card key, pick, text)`` of a press on a card with ``count`` numbered items and a box (input ``typed``), or
    None. ``echoed``: an item's button carries its text; otherwise its text is "" and only the number counts."""
    value = action_data(activity, verb)
    if value is None or not isinstance(value.get(key), str) or not pattern.fullmatch(value[key]):
        return None
    pick = value.get("pick")
    numbered = isinstance(pick, str) and pick in {str(index) for index in range(1, count + 1)}
    if numbered and not echoed:
        return value[key], pick, ""
    text = value.get(typed) if pick == "other" else value.get("text") if numbered else None
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > OTHER_CHARS:
        return None
    return value[key], pick, text.strip()


def button(activity):
    """The ``Decision``, ``Pick`` or ``Answer`` of a pressed card button, or None.

    A typed approval command wins over any button data next to it; otherwise valid data decides whatever the text says.
    Of a decision's data only the two values a typed command carries decide anything: never a tool, pending ID or user;
    what the card showed (``fa_shown``) is read only to show it again. Of a
    suggestion's or a question's only its key, the item and its text, or what the owner typed. Keys Teams adds are
    ignored."""
    if COMMAND.fullmatch((activity.text or "").strip()):
        return None
    value = action_data(activity, VERB)
    if value is not None:
        choice, code = value.get("fa_choice"), value.get("code")
        if isinstance(choice, str) and choice in CHOICE.values() and isinstance(code, str) and CODE.fullmatch(code):
            return Decision(choice, code, Shown.read(value.get(SHOWN_KEY)))
    if suggestion := picked(activity, SUGGEST_VERB, "fa_suggest", NOTICE_KEY, MAX_SUGGESTIONS, OTHER_INPUT):
        return Pick(*suggestion)
    if reply := picked(activity, ANSWER_VERB, "fa_answer", QUESTION_KEY, MAX_CHOICES, ANSWER_INPUT, echoed=False):
        return Answer(*reply)
    return None


def approval(activity):
    """The ``Decision`` of a typed approval command, or the press of a card button, or None."""
    command = COMMAND.fullmatch((activity.text or "").strip())
    return Decision(CHOICE[command[1]], command[2]) if command else button(activity)


class Links(HTMLParser):
    """The ``(shown text, address)`` of every link in a message's HTML copy."""

    def __init__(self, content):
        super().__init__()
        self.found, self.href, self.shown = [], None, ""
        # A bare & would be read as an entity even without its semicolon: ``&timespan=`` as ``×pan=``.
        self.feed(re.sub(r"&(?!#?\w+;)", "&amp;", content))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href, self.shown = dict(attrs).get("href") or "", ""

    def handle_data(self, data):
        if self.href is not None:
            self.shown += data

    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            self.found.append((self.shown.strip(), self.href))
            self.href = None


def full_links(text, attachments):
    """``text`` with each URL Teams cut (``https://…/view=fa-de…``) written out from the message's HTML copy. Only an
    address that starts with exactly what the text shows and goes on from there is used, and only when the text and the
    copy show it equally often (a quote may show it too); anything else stays as the text has it, and so does a text
    that would grow past what the API takes."""
    if not (short := len(SHORT_URL.findall(text))):
        return text
    links, whole = {}, text
    for item in attachments or ():
        if item.content_type not in TEXT_ATTACHMENTS or not isinstance(item.content, str):
            continue
        try:
            found = Links(item.content).found
        except AssertionError:  # an older Python's parser on a stray "<![x"; the message still goes, as it is
            continue
        for shown, href in found:
            if cut := SHORT_URL.fullmatch(shown):
                # An address that is itself the cut text (a pasted short link) would only hide that it is cut.
                rest = unquote(href[len(cut[1]):])
                full = href.startswith(cut[1]) and rest and not rest.startswith(("…", "...")) and not re.search(r"\s", href)
                links.setdefault(shown, []).append(href if full else shown)
    for shown, hrefs in links.items():
        parts = whole.split(shown)
        if len(parts) == len(hrefs) + 1:
            whole = parts[0] + "".join(href + part for href, part in zip(hrefs, parts[1:]))
    if len(json.dumps(whole, ensure_ascii=False).encode()) > TURN_JSON_BYTES:
        whole = text
    # ``found``: the cut links the copy has; ``left``: those still cut in what the API gets.
    log("FA_RELAY_SHORT_LINKS", count=short, found=sum(map(len, links.values())), left=len(SHORT_URL.findall(whole)))
    return whole


def bold(text):
    """``text`` with a hair space where Markdown would otherwise print the ``**``. A mark with punctuation inside and a
    letter right outside counts as the other end of a bold span, so 「**9:10（台北時間）**整理」 showed its stars (dev
    2026-12-24); Chinese has no spaces to prevent that. Left alone: code, a line whose marks do not pair up, and a mark
    with ASCII on both sides, which may be a formula (``(a+b)**2``)."""
    def blocked(inside, outside):
        return (unicodedata.category(inside)[0] in "PS" and outside and not outside.isspace()
                and unicodedata.category(outside)[0] not in "PS" and not (inside + outside).isascii())

    spaces, plain = [], MARKDOWN_CODE.sub(lambda code: re.sub(".", "`", code[0]), text)  # as long as ``text``
    for line in re.finditer(".+", plain):
        marks = [mark.start() for mark in BOLD_MARK.finditer(plain, *line.span())]
        pairs = list(zip(marks[::2], marks[1::2]))
        if len(marks) % 2 or any(plain[start + 2].isspace() or plain[end - 1].isspace() for start, end in pairs):
            continue
        for start, end in pairs:
            if blocked(plain[start + 2], plain[start - 1:start]):
                spaces.append(start)
            if blocked(plain[end - 1], plain[end + 2:end + 3]):
                spaces.append(end + 2)
    for at in reversed(spaces):
        text = text[:at] + "\u200a" + text[at:]
    return text


async def answer(api, activity, user_oid, *, reference=False, on_card=ignore_card, **timing):
    """The reply text for one Teams message, the request IDs it confirms, the decided card's state, the API's final
    state, its images, its approval cards and the body those belong to. ``on_card``: as ``relay``, for an approval.

    ``reference``: turns and decisions from a one-to-one chat carry its address (``FA_TEAMS_RELAY_SEND_REFERENCE``)."""
    if not user_oid:
        return NOT_OWNER, (), None, None, None, None, None
    text, decision = activity.text or "", approval(activity)
    # Only a press skips the text check (it has no text); a typed command with a file is refused as before buttons.
    if button(activity) is None and (not text.strip() or any(
            item.content_type not in TEXT_ATTACHMENTS for item in activity.attachments or ())):
        return TEXT_ONLY, (), None, None, None, None, None
    if isinstance(decision, Pick) and activity.conversation.conversation_type != PERSONAL:
        # A suggestion or question card goes only to the owner's personal chat; a press elsewhere never reaches a turn.
        return TEXT_ONLY, (), None, None, None, None, None
    turn = {"activity_id": activity.id, "chat_id": activity.conversation.id, "user_oid": user_oid}
    ack = activity.conversation.conversation_type == PERSONAL
    address = conversation_reference(activity) if reference and ack else None
    if reference and ack and address is None:
        # The message still goes; the API just has no address to send a notice to.
        log("FA_RELAY_NO_REFERENCE")
    sent = {"activity_id": activity.id, "chat_id": activity.conversation.id, "user_oid": user_oid,
            **({"reference": address} if address else {})}
    if decision is not None:
        # An approval, typed or pressed, never reaches the model: it goes to the decisions route, which polls like a
        # turn. Both send the same body, so the API's owner, relay, notice, CAS and expiry checks are the same too. A
        # suggestion press goes to its own route, which only answers in words; a question's answer to its own.
        fields, path = decision.body()
        reply = await relay(api, {**sent, **fields}, path=path, ack=ack, on_card=on_card, **timing)
    elif text.strip() == NEW_CHAT:
        # Neither the model nor a turn: the API points this chat at a new FA conversation.
        reply = await relay(api, turn, path=RESETS_PATH, ack=ack, **timing)
    else:
        reply = await relay(api, {**sent, "text": full_links(text, activity.attachments)}, ack=ack,
                            zone=time_zone(activity), **timing)
    return *reply, turn


async def decide(api, board, activity, user_oid, pressed, press, **kwargs):
    """``answer`` for a press on card message ``pressed``. Presses of the same user, message, code and choice while one
    is in flight share its outcome instead of each calling the API; only the first acknowledges its replies and sends
    its images and the next approval cards. A later press of a suggestion or question card gets a short message, not the
    reply."""
    task, first = board.flight((user_oid, pressed, *press.same), lambda: answer(api, activity, user_oid, **kwargs))
    try:
        text, confirm, state, final, images, approvals, turn = await share(task)
    except Abandoned:
        return UNCONFIRMED, (), None, None, None, None, None
    if not first and isinstance(press, Pick):
        text = WORKING
    # Presses sharing one decision or one suggestion turn: the screenshots go once, with the press that started it.
    return text, confirm if first else (), state, final, images if first else None, approvals if first else None, turn


class Abandoned(Exception):
    """A shared decision was cancelled by the press that started it (its follow-up ran out of time)."""


async def share(task, timeout=None):
    """``task``'s outcome without cancelling it. Its own cancellation is ``Abandoned`` here, so it cannot pass for the
    cancellation of the press waiting on it and escape that press's handler."""
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        raise Abandoned() from None


class Shown(NamedTuple):
    """What an approval card shows of its step: the tool, the target and the arguments as ``shown_arguments`` wrote
    them."""

    tool: str
    target: str
    arguments: str

    @classmethod
    def read(cls, data):
        """The ``Shown`` in a press's data, or None: an older card has none, and a malformed one only costs the card
        its content."""
        try:
            shown = cls(**data)
            if not all(isinstance(value, str) for value in shown):
                return None
            argument_rows(shown.arguments)
            return shown
        except (TypeError, ValueError, AttributeError, RecursionError):
            return None


def argument_rows(text):
    """``(wrapper, [(path, value), …])``: every leaf of the arguments JSON ``text`` in its order, named by its whole path,
    since a parent key can change what a value means (``exclude.name``). Only the keys that wrap everything are taken off
    the paths, and named once in ``wrapper``. An empty list or object is a leaf. A string is shown bare, or as JSON when
    bare it would read as another value (``"5"``, ``""``) or hide spaces at its ends."""
    rows, wrapper, value = [], "", json.loads(text)

    def under(path, key):
        plain = re.fullmatch(r"\w[\w-]*", key)
        return (f"{path}.{key}" if path else key) if plain else f"{path}[{json.dumps(key, ensure_ascii=False)}]"

    def walk(value, path):
        if isinstance(value, dict) and value:
            for key, item in value.items():
                walk(item, under(path, key))
        elif isinstance(value, list) and value:
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]")
        elif path:
            rows.append((path, shown_value(value)))

    while isinstance(value, dict) and len(value) == 1:
        [(key, item)] = value.items()
        if not isinstance(item, dict) or not item:
            break
        wrapper, value = under(wrapper, key), item
    walk(value, "")
    return wrapper, rows


def shown_value(value):
    if isinstance(value, str) and value and value == value.strip():
        try:
            json.loads(value)
        except (ValueError, RecursionError):
            return value
    return json.dumps(value, ensure_ascii=False)


def keep_spaces(text):
    return text.replace("  ", " \u00a0")


def text_block(*runs, **extra):
    """A line of an Adaptive Card. TextRun renders no Markdown, so a tool name or an argument cannot add a link or
    formatting. Each run is its text, or ``(text, style)``. Long unbroken text can wrap (``UNBROKEN``), and runs of spaces
    are kept: the card would show them as one."""
    runs = [run if isinstance(run, tuple) else (run, {}) for run in runs]
    return {"type": "RichTextBlock", **extra, "inlines": [
        {"type": "TextRun", "text": UNBROKEN.sub("\\g<0>\u200b", keep_spaces(text)), **style} for text, style in runs]}


def shown_blocks(shown):
    """The step in full: tool, target, then one line per argument."""
    name, near = {"isSubtle": True}, {"spacing": "Small"}
    wrapper, rows = argument_rows(shown.arguments)
    rows = [(visible(key), visible(value)) for key, value in rows]
    return [text_block(("工具：", name), visible(shown.tool)), text_block(("目標：", name), visible(shown.target), **near),
            text_block((f"參數（{visible(wrapper)}）" if wrapper else "參數", {"weight": "Bolder"})),
            *([text_block((key + "：", name), value, **near) for key, value in rows]
              or [text_block(CARD_NO_ARGUMENTS, **near)])]


def card(lines, code=None, mode="submit", *, shown=None, after=(), url=None):
    """An Adaptive Card of plain ``lines`` with, given ``code``, the two buttons. ``shown``: the step itself follows the
    first line, its exact JSON folds out under a button, and the approval buttons carry it so that the pressed card can
    show it again. ``after``: lines below the step; ``url``: a button to the workbench."""
    execute = code is not None and mode == "execute"
    first, *rest = [text_block(line) for line in lines]
    if shown is not None:
        first["inlines"][0]["weight"] = "Bolder"
    # Universal Actions (Action.Execute) need card version 1.5; a client without them falls back to the Action.Submit
    # of the same data, which reaches the relay as a message press.
    content = {"type": "AdaptiveCard", "version": "1.5" if execute else "1.4", "body": [
        first, *(shown_blocks(shown) if shown is not None else ()), *rest, *map(text_block, after)]}
    actions = [] if code is None else [button_action(title, {
        "fa_choice": choice, "code": code, **({} if shown is None else {SHOWN_KEY: shown._asdict()})}, VERB, mode)
        for title, choice in BUTTONS]
    if shown is not None:
        # ShowCard, not ToggleVisibility: Teams' phone clients have ignored the latter.
        actions.append({"type": "Action.ShowCard", "title": CARD_RAW, "card": {
            "type": "AdaptiveCard", "body": [text_block(visible(shown.arguments))]}})
    if url:
        actions.append({"type": "Action.OpenUrl", "title": CARD_WORKBENCH, "url": url})
    if actions:
        content["actions"] = actions
    return Attachment(content_type=CARD_TYPE, content=content)


def button_action(title, data, verb, mode, **extra):
    """One button: an Action.Execute under ``verb`` that falls back to the Action.Submit of the same data, or that
    Action.Submit alone (``mode`` submit). ``extra`` goes on both."""
    submit = {"type": "Action.Submit", "title": title, "data": data, **extra}
    if mode != "execute":
        return submit
    # The fallback leaves the shown step out: the same press, and the card stays small.
    submit["data"] = {key: value for key, value in data.items() if key != SHOWN_KEY}
    return {"type": "Action.Execute", "verb": verb, "title": title, "data": dict(data), **extra, "fallback": submit}


def choice_card(lines, key, texts, verb, mode, box=None, echo=True):
    """A card of plain ``lines`` with one button per item of ``texts`` that sends its number back under ``key`` (and,
    with ``echo``, its own text), and, given ``box`` (input ID, placeholder, error, button title), a box with a button
    that sends what the owner typed. An item button leaves the box out, so an empty box never blocks it."""
    body = [{"type": "RichTextBlock", "inlines": [{"type": "TextRun", "text": line}]} for line in lines]
    actions = []
    for index, text in enumerate(texts, 1):
        title = visible(f"{index}. {text}")
        actions.append(button_action(title if len(title) <= TITLE_CHARS else title[:TITLE_CHARS - 1] + "…", {
            **key, "pick": str(index), **({"text": text} if echo else {})}, verb, mode,
            **({"associatedInputs": "none"} if box else {})))
    if box:
        typed, placeholder, error, send = box
        body.append({"type": "Input.Text", "id": typed, "placeholder": placeholder, "isMultiline": True,
                     "maxLength": OTHER_CHARS, "isRequired": True, "errorMessage": error})
        actions.append(button_action(send, {**key, "pick": "other"}, verb, mode))
    content = {"type": "AdaptiveCard", "version": "1.5" if mode == "execute" else "1.4", "body": body,
               "actions": actions}
    return Attachment(content_type=CARD_TYPE, content=content)


def question_card(question, mode):
    """A waiting alert turn's question card: the question, each choice whole with its button and, when the turn takes
    one, a box for the owner's own answer."""
    lines = [QUESTION_HEAD.format(minutes=question.minutes_left), visible(question.question),
             *(f"{index}. {visible(choice)}" for index, choice in enumerate(question.choices, 1))]
    box = (ANSWER_INPUT, ANSWER_OTHER, ANSWER_OTHER_EMPTY, ANSWER_SEND) if question.allow_freeform else None
    return choice_card(lines, {"fa_answer": question.notice}, question.choices, ANSWER_VERB, mode, box, echo=False)


def working_card(code, shown=None):
    return card([CARD_WORKING.format(code=code), CARD_TYPED.format(code=code)], shown=shown)


def again_card(code, mode, shown=None):
    return card([CARD_AGAIN.format(code=code), CARD_TYPED.format(code=code)], code, mode, shown=shown)


def done_card(state, code, shown=None):
    return card([f"{CARD_DONE[state]}（代碼 {code}）"], shown=shown)


def retry_after(error):
    """Seconds Teams asked to wait on a 429/503, between the default and the cap; None for any other failure. A zero,
    negative or non-numeric value waits the default, so no answer can make the retries spin."""
    if not isinstance(error, aiohttp.ClientResponseError) or error.status not in (429, 503):
        return None
    try:
        seconds = float((error.headers or {}).get("Retry-After"))
    except (TypeError, ValueError):
        seconds = RETRY_AFTER_DEFAULT
    if not math.isfinite(seconds):
        seconds = RETRY_AFTER_DEFAULT
    return min(max(seconds, RETRY_AFTER_DEFAULT), RETRY_AFTER_CAP)


async def put(write, message_id, attachment, *, patient, sleep):
    """Replace the pressed card's message; True once Teams took it. A failure only leaves the card as it was.
    ``patient``: a decided card, two tries and Teams' Retry-After within the budget and ``UPDATE_ATTEMPTS``; else the
    處理中 card, one short try. A throttled write the budget cannot wait for stops there."""
    seconds, tries = (UPDATE_SECONDS, 2) if patient else (WORKING_SECONDS, 1)
    attempt = failures = 0
    waited = 0.0
    while True:
        attempt += 1
        try:
            async with asyncio.timeout(seconds):
                await write(Activity(type="message", id=message_id, attachments=[attachment]))
            return True
        except Exception as error:
            wait = retry_after(error)
            log("FA_RELAY_CARD_UPDATE_FAILED", error=type(error).__name__,
                status=getattr(error, "status", "-") if isinstance(error, aiohttp.ClientResponseError) else "-",
                retry_after="-" if wait is None else wait, attempt=attempt)
            if wait is not None:
                if not patient or attempt >= UPDATE_ATTEMPTS or waited + wait > RETRY_AFTER_BUDGET:
                    return False
                waited += wait
                await sleep(wait)
                continue
            failures += 1
            if failures >= tries:
                return False


class Slot:
    def __init__(self, at):
        self.at, self.rank, self.version, self.lock = at, 0, 0, asyncio.Lock()
        self.state = self.press = None
        # What the pressed card showed of its step (``Shown``), for a rewrite that has no press at hand.
        self.record = None
        # Whether a decided card was written after the invoke answer settled (a confirm or result-notice write).
        self.confirmed = False
        # Until then an invoke answer of 處理中 may still reach Teams and cover a card write; a result notice waits.
        self.ready_at = 0.0


class Board:
    """The relay's memory of pressed card messages, bounded (LRU, TTL), keyed by (conversation ID, message ID): the
    decided state each shows and whose press it answered, one card write at a time per message, and the decisions and
    follow-ups in flight.

    Ranks: 處理中 and buttons-again 0, a decided card (written or only recorded) 1; a write never goes below what the
    message already holds, checked again once it holds the message's lock. A decided allowed/denied/expired sticks for
    the press it answered, the same (user, code); 已處理過 only shows on a card with no decided state, and another
    user's or code's press never reads it."""

    def __init__(self, clock=time.monotonic, sleep=asyncio.sleep):
        self.clock, self.sleep = clock, sleep
        self.slots, self.flights, self.tasks = {}, {}, set()

    def slot(self, message):
        now = self.clock()
        for key in [key for key, slot in self.slots.items()
                    if now - slot.at > BOARD_SECONDS and not slot.lock.locked()]:
            del self.slots[key]
        slot = self.slots.pop(message, None) or Slot(now)
        self.slots[message] = slot
        for key in [key for key, held in self.slots.items() if key != message and not held.lock.locked()]:
            if len(self.slots) <= BOARD_SIZE:
                break
            del self.slots[key]
        return slot

    def settle(self, message, press, state, record=None):
        """The decided state to show for ``state`` the API gave ``press`` (user, code): a sticky one already recorded
        for the same press wins; one recorded for another press is neither shown nor replaced."""
        slot = self.slot(message)
        if slot.state not in SETTLED:
            slot.state, slot.press, slot.record = state, press, record
        if slot.state in SETTLED:
            slot.rank = 1
        return slot.state if slot.press == press else state

    def shown(self, message, press):
        slot = self.slots.get(message)
        fresh = slot and slot.press == press and self.clock() - slot.at <= BOARD_SECONDS
        return slot.state if fresh else None

    async def show(self, write, message, attachment, *, rank, state, phase):
        """Write ``attachment`` (the card of ``state``) on ``message`` (conversation ID, message ID) unless the message
        already holds something higher; a newer write waiting on the same message replaces this one before it goes out.
        ``phase``: early, confirm or result_notice, for ``FA_RELAY_CARD_WRITE``; a confirm write of a decided state
        marks the card confirmed."""
        slot = self.slot(message)
        if rank < slot.rank:
            return False
        slot.rank, slot.version = rank, slot.version + 1
        mine = slot.version
        async with slot.lock:
            if slot.version != mine:
                return True
            if rank < slot.rank:  # a decided state was recorded or written while this one waited
                return False
            ok = await put(write, message[1], attachment, patient=rank > 0, sleep=self.sleep)
            if ok and phase == "confirm" and state in STICKY:
                slot.confirmed = True
        log("FA_RELAY_CARD_WRITE", state=state, phase=phase, ok=ok)
        return ok

    async def refresh(self, write, conversation):
        """Write the decided card once more on the newest cards of ``conversation`` that hold a decided state no
        confirm write reached (a follow-up that ran out of time, a confirm write that failed). One short try each,
        never 處理中 or buttons; only the state the API decided for the press recorded with it, and never while an
        invoke answer of 處理中 may still land on that card. Only approval cards: the card it writes names a code."""
        now = self.clock()
        due = [(key, slot) for key, slot in reversed(self.slots.items())
               if key[0] == conversation and key[1] and slot.state in STICKY and not slot.confirmed
               and now - slot.at <= BOARD_SECONDS and now >= slot.ready_at][:RESULT_NOTICE_SLOTS]
        for (_, message_id), slot in due:
            try:
                async with slot.lock:
                    if slot.confirmed or not CODE.fullmatch(slot.press[1]):
                        continue
                    slot.rank = 1
                    ok = await put(write, message_id, done_card(slot.state, slot.press[1], slot.record),
                                   patient=False, sleep=self.sleep)
                    slot.confirmed = ok
                log("FA_RELAY_CARD_WRITE", state=slot.state, phase="result_notice", ok=ok)
            except Exception as error:  # the notice is already answered; nothing may escape its task
                log("FA_RELAY_CARD_WRITE", state=slot.state, phase="result_notice", ok=False,
                    error=type(error).__name__)

    def hold(self, message):
        """An invoke answer card for ``message`` was just sent: a result notice must not write the card before it lands."""
        slot = self.slot(message)
        slot.ready_at = max(slot.ready_at, self.clock() + INVOKE_SETTLE_SECONDS)

    def flight(self, key, start):
        """One decision call per key (the platform user, card message, code and choice): a press while it runs shares it."""
        task = self.flights.get(key)
        if task is None:
            task = self.flights[key] = asyncio.ensure_future(start())
            task.add_done_callback(lambda _: self.flights.pop(key, None))
            return task, True
        return task, False

    def track(self, coroutine):
        task = asyncio.ensure_future(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task


async def on_message(api, context, *, board, reference=False, mode="submit", **timing):
    activity, received, stream = context.activity, now_ms(), None
    user_oid = get_request_context().user_id
    # Only a press updates a card, and only the message it came from in a one-to-one chat (where the relay sends its
    # cards); a typed command changes no card.
    press = button(activity) if user_oid else None
    pressed = activity.reply_to_id if press and activity.conversation.conversation_type == PERSONAL else None
    message, mine = (activity.conversation.id, pressed), (user_oid, press.key if press else None)
    shown = None

    async def show(state, phase="early"):
        nonlocal shown
        state = board.settle(message, mine, state, press.record)
        decided = press.done(state)
        if decided is not None and await board.show(context.update_activity, message, decided, rank=1, state=state,
                                                    phase=phase):
            shown = state
    # E1 saw streaming work only in a Teams one-to-one chat; the SDK says no for direct calls (expectReplies).
    streams = activity.conversation.conversation_type == PERSONAL and context.streaming_response.is_streaming_channel
    try:
        # The stream is sent by hand, not through the SDK's StreamingResponse, which swallows a closed stream: a final
        # that did not reach the chat must raise so nothing is acknowledged.
        opened = await context.send_activity(Activity(type="typing", text=WORKING, entities=[
            StreamInfo(stream_type="informative", stream_sequence=1)]) if streams else Activity(type="typing"))
        stream = opened.id if streams and opened else None
        first_feedback = now_ms()
    except Exception as error:  # the reply still comes; only the indicator is missing
        first_feedback = "-"
        log("FA_RELAY_TYPING_FAILED", error=type(error).__name__)
    if pressed:
        # No buttons while the API decides, so the same card is not pressed again meanwhile; the typed line stays in
        # case nothing updates the card again. A card that already shows a decision keeps it.
        if press.working() is not None:
            await board.show(context.update_activity, message, press.working(), rank=0, state="working",
                             phase="early")
        text, confirm, state, final, images, approvals, turn = await decide(
            api, board, activity, user_oid, pressed, press, reference=reference, on_card=show, **timing)
    else:
        text, confirm, state, final, images, approvals, turn = await answer(api, activity, user_oid,
                                                                            reference=reference, **timing)
    api_final = now_ms()
    reply = Activity(type="message", text=text)
    if stream:
        reply.entities = [StreamInfo(stream_type="final", stream_id=stream)]
    try:
        try:
            await context.send_activity(reply)
        except Exception as error:
            if not stream:
                raise
            # Teams refuses a final on a stream it closed (time, the owner's Stop); the reply still goes out on its own.
            log("FA_RELAY_STREAM_CLOSED", error=type(error).__name__)
            await context.send_activity(Activity(type="message", text=text))
        sent = now_ms()
    except Exception as error:  # not sent: nothing is acknowledged, so carried replies stay recorded
        sent, approvals, images = "-", None, None
        log("FA_RELAY_SEND_FAILED", error=type(error).__name__)
    else:
        if confirm:
            await acknowledge(api, turn, confirm)
    if pressed:
        if state:
            if state != shown:
                await show(state, "confirm")
        elif final == "refused":
            # Not the owner's press as the API sees it: the card keeps 處理中 and the typed line, no buttons.
            log("FA_RELAY_CARD_REFUSED")
        elif press.again(mode) is not None:  # nothing was decided on the card: it gets its buttons back
            await board.show(context.update_activity, message, press.again(mode), rank=0, state="again",
                             phase="confirm")
    if images:  # after the pressed card shows its decision; a done reply has images, a waiting one has approvals
        await send_images(api, context.send_activity, activity.conversation.conversation_type == PERSONAL, turn, images)
    if approvals:  # after the pressed card shows its decision, so the next card lands below it
        await send_approvals(context.send_activity, approvals, mode)
    log("FA_RELAY_TIMING", activity=hashlib.sha256((activity.id or "").encode()).hexdigest()[:12],
        received_ms=received, first_feedback_ms=first_feedback, api_final_ms=api_final, sent_ms=sent,
        attachments=",".join(item.content_type or "?" for item in activity.attachments or ()) or "-")


def fit_image(data):
    """``data`` (what the API says is a PNG) as ``(media type, base64)`` within one image message's budget, or None
    when it is too large to decode or no size and quality fits. A PNG already within the budget and the side bound goes
    unchanged; anything else becomes a JPEG flattened on white. Undecodable data raises."""
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > IMAGE_MAX_PIXELS:
            return None
        payload = base64.b64encode(data).decode()
        if image.format == "PNG" and len(payload) <= IMAGE_BASE64_BYTES and max(image.size) <= IMAGE_MAX_SIDE:
            return "image/png", payload
        rgba = image.convert("RGBA")
    rgba.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE), Image.Resampling.LANCZOS)
    flat = Image.new("RGB", rgba.size, "white")
    flat.paste(rgba, mask=rgba.getchannel("A"))
    for side in IMAGE_SIDES:
        scaled = flat.copy()
        scaled.thumbnail((side, side), Image.Resampling.LANCZOS)
        for quality in IMAGE_QUALITIES:
            out = io.BytesIO()
            scaled.save(out, "JPEG", quality=quality)
            payload = base64.b64encode(out.getvalue()).decode()
            if len(payload) <= IMAGE_BASE64_BYTES:
                return "image/jpeg", payload
    return None


async def send_image(api, send, turn, ref, index):
    """Fetch image ``ref`` of the reply to ``turn`` and send it as its own message: the media type sent, or None when
    the API did not give it or it cannot fit. A broken fetch or Teams refusing the message raises."""
    async with asyncio.timeout(IMAGE_FETCH_SECONDS):
        # A decision's image names the turn it belongs to; a turn's own image is found from the
        # message that started it.
        body = {**turn, "version_id": ref.version_id, **({} if ref.request_id is None else {"request_id": ref.request_id})}
        response = await api.post(body, timeout=IMAGE_FETCH_SECONDS, path=IMAGES_PATH, ack=False)
    if response.status_code != 200:
        return None
    data = base64.b64decode(response.json()["png_base64"], validate=True)
    # Decoding and re-encoding take a while; off the event loop, the relay's other chats keep going meanwhile.
    fitted = await asyncio.to_thread(fit_image, data) if len(data) == ref.byte_length else None
    if fitted is None:
        return None
    media_type, payload = fitted
    await send(Activity(type="message", attachments=[Attachment(
        content_type=media_type, content_url=f"data:{media_type};base64,{payload}",
        name=f"image-{index}.{'png' if media_type == 'image/png' else 'jpg'}")]))
    return media_type


async def send_images(api, send, personal, turn, images):
    """After the reply's text: each image as its own message (a one-to-one chat only), then one line pointing to the
    workbench when any of them did not arrive. Nothing here raises; the text has already gone out."""
    count, sent, resized = len(images.images), 0, 0
    if personal:
        try:
            async with asyncio.timeout(IMAGES_SECONDS):
                for index, ref in enumerate(images.images[:MAX_IMAGES], 1):
                    try:
                        media_type = await send_image(api, send, turn, ref, index)
                    except Exception:  # this image only; the fallback line covers it
                        media_type = None
                    sent += media_type is not None
                    resized += media_type == "image/jpeg"
        except TimeoutError:
            pass
    if sent < count:
        text = (IMAGES_FALLBACK_URL.format(count=count, url=images.workbench_url) if images.workbench_url
                else IMAGES_FALLBACK.format(count=count))
        try:
            await send(Activity(type="message", text=text))
        except Exception as error:
            log("FA_RELAY_IMAGES_FALLBACK_FAILED", error=type(error).__name__)
    log("FA_RELAY_IMAGES", count=count, sent=sent, resized=resized, failed=count - sent)


async def send_approvals(send, approvals, mode):
    """After the reply's text: one message with the two buttons per approval card, as a card notice has (its own
    message, so a press replaces only that card). Nothing here raises. The reply's text only points at the cards, so
    the cards that did not go out are followed by one message with their typed commands."""
    unsent = list(approvals)
    try:
        async with asyncio.timeout(BUTTON_SECONDS):
            for item in approvals:
                try:
                    await send(Activity(type="message", attachments=[card(
                        [CARD_APPROVAL.format(summary=visible(item.summary), code=item.code)], item.code, mode)]))
                    unsent.remove(item)
                except Exception as error:  # this card only; the next ones still go
                    log("FA_RELAY_APPROVAL_CARD_FAILED", error=type(error).__name__)
    except TimeoutError:
        pass
    log("FA_RELAY_APPROVAL_CARDS", count=len(approvals), sent=len(approvals) - len(unsent))
    if not unsent:
        return
    try:
        async with asyncio.timeout(BUTTON_SECONDS):
            await send(Activity(type="message", text="\n".join(
                CARD_UNSENT.format(summary=visible(item.summary), code=item.code) for item in unsent)))
    except Exception as error:
        log("FA_RELAY_APPROVAL_TYPED_FAILED", error=type(error).__name__)


def invoke_reply(attachment=None, text=None):
    """The answer to an adaptiveCard/action invoke: a card Teams puts in place of the pressed one, or a short message
    that edits no card. Always 200: any other status shows the owner a generic error instead."""
    body = ({"statusCode": 200, "type": CARD_TYPE, "value": attachment.content} if attachment is not None
            else {"statusCode": 200, "type": MESSAGE_TYPE, "value": text})
    return Activity(type="invokeResponse", value=InvokeResponse(status=200, body=body))


async def on_invoke(api, board, host, context, *, reference=False, mode="execute", sleep=asyncio.sleep, **timing):
    """A press of an Action.Execute button: the same body to the same decisions route as a typed command (``answer``).
    Teams gets an answer without waiting on the API: the decided card when this user's press with this code already
    has one on this card message, else 處理中; one tracked task per first press then sends the reply, acknowledges it
    and puts the decided card in place, no sooner than ``INVOKE_SETTLE_SECONDS`` after this handler returns. Whatever
    fails, Teams still gets a 200 with a card (or a short message) and never an error."""
    entered, answered, press, pressed = time.monotonic(), asyncio.Event(), None, None
    outcome, first = "failed", False
    try:
        try:
            activity = context.activity
            user_oid = get_request_context().user_id
            press = button(activity) if user_oid else None
            pressed = activity.reply_to_id if press and activity.conversation.conversation_type == PERSONAL else None
            reply, outcome, first = await invoke_answer(api, board, host, activity, user_oid, press, answered,
                                                        reference=reference, mode=mode, sleep=sleep, **timing)
        except Exception as error:
            log("FA_RELAY_INVOKE_FAILED", error=type(error).__name__)
            reply = invoke_reply(press.failed(UNCONFIRMED) if pressed else None, UNCONFIRMED)
        try:
            await context.send_activity(reply)
        except Exception as error:  # an exception past the handler would make the SDK answer 500 and post into the chat
            log("FA_RELAY_INVOKE_FAILED", error=type(error).__name__)
        log("FA_RELAY_INVOKE_TIMING", ms=round((time.monotonic() - entered) * 1000), outcome=outcome, first=first)
    finally:
        # Even cancelled: the follow-up waits for this before it touches the card. Returning here does not mean Teams
        # has the answer yet, so the card waits a while longer; the answer itself never waits for it.
        board.track(settle_invoke(answered, sleep))


async def settle_invoke(answered, sleep):
    try:
        await sleep(INVOKE_SETTLE_SECONDS)
    finally:
        answered.set()


async def invoke_answer(api, board, host, activity, user_oid, press, answered, *, reference, mode, **timing):
    """The invoke reply, its outcome for ``FA_RELAY_INVOKE_TIMING`` and whether this press started the decision."""
    if press is None:
        return invoke_reply(text=TEXT_ONLY if user_oid else NOT_OWNER), "text", False
    pressed = activity.reply_to_id if activity.conversation.conversation_type == PERSONAL else None
    message, mine = (activity.conversation.id, pressed), (user_oid, press.key)
    # Only what the API decided for this same user, code (or suggestion card) and card message: any other press asks
    # the API.
    state = board.shown(message, mine) if pressed else None
    if state in CARD_DONE and press.done(state) is not None:
        board.slot(message).rank = 1
        return invoke_reply(press.done(state)), "cached", False
    address, app_id = activity.get_conversation_reference().get_continuation_activity(), host.connection_config.get(CLIENT_ID_KEY, "").strip()
    # The decided state written on the card since, whether the invoke answer left it on 處理中, and whether a decided
    # state that came before the answer settled has its write waiting.
    shown = {"state": None, "working": False, "held": False}

    def proactive(act):
        # The invoke turn's own connector client closes when it returns; a later write needs a turn of its own.
        return continue_once(host.adapter, app_id, address, act)

    def write(update):
        return proactive(lambda later: later.update_activity(update))

    async def show(state):
        # Until the invoke is answered the card's state only goes on the board, where a later press reads it, and one
        # tracked task writes it once the answer settles; the decision poll never waits on Teams.
        state = board.settle(message, mine, state, press.record)
        if not answered.is_set():
            if not shown["held"]:
                shown["held"] = True
                board.track(show_when_answered())
        elif state != shown["state"] and press.done(state) is not None and await board.show(
                write, message, press.done(state), rank=1, state=state, phase="early"):
            shown["state"] = state

    async def show_when_answered():
        await answered.wait()
        state = board.shown(message, mine)
        # A finished decision is the follow-up's to write (its confirm write), not this task's.
        if state in STICKY and not task.done():
            await show(state)

    async def decide_now():
        # The decided state goes on the board the moment the API gives it, before the flight ends and its key is freed:
        # the follow-up still has to send the reply and acknowledge it, and a press in that window must find it.
        reply = await answer(api, activity, user_oid, reference=reference, on_card=show if pressed else ignore_card,
                             **timing)
        if pressed and reply[2] and reply[3] != "refused":
            board.settle(message, mine, reply[2], press.record)
        return reply

    task, first = board.flight((user_oid, pressed or activity.conversation.id, *press.same), decide_now)
    if first:
        board.track(follow_up(api, board, task, answered, shown, proactive, write, message, mine, press, mode,
                              activity.conversation.conversation_type == PERSONAL))
    if not task.done():  # the follow-up has it; Teams must not wait on the API
        if not first:
            # The first press owns the card and its follow-up. A card of this answer could land after that follow-up
            # wrote the decided card and leave it on 處理中, so a repeat press only gets a short message.
            return invoke_reply(text=WORKING), "working", False
        working = press.working() if pressed else None
        shown["working"] = working is not None
        if pressed:
            board.hold(message)
        return invoke_reply(working, WORKING), "working", True
    failed = None
    try:
        done = await share(task)
    except Exception as error:  # the decision failed outright; a card it already decided still shows that below
        log("FA_RELAY_INVOKE_FAILED", error=type(error).__name__)
        done, failed = None, error
    if pressed is None:
        return invoke_reply(text=UNCONFIRMED if failed else done[0]), "failed" if failed else "text", first
    if done and done[3] == "refused":
        # Before the board: a refused press never shows what another press decided on this message.
        return invoke_reply(press.failed(done[0]), done[0]), "refused", first
    state = board.settle(message, mine, done[2], press.record) if done and done[2] else board.shown(message, mine)
    if state in CARD_DONE and press.done(state) is not None:
        # The flight decided: the decision, never 處理中 (and 已處理過 never over a decision).
        board.slot(message).rank, shown["state"] = 1, state
        return invoke_reply(press.done(state)), "decided", first
    board.hold(message)  # either card below would cover a decided card a result notice wrote before it landed
    if isinstance(failed, Abandoned):
        # The shared decision was given up while it ran: it may still land, so no buttons to press it again.
        return invoke_reply(press.failed(UNCONFIRMED), UNCONFIRMED), "failed", first
    return invoke_reply(press.again(mode), done[0] if done else UNCONFIRMED), "failed", first


async def follow_up(api, board, task, answered, shown, proactive, write, message, mine, press, mode, personal):
    """Finish a pressed Action.Execute card after its invoke was answered: bounded, and every failure stays here."""

    def send(act):
        return proactive(lambda later: later.send_activity(act))

    try:
        async with asyncio.timeout(FOLLOW_UP_SECONDS):
            try:
                text, confirm, state, final, images, approvals, turn = await task
            except Exception as error:  # nothing to send; a card already decided keeps it, one on 處理中 gets buttons
                log("FA_RELAY_FOLLOW_UP_FAILED", error=type(error).__name__)
                text = final = approvals = images = None
                state = board.shown(message, mine)
            if text is not None:
                try:
                    await send(Activity(type="message", text=text))
                except Exception as error:  # not sent: nothing is acknowledged, so carried replies stay recorded
                    log("FA_RELAY_SEND_FAILED", error=type(error).__name__)
                    approvals = images = None
                else:
                    if confirm:
                        await acknowledge(api, turn, confirm)
            if message[1] is not None:
                # The reply text never covers anything; only the card writes wait for the invoke answer to settle.
                await answered.wait()
                if state and press.done(state) is not None:
                    # Written again even when an early write already put it: Teams may have applied the invoke's 處理中
                    # answer after that write, and the relay cannot see which one the card shows.
                    state = board.settle(message, mine, state, press.record)
                    if await board.show(write, message, press.done(state), rank=1, state=state, phase="confirm"):
                        shown["state"] = state
                elif final == "refused":
                    log("FA_RELAY_CARD_REFUSED")
                elif shown["working"] and board.shown(message, mine) not in STICKY:
                    # Only a card the invoke answer left on 處理中: one it already gave buttons back keeps them.
                    await board.show(write, message, press.again(mode), rank=0, state="again", phase="confirm")
            if approvals:
                # Last: the pressed card's decided write goes first and is not starved by the follow-up's time budget.
                await send_approvals(send, approvals, mode)
    except Exception as error:  # the timeout too: the card keeps its typed line
        log("FA_RELAY_FOLLOW_UP_FAILED", error=type(error).__name__)
        return
    if images:
        # Outside the follow-up's bound: the decision wait may have used most of it, and the images have their own
        # (``IMAGES_SECONDS``), so a turn that ends late still gets its images or the workbench line, never half of
        # them. (If the follow-up's own bound ran out before this point, the text stands alone, as before.)
        await send_images(api, send, personal, turn, images)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ImageRef(Strict):
    """One image of a done turn reply, fetched by its version from ``IMAGES_PATH``."""

    version_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    media_type: Literal["image/png"]
    byte_length: Annotated[int, Field(ge=1)]
    request_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")] | None = None


class Images(Strict):
    """A done turn reply's images, in order, and the workbench that shows them."""

    images: Annotated[list[ImageRef], Field(min_length=1)]
    workbench_url: Annotated[str, Field(pattern=r"^https://\S+$", max_length=2048)] | None = None


class ReferenceBot(Strict):
    id: Annotated[str, Field(min_length=1, max_length=REFERENCE_BOUNDS["bot_id"])]


class ReferenceConversation(Strict):
    id: Annotated[str, Field(min_length=1, max_length=REFERENCE_BOUNDS["conversation_id"])]
    tenantId: Annotated[str, Field(min_length=1, max_length=REFERENCE_BOUNDS["tenant_id"])]
    conversationType: Literal["personal"]


class Approval(Strict):
    """One interactive card a waiting reply lists (ADR-0020 補充); the summary is the one its typed line shows."""

    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    summary: Annotated[str, Field(max_length=512)]


APPROVALS = TypeAdapter(Annotated[list[Approval], Field(min_length=1)])


class Reference(Strict):
    """The chat address ``conversation_reference`` sent the API, as the API stored it."""

    serviceUrl: Annotated[str, Field(pattern=r"^https://", max_length=REFERENCE_BOUNDS["service_url"])]
    bot: ReferenceBot
    conversation: ReferenceConversation

    def continuation(self):
        return ConversationReference(
            channel_id="msteams", service_url=self.serviceUrl, agent=ChannelAccount(id=self.bot.id),
            conversation=ConversationAccount(id=self.conversation.id, tenant_id=self.conversation.tenantId,
                                             conversation_type=PERSONAL)).get_continuation_activity()


class Card(Strict):
    """One background or detached card the API decided to show in full; the bounds are the API's own
    (native_hitl_wire)."""

    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    tool: Annotated[str, Field(min_length=1, max_length=256)]
    target: Annotated[str, Field(min_length=1, max_length=2048)]
    arguments: dict[str, JsonValue]
    minutes_left: Annotated[int, Field(ge=0, le=100_000)]


def visible(value):
    """``value`` with control, format and line/paragraph separator characters (newlines, bidi overrides, U+2028/9)
    written as ``\\uXXXX``: a model-chosen target or argument can then neither fake a line of the notice nor reorder
    what the owner reads."""
    return "".join(f"\\u{ord(char):04x}" if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} else char
                   for char in value)


def shown_arguments(card):
    """The arguments as canonical JSON (sorted keys, no spaces): the exact material the card's digest binds."""
    return json.dumps(card.arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def as_html(text):
    """``text`` for ``textFormat: xml``: shown character for character, each line on its own and runs of spaces kept."""
    return keep_spaces(html.escape(text, quote=False)).replace("\n", "<br/>")


class CardNotice(Strict):
    """Background or detached cards waiting for the owner. ``more`` counts the cards this message leaves to the
    workbench."""

    kind: Literal["card_notice"]
    reference: Reference
    cards: Annotated[list[Card], Field(max_length=5)]
    more: Annotated[int, Field(ge=0, le=10_000)]
    workbench_url: Annotated[str, Field(pattern=r"^https://\S+$", max_length=2048)] | None = None

    @model_validator(mode="after")
    def _names_a_card(self):
        if not self.cards and not self.more:
            raise ValueError("a notice names at least one card")
        return self

    def text(self):
        blocks = [NOTICE_HEAD.format(count=len(self.cards) + self.more)]
        blocks += [NOTICE_CARD.format(index=index, tool=visible(card.tool), target=visible(card.target),
                                      minutes=card.minutes_left, code=card.code,
                                      arguments=visible(shown_arguments(card)))
                   for index, card in enumerate(self.cards, 1)]
        if self.more:
            blocks.append(NOTICE_MORE.format(more=self.more))
        blocks.append(NOTICE_WORKBENCH.format(url=self.workbench_url) if self.workbench_url
                      else NOTICE_WORKBENCH_NO_URL)
        return "\n\n".join(blocks)

    def activity(self, mode="execute"):
        # Never Markdown: the arguments are shown exactly as the tool gets them. Teams drops every line break of a plain
        # message (dev 2026-12-24), so the text goes as escaped HTML. The API sized the plain text: when the markup does
        # not fit the bound that text goes instead, hard to read but whole.
        text = self.text()
        marked = Activity(type="message", text=as_html(text), text_format="xml")
        return marked if size(marked) <= TEXT_UTF16_BYTES else Activity(type="message", text=text, text_format="plain")

    def whole(self, mode="execute"):
        """``(card, message)`` for each card, the message None when it does not fit: the step in full with its buttons.
        One message each, because updating a pressed card replaces its whole message. The last one also says how many
        cards are left to the workbench."""
        count, messages = len(self.cards), []
        for index, item in enumerate(self.cards, 1):
            head = (CARD_HEAD if count == 1 else CARD_HEAD_MANY).format(count=count, index=index, minutes=item.minutes_left)
            after = [CARD_TYPED.format(code=item.code)]
            if self.more and index == count:
                after.append(NOTICE_MORE.format(more=self.more))
            if not self.workbench_url:
                after.append(NOTICE_WORKBENCH_NO_URL)
            # ``summary``: what a card message's notification says.
            message = Activity(type="message", summary=head, attachments=[card(
                [head], item.code, mode, shown=Shown(item.tool, item.target, shown_arguments(item)), after=after,
                url=self.workbench_url)])
            messages.append((item, message if size(message) <= TEXT_UTF16_BYTES else None))
        return messages

    def buttons(self, mode="execute"):
        """One message per card with its buttons, sent after the text. Its own message, because updating a pressed
        card replaces its whole message: the text and the other cards stay as they are."""
        return [Activity(type="message", attachments=[card(
            [f"{index}. 工具：{visible(item.tool)}（約剩 {item.minutes_left} 分鐘）", CARD_TYPED.format(code=item.code)],
            item.code, mode)]) for index, item in enumerate(self.cards, 1)]


class Result(Strict):
    """A background turn's result, worded by the API like a reply (ADR-0020 §3); sent like one."""

    kind: Literal["result"]
    reference: Reference
    text: Annotated[str, Field(min_length=1)]

    def activity(self, mode="execute"):
        marked = Activity(type="message", text=bold(self.text))
        return marked if size(marked) <= TEXT_UTF16_BYTES else Activity(type="message", text=self.text)

    def buttons(self, mode="execute"):
        return []


def size(activity):
    """An activity's UTF-16 bytes as Teams counts them: its text, or its card's JSON."""
    return len((activity.text if activity.text is not None
                else json.dumps(activity.attachments[0].content, ensure_ascii=False)).encode("utf-16-le"))


class Question(Strict):
    """A waiting alert turn's ``ask_user`` question: one card. ``notice`` is the question's key, which a press sends
    back to the API as it is."""

    kind: Literal["question"]
    reference: Reference
    notice: Annotated[str, Field(pattern=QUESTION_KEY.pattern)]
    question: Annotated[str, Field(min_length=1, max_length=QUESTION_CHARS)]
    choices: Annotated[list[Annotated[str, Field(min_length=1, max_length=CHOICE_CHARS)]],
                       Field(max_length=MAX_CHOICES)]
    allow_freeform: bool
    minutes_left: Annotated[int, Field(ge=1, le=60)]

    @model_validator(mode="after")
    def _can_be_answered(self):
        if not self.choices and not self.allow_freeform:
            raise ValueError("a question has a choice or a box")
        return self

    def activity(self, mode="execute"):
        return Activity(type="message", attachments=[question_card(self, mode)])

    def buttons(self, mode="execute"):
        return []


NOTICE = TypeAdapter(Annotated[CardNotice | Result | Question, Field(discriminator="kind")])


SEND_TIMEOUT_SECONDS = 60
BUTTON_SECONDS = 15


def notify_caller(environ):
    return environ.get(NOTIFY_CALLER_ENV, "").strip() or None


def teams_codes(body):
    """The error codes in a Bot Connector error body; Teams puts the reason for a 403 there (send-proactive-messages)."""
    try:
        data = json.loads(body or "")
    except ValueError:
        return set()
    if not isinstance(data, dict):
        return set()
    levels = [data, *([data["error"]] if isinstance(data.get("error"), dict) else [])]
    return {value for level in levels for name in ("code", "subCode") if isinstance(value := level.get(name), str)}


async def continue_once(adapter, app_id, continuation, act):
    """``act(context)`` in a proactive turn of its own, raising what it raised (a ``ClientResponseError`` keeps its
    status and headers)."""
    failures = []
    delivered = []

    async def run(context):
        # Caught here: past the callback the SDK's on_turn_error would post "Exception caught : …" (with the request
        # URL) into the chat and return normally, so a failed send or card update would look done.
        try:
            await act(context)
            delivered.append(True)
        except Exception as error:
            failures.append(error)

    try:
        await adapter.continue_conversation(app_id, continuation, run)
    except Exception:
        # Teams already accepted it (e.g. the SDK failed closing its clients afterwards): answering failed would
        # make the API send it again. Teams' own refusal (say, blocked) outranks a later cleanup error.
        if not delivered and not failures:
            raise
    if failures:
        raise failures[0]


async def send_once(adapter, app_id, reference, activity):
    await continue_once(adapter, app_id, reference.continuation(), lambda context: context.send_activity(activity))


async def deliver(adapter, app_id, reference, activity, *, sleep):
    """Send ``activity`` into the chat at ``reference``; returns ``(state, attempts, status)``, state ``sent``,
    ``blocked`` or ``failed``."""
    for attempt in range(1, RETRIES + 2):
        try:
            await send_once(adapter, app_id, reference, activity)
            return "sent", attempt, "-"
        except aiohttp.ClientResponseError as error:
            if error.status == 403 and teams_codes(error.message) & BLOCKED_CODES:
                return "blocked", attempt, error.status
            if error.status not in RETRY_STATUSES or attempt > RETRIES:
                return "failed", attempt, error.status
        except Exception as error:  # token, network, SDK: unknown to the relay, so the API's lease decides
            log("FA_RELAY_NOTIFY_ERROR", error=type(error).__name__)
            return "failed", attempt, "-"
        await sleep(BACKOFF_SECONDS * 2 ** (attempt - 1) * (1 + random.random()))


async def on_invocation(host, request, caller, *, mode="execute", sleep):
    user = get_request_context().user_id
    if user != caller:
        # Hashed: the caller may be a person. N8 compares it with the hash of the expected oid.
        log("FA_RELAY_NOTIFY_REFUSED", caller=hashlib.sha256((user or "").encode()).hexdigest()[:12])
        return JSONResponse({"error": "caller"}, status_code=403)
    try:
        notice = NOTICE.validate_json(await request.body())
    except ValidationError:  # its text quotes the body, so it is never logged
        log("FA_RELAY_NOTIFY_INVALID", reason="body")
        return JSONResponse({"error": "body"}, status_code=422)
    activity = notice.activity(mode)
    if size(activity) > TEXT_UTF16_BYTES:
        log("FA_RELAY_NOTIFY_INVALID", reason="too_long")
        return JSONResponse({"error": "too_long"}, status_code=422)
    app_id = host.connection_config.get(CLIENT_ID_KEY, "").strip()
    state, attempts, status = "failed", "-", "timeout"
    # One bound for everything sent: below the API's 65 s read and 120 s lease, so a hung Bot Connector call
    # (aiohttp's default is 300 s) never overlaps the API's next attempt for the same claim.
    deadline = asyncio.get_running_loop().time() + SEND_TIMEOUT_SECONDS
    whole = 0
    if notice.kind == "card_notice" and notice.cards:
        left = list(notice.cards)
        try:
            # The text that covers a card Teams did not take needs the rest of the bound.
            async with asyncio.timeout_at(deadline - SEND_TIMEOUT_SECONDS / 3):
                for item, message in notice.whole(mode):
                    if message is None:
                        continue
                    state, attempts, status = await deliver(host.adapter, app_id, notice.reference, message, sleep=sleep)
                    if state == "blocked":
                        break
                    if state == "sent":
                        left.remove(item)
        except TimeoutError:
            state, attempts, status = "failed", "-", "timeout"
        whole = len(notice.cards) - len(left)
        if state == "blocked" or not left:
            log("FA_RELAY_NOTIFY", kind=notice.kind, state=state, attempts=attempts, status=status, buttons="0/0",
                whole=whole)
            return JSONResponse({"state": state})
        # The cards the owner has not got go as the text and its small button cards; "sent" waits for that text.
        notice = notice.model_copy(update={"cards": left})
        activity = notice.activity(mode)
        state, attempts, status = "failed", "-", "timeout"
    every = notice.buttons(mode)
    buttons = [item for item in every if size(item) <= TEXT_UTF16_BYTES]
    if len(buttons) < len(every):
        # The text still carries every typed command.
        log("FA_RELAY_NOTIFY_BUTTONS_DROPPED", reason="too_long", count=len(every) - len(buttons))
    pressable = 0
    try:
        async with asyncio.timeout_at(deadline):
            state, attempts, status = await deliver(host.adapter, app_id, notice.reference, activity, sleep=sleep)
    except TimeoutError:
        pass
    try:
        # Best effort: the notice is sent once its text is; a missing button card leaves the typed command. Its own
        # short budget, so the API hears "sent" soon after the text and the owner's codes work meanwhile.
        async with asyncio.timeout_at(min(deadline, asyncio.get_running_loop().time() + BUTTON_SECONDS)):
            for item in buttons if state == "sent" else ():
                sent = (await deliver(host.adapter, app_id, notice.reference, item, sleep=sleep))[0]
                if sent == "blocked":
                    break
                pressable += sent == "sent"
    except TimeoutError:
        pass
    log("FA_RELAY_NOTIFY", kind=notice.kind, state=state, attempts=attempts, status=status,
        buttons=f"{pressable}/{len(buttons)}", whole=whole)
    if notice.kind == "result" and state == "sent":
        # A background turn's result follows its decision, so by now that card should show it; one that no confirm
        # write reached is written again. In the background: the API's answer never waits for it.
        continuation = notice.reference.continuation()

        def write(update):
            return continue_once(host.adapter, app_id, continuation, lambda context: context.update_activity(update))

        host.board.track(host.board.refresh(write, notice.reference.conversation.id))
    return JSONResponse({"state": state})


def build_app(api, *, reference=False, caller=None, mode="execute", clock=time.monotonic, sleep=asyncio.sleep):
    """``caller``: the identity whose invocations are notices to send (``FA_TEAMS_RELAY_NOTIFY_CALLER``). ``mode``:
    the buttons new cards get (``FA_TEAMS_RELAY_BUTTON_MODE``); presses of either kind are always taken."""
    host = Host()
    host.board = board = Board(clock, sleep)
    app = host.agent_app
    app.options.typing = TypingOptions(interval_ms=POLL_SECONDS * 1000)

    @app.activity("message")
    async def message(context, state):
        await on_message(api, context, board=board, reference=reference, mode=mode, clock=clock, sleep=sleep)

    @app.invoke(ACTION_INVOKE)
    async def action(context, state):
        await on_invoke(api, board, host, context, reference=reference, mode=mode, clock=clock, sleep=sleep)

    if caller:
        @host.invoke_handler
        async def invocation(request):
            return await on_invocation(host, request, caller, mode=mode, sleep=sleep)

    return host


def main():
    from azure.identity.aio import ManagedIdentityCredential

    reference = send_reference(os.environ)
    credential = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID") or None)
    build_app(FaApi(os.environ["BEHAVIOR_API_URL"], os.environ["BEHAVIOR_API_AUDIENCE"], credential),
              reference=reference, caller=notify_caller(os.environ), mode=button_mode(os.environ)).run()


if __name__ == "__main__":
    main()
