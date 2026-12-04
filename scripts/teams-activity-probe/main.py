"""E1/E2 probe for docs/teams-activity-relay-plan.md: native Activity from Teams, no model calls, no FA API.

Every activity prints one ``E1_TURN`` line; every message is also answered with the same facts, so a Teams screenshot is
evidence too. IDs are printed as sha256 prefixes (``h``). Message commands:
  typing   typing indicator, reply 2 s later
  sleep N  hold the handler N s with a heartbeat every 30 s, then reply (E1: the caller closes the inbound request after ~25 s)
  bg N     return at once; a background task replies N s later through continue_conversation
  card     Adaptive Cards 1.5 and 1.6, each with Action.Submit allow/deny (a click comes back as a message with value)
  stream   a streamed reply in five chunks
  ref      print the conversation reference (raw, for the E2 trigger; dev logs only)
E2: POST /invocations {"reference": {...}} sends one message to that conversation through continue_conversation.
"""

import asyncio
import collections
import contextvars
import hashlib
import json
import sys
import time

from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import get_request_context
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from microsoft_agents.activity import Activity, Attachment, ConversationReference
from microsoft_agents.hosting.core import MessageFactory
from starlette.responses import JSONResponse

CLIENT_ID_KEY = "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID"
HEADERS = contextvars.ContextVar("probe_headers", default=None)
SEEN = collections.Counter()
TASKS = set()
STARTED = time.monotonic()
state = {"last_activity": None, "last_ref": None}


def h(value):
    return hashlib.sha256(value.encode()).hexdigest()[:12] if value else "-"


def failure(error):
    """Status first: the reply-path errors are long reprs whose useful part (HTTP status) is otherwise cut off."""
    return f"status={getattr(error, 'status', None)} error={type(error).__name__}:{str(error)[:200]}"


def log(tag, **fields):
    # One write per line: the session log stream splits stdout per write, so print(a, b, ...) arrives in pieces.
    line = " ".join([tag, f"up={time.monotonic() - STARTED:.1f}", *(f"{k}={v}" for k, v in fields.items())])
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


class Probe(ActivityAgentServerHost, InvocationAgentServerHost):
    async def _create_activity_endpoint(self, request):
        # The SDK keeps only user, call and session ids; keep the raw x-agent-* headers for this request's handler.
        HEADERS.set(dict(request.headers))
        return await super()._create_activity_endpoint(request)


host = Probe()
app = host.agent_app


def facts(context):
    a, headers, rc = context.activity, HEADERS.get() or {}, get_request_context()
    sender = a.from_property
    return {
        "type": a.type, "activity": h(a.id), "entry": SEEN[a.id],
        "user_hdr": h(headers.get("x-agent-user-id")), "user_ctx": h(rc.user_id),
        "from_aad": h(getattr(sender, "aad_object_id", None)), "from_id": h(getattr(sender, "id", None)),
        "conv_hdr": h(headers.get("x-agent-conversation-id")), "conv_act": h(a.conversation.id if a.conversation else None),
        "conv_type": a.conversation.conversation_type if a.conversation else None,
        "session_hdr": h(headers.get("x-agent-session-id")), "session_ctx": h(rc.session_id),
        "channel": a.channel_id, "delivery": a.delivery_mode, "has_value": a.value is not None,
        "x_agent_headers": ",".join(sorted(k for k in headers if k.startswith("x-agent-"))),
    }


async def say(context, text, tag="E1_SEND"):
    try:
        await context.send_activity(text)
        log(tag, ok=True, activity=h(context.activity.id))
    except Exception as error:  # a direct call with a fake serviceUrl must still leave a log line
        log(tag, ok=False, activity=h(context.activity.id), detail=failure(error))


async def hold(seconds, activity_id, tag):
    begin = time.monotonic()
    try:
        while (left := seconds - (time.monotonic() - begin)) > 0:
            await asyncio.sleep(min(30, left))
            log(tag, activity=activity_id, alive=f"{time.monotonic() - begin:.0f}")
    except asyncio.CancelledError:
        log(tag, activity=activity_id, cancelled_after=f"{time.monotonic() - begin:.0f}")
        raise
    return time.monotonic() - begin


@app.before_turn
async def every_turn(context, turn_state):
    a = context.activity
    SEEN[a.id] += 1
    if a.conversation:
        state["last_ref"] = a.get_conversation_reference()
    idle = None if state["last_activity"] is None else f"{time.monotonic() - state['last_activity']:.0f}"
    state["last_activity"] = time.monotonic()
    log("E1_TURN", idle_s=idle, **facts(context))
    return True


def card(version):
    data = lambda choice: {"fa_choice": choice, "code": "123456", "card": version}
    return Attachment(content_type="application/vnd.microsoft.card.adaptive", content={
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": version,
        "body": [{"type": "TextBlock", "text": f"E1 卡片 {version}：工具 probe_tool", "wrap": True}],
        "actions": [{"type": "Action.Submit", "title": "允許一次", "data": data("allow_once")},
                    {"type": "Action.Submit", "title": "拒絕", "data": data("deny")}]})


async def later(reference, seconds, activity_id):
    elapsed = await hold(seconds, activity_id, "E1_BG")
    await proactive(reference, f"bg {seconds}：背景 {elapsed:.0f} 秒後送出", "E1_BG_SEND")


async def proactive(reference, text, tag):
    async def send(context):
        await context.send_activity(text)
    try:
        await host.adapter.continue_conversation(host.connection_config.get(CLIENT_ID_KEY, ""),
                                                 reference.get_continuation_activity(), send)
        log(tag, ok=True)
        return None
    except Exception as error:
        log(tag, ok=False, detail=failure(error))
        return failure(error)


@app.activity("message")
async def on_message(context, turn_state):
    a, f = context.activity, facts(context)
    summary = " ".join(f"{k}={v}" for k, v in f.items() if k != "x_agent_headers")
    if a.value is not None:
        log("E1_CARD", activity=h(a.id), value=json.dumps(a.value, ensure_ascii=False))
        await say(context, f"收到 {a.value.get('fa_choice') if isinstance(a.value, dict) else a.value}（{summary}）")
        return
    words = (a.text or "").strip().split()
    command = words[0].lower() if words else ""
    seconds = int(words[1]) if len(words) > 1 and words[1].isdigit() else 0
    if command == "typing":
        await context.send_activity(Activity(type="typing"))
        log("E1_TYPING", activity=h(a.id))
        await asyncio.sleep(2)
        await say(context, f"typing 後 2 秒回覆（{summary}）")
    elif command == "sleep" and seconds:
        elapsed = await hold(seconds, h(a.id), "E1_SLEEP")
        await say(context, f"sleep {seconds}：handler 活了 {elapsed:.0f} 秒（{summary}）", "E1_SLEEP_SEND")
    elif command == "bg" and seconds:
        task = asyncio.create_task(later(a.get_conversation_reference(), seconds, h(a.id)))
        TASKS.add(task)
        task.add_done_callback(TASKS.discard)
        await say(context, f"bg {seconds} 已排定，handler 先結束（{summary}）")
    elif command == "card":
        for version in ("1.5", "1.6"):
            try:
                await context.send_activity(MessageFactory.attachment(card(version)))
                log("E1_CARD_SENT", version=version, ok=True)
            except Exception as error:
                log("E1_CARD_SENT", version=version, ok=False, detail=failure(error))
    elif command == "stream":
        stream = context.streaming_response
        log("E1_STREAM", activity=h(a.id), streaming_channel=stream.is_streaming_channel)
        stream.queue_informative_update("串流準備中…")
        for part in range(1, 6):
            stream.queue_text_chunk(f"第 {part} 段（每段隔 1.5 秒）。")
            await asyncio.sleep(1.5)
        await stream.end_stream()
        log("E1_STREAM_END", activity=h(a.id))
    elif command == "ref":
        reference = a.get_conversation_reference().model_dump(mode="json", by_alias=True, exclude_none=True)
        log("E2_REF", reference=json.dumps(reference, separators=(",", ":")))
        await say(context, f"已記下對話位址（{summary}）")
    else:
        await say(context, f"probe ok（{summary}）")


@host.invoke_handler
async def trigger(request):
    body = await request.json()
    idle = None if state["last_activity"] is None else round(time.monotonic() - state["last_activity"])
    raw = body.get("reference")
    reference = ConversationReference.model_validate(raw) if raw else state["last_ref"]
    log("E2_TRIGGER", idle_s=idle, has_reference=reference is not None, user_ctx=h(get_request_context().user_id))
    if reference is None:
        return JSONResponse({"sent": False, "error": "no reference"}, status_code=400)
    error = await proactive(reference, body.get("text") or f"E2：閒置 {idle} 秒後由 invocations 觸發", "E2_SEND")
    return JSONResponse({"sent": error is None, "error": error, "idle_s": idle})


if __name__ == "__main__":
    host.run()
