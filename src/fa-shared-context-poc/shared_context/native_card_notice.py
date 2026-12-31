"""ADR-0020 sections 1 and 5: the Hosted turn waiting on a background approval card reports it once the card has waited
60 s. The API checks the card against its own records, claims the card's one ``CardNotice`` row and answers 202.

Installed only with ``FA_NATIVE_HITL_CARD_NOTICE=1`` (default off). After the 202 the API wakes the Agent's notify relay
(``FA_TEAMS_NOTIFY_RELAYS``) through its ``invocations`` endpoint, which sends one message to the owner's personal chat.
An Agent without a registered relay, or an owner without a ``TeamsReach`` row, ends ``gave_up`` with ``no_reference``.

``CardNotice`` lives in the Team data Table partition ``TeamsPending`` uses, never on the HITL control guard row, so a
report cannot conflict with a decision on the same card. It is created once and changed only by ETag compare-and-swap.

ADR-0028 step 2: a detached card's turn ends without waiting, so no Hosted reports it. The API claims its notice itself
right after ``/pending`` saves the card (``announce``), at once rather than after 60 s; the same one row means a card
reused by a retry, or a resent create, sends nothing more. A card whose notice alone would not show it in full is
refused before it exists (``refuse_unshown``).
"""

import hashlib
import json
import logging
import os
import ssl
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field, JsonValue, model_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _log_request_failure, _principal_dependency, _response
from .behavior_foundry import FOUNDRY_TOKEN_SCOPE
from .behavior_operations import _parse
from .behavior_wire import Digest, Identifier, WireModel
from .errors import Problem
from .native_alert_watch import TAIPEI_TIME
from .native_hitl import OPEN_CARD_PREFIX
from .native_hitl_attention import _open_card, approval_code
from .native_hitl_wire import (
    CARD_NOTICE_ENV, CARD_NOTICE_PATH, NATIVE_HITL_ERRORS, NATIVE_HITL_PREFIX, PURPOSE_CHARS, QuestionText,
    card_notice_enabled,
)
from .native_teams_reach import NOTIFY_RELAYS_ENV, TeamsReach, notify_relays, reach_key
from .native_teams_relay import (
    CHAT_PARTITION, NOTICE_WAITS, RelayStep, relay_step, shown_arguments, teams_relay_agents, visible, why_lines,
)
from .slack_api import SlackApi
from .slack_setup import KEY_ENV

# Neal 2026-12-03 21:00: a background card waits this long before Teams hears of it.
WAITED = timedelta(seconds=60)
# A claim with no outcome after this long may be taken again by the next report.
LEASE = timedelta(seconds=120)
# Less time than this before the card expires: the owner could not act on a notice.
LAST_MINUTE = timedelta(seconds=60)
MAX_ATTEMPTS = 3
CAS_ATTEMPTS = 4
# ADR-0020 section 5 step 4: cards of the same Agent created this close to the reported one share its message.
MERGE_WINDOW = timedelta(seconds=60)
# ADR-0020 section 3: at most this many cards carry a code; the whole message stays within the relay's UTF-16 bound.
MAX_SHOWN = 5
NOTICE_BYTES = 24_000
# The relay renders the same fields in its own words; this much room per message and per card covers its wording.
MESSAGE_ALLOWANCE, CARD_ALLOWANCE = 512, 256
# The relay call's per-phase limits; together they bound one call. A claim sends only while this much of its lease is
# left, so a call still in flight never overlaps the next claim of the same card.
# read > the relay's own 60 s send bound, so the API sees the relay's answer; connect+write+read (85 s) < the budget,
# so a call started with RELAY_BUDGET of lease left ends before another attempt can claim the card.
RELAY_TIMEOUT = httpx.Timeout(connect=10, write=10, read=65, pool=10)
RELAY_BUDGET = timedelta(seconds=90)
WORKBENCH_URL_ENV = "FA_WORKBENCH_URL"
_LOST = frozenset({"ETAG_CONFLICT", "ALREADY_EXISTS"})
log = logging.getLogger(__name__)

Reason = Literal["no_reference", "blocked", "expired", "failed"]


class CardNotice(WireModel):
    """One row per card (ADR-0020 section 5). ``relay_oid``, ``shown`` and ``sent_at`` exist only once sent."""

    kind: Literal["fa_card_notice"] = "fa_card_notice"
    pending_id: Digest
    agent_id: Identifier
    state: Literal["sending", "sent", "gave_up"]
    attempts: Annotated[int, Field(ge=0, le=MAX_ATTEMPTS)]
    lease_at: datetime | None = None
    relay_oid: Annotated[str, Field(max_length=64)] | None = None
    shown: bool | None = None
    sent_at: datetime | None = None
    reason: Reason | None = None

    @model_validator(mode="after")
    def one_state(self):
        sent = self.state == "sent"
        if ((self.lease_at is not None) != (self.state == "sending") or (self.reason is not None) != (self.state == "gave_up")
                or any((value is not None) != sent for value in (self.relay_oid, self.shown, self.sent_at))
                or self.state != "gave_up" and self.attempts == 0):
            raise ValueError("a card notice keeps only the fields of its state")
        return self


class NoticeMessage(WireModel):
    """The Teams message a sent notice's card is on, so the API can have it changed once the card is decided somewhere
    else or expires (``native_card_update``). A row of its own: an API from before it refuses a ``CardNotice`` with
    more fields."""

    kind: Literal["fa_card_notice_message"] = "fa_card_notice_message"
    pending_id: Digest  # the question's ID on a question's row
    agent_id: Identifier
    message: Annotated[str, Field(min_length=1, max_length=1024)]
    state: Literal["open", "done", "gave_up"] = "open"
    # A question as its card shows it, after the name of its work (``native_question_notice``); None for a step's card.
    question: QuestionText | None = Field(default=None, exclude_if=lambda value: value is None)


class CardNoticeReport(WireModel):
    pending_id: Digest


class CardNoticeReply(WireModel):
    state: Literal["not_yet", "sending", "sent", "gave_up"]
    reason: Reason | None = Field(default=None, exclude_if=lambda value: value is None)


def notice_key(pending_id):
    """``hn-`` + 40 hex: one per card, no time in it, so a resent report never names another row."""
    return "hn-" + hashlib.sha256(pending_id.encode("utf-8")).hexdigest()[:40]


def message_key(pending_id):
    return "hm-" + hashlib.sha256(pending_id.encode("utf-8")).hexdigest()[:40]


def keep_message(hitl, records, saved, card_id, agent_id, message, question=None):
    """Where Teams has the card of ``saved``, for ``native_card_update``. Best effort: without it a card stays as it was
    sent, and a press of it still says what became of it."""
    try:
        row = NoticeMessage(pending_id=card_id, agent_id=agent_id, message=message, question=question)
        records.create(CHAT_PARTITION.format(tenant=saved.tenant_id, team=saved.team_id), message_key(card_id),
                       row.model_dump(mode="json"))
        if hitl.card_updates is not None:  # decided or answered while the relay was still sending it
            hitl.card_updates.changed(card_id, question=question is not None)
    except Exception as error:  # the type only: a validation error's text would quote what the relay sent
        log.warning("FA_CARD_MESSAGE_UNSAVED error=%s", type(error).__name__)


class NoticeCard(RelayStep):
    """One card as the relay shows it: the code the owner types back and the card's full content."""

    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    minutes_left: Annotated[int, Field(ge=1)]


class RelayCardNotice(WireModel):
    """The ``invocations`` body: structured fields only, the relay words the message itself (ADR-0020 section 1)."""

    kind: Literal["card_notice"] = "card_notice"
    reference: dict[str, JsonValue]
    cards: Annotated[tuple[NoticeCard, ...], Field(max_length=MAX_SHOWN)]
    more: Annotated[int, Field(ge=0)]
    workbench_url: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RelayOutcome(WireModel):
    # Only ``state`` decides; a reply that also names, say, Teams' subCode is still that state.
    model_config = ConfigDict(**{**WireModel.model_config, "extra": "ignore"})
    state: Literal["sent", "blocked", "failed"]
    # Teams' ID of each card's message, in the order the notice has the cards; read leniently (``NoticeMessage``
    # checks one), since a message was sent whatever this holds. An older relay gives none.
    messages: JsonValue = None


# The relay's wording (src/fa-teams-relay/main.py, NOTICE_* and ``visible``), copied so the API measures the exact
# text the relay will send; tests/shared_context/test_native_card_notice_send.py pins the two copies together.
NOTICE_HEAD = "助理有 {count} 步在等你批准。"
NOTICE_CARD = "{index}. {step}\n{until} 前有效。請按下面的「允許」或「拒絕」；按鈕沒出現時，請到工作台處理。"
NOTICE_STEP = "工具：{tool}\n目標：{target}\n參數：{arguments}"
NOTICE_MORE = "另外 {more} 步放不進這則訊息，請到工作台處理。"
NOTICE_WORKBENCH = "也可以到工作台處理：{url}"
NOTICE_WORKBENCH_NO_URL = "也可以到工作台處理。"


def step_json(card):
    """The relay's ``step_json``."""
    return "\n".join([*why_lines(card.explanation), NOTICE_STEP.format(
        tool=visible(card.tool), target=visible(card.target), arguments=visible(shown_arguments(card)))])


def notice_text(cards, more, workbench_url):
    """The shortest text the relay sends for these fields, its last resort (ADR-0020 section 3 「看得見」)."""
    blocks = [NOTICE_HEAD.format(count=len(cards) + more)]
    blocks += [NOTICE_CARD.format(index=index, step=step_json(card), until=TAIPEI_TIME)
               for index, card in enumerate(cards, 1)]
    if more:
        blocks.append(NOTICE_MORE.format(more=more))
    blocks.append(NOTICE_WORKBENCH.format(url=workbench_url) if workbench_url else NOTICE_WORKBENCH_NO_URL)
    return "\n\n".join(blocks)


def notice_size(cards, more, workbench_url):
    """UTF-16 bytes of the measured wording plus the room left for the relay's own."""
    return (len(notice_text(cards, more, workbench_url).encode("utf-16-le")) + MESSAGE_ALLOWANCE
            + CARD_ALLOWANCE * len(cards))


def fit(cards, workbench_url):
    """Of ``{card ID: card}``, the ones shown with their codes, in order: each that still fits, at most ``MAX_SHOWN``.
    The rest are counted in ``more`` and sent to the workbench."""
    shown = {}
    for pid, card in cards.items():
        more = len(cards) - len(shown) - 1
        if len(shown) < MAX_SHOWN and notice_size([*shown.values(), card], more, workbench_url) <= NOTICE_BYTES:
            shown[pid] = card
    return shown


def workbench_url(environ, *, local=False):
    """``FA_WORKBENCH_URL``: None when unset (the notice then says to open the workbench); fails startup unless https, or
    http on the owner's own machine. That one is None too without ``local``: the Teams relay takes only https links."""
    raw = environ.get(WORKBENCH_URL_ENV, "")
    if raw == "":
        return None
    url = urlsplit(raw)
    own = url.scheme == "http" and url.hostname == "127.0.0.1"
    if (not (raw.startswith("https://") or own) or not url.hostname or url.username or url.password or url.query or url.fragment
            or len(raw) > 512 or any(character.isspace() for character in raw)):
        raise ValueError(WORKBENCH_URL_ENV + " must be an https (or http://127.0.0.1) URL without credentials, query or fragment")
    return None if own and not local else raw


def owner_reference(hitl, records, principal, relay, agent_id):
    """The owner's stored personal-chat address for this relay, or None before the owner wrote to it."""
    owner = hitl.resolve_agent(agent_id).human_oid
    reach = TeamsReach(records, CHAT_PARTITION.format(tenant=principal.tenant_id, team=principal.team), agent_id,
                       reach_key(relay.relay_oid, agent_id, owner))
    stored, _ = reach.load()
    return None if stored is None else stored["reference"]


class NotifyRelayClient:
    """Wakes a notify relay's ``invocations`` as the API managed identity, with the token scope API already uses for
    Hosted invocations (``behavior_foundry``)."""

    def __init__(self, credential, transport=None):
        self.credential, self.transport = credential, transport

    def token(self, *, label="FA_CARD_NOTICE_RELAY"):
        """A bearer token, or None (logged under ``label``) when the identity gives none: the outcome is then
        unknown."""
        try:
            token = self.credential.get_token(FOUNDRY_TOKEN_SCOPE).token
        except Exception:
            token = None
        if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
            log.warning("%s outcome=credential_unavailable", label)
            return None
        return token

    def send(self, url, body: WireModel, token, **options):
        """The relay's ``state`` for ``body``; None when the outcome is unknown, so the claim waits for its lease."""
        outcome = self.ask(url, body, token, **options)
        return None if outcome is None else outcome.state

    def ask(self, url, body: WireModel, token, *, label="FA_CARD_NOTICE_RELAY", older=lambda: None):
        """The relay's ``RelayOutcome`` for ``body``, or None when it is unknown. ``label`` names the flow in the log line
        of each call. ``older()``: the body for a relay from before a field of ``body``, or None. Such a relay answers
        422 before it sends anything, so the one more call never shows a message twice."""
        status, outcome = self._post(url, body, token, label)
        if status == 422 and (body := older()) is not None:
            _, outcome = self._post(url, body, token, label)
        return outcome

    def _post(self, url, body, token, label):
        """``(HTTP status, RelayOutcome)``, each None when unknown."""
        transport = self.transport or httpx.HTTPTransport(retries=0, verify=ssl.create_default_context())
        try:
            with httpx.Client(transport=transport, timeout=RELAY_TIMEOUT, follow_redirects=False,
                              trust_env=False) as http:
                response = http.post(url, params={"api-version": "v1"}, content=body.model_dump_json(), headers={
                    "Authorization": "Bearer " + token, "Content-Type": "application/json",
                    "Accept": "application/json"})
        except httpx.HTTPError as error:
            log.warning("%s outcome=unknown error=%s", label, type(error).__name__)
            return None, None
        try:
            outcome = RelayOutcome.model_validate_json(response.content) if response.status_code == 200 else None
        except ValueError:
            outcome = None
        log.warning("%s status=%d state=%s", label, response.status_code, None if outcome is None else outcome.state)
        return response.status_code, outcome


def notice_channels(environ, composition, records, credential=None, relay_transport=None):
    """``(relays, sender)``: where each Agent's unprompted messages go and what sends them, Teams or Slack; empty and
    None when neither is set."""
    relays, sender = notify_relays(environ, teams_relay_agents(environ)), None
    if relays:
        credential = credential or getattr(composition, "credential", None)
        if credential is None:
            raise ValueError(NOTIFY_RELAYS_ENV + " requires the API managed identity")
        sender = NotifyRelayClient(credential, relay_transport)
    if environ.get(KEY_ENV):
        from .slack_notice import NoticeRelays, NoticeSender
        relays = NoticeRelays(composition, records, environ, relays)
        sender = NoticeSender(relays, sender, SlackApi(relays.links.bot_token, relay_transport))
    return relays, sender


class CardNotices:
    def __init__(self, hitl, records, *, relays=None, sender=None, workbench=None):
        self.hitl, self.records = hitl, records
        self.relays, self.sender, self.workbench = relays or {}, sender, workbench

    def step(self, pending, shape, fits=lambda step: True, **fields):
        """``relay_step``; a detached card's purpose starts with the alert it is for, since cards of several can wait at
        once. Without it when that is unknown or not ``fits``: the card matters more than its name."""
        command = pending.command
        step = relay_step(command, shape, **fields)
        if command.wait != "detached" or command.explanation is None or self.hitl.detached_executor is None:
            return step
        try:
            purpose = self.hitl.detached_executor.named(pending.pending_id) + command.explanation.purpose
        except Exception as error:
            log.warning("FA_CARD_NOTICE_UNNAMED code=%s", type(error).__name__)
            return step
        named = step.model_copy(update={"explanation": command.explanation.model_copy(update={"purpose": purpose})})
        return named if len(purpose) <= PURPOSE_CHARS and fits(named) else step

    def _waiting(self, principal, pid):
        """The card's readback while it still waits for the owner; the Agent's own card only (``read`` checks it)."""
        view = self.hitl.read(principal, pid)
        if view.pending.command.wait not in NOTICE_WAITS:
            raise Problem(409, "CARD_NOTICE_NOT_BACKGROUND", "only a background or detached approval card is announced")
        if view.expired:
            raise Problem(410, "NATIVE_HITL_EXPIRED", "the original waiting window has expired")
        if view.attention is None:
            raise Problem(409, "NATIVE_HITL_STATE_CONFLICT", "the card no longer waits for the owner")
        return view

    def _load(self, principal, pid):
        partition = CHAT_PARTITION.format(tenant=principal.tenant_id, team=principal.team)
        try:
            record = self.records.get(partition, notice_key(pid))
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None
        notice = _parse(record.payload, CardNotice)
        if notice.pending_id != pid:
            raise Problem(502, "CARD_NOTICE_INVALID", "the stored card notice does not match its key")
        return notice, record.etag

    def _save(self, principal, notice, etag):
        partition = CHAT_PARTITION.format(tenant=principal.tenant_id, team=principal.team)
        payload = notice.model_dump(mode="json")
        if etag is None:
            self.records.create(partition, notice_key(notice.pending_id), payload)
        else:
            self.records.replace(partition, notice_key(notice.pending_id), payload, etag)

    def report(self, principal, pid):
        """ADR-0020 section 5 steps 1-3: (reply, the attempt this call claimed or 0)."""
        self.hitl._authorize(principal, write=True)
        if principal.kind != "agent":
            raise Problem(403, "NATIVE_HITL_AGENT_ONLY", "only the Agent waiting on the card reports it")
        view = self._waiting(principal, pid)
        now = view.observed_at
        # A detached card's turn is already ending: nobody would report it again after the wait.
        if view.pending.command.wait == "background" and now - view.pending.created_at < WAITED:
            return CardNoticeReply(state="not_yet"), 0
        left = view.pending.expires_at - now
        agent_id = view.pending.command.action.call.agent_id
        for _ in range(CAS_ATTEMPTS):
            notice, etag = self._load(principal, pid)
            if notice is not None and (notice.state != "sending" or now - notice.lease_at < LEASE):
                return CardNoticeReply(state=notice.state, reason=notice.reason), 0
            attempts = 0 if notice is None else notice.attempts
            if left < LAST_MINUTE or attempts >= MAX_ATTEMPTS:
                claimed = CardNotice(pending_id=pid, agent_id=agent_id, state="gave_up", attempts=attempts,
                                     reason="expired" if left < LAST_MINUTE else "failed")
            else:
                claimed = CardNotice(pending_id=pid, agent_id=agent_id, state="sending", attempts=attempts + 1,
                                     lease_at=now)
            try:
                self._save(principal, claimed, etag)
            except Problem as error:
                if error.body["error"]["code"] not in _LOST:
                    raise
                continue
            attempt = claimed.attempts if claimed.state == "sending" else 0
            return CardNoticeReply(state=claimed.state, reason=claimed.reason), attempt
        raise Problem(503, "CARD_NOTICE_BUSY", "the card notice kept changing; report the same card again")

    def _settle(self, principal, pid, attempt, **outcome):
        """Only the claim that is still current settles the row: a later claim after this one's lease ran out owns it."""
        for _ in range(CAS_ATTEMPTS):
            notice, etag = self._load(principal, pid)
            if notice is None or notice.state != "sending" or notice.attempts != attempt:
                return None
            try:
                self._save(principal, CardNotice(pending_id=pid, agent_id=notice.agent_id, attempts=attempt, **outcome),
                           etag)
            except Problem as error:
                if error.body["error"]["code"] not in _LOST:
                    raise
                continue
            return notice.agent_id
        return None

    def _give_up(self, principal, pid, attempt, reason):
        agent_id = self._settle(principal, pid, attempt, state="gave_up", reason=reason)
        if agent_id is not None:
            log.warning("FA_CARD_NOTICE_GAVE_UP agent_id=%s reason=%s", agent_id, reason)

    def _still_ours(self, principal, pid, attempt, *, renew=False):
        """Right before the relay call: this claim is still the current one and its lease outlasts the call. ``renew``:
        the lease starts again instead, after a call that sent nothing: one that waited for the relay to start leaves
        too little, and nobody reports a detached card again."""
        notice, etag = self._load(principal, pid)
        now = self.hitl._now()
        if (notice is None or notice.state != "sending" or notice.attempts != attempt
                or not renew and now - notice.lease_at > LEASE - RELAY_BUDGET):
            log.warning("FA_CARD_NOTICE_LEASE_SPENT attempt=%d", attempt)
            return False
        if renew:
            self._save(principal, notice.model_copy(update={"lease_at": now}), etag)
        return True

    def _merge(self, principal, trigger, now):
        """ADR-0020 section 5 step 4: the Agent's other background cards that have waited 60 s, have a minute left,
        were created within 60 s of the reported one and have no ``CardNotice``; each is claimed create-only as its
        first attempt. One read of the open-card rows when the event arrives, never a scan on a clock."""
        created = trigger.pending.created_at
        # A card of this Agent that qualifies expires no later than its latest creation plus the background wait.
        latest = min(now - WAITED, created + MERGE_WINDOW) + timedelta(seconds=self.hitl.wait_seconds["background"])
        start, end = (OPEN_CARD_PREFIX + moment.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")
                      for moment in (now + LAST_MINUTE, latest + timedelta(seconds=1)))
        merged, after = [], None
        while start < end:
            rows, after = self.hitl.store.read_record_page(limit=20, continuation=after, key_range=(start, end))
            for identifier, record in rows:
                row = _open_card(identifier, record)
                if ((row.tenant_id, row.team_id) != (principal.tenant_id, principal.team)
                        or row.card_kind != "native_hitl_pending" or row.card_id == trigger.pending.pending_id
                        or abs(row.created_at - created) > MERGE_WINDOW or now - row.created_at < WAITED):
                    continue
                view = self._companion(principal, row.card_id, now)
                if view is not None:
                    merged.append(view)
            if after is None:
                break
        return sorted(merged, key=lambda view: (view.pending.created_at, view.pending.pending_id))

    def _companion(self, principal, pid, now):
        try:
            # Read as the reporting Agent: another Agent's card is a 403 here, never part of this notice.
            view = self.hitl.read(principal, pid)
            if (view.pending.command.wait != "background" or view.attention is None
                    or view.pending.expires_at - now < LAST_MINUTE):
                return None
            self._save(principal, CardNotice(pending_id=pid, agent_id=view.pending.command.action.call.agent_id,
                                             state="sending", attempts=1, lease_at=now), None)
        except Problem as error:
            # Another Agent's card, one claimed meanwhile (ALREADY_EXISTS) or one unreadable: not in this notice.
            if error.body["error"]["code"] not in {"NATIVE_HITL_SCOPE_DENIED", "ALREADY_EXISTS"}:
                log.warning("FA_CARD_NOTICE_MERGE_SKIPPED code=%s", error.body["error"]["code"])
            return None
        return view

    def deliver(self, principal, pid, attempt):
        """After the 202 (ADR-0020 section 5 steps 4-8): re-read the card, find the relay and the owner's address,
        merge, wake the relay, and settle on its answer. ``sent`` with the precomputed ``shown`` only once the relay
        confirms; ``blocked`` is final; any other answer, a timeout or an unknown outcome leaves the claim to its lease.
        """
        try:
            try:
                view = self._waiting(principal, pid)
            except Problem as error:
                if error.status not in {409, 410}:
                    raise
                self._give_up(principal, pid, attempt, "expired")
                return
            agent_id = view.pending.command.action.call.agent_id
            relay = self.relays.get(agent_id)
            reference = None if relay is None else owner_reference(self.hitl, self.records, principal, relay, agent_id)
            if reference is None:
                self._give_up(principal, pid, attempt, "no_reference")
                return
            now = view.observed_at
            if view.pending.expires_at - now < LAST_MINUTE:
                self._give_up(principal, pid, attempt, "expired")
                return
            token = self.sender.token()
            if token is None:
                return
            # Before merging: a stale claim must not create claims on other cards it will never send.
            if not self._still_ours(principal, pid, attempt):
                return
            # The merge scan is bounded by the background wait; a detached card is announced on its own, at once.
            views = [view, *(self._merge(principal, view, now) if view.pending.command.wait == "background" else ())]
            claims = {item.pending.pending_id: attempt if item is view else 1 for item in views}
            cards = {item.pending.pending_id: self.step(
                item.pending, NoticeCard, lambda card: fit({"card": card}, self.workbench),
                code=approval_code(item.pending.pending_id),
                minutes_left=int((item.pending.expires_at - now).total_seconds() // 60)) for item in views}
            shown = fit(cards, self.workbench)
            notice = RelayCardNotice(reference=reference, cards=tuple(shown.values()), more=len(cards) - len(shown),
                                     workbench_url=self.workbench)
            if not self._still_ours(principal, pid, attempt):
                return

            def older():
                """``notice`` for a relay from before ``subject`` and ``explanation``."""
                plain = tuple(card.model_copy(update={"subject": None, "explanation": None}) for card in notice.cards)
                if plain == notice.cards or not self._still_ours(principal, pid, attempt, renew=True):
                    return None
                return notice.model_copy(update={"cards": plain})

            outcome = self.sender.ask(relay.invocations_url, notice, token, older=older)
            state = None if outcome is None else outcome.state
            log.warning("FA_CARD_NOTICE_WOKE agent_id=%s cards=%d shown=%d state=%s", agent_id, len(cards),
                        len(shown), state)
            for card_id, claim in claims.items():
                # One row failing to settle must not leave the others sending: their lease would send them again.
                try:
                    if state == "sent":
                        self._settle(principal, card_id, claim, state="sent", relay_oid=relay.relay_oid,
                                     shown=card_id in shown, sent_at=self.hitl._now())
                    elif state == "blocked":
                        self._give_up(principal, card_id, claim, "blocked")
                except Problem as error:
                    log.warning("FA_CARD_NOTICE_UNSETTLED code=%s", error.body["error"]["code"])
            if state == "sent" and isinstance(outcome.messages, list):
                for item, message in zip((item for item in views if item.pending.pending_id in shown), outcome.messages):
                    keep_message(self.hitl, self.records, item.pending, item.pending.pending_id, agent_id, message)
        except Problem as error:
            # The row stays sending; its lease lets the waiting Hosted's next report claim it again.
            log.warning("FA_CARD_NOTICE_UNSETTLED code=%s", error.body["error"]["code"])
        except Exception as error:  # the type only: a validation error's text would quote the card's arguments
            log.warning("FA_CARD_NOTICE_UNSETTLED code=%s", type(error).__name__)

    def announce(self, principal, pid):
        """ADR-0028 step 2: claim and send a detached card's notice right after ``/pending`` saved it, or its
        reconcile read it back. Never raises: the card is already saved and stays in the workbench's attention list
        whatever happens here."""
        try:
            _, attempt = self.report(principal, pid)
        except Problem as error:
            log.warning("FA_CARD_NOTICE_UNSETTLED code=%s", error.body["error"]["code"])
            return
        except Exception as error:  # the type only, as in deliver
            log.warning("FA_CARD_NOTICE_UNSETTLED code=%s", type(error).__name__)
            return
        if attempt:
            self.deliver(principal, pid, attempt)

    def refuse_unshown(self, command):
        """ADR-0028 step 2: before a detached card exists, refuse one whose notice alone would not show it with its
        code, by the same ``fit`` its notice uses."""
        card = relay_step(command, NoticeCard, code="000000", minutes_left=1)
        if not fit({"card": card}, self.workbench):
            raise Problem(413, "NATIVE_HITL_CARD_TOO_LARGE", "the card's notice would not show its full arguments")


def install_card_notice_routes(app, composition, *, environ=None, records=None, credential=None, relay_transport=None):
    environ = os.environ if environ is None else environ
    if not card_notice_enabled(environ):
        return
    hitl = getattr(app.state, "native_hitl", None)
    if records is None and getattr(app.state, "team_data", None) is not None:
        records = app.state.team_data.records
    if hitl is None or records is None:
        raise ValueError(CARD_NOTICE_ENV + " requires FA_NATIVE_HITL_ENABLED=1 and the Team data Table")
    relays, sender = notice_channels(environ, composition, records, credential, relay_transport)
    service = CardNotices(hitl, records, relays=relays, sender=sender, workbench=workbench_url(environ))
    # native_hitl_api's /pending, installed earlier, finds it here when a detached card is created.
    app.state.card_notices = service
    if relays:
        from .native_card_update import CardUpdates
        # On the composition for the registered Agents' apps, whose own HITL services take it from there.
        hitl.card_updates = composition.card_updates = CardUpdates(service)
    identity = _principal_dependency(composition.verifier)

    @app.post(NATIVE_HITL_PREFIX + CARD_NOTICE_PATH)
    async def report(request: Request, principal=Depends(identity)):
        command = await _body(request, CardNoticeReport)
        try:
            reply, attempt = await run_in_threadpool(service.report, principal, command.pending_id)
        except Problem as error:
            code = error.body["error"]["code"]
            if code not in NATIVE_HITL_ERRORS and not code.startswith("CARD_NOTICE_"):
                raise
            _log_request_failure(request, code)
            return JSONResponse(status_code=error.status, headers={"Cache-Control": "no-store"}, content={"error": {
                "code": code, "message": "The card was not reported; its wait is unchanged.", "automatic_retry": False}})
        log.warning("FA_CARD_NOTICE agent=%s state=%s attempt=%d", principal.actor_id, reply.state, attempt)
        response = _response(reply)
        response.status_code = 202
        if attempt:
            response.background = BackgroundTask(service.deliver, principal, command.pending_id, attempt)
        return response
