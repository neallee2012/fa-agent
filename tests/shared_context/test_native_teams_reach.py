"""ADR-0020 PR2: ``TeamsReach`` rows from the relay routes and the ``FA_TEAMS_NOTIFY_RELAYS`` map (fake Table only)."""

import hashlib
import json
import logging

import pytest

from conftest import InMemoryRepository
from shared_context.errors import Problem
from shared_context.native_teams_reach import (
    NOTIFY_RELAYS_ENV, NotifyRelay, RelayReference, TeamsReach, notify_relays,
)
from shared_context.native_teams_relay import AGENTS_ENV, ENABLED_ENV, install_teams_relay_routes
from test_native_teams_relay import RELAY, STRANGER, relay, relay_case, rid, submits  # noqa: F401
from test_m3_auth import jwk_client, signing_key  # noqa: F401
from test_native_responses_api import responses_api  # noqa: F401
from test_native_turn_api import native_api  # noqa: F401
from test_conversation_transfer_startup import synthetic_standing_v1  # noqa: F401
from instruction_flow_helpers import instruction_models  # noqa: F401

URL = "https://relay.example.test/api/projects/p/agents/fa-teams-relay-a-activity/endpoint/protocols/invocations"
CHAT = "conv_teams_a"
TENANT = "0e0e0e0e-0000-4000-8000-0000000000dd"


def reference(chat=CHAT, *, kind="personal", service="https://smba.example.test/teams/"):
    return {"serviceUrl": service, "conversation": {"id": chat, "tenantId": TENANT, "conversationType": kind},
            "bot": {"id": "28:relay-app"}}


@pytest.fixture
def reach(responses_api, signing_key, monkeypatch):
    """``RELAY`` is the Agent's notify relay; ``STRANGER`` is allowlisted for the same Agent but not registered."""
    agent = responses_api.case.remote.target.agent_id
    return relay_case(responses_api, signing_key, monkeypatch, {
        ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: agent, STRANGER: agent}),
        NOTIFY_RELAYS_ENV: json.dumps({agent: {"relay_oid": RELAY, "invocations_url": URL}})})


def rows(records):
    return {key: (partition, record.payload) for (partition, key), record in records.data.items()
            if key.startswith("tz-")}


def expected_key(case, relay_oid=RELAY):
    agent = case.env.case.remote.target.agent_id
    return "tz-" + hashlib.sha256(f"{relay_oid}|{agent}|{case.owner}".encode()).hexdigest()[:40]


def test_an_owner_message_through_the_notify_relay_keeps_its_personal_chat_address(reach):
    response = reach.post(reference=reference())
    assert response.json() == {"state": "running", "text": "這一輪還在跑，完成後結果在工作台。"}
    key = expected_key(reach)
    chat_partition = next(partition for (partition, row) in reach.records.data if row.startswith("tc-"))
    assert rows(reach.records) == {key: (chat_partition, {
        "schema": "fa-teams-reach-v1", "key": key, "agent_id": reach.env.case.remote.target.agent_id,
        "reference": reference(), "at": reach.now[0]})}


def test_an_approval_command_keeps_the_address_too(reach):
    response = reach.decide(reference=reference())
    assert response.status_code == 200, response.text
    assert list(rows(reach.records)) == [expected_key(reach)]


def test_the_body_without_a_reference_is_answered_as_before_and_writes_nothing(reach):
    assert reach.post().json() == {"state": "running", "text": "這一輪還在跑，完成後結果在工作台。"}
    assert reach.decide().status_code == 200
    assert rows(reach.records) == {}


@pytest.mark.parametrize("path", ["post", "decide"])
def test_a_message_not_from_the_owner_writes_no_address(reach, path):
    response = getattr(reach, path)(user=STRANGER, reference=reference())
    assert response.json() == {"state": "refused", "text": "這個助理只回應它的主人。"}
    assert rows(reach.records) == {}


def test_an_allowlisted_relay_not_registered_for_notices_writes_no_address(reach):
    response = reach.post(oid=STRANGER, reference=reference())
    assert response.json()["state"] == "running"
    assert rows(reach.records) == {}


def test_without_the_notify_map_no_address_is_written(relay):
    assert relay.post(reference=reference()).json()["state"] == "running"
    assert rows(relay.records) == {}


@pytest.mark.parametrize("bad", [reference(kind="groupChat"), reference(kind="channel"), reference(chat="other_chat"),
                                 {**reference(), "channelId": "msteams"}, reference(service="http://smba.example.test/"),
                                 {**reference(), "bot": {"id": "x" * 257}}],
                         ids=["group", "channel", "other-chat", "extra-field", "not-https", "too-long"])
def test_an_address_that_is_not_this_personal_chat_is_refused_before_any_turn(reach, bad):
    assert reach.post(reference=bad).status_code == 422
    assert reach.decide(reference=bad).status_code == 422
    assert rows(reach.records) == {} and submits(reach.env) == []


def test_the_same_address_again_writes_nothing_and_a_new_one_replaces_it(reach):
    reach.post(reference=reference())
    written = reach.now[0]
    reach.now[0] += 60
    reach.post("act-2", reference=reference())
    assert rows(reach.records)[expected_key(reach)][1]["at"] == written
    moved = reference(service="https://smba.example.test/emea/")
    reach.post("act-3", reference=moved)
    stored = rows(reach.records)[expected_key(reach)][1]
    assert (stored["reference"], stored["at"]) == (moved, reach.now[0])


def test_a_table_that_keeps_failing_never_changes_the_reply(reach, monkeypatch, caplog):
    def refuse(*args):
        raise Problem(503, "TABLE_UNAVAILABLE", "synthetic")

    original_get = reach.records.get
    monkeypatch.setattr(reach.records, "get", lambda partition, key: refuse() if key.startswith("tz-")
                        else original_get(partition, key))
    caplog.set_level(logging.WARNING)
    assert reach.post(reference=reference()).json() == {"state": "running", "text": "這一輪還在跑，完成後結果在工作台。"}
    assert "FA_TEAMS_REACH_SKIPPED code=TABLE_UNAVAILABLE" in caplog.text


PARTITION, AGENT, KEY = "teams-chat-v1-t-team", "native-a", "tz-" + "0" * 40


class Racing(InMemoryRepository):
    """Before this writer's first write lands, ``other`` (another API replica) writes the same row."""

    def __init__(self, other):
        super().__init__()
        self.other, self.writes = other, []

    def _race(self):
        other, self.other = self.other, None
        if other is not None:
            other(self)

    def create(self, partition, key, payload):
        self._race()
        self.writes.append(payload["reference"]["serviceUrl"])
        return super().create(partition, key, payload)

    def replace(self, partition, key, payload, etag):
        self._race()
        self.writes.append(payload["reference"]["serviceUrl"])
        return super().replace(partition, key, payload, etag)


def address(service):
    return RelayReference.model_validate(reference(service=service))


def stored(records):
    return records.get(PARTITION, KEY).payload


def test_two_writers_at_once_both_go_through_compare_and_swap_and_the_newer_address_stays():
    records = Racing(lambda repo: TeamsReach(repo, PARTITION, AGENT, KEY).remember(address("https://a.test/"), 100))
    TeamsReach(records, PARTITION, AGENT, KEY).remember(address("https://b.test/"), 101)
    # b's create lost to a's; b read a's row again and replaced it by its ETag rather than failing or writing blind.
    assert records.writes == ["https://a.test/", "https://b.test/", "https://b.test/"]
    assert (stored(records)["reference"]["serviceUrl"], stored(records)["at"]) == ("https://b.test/", 101)


def test_an_older_message_that_loses_the_race_never_overwrites_a_newer_address():
    records = Racing(lambda repo: TeamsReach(repo, PARTITION, AGENT, KEY).remember(address("https://new.test/"), 200))
    TeamsReach(records, PARTITION, AGENT, KEY).remember(address("https://old.test/"), 150)
    assert (stored(records)["reference"]["serviceUrl"], stored(records)["at"]) == ("https://new.test/", 200)


def test_a_stored_row_of_another_shape_is_refused_not_overwritten():
    records = InMemoryRepository()
    records.create(PARTITION, KEY, {"schema": "fa-teams-reach-v1", "key": KEY, "agent_id": "native-b",
                                    "reference": reference(), "at": 1})
    with pytest.raises(Problem) as raised:
        TeamsReach(records, PARTITION, AGENT, KEY).remember(address("https://a.test/"), 2)
    assert raised.value.body["error"]["code"] == "TEAMS_REACH_INVALID"
    assert stored(records)["agent_id"] == "native-b"


AGENTS = {RELAY: "native-a", STRANGER: "native-b"}


def test_the_notify_map_is_parsed_and_unset_means_empty():
    assert notify_relays({}, AGENTS) == {}
    assert notify_relays({}, None) == {}
    raw = json.dumps({"native-a": {"relay_oid": RELAY, "invocations_url": URL}})
    assert notify_relays({NOTIFY_RELAYS_ENV: raw}, AGENTS) == {"native-a": NotifyRelay(RELAY, URL)}


@pytest.mark.parametrize("value", [
    {"native-a": {"relay_oid": STRANGER, "invocations_url": URL}},  # allowlisted, but for another Agent
    {"native-a": {"relay_oid": "0e0e0e0e-0000-4000-8000-000000000009", "invocations_url": URL}},  # not allowlisted
    {"native-a": {"relay_oid": RELAY.upper(), "invocations_url": URL}},
    {"native-a": {"relay_oid": RELAY, "invocations_url": "http://relay.example.test/invocations"}},
    {"native-a": {"relay_oid": RELAY, "invocations_url": URL + "?x=1"}},
    {"native-a": {"relay_oid": RELAY, "invocations_url": URL, "name": "extra"}},
    {"native-a": {"relay_oid": RELAY}},
    ["native-a"],
])
def test_a_map_that_does_not_narrow_the_relay_allowlist_stops_startup(value):
    with pytest.raises(ValueError, match=NOTIFY_RELAYS_ENV):
        notify_relays({NOTIFY_RELAYS_ENV: json.dumps(value)}, AGENTS)
    with pytest.raises(ValueError, match=NOTIFY_RELAYS_ENV):
        notify_relays({NOTIFY_RELAYS_ENV: "{not json"}, AGENTS)


def test_a_notify_map_with_relays_off_stops_startup():
    environ = {NOTIFY_RELAYS_ENV: json.dumps({"native-a": {"relay_oid": RELAY, "invocations_url": URL}})}
    with pytest.raises(ValueError, match=NOTIFY_RELAYS_ENV):
        install_teams_relay_routes(None, None, environ=environ)
