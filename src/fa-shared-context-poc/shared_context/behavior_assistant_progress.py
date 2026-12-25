"""Pure public SDK projection, safe for the minimal Hosted image."""
import logging
import re
from datetime import datetime
from functools import partial
from urllib.parse import urlsplit, urlunsplit
from . import behavior_assistant_wire as aw
from .behavior_responses_checkpoint import reasoning_container
from .errors import safe_text


_TOOL_DETAILS = {
    "WebIQ-MCP-web": ("query", "Search query: "),
    "WebIQ-MCP-browse": ("url", "Open URL: "),
    "playwright-browser_navigate": ("url", "Open URL: "),
    "read_skill": ("name", "Skill name: "),
    "read_skill_resource": ("name", "Skill name: "),
}
_CREDENTIAL = re.compile(
    r"""(?ix)(?<!\w)[`*_"']*(?:authorization|(?:access|refresh)[-_ ]?token|api[-_ ]?key|client[-_ ]?secret|
    (?:aws[-_ ]?)?(?:secret[-_ ]?access[-_ ]?key|access[-_ ]?key[-_ ]?id)|
    password|passwd|pwd|accountkey|sharedaccesssignature|cookie|set-cookie|token|secret|sig)
    (?![A-Za-z0-9])[\s`*_"']*(?:[:=]|\bis\b)\s*[^\r\n]+"""
)
_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]+|AKIA[A-Z0-9]{16})\b")
_URL = re.compile(r"(?<!\S)\S*://\S+")
_HTTP_SCHEME = re.compile(r"https?://", re.IGNORECASE)
MODEL_FAILURE_CODES = frozenset({
    "MODEL_CALL_LIMIT_REACHED", "ASSISTANT_MODEL_BUDGET", "AGENT_MESSAGE_ROOT_EXPIRED",
})
PEER_FAILURE_CODES = frozenset({
    "AGENT_MESSAGE_RESULT_UNCONFIRMED", "AGENT_MESSAGE_ALLOWANCE",
    "AGENT_MESSAGE_ROOT_EXPIRED", "AGENT_MESSAGE_HANDOFF_EXISTS",
})
_STAGES = {
    "session.start": ("started", "SDK session started"),
    "assistant.turn_start": ("started", "SDK turn started"),
    "session.idle": ("succeeded", "SDK turn ended"),
}


def _public_url(value):
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("unsupported public URL")
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        if parsed.port is not None:
            host += f":{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_URL_UNAVAILABLE")
        return "[URL OMITTED]"


def _inline_url(match):
    value = match.group()
    # An apostrophe may be inside userinfo; remove prose delimiters only after matching the full URL.
    url = value.rstrip(".,;!?)}>'\"`")
    if url.count("://") != 1:
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_URL_UNAVAILABLE")
        return "[URL OMITTED]" + value[len(url):]
    scheme = _HTTP_SCHEME.search(url)
    start = 0 if scheme is None else scheme.start()
    return url[:start] + _public_url(url[start:]) + value[len(url):]


def _public_summary(value, prefix):
    text = safe_text(value, limit=len(value))
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
                  "[REDACTED]", text, flags=re.DOTALL)
    text = re.sub(r"```.*?(?:```|$)", "[CONTENT OMITTED]", text, flags=re.DOTALL)
    text = _URL.sub(_inline_url, text)
    text = _CREDENTIAL.sub("[REDACTED]", text)
    text = _TOKEN.sub("[REDACTED]", text)
    text = " ".join(text.split())
    summary = prefix + text
    return summary if len(summary) <= 256 else summary[:253] + "..."


def _tool_summary(name, arguments):
    detail = _TOOL_DETAILS.get(name)
    if detail is None:
        return None
    field, prefix = detail
    if not isinstance(arguments, dict) or not isinstance(arguments.get(field), str):
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_TOOL_DETAIL_UNAVAILABLE")
        return None
    value = arguments[field]
    if field == "url":
        value = _public_url(value)
    return _public_summary(value, prefix)


def _assistant_summary(data, allowed_tools):
    requests = data.get("tool_requests")
    if data.get("parent_tool_call_id") is not None or data.get("phase") not in (None, "commentary"):
        return None
    if data.get("phase") != "commentary" and not (
        isinstance(requests, list) and any(
            isinstance(request, dict) and request.get("name") in allowed_tools for request in requests
        )
    ):
        return None
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    return _public_summary(content, "Assistant note: ")


def _reasoning_summary(data):
    container = data.get("reasoning_blocks")
    if container is None or data.get("parent_tool_call_id") is not None:
        return None
    if not reasoning_container(container):
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_REASONING_UNAVAILABLE")
        return None
    parts = []
    for block in container["blocks"]:
        if (not isinstance(block, dict) or block.get("type") != "reasoning"
                or not isinstance(block.get("summary"), list)):
            logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_REASONING_UNAVAILABLE")
            return None
        for item in block["summary"]:
            if (not isinstance(item, dict) or set(item) != {"type", "text"}
                    or item.get("type") != "summary_text" or not isinstance(item.get("text"), str)):
                logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_REASONING_UNAVAILABLE")
                return None
            parts.append(item["text"])
    text = "\n".join(parts).strip()
    return _public_summary(text, "") if text else None


def provider_refusal(failure):
    """A provider's definite refusal of a model request: its status, standard code and parameter path only.

    ``failure`` is the boundary's ``model_diagnostics`` result, which admits only identifier-shaped provider values.
    """
    if not isinstance(failure, dict) or failure.get("upstream_error_code") != "ASSISTANT_PROVIDER_HTTP_FAILURE":
        return None
    from .behavior_model_direct import DEFINITE_REFUSALS

    status = failure.get("provider_status")
    # The same statuses the direct sender treats as refused before processing; 408 and 5xx stay unresolved.
    if type(status) is not int or status not in DEFINITE_REFUSALS:
        return None
    parts = [f"Model provider refused: status={status}"]
    for key, label in (("provider_error_code", "code"), ("provider_error_param", "param")):
        if isinstance(failure.get(key), str):
            parts.append(f"{label}={failure[key]}")
    return " ".join(parts)


def _relay_queued(event, data, allowed_tools):
    if (isinstance(data, dict) and data.get("tool_name") == "send_agent_message"
            and "send_agent_message" in allowed_tools and isinstance(data.get("recipient"), str)):
        return event(kind="stage", status="started",
            summary=_public_summary(data["recipient"], "已排隊，")[:180] + " 換版完成後處理；尚未確認送達，不會重送。")
    return None


def _model_failed(event, kind, code, failure):
    if isinstance(code, str) and code in MODEL_FAILURE_CODES:
        return event(kind="error", status="failed", summary=code)
    refused = provider_refusal(failure)
    if refused is not None:
        return event(kind="error", status="failed", summary=refused)
    if kind == "session.error":
        return event(kind="error", status="unknown", summary="SDK reported an unresolved error")
    return None


def _peer_failure(data, allowed_tools):
    return (data.get("tool_name") == "send_agent_message" and "send_agent_message" in allowed_tools
            and isinstance(data.get("code"), str) and data["code"] in PEER_FAILURE_CODES)


def _tool_refused(event, kind, data, allowed_tools):
    if not isinstance(data, dict):
        return None
    if kind == "m2.tool_failure" and _peer_failure(data, allowed_tools):
        return event(kind="error",
            status="unknown" if data["code"] == "AGENT_MESSAGE_RESULT_UNCONFIRMED" else "failed",
            summary=data["code"])
    if data.get("tool_name") in allowed_tools:
        from .native_hitl_wire import EXPLANATION_MISSING, NATIVE_HITL_FAILURE_GUIDANCE, native_hitl_failure_feedback
        code = data.get("hitl") if kind == "m2.permission" else data.get("code")
        # A missing explanation is between FA and the model, which calls again; the owner has nothing to read or do.
        if isinstance(code, str) and code in NATIVE_HITL_FAILURE_GUIDANCE and code != EXPLANATION_MISSING:
            return event(kind="error",
                status="unknown" if code in {"NATIVE_HITL_EFFECT_UNKNOWN", "NATIVE_HITL_AUTHORITY_UNAVAILABLE"} else "failed",
                summary=native_hitl_failure_feedback(code))
    return None


def _assistant_message(event, value, data, allowed_tools, *, model_provider, reasoning_summary, sdk_session_id):
    if value.get("agent_id") not in (None,sdk_session_id):
        return None
    summary=_assistant_summary(data,allowed_tools)
    reasoning=(_reasoning_summary(data) if model_provider=="openai-responses" and reasoning_summary else None)
    return None if summary is None and reasoning is None else event(
        kind="stage",status="started",summary=summary or "OpenAI reasoning summary",reasoning_summary=reasoning)


def _tool_started(event, seq, call, data, tools, allowed_tools):
    if call in tools:
        tools[call]=None
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_TOOL_ID_REUSED")
        return None
    name=data.get("tool_name")
    if not isinstance(name,str) or name not in allowed_tools:
        tools[call]=None
        return None
    # Capability tools keep "<entry>-<tool>" names; the stored public name stays in the original
    # letters/digits/underscore format so existing readers keep accepting progress records.
    public=name.replace("-","_")
    tools[call]=(public,seq,name)
    return event(kind="tool_started",tool_name=public,tool_start_seq=seq,status="started",
        summary=_tool_summary(name,data.get("arguments")) or "Configured tool call started")


def _context_source(data):
    result=data.get("result")
    content=result.get("content") if isinstance(result,dict) else None
    if not isinstance(content,str):
        return None
    try:
        return aw.parse_instruction_context(content).source
    except ValueError:
        from .behavior_native_turn_wire import NativeInstructionContext
        try:
            NativeInstructionContext.model_validate_json(content)
        except ValueError:
            logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_SOURCE_UNAVAILABLE")
    return None


def _tool_completed(event, call, data, tools):
    if tools.get(call) is None:
        return None
    if type(data.get("success")) is not bool:
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_TOOL_RESULT_UNAVAILABLE")
        return None
    name,start_seq,raw=tools[call]
    # Retain a tombstone: a reused raw ID must never attach a late result to a new call.
    tools[call]=None
    source=_context_source(data) if raw=="read_context" and data.get("success") is True else None
    return event(kind="tool_completed",tool_name=name,tool_start_seq=start_seq,
        status="succeeded" if data.get("success") is True else "failed",source=source,
        summary="Tool returned a result" if data.get("success") is True else "Tool did not return a confirmed result")


def _tool_event(event, seq, kind, data, tools, allowed_tools):
    call=data.get("tool_call_id")
    if not isinstance(call,str) or not call:
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_TOOL_ID_UNAVAILABLE")
        return None
    if kind=="tool.execution_start":
        return _tool_started(event,seq,call,data,tools,allowed_tools)
    return _tool_completed(event,call,data,tools)


def public_event(value,seq,tools,*,allowed_tools=(),model_provider=None,reasoning_summary=False,sdk_session_id=None,
                 model_failure_code=None,model_failure=None):
    kind=value.get("type")
    at=value.get("timestamp")
    if not isinstance(at,str):return None
    timestamp=datetime.fromisoformat(at.replace("Z","+00:00"))
    data=value.get("data",{})
    event=partial(aw.PublicProgressEvent,seq=seq,at=timestamp)
    if kind=="m2.relay_queued":
        return _relay_queued(event,data,allowed_tools)
    if kind in {"m2.provider_failed","session.error"}:
        return _model_failed(event,kind,model_failure_code,model_failure)
    if kind in {"m2.permission","m2.tool_failure"}:
        return _tool_refused(event,kind,data,allowed_tools)
    if kind in _STAGES:
        status,summary=_STAGES[kind]
        return event(kind="stage",status=status,summary=summary)
    if kind not in {"assistant.message","tool.execution_start","tool.execution_complete"}:
        return None
    if not isinstance(data,dict):
        logging.getLogger(__name__).warning("INSTRUCTION_PUBLIC_EVENT_DATA_INVALID")
        return None
    if kind=="assistant.message":
        return _assistant_message(event,value,data,allowed_tools,model_provider=model_provider,
                                  reasoning_summary=reasoning_summary,sdk_session_id=sdk_session_id)
    return _tool_event(event,seq,kind,data,tools,allowed_tools)
