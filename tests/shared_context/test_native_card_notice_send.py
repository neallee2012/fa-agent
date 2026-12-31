"""ADR-0020 PR4: the API wakes the Agent's notify relay and sends the card notice. Signed local HTTP into the real HITL
routes and CAS; the Team data Table, the behavior Table, the relay's HTTP and the managed identity token are offline
doubles. No Teams, relay or Azure."""

import copy
from datetime import timedelta
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from conftest import InMemoryRepository
from shared_context.native_card_notice import (
    MAX_SHOWN, NOTICE_BYTES, WORKBENCH_URL_ENV, CardNotice, NoticeCard, fit, install_card_notice_routes, notice_key,
    notice_size, notice_text, workbench_url,
)
from shared_context.native_hitl_attention import approval_code
from shared_context.native_hitl_wire import CARD_NOTICE_ENV, NATIVE_HITL_PREFIX, NativeHitlExplanation
from shared_context.native_teams_reach import NOTIFY_RELAYS_ENV, RelayReference, TeamsReach, reach_key
from shared_context.native_teams_relay import AGENTS_ENV, CHAT_PARTITION, ENABLED_ENV, relay_step
from test_m3_auth import HUMAN_OID, jwk_client, signing_key
from relay_source import relay_source
from test_native_hitl import create_pending, decision, hitl, post, proposal

PATH = NATIVE_HITL_PREFIX + "/card-notices"
RELAY = "11111111-2222-3333-4444-555555555555"
OTHER_RELAY = "66666666-7777-8888-9999-000000000000"
URL = "https://project.offline.invalid/agents/relay-a/endpoint/protocols/invocations"
REFERENCE = {"serviceUrl": "https://smba.offline.invalid/teams/", "bot": {"id": "28:bot"},
             "conversation": {"id": "a:personal", "tenantId": "tenant", "conversationType": "personal"}}


class Token:
    def __init__(self):
        self.scopes = []

    def get_token(self, scope):
        self.scopes.append(scope)
        return SimpleNamespace(token="api-managed-identity-token")


def environ(**extra):
    values = {CARD_NOTICE_ENV: "1", ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: "native-a", OTHER_RELAY: "native-b"}),
              NOTIFY_RELAYS_ENV: json.dumps({"native-a": {"relay_oid": RELAY, "invocations_url": URL}})}
    values.update(extra)
    return {key: value for key, value in values.items() if value is not None}


def open_card_scan(c):
    """The behavior Table's key-range query, one page per call; the shared FakeTable has none."""
    c.scans = []

    def query_entities(*, query_filter, parameters, select, results_per_page, raw_request_hook, **options):
        assert query_filter == "PartitionKey eq @partition and RowKey ge @start and RowKey lt @end"
        c.scans.append((parameters["start"], parameters["end"]))
        rows = sorted((copy.deepcopy(entity) for (_table, partition, key), entity in c.table.backing.rows.items()
                       if partition == parameters["partition"] and parameters["start"] <= key < parameters["end"]),
                      key=lambda entity: entity["RowKey"])

        def pages(continuation_token=None):
            offset = 0 if continuation_token is None else int(continuation_token["RowKey"])
            end = min(offset + results_per_page, len(rows))
            raw_request_hook(SimpleNamespace(http_request=SimpleNamespace(
                method="GET", url=c.table.url + "/Behavior", body=None)))
            token = {"PartitionKey": parameters["partition"], "RowKey": str(end)} if end < len(rows) else None
            return Pages(iter([iter(rows[offset:end])]), token)

        return SimpleNamespace(by_page=pages)

    c.table.query_entities = query_entities


class Pages:
    def __init__(self, pages, token):
        self.pages, self.continuation_token = pages, token

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.pages)


def install(c, env):
    open_card_scan(c)
    c.records, c.token, c.calls, c.answers = InMemoryRepository(), Token(), [], []

    def relay(request):
        c.calls.append(request)
        answer = c.answers.pop(0) if c.answers else (lambda: httpx.Response(200, json={"state": "sent"}))
        return answer()

    service = c.app.state.native_hitl
    scope = service.resolve_agent
    # The Team registry's scope carries the owner oid; the shared fixture's stand-in leaves it out.
    service.resolve_agent = lambda agent_id: SimpleNamespace(**vars(scope(agent_id)), human_oid=HUMAN_OID)
    install_card_notice_routes(c.app, c.composition, environ=env, records=c.records, credential=c.token,
                               relay_transport=httpx.MockTransport(relay))
    c.partition = CHAT_PARTITION.format(tenant=c.agent.tenant_id, team=c.agent.team)
    return c


@pytest.fixture
def notify(hitl):
    c = install(hitl, environ())
    TeamsReach(c.records, c.partition, "native-a", reach_key(RELAY, "native-a", HUMAN_OID)).remember(
        RelayReference.model_validate(REFERENCE), 1)
    return c


def report(c, pid, principal=None):
    return c.client.post(PATH, json={"pending_id": pid}, headers=c.headers(c.agent if principal is None else principal))


def stored(c, pid):
    record = c.records.data.get((c.partition, notice_key(pid)))
    return None if record is None else CardNotice.model_validate_json(json.dumps(record.payload))


def card(c, n=1, **kwargs):
    _, result = create_pending(c, call_id=f"tool-{n}", request_id=f"pending-{n}", **kwargs)
    return result["pending_id"]


def big_card(c, n, size):
    command = proposal(c, call_id=f"tool-{n}", request_id=f"pending-{n}")
    action = command.action.model_copy(update={"arguments": {"command": "x" * size}})
    command = command.model_copy(update={"action": action, "action_digest": action.sha256})
    response = post(c, "/pending", command, c.agent)
    assert response.status_code == 200, response.text
    return response.json()["result"]["pending_id"]


def sent_bodies(c):
    return [json.loads(request.content) for request in c.calls]


def test_a_notice_reaches_the_relay_with_the_card_and_is_sent_only_after_it_confirms(notify):
    c = notify
    pid = card(c)
    c.now += timedelta(seconds=60)
    seen = []
    c.answers.append(lambda: seen.append(stored(c, pid).model_dump(include={"state", "shown"}))
                     or httpx.Response(200, json={"state": "sent"}))
    assert report(c, pid).json() == {"state": "sending"}
    assert seen == [{"state": "sending", "shown": None}]
    [request] = c.calls
    assert (str(request.url), request.headers["authorization"]) == (
        URL + "?api-version=v1", "Bearer api-managed-identity-token")
    assert c.token.scopes == ["https://ai.azure.com/.default"]
    assert json.loads(request.content) == {"kind": "card_notice", "reference": REFERENCE, "cards": [{
        "code": approval_code(pid), "tool": "shell", "target": "助理的電腦",
        "arguments": {"command": "echo synthetic", "cwd": "synthetic-workspace"}, "minutes_left": 9}], "more": 0}
    notice = stored(c, pid)
    assert (notice.state, notice.relay_oid, notice.shown, notice.attempts, notice.sent_at) == (
        "sent", RELAY, True, 1, c.now)
    assert report(c, pid).json() == {"state": "sent"}
    assert len(c.calls) == 1


def test_the_workbench_link_goes_with_the_notice_only_when_set(hitl):
    c = install(hitl, environ(**{WORKBENCH_URL_ENV: "https://workbench.offline.invalid/fa"}))
    TeamsReach(c.records, c.partition, "native-a", reach_key(RELAY, "native-a", HUMAN_OID)).remember(
        RelayReference.model_validate(REFERENCE), 1)
    pid = card(c)
    c.now += timedelta(seconds=60)
    report(c, pid)
    assert sent_bodies(c)[0]["workbench_url"] == "https://workbench.offline.invalid/fa"


@pytest.mark.parametrize("value", ["http://workbench.invalid", "https://", "https://a.invalid/?x=1",
                                   "https://user:pw@a.invalid", "https://a.invalid/#x"])
def test_a_workbench_url_that_is_not_plain_https_stops_startup(hitl, value):
    with pytest.raises(ValueError, match=WORKBENCH_URL_ENV):
        install(hitl, environ(**{WORKBENCH_URL_ENV: value}))


def test_a_workbench_on_the_owners_machine_is_no_link_for_teams():
    """The Teams relay refuses a whole message whose link is not https."""
    own = {WORKBENCH_URL_ENV: "http://127.0.0.1:8797"}
    assert (workbench_url(own), workbench_url(own, local=True)) == (None, "http://127.0.0.1:8797")


def test_the_relay_map_needs_the_api_identity(hitl):
    with pytest.raises(ValueError, match=NOTIFY_RELAYS_ENV):
        install_card_notice_routes(hitl.app, hitl.composition, environ=environ(), records=InMemoryRepository())


@pytest.mark.parametrize("case", ["map_unset", "agent_not_in_map", "no_reach"])
def test_without_a_relay_or_an_address_a_card_gives_up_as_no_reference_and_nothing_is_called(hitl, case):
    env = environ(**{NOTIFY_RELAYS_ENV: None} if case == "map_unset" else {NOTIFY_RELAYS_ENV: json.dumps(
        {"native-b": {"relay_oid": OTHER_RELAY, "invocations_url": URL}})} if case == "agent_not_in_map" else {})
    c = install(hitl, env)
    pid = card(c)
    c.now += timedelta(seconds=60)
    assert report(c, pid).json() == {"state": "sending"}
    assert (stored(c, pid).state, stored(c, pid).reason) == ("gave_up", "no_reference")
    assert c.calls == [] and c.token.scopes == []
    assert report(c, pid).json() == {"state": "gave_up", "reason": "no_reference"}


def test_blocked_is_final_and_never_retried(notify):
    c = notify
    pid = card(c)
    c.now += timedelta(seconds=60)
    c.answers.append(lambda: httpx.Response(200, json={"state": "blocked"}))
    report(c, pid)
    assert (stored(c, pid).state, stored(c, pid).reason) == ("gave_up", "blocked")
    for _ in range(3):
        c.now += timedelta(seconds=121)
        assert report(c, pid).json() == {"state": "gave_up", "reason": "blocked"}
    assert len(c.calls) == 1


@pytest.mark.parametrize("answer", [
    lambda: httpx.Response(503, json={"error": "unavailable"}),
    lambda: httpx.Response(502, json={"state": "sent"}),  # only a 200 from the relay itself confirms
    lambda: httpx.Response(501),
    lambda: httpx.Response(403),
    lambda: httpx.Response(200, json={"state": "failed"}),
    lambda: httpx.Response(200, json={"state": "maybe"}),
    lambda: (_ for _ in ()).throw(httpx.ReadTimeout("offline")),
])
def test_an_unconfirmed_send_is_left_to_the_lease_and_gives_up_after_three_attempts(notify, answer):
    c = notify
    pid = card(c)
    c.now += timedelta(seconds=60)
    c.answers.extend([answer] * 3)
    report(c, pid)
    for attempt in (2, 3):
        assert (stored(c, pid).state, stored(c, pid).attempts, stored(c, pid).shown) == ("sending", attempt - 1, None)
        c.now += timedelta(seconds=10)
        assert report(c, pid).json() == {"state": "sending"}  # inside the lease: no second call
        assert len(c.calls) == attempt - 1
        c.now += timedelta(seconds=111)
        report(c, pid)
    c.now += timedelta(seconds=121)
    assert report(c, pid).json() == {"state": "gave_up", "reason": "failed"}
    assert len(c.calls) == 3
    # The card itself still waits and expires as before.
    assert c.app.state.native_hitl.read(c.agent, pid).status == "pending"


def test_a_lost_token_is_an_unknown_outcome(notify):
    c = notify
    c.token.get_token = lambda scope: (_ for _ in ()).throw(RuntimeError("no identity"))
    pid = card(c)
    c.now += timedelta(seconds=60)
    report(c, pid)
    assert (stored(c, pid).state, c.calls) == ("sending", [])


def test_a_card_decided_between_the_claim_and_the_send_is_not_sent(notify):
    c = notify
    _, result = create_pending(c)
    pid = result["pending_id"]
    c.now += timedelta(seconds=60)
    create = c.records.create

    def decide_right_after_the_claim(partition, key, payload):
        stored_row = create(partition, key, payload)
        c.records.create = create
        assert post(c, "/decisions", decision(c, result)).status_code == 200
        return stored_row

    c.records.create = decide_right_after_the_claim
    assert report(c, pid).json() == {"state": "sending"}
    assert (stored(c, pid).state, stored(c, pid).reason, c.calls) == ("gave_up", "expired", [])


def test_a_card_that_runs_into_its_last_minute_before_the_send_is_not_sent(notify):
    c = notify
    pid = card(c)
    c.now += timedelta(seconds=539)
    create = c.records.create

    def time_passes_after_the_claim(partition, key, payload):
        stored_row = create(partition, key, payload)
        c.records.create = create
        c.now += timedelta(seconds=2)
        return stored_row

    c.records.create = time_passes_after_the_claim
    assert report(c, pid).json() == {"state": "sending"}
    assert (stored(c, pid).state, stored(c, pid).reason, c.calls) == ("gave_up", "expired", [])


def test_a_claim_whose_lease_is_nearly_spent_does_not_call_the_relay(notify):
    c = notify
    pid = card(c)
    c.now += timedelta(seconds=60)
    create = c.records.create

    def a_slow_start_after_the_claim(partition, key, payload):
        stored_row = create(partition, key, payload)
        c.records.create = create
        c.now += timedelta(seconds=51)  # less of the 120 s lease left than one relay call may take
        return stored_row

    c.records.create = a_slow_start_after_the_claim
    report(c, pid)
    assert (stored(c, pid).state, stored(c, pid).attempts, c.calls) == ("sending", 1, [])
    c.now += timedelta(seconds=70)
    report(c, pid)
    assert (stored(c, pid).state, stored(c, pid).attempts, len(c.calls)) == ("sent", 2, 1)


def test_a_reply_with_more_than_the_state_is_still_that_state(notify):
    c = notify
    pid = card(c)
    c.now += timedelta(seconds=60)
    c.answers.append(lambda: httpx.Response(200, json={"state": "blocked", "subCode": "MessageWritesBlocked"}))
    report(c, pid)
    assert (stored(c, pid).state, stored(c, pid).reason) == ("gave_up", "blocked")


def test_an_unknown_outcome_leaves_merged_cards_to_their_own_reports(notify):
    c = notify
    first, second = card(c, 1), card(c, 2)
    c.now += timedelta(seconds=60)
    c.answers.append(lambda: httpx.Response(503))
    report(c, first)
    assert [(stored(c, pid).state, stored(c, pid).attempts) for pid in (first, second)] == [("sending", 1)] * 2
    c.now += timedelta(seconds=121)
    report(c, second)
    assert sent_bodies(c)[1]["cards"][0]["code"] == approval_code(second)
    assert (stored(c, second).state, stored(c, second).attempts) == ("sent", 2)


def test_two_api_replicas_reporting_one_card_wake_the_relay_once(notify):
    c = notify
    pid = card(c)
    c.now += timedelta(seconds=61)
    create, statuses = c.records.create, []

    def create_after_the_other_replica(partition, key, payload):
        # The other replica's report, with its background send, lands between this one's read and its create.
        c.records.create = create
        statuses.append(report(c, pid).json())
        return create(partition, key, payload)

    c.records.create = create_after_the_other_replica
    statuses.append(report(c, pid).json())
    assert statuses == [{"state": "sending"}, {"state": "sent"}]
    assert len(c.calls) == 1
    assert (stored(c, pid).state, stored(c, pid).attempts) == ("sent", 1)


MERGE_CASES = {
    # (companion created this many seconds after the reported card, report this long after it, setup, merged)
    "same_minute": (30, 90, None, True),
    "a_minute_after_exactly": (60, 120, None, True),
    "earlier_same_minute": (-60, 60, None, True),
    "more_than_a_minute_after": (61, 130, None, False),
    "more_than_a_minute_before": (-61, 60, None, False),
    "not_waited_a_minute": (30, 60, None, False),
    "half_a_second_short_of_a_minute_waited": (30.5, 90, None, False),
    "less_than_a_minute_left": (-50, 500, None, False),
    "half_a_second_short_of_a_minute_left": (-50, 490.5, None, False),
    "interactive_with_the_background_wait": (10, 90, "short_interactive", False),
    "another_agent": (10, 90, "another_agent", False),
    "interactive": (10, 90, "interactive", False),
    "decided": (10, 90, "decided", False),
    "already_noticed": (10, 90, "already_noticed", False),
}


def companion_card(c, setup):
    command, principal = proposal(c, call_id="tool-2", request_id="pending-2"), c.agent
    if setup == "another_agent":
        command = proposal(c, call_id="tool-2", request_id="pending-2", agent_id="native-b", rid="rid-two",
                           principal=c.other_agent)
        principal = c.other_agent
    elif setup in {"interactive", "short_interactive"}:
        if setup == "short_interactive":
            # FA_NATIVE_HITL_INTERACTIVE_TTL_SECONDS may equal the background wait; the card is still never merged.
            service = c.app.state.native_hitl
            service.wait_seconds = {**service.wait_seconds, "interactive": service.wait_seconds["background"]}
        command = command.model_copy(update={"wait": "interactive"})
    response = post(c, "/pending", command, principal)
    assert response.status_code == 200, response.text
    return response.json()["result"]


@pytest.mark.parametrize("case", MERGE_CASES)
def test_cards_of_the_same_agent_from_the_same_minute_share_one_notice(notify, case):
    c = notify
    offset, at, setup, merged = MERGE_CASES[case]
    start = c.now + timedelta(seconds=max(0, -offset))
    for when in sorted((0, offset)):
        c.now = start + timedelta(seconds=when)
        if when == offset and offset != 0:
            other = companion_card(c, setup)
        else:
            trigger = card(c)
    companion = other["pending_id"]
    if setup == "decided":
        assert post(c, "/decisions", decision(c, other)).status_code == 200
    if setup == "already_noticed":
        c.records.create(c.partition, notice_key(companion), CardNotice(
            pending_id=companion, agent_id="native-a", state="gave_up", attempts=1, reason="failed").model_dump(
                mode="json"))
    before = stored(c, companion)
    c.now = start + timedelta(seconds=at)
    assert report(c, trigger).json() == {"state": "sending"}
    [body] = sent_bodies(c)
    assert [shown["code"] for shown in body["cards"]] == (
        [approval_code(trigger), approval_code(companion)] if merged else [approval_code(trigger)])
    assert body["more"] == 0
    if merged:
        assert (stored(c, companion).state, stored(c, companion).shown, stored(c, companion).attempts) == (
            "sent", True, 1)
    else:
        assert stored(c, companion) == before


def test_at_most_five_cards_carry_a_code_and_the_rest_go_to_the_workbench(notify):
    c = notify
    pids = []
    for n in range(1, 8):
        pids.append(card(c, n))
        c.now += timedelta(seconds=1)
    c.now += timedelta(seconds=60)
    report(c, pids[0])
    [body] = sent_bodies(c)
    assert ([shown["code"] for shown in body["cards"]], body["more"]) == (
        [approval_code(pid) for pid in pids[:MAX_SHOWN]], 2)
    assert [stored(c, pid).shown for pid in pids] == [True] * MAX_SHOWN + [False] * 2
    assert {stored(c, pid).state for pid in pids} == {"sent"}


def test_a_card_too_long_for_the_message_is_counted_not_shown(notify):
    c = notify
    first, second = big_card(c, 1, 6_000), big_card(c, 2, 6_000)
    c.now += timedelta(seconds=60)
    report(c, first)
    [body] = sent_bodies(c)
    assert ([shown["code"] for shown in body["cards"]], body["more"]) == ([approval_code(first)], 1)
    assert (stored(c, first).shown, stored(c, second).shown) == (True, False)


def test_a_single_card_longer_than_the_message_sends_only_the_workbench_pointer(notify):
    c = notify
    pid = big_card(c, 1, 12_000)
    c.now += timedelta(seconds=60)
    report(c, pid)
    [body] = sent_bodies(c)
    assert (body["cards"], body["more"]) == ([], 1)
    assert (stored(c, pid).state, stored(c, pid).shown) == ("sent", False)


def test_the_message_bound_is_24000_utf16_bytes_inclusive():
    def cards(size):
        return {"a": NoticeCard(code="123456", tool="shell", target="t", arguments={"c": "x" * size}, minutes_left=9)}

    size = next(n for n in range(10_000, 13_000) if notice_size(list(cards(n).values()), 0, None) >= NOTICE_BYTES - 1)
    exact = size + (NOTICE_BYTES - notice_size(list(cards(size).values()), 0, None)) // 2
    assert notice_size(list(cards(exact).values()), 0, None) == NOTICE_BYTES
    assert list(fit(cards(exact), None)) == ["a"]
    assert list(fit(cards(exact + 1), None)) == []
    # Non-BMP text counts two UTF-16 units.
    assert notice_size([NoticeCard(code="123456", tool="t", target="t", arguments={"c": "😀"}, minutes_left=1)], 0, None) \
        == notice_size([NoticeCard(code="123456", tool="t", target="t", arguments={"c": "ab"}, minutes_left=1)], 0, None)


def test_the_notice_shows_the_arguments_as_canonical_json():
    card = NoticeCard(code="123456", tool="t", target="t", arguments={"b": 1, "a": {"d": [2], "c": "x y"}},
                      minutes_left=1)
    assert '參數：{"a":{"c":"x y","d":[2]},"b":1}\n' in notice_text([card], 0, None)


def test_a_sent_notice_never_moves_and_its_card_is_not_merged_again(notify):
    c = notify
    first = card(c, 1)
    second = card(c, 2)
    c.now += timedelta(seconds=60)
    report(c, first)
    assert stored(c, second).state == "sent"
    c.now += timedelta(seconds=430)
    assert report(c, second).json() == {"state": "sent"}
    assert len(c.calls) == 1


def test_no_log_line_carries_the_card_content(notify, caplog):
    c = notify
    pid = big_card(c, 1, 100)
    c.now += timedelta(seconds=60)
    with caplog.at_level("DEBUG"):
        report(c, pid)
    text = caplog.text
    assert "xxxxxxxx" not in text and "synthetic-workspace" not in text and "smba" not in text
    assert "FA_CARD_NOTICE_WOKE agent_id=native-a cards=1 shown=1 state=sent" in text


def test_the_api_measures_the_exact_wording_and_escaping_the_relay_sends():
    """The relay (src/fa-teams-relay/main.py) words the notice; the API's copy must stay identical or the size bound
    would judge a different text than the one sent."""
    import ast
    from pathlib import Path

    from shared_context import native_card_notice, native_teams_relay

    relay = ast.parse((Path(__file__).resolve().parents[2] / "src" / "fa-teams-relay" / "main.py").read_text("utf-8"))
    names = ("NOTICE_HEAD", "NOTICE_CARD", "NOTICE_STEP", "NOTICE_PURPOSE", "NOTICE_REASON", "NOTICE_UNSAID",
             "NOTICE_MORE", "NOTICE_WORKBENCH", "NOTICE_WORKBENCH_NO_URL")
    constants = {target.id: ast.literal_eval(node.value) for node in relay.body if isinstance(node, ast.Assign)
                 for target in node.targets if isinstance(target, ast.Name) and target.id in names}
    copies = {**vars(native_teams_relay), **vars(native_card_notice)}
    assert constants == {name: copies[name] for name in names}
    [relay_visible] = [node for node in relay.body if isinstance(node, ast.FunctionDef) and node.name == "visible"]
    api = ast.parse(Path(native_teams_relay.__file__).read_text("utf-8"))
    [api_visible] = [node for node in api.body if isinstance(node, ast.FunctionDef) and node.name == "visible"]
    assert ast.unparse(relay_visible.body[-1]) == ast.unparse(api_visible.body[-1])
    [relay_shown] = [node for node in relay.body if isinstance(node, ast.FunctionDef) and node.name == "shown_arguments"]
    [api_shown] = [node for node in api.body if isinstance(node, ast.FunctionDef) and node.name == "shown_arguments"]
    assert ast.unparse(relay_shown.body[-1]) == ast.unparse(api_shown.body[-1])
    assert native_card_notice.visible("a\nb\u202e") == "a\\u000ab\\u202e"
    assert native_card_notice.visible("a\u2028b\u2029") == "a\\u2028b\\u2029"


ARM = {"request": {"scope": {"type": "ResourceGroup", "subscriptionId": "s", "resourceGroupName": "rg-1"},
                   "providerNamespace": "Microsoft.Compute",
                   "resourceSegments": [{"resourceType": "virtualMachines", "resourceName": "vm-1"}]}}


SAID = NativeHitlExplanation(purpose="重新開機\n恢復服務。", reason=" 15:47 告警；\u202eVM 已停止。")


def arm_card(c, n=1):
    command = proposal(c, call_id=f"tool-{n}", request_id=f"pending-{n}")
    action = command.action.model_copy(update={"arguments": ARM})
    command = command.model_copy(update={"action": action, "action_digest": action.sha256, "explanation": SAID})
    response = post(c, "/pending", command, c.agent)
    assert response.status_code == 200, response.text
    return response.json()["result"]["pending_id"]


@pytest.mark.parametrize("more,url", [(0, None), (2, "https://workbench.offline.invalid/")])
def test_the_relays_own_code_takes_the_notice_and_words_it_as_the_api_measured(more, url):
    from shared_context.native_card_notice import RelayCardNotice

    cards = (NoticeCard(code="123456", tool="shell", target="/srv\n", arguments={"b": "x\u202e", "a": [1]}, minutes_left=9),
             NoticeCard(code="654321", tool="arm-execute", target="arm/arm-execute", arguments=ARM, minutes_left=3,
                        subject="vm-1（rg-1）", explanation=SAID))
    body = RelayCardNotice(reference=REFERENCE, cards=cards, more=more, workbench_url=url)
    taken = relay_source().NOTICE.validate_json(body.model_dump_json())
    assert [card.subject for card in taken.cards] == [None, "vm-1（rg-1）"]
    said = re.sub(r"\d\d-\d\d \d\d:\d\d", "00-00 00:00", taken.text())  # measured before the time is known, as long
    assert said == notice_text(cards, more, url)
    assert "目的：重新開機 恢復服務。\n原因：15:47 告警；\\u202eVM 已停止。\n工具：" in taken.text()


def test_a_card_names_its_azure_resource_and_says_why_and_an_older_relay_gets_the_notice_without_that(notify, caplog):
    c = notify
    pid, plain = arm_card(c, 1), card(c, 2)
    c.answers += [lambda: httpx.Response(422, json={"error": "body"}), lambda: httpx.Response(200, json={"state": "sent"})]
    c.now += timedelta(seconds=60)
    report(c, pid)
    first, second = sent_bodies(c)
    assert [item.get("subject") for item in first["cards"]] == ["vm-1（rg-1）", None]
    assert [item.get("explanation") for item in first["cards"]] == [SAID.model_dump(), None]
    for item in first["cards"]:
        item.pop("subject", None)
        item.pop("explanation", None)
    assert second == first
    assert (stored(c, pid).state, stored(c, plain).state) == ("sent", "sent")
    assert "FA_CARD_NOTICE_RELAY status=422 state=None" in caplog.text


def test_a_resource_name_longer_than_the_relay_takes_is_left_out_of_the_step(notify):
    request = {**ARM["request"], "resourceSegments": [{"resourceType": "virtualMachines", "resourceName": "v" * 2048}]}
    command = proposal(notify)
    action = command.action.model_copy(update={"arguments": {"request": request}})
    assert relay_step(command.model_copy(update={"action": action})).subject is None


def test_a_notice_an_older_relay_knows_is_not_sent_again_after_a_422(notify):
    c = notify
    c.answers.append(lambda: httpx.Response(422, json={"error": "too_long"}))
    pid = card(c)
    c.now += timedelta(seconds=60)
    report(c, pid)
    assert len(c.calls) == 1 and stored(c, pid).state == "sending"


def test_a_relay_that_refuses_the_older_notice_too_is_called_no_more(notify):
    c = notify
    c.answers += [lambda: httpx.Response(422)] * 3
    pid = arm_card(c)
    c.now += timedelta(seconds=60)
    report(c, pid)
    assert len(c.calls) == 2 and stored(c, pid).state == "sending"


def test_an_older_relay_slow_to_start_still_gets_the_notice_under_a_new_lease(notify):
    """Nobody reports a detached card again, and the 422 of a relay that was starting comes late."""
    c = notify

    def slow():
        c.now += timedelta(seconds=60)
        return httpx.Response(422)

    c.answers.append(slow)
    pid = arm_card(c)
    c.now += timedelta(seconds=60)
    report(c, pid)
    assert len(c.calls) == 2 and stored(c, pid).state == "sent"


def test_a_claim_taken_over_meanwhile_sends_no_older_notice(notify):
    c = notify
    pid = arm_card(c)
    c.now += timedelta(seconds=60)

    def taken_over():
        record = c.records.data[(c.partition, notice_key(pid))]
        c.records.replace(c.partition, notice_key(pid), {**record.payload, "attempts": 2}, record.etag)
        return httpx.Response(422)

    c.answers.append(taken_over)
    report(c, pid)
    assert len(c.calls) == 1 and stored(c, pid).attempts == 2


def test_one_row_failing_to_settle_still_settles_the_other_cards_in_the_notice(notify):
    from shared_context.errors import Problem

    c = notify
    first, second = card(c, 1), card(c, 2)
    c.now += timedelta(seconds=60)
    replace = c.records.replace

    def replace_failing_first(partition, key, payload, etag):
        if key == notice_key(first) and json.loads(json.dumps(payload)).get("state") == "sent":
            raise Problem(503, "TEAM_DATA_UNAVAILABLE", "synthetic")
        return replace(partition, key, payload, etag)

    c.records.replace = replace_failing_first
    report(c, first)
    assert len(c.calls) == 1
    assert stored(c, first).state == "sending"
    assert (stored(c, second).state, stored(c, second).shown) == ("sent", True)


def test_a_stale_claim_claims_no_other_card(notify):
    c = notify
    first, second = card(c, 1), card(c, 2)
    c.now += timedelta(seconds=60)
    token = c.token.get_token

    def token_after_the_lease(*args, **kwargs):
        c.now += timedelta(seconds=31)  # past the call budget: this claim may no longer send
        return token(*args, **kwargs)

    c.token.get_token = token_after_the_lease
    report(c, first)
    assert c.calls == []
    assert stored(c, second) is None
