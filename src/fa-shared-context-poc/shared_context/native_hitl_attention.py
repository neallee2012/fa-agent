"""Owner-only discovery and original-turn grouping; neither a new approval authority nor a turn dispatcher."""

import base64
import binascii
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from pydantic import TypeAdapter

from .behavior_native_turn_wire import NativeRead, NativeTurnAddress, material_digest, native_turn_root
from .behavior_operations import _parse
from .errors import Problem
from .native_hitl import OPEN_CARD_PREFIX, _OpenCard, open_card_key
from .native_hitl_wire import (
    AttentionCursor, NativeHitlAttentionOrigin, NativeHitlTeamAttentionEntry, NativeHitlTeamAttentionPage,
)

log = logging.getLogger(__name__)
_CURSOR = TypeAdapter(AttentionCursor)
# An open wait was written within its TTL, and the Table server stamps every write. This margin is a generous
# allowance for the clock difference between the API host and the Table server.
CLOCK_MARGIN = timedelta(minutes=5)
# How long an API version that saves cards without an open-card row may still run after the first one that saves it.
ROLLOUT_MARGIN = timedelta(hours=1)
OPEN_CARD_END = OPEN_CARD_PREFIX[:-1] + "."  # the key right after every "hitl-open-..." row


def _since(value):
    since = datetime.fromisoformat(value)
    if since.utcoffset() != timedelta(0) or since.isoformat() != value:
        raise ValueError("discovery window is not an original UTC bound")
    return since


def _cursor(value, team, now):
    """(Table continuation, the scan's fixed bound, its kind): a "since" window over every row, an "open" start
    of the open-card rows, or neither, which resumes an unfiltered scan."""
    if value is None:
        return None, None, None
    try:
        _CURSOR.validate_python(value, strict=True)
        decoded = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
        if (set(decoded) not in ({"team", "after"}, {"team", "after", "since"}, {"team", "after", "open"})
                or decoded["team"] != team or not isinstance(decoded["after"], dict) or not decoded["after"]
                or any(not isinstance(key, str) or not isinstance(item, (str, type(None)))
                       for key, item in decoded["after"].items())):
            raise ValueError("discovery cursor has another scope")
        mode = next((key for key in ("since", "open") if key in decoded), None)
        bound = None if mode is None else _since(decoded[mode])
        # An "open" start is another API replica's now, whose clock may run slightly ahead of this one.
        if bound is not None and bound > now + CLOCK_MARGIN:
            raise ValueError("discovery window starts in the future")
        return decoded["after"], bound, mode
    except (ValueError, TypeError, KeyError, binascii.Error):
        raise Problem(422, "NATIVE_HITL_INVALID_REQUEST", "use this Team's original discovery cursor") from None


def _next_cursor(token, team, bound, mode, now):
    if token is None:
        return None
    try:
        payload = {"team": team, "after": token}
        if bound is not None:
            payload[mode] = bound.isoformat()
        value = base64.urlsafe_b64encode(json.dumps(
            payload, separators=(",", ":"), allow_nan=False).encode("utf-8")).decode("ascii").rstrip("=")
        _cursor(value, team, now)
        return _CURSOR.validate_python(value, strict=True)
    except (ValueError, TypeError, Problem):
        raise Problem(503, "NATIVE_HITL_RECORD_INVALID", "the original discovery cursor is unavailable") from None


def _window(service, now):
    """Every wait still open now was created at or after this UTC time."""
    return (now - timedelta(seconds=max(service.wait_seconds.values())) - CLOCK_MARGIN).astimezone(timezone.utc)


def _open_card(identifier, record):
    row = _parse(record.payload["data"], _OpenCard)
    if identifier != open_card_key(row.expires_at, row.card_id):
        raise Problem(502, "NATIVE_HITL_RECORD_INVALID", "an open-card row has another key")
    return row


def _open_cards_settled(service, now):
    """Whether every card that can still wait has its open-card row.

    Cards saved by an earlier API version have none. Every open-card row was written after that version began to
    hand over, so once one is older than the longest wait plus the hand-over, those cards have all expired. Any row
    will do, the lowest key is the cheapest to read; at worst it was written later and the switch comes later."""
    if not service.open_cards_settled:
        rows, _token = service.store.read_record_page(limit=1, key_range=(OPEN_CARD_PREFIX, OPEN_CARD_END))
        # Kept per process, and it stays true: cards a rolled-back version saves are not listed until they expire.
        service.open_cards_settled = bool(rows) and (
            _open_card(*rows[0]).created_at + ROLLOUT_MARGIN <= _window(service, now))
    return service.open_cards_settled


def _open_card_rows(principal, rows, since):
    """(card ID, kind) of this Team's open-card rows whose card was created at or after since (None: any)."""
    for identifier, record in rows:
        row = _open_card(identifier, record)
        if ((row.tenant_id, row.team_id) == (principal.tenant_id, principal.team)
                and (since is None or row.created_at >= since)):
            yield row.card_id, row.card_kind


def _card_rows(principal, rows):
    """(card ID, kind) of this Team's cards among every row of a window scan."""
    for identifier, record in rows:
        data = record.payload["data"]
        kind = data.get("record_kind") if data.get("kind") == "native_hitl_packed_record" else data.get("kind")
        if ((data.get("tenant_id"), data.get("team_id")) == (principal.tenant_id, principal.team)
                and kind in {"native_hitl_pending", "native_hitl_question", "native_hitl_consent"}):
            yield identifier, kind


def _scan(service, principal, *, limit, after, open_from, since):
    """One page of this Team's (card ID, kind) and its continuation.

    With open_from, open-card rows of cards that expire at or after its second (a decided card stays here until
    it expires) and were created at or after since; without, every row the Table last wrote at or after since.
    since=None drops that bound."""
    if open_from is not None:
        rows, token = service.store.read_record_page(limit=limit, continuation=after, key_range=(
            OPEN_CARD_PREFIX + open_from.strftime("%Y%m%d%H%M%S"), OPEN_CARD_END))
        return _open_card_rows(principal, rows, since), token
    rows, token = service.store.read_record_page(limit=limit, continuation=after, modified_since=since)
    return _card_rows(principal, rows), token


def owner_origin_reader(composition, principal):
    from .behavior_native_turn_api import NativeTurnGateway, configured_native_turns
    from .behavior_team_registry import resolve_agent_scope

    owner = getattr(composition, "_agent_message_owner", None) or composition
    cache = {}

    def address_scope(address):
        scope = resolve_agent_scope(owner.runtime.store, owner.config, address.agent_id)
        if (str(scope.tenant_id), scope.team_id) != (principal.tenant_id, principal.team):
            raise Problem(403, "NATIVE_STATE_SCOPE", "the original source belongs to another Team")

    def read_turn(address):
        address_scope(address)
        key = (address.agent_id, address.conversation_id, address.request_id)
        if key not in cache:
            try:
                gateway = NativeTurnGateway(owner.for_agent(address.agent_id), enabled=configured_native_turns())
                receipt, _response = gateway._reading(principal, lambda _control, client: gateway._invoke(
                    client, NativeRead(request_id=address.request_id)))
                if (receipt.agent_id, receipt.conversation_id, receipt.request_id) != key:
                    raise Problem(403, "NATIVE_STATE_SCOPE", "the source read differs from its original turn")
                cache[key] = receipt
            except Problem as error:
                cache[key] = error
        if isinstance(cache[key], Problem):
            raise cache[key]
        return cache[key]

    def origin(call):
        address = NativeTurnAddress(
            agent_id=call.agent_id, conversation_id=call.conversation_id, request_id=call.request_id)
        try:
            receipt = read_turn(address)
            root = native_turn_root(receipt)
            source = receipt.source
            sender = None if source is None else source.sender
            if source is not None:
                expected_root = material_digest({
                    "kind": "fa-native-peer-root-v1", "tenant": principal.tenant_id,
                    "team": principal.team, "origin": root.model_dump(mode="json"),
                })
                if source.recipient_agent_id != address.agent_id or source.root_id != expected_root:
                    raise Problem(403, "NATIVE_STATE_SCOPE", "the saved relay source differs from its original root")
                if native_turn_root(read_turn(sender)) != root:
                    raise Problem(403, "NATIVE_STATE_SCOPE", "the sender does not share this original root")
            original_root = read_turn(root)
            if native_turn_root(original_root) != root:
                raise Problem(403, "NATIVE_STATE_SCOPE", "the root does not identify its original request")
            return NativeHitlAttentionOrigin(state="verified", root=root, sender=sender)
        except Problem:
            log.warning("NATIVE_HITL_ORIGIN_UNAVAILABLE reason=original_source_unconfirmed")
            return NativeHitlAttentionOrigin()

    return origin


def attention_call(item):
    """The original tool call an attention item (approval, question or Connect card) waits in."""
    return (item.approval if item.type == "approval_required" else
            item.question if item.type == "question_required" else item.consent).call


def _owner_ask(item):
    return item.type == "question_required" and item.wait == "detached"


def read_team_attention(service, principal, *, cursor=None, limit=20, resolve_origin):
    service._authorize(principal, owner=True)
    if type(limit) is not int or not 1 <= limit <= 20:
        raise Problem(422, "NATIVE_HITL_INVALID_REQUEST", "Team attention requires a bounded page")
    now = service._now()
    after, bound, mode = _cursor(cursor, principal.team, now)
    if cursor is None:
        # Older rows are past every wait created under the longest TTL; continuation pages keep the same scan.
        mode, bound = ("open", now) if _open_cards_settled(service, now) else ("since", _window(service, now))
    cards, token = _scan(service, principal, limit=limit, after=after, open_from=bound if mode == "open" else None,
                         since=None if mode == "open" else bound)
    entries = []
    for identifier, kind in cards:
        try:
            view = (service.read_question if kind == "native_hitl_question" else
                    service.read_consent if kind == "native_hitl_consent" else service.read)(principal, identifier)
            item = view.attention
            if item is None:
                continue
            call = attention_call(item)
            scope = service.resolve_agent(call.agent_id)
        except Problem as error:
            if error.status >= 500 or error.body["error"]["code"] in {"BEHAVIOR_CONFLICT", "NATIVE_HITL_SCOPE_DENIED"}:
                # An outage or a racing write is not a shorter page; nor is a saved card naming another Team
                # inside this Team's partition (read/read_question/read_consent, owner principal).
                raise
            # One card that cannot be shown (retired Agent, invalid record) is left out; the rest stay listed.
            log.warning("NATIVE_HITL_ATTENTION_ITEM_SKIPPED code=%s", error.body["error"]["code"])
            continue
        if (str(scope.tenant_id), scope.team_id) != (principal.tenant_id, principal.team):
            # Outside the skip: a card of another Team in this Team's partition fails the page, never a shorter list.
            raise Problem(403, "NATIVE_HITL_SCOPE_DENIED", "this pending call belongs to another Agent Team")
        # The API asked it itself (``ask_owner``); reading its turn would wake the VM at every refresh while it waits.
        origin = (NativeHitlAttentionOrigin(state="verified", root=NativeTurnAddress(
            agent_id=call.agent_id, conversation_id=call.conversation_id, request_id=call.request_id))
            if _owner_ask(item) else resolve_origin(call))
        if service._now() < item.expires_at:
            entries.append(NativeHitlTeamAttentionEntry(item=item, origin=origin))
    service._authorize(principal, owner=True)
    return NativeHitlTeamAttentionPage(
        team_id=principal.team, items=tuple(entries), next_cursor=_next_cursor(token, principal.team, bound, mode, now),
        observed_at=service._now())


def turn_ahead(service, gateway, principal, original):
    """``(item, turn)``: what the turn that ``original`` waits behind asks the owner, and that turn's receipt; Nones
    when no such turn asks anything. A VM runs one turn at a time, so an ``accepted`` turn waits for the live one of its
    Hosted session."""
    if original.status != "accepted":
        return None, None
    cursor = None
    while True:
        # Every page: decided cards keep their rows until they expire, and the owner's own, which wait longest, are last.
        page = read_team_attention(
            service, principal, cursor=cursor, resolve_origin=lambda call: NativeHitlAttentionOrigin())
        for entry in page.items:
            call = attention_call(entry.item)
            if call.agent_id != original.agent_id or call.request_id == original.request_id:
                continue
            if _owner_ask(entry.item) or entry.item.type == "approval_required" and (
                    service.read(principal, entry.item.approval.pending_id).pending.command.wait == "detached"):
                continue  # no turn waits on it (ADR-0028 step 2, ADR-0029)
            try:
                turn, _ = gateway.read(principal, NativeRead(request_id=call.request_id))
            except Problem as error:
                if error.status >= 500:
                    raise
                continue  # no turn to wait behind is readable there
            if turn.hosted_session_id == original.hosted_session_id and turn.status in {"accepted", "started"}:
                return entry.item, turn
        cursor = page.next_cursor
        if cursor is None:
            return None, None


def approval_code(pending_id):
    """Six digits derived from one approval card's ID: the handle a person types back (Teams relay), not a secret."""
    return "%06d" % (int(hashlib.sha256(pending_id.encode("utf-8")).hexdigest(), 16) % 1_000_000)


def find_approval_ids(service, principal, code):
    """IDs of this Team's approval cards, decided or not, inside the longest wait window whose code matches.

    A read-only scan like Team attention, but it keeps decided cards so a repeated command can read its own result."""
    service._authorize(principal)
    now = service._now()
    since = _window(service, now)
    # A card created at or after since also expires after it.
    open_from = since if _open_cards_settled(service, now) else None
    matches, after = [], None
    while True:
        cards, after = _scan(service, principal, limit=20, after=after, open_from=open_from, since=since)
        matches.extend(identifier for identifier, kind in cards
                       if kind == "native_hitl_pending" and approval_code(identifier) == code)
        if after is None:
            return matches
