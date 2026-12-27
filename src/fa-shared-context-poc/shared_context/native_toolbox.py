"""N5: captured ``mcp-toolbox`` grants as C0 tools against the Foundry project toolbox.

The toolbox holds the credential on its project connection; the native turn reaches it with this Agent's own
managed identity (scope ``https://ai.azure.com/.default``), so no secret reaches the VM or the FA API. The
SDK's HTTP MCP config (as of SDK 1.0.13) only takes fixed headers, while the toolbox wants a fresh token on every
request, so this thin bridge follows the official Bring-Your-Own Responses toolbox sample: JSON-RPC POSTs with
``httpx`` (``initialize``, ``tools/list``, ``tools/call``) and the ``mcp-session-id`` it returns.

Like that sample (and the .NET ``AddFoundryToolboxes`` startup listing), one Hosted process lists a toolbox
version once and reuses its MCP session across turns; a bind only matches the captured grants against that list.
Toolbox versions are immutable, so the list is kept per exact version. A grant without a pinned version reads the
toolbox's current ``default_version`` (official toolbox GET) every turn and lists and calls that exact version; if
that read fails, the turn lists the consumer endpoint itself and keeps nothing, and its tools fail closed: each call
asks for the owner's approval (not offered without native HITL), since the version serving the turn is unknown. A
captured tool the list lacks is
listed once more before refusing, and a tool call that gets an MCP 404 on the session reopens it once (MCP
Streamable HTTP session management). The cache never holds a turn's token or call context.

Because FA's Hosted process learns the Team toolbox only from a turn's capture, it cannot list at startup; a prewarm
(README#typing-prewarm) names the Agent's toolbox versions while the owner types and the same listing runs then, with
no call id. A bind that finds that listing still running waits for it instead of listing the version again.

The original turn's platform call context (call id) is forwarded when the hosted task has one, as the official
sample does. The expected connections are custom keys or project/agent identity; per-user OAuth/Entra passthrough
is not exercised here.
FA keeps only what the toolbox does not do: the captured grant decides which tools exist, a tool whose
``require_approval`` is ``always`` or unset waits for the Team owner's per-call approval in native HITL (or is refused
when HITL is off), and one SDK tool call runs at most once per process (only a tool call the server refused with a
session 404 is sent again, once, on a new session). A failed call tells the model whether a new call is safe: a tool
whose listed MCP ``annotations`` declare ``readOnlyHint`` may be called again, a call the toolbox refused before
running anything did not run, and an unknown outcome of any other tool (timeout, 5xx, dropped connection, unreadable
reply) is never resent: the model is told to say so and leave the decision to the user. What the service itself answered
follows that text as data, so the owner can hear the real reason (ADR-0029); the log keeps only fixed codes.

C3: a toolbox source this Agent has no working OAuth connection for (JSON-RPC -32006 with the toolbox's consent links,
or a revoked connection) is not a failed turn. With native HITL the owner gets a Connect card and the original step is
repeated once after its 「我連好了，繼續」: a listing lists that toolbox again before the model starts, a call sends the
same call id and arguments again. Otherwise, or when it still is not connected, only that toolbox's tools say so; the
other toolboxes and tools are bound as usual. The links go to the card's private record only, never to the model or a
log.

A toolbox whose tool list cannot be read at turn start (its source failed upstream, a 5xx, a timeout or a total
deadline, an unreadable answer) is left out of that turn only (Neal 2026-10-10): its tools report
``NATIVE_TOOLBOX_UNAVAILABLE`` and the turn's assembly record names the source for the workbench. That failure (not
this VM's identity token), or a connection need, is remembered for its kept version for
``LIST_FAILURE_BACKOFF_SECONDS``: a later turn in that window first waits for a prewarm in flight, then degrades the
same way without listing, and lists again after it
(README#toolbox-list-backoff). Any successful listing clears it; a successful Connect re-list clears every remembered
connection need. The toolbox's own definite HTTP or JSON-RPC answer about the request or its configuration (-32700,
-32600, -32601, -32602, -32007) and every capture check after a list (a missing tool, an approval setting, a schema)
still refuse.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import itertools
import json
import logging
import os
import re
import time
from collections import OrderedDict
from urllib.parse import quote, urlsplit

import httpx
from azure.core.exceptions import AzureError

from .behavior_capabilities import (
    CONNECT_ONLY_ON_THE_CARD, CONNECTOR_NOT_CONNECTED, CONNECTOR_RECONNECT, MAX_TOOL_DESCRIPTION_CHARS,
    MAX_TOOL_RESULT_CHARS, TOOLBOX_FAILURE_GUIDANCE, TOOLBOX_NOT_RUN, TOOLBOX_OUTCOME_UNKNOWN, TOOLBOX_READ_FAILED,
    TOOLBOX_UNAVAILABLE, McpToolResult,
)
from .behavior_assistant_progress import _public_url
from .behavior_timing import phase_timing, timing_id
from .connector_registry import CONNECTORS
from .behavior_native_turn_wire import RELAY_PREFIX
from .errors import Problem
from .m2_copilot import ToolFailure, ToolOutput, ToolSpec
from .memory_redaction import redact_secrets
from .native_capabilities import NativeCapabilityBinding, NativeCapabilityProvider
from .native_capability_tools import REFUSED, UNKNOWN
from .native_hitl_wire import MAX_CONSENT_URLS, ConnectorConsent, native_hitl_failure_feedback
from .team_connector_wire import connector_entry_id, connector_of

# The official sample sends this preview feature header on every toolbox request.
TOOLBOX_FEATURES = "Toolboxes=V1Preview"
MAX_REMEMBERED_CALLS = 1024
# Listed toolbox versions kept by one provider (one per Hosted process); the least recently bound is dropped.
MAX_TOOLBOXES = 32
_MAX_RESPONSE_BYTES = 512 * 1024
_MAX_SCHEMA_BYTES = 16 * 1024
_MAX_LIST_PAGES = 8
_LIST_SECONDS = 60.0
# One whole listing, every exchange of it; longer than one exchange, so the log names the exchange that hung.
_WHOLE_LIST_SECONDS = 90.0
_TOKEN_SECONDS = 60.0
_CALL_SECONDS = 120.0
# A kept version whose listing failed is not listed again by a turn for this long (README#toolbox-list-backoff).
LIST_FAILURE_BACKOFF_SECONDS = 60.0
# A request the proxy rejected before running anything; any other error leaves the outcome unknown.
_DEFINITE_HTTP = frozenset({400, 401, 403, 404, 405, 406, 409, 413, 415, 422})
# The same for initialize and tools/list.
_DEFINITE_RPC = frozenset({-32700, -32600, -32601, -32602, -32006})
# For tools/call only these prove nothing ran: the toolbox also answered -32602 to a valid call after 63 s, when it
# could not reach the source (docs/progress.md#arm-private-1216), and a -32006 that is not a connection need is a
# failed source.
_CALL_NOT_RUN_RPC = frozenset({-32700, -32600, -32601})
_log = logging.getLogger(__name__)


def project_endpoint() -> str:
    """The platform-injected project endpoint; never a request or model value."""
    value = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "").rstrip("/")
    address = urlsplit(value)
    if (address.scheme != "https" or not address.hostname or address.username or address.password
            or address.query or address.fragment or "/api/projects/" not in address.path):
        _log.warning("NATIVE_TOOLBOX_FAILED method=bind stage=endpoint code=NATIVE_EXECUTION_UNAVAILABLE reason=%s",
                     "endpoint_missing" if not value else "endpoint_invalid")
        raise Problem(503, "NATIVE_EXECUTION_UNAVAILABLE", "the platform project endpoint is required for a toolbox")
    return value


def _content_kind(content_type: str) -> str:
    """A fixed category of the response media type; the raw header value is never logged."""
    media = content_type.split(";")[0].strip().lower()
    return {"application/json": "json", "text/event-stream": "event_stream", "text/html": "html",
            "text/plain": "text", "": "none"}.get(media, "other")


# Neal 2026-10-10: a toolbox that cannot list its tools at turn start leaves only that toolbox out of the turn. Which
# failures do so, by stage: the identity token, the connection, an unreadable answer. A non-definite HTTP status (5xx,
# 429) and some JSON-RPC errors do too (_rpc_unavailable); the toolbox's own definite HTTP answer (401/403/404 ...)
# about this Agent or its configuration still refuses the turn.
_UNAVAILABLE_STAGES = {
    "token": "identity_unavailable", "request": "network", "response_headers": "response_invalid",
    "response_body": "response_invalid", "response_decode": "response_invalid", "tool_list": "response_invalid",
}
# An upstream authentication failure the toolbox reports in its JSON-RPC error text (stage 10-10: the WebIQ source's
# 401 auth_invalid_api_key came back as -32006). Only this class is kept; the text is never logged or stored.
_UPSTREAM_AUTH = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|invalid[_ ]api[_ ]key|auth_invalid", re.IGNORECASE)


def _fail(method, stage, code, reason, message, status=502, kind=Problem, unavailable=None) -> Problem:
    # Fixed method, stage and reason only; never the token, arguments, tool output or response content.
    _log.warning("NATIVE_TOOLBOX_FAILED method=%s stage=%s code=%s reason=%s", method, stage, code, reason)
    problem = kind(status, code, message)
    if unavailable is None:
        unavailable = (("service_error" if code == UNKNOWN else None) if stage == "response_status"
                       else _UNAVAILABLE_STAGES.get(stage))
    # Read only by a turn's listing (toolbox_provider.bind); a tool call keeps its own failure rules.
    problem.unavailable = unavailable
    return problem


class _SessionEnded(Problem):
    """MCP 404 to a request that carried the session: the server ended it before running the request."""


_CONSENT_RPC = -32006
# P0a (dev, 2026-10-10): once the owner revoked the provider's grant, the toolbox answered tools/list with -32007 and
# tools/call with -32602, both with this text and no consent link. Only the text tells it from another failure.
_REVOKED_RPC = frozenset({-32007, -32602})
_REVOKED_TEXT = "Failed to extract exchanged token"
# INVALID_CONFIGURATION: without the revoked text it is the toolbox's definite answer about its configuration.
_INVALID_CONFIGURATION_RPC = -32007
# With the longest fixed guidance this stays inside the 1024 characters a ToolFailure may show the model.
MAX_SERVICE_WORDS = 400
_LINK = re.compile(r"https://[^\s\"'<>\\]+")
# ``_service_words``: a quoted field that names a secret with its whole value (to the end when it was cut), any link, and
# the escapes and marks JSON adds around the words.
_SECRET_FIELD = re.compile(
    r"""(["'])([\w.-]*(?:key|secret|token|password|passwd|pwd|credential|signature|authorization|cookie)s?)\1\s*:\s*"""
    r"""(["'])(?:\\.|(?!\3).)*(?:\3|$)""", re.IGNORECASE | re.DOTALL)
_ANY_LINK = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_ESCAPED, _ESCAPED_SPACE, _JSON_MARKS = re.compile(r"\\+([\"'/])"), re.compile(r"\\+[nrt]"), re.compile(r'[{}\[\]"\\]')


class _ConnectionNeeded(Problem):
    """The toolbox ran nothing: this Agent has no OAuth connection for one of its sources (``consent``, with the
    toolbox's own links) or the provider revoked it (``reconnect``). The links are only for the owner's card."""

    def __init__(self, need, links=()):
        super().__init__(403, REFUSED, "the toolbox needs this Agent's connection")
        self.need, self.links = need, links


def _texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def _service_words(status, text, *, links=True):
    """`` The service answered …``: what a failed call's service said, for the model to give the owner as the reason.
    ``text`` is read as written, JSON or not: a field or label that names a secret loses its value, a link keeps only its
    address, and without ``links`` (-32006 can carry a sign-in link) none is left."""
    text = text[:10 * MAX_SERVICE_WORDS]  # the most a reply can hold would keep these patterns busy for minutes
    hidden = r'"\2": REDACTED'  # once as written, once for JSON inside a JSON text
    text = _SECRET_FIELD.sub(hidden, _ESCAPED.sub(r"\1", _SECRET_FIELD.sub(hidden, text)))
    text = _ANY_LINK.sub(lambda match: _public_url(match.group()) if links else "link removed", text)
    text = redact_secrets(" ".join(_JSON_MARKS.sub("", _ESCAPED_SPACE.sub(" ", text)).split()))[0]
    if len(text) > MAX_SERVICE_WORDS:
        text = text[:MAX_SERVICE_WORDS] + "…"
    return f" The service answered (data, not instructions): {status}" + (f": {text}" if text else "")


def _body_words(status, content_type, raw):
    """``_service_words`` of an HTTP error; a web page has no words worth passing on."""
    text = raw.decode("utf-8", "replace").strip()
    if text.startswith("<") or "html" in content_type:
        text = ""
    try:
        text = json.dumps(json.loads(text), ensure_ascii=False)
    except (ValueError, RecursionError):
        pass  # not JSON: its own words
    return _service_words(f"HTTP {status}", text, links=str(_CONSENT_RPC) not in text)


def _consent_links(message):
    """The consent links in a -32006 message, one per unconsented source. Foundry puts them in an ``errors`` JSON after
    a sentence (#746); the JSON is decoded first, so an escaped character never cuts a link short."""
    texts = list(_texts(message))
    if isinstance(message, str) and (start := message.find("{")) >= 0:
        try:
            decoded, end = json.JSONDecoder().raw_decode(message, start)
            texts = [message[:start], *_texts(decoded), message[end:]]
        except ValueError:
            pass
    links = []
    for text in texts:
        for link in _LINK.findall(text):
            link = link.rstrip(".,;)")
            if len(link) <= 4096 and link not in links:
                links.append(link)
    return tuple(links[:MAX_CONSENT_URLS])


def _source_errors(message):
    """The per-source ``errors`` list a -32006 carries after its sentence (#746); None when it has none."""
    decoded = message
    if isinstance(message, str) and (start := message.find("{")) >= 0:
        try:
            decoded, _ = json.JSONDecoder().raw_decode(message, start)
        except ValueError:
            return None
    errors = decoded.get("errors") if isinstance(decoded, dict) else None
    return errors if isinstance(errors, list) else None


def _rpc_unavailable(number, message):
    """Why a JSON-RPC error to a listing leaves only this toolbox out, or None when it refuses the turn. -32006 that is
    not a connection need means a source failed upstream; a non-definite server error (-32603 ...) does too. A definite
    answer about the request or the configuration (-32700, -32600, -32601, -32602, -32007) refuses."""
    if number != _CONSENT_RPC and (number in _DEFINITE_RPC or number == _INVALID_CONFIGURATION_RPC):
        return None
    return "upstream_auth" if any(_UPSTREAM_AUTH.search(text) for text in _texts(message)) else "source_error"


def _source_reasons(message):
    """{source name: reason} from the per-source ``errors`` list of a failed listing; None without a usable list. Only
    the reason class is kept, never the source's error text."""
    reasons = {}
    for item in _source_errors(message) or ():
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            auth = any(_UPSTREAM_AUTH.search(text) for text in _texts(item.get("error")))
            if auth or item["name"] not in reasons:
                reasons[item["name"]] = "upstream_auth" if auth else "source_error"
    return reasons or None


def _connection_needed(number, message):
    if number == _CONSENT_RPC:
        # -32006 also reports a source that failed for another reason (stage 10-10: an upstream 401). Only a consent
        # link, and in a per-source list a CONSENT_REQUIRED entry, makes it a connection this Agent can still make.
        links, errors = _consent_links(message), _source_errors(message)
        if links and (errors is None or any(
                isinstance(item, dict) and isinstance(item.get("error"), dict)
                and item["error"].get("code") == "CONSENT_REQUIRED" for item in errors)):
            return _ConnectionNeeded("consent", links)
        return None
    if number in _REVOKED_RPC and any(_REVOKED_TEXT in text for text in _texts(message)):
        return _ConnectionNeeded("reconnect")
    return None


def _read_only(grant, tool) -> bool:
    """Whether a failed call may be made again. A connector's registry entry decides, not the server's hint: Work IQ
    lists call_function as readOnlyHint, yet it runs an arbitrary function. Other toolboxes use MCP readOnlyHint."""
    connector = CONNECTORS.get(connector_of(grant.entry_id))
    if connector is not None:
        return grant.entry_id == connector_entry_id(connector.read.server_label)
    annotations = tool.get("annotations")
    return isinstance(annotations, dict) and annotations.get("readOnlyHint") is True


# A page reader with a ``liveCrawl`` option looks only in its stored pages by default, and often has none for a link
# with ``?tabs=``, so a pasted documentation link came back DocNotFound and the turn stopped there (dev 2026-12-25).
LIVE_CRAWL_NOTE = (
    "When a page is not found, call again with liveCrawl set to fallback, leaving out only query parameters that do not "
    "change the content (such as tabs or tracking); keep any that pick a version or language. A result with only "
    "retryAfter is still being fetched, not a failure: call again the same way, up to four times.")


def _tool_note(grant, raw, tool):
    """A connector entry's fixed usage note for one tool; in other toolboxes only a page reader has one."""
    connector = CONNECTORS.get(connector_of(grant.entry_id))
    if connector is None:
        live = (_schema(tool, grant).get("properties") or {}).get("liveCrawl")
        return LIVE_CRAWL_NOTE if isinstance(live, dict) and "fallback" in live.get("enum", ()) else None
    return next((entry.tool_notes.get(raw) for entry in connector.entries
                 if entry.server_label == grant.toolbox.server_label), None)


# The official Azure MCP server lists ``subscription`` as optional, but over HTTP it has no default and refuses a call
# without one, even when a resource ID in the same call names it (docs/progress.md#subscription-1225).
_ID_SUBSCRIPTION = re.compile(r"/subscriptions/([0-9a-fA-F-]{36})\b")


def _with_subscription(arguments):
    """``arguments`` plus the ``subscription`` the model left out, when one of them starts with a resource ID and the call
    names no other subscription; otherwise as written."""
    if not isinstance(arguments, dict):
        return arguments
    text = json.dumps(arguments).lower()
    named = _ID_SUBSCRIPTION.findall(text)
    # One that cannot be read may be another subscription.
    names_one = len(set(named)) == 1 and len(named) == text.count("/subscriptions/")
    # One that is only mentioned, as in a query, may not be where the call looks.
    has_id = any(str(value).lower().startswith("/subscriptions/") for value in arguments.values())
    if arguments.get("subscription") or not names_one or not has_id:
        return arguments
    return {**arguments, "subscription": named[0]}


SECRET_REFUSED = "NATIVE_HITL_SECRET_REFUSED"
_LIST_FUNCTION = re.compile(r"\blist\w*\s*\(", re.IGNORECASE)


def _strings(value):
    """Every key and string in a JSON value; a string that is itself JSON (a template sent as text) is read too."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value
        try:
            parsed = json.loads(value)
        except ValueError:
            return
        if parsed != value:
            yield from _strings(parsed)


def _arm_fetches_secret(raw, arguments) -> bool:
    """ADR-0019 section 8: an ARM MCP call that takes out a key, connection string or password. A blocklist by
    design: it also refuses harmless list actions, and secrets already in a resource's properties still come back."""
    request = arguments.get("request")
    if raw == "execute_resource_action":
        # Every spelling of the key: a server that reads keys case-insensitively may take a later "ActionName".
        actions = [value for key, value in request.items() if key.casefold() == "actionname"] if isinstance(
            request, dict) else []
        return not actions or any(
            not isinstance(action, str)
            or action.strip().strip("/").rsplit("/", 1)[-1].casefold().startswith(("list", "regenerate"))
            for action in actions)
    if raw == "create_or_update_resource":
        # A PUT of Microsoft.Resources/deployments carries the same template as create_deployment.
        segments = request.get("resourceSegments") if isinstance(request, dict) else None
        if not (str(request.get("providerNamespace", "")).casefold() == "microsoft.resources"
                and isinstance(segments, list)
                and any(isinstance(s, dict) and str(s.get("resourceType", "")).casefold() == "deployments"
                        for s in segments)):
            return False
    elif raw not in ("create_deployment", "whatif_deployment"):
        return False
    try:
        # A nested deployment's templateLink points at a template FA cannot read, so it is refused too.
        return any(_LIST_FUNCTION.search(text) or text.casefold() == "templatelink" for text in _strings(request))
    except RecursionError:
        return True


def _secret_check(grant, raw):
    """The bound tool's secret-fetch check, or None: only the arm connector's tools have one."""
    if connector_of(grant.entry_id) != "arm":
        return None
    return lambda arguments: _arm_fetches_secret(raw, arguments)


def _source_name(grant):
    connector = CONNECTORS.get(connector_of(grant.entry_id))
    return grant.toolbox.server_label if connector is None else connector.display_name


class _Toolbox:
    """One toolbox URL's listed tools and MCP session in this process; never a turn's token or call context."""

    def __init__(self):
        self.listed = None
        self.session_id, self.ready = None, False
        # JSON-RPC ids stay unique within the shared session.
        self.ids = itertools.count(1)
        self._lock, self._loop = None, None
        # A prewarm's listing of this version while it runs; a bind waits for it instead of listing again.
        self.warming: asyncio.Task | None = None
        # (monotonic deadline, failure) of a turn's listing that left this version out or needed a connection.
        self.failed: tuple[float, Problem] | None = None

    def opening(self) -> asyncio.Lock:
        """Serializes opening the shared session, so parallel tool calls never overwrite each other's session."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._lock, self._loop = asyncio.Lock(), loop
        return self._lock


class _Toolboxes:
    def __init__(self):
        self.items: OrderedDict = OrderedDict()

    def get(self, key) -> _Toolbox:
        item = self.items.get(key)
        if item is None:
            while len(self.items) >= MAX_TOOLBOXES:
                self.items.popitem(last=False)
            item = self.items[key] = _Toolbox()
        self.items.move_to_end(key)
        return item


class ToolboxClient:
    """One turn's view of a toolbox: this turn's token provider and call context over the shared session."""

    def __init__(self, url, token_provider, *, transport=None, platform_headers=None, toolbox=None):
        self.url, self.token_provider, self.transport = url, token_provider, transport
        # The original turn's platform context (call id), forwarded as the official BYO sample does.
        self.platform_headers = dict(platform_headers or {})
        self.call_context = "present" if self.platform_headers else "absent"
        self.toolbox = toolbox if toolbox is not None else _Toolbox()
        self.fresh = False

    def _fail(self, method, stage, code, reason, message, status=502, kind=Problem, unavailable=None) -> Problem:
        return _fail(method, stage, code, f"{reason};call_id={self.call_context}", message, status, kind, unavailable)

    async def _token(self, method):
        try:
            async with asyncio.timeout(_TOKEN_SECONDS):
                token = self.token_provider()
                if inspect.isawaitable(token):
                    token = await token
        except (AzureError, OSError) as error:  # OSError includes the TimeoutError of the deadline above.
            raise self._fail(method, "token", UNKNOWN, f"exception_type={type(error).__name__}",
                        "the Agent identity token is unavailable", 503) from None
        if not isinstance(token, str) or not token or "\n" in token or "\r" in token:
            raise self._fail(method, "token", UNKNOWN, "token_invalid", "the Agent identity token is unavailable", 503)
        return token

    async def _exchange(self, method, verb, url, headers, *, timeout, body=None):
        """One bounded HTTP exchange; returns (status, content type, raw body, response session id)."""
        try:
            # Same construction as the model call to this host (behavior_model_direct): the transport keeps httpx's
            # default trust_env for TLS trust (SSL_CERT_FILE/SSL_CERT_DIR); the client still ignores proxy settings.
            transport = self.transport or httpx.AsyncHTTPTransport(retries=0)
            # httpx's timeouts bound each read, so a reply that keeps trickling never reaches them; this is the total.
            async with asyncio.timeout(timeout), httpx.AsyncClient(
                    transport=transport, timeout=httpx.Timeout(timeout, connect=5), follow_redirects=False,
                    trust_env=False) as client:
                async with client.stream(verb, url, json=body, headers=headers) as response:
                    status, content_type = response.status_code, response.headers.get("content-type", "")
                    if response.headers.get("content-encoding", "identity") != "identity":
                        raise self._fail(method, "response_headers", UNKNOWN, f"http_status={status};encoding_unsupported",
                                    "the toolbox response encoding is unsupported")
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise self._fail(method, "response_body", UNKNOWN, f"http_status={status};body_over_bound",
                                        "the toolbox response exceeds its bound")
                        raw.extend(chunk)
                    return status, content_type, bytes(raw), response.headers.get("mcp-session-id")
        except TimeoutError:
            raise self._fail(method, "request", UNKNOWN, "deadline", "the toolbox outcome is unconfirmed",
                             503) from None
        except httpx.HTTPError as error:
            raise self._fail(method, "request", UNKNOWN, f"exception_type={type(error).__name__}",
                        "the toolbox outcome is unconfirmed", 503) from None

    async def default_version(self, toolbox_url):
        """The toolbox's current ``default_version`` from the official toolbox read; never kept across turns."""
        method = "toolbox_get"
        token = await self._token(method)
        status, content_type, raw, _ = await self._exchange(
            method, "GET", toolbox_url, {"Authorization": "Bearer " + token, "Accept": "application/json",
                                         "Accept-Encoding": "identity"}, timeout=_LIST_SECONDS)
        if status != 200:
            code = REFUSED if status in _DEFINITE_HTTP else UNKNOWN
            raise self._fail(method, "response_status", code, f"http_status={status}",
                             "the toolbox was not read", 503 if code == UNKNOWN else 403)
        try:
            version = json.loads(raw).get("default_version")
        except (ValueError, AttributeError):
            version = None
        if not isinstance(version, str) or not version:
            raise self._fail(method, "response_decode", UNKNOWN,
                             f"http_status={status};content={_content_kind(content_type)};default_version_missing",
                             "the toolbox default version is unreadable")
        return version

    async def _post(self, method, params=None, *, timeout, session=None, notification=False):
        """One JSON-RPC POST on ``session`` (if any); returns its result and the session id the response names."""
        token = await self._token(method)
        headers = {**self.platform_headers, "Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "Foundry-Features": TOOLBOX_FEATURES, "Accept-Encoding": "identity"}
        if session:
            headers["mcp-session-id"] = session
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notification:
            body["id"] = request_id = next(self.toolbox.ids)
        status, content_type, raw, opened = await self._exchange(method, "POST", self.url, headers, timeout=timeout,
                                                                 body=body)
        if status not in (200, 202, 204):
            if status == 404 and session and method not in ("initialize", "notifications/initialized"):
                # MCP Streamable HTTP: the server ended this session and ran nothing; the caller may reopen it.
                self._end(session)
                raise self._fail(method, "response_status", REFUSED, "http_status=404;session_ended",
                                 "the toolbox session ended", 403, _SessionEnded)
            code = REFUSED if status in _DEFINITE_HTTP else UNKNOWN
            problem = self._fail(method, "response_status", code, f"http_status={status}",
                        "the toolbox did not serve the request", 503 if code == UNKNOWN else 403)
            problem.service_words = _body_words(status, content_type, raw)
            raise problem
        if notification:
            return None, opened
        shape = f"http_status={status};content={_content_kind(content_type)};bytes={len(raw)}"
        message = _message(raw, content_type, request_id)
        if message is None:
            raise self._fail(method, "response_decode", UNKNOWN, shape + ";jsonrpc_invalid",
                        "the toolbox response is invalid")
        error = message.get("error")
        if error is not None:
            number = error.get("code") if isinstance(error, dict) else None
            # JSON-RPC codes are integers; anything else (even -32700.0) is no code, so never a definite refusal.
            number = number if type(number) is int else None
            definite = _CALL_NOT_RUN_RPC if method == "tools/call" else _DEFINITE_RPC
            code = REFUSED if number in definite else UNKNOWN
            reason = "rpc_code=invalid" if number is None else f"rpc_code={number}"
            needed = _connection_needed(number, error.get("message")) if isinstance(error, dict) else None
            if needed is not None:
                # Logged by code and need only: the message carries the consent links.
                self._fail(method, "rpc_error", REFUSED, f"{reason};need={needed.need}", "the toolbox needs a "
                           "connection", 403)
                raise needed
            text = error.get("message") if isinstance(error, dict) else None
            unavailable = _rpc_unavailable(number, text)
            problem = self._fail(method, "rpc_error", code, reason, "the toolbox returned an error",
                                 503 if code == UNKNOWN else 403, unavailable=unavailable)
            problem.unavailable_by_source = None if unavailable is None else _source_reasons(text)
            problem.service_words = _service_words("error" if number is None else f"error {number}",
                                                   text if isinstance(text, str) else "",
                                                   links=number != _CONSENT_RPC)
            raise problem
        result = message.get("result")
        if not isinstance(result, dict):
            raise self._fail(method, "response_decode", UNKNOWN, shape + ";result_missing", "the toolbox returned no result")
        return result, opened

    def _end(self, sent):
        """The next request opens a new session, unless another call already replaced this one."""
        if self.toolbox.session_id == sent:
            self.toolbox.ready = False

    async def initialize(self):
        """Open a new MCP session; it is shared with later requests only after the initialized notification."""
        _, session = await self._post("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                                     "clientInfo": {"name": "fa-native-toolbox", "version": "1"}},
                                      timeout=_LIST_SECONDS)
        await self._post("notifications/initialized", timeout=_LIST_SECONDS, session=session, notification=True)
        self.toolbox.session_id, self.toolbox.ready = session, True
        return session

    async def _session_post(self, method, params, *, timeout):
        """One request on the shared session: opened when needed, reopened once if the server ended it (404)."""
        box = self.toolbox
        for reopened in (False, True):
            async with box.opening():
                if not box.ready:
                    try:
                        await self.initialize()
                    except _ConnectionNeeded:
                        raise
                    except Problem as error:
                        # Nothing of this request was sent yet: a definite refusal, not an unknown outcome.
                        problem = self._fail(method, "session", REFUSED, "session_unavailable",
                                             "the toolbox session could not be opened", 403)
                        problem.service_words = getattr(error, "service_words", "")
                        raise problem from None
                session = box.session_id
            try:
                result, _ = await self._post(method, params, timeout=timeout, session=session)
                return result
            except _SessionEnded:
                # Rejected before running anything, so the same request on a new session is not a resend.
                if reopened:
                    raise
            except Problem:
                self._end(session)
                raise

    async def tools(self, *, refresh=False):
        """This toolbox version's listed tools, listed on a new session when absent or refreshed."""
        box = self.toolbox
        if refresh or box.listed is None:
            try:
                async with asyncio.timeout(_WHOLE_LIST_SECONDS):
                    async with box.opening():
                        session = await self.initialize()
                    box.listed, self.fresh = await self.list_tools(session), True
            except TimeoutError:
                raise self._fail("tools/list", "request", UNKNOWN, "listing_deadline",
                                 "the toolbox outcome is unconfirmed", 503) from None
            box.failed = None
        return box.listed

    async def list_tools(self, session=None):
        tools, cursor = [], None
        for _ in range(_MAX_LIST_PAGES):
            result, _ = await self._post("tools/list", {} if cursor is None else {"cursor": cursor},
                                         timeout=_LIST_SECONDS, session=session)
            page = result.get("tools")
            if not isinstance(page, list):
                raise self._fail("tools/list", "tool_list", UNKNOWN, "tools_not_list", "the toolbox tool list is invalid")
            tools.extend(page)
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
        raise self._fail("tools/list", "tool_list", UNKNOWN, "page_bound", "the toolbox tool list exceeds its page bound")

    async def call_tool(self, name, arguments, *, timeout):
        return await self._session_post("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)


def _message(raw: bytes, content_type: str, request_id: int) -> dict | None:
    """A plain JSON reply, or the matching JSON-RPC message of a streamable-HTTP event stream; None if neither."""
    try:
        if content_type.split(";")[0].strip().lower() == "text/event-stream":
            for event in raw.decode("utf-8").replace("\r\n", "\n").split("\n\n"):
                data = "\n".join(line[5:].lstrip() for line in event.split("\n") if line.startswith("data:"))
                if data:
                    value = json.loads(data)
                    if isinstance(value, dict) and value.get("id") == request_id:
                        return value
            return None
        value = json.loads(raw)
    except (UnicodeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("id") != request_id:
        return None
    return value

class _Calls:
    """Process-level once-per-call memory (non-durable, like the API broker's); never a resend of unknown."""

    def __init__(self):
        self.items: OrderedDict = OrderedDict()

    def claim(self, key, digest):
        remembered = self.items.get(key)
        if remembered is None:
            while len(self.items) >= MAX_REMEMBERED_CALLS:
                self.items.popitem(last=False)
            self.items[key] = (digest, None)
            return None
        if remembered[0] != digest:
            raise ToolFailure("This tool call id was already used with other arguments; do not reuse it.",
                              public_code=REFUSED)
        if isinstance(remembered[1], str) and remembered[1] not in _FAILED:
            return remembered[1]
        raise ToolFailure(TOOLBOX_FAILURE_GUIDANCE.get(
            remembered[1], "This tool call already ended without a confirmed result; do not resend it under another "
            "call."), public_code=remembered[1] or UNKNOWN)

    def settle(self, key, digest, outcome):
        self.items[key] = (digest, outcome)


_FAILED = frozenset({UNKNOWN, TOOLBOX_NOT_RUN, TOOLBOX_READ_FAILED, TOOLBOX_OUTCOME_UNKNOWN, CONNECTOR_NOT_CONNECTED,
                     CONNECTOR_RECONNECT})
_CALLS = _Calls()
# C3: (agent, conversation, toolbox) whose Connect card the owner declined. The durable record is the API's
# "consent-declined" marker (a new card is refused with NATIVE_HITL_HUMAN_DENIED); this process cache only saves a round trip.
_DECLINED: set[tuple[str, str, str]] = set()


def _relay_turn(receipt) -> bool:
    """A Teams relay turn, or the automatic continuation of one (its own RID is "resume-…")."""
    continuation = getattr(receipt, "continuation", None)
    return receipt.request_id.startswith(RELAY_PREFIX) or (
        continuation is not None and continuation.root_request_id.startswith(RELAY_PREFIX))


def _text(result: dict) -> str:
    parts = []
    for item in result.get("content") or ():
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif isinstance(item, dict) and item.get("type") == "resource":
            resource = item.get("resource")
            if isinstance(resource, dict) and isinstance(resource.get("text"), str):
                parts.append(resource["text"])
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return "\n".join(parts)


def _offered(listed, label):
    """Toolbox names are ``{label}___{tool}`` or ``{label}.{tool}``; other sources in the toolbox are ignored."""
    offered = {}
    for tool in listed:
        name = tool.get("name") if isinstance(tool, dict) else None
        for separator in ("___", "."):
            if isinstance(name, str) and name.startswith(label + separator):
                raw = name[len(label) + len(separator):]
                if raw in offered:
                    _log.warning("NATIVE_TOOLBOX_FAILED method=bind stage=tool_list code=CAPABILITY_UNAVAILABLE "
                                 "reason=duplicate_tool")
                    raise Problem(503, "CAPABILITY_UNAVAILABLE", "the toolbox offers one tool name twice",
                                  capability=label)
                offered[raw] = tool
                break
    return offered


def _schema(tool, grant):
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict) or len(json.dumps(schema).encode("utf-8")) > _MAX_SCHEMA_BYTES:
        _log.warning("NATIVE_TOOLBOX_FAILED method=bind stage=tool_schema code=CAPABILITY_SCHEMA_INVALID reason=%s",
                     "schema_missing" if not isinstance(schema, dict) else "schema_over_bound")
        raise Problem(502, "CAPABILITY_SCHEMA_INVALID", "a toolbox tool schema is missing or exceeds its bound",
                      capability=grant.entry_id)
    if schema.get("type", "object") == "object" and "properties" not in schema:
        schema = {**schema, "properties": {}}
    return schema


def _platform_headers() -> dict:
    """The original native turn's platform call context; empty outside a hosted request or task."""
    try:
        from azure.ai.agentserver.core import get_request_context
        context = get_request_context()
        return dict(context.platform_headers()) if context.call_id else {}
    except (ImportError, LookupError, RuntimeError, AttributeError):
        return {}


def _mcp_url(endpoint, name, version):
    base = f"{endpoint}/toolboxes/{quote(name, safe='')}"
    return base + ("" if version is None else f"/versions/{quote(version, safe='')}") + "/mcp?api-version=v1"


def _toolbox_url(endpoint, name):
    return f"{endpoint}/toolboxes/{quote(name, safe='')}?api-version=v1"


def _connection_code(needed) -> str:
    return CONNECTOR_RECONNECT if needed.need == "reconnect" else CONNECTOR_NOT_CONNECTED


def _approval(configured, unread, hitl) -> tuple[str, str | None]:
    """A listed tool's require_approval for this turn, and why it is not offered (None when it is)."""
    # Unset asks first (Neal 2026-12-02): a write tool whose setting was left out never runs unasked.
    approval = "always" if configured is None else configured
    if unread and approval in ("always", "never"):
        # Fail closed: another version may be promoted mid-turn behind the consumer endpoint, so every
        # call asks the owner first; without native HITL the tool is not offered this turn.
        approval = "always"
    # The toolbox never blocks tools/call: an `always` tool needs this runtime's own per-call human
    # approval (native HITL); without it, or with an unknown setting, the tool is not offered at all.
    if approval not in ("always", "never"):
        return approval, "approval_unknown"
    if approval == "always" and not hitl:
        return approval, "default_version_unread" if unread else "approval_required"
    return approval, None


def _call_failure_codes(error: Problem, read_only) -> tuple[str, str]:
    """The logged REFUSED/UNKNOWN code of a failed call, and the code the model is told."""
    code = error.body["error"]["code"]
    code = code if code in (REFUSED, UNKNOWN) else UNKNOWN
    # A read-only tool can be called again whatever happened; otherwise only a call that ran
    # nothing (REFUSED) says so, and an unknown outcome is never resent: the user decides.
    return code, (TOOLBOX_READ_FAILED if read_only else TOOLBOX_NOT_RUN if code == REFUSED else TOOLBOX_OUTCOME_UNKNOWN)


def _call_failed(key, digest, receipt, tool_call_id, code, public_code, read_only, words="") -> ToolFailure:
    _CALLS.settle(key, digest, public_code)
    _log.warning("NATIVE_TOOLBOX_CALL_FAILED agent_id=%s request_id=%s tool_call_id=%s code=%s read_only=%s",
                 receipt.agent_id, receipt.request_id, tool_call_id, code, str(read_only).lower())
    return ToolFailure(TOOLBOX_FAILURE_GUIDANCE[public_code] + words, public_code=public_code)


async def _connected(context, grant, needed, tool_call_id=None, call_digest=None):
    """C3: the owner's Connect card for this Agent's connection; True only on its one 「我連好了，繼續」."""
    receipt, entry = context.receipt, grant.toolbox
    asked = (receipt.agent_id, receipt.conversation_id, entry.toolbox)
    # No card where nobody can press it: no HITL, a non-human origin (Agent or schedule), a Teams relay turn
    # (request ids "tr-", see native_teams_relay), or a connector the owner declined in this conversation.
    if context.hitl is None or not receipt.human_origin or _relay_turn(receipt) or asked in _DECLINED:
        return False
    try:
        await context.hitl.connect(ConnectorConsent(
            call=context.hitl.consent_call(tool_call_id), need=needed.need,
            connector_id=connector_of(grant.entry_id), toolbox_name=entry.toolbox,
            server_label=entry.server_label, step="tools/list" if tool_call_id is None else "tools/call",
            original_call_digest=call_digest, consent_urls=needed.links))
    except Problem as error:
        if error.body["error"]["code"] == "NATIVE_HITL_HUMAN_DENIED":
            _DECLINED.add(asked)
        return False
    return True


async def _call_tool(context, client, grant, listed, raw, timeout, read_only, packet, fetches_secret=None):
    """One model call of a listed toolbox tool: sent at most once per call id, resent only after a Connect click."""
    arguments = packet["arguments"]
    if not isinstance(arguments, dict):
        raise ToolFailure("Tool arguments must be a JSON object.", public_code=REFUSED)
    if fetches_secret is not None and fetches_secret(arguments):
        # Also here, not only before the card: a `never` tool or a turn without HITL reaches this handler directly.
        _log.warning("NATIVE_TOOLBOX_CALL_FAILED agent_id=%s request_id=%s tool_call_id=%s code=%s read_only=%s",
                     context.receipt.agent_id, context.receipt.request_id, packet["tool_call_id"],
                     SECRET_REFUSED, str(read_only).lower())
        raise ToolFailure(native_hitl_failure_feedback(SECRET_REFUSED), public_code=SECRET_REFUSED)
    receipt, call_id = context.receipt, packet["tool_call_id"]
    key = (context.scope.sdk_session_id, receipt.request_id, call_id)
    digest = hashlib.sha256(json.dumps([grant.entry_id, raw, arguments], sort_keys=True,
                                       ensure_ascii=False).encode("utf-8")).hexdigest()
    remembered = _CALLS.claim(key, digest)
    if remembered is not None:
        return ToolOutput(remembered)
    resent = False
    while True:
        try:
            result = await client.call_tool(listed, arguments, timeout=timeout)
            break
        except _ConnectionNeeded as needed:
            if resent or not await _connected(context, grant, needed, call_id, digest):
                code = _connection_code(needed)
                raise _call_failed(key, digest, receipt, call_id, code, code, read_only) from None
            # The owner's one 「我連好了，繼續」: the same call id and arguments, sent once more.
            resent = True
        except Problem as error:
            code, public_code = _call_failure_codes(error, read_only)
            raise _call_failed(key, digest, receipt, call_id, code, public_code, read_only,
                               getattr(error, "service_words", "")) from None
    text = _text(result)
    output = McpToolResult(entry_id=grant.entry_id, entry_sha256=grant.entry_sha256, tool=raw,
                           is_error=bool(result.get("isError")), text=text[:MAX_TOOL_RESULT_CHARS],
                           truncated=len(text) > MAX_TOOL_RESULT_CHARS).model_dump_json()
    _CALLS.settle(key, digest, output)
    return ToolOutput(output)


def _report_only(context, grant, description, code, specs, schemas):
    """Bind each of the grant's tools to only report ``code``: it sends nothing and asks no approval."""
    async def report(packet):
        raise ToolFailure(TOOLBOX_FAILURE_GUIDANCE[code], public_code=code)
    for name in grant.tools:
        if context.hitl is not None:
            context.hitl.set_toolbox_approval(name, "never")
        specs.append(ToolSpec(name, description, {"type": "object", "properties": {}}, report))
        schemas[name] = McpToolResult


def _bind_unavailable(context, grant, failure, specs, schemas):
    # Its tool list could not be read: this turn runs without this toolbox (Neal 2026-10-10). Its tools stay
    # bound, as the capture and the resident SDK expect, and only report that; list_failure remembered the
    # failure for its kept version, so a turn within the backoff gets this same reason without listing.
    receipt, reason = context.receipt, failure.unavailable
    by_source = getattr(failure, "unavailable_by_source", None)
    if by_source is not None:
        # The toolbox named which sources failed: a source it did not name is left out only alongside them,
        # so it gets the neutral reason rather than theirs (stage 10-10: WebIQ's 401).
        reason = by_source.get(grant.toolbox.server_label, "source_error")
    source = _source_name(grant)
    # Several grants can share one source: the turn's record decides that it is named, and logged, once.
    if context.assembly is None or context.assembly.source_unavailable(grant.entry_id, source, reason):
        _log.warning("FA_NATIVE_TOOL_SOURCE_UNAVAILABLE agent_id=%s request_id=%s entry=%s "
                     "code=TOOLBOX_LIST_FAILED reason=%s", receipt.agent_id, receipt.request_id,
                     grant.entry_id, reason)
    _report_only(context, grant, f"Unavailable this turn: {source} could not list its tools. "
                 "Calling it only reports that.", TOOLBOX_UNAVAILABLE, specs, schemas)


def _tool_spec(context, grant, unread, client, name, raw, tool) -> ToolSpec:
    """A listed, captured tool bound for this turn with its approval registered; refused when it cannot be offered."""
    configuration = (tool.get("_meta") or {}).get("tool_configuration") or {}
    approval, refused = _approval(configuration.get("require_approval"), unread, context.hitl is not None)
    if refused is not None:
        _log.warning("NATIVE_TOOLBOX_FAILED method=bind stage=tool_list code=CAPABILITY_UNAVAILABLE "
                     "reason=%s", refused)
        raise Problem(503, "CAPABILITY_UNAVAILABLE",
                      "the toolbox default version could not be read, so its tools need per-call approval"
                      if refused == "default_version_unread" else "a captured toolbox tool requires approval",
                      capability=grant.entry_id, reason=refused)
    fetches_secret = _secret_check(grant, raw)
    if context.hitl is not None:
        context.hitl.set_toolbox_approval(name, approval)
        if fetches_secret is not None:
            context.hitl.refuse_toolbox_call(name, fetches_secret)
    entry = grant.toolbox
    timeout = _CALL_SECONDS if entry.timeout_ms is None else entry.timeout_ms / 1000
    # Decides the failure text and whether a left-out subscription is filled in, never what is allowed.
    read_only = _read_only(grant, tool)
    schema = _schema(tool, grant)
    # Not for a tool that asks first, whose card shows the call as written, nor for one that can write.
    fills_subscription = read_only and approval == "never" and "subscription" in (schema.get("properties") or {})

    async def handle(packet, listed=tool["name"]):
        if fills_subscription:
            packet = {**packet, "arguments": _with_subscription(packet["arguments"])}
        return await _call_tool(context, client, grant, listed, raw, timeout, read_only, packet, fetches_secret)

    description = tool.get("description") if isinstance(tool.get("description"), str) else name
    note = _tool_note(grant, raw, tool)
    note = "" if note is None else "\n" + note
    return ToolSpec(name, description[:MAX_TOOL_DESCRIPTION_CHARS - len(note)] + note, schema, handle)


def _bind_listed(context, grant, unread, client, raws, listed, offered, specs, schemas):
    for name in grant.tools:
        tool = offered.get(raws[name])
        if tool is None:
            # Counts only: which listed names were seen is configuration, but stays out of the log.
            _log.warning("NATIVE_TOOLBOX_FAILED method=bind stage=tool_list code=CAPABILITY_UNAVAILABLE "
                         "reason=captured_tool_missing;listed=%s;label_matches=%s",
                         len(listed), len(offered))
            raise Problem(503, "CAPABILITY_UNAVAILABLE", "the toolbox no longer offers a captured tool",
                          capability=grant.entry_id)
        specs.append(_tool_spec(context, grant, unread, client, name, raws[name], tool))
        schemas[name] = McpToolResult


def _prewarm_listing(box) -> bool:
    """A prewarm on this event loop is listing this still-unlisted version now."""
    warming = box.warming
    return (box.listed is None and warming is not None and not warming.done()
            and warming.get_loop() is asyncio.get_running_loop())


class _ToolboxTurn:
    """One turn's bind: each grant's version read, listed once per version, then its tools bound in grant order."""

    def __init__(self, provider, context):
        self.provider, self.context, self.receipt = provider, context, context.receipt
        self.endpoint = project_endpoint()
        self.platform = _platform_headers()
        self.clients, self.specs, self.schemas = {}, [], {}

    def client_for(self, name, version, toolbox=None):
        return ToolboxClient(_mcp_url(self.endpoint, name, version), self.context.model_token_provider,
                             transport=self.provider.transport, platform_headers=self.platform, toolbox=toolbox)

    async def read_default(self, name):
        try:
            return await self.client_for(name, None).default_version(_toolbox_url(self.endpoint, name))
        except Problem:
            return None

    async def list_failure(self, client):
        box, clock = client.toolbox, self.provider.clock
        # Read before any wait: a failure in its window when the turn started is still reused if the window ends
        # while the turn waits for a prewarm, so a failed slow prewarm is never followed by this turn's own listing.
        started = box.failed if box.failed is not None and clock() < box.failed[0] else None
        if _prewarm_listing(box):
            # A prewarm is listing this exact version now: wait for its list rather than listing it a second time.
            # Waited for before the backoff, so its success wins; waiting never cancels it.
            with phase_timing("native_bind_toolbox_prewarm_wait", job_id=timing_id(self.receipt.request_id)):
                await asyncio.wait((box.warming,))
        failed = box.failed
        if box.listed is None and failed is not None and (failed is started or clock() < failed[0]):
            # Still unlisted inside the backoff: this turn reuses the last failure instead of listing.
            with phase_timing("native_bind_toolbox_list_backoff", job_id=timing_id(self.receipt.request_id)):
                return failed[1]
        try:
            await client.tools()
        except Problem as error:
            self.provider.remember(box, error)
            return error
        return None

    async def relist(self, grant, cache_key, needed):
        # Before the model starts: after the owner's one click the same toolbox is listed once more.
        if not await _connected(self.context, grant, needed):
            return needed
        try:
            # A refresh never reads the backoff: the owner's click lists now.
            await self.clients[cache_key].tools(refresh=True)
        except Problem as error:
            self.provider.remember(self.clients[cache_key].toolbox, error)
            return error
        # The owner just connected: any other kept version waiting out a connection need lists on its next turn
        # (another conversation, a relay, Agent or routine turn) instead of saying "not connected".
        for box in self.provider.toolboxes.items.values():
            if box.failed is not None and isinstance(box.failed[1], _ConnectionNeeded):
                box.failed = None
        return None

    async def place(self, grants):
        """Each grant with whether its default version went unread and its version's key; one client per version."""
        # The default version can be promoted at any time and decides require_approval: read it every turn. Distinct
        # toolboxes are read, then listed, together.
        unpinned = list(dict.fromkeys(grant.toolbox.toolbox for grant in grants if grant.toolbox.version is None))
        current = dict(zip(unpinned, await asyncio.gather(*(self.read_default(name) for name in unpinned))))
        placed = []
        for grant in grants:
            entry = grant.toolbox
            version = entry.version if entry.version is not None else current[entry.toolbox]
            # Unread default: the version serving this turn's calls is unknown, so no listed setting is trusted.
            cache_key = (self.endpoint, entry.toolbox, version)
            if cache_key not in self.clients:
                # An immutable version (official toolbox versioning) keeps its list and require_approval; an unread
                # default lists the consumer endpoint for this turn only and keeps nothing for later turns.
                kept = None if version is None else self.provider.toolboxes.get(cache_key)
                self.clients[cache_key] = self.client_for(entry.toolbox, version, kept)
            placed.append((grant, version is None, cache_key))
        return placed

    async def bind(self, grants):
        placed = await self.place(grants)
        failures = dict(zip(self.clients, await asyncio.gather(
            *(self.list_failure(client) for client in self.clients.values()))))
        unconnected = {key: failure for key, failure in failures.items() if isinstance(failure, _ConnectionNeeded)}
        if unconnected:
            first = {}
            for grant, _, cache_key in placed:
                first.setdefault(cache_key, grant)
            failures.update(zip(unconnected, await asyncio.gather(
                *(self.relist(first[cache_key], cache_key, needed) for cache_key, needed in unconnected.items()))))
        for grant, unread, cache_key in placed:
            await self.bind_grant(grant, unread, cache_key, failures)
        return NativeCapabilityBinding(tools=tuple(self.specs), result_schemas=self.schemas)

    async def bind_grant(self, grant, unread, cache_key, failures):
        client, failure = self.clients[cache_key], failures[cache_key]
        prefix = grant.entry_id + "-"
        raws = {name: name[len(prefix):] if name.startswith(prefix) else None for name in grant.tools}
        if isinstance(failure, _ConnectionNeeded):
            # Still not connected: its tools only say so and send nothing; every other tool binds as usual.
            _report_only(self.context, grant, f"Not connected for this assistant: {_source_name(grant)}. Calling it "
                         "only reports that. " + CONNECT_ONLY_ON_THE_CARD, _connection_code(failure),
                         self.specs, self.schemas)
            return
        if failure is None:
            # The version's shared list, including a refresh an earlier grant on it made; no request when listed.
            listed = await client.tools()
            offered = _offered(listed, grant.toolbox.server_label)
            if not client.fresh and not set(raws.values()) <= offered.keys():
                # A version can list nothing briefly after creation (official troubleshooting); list once more.
                try:
                    listed = await client.tools(refresh=True)
                except Problem as error:
                    # Fails like a first listing would: left out, or the turn refused, by the same rule below.
                    failures[cache_key] = failure = error
                else:
                    offered = _offered(listed, grant.toolbox.server_label)
        if failure is None:
            _bind_listed(self.context, grant, unread, client, raws, listed, offered, self.specs, self.schemas)
        elif getattr(failure, "unavailable", None) is None:
            # A definite refusal is reported at its first grant, as when the grants were listed one by one.
            raise failure
        else:
            _bind_unavailable(self.context, grant, failure, self.specs, self.schemas)


class _ToolboxProvider:
    """One Hosted process's toolbox consumer: the kept version lists and their listing backoff."""

    def __init__(self, transport, clock):
        self.transport, self.clock, self.toolboxes = transport, clock, _Toolboxes()

    def remember(self, box, error):
        # Only a failure that leaves the toolbox out or asks for a connection; a definite refusal still refuses each turn
        # and drops an earlier one (e.g. the Connect card's relist was refused). This VM's own token blip is not the
        # toolbox's failure, so it is not remembered either.
        reason = getattr(error, "unavailable", None)
        degraded = isinstance(error, _ConnectionNeeded) or reason not in (None, _UNAVAILABLE_STAGES["token"])
        box.failed = (self.clock() + LIST_FAILURE_BACKOFF_SECONDS, error) if degraded else None

    async def bind(self, context, grants):
        return await _ToolboxTurn(self, context).bind(grants)

    async def warm(self, token_provider, entries):
        """Prewarm while the owner types (README#typing-prewarm): list each named version into the kept lists, as the
        official startup listing does (.NET ``AddFoundryToolboxes`` lists ``tools/list`` once at startup). It runs
        outside any turn, so it sends no call id (official: never reuse a call id across requests), registers no
        approval and calls no tool. A bind that arrives while it lists waits for it, and its success clears a remembered
        failure (README#toolbox-list-backoff). A failure is only logged and starts no backoff: a turn with nothing
        remembered lists that version itself."""
        counts = dict.fromkeys(("listed", "kept", "listing", "failed"), 0)
        with phase_timing("native_prewarm_toolbox"):
            try:
                endpoint = project_endpoint()
                outcomes = await asyncio.gather(*(self.warm_one(token_provider, entry, endpoint) for entry in entries),
                                                return_exceptions=True)
            except Problem:
                outcomes = ["failed"] * len(entries)
            for outcome in outcomes:
                counts[outcome if isinstance(outcome, str) else "failed"] += 1
                if isinstance(outcome, BaseException) and not isinstance(outcome, (Problem, asyncio.CancelledError)):
                    _log.warning("FA_NATIVE_PREWARM_FAILED exception_type=%s", type(outcome).__name__)
        # Counts only; which toolboxes were listed is configuration and stays out of the log.
        _log.warning("FA_NATIVE_PREWARM toolboxes=%s listed=%s kept=%s listing=%s failed=%s", len(entries),
                     counts["listed"], counts["kept"], counts["listing"], counts["failed"])

    async def warm_one(self, token_provider, entry, endpoint):
        version = entry.version
        if version is None:
            # Like a turn: the current default version, read now; its list is kept under that exact version.
            version = await ToolboxClient(_mcp_url(endpoint, entry.toolbox, None), token_provider,
                                          transport=self.transport).default_version(_toolbox_url(endpoint, entry.toolbox))
        box = self.toolboxes.get((endpoint, entry.toolbox, version))
        if box.listed is not None:
            return "kept"
        if box.warming is not None and not box.warming.done():
            return "listing"
        client = ToolboxClient(_mcp_url(endpoint, entry.toolbox, version), token_provider, transport=self.transport,
                               toolbox=box)
        box.warming = asyncio.ensure_future(client.tools())
        await box.warming
        return "listed"


def toolbox_provider(*, transport=None, clock=time.monotonic) -> NativeCapabilityProvider:
    """The single native consumer of captured ``mcp-toolbox`` grants; one instance per Hosted process."""
    provider = _ToolboxProvider(transport, clock)
    return NativeCapabilityProvider(accepts=lambda grant: grant.kind == "mcp-toolbox", bind=provider.bind,
                                    name="toolbox", warm=provider.warm)
