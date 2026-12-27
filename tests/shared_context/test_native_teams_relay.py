"""Teams relay route (N2 T1): signed relay identity -> owner check -> the owner's Responses turn, Hosted/platform fake."""

import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from conftest import InMemoryRepository
from shared_context import native_binding
from shared_context.behavior_native_turn_wire import NATIVE_REQUEST, NativeReceipt, NativeResultReference, NativeSubmit
from shared_context.errors import Problem
from shared_context.native_hitl_attention import approval_code
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, ENDS_WITH_TURN, NativeHitlDecision
from shared_context.native_teams_relay import (
    ACKS_PATH, AGENTS_ENV, DECISIONS_PATH, ENABLED_ENV, LATEST_STALE_SECONDS, PATH, RESETS_PATH, SUGGESTIONS_PATH,
    install_teams_relay_routes, teams_relay_agents,
)
from test_m3_auth import token
from test_native_responses_api import responses_api
from test_native_turn_api import native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key

RELAY = "0e0e0e0e-0000-4000-8000-000000000001"
STRANGER = "0e0e0e0e-0000-4000-8000-000000000002"


# When every card of FakeHitl was made and expires: Asia/Taipei 01-14 08:00 and 01-15 08:00.
ASKED, EXPIRES = datetime(2027, 1, 14, tzinfo=timezone.utc), datetime(2027, 1, 15, tzinfo=timezone.utc)


class FakeHitl:
    """The HITL service answers this route uses; the service's own decision rules are covered by test_native_hitl*.py."""

    def __init__(self, agent_id, waits, seen):
        self.agent_id, self.waits, self.seen = agent_id, waits, seen
        self.cards, self.submitted, self.collide = {}, [], False

    def card(self, pid, request_id, *, conversation_id="conv-server-1", category="shell", status="pending",
             expired=False, wait="interactive", target="/home/session/.fa-assistant-v12/desktop/files", arguments=None,
             explanation=None):
        call = SimpleNamespace(agent_id=self.agent_id, conversation_id=conversation_id, request_id=request_id)
        self.cards[pid] = SimpleNamespace(pid=pid, call=call, category=category, status=status, expired=expired,
                                          turn_closed=False, decision=None, wait=wait, command=None,
                                          target=target, arguments=arguments or {}, explanation=explanation)

    def pending(self, principal, query):
        self.seen.append(("approval", principal.oid, principal.kind, query.turn.request_id))
        turn = [card for card in self.cards.values() if card.call.request_id == query.turn.request_id]
        return SimpleNamespace(
            references=tuple(SimpleNamespace(pending_id=card.pid) for card in turn), next_after=None,
            attention=tuple(SimpleNamespace(type="approval_required", approval=SimpleNamespace(pending_id=card.pid),
                                            created_at=ASKED, expires_at=EXPIRES) for card in turn
                            if card.status == "pending" and not card.expired))

    def questions(self, principal, query):
        self.seen.append(("question", principal.oid, principal.kind, query.turn.request_id))
        return SimpleNamespace(attention=tuple(
            SimpleNamespace(type="question_required", wait="interactive", item_id="9" * 64,
                            text="要看最近 1 小時還是 24 小時？", choices=("1 小時", "24 小時"), allow_freeform=True,
                            created_at=ASKED, expires_at=EXPIRES)
            for wait in self.waits if wait == "question"))

    def consents(self, principal, query):
        self.seen.append(("consent", principal.oid, principal.kind, query.turn.request_id))
        return SimpleNamespace(attention=tuple(
            SimpleNamespace(type="connect_required", created_at=ASKED, expires_at=EXPIRES)
            for wait in self.waits if wait == "consent"))

    def team_attention(self):
        """The Team's open approval cards, as ``read_team_attention`` lists them."""
        return SimpleNamespace(next_cursor=None, items=[SimpleNamespace(item=SimpleNamespace(
            type="approval_required", approval=SimpleNamespace(pending_id=card.pid, call=card.call)))
            for card in self.cards.values() if card.status == "pending" and not card.expired])

    def read(self, principal, pid):
        card = self.cards[pid]
        return SimpleNamespace(
            approval=SimpleNamespace(pending_id=pid, pending_digest="d" * 64, call=card.call),
            pending=SimpleNamespace(command=SimpleNamespace(wait=card.wait, explanation=card.explanation, action=SimpleNamespace(
                category=card.category, tool="shell", target=card.target, arguments=card.arguments))),
            status=card.status, expired=card.expired, turn_closed=card.turn_closed,
            authorization=None, wait_ended=card.turn_closed and ENDS_WITH_TURN[card.wait],
            decision=None if card.decision is None else card.command or SimpleNamespace(choice=card.decision))

    def rules(self, principal):
        return SimpleNamespace(revision=0, etag=None)

    def submit(self, principal, command):
        self.submitted.append((principal, command))
        card = self.cards[command.pending_id]
        if card.status != "pending":
            raise Problem(409, "NATIVE_HITL_STATE_CONFLICT", "synthetic: already decided")
        card.status, card.decision = "allow" if command.choice == "allow_once" else "deny", command.choice
        card.command = command


@pytest.fixture
def relay(responses_api, signing_key, monkeypatch):
    return relay_case(responses_api, signing_key, monkeypatch)


def relay_case(env, signing_key, monkeypatch, environ=None, real=False):
    """The relay routes on ``env``'s app; ``environ`` replaces the default (``RELAY`` speaks for the Agent). ``real``:
    the HITL routes already installed on that app answer instead of ``FakeHitl``."""
    records, waits, seen = InMemoryRepository(), [], []
    if real:
        hitl = env.case.client.app.state.native_hitl
    else:
        hitl = FakeHitl(env.case.remote.target.agent_id, waits, seen)
        env.case.client.app.state.native_hitl = hitl
        # No real routine proposals ever pair with the fake service.
        env.case.client.app.state.routine_proposals = None
        monkeypatch.setattr("shared_context.native_teams_relay.find_approval_ids", lambda service, principal, code: [
            pid for pid in service.cards if service.collide or approval_code(pid) == code])
        monkeypatch.setattr("shared_context.native_hitl_attention.read_team_attention",
                            lambda service, principal, *, cursor, resolve_origin: service.team_attention())
    if environ is None:
        environ = {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: env.case.remote.target.agent_id})}
    now = [1_800_000_000]
    install_teams_relay_routes(env.case.client.app, env.case.composition, environ=environ, records=records,
                               clock=lambda: now[0])
    owner = env.case.composition.config.identity.human_oid

    def sign(body, path, oid, delegated):
        signed = (token(signing_key, {"oid": oid, "scp": "Behavior.Read"}) if delegated else
                  token(signing_key, {"oid": oid, "idtyp": "app"}, remove=("scp", "appid")))
        # A relay older than catch-up sends no acknowledgement header (this module's default); see the catch-up tests.
        headers = {"Authorization": "Bearer " + signed, **({"X-FA-Relay-Ack": "1"} if fixture.acks else {}),
                   **({"X-FA-Relay-Steps": "1"} if fixture.steps else {}),
                   **({"X-FA-Relay-One-Card": "1"} if fixture.one_card else {}),
                   **({"X-FA-Relay-Ahead": "1"} if fixture.ahead else {})}
        return env.case.client.post(path, json=body, headers=headers)

    def post(activity="act-1", text="今天的待辦？", *, chat="conv_teams_a", user=owner, oid=RELAY, delegated=False,
             **extra):
        body = {"activity_id": activity, "chat_id": chat, "text": text, **extra,
                **({} if user is None else {"user_oid": user})}
        return sign(body, PATH, oid, delegated)

    def decide(code="301355", choice="allow_once", *, activity="act-2", chat="conv_teams_a", user=owner, oid=RELAY,
               delegated=False, **extra):
        body = {"activity_id": activity, "chat_id": chat, "choice": choice, "code": code, **extra,
                **({} if user is None else {"user_oid": user})}
        return sign(body, DECISIONS_PATH, oid, delegated)

    def ack(request_ids, *, chat="conv_teams_a", user=owner, oid=RELAY):
        body = {"chat_id": chat, "request_ids": list(request_ids), **({} if user is None else {"user_oid": user})}
        return sign(body, ACKS_PATH, oid, False)

    def reset(activity="act-r", *, chat="conv_teams_a", user=owner, oid=RELAY, delegated=False):
        body = {"activity_id": activity, "chat_id": chat, **({} if user is None else {"user_oid": user})}
        return sign(body, RESETS_PATH, oid, delegated)

    fixture = SimpleNamespace(env=env, records=records, post=post, decide=decide, ack=ack, reset=reset, owner=owner,
                              waits=waits, seen=seen, hitl=hitl, now=now, acks=False, steps=False,
                              one_card=False, ahead=False)
    return fixture


def submits(env):
    return [call for call in env.calls if call.url.path.endswith("/invocations")
            and json.loads(call.content)["operation"] == "submit"]


def complete(env, rid, text):
    original = env.case.remote.records[rid]
    env.case.remote.single_text = text
    raw = text.encode("utf-8")
    env.case.remote.records[rid] = NativeReceipt.model_validate({
        **original.model_dump(), "status": "completed", "turn_number": 1, "response_id": "resp-original",
        "dispatch": None, "result": NativeResultReference(
            turn_number=1, turn_key="turn:1", result_digest="a" * 64, text_sha256=hashlib.sha256(raw).hexdigest(),
            text_bytes=len(raw), text_parts=1, checkpoint_sha256="b" * 64)})


def chats(records):
    """The ``TeamsChat`` rows (``tc-``), without the chat's newest-message row (``tq-``)."""
    return [value for (_, key), value in records.data.items() if key.startswith("tc-")]


def rid(activity, chat="conv_teams_a"):
    return "tr-" + hashlib.sha256(f"{RELAY}|{chat}|{activity}".encode()).hexdigest()[:40]


def test_owner_message_runs_one_turn_and_returns_its_reply(relay):
    first = relay.post()
    assert first.status_code == 200, first.text
    assert first.json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。"}
    original = relay.env.case.remote.records[rid("act-1")]
    assert original.command.content == "今天的待辦？" and original.source is None
    complete(relay.env, rid("act-1"), "三件事。")
    done = relay.post()
    assert done.json() == {"state": "done", "text": "三件事。"}
    assert len(submits(relay.env)) == 1 and len(relay.env.conversations) == 1


def drifted(relay, monkeypatch):
    repository, target = InMemoryRepository(), relay.env.case.remote.target
    monkeypatch.setattr(native_binding, "TableRepository", lambda _client: repository)
    store = native_binding.binding_store(relay.env.case.composition)
    # The same session was created on the target's version and the platform ran it on 40 (ADR-0009 §4 end).
    store.claim(target.agent_id, hosted_session_id=target.session_id, created_agent_version=target.agent_version,
                observed_version="40")
    return store, target


def switched(relay, monkeypatch):
    """The Agent moved to the target's session without its work files; that §8 notice is still undelivered."""
    from shared_context.behavior_native_turn_wire import NativeEnvironmentView

    repository, target = InMemoryRepository(), relay.env.case.remote.target
    monkeypatch.setattr(native_binding, "TableRepository", lambda _client: repository)
    store = native_binding.binding_store(relay.env.case.composition)
    store.record_switch(target.agent_id, NativeEnvironmentView(
        agent_id=target.agent_id, request_id="follow-switch", state="ready", previous_hosted_session_id="older",
        previous_agent_version="40", hosted_session_id=target.session_id, hosted_agent_version=target.agent_version,
        files_migrated=False, files_skip_request_id="skip"))
    return store, target


WITHOUT_FILES = "上次換環境時沒有搬工作檔，當時舊環境的檔案不會出現在現在的環境。"
ROLLED_BACK = "助理已退回先前的版本；剛才中斷的訊息請再送一次。"


def test_the_final_reply_on_the_read_path_neither_shows_nor_clears_the_drift_notice(relay, monkeypatch):
    """ADR-0009 M4.2: a compatible same-session drift is shown only in the workbench status field, never in chat."""
    store, target = drifted(relay, monkeypatch)
    assert relay.post().json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。"}
    complete(relay.env, rid("act-1"), "三件事。")
    done = relay.post()  # the same message read again: gateway.read, not the submit
    assert done.json() == {"state": "done", "text": "三件事。"}
    # Left for the workbench, which shows it in its status field and clears it there.
    assert store.read(target.agent_id).notice_pending is True
    assert len(submits(relay.env)) == 1


def test_the_final_reply_on_the_read_path_neither_shows_nor_clears_the_vetoed_notice(relay, monkeypatch):
    """ADR-0009 M4.6: U3's veto "沒有更新" is the workbench status field's only; a Teams user never knew an update waited."""
    store, target = drifted(relay, monkeypatch)
    store.record_veto(target.agent_id, hosted_session_id=target.session_id, agent_version="42", notice=True)
    assert store.read(target.agent_id).switch_notice == "vetoed"
    assert relay.post().json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。"}
    complete(relay.env, rid("act-1"), "三件事。")
    assert relay.post().json() == {"state": "done", "text": "三件事。"}  # no sentence, no environment_notice
    assert store.read(target.agent_id).switch_notice == "vetoed"  # left for the workbench
    assert len(submits(relay.env)) == 1


def test_the_final_reply_on_the_read_path_neither_shows_nor_clears_the_switch_notice(relay, monkeypatch):
    """ADR-0009 §8 補充 (2026-12-07): the no-files sentence is the workbench's only; in Teams it trailed whatever reply
    came next after a deploy, such as an alert follow-up."""
    store, target = switched(relay, monkeypatch)
    assert relay.post().json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。"}
    complete(relay.env, rid("act-1"), "三件事。")
    done = relay.post()  # the same message read again: gateway.read, not the submit
    assert done.json() == {"state": "done", "text": "三件事。"} and WITHOUT_FILES not in done.json()["text"]
    assert store.read(target.agent_id).switch_notice == "without_files"  # left for the workbench
    assert len(submits(relay.env)) == 1


def test_the_final_reply_carries_the_rolled_back_notice_without_the_no_files_sentence_and_clears_it(relay, monkeypatch):
    store, target = switched(relay, monkeypatch)
    store._update(target.agent_id, lambda current: current.model_copy(update={"switch_notice": "rolled_back_without_files"}))
    relay.post()
    complete(relay.env, rid("act-1"), "三件事。")
    assert relay.post().json() == {"state": "done", "text": "三件事。\n\n" + ROLLED_BACK,
                                   "environment_notice": {"kind": "environment_rolled_back", "without_files": True}}
    assert store.read(target.agent_id).switch_notice is None
    assert relay.post().json() == {"state": "done", "text": "三件事。"}


def test_beside_a_card_that_says_the_rest_the_notice_is_the_whole_text(relay, monkeypatch):
    store, target = switched(relay, monkeypatch)
    store._update(target.agent_id, lambda current: current.model_copy(update={"switch_notice": "rolled_back"}))
    relay.acks = relay.steps = relay.one_card = True
    relay.post()
    relay.hitl.card("a" * 64, rid("act-1"))
    reply = relay.post().json()
    assert (reply["state"], reply["text"], len(reply["approvals"])) == ("needs_approval", ROLLED_BACK, 1)


def test_a_teams_reply_whose_clear_failed_shows_the_notice_again(relay, monkeypatch):
    store, target = switched(relay, monkeypatch)
    store._update(target.agent_id, lambda current: current.model_copy(update={"switch_notice": "rolled_back"}))
    relay.post()
    complete(relay.env, rid("act-1"), "三件事。")
    original = native_binding.NativeBindingStore.clear_notice

    def failing(*_args, **_kwargs):
        raise Problem(503, "TABLE_UNAVAILABLE", "synthetic Table outage")

    monkeypatch.setattr(native_binding.NativeBindingStore, "clear_notice", failing)
    assert relay.post().json()["text"].endswith(ROLLED_BACK)
    assert store.read(target.agent_id).switch_notice == "rolled_back"  # at least once: the next final reply
    monkeypatch.setattr(native_binding.NativeBindingStore, "clear_notice", original)
    assert relay.post().json()["text"].endswith(ROLLED_BACK)
    assert store.read(target.agent_id).switch_notice is None


def test_same_activity_resent_reads_the_original_turn_and_never_submits_again(relay):
    for _ in range(3):
        assert relay.post().json()["state"] == "running"
    assert len(submits(relay.env)) == 1
    assert list(relay.env.case.remote.records) == [rid("act-1")]


def lose_reads(monkeypatch, errors):
    """The receipt read raises each of ``errors`` in turn, then answers; returns the RIDs it was asked for."""
    from shared_context.native_teams_relay import NativeTurnGateway
    read, queue, asked = NativeTurnGateway.read, list(errors), []

    def flaky(self, principal, command):
        asked.append(command.request_id)
        if queue:
            raise queue.pop(0)
        return read(self, principal, command)

    monkeypatch.setattr(NativeTurnGateway, "read", flaky)
    return asked


def test_a_receipt_read_that_lost_its_cas_race_is_read_again_with_the_same_rid(relay, monkeypatch):
    assert relay.post().json()["state"] == "running"
    asked = lose_reads(monkeypatch, [Problem(412, "BEHAVIOR_CONFLICT", "synthetic: lost the usage write")] * 2)
    complete(relay.env, rid("act-1"), "三件事。")
    assert relay.post().json() == {"state": "done", "text": "三件事。"}
    assert asked[:3] == [rid("act-1")] * 3 and len(submits(relay.env)) == 1  # then the reply text is read


def test_a_receipt_read_that_keeps_losing_stops_after_a_bound_and_a_409_is_not_read_again(relay, monkeypatch):
    assert relay.post().json()["state"] == "running"
    asked = lose_reads(monkeypatch, [Problem(412, "BEHAVIOR_CONFLICT", "synthetic")] * 9)
    assert relay.post().status_code == 412 and len(asked) == 4
    asked = lose_reads(monkeypatch, [Problem(409, "BEHAVIOR_CONFLICT", "synthetic: a real conflict")])
    assert relay.post().status_code == 409 and len(asked) == 1
    assert len(submits(relay.env)) == 1


def test_the_same_activity_id_in_another_chat_is_its_own_turn(relay):
    for chat in ("conv_teams_a", "conv_teams_b", "conv_teams_a"):
        assert relay.post("act-1", chat=chat).json()["state"] == "running"
    assert sorted(relay.env.case.remote.records) == sorted([rid("act-1"), rid("act-1", "conv_teams_b")])
    assert len(submits(relay.env)) == 2


def racing(env, monkeypatch, missing):
    """This request read ``missing`` before a concurrent first send was admitted (one miss); then Hosted's own
    create-or-read refuses its different body with 409, as ``_submit_locked`` does (the shared fake would not)."""
    inner = env.case.foundry.http._transport.handler

    def hosted(request):
        nonlocal missing
        if request.url.path.endswith("/invocations"):
            command = NATIVE_REQUEST.validate_json(request.content)
            if command.operation == "read" and command.request_id == missing:
                missing = None
                env.calls.append(request)
                return httpx.Response(404, json={"error": {"code": "NATIVE_RID_MISSING"}})
            if isinstance(command, NativeSubmit):
                existing = env.case.remote.records.get(command.command.request_id)
                if existing is not None and existing.submit_digest != command.sha256:
                    env.calls.append(request)
                    return httpx.Response(409, json={"error": {"code": "NATIVE_RID_CONFLICT", "message": "private"}})
        return inner(request)

    monkeypatch.setattr(env.case.foundry.http, "_transport", httpx.MockTransport(hosted))


def test_a_concurrent_first_send_reads_the_original_turn_instead_of_failing(relay, monkeypatch):
    assert relay.post().json()["state"] == "running"
    racing(relay.env, monkeypatch, rid("act-1"))
    late = relay.post()
    assert late.status_code == 200, late.text
    assert late.json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。"}
    assert len(submits(relay.env)) == 2 and list(relay.env.case.remote.records) == [rid("act-1")]
    assert relay.env.case.remote.records[rid("act-1")].command.conversation_id is None
    complete(relay.env, rid("act-1"), "好。")
    racing(relay.env, monkeypatch, rid("act-1"))
    assert relay.post().json() == {"state": "done", "text": "好。"}


def test_same_activity_with_other_text_is_a_conflict_not_a_second_turn(relay):
    assert relay.post().status_code == 200
    conflict = relay.post(text="別的內容")
    assert conflict.status_code == 409, conflict.text
    assert len(submits(relay.env)) == 1


@pytest.mark.parametrize("user", [STRANGER, None])
def test_anyone_but_the_owner_gets_the_fixed_text_and_no_turn_or_record(relay, user):
    reply = relay.post(user=user)
    assert reply.json() == {"state": "refused", "text": "這個助理只回應它的主人。"}
    assert relay.env.calls == [] and relay.env.case.remote.records == {} and relay.records.data == {}


@pytest.mark.parametrize("caller", [{"oid": STRANGER}, {"delegated": True}])
def test_identity_outside_the_relay_allowlist_is_403_without_a_turn(relay, caller):
    reply = relay.post(**caller)
    assert reply.status_code == 403, reply.text
    assert relay.env.calls == [] and relay.records.data == {}


def test_teams_chat_is_created_once_and_the_next_message_continues_that_conversation(relay):
    assert relay.post("act-1").status_code == 200
    first = relay.env.case.remote.records[rid("act-1")]
    complete(relay.env, rid("act-1"), "好。")
    assert relay.post("act-1").json()["state"] == "done"
    assert relay.post("act-2", "下一步？").status_code == 200
    second = relay.env.case.remote.records[rid("act-2")]
    assert first.conversation_id == "conv-server-1"
    assert second.command.conversation_id == "conv-server-1" and len(relay.env.conversations) == 1
    assert [value.payload["conversation_id"] for value in chats(relay.records)] == ["conv-server-1"]
    other_chat = relay.post("act-3", "新對話", chat="conv_teams_b")
    assert other_chat.status_code == 200
    assert relay.env.case.remote.records[rid("act-3", "conv_teams_b")].command.conversation_id is None
    assert len(chats(relay.records)) == 2 and len(relay.env.conversations) == 2


def test_a_lost_teams_chat_write_is_repaired_from_the_original_receipt(relay, monkeypatch):
    create = relay.records.create

    def lost(partition, key, payload):
        if key.startswith("tc-"):
            raise Problem(503, "TABLE_UNAVAILABLE", "synthetic lost write")
        return create(partition, key, payload)

    monkeypatch.setattr(relay.records, "create", lost)
    assert relay.post().status_code == 503
    monkeypatch.setattr(relay.records, "create", create)
    assert relay.post().json()["state"] == "running"
    assert [value.payload["conversation_id"] for value in chats(relay.records)] == ["conv-server-1"]
    assert len(submits(relay.env)) == 1


NEW_CHAT = {"state": "done", "text": "已開新對話，下一則訊息會從新的對話開始；先前的對話留在工作台。"}


def test_after_a_reset_the_next_message_opens_a_new_conversation_and_the_old_one_gets_no_turn(relay):
    assert relay.post("act-1").status_code == 200
    complete(relay.env, rid("act-1"), "好。")
    assert relay.post("act-1").json()["state"] == "done"
    calls = len(relay.env.calls)
    reset = relay.reset()
    assert reset.status_code == 200 and reset.json() == NEW_CHAT and len(relay.env.calls) == calls
    assert relay.post("act-2", "我剛剛問了什麼？").status_code == 200
    assert relay.env.case.remote.records[rid("act-2")].command.conversation_id is None
    assert relay.post("act-3", "再一個").status_code == 200
    third = relay.env.case.remote.records[rid("act-3")]
    assert third.command.conversation_id == relay.env.case.remote.records[rid("act-2")].conversation_id
    assert third.command.conversation_id != "conv-server-1" and len(relay.env.conversations) == 2
    assert [call for call in submits(relay.env)
            if json.loads(call.content).get("conversation_id") == "conv-server-1"] == []


def test_the_same_reset_sent_again_keeps_the_new_conversation(relay):
    assert relay.post("act-1").status_code == 200
    assert relay.reset().json() == NEW_CHAT
    assert relay.post("act-2").status_code == 200
    new = relay.env.case.remote.records[rid("act-2")].conversation_id
    assert relay.reset().json() == NEW_CHAT
    assert relay.post("act-3").status_code == 200
    assert relay.env.case.remote.records[rid("act-3")].command.conversation_id == new
    assert relay.reset("act-r2").json() == NEW_CHAT
    assert relay.post("act-4").status_code == 200
    assert relay.env.case.remote.records[rid("act-4")].command.conversation_id is None
    assert len(relay.env.conversations) == 3


def test_a_first_message_still_polled_after_a_reset_never_binds_the_new_conversation(relay):
    assert relay.post("act-1").json()["state"] == "running"
    assert relay.reset().json() == NEW_CHAT
    assert relay.post("act-1").json()["state"] == "running"
    assert relay.post("act-2").status_code == 200
    assert relay.env.case.remote.records[rid("act-2")].command.conversation_id is None


def test_a_reset_in_another_chat_or_by_another_relay_leaves_this_chat_alone(relay):
    assert relay.post("act-1").status_code == 200
    assert relay.reset(chat="conv_teams_b").json() == NEW_CHAT
    assert relay.post("act-2").status_code == 200
    assert relay.env.case.remote.records[rid("act-2")].command.conversation_id == "conv-server-1"


@pytest.mark.parametrize("user", [STRANGER, None])
def test_only_the_owner_can_reset_and_nothing_is_written_otherwise(relay, user):
    assert relay.reset(user=user).json() == {"state": "refused", "text": "這個助理只回應它的主人。"}
    assert relay.records.data == {} and relay.env.calls == []


@pytest.mark.parametrize("caller", [{"oid": STRANGER}, {"delegated": True}])
def test_resets_need_the_allowlisted_relay_identity(relay, caller):
    assert relay.reset(**caller).status_code == 403
    assert relay.records.data == {}


def test_a_second_message_waits_for_the_first_and_both_complete_in_order(relay):
    env = relay.env
    env.state["response_failure"] = 409
    assert relay.post("act-0", "先做這個").json()["state"] == "running"
    env.state.update(response_failure=None, holder=rid("act-0"))
    held = relay.post("act-1", "再做這個")
    assert held.json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "not_dispatched": True}
    assert relay.post("act-1", "再做這個").json()["state"] == "running"
    assert rid("act-1") not in env.case.remote.records
    complete(env, rid("act-0"), "第一則完成")
    # Hosted keeps naming the ended holder until the next admission replaces it.
    env.state.update(holder=None, inflight=rid("act-0"))
    assert relay.post("act-0", "先做這個").json() == {"state": "done", "text": "第一則完成"}
    assert relay.post("act-1", "再做這個").json()["state"] == "running"
    complete(env, rid("act-1"), "第二則完成")
    assert relay.post("act-1", "再做這個").json() == {"state": "done", "text": "第二則完成"}
    # The held message's polls send the accepted first message again (same RID), never the second before it ends.
    sent = [json.loads(call.content)["command"]["request_id"] for call in submits(env)]
    assert sent[-1] == rid("act-1") and set(sent[:-1]) == {rid("act-0")}
    assert env.case.remote.records[rid("act-1")].command.conversation_id == "conv-server-1"


def test_a_second_message_still_waits_while_the_first_is_not_confirmed_as_sent(relay):
    env = relay.env
    env.state.update(response_failure=409)
    assert relay.post("act-0", "先做這個").json()["state"] == "running"
    env.state.update(response_failure=None, holder=rid("act-0"), response_dispatch_after=None)
    assert relay.post("act-1", "再做這個").json() == {
        "state": "running", "text": "助理還在做，做完的結果會在工作台。", "not_dispatched": True}
    assert rid("act-1") not in env.case.remote.records


def holding(relay):
    """Message act-0's turn runs and holds the chat's conversation, so the next message is not sent."""
    relay.env.state["response_failure"] = 409
    assert relay.post("act-0", "先做這個").json()["state"] == "running"
    relay.env.state.update(response_failure=None, holder=rid("act-0"))


def test_a_second_message_behind_a_turn_waiting_for_the_owner_answers_at_once_and_is_not_sent(relay):
    holding(relay)
    relay.waits.append("question")
    assert relay.post("act-1").json() == {"state": "needs_approval", "text": HELD_LEAD + QUESTION}
    assert rid("act-1") not in relay.env.case.remote.records
    # The owner answers in the workbench and sends again: the unsent message holds no one.
    complete(relay.env, rid("act-0"), "好。")
    relay.env.state.update(holder=None, inflight=rid("act-0"))
    relay.waits.clear()
    assert relay.post("act-2", "再傳一次").json() != HELD
    assert rid("act-2") in relay.env.case.remote.records


HELD = {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "not_dispatched": True}


def not_admitted_once(monkeypatch, *activities):
    """Each named message's first submit is not admitted yet, like a Hosted admission still on its way (~3 s live)."""
    from shared_context.behavior_native_turn_api import NativeTurnGateway, _BeforeAdmission

    submit, pending = NativeTurnGateway.submit, {rid(activity) for activity in activities}

    def slow(self, owner, command, **kwargs):
        if command.request_id in pending:
            pending.discard(command.request_id)
            raise _BeforeAdmission(Problem(503, "NATIVE_EXECUTION_UNAVAILABLE", "synthetic: admission in flight",
                                           not_dispatched=True), command.request_id, server_following=True)
        return submit(self, owner, command, **kwargs)

    monkeypatch.setattr(NativeTurnGateway, "submit", slow)


def between_receipt_and_slot(env, activity, inflight):
    """Hosted wrote the receipt but its slot still names ``inflight`` (``_submit_locked`` between create and slot)."""
    admitted = env.case.remote.records[rid(activity)]
    env.case.remote.records[rid(activity)] = admitted.model_copy(update={"dispatch": admitted.dispatch.model_copy(
        update={"state": "not_taken", "inflight_request_id": inflight})})
    return lambda: env.case.remote.records.update({rid(activity): admitted})


# Neal 2026-12-25: a message held behind something that waits for the owner says so, then shows that again.
HELD_LEAD = "這則還沒送出，請先處理下面的事，再傳一次。在那之前，助理的其他工作（包括告警）都會等著。\n\n"


def test_a_message_held_behind_an_approval_card_shows_it_again_and_its_code_then_clears_it(relay):
    """A relay that shows no buttons (a group chat) keeps the typed commands; the button tests have the others."""
    holding(relay)
    relay.hitl.card("a" * 64, rid("act-0"))
    own, held = relay.post("act-0", "先做這個").json(), relay.post("act-1").json()
    assert "允許請回覆「允許 301355」" in own["text"] and held == {**own, "text": HELD_LEAD + own["text"]}
    assert rid("act-1") not in relay.env.case.remote.records
    # What the reply says works from this chat: the code decides the holder's card.
    assert relay.decide("301355").json()["state"] != "failed" and relay.hitl.cards["a" * 64].decision == "allow_once"


def test_a_notice_goes_above_a_held_messages_words_which_speak_of_what_is_right_below_them(relay, monkeypatch):
    store, target = switched(relay, monkeypatch)
    store._update(target.agent_id, lambda current: current.model_copy(update={"switch_notice": "rolled_back"}))
    holding(relay)
    relay.waits.append("question")
    assert relay.post().json()["text"] == ROLLED_BACK + "\n\n" + HELD_LEAD + QUESTION


def test_a_message_held_behind_a_card_only_its_notice_shows_points_to_the_workbench(
        responses_api, signing_key, monkeypatch):
    """With card notices on, a background card's code is only in its own notice, which may not be in this chat."""
    relay = relay_case(responses_api, signing_key, monkeypatch, environ={
        ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: responses_api.case.remote.target.agent_id}),
        CARD_NOTICE_ENV: "1"})
    holding(relay)
    relay.hitl.card("a" * 64, rid("act-0"), wait="background")
    assert relay.post("act-1").json() == {"state": "needs_approval", "text": HELD_LEAD + "這一步需要你批准，請到工作台處理。"}


def test_a_message_held_behind_an_unreadable_approval_card_points_to_the_workbench(relay, monkeypatch):
    holding(relay)
    relay.hitl.card("a" * 64, rid("act-0"))

    def unreadable(principal, pid):
        raise Problem(503, "HITL_UNAVAILABLE", "store down")

    monkeypatch.setattr(relay.hitl, "read", unreadable)
    assert relay.post("act-1").json() == {"state": "needs_approval", "text": HELD_LEAD + "這一步需要你批准，請到工作台處理。"}


def test_a_message_held_behind_a_connect_card_names_it_and_the_workbench(relay):
    holding(relay)
    relay.waits.append("consent")
    assert relay.post("act-1").json() == {
        "state": "needs_approval", "text": HELD_LEAD + "助理要用的服務還沒連線。請到工作台完成連線，結果也會在那裡。"}
    assert rid("act-1") not in relay.env.case.remote.records


def test_a_message_behind_a_turn_that_does_not_wait_for_its_card_waits_for_the_turn(relay):
    """An alert's or a routine's turn goes on after its detached card (ADR-0028 step 2), but not after a question."""
    holding(relay)
    relay.hitl.card("a" * 64, rid("act-0"), wait="detached")
    assert relay.post("act-1").json() == HELD
    relay.waits.append("question")
    assert relay.post("act-1").json() == {"state": "needs_approval", "text": HELD_LEAD + QUESTION}


@pytest.mark.parametrize("kind", ["pending", "questions"])
def test_a_message_behind_what_the_owner_just_decided_waits_for_the_turn(relay, kind):
    holding(relay)
    if kind == "questions":
        relay.waits.append("question")
    else:
        relay.hitl.card("a" * 64, rid("act-0"))
    answered_after_one_read(relay.hitl, kind)
    assert relay.post("act-1").json() == HELD


def test_a_second_message_before_the_first_is_admitted_waits_and_both_complete_in_order(relay, monkeypatch):
    # Dev 2026-12-02 run 4942: the second message came while Hosted still named the ended turn before both.
    env = relay.env
    assert relay.post("act-w", "先打個招呼").json()["state"] == "running"
    complete(env, rid("act-w"), "好。")
    assert relay.post("act-w", "先打個招呼").json()["state"] == "done"
    env.state["inflight"] = rid("act-w")
    not_admitted_once(monkeypatch, "act-1")
    assert relay.post("act-1", "先做這個").json() == HELD
    assert relay.post("act-2", "再做這個").json() == HELD
    assert rid("act-1") not in env.case.remote.records and rid("act-2") not in env.case.remote.records
    assert relay.post("act-1", "先做這個").json()["state"] == "running"
    between_receipt_and_slot(env, "act-1", rid("act-w"))
    assert relay.post("act-2", "再做這個").json() == HELD
    assert rid("act-2") not in env.case.remote.records
    env.state["holder"] = rid("act-1")  # Hosted's slot now names it
    assert relay.post("act-2", "再做這個").json() == HELD
    complete(env, rid("act-1"), "第一則完成")
    env.state.update(holder=None, inflight=rid("act-1"))
    assert relay.post("act-1", "先做這個").json() == {"state": "done", "text": "第一則完成"}
    assert relay.post("act-2", "再做這個").json()["state"] == "running"
    complete(env, rid("act-2"), "第二則完成")
    assert relay.post("act-2", "再做這個").json() == {"state": "done", "text": "第二則完成"}
    sent = [json.loads(call.content)["command"]["request_id"] for call in submits(env)]
    assert sent.index(rid("act-2")) > max(index for index, value in enumerate(sent) if value == rid("act-1"))
    assert len(env.conversations) == 1


def test_two_first_messages_of_a_new_chat_share_one_conversation(relay, monkeypatch):
    env = relay.env
    not_admitted_once(monkeypatch, "act-1")
    assert relay.post("act-1", "先做這個").json() == HELD
    assert relay.post("act-2", "再做這個").json() == HELD
    create = relay.records.create

    def lost(partition, key, payload):  # the first message is admitted but its TeamsChat write is lost
        if key.startswith("tc-"):
            raise Problem(503, "TABLE_UNAVAILABLE", "synthetic lost write")
        return create(partition, key, payload)

    monkeypatch.setattr(relay.records, "create", lost)
    assert relay.post("act-1", "先做這個").status_code == 503
    monkeypatch.setattr(relay.records, "create", create)
    restore = between_receipt_and_slot(env, "act-1", None)  # no conversation meta yet: never a 4xx
    assert relay.post("act-2", "再做這個").json() == HELD
    restore()
    env.state["holder"] = rid("act-1")
    assert relay.post("act-2", "再做這個").json() == HELD
    complete(env, rid("act-1"), "第一則完成")
    env.state.update(holder=None, inflight=rid("act-1"))
    assert relay.post("act-2", "再做這個").json()["state"] == "running"
    assert env.case.remote.records[rid("act-2")].command.conversation_id == "conv-server-1"
    assert len(env.conversations) == 1


def test_of_two_messages_naming_themselves_at_once_only_one_is_sent(relay, monkeypatch):
    create = relay.records.create

    def raced(partition, key, payload):
        if key.startswith("tq-") and payload["rid"] == rid("act-2"):
            # The other message named itself between this one's read and its write.
            create(partition, key, {**payload, "rid": rid("act-1")})
        return create(partition, key, payload)

    monkeypatch.setattr(relay.records, "create", raced)
    assert relay.post("act-2", "再做這個").json() == HELD
    assert submits(relay.env) == []


def test_a_message_still_polling_keeps_its_place_however_long_it_waits(relay, monkeypatch):
    from shared_context.behavior_native_turn_api import NativeTurnGateway, _BeforeAdmission

    submit = NativeTurnGateway.submit

    def unavailable(self, owner, command, **kwargs):
        if command.request_id == rid("act-1"):
            raise _BeforeAdmission(Problem(503, "NATIVE_EXECUTION_UNAVAILABLE", "synthetic: still starting",
                                           not_dispatched=True), command.request_id, server_following=True)
        return submit(self, owner, command, **kwargs)

    monkeypatch.setattr(NativeTurnGateway, "submit", unavailable)
    for _ in range(3):
        assert relay.post("act-1", "先做這個").json() == HELD
        relay.now[0] += LATEST_STALE_SECONDS - 50  # act-1's relay polls again before its name goes stale
    assert relay.post("act-2", "再做這個").json() == HELD
    assert rid("act-2") not in relay.env.case.remote.records


def test_a_message_named_first_that_stopped_polling_or_was_refused_holds_no_one(relay, monkeypatch):
    not_admitted_once(monkeypatch, "act-1")
    assert relay.post("act-1", "先做這個").json() == HELD
    assert relay.post("act-2", "再做這個").json() == HELD
    relay.now[0] += LATEST_STALE_SECONDS  # act-1's relay never polled again
    assert relay.post("act-2", "再做這個").json() != HELD
    assert rid("act-2") in relay.env.case.remote.records and rid("act-1") not in relay.env.case.remote.records
    # A message refused before admission is never sent again: the next one goes at once.
    from shared_context.behavior_native_turn_api import NativeTurnGateway

    submit = NativeTurnGateway.submit

    def refuse(self, owner, command, **kwargs):
        if command.request_id == rid("act-3", "conv_teams_b"):
            raise Problem(403, "NATIVE_STATE_SCOPE", "synthetic refusal")
        return submit(self, owner, command, **kwargs)

    monkeypatch.setattr(NativeTurnGateway, "submit", refuse)
    assert relay.post("act-3", "先做這個", chat="conv_teams_b").status_code == 403
    assert relay.post("act-4", "下一步？", chat="conv_teams_b").json() != HELD
    assert rid("act-4", "conv_teams_b") in relay.env.case.remote.records


def test_a_refused_queue_answers_busy_and_is_not_resent(relay, monkeypatch):
    # A turn ahead that is not this chat's newest (the workbench, a routine) can take the slot between the check and
    # the submit; Hosted's refusal is final for that message.
    monkeypatch.setattr("shared_context.native_teams_relay.TeamsRelay._held", lambda *args: (None, None))
    relay.env.state["response_failure"] = 409
    assert relay.post("act-0", "先做這個").json()["state"] == "running"
    relay.env.state.update(response_failure=None, holder=rid("act-0"))
    busy = relay.post("act-1")
    assert busy.json() == {"state": "busy", "text": "助理還在做前一件事，這則沒有執行。請稍後再傳一次。"}
    assert relay.post("act-1").json()["state"] == "busy"
    assert relay.env.case.remote.records[rid("act-1")].command.conversation_id == "conv-server-1"
    assert len(submits(relay.env)) == 2 and len(chats(relay.records)) == 1


def test_a_message_while_the_selected_version_has_no_session_waits_and_is_sent_with_the_same_rid(relay, monkeypatch):
    env = relay.env
    old = env.case.remote.target
    version = ["42"]  # Another process moved the selector; nobody created the 42 session yet.
    monkeypatch.setattr("shared_context.behavior_agent_versions.current_hosted_version",
                        lambda runtime, target, **_: version[0])
    monkeypatch.setattr("shared_context.behavior_native_sessions._latest_version_reader",
                        lambda client, client_id, selected=None: old)
    from shared_context.behavior_native_sessions import NativeSessions
    from shared_context.behavior_native_turn_wire import NativeEnvironmentView
    followed = []

    def advance(self, client, command, *, before_send):
        # 2d-i P7: the submit follows instead of README (a)'s refusal; the follow itself has its own tests.
        followed.append(command.expected_agent_version)
        return NativeEnvironmentView(
            agent_id=old.agent_id, request_id=command.request_id, state="pending", reason="source_active",
            previous_hosted_session_id=old.session_id, previous_agent_version=old.agent_version,
            hosted_session_id="fa-native-destination", hosted_agent_version="42")

    monkeypatch.setattr(NativeSessions, "advance", advance)
    before = len(env.calls)
    waiting = relay.post()
    assert followed == ["42"]
    # The receipt read and the submit both invoke nothing; the relay's next poll sends the same RID again. Nothing
    # ran, so the relay never counts this as running: on every poll for 110 s it ends unconfirmed (#903).
    assert waiting.status_code == 200, waiting.text
    assert waiting.json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "not_dispatched": True}
    assert [call for call in env.calls[before:] if call.url.path.endswith("/invocations")] == []
    assert rid("act-1") not in env.case.remote.records
    version[0] = old.agent_version
    assert relay.post().json()["state"] == "running"
    assert len(submits(env)) == 1 and list(env.case.remote.records) == [rid("act-1")]


def test_a_read_that_meets_a_following_version_answers_503_and_the_next_poll_sends_the_same_rid(relay, monkeypatch):
    """#891: the 2d-ii heal raises 503 AGENT_VERSION_FOLLOWING from bound_row on reads too. The relay re-polls any 5xx
    with the same body (fa-teams-relay main.relay; only a 4xx ends unconfirmed), so the owner sees no error."""
    from shared_context.behavior_native_turn_api import NativeTurnGateway

    read = NativeTurnGateway.read
    following = [Problem(503, "AGENT_VERSION_FOLLOWING", "this Agent's session version could not be confirmed yet")]

    def following_once(self, *args, **kwargs):
        if following:
            raise following.pop()
        return read(self, *args, **kwargs)

    monkeypatch.setattr(NativeTurnGateway, "read", following_once)
    waiting = relay.post()
    assert waiting.status_code == 503  # the route's own 5xx code; any 5xx is re-polled
    assert submits(relay.env) == [] and rid("act-1") not in relay.env.case.remote.records
    assert relay.post().json()["state"] == "running"
    assert len(submits(relay.env)) == 1 and list(relay.env.case.remote.records) == [rid("act-1")]


def test_a_message_whose_rid_is_missing_and_whose_send_was_not_dispatched_is_never_told_to_resend(relay,
                                                                                                  monkeypatch):
    from shared_context.behavior_native_turn_api import NativeTurnGateway, _BeforeAdmission

    submit = NativeTurnGateway.submit
    refusals = [_BeforeAdmission(Problem(503, "NATIVE_EXECUTION_UNAVAILABLE", "an earlier SDK runtime is exiting",
                                         not_dispatched=True), rid("act-1"), server_following=True)]

    def refused_once(self, *args, **kwargs):
        if refusals:
            raise refusals.pop()
        return submit(self, *args, **kwargs)

    monkeypatch.setattr(NativeTurnGateway, "submit", refused_once)
    # NATIVE_RID_MISSING does not prove nonacceptance (an earlier poll's send may still be taken), so this never says
    # to resend; the relay shows it unconfirmed if no later poll confirms the RID (#903).
    assert relay.post().json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "not_dispatched": True}
    assert rid("act-1") not in relay.env.case.remote.records
    assert relay.post().json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。"}
    assert list(relay.env.case.remote.records) == [rid("act-1")]


WORKBENCH = "這一步需要你批准，請到工作台處理，批准後結果會在工作台。"
NO_CARD = "找不到對應的批准卡，可能已經處理過或過期了。還在等你批准的，請到工作台看。"


QUESTION = "助理有問題要問你：\n\n要看最近 1 小時還是 24 小時？\n\n- 1 小時\n- 24 小時\n\n請到工作台回答，結果會在工作台。"


@pytest.mark.parametrize("kind,text", [
    ("question", QUESTION),
    ("consent", "助理要用的服務還沒連線。請到工作台完成連線，結果也會在那裡。")])
def test_a_question_shows_its_text_and_choices_and_a_connect_card_points_to_the_workbench(relay, kind, text):
    relay.waits.append(kind)
    reply = relay.post()
    assert reply.json() == {"state": "needs_approval", "text": text}
    assert (kind, relay.owner, "human", rid("act-1")) in relay.seen
    relay.waits.clear()
    assert relay.post().json()["state"] == "running"


def answered_after_one_read(hitl, kind="questions"):
    """The question (``pending``: the approval) is answered or expires right after the first read of it on each turn."""
    open_items, reads = getattr(hitl, kind), []

    def read(principal, query):
        reads.append(query.turn.request_id)
        found = open_items(principal, query)
        return found if reads.count(query.turn.request_id) == 1 else SimpleNamespace(attention=())

    setattr(hitl, kind, read)


def test_a_question_gone_between_two_reads_shows_the_running_text(relay):
    relay.waits.append("question")
    answered_after_one_read(relay.hitl)
    assert relay.post().json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。"}


def test_an_approval_card_gives_one_command_pair_per_open_card(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    relay.hitl.card("b" * 64, rid("act-1"))
    assert relay.post().json() == {"state": "needs_approval", "text": (
        "這一步需要你批准（shell）。允許請回覆「允許 301355」，拒絕請回覆「拒絕 301355」；也可以到工作台處理。\n\n"
        "這一步需要你批准（shell）。允許請回覆「允許 066836」，拒絕請回覆「拒絕 066836」；也可以到工作台處理。"),
        # The approval buttons are on by default (2026-12-08); the text is unchanged.
        "approvals": [{"code": "301355", "summary": "（shell）"}, {"code": "066836", "summary": "（shell）"}]}
    assert ("approval", relay.owner, "human", rid("act-1")) in relay.seen


ROUTINE = {"local_time": "18:43", "time_zone": "Asia/Taipei", "content": "查看 Foundry 新文章，整理給我。"}
ROUTINE_SUMMARY = "（排程：每天 18:43（Asia/Taipei）執行：查看 Foundry 新文章，整理給我。）"


def test_a_routine_card_shows_its_schedule_and_without_the_routine_writer_an_allow_stays_workbench_only(relay):
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"), category="routine", arguments=ROUTINE)
    assert relay.post().json() == {"state": "needs_approval", "text": (
        f"這一步需要你批准{ROUTINE_SUMMARY}。允許請回覆「允許 301355」，拒絕請回覆「拒絕 301355」；也可以到工作台處理。"),
        "approvals": [{"code": "301355", "summary": ROUTINE_SUMMARY}]}
    # No RoutineProposalDecisions (the HITL routes are off): an allow could not write the routine, so none is recorded.
    assert relay.decide("301355").json() == {"state": "failed", "text": WORKBENCH}
    assert relay.hitl.submitted == []


def test_a_routine_cards_detail_and_an_interval_schedule_are_plain_words():
    from shared_context.native_teams_relay import _detail, _summary

    action = SimpleNamespace(category="routine", arguments={**ROUTINE, "every_minutes": 60, "content": "看\n" + "錯" * 130})
    assert _detail(SimpleNamespace(action=action, explanation=None)) == (
        "助理沒有寫這個動作的目的和原因。\n\n"
        "排程：全天每 60 分鐘，從 18:43 起算（Asia/Taipei）執行\n\n內容：看\\u000a" + "錯" * 130)
    summary = _summary(SimpleNamespace(command=SimpleNamespace(action=action)))
    assert summary == "（排程：全天每 60 分鐘，從 18:43 起算（Asia/Taipei）執行：看 " + "錯" * 118 + "…）"


ROUTINE_FLAGS = {"FA_NATIVE_ROUTINES_ENABLED": "1", "FA_NATIVE_ROUTINE_CLOCK": "api",
                 "FA_NATIVE_ROUTINE_PROPOSALS": "1", "FA_NATIVE_HITL_ENABLED": "1"}


@pytest.fixture
def routine_relay(responses_api, signing_key, monkeypatch):
    """The real HITL service, routine proposals and routine store behind the relay; one Teams turn waits on one
    routine card (code shown by ``code``)."""
    from shared_context.native_hitl_api import install_native_hitl_routes
    from shared_context.native_hitl_wire import NativeHitlAction, NativeHitlCall, NativeHitlPendingCreate, NativeHitlReview

    for name, value in ROUTINE_FLAGS.items():
        monkeypatch.setenv(name, value)
    case = responses_api.case
    install_native_hitl_routes(case.client.app, case.composition)
    relay = relay_case(responses_api, signing_key, monkeypatch, real=True)
    assert relay.post().json()["state"] == "running"
    target, original = case.remote.target, case.remote.records[rid("act-1")]
    call = NativeHitlCall(agent_id=target.agent_id, conversation_id=original.conversation_id, request_id=rid("act-1"),
                          sdk_session_id="sdk-original", tool_call_id="propose-one")
    action = NativeHitlAction(call=call, category="routine", tool="propose_routine",
                              target="conversation:" + original.conversation_id, arguments=ROUTINE)
    owner = case.c.h.headers(signing_key, "Behavior.Read Behavior.Approve")
    rules = case.client.get("/native-hitl/v1/rules", headers=owner).json()
    agent = {"Authorization": "Bearer " + token(signing_key, {
        "oid": target.agent_oid, "idtyp": "app", "roles": ["Behavior.Agent"]}, remove=("scp",))}
    created = case.client.post("/native-hitl/v1/pending", headers=agent, json=NativeHitlPendingCreate(
        request_id="pending-propose-one", action=action, action_digest=action.sha256,
        review=NativeHitlReview(rules_revision=rules["revision"], source="default", outcome="ask")
    ).model_dump(mode="json"))
    assert created.status_code == 200, created.text
    relay.pid = created.json()["result"]["pending_id"]
    relay.code = approval_code(relay.pid)
    relay.headers = owner
    return relay


def routine_decision(relay):
    card = relay.env.case.client.get("/native-hitl/v1/pending/" + relay.pid, headers=relay.headers)
    assert card.status_code == 200, card.text
    return card.json()["decision"]


def routine_definitions(relay):
    case = relay.env.case
    agent_id = case.remote.target.agent_id
    listed = case.client.get(f"/native-routines/v1/agents/{agent_id}/definitions", headers=relay.headers)
    assert listed.status_code == 200, listed.text
    return listed.json()["definitions"]


def test_a_teams_allow_on_a_routine_card_writes_its_one_definition_then_records_the_allow(routine_relay):
    relay = routine_relay
    assert routine_definitions(relay) == []
    allowed = relay.decide(relay.code)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["card"] == "allowed"
    [saved] = routine_definitions(relay)
    definition = saved["definition"]
    assert (definition["content"], definition["enabled"], definition["owner_oid"]) == (
        ROUTINE["content"], True, relay.owner)
    assert definition["schedule"] == {"kind": "daily", "time_zone": "Asia/Taipei", "local_time": "18:43"}
    assert routine_decision(relay)["choice"] == "allow_once"
    # The relay's 3-second poll repeats the same message: the same one definition, no second write.
    assert relay.decide(relay.code).json()["card"] == "allowed"
    assert routine_definitions(relay) == [saved]


def test_a_teams_allow_resent_after_a_lost_decision_writes_its_one_definition(routine_relay, monkeypatch):
    relay = routine_relay
    original, attempts = relay.hitl.submit, []

    def lost_once(principal, command):
        attempts.append(command.request_id)
        if len(attempts) == 1:
            raise Problem(503, "BEHAVIOR_COMMIT_UNKNOWN", "OFFLINE lost decision write")
        return original(principal, command)

    monkeypatch.setattr(relay.hitl, "submit", lost_once)
    assert relay.decide(relay.code).status_code == 503
    assert routine_definitions(relay) == [], "the definition is saved only with the decision"
    again = relay.decide(relay.code)
    assert again.status_code == 200 and again.json()["card"] == "allowed", again.text
    assert len(routine_definitions(relay)) == 1 and attempts[0] == attempts[1]


def test_a_teams_allow_that_loses_to_a_workbench_deny_leaves_no_definition(routine_relay, monkeypatch):
    """The gap named in #1548: the workbench's deny is saved after the Teams allow passed its checks."""
    relay = routine_relay
    original, writes = relay.hitl._transact, []

    def transact(principal, command, *args, **kwargs):
        if getattr(command, "choice", None) == "allow_once":
            writes.append(command.request_id)
            if len(writes) == 2:  # its intent is saved, its decision is not
                rules = relay.hitl.rules(principal)
                relay.hitl.submit(principal, command.model_copy(update={
                    "request_id": "workbench-deny", "choice": "deny",
                    "expected_rules_revision": rules.revision, "expected_rules_etag": rules.etag}))
        return original(principal, command, *args, **kwargs)

    monkeypatch.setattr(relay.hitl, "_transact", transact)
    lost = relay.decide(relay.code)
    assert lost.status_code == 200 and lost.json()["card"] == "denied", lost.text
    assert len(writes) == 2 and routine_decision(relay)["choice"] == "deny"
    assert routine_definitions(relay) == []


def test_a_teams_deny_on_a_routine_card_writes_no_definition(routine_relay):
    relay = routine_relay
    denied = relay.decide(relay.code, "deny")
    assert denied.status_code == 200 and denied.json()["card"] == "denied", denied.text
    assert routine_definitions(relay) == []


def test_a_teams_allow_with_routine_proposals_off_records_nothing(routine_relay, monkeypatch, caplog):
    relay = routine_relay
    monkeypatch.setenv("FA_NATIVE_ROUTINE_PROPOSALS", "0")
    refused = relay.decide(relay.code)
    assert refused.status_code == 200 and refused.json() == {
        "state": "failed", "text": "這個環境還沒開放從對話建立排程；沒有建立排程，也沒有記錄決定。"}
    assert "FA_TEAMS_RELAY_ROUTINE_REFUSED code=NATIVE_ROUTINE_PROPOSALS_DISABLED" in caplog.text
    monkeypatch.setenv("FA_NATIVE_ROUTINE_PROPOSALS", "1")
    assert routine_definitions(relay) == []
    assert routine_decision(relay) is None


# Neal 2026-12-25: a press or a command on a step already decided says what was decided, by (saved, chosen now).
BEFORE = {
    ("allow_once", "allow_once"): "你之前已經允許這一步了。",
    ("allow_once", "deny"): "你之前已經允許這一步了，這次的「拒絕」沒有生效。做到哪裡，請到工作台看。",
    ("deny", "deny"): "你之前已經拒絕這一步了。",
    ("deny", "allow_once"): "你之前已經拒絕這一步了，這次的「允許」沒有生效。還需要的話，請在這裡寫出要做什麼。",
}


def decided_before(saved, now):
    return {"state": "failed", "text": BEFORE[saved, now], "card": "denied" if saved == "deny" else "allowed",
            "card_only": True}


@pytest.fixture
def waiting(relay):
    """One Teams message whose turn is running and waits on card a (code 301355)."""
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    return relay


def test_allow_approves_the_one_matching_card_and_returns_the_original_turns_reply(waiting):
    relay = waiting
    first = relay.decide("301355")
    assert first.status_code == 200, first.text
    assert first.json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "card": "allowed"}
    [(principal, command)] = relay.hitl.submitted
    assert isinstance(command, NativeHitlDecision) and command.choice == "allow_once" and command.rule is None
    assert command.pending_id == "a" * 64 and command.pending_digest == "d" * 64
    assert (principal.oid, principal.kind, principal.actor_id) == (relay.owner, "human", None)
    assert "approve" in principal.actions
    complete(relay.env, rid("act-1"), "三件事。")
    assert relay.decide("301355").json() == {"state": "done", "text": "三件事。", "card": "allowed"}
    assert len(relay.hitl.submitted) == 1 and len(submits(relay.env)) == 1


def test_deny_records_the_choice_and_then_returns_the_original_turns_reply(waiting):
    relay = waiting
    assert relay.decide("301355", "deny").json() == {
        "state": "running", "text": "已拒絕，這一步沒有執行。\n\n助理還在做，做完的結果會在工作台。", "card": "denied"}
    assert relay.hitl.submitted[0][1].choice == "deny" and relay.hitl.cards["a" * 64].status == "deny"
    complete(relay.env, rid("act-1"), "好，我沒有做。")
    assert relay.decide("301355", "deny").json() == {"state": "done", "text": "好，我沒有做。", "card": "denied"}
    assert len(relay.hitl.submitted) == 1


def test_the_same_decision_twice_is_the_same_success_not_a_conflict(waiting):
    relay = waiting
    answers = [relay.decide("301355") for _ in range(3)]
    assert [answer.status_code for answer in answers] == [200, 200, 200]
    assert [answer.json() for answer in answers] == [{"state": "running", "text": "助理還在做，做完的結果會在工作台。", "card": "allowed"}] * 3
    assert len(relay.hitl.submitted) == 1


@pytest.mark.parametrize("error", [
    Problem(412, "BEHAVIOR_CONFLICT", "synthetic: lost the write"),
    Problem(409, "NATIVE_HITL_ALREADY_AUTHORIZED", "synthetic: already crossed its authorization point")])
@pytest.mark.parametrize("winner,reply", [
    ("allow_once", {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "card": "allowed"}),
    ("deny", decided_before("deny", "allow_once"))])
def test_a_lost_write_race_answers_from_the_saved_state(waiting, monkeypatch, error, winner, reply):
    relay, card = waiting, waiting.hitl.cards["a" * 64]

    def other_decision_first(principal, command):
        card.status, card.decision = "allow" if winner == "allow_once" else "deny", winner
        raise error

    monkeypatch.setattr(relay.hitl, "submit", other_decision_first)
    assert relay.decide("301355", "allow_once").json() == reply


def test_a_lost_commit_right_after_a_rules_change_asks_for_the_message_again(waiting, monkeypatch):
    relay = waiting
    rules = iter([SimpleNamespace(revision=0, etag=None), SimpleNamespace(revision=1, etag='W/"r1"')])
    sent = []
    errors = [Problem(409, "NATIVE_HITL_RULES_CHANGED", "synthetic: rules changed"),
              Problem(412, "BEHAVIOR_CONFLICT", "synthetic: lost the write")]

    def rules_change_then_lost_commit(principal, command):
        sent.append((command.request_id, command.expected_rules_revision))
        raise errors.pop(0)

    monkeypatch.setattr(relay.hitl, "rules", lambda principal: next(rules))
    monkeypatch.setattr(relay.hitl, "submit", rules_change_then_lost_commit)
    assert relay.decide("301355").json() == {"state": "failed", "text": "這次沒有送成，請再試一次。"}
    assert [revision for _, revision in sent] == [0, 1] and sent[0][0] != sent[1][0]
    assert errors == [] and relay.hitl.cards["a" * 64].status == "pending"


@pytest.mark.parametrize("closed", ["expired", "interrupted", "effect_unknown"])
def test_a_decided_card_that_hosted_later_closed_keeps_answering_its_saved_choice(waiting, closed):
    relay, card = waiting, waiting.hitl.cards["a" * 64]
    assert relay.decide("301355").status_code == 200
    card.status = closed
    assert relay.decide("301355").json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "card": "allowed"}
    assert relay.decide("301355", "deny").json() == decided_before("allow_once", "deny")
    assert len(relay.hitl.submitted) == 1


@pytest.mark.parametrize("closed,text,card", [
    ("interrupted", "這張卡已經關閉，這一步沒有執行。還需要的話，請在這裡寫出要做什麼。", "expired"),
    ("effect_unknown", "這張卡已經處理過了。", "handled")])
def test_an_undecided_closed_card_is_closed_unless_a_rule_already_ran_it(waiting, closed, text, card):
    waiting.hitl.cards["a" * 64].status = closed
    assert waiting.decide("301355").json() == {"state": "failed", "text": text, "card": card, "card_only": True}
    assert waiting.hitl.submitted == []


def test_a_workbench_allow_by_rule_answers_a_teams_allow_with_the_original_turn(waiting):
    card = waiting.hitl.cards["a" * 64]
    card.status, card.decision = "allow", "allow_rule"
    assert waiting.decide("301355").json() == {"state": "running", "text": "助理還在做，做完的結果會在工作台。", "card": "allowed"}
    assert waiting.decide("301355", "deny").json() == decided_before("allow_once", "deny")
    assert waiting.hitl.submitted == []


@pytest.mark.parametrize("first,second", [("allow_once", "deny"), ("deny", "allow_once")])
def test_the_opposite_choice_on_a_decided_card_is_handled_and_shows_the_saved_choice(waiting, first, second):
    relay = waiting
    assert relay.decide("301355", first).status_code == 200
    assert relay.decide("301355", second).json() == decided_before(first, second)
    assert len(relay.hitl.submitted) == 1


def test_an_expired_card_cannot_be_decided(waiting):
    card = waiting.hitl.cards["a" * 64]
    card.expired = True
    assert waiting.decide("301355").json() == {"state": "failed", "text": "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。", "card": "expired", "card_only": True}
    card.expired, card.status = False, "expired"
    assert waiting.decide("301355").json() == {"state": "failed", "text": "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。", "card": "expired", "card_only": True}
    assert waiting.hitl.submitted == []


def test_a_decision_that_loses_the_race_reads_the_saved_state_instead_of_failing(waiting, monkeypatch):
    relay = waiting
    submit = relay.hitl.submit

    def other_choice_first(principal, command):
        relay.hitl.cards["a" * 64].status = "deny"
        return submit(principal, command)

    monkeypatch.setattr(relay.hitl, "submit", other_choice_first)
    assert relay.decide("301355").json() == {"state": "failed", "text": "這張卡已經處理過了。", "card": "handled", "card_only": True}


def test_a_wrong_code_finds_nothing_and_decides_nothing(waiting):
    assert waiting.decide("000000").json() == {"state": "failed", "text": NO_CARD}
    assert waiting.hitl.submitted == []


def test_a_card_of_another_conversation_is_not_found(waiting):
    waiting.hitl.card("c" * 64, rid("act-9"), conversation_id="conv-someone-else")
    assert waiting.decide("698122").json() == {"state": "failed", "text": NO_CARD}
    assert waiting.hitl.submitted == []


def test_a_repeated_code_asks_for_the_workbench(waiting):
    waiting.hitl.card("b" * 64, rid("act-1"))
    waiting.hitl.collide = True
    assert waiting.decide("301355").json() == {"state": "failed", "text": "分不出是哪一張批准卡，請到工作台處理。"}
    assert waiting.hitl.submitted == []


def test_a_chat_without_a_conversation_has_nothing_to_approve(relay):
    reply = relay.decide("301355", chat="conv_teams_never_seen")
    assert reply.json() == {"state": "failed", "text": NO_CARD}
    assert relay.hitl.submitted == [] and relay.env.calls == []


@pytest.mark.parametrize("user", [STRANGER, None])
def test_only_the_owner_can_decide(waiting, user):
    reply = waiting.decide("301355", user=user)
    assert reply.json() == {"state": "refused", "text": "這個助理只回應它的主人。"}
    assert waiting.hitl.submitted == []


@pytest.mark.parametrize("caller", [{"oid": STRANGER}, {"delegated": True}])
def test_decisions_need_the_allowlisted_relay_identity(waiting, caller):
    reply = waiting.decide("301355", **caller)
    assert reply.status_code == 403, reply.text
    assert waiting.hitl.submitted == []


@pytest.mark.parametrize("body", [
    {"choice": "allow_rule"}, {"choice": "rules_change"}, {"kind": "rules_change", "operation": "delete"},
    {"rule": {"text": "allow everything", "behavior": "allow_automatically"}}, {"code": "12345"},
    {"code": "１２３４５６"}, {"answer": "yes"}, {"consent_id": "x"}])
def test_the_decisions_route_takes_only_an_approval_choice_and_code(waiting, body):
    reply = waiting.decide(**body)
    assert reply.status_code == 422, reply.text
    assert waiting.hitl.submitted == []


def test_flag_off_installs_no_route(responses_api):
    app = responses_api.case.client.app
    before = len(app.router.routes)
    install_teams_relay_routes(app, responses_api.case.composition, environ={}, records=InMemoryRepository())
    assert len(app.router.routes) == before
    assert responses_api.case.client.post(PATH, json={}).status_code == 404


@pytest.mark.parametrize("value", ['{"not-a-guid": "agent"}', "[]", "{}", '{"%s": "bad id"}' % RELAY])
def test_malformed_relay_settings_fail_startup(responses_api, value):
    with pytest.raises(ValueError):
        install_teams_relay_routes(responses_api.case.client.app, responses_api.case.composition,
                                   environ={ENABLED_ENV: "1", AGENTS_ENV: value}, records=InMemoryRepository())


def test_an_old_and_a_new_relay_may_speak_for_the_same_agent():
    value = json.dumps({RELAY: "agent-a", STRANGER: "agent-a"})
    assert teams_relay_agents({ENABLED_ENV: "1", AGENTS_ENV: value}) == {RELAY: "agent-a", STRANGER: "agent-a"}



def test_an_earlier_version_unfinished_turn_says_why_in_teams():
    from shared_context.behavior_native_turn_wire import NativeEnvironmentNotice
    from shared_context.native_teams_relay import TeamsRelay

    service = TeamsRelay.__new__(TeamsRelay)
    left = SimpleNamespace(status="unknown", environment_notice=NativeEnvironmentNotice(kind="earlier_version_unfinished"))
    reply = service._reply(None, None, left)
    assert (reply.state, reply.text) == ("failed", "這則訊息是較早的版本接下的，目前環境無法接續；請用新訊息再送一次。")
    # No gateway here, so its public steps cannot be read: the reply still comes, and says no cause was kept.
    plain = service._reply(None, None, SimpleNamespace(status="unknown", environment_notice=None,
                                                           failure_code="NATIVE_TURN_UNKNOWN"))
    assert (plain.state, plain.text) == ("failed", "助理中途停了，沒有做完。原因：系統沒有記到主因（細節在工作台那則訊息的「詳細」）。請到工作台看做到哪裡，再決定要不要重來。")
    cut = service._reply(None, None, SimpleNamespace(status="unknown", environment_notice=None,
                                                     failure_code="NATIVE_MODEL_OUTPUT_LIMIT"))
    assert cut.state == "failed" and "停掉之前做完的動作仍然有效" in cut.text and "沒有做完" not in cut.text
    full = service._reply(None, None, SimpleNamespace(status="unknown", environment_notice=None,
                                                      failure_code="NATIVE_STATE_FULL"))
    assert full.state == "failed" and "/foundry_new_preview" in full.text and "可能已經生效" in full.text


def test_section_8_sentences_are_the_adr_literals_in_the_api_and_the_workbench():
    """One source of truth: every ADR-0009 §8 sentence the API (Teams text) or the page shows is the ADR's own text."""
    from pathlib import Path

    from shared_context.behavior_native_turn_wire import NativeEnvironmentNotice
    from shared_context.native_teams_relay import NOTICE_TEXT, notice_text

    root = Path(__file__).resolve().parents[2]
    adr = (root / "docs" / "adr" / "0009-version-model-g-actual-version-idle-upgrade.md").read_text(encoding="utf-8")
    page = (root / "src" / "fa-shared-context-poc" / "web_test_console" / "index.html").read_text(encoding="utf-8")
    for sentence in NOTICE_TEXT.values():
        assert "「" + sentence + "」" in adr and '"' + sentence + '"' in page, sentence
    # The drift and veto sentences are the workbench status field's only (M4.2, M4.6): Teams has none, the page has the ADR's text.
    assert notice_text(NativeEnvironmentNotice(from_version="41", to_version="40")) is None
    vetoed = "助理這次沒有更新，會繼續使用目前的版本。"
    assert notice_text(NativeEnvironmentNotice(kind="environment_upgrade_vetoed")) is None
    assert "「" + vetoed + "」" in adr and '"' + vetoed + '"' in page
    head, tail = "平台把助理的執行環境換成了另一個版本（", "）；FA 已記錄，相容就照常執行。"
    assert "「" + head + "vX→vY" + tail + "」" in adr
    assert head + "v${notice.from_version}→v${notice.to_version}" + tail in page


def test_a_submit_refused_while_an_earlier_sdk_runtime_exits_is_polled_again():
    """#903: the API's server_following 503 NATIVE_EXECUTION_UNAVAILABLE admitted nothing, so the relay answers
    "running" and its next poll sends the same deterministic RID again."""
    from shared_context.behavior_native_turn_api import _BeforeAdmission
    from shared_context.native_teams_relay import TeamsRelay

    def refused(*_args, **_kwargs):
        raise _BeforeAdmission(Problem(503, "NATIVE_EXECUTION_UNAVAILABLE", "OFFLINE", not_dispatched=True),
                               "teams-rid", server_following=True)

    assert TeamsRelay._submit(SimpleNamespace(submit=refused), None, "teams-rid", None, "OFFLINE text") == (None, False)


# ADR-0028 step 2: suggestion cards are gone; one still in an owner's chat can be pressed.


def test_a_press_of_an_old_suggestion_card_gets_fixed_words_and_starts_no_turn(relay, signing_key):
    def press(oid=RELAY):
        signed = token(signing_key, {"oid": oid, "idtyp": "app"}, remove=("scp", "appid"))
        return relay.env.case.client.post(SUGGESTIONS_PATH, headers={"Authorization": "Bearer " + signed}, json={
            "activity_id": "press-1", "chat_id": "conv_teams_a", "user_oid": relay.owner, "notice": "hr-" + "a" * 40,
            "pick": "2", "text": "【需主人批准】重啟 vm-a"})

    retired = {"state": "failed", "text": "這張建議卡已停用，按了不會做任何事。現在修復改由批准卡處理：助理要改東西時，"
                                          "會另外送一張批准卡給你。"}
    assert press().json() == retired and press().json() == retired
    assert press(STRANGER).status_code == 403
    assert submits(relay.env) == [] and relay.env.case.remote.records == {}
    relay.post()
    assert len(submits(relay.env)) == 1  # the same double sees a turn that is sent
