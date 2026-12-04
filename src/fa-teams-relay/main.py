"""Teams relay (docs/teams-chat-design.md, N2): one Teams message in, the FA Agent's reply out.

Published to Teams through Foundry as a native Activity agent. It never calls a model and stores nothing: it forwards
the message to the FA API with its own managed identity, polls the same body until the API has an answer, and sends
that answer into the chat. Teams shows the typing indicator meanwhile; a Teams one-to-one chat shows a status line
instead, which the reply replaces (a stream, E1). In a one-to-one chat it also tells the API it acknowledges replies (``X-FA-Relay-Ack: 1``); an API that then adds earlier replies the relay had stopped waiting for
lists them in ``confirm``, and the relay acknowledges them once the reply is sent.

ADR-0020: with ``FA_TEAMS_RELAY_NOTIFY_CALLER`` set, ``/invocations`` takes a notice from that caller (the FA API's
managed identity) and sends it into the owner's one-to-one chat with a proactive message.
"""

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import sys
import time
import unicodedata
from typing import Annotated, Literal
from urllib.parse import urlsplit

import aiohttp
import httpx
from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import get_request_context
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from microsoft_agents.activity import (Activity, ChannelAccount, ConversationAccount, ConversationReference,
                                       StreamInfo)
from microsoft_agents.hosting.core.app import TypingOptions
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError, model_validator
from starlette.responses import JSONResponse

PATH = "/teams-relay/v1/turns"
DECISIONS_PATH = "/teams-relay/v1/decisions"
ACKS_PATH = "/teams-relay/v1/acks"
RESETS_PATH = "/teams-relay/v1/resets"
# A header, not a body field: the API's bodies are strict (an older API would refuse a new field) and it ignores headers
# it does not know, so either deploy order works. Only an API that sees it records late replies for this relay to ack.
ACK_HEADER = "X-FA-Relay-Ack"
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
# The Teams command that starts a new conversation. It reaches the relay as text (E1), so the relay asks the API to
# open a new FA conversation for this chat (Neal 2026-12-02, decision 4).
NEW_CHAT = "/foundry_new_preview"
POLL_SECONDS = 3
# E1: a reply must go out within ~342 s of the message before the relay session stops; Neal 2026-12-02 accepted 280.
WAIT_SECONDS = 280
FINAL = frozenset({"done", "needs_approval", "busy", "refused", "failed"})
# Teams sends a typed message's formatted copy as a text/html attachment next to its text.
TEXT_ATTACHMENTS = frozenset({"text/html"})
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


class FaApi:
    def __init__(self, api_url, audience, credential, *, transport=None):
        address = urlsplit(api_url)
        if address.scheme != "https" or not address.hostname or address.path not in {"", "/"} or address.query:
            raise ValueError("BEHAVIOR_API_URL must be the HTTPS origin of the FA API")
        self.origin, self.scope, self.credential = api_url.rstrip("/"), audience + "/.default", credential
        self.http = httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False)

    async def post(self, turn, timeout, path=PATH, *, ack):
        token = (await self.credential.get_token(self.scope)).token
        return await self.http.post(self.origin + path, json=turn, timeout=timeout, headers={
            "Authorization": "Bearer " + token, **({ACK_HEADER: "1"} if ack else {})})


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


async def relay(api, turn, *, path=PATH, ack=False, clock=time.monotonic, sleep=asyncio.sleep):
    """Poll one request body at ``path`` until the API answers with a final state or the wait bound passes.

    Returns the reply text and the request IDs it confirms. ``ack``: this chat takes earlier replies (a one-to-one
    chat), so the requests say the relay acknowledges them."""
    deadline, running = clock() + WAIT_SECONDS, None
    while True:
        try:
            response = await api.post(turn, timeout=max(1.0, deadline - clock()), path=path, ack=ack)
            if response.status_code == 200:
                reply = response.json()
                if reply["state"] in FINAL:
                    return reply["text"], tuple(reply.get("confirm") or ())
                if reply.get("not_dispatched") is not True:  # a poll that took nothing confirms nothing
                    running = reply["text"]
            elif 400 <= response.status_code < 500:
                # Refused before any turn (bad identity, conflict, invalid message); sending it again cannot help.
                return UNCONFIRMED, ()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        if clock() + POLL_SECONDS >= deadline:
            # No 2xx ever confirmed receipt: the reply may have been lost, so the owner checks the workbench before resending.
            return (UNCONFIRMED if running is None else running), ()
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


async def answer(api, activity, user_oid, *, reference=False, **timing):
    """The reply text for one Teams message, the request IDs it confirms and the body those belong to.

    ``reference``: turns and decisions from a one-to-one chat carry its address (``FA_TEAMS_RELAY_SEND_REFERENCE``)."""
    if not user_oid:
        return NOT_OWNER, (), None
    text = activity.text or ""
    if not text.strip() or any(item.content_type not in TEXT_ATTACHMENTS for item in activity.attachments or ()):
        return TEXT_ONLY, (), None
    turn = {"activity_id": activity.id, "chat_id": activity.conversation.id, "user_oid": user_oid}
    ack = activity.conversation.conversation_type == PERSONAL
    address = conversation_reference(activity) if reference and ack else None
    if reference and ack and address is None:
        # The message still goes; the API just has no address to send a notice to.
        log("FA_RELAY_NO_REFERENCE")
    sent = {**turn, **({"reference": address} if address else {})}
    command = COMMAND.fullmatch(text.strip())
    if text.strip() == NEW_CHAT:
        # Neither the model nor a turn: the API points this chat at a new FA conversation.
        reply = await relay(api, turn, path=RESETS_PATH, ack=ack, **timing)
    elif command is not None:
        # An approval command never reaches the model: it goes to the decisions route, which polls like a turn.
        reply = await relay(api, {**sent, "choice": CHOICE[command[1]], "code": command[2]},
                            path=DECISIONS_PATH, ack=ack, **timing)
    else:
        reply = await relay(api, {**sent, "text": text}, ack=ack, **timing)
    return *reply, turn


async def on_message(api, context, *, reference=False, **timing):
    activity, received, stream = context.activity, now_ms(), None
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
    text, confirm, turn = await answer(api, activity, get_request_context().user_id, reference=reference, **timing)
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
        sent = "-"
        log("FA_RELAY_SEND_FAILED", error=type(error).__name__)
    else:
        if confirm:
            await acknowledge(api, turn, confirm)
    log("FA_RELAY_TIMING", activity=hashlib.sha256((activity.id or "").encode()).hexdigest()[:12],
        received_ms=received, first_feedback_ms=first_feedback, api_final_ms=api_final, sent_ms=sent,
        attachments=",".join(item.content_type or "?" for item in activity.attachments or ()) or "-")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReferenceBot(Strict):
    id: Annotated[str, Field(min_length=1, max_length=REFERENCE_BOUNDS["bot_id"])]


class ReferenceConversation(Strict):
    id: Annotated[str, Field(min_length=1, max_length=REFERENCE_BOUNDS["conversation_id"])]
    tenantId: Annotated[str, Field(min_length=1, max_length=REFERENCE_BOUNDS["tenant_id"])]
    conversationType: Literal["personal"]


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
    """One background card the API decided to show in full; the bounds are the API's own (native_hitl_wire)."""

    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    tool: Annotated[str, Field(min_length=1, max_length=256)]
    target: Annotated[str, Field(min_length=1, max_length=2048)]
    arguments: dict[str, JsonValue]
    minutes_left: Annotated[int, Field(ge=0, le=100_000)]


def visible(value):
    """``value`` with control and format characters (newlines, bidi overrides) written as ``\\uXXXX``: a model-chosen
    target or argument can then neither fake a line of the notice nor reorder what the owner reads."""
    return "".join(f"\\u{ord(char):04x}" if unicodedata.category(char) in {"Cc", "Cf"} else char for char in value)


class CardNotice(Strict):
    """Background cards waiting for the owner. ``more`` counts the cards this message leaves to the workbench."""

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
                                      arguments=visible(json.dumps(card.arguments, ensure_ascii=False)))
                   for index, card in enumerate(self.cards, 1)]
        if self.more:
            blocks.append(NOTICE_MORE.format(more=self.more))
        blocks.append(NOTICE_WORKBENCH.format(url=self.workbench_url) if self.workbench_url
                      else NOTICE_WORKBENCH_NO_URL)
        return "\n\n".join(blocks)

    def activity(self):
        # Plain text: the arguments are shown exactly as the tool gets them, not rendered as Markdown.
        return Activity(type="message", text=self.text(), text_format="plain")


class Result(Strict):
    """A background turn's result, worded by the API like a reply (ADR-0020 §3); sent as it is."""

    kind: Literal["result"]
    reference: Reference
    text: Annotated[str, Field(min_length=1)]

    def activity(self):
        return Activity(type="message", text=self.text)


NOTICE = TypeAdapter(Annotated[CardNotice | Result, Field(discriminator="kind")])


SEND_TIMEOUT_SECONDS = 60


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


async def send_once(adapter, app_id, reference, activity):
    failures = []
    delivered = []

    async def send(context):
        # Caught here: past the callback the SDK's on_turn_error would post "Exception caught : …" into the chat and
        # return normally, so a failed notice would look sent.
        try:
            await context.send_activity(activity)
            delivered.append(True)
        except Exception as error:
            failures.append(error)

    try:
        await adapter.continue_conversation(app_id, reference.continuation(), send)
    except Exception:
        # Teams already accepted it (e.g. the SDK failed closing its clients afterwards): answering failed would
        # make the API send it again. Teams' own refusal (say, blocked) outranks a later cleanup error.
        if not delivered and not failures:
            raise
    if failures:
        raise failures[0]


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


async def on_invocation(host, request, caller, *, sleep):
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
    activity = notice.activity()
    if len(activity.text.encode("utf-16-le")) > TEXT_UTF16_BYTES:
        log("FA_RELAY_NOTIFY_INVALID", reason="too_long")
        return JSONResponse({"error": "too_long"}, status_code=422)
    try:
        # Bounded below the API's 120 s lease, so a hung Bot Connector call (aiohttp's default is 300 s) never
        # overlaps the API's next attempt for the same claim.
        async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
            state, attempts, status = await deliver(host.adapter, host.connection_config.get(CLIENT_ID_KEY, "").strip(),
                                                    notice.reference, activity, sleep=sleep)
    except TimeoutError:
        state, attempts, status = "failed", "-", "timeout"
    log("FA_RELAY_NOTIFY", kind=notice.kind, state=state, attempts=attempts, status=status)
    return JSONResponse({"state": state})


def build_app(api, *, reference=False, caller=None, clock=time.monotonic, sleep=asyncio.sleep):
    """``caller``: the identity whose invocations are notices to send (``FA_TEAMS_RELAY_NOTIFY_CALLER``)."""
    host = Host()
    app = host.agent_app
    app.options.typing = TypingOptions(interval_ms=POLL_SECONDS * 1000)

    @app.activity("message")
    async def message(context, state):
        await on_message(api, context, reference=reference, clock=clock, sleep=sleep)

    if caller:
        @host.invoke_handler
        async def invocation(request):
            return await on_invocation(host, request, caller, sleep=sleep)

    return host


def main():
    from azure.identity.aio import ManagedIdentityCredential

    reference = send_reference(os.environ)
    credential = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID") or None)
    build_app(FaApi(os.environ["BEHAVIOR_API_URL"], os.environ["BEHAVIOR_API_AUDIENCE"], credential),
              reference=reference, caller=notify_caller(os.environ)).run()


if __name__ == "__main__":
    main()
