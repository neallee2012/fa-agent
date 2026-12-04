"""ADR-0020 PR1: the background card report. Signed local HTTP into the real HITL routes and CAS; the Team data Table,
the behavior Table and the review model are offline doubles. No Teams, relay or Azure."""

import asyncio
from datetime import timedelta
import json

import httpx
import pytest
from fastapi import FastAPI

from conftest import InMemoryRepository
from shared_context.errors import Problem
from shared_context.native_card_notice import CardNotice, CardNotices, install_card_notice_routes, notice_key
from shared_context.native_hitl_runtime import NativeHitlClient
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, NATIVE_HITL_PREFIX
from shared_context.native_teams_relay import CHAT_PARTITION
from test_m3_auth import jwk_client, signing_key
from test_native_hitl import create_pending, decision, hitl, post, proposal
from test_native_hitl_h2 import human_decide, pending_view, permit
from test_native_routine_hitl import routine_gate

PATH = NATIVE_HITL_PREFIX + "/card-notices"


@pytest.fixture
def notices(hitl):
    hitl.records = InMemoryRepository()
    install_card_notice_routes(hitl.app, hitl.composition, environ={CARD_NOTICE_ENV: "1"}, records=hitl.records)
    hitl.notices = CardNotices(hitl.app.state.native_hitl, hitl.records)
    return hitl


def report(c, pid, principal=None):
    return c.client.post(PATH, json={"pending_id": pid}, headers=c.headers(c.agent if principal is None else principal))


def stored(c, pid):
    partition = CHAT_PARTITION.format(tenant=c.agent.tenant_id, team=c.agent.team)
    record = c.records.data.get((partition, notice_key(pid)))
    return None if record is None else CardNotice.model_validate_json(json.dumps(record.payload))


def card(c, **kwargs):
    _, result = create_pending(c, **kwargs)
    return result["pending_id"]


def test_off_by_default_and_on_only_with_its_dependencies(hitl):
    for environ in ({}, {CARD_NOTICE_ENV: "0"}):
        app = FastAPI()
        install_card_notice_routes(app, object(), environ=environ)
        assert not any(getattr(route, "path", None) == PATH for route in app.routes)
    with pytest.raises(ValueError, match=CARD_NOTICE_ENV):
        install_card_notice_routes(FastAPI(), hitl.composition, environ={CARD_NOTICE_ENV: "true"})
    with pytest.raises(ValueError, match="FA_NATIVE_HITL_ENABLED"):
        install_card_notice_routes(FastAPI(), hitl.composition, environ={CARD_NOTICE_ENV: "1"},
                                   records=InMemoryRepository())


def test_a_card_is_reported_only_after_sixty_seconds_by_the_api_clock(notices):
    c = notices
    pid = card(c)
    c.now += timedelta(seconds=59)
    response = report(c, pid)
    assert (response.status_code, response.json()) == (202, {"state": "not_yet"})
    assert stored(c, pid) is None
    c.now += timedelta(seconds=1)
    response = report(c, pid)
    assert (response.status_code, response.json()) == (202, {"state": "sending"})
    # Nothing sends to Teams yet, so the claim ends as an Agent without a notifying relay.
    assert stored(c, pid).model_dump(include={"state", "attempts", "reason"}) == {
        "state": "gave_up", "attempts": 1, "reason": "no_reference"}
    assert report(c, pid).json() == {"state": "gave_up", "reason": "no_reference"}


@pytest.mark.parametrize("case,status,code", [
    ("another_agent", 403, "NATIVE_HITL_SCOPE_DENIED"),
    ("another_team", 403, "NATIVE_HITL_SCOPE_DENIED"),
    ("owner", 403, "NATIVE_HITL_AGENT_ONLY"),
    ("interactive", 409, "CARD_NOTICE_NOT_BACKGROUND"),
    ("expired", 410, "NATIVE_HITL_EXPIRED"),
    ("decided", 409, "NATIVE_HITL_STATE_CONFLICT"),
    ("unknown", 404, "NATIVE_HITL_NOT_FOUND"),
])
def test_only_the_waiting_agent_of_a_live_background_card_can_report_it(notices, case, status, code):
    c = notices
    principal = {"another_agent": c.other_agent, "another_team": c.other_team, "owner": c.owner}.get(case, c.agent)
    if case == "interactive":
        command = proposal(c).model_copy(update={"wait": "interactive"})
        pid = post(c, "/pending", command, c.agent).json()["result"]["pending_id"]
    else:
        _, result = create_pending(c)
        pid = "0" * 64 if case == "unknown" else result["pending_id"]
        if case == "decided":
            assert post(c, "/decisions", decision(c, result)).status_code == 200
    c.now += timedelta(seconds=601 if case == "expired" else 61)
    response = report(c, pid, principal)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert c.records.data == {}


def test_a_card_with_less_than_a_minute_left_is_given_up_not_announced(notices):
    c = notices
    pid = card(c)
    c.now += timedelta(seconds=541)
    assert report(c, pid).json() == {"state": "gave_up", "reason": "expired"}
    assert stored(c, pid).attempts == 0


def test_two_api_replicas_claim_one_card_once(notices):
    c = notices
    pid = card(c)
    c.now += timedelta(seconds=61)
    first, second = CardNotices(c.app.state.native_hitl, c.records), CardNotices(c.app.state.native_hitl, c.records)
    create, claims = c.records.create, []

    def create_after_the_other_replica(partition, key, payload):
        # The other replica's create lands between this one's read and its own create.
        c.records.create = create
        claims.append(second.report(c.agent, pid))
        return create(partition, key, payload)

    c.records.create = create_after_the_other_replica
    claims.append(first.report(c.agent, pid))
    assert sorted(attempt for _, attempt in claims) == [0, 1]
    assert {reply.state for reply, _ in claims} == {"sending"}
    assert stored(c, pid).attempts == 1


def test_an_unsettled_claim_is_taken_again_after_its_lease_at_most_three_times(notices):
    c = notices
    pid = card(c)
    c.now += timedelta(seconds=60)
    assert c.notices.report(c.agent, pid)[1] == 1
    c.now += timedelta(seconds=10)
    reply, attempt = c.notices.report(c.agent, pid)
    assert (reply.state, attempt) == ("sending", 0)
    for attempt in (2, 3):
        c.now += timedelta(seconds=121)
        assert c.notices.report(c.agent, pid)[1] == attempt
    c.now += timedelta(seconds=121)
    reply, attempt = c.notices.report(c.agent, pid)
    assert (reply.state, reply.reason, attempt) == ("gave_up", "failed", 0)
    # The card itself still waits: a report changes no approval record.
    assert c.app.state.native_hitl.read(c.agent, pid).status == "pending"


def test_an_unsettled_claim_near_expiry_is_given_up(notices):
    c = notices
    pid = card(c)
    c.now += timedelta(seconds=60)
    assert c.notices.report(c.agent, pid)[1] == 1
    c.now += timedelta(seconds=481)
    reply, attempt = c.notices.report(c.agent, pid)
    assert (reply.state, reply.reason, attempt) == ("gave_up", "expired", 0)


def test_a_sent_notice_is_never_sent_again_or_given_up(notices):
    c = notices
    pid = card(c)
    partition = CHAT_PARTITION.format(tenant=c.agent.tenant_id, team=c.agent.team)
    sent = CardNotice(pending_id=pid, agent_id="native-a", state="sent", attempts=1, relay_oid="relay-one",
                      shown=True, sent_at=c.now + timedelta(seconds=61))
    c.records.create(partition, notice_key(pid), sent.model_dump(mode="json"))
    for seconds in (61, 480):
        c.now += timedelta(seconds=seconds)
        assert report(c, pid).json() == {"state": "sent"}
        assert stored(c, pid) == sent


def test_only_the_current_claim_settles_the_row(notices):
    c = notices
    pid = card(c)
    c.now += timedelta(seconds=60)
    c.notices.report(c.agent, pid)
    c.now += timedelta(seconds=121)
    assert c.notices.report(c.agent, pid)[1] == 2
    c.notices.deliver(c.agent, pid, 1)
    assert (stored(c, pid).state, stored(c, pid).attempts) == ("sending", 2)
    c.notices.deliver(c.agent, pid, 2)
    assert (stored(c, pid).state, stored(c, pid).reason) == ("gave_up", "no_reference")


def test_a_card_settled_before_delivery_ends_as_expired(notices):
    c = notices
    _, result = create_pending(c)
    pid = result["pending_id"]
    c.now += timedelta(seconds=60)
    assert c.notices.report(c.agent, pid)[1] == 1
    assert post(c, "/decisions", decision(c, result)).status_code == 200
    c.notices.deliver(c.agent, pid, 1)
    assert (stored(c, pid).state, stored(c, pid).reason) == ("gave_up", "expired")


def test_a_stored_row_with_the_wrong_shape_is_refused(notices):
    c = notices
    pid = card(c)
    partition = CHAT_PARTITION.format(tenant=c.agent.tenant_id, team=c.agent.team)
    c.records.create(partition, notice_key(pid), {"kind": "fa_card_notice", "pending_id": pid, "agent_id": "native-a",
                                                  "state": "sent", "attempts": 1})
    c.now += timedelta(seconds=61)
    assert report(c, pid).status_code == 502


def test_card_notice_rows_keep_only_the_fields_of_their_state():
    pid = "a" * 64
    for fields in ({"state": "sending", "attempts": 0, "lease_at": "2026-12-04T00:00:00Z"},
                   {"state": "sending", "attempts": 1},
                   {"state": "gave_up", "attempts": 1},
                   {"state": "sent", "attempts": 1, "relay_oid": "relay-one", "shown": True},
                   {"state": "gave_up", "attempts": 1, "reason": "failed", "shown": False}):
        with pytest.raises(ValueError):
            CardNotice.model_validate_json(json.dumps({"pending_id": pid, "agent_id": "native-a", **fields}))


# Hosted: the wait that holds the card sends the report.


def notice_gate(hitl, tmp_path, monkeypatch, *, enabled=True, answer=None):
    """A scheduled turn's real NativeHitlRuntime against the real API; ``answer`` replaces the API's card notice reply."""
    if enabled:
        monkeypatch.setenv(CARD_NOTICE_ENV, "1")
    case = routine_gate(hitl, tmp_path)
    case.gate.slow_poll_seconds = 0.005
    case.reports = []

    def api(request):
        if request.url.path.endswith("/card-notices"):
            case.reports.append(json.loads(request.content)["pending_id"])
            if answer is not None:
                return answer()
        result = hitl.client.request(request.method, request.url.path, content=request.content, headers=request.headers)
        return httpx.Response(result.status_code, content=result.content, headers=result.headers)

    case.gate.client = NativeHitlClient("https://api.offline.invalid", lambda: hitl.headers(hitl.agent)["Authorization"][7:],
                                        transport=httpx.MockTransport(api))
    case.client = case.gate.client
    return case


async def reports_reach(case, count):
    async with asyncio.timeout(10):
        while len(case.reports) < count:
            await asyncio.sleep(0.005)
    await asyncio.sleep(0.05)  # a few more polls: no report beyond the expected one
    return len(case.reports)


def test_a_scheduled_wait_reports_its_card_and_still_takes_the_owner_decision(notices, tmp_path, monkeypatch):
    c = notices
    case = notice_gate(c, tmp_path, monkeypatch)

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        c.now += timedelta(seconds=59)
        await asyncio.sleep(0.05)
        assert case.reports == []
        c.now += timedelta(seconds=2)
        assert await reports_reach(case, 1) == 1
        # The first reply was "sending", so the next report is a minute later and reads the settled row.
        c.now += timedelta(seconds=61)
        assert await reports_reach(case, 2) == 2
        c.now += timedelta(seconds=61)
        assert await reports_reach(case, 2) == 2
        human_decide(case, view, "allow_once")
        assert (await waiting)[0]
        await case.gate.close()

    asyncio.run(check())
    assert case.reports == [case.reports[0]] * 2
    assert (stored(c, case.reports[0]).state, stored(c, case.reports[0]).reason) == ("gave_up", "no_reference")


def test_a_report_does_not_wait_for_a_control_write_in_flight(notices, tmp_path, monkeypatch):
    c = notices
    case = notice_gate(c, tmp_path, monkeypatch)

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        async with case.gate._write_lock:
            c.now += timedelta(seconds=61)
            assert await reports_reach(case, 1) == 1
        human_decide(case, view, "deny")
        assert not (await waiting)[0]
        await case.gate.close()

    asyncio.run(check())


@pytest.mark.parametrize("answer,retried", [
    (None, True),  # the route is not installed below: an API without it answers 404
    (lambda: httpx.Response(500, json={"error": {"code": "OFFLINE"}}), True),
    (lambda: (_ for _ in ()).throw(httpx.ConnectError("offline")), True),
    (lambda: httpx.Response(412, json={"error": {"code": "BEHAVIOR_CONFLICT"}}), True),
    (lambda: httpx.Response(429, json={"error": {"code": "THROTTLED"}}), True),
    (lambda: httpx.Response(409, json={"error": {"code": "CARD_NOTICE_NOT_BACKGROUND"}}), False),
    (lambda: httpx.Response(202, json={"unexpected": True}), True),
])
def test_a_failed_report_never_changes_the_wait_or_its_expiry(hitl, tmp_path, monkeypatch, answer, retried):
    case = notice_gate(hitl, tmp_path, monkeypatch, answer=answer)

    async def check():
        waiting = asyncio.create_task(permit(case))
        await pending_view(case)
        hitl.now += timedelta(seconds=61)
        assert await reports_reach(case, 1) == 1
        hitl.now += timedelta(seconds=61)
        assert await reports_reach(case, 2 if retried else 1) == (2 if retried else 1)
        hitl.now += timedelta(seconds=480)
        assert await waiting == (False, "NATIVE_HITL_EXPIRED")
        await case.gate.close()

    asyncio.run(check())


@pytest.mark.parametrize("enabled", [False, True])
def test_no_report_when_off_or_for_a_person_s_own_turn(notices, tmp_path, monkeypatch, enabled):
    from test_native_hitl_h2 import setup_gate

    c = notices
    if enabled:
        monkeypatch.setenv(CARD_NOTICE_ENV, "1")
        case = setup_gate(c, tmp_path)  # an interactive turn: the person who asked is the owner
        case.gate.slow_poll_seconds = 0.005
    else:
        case = notice_gate(c, tmp_path, monkeypatch, enabled=False)

    async def check():
        waiting = asyncio.create_task(permit(case))
        view = await pending_view(case)
        c.now += timedelta(seconds=121)
        await asyncio.sleep(0.05)
        human_decide(case, view, "deny")
        assert not (await waiting)[0]
        await case.gate.close()

    asyncio.run(check())
    observed = getattr(case, "reports", None)
    if observed is None:
        observed = [path for _, path, _ in case.client.observed if path.endswith("/card-notices")]
    assert observed == []
    assert c.records.data == {}
