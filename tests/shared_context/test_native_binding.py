"""ADR-0009 phase 1: the API binding row records where an Agent's session is and which version it actually ran.

Recording only: no turn result changes, and no session is called for the row. The owner response carries the pending
slot notice (drift, or a switch's §8 notice) and, from phase 2c, the owner's route clears it by CAS after the
response was written. Platform I/O and Hosted are offline doubles."""

import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from azure.ai.projects.models import AgentSessionResource

from conftest import InMemoryRepository
from shared_context import behavior_native_sessions, behavior_native_turn_api, native_binding
from shared_context.behavior_assistant_wire import InstructionSubmit
from shared_context.behavior_foundry import FoundryHttpClient
from shared_context.behavior_native_sessions import NativeSessions, native_session_id, native_sessions
from shared_context.behavior_native_turn_api import NativeTurnGateway
from shared_context.behavior_native_turn_wire import (
    NOTICE_KINDS_HEADER, NOTICE_KINDS_VERSION, UPGRADE_WAITING_HEADER, UPGRADE_WAITING_VERSION, NativeEnvironmentNotice,
    NativeEnvironmentView, NativeReceipt, before_dispatch,
)
from shared_context.errors import Problem
from shared_context.native_binding import NativeBindingStore, binding_store
from test_native_turn_api import PREFIX, NativeTransport, native_api, submit
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key, token
from test_native_environment_api import environment_at
from test_native_responses_api import responses_api
from test_native_session_prepare_api import project_client

NOW = datetime(2026, 10, 13, 9, 30, tzinfo=timezone.utc)


class CountingRepository(InMemoryRepository):
    """Counts the Table writes; ``before_write`` lets another writer change the row first (a CAS race)."""

    def __init__(self):
        super().__init__()
        self.writes, self.before_write, self.fail_writes, self.fail_reads = [], None, 0, 0

    def get(self, team, row):
        if self.fail_reads:
            self.fail_reads -= 1
            raise Problem(503, "TABLE_UNAVAILABLE", "synthetic Table outage")
        return super().get(team, row)

    def _write(self, kind, team, row, payload, call):
        if self.before_write is not None:
            hook, self.before_write = self.before_write, None
            hook()
        if self.fail_writes:
            self.fail_writes -= 1
            raise Problem(503, "TABLE_UNAVAILABLE", "synthetic Table outage")
        result = call()
        self.writes.append((kind, payload))
        return result

    def create(self, team, row, payload):
        return self._write("create", team, row, payload, lambda: super(CountingRepository, self).create(team, row, payload))

    def replace(self, team, row, payload, etag):
        return self._write("replace", team, row, payload,
                           lambda: super(CountingRepository, self).replace(team, row, payload, etag))


# What this workbench bridge sends on every API request (`web_test_console/adapter.py`).
CONSOLE = {NOTICE_KINDS_HEADER: NOTICE_KINDS_VERSION, UPGRADE_WAITING_HEADER: UPGRADE_WAITING_VERSION}


@pytest.fixture
def bound(native_api, monkeypatch):
    case = native_api
    case.repository = CountingRepository()
    monkeypatch.setattr(native_binding, "TableRepository", lambda _client: case.repository)
    case.store = binding_store(case.composition)
    case.agent_id, case.sid = case.remote.target.agent_id, case.remote.target.session_id
    # A workbench bridge that decodes the phase 2c notice kinds and the 6a (c) note; ``old_bridge`` removes them again.
    case.headers = {**case.headers, **CONSOLE}
    return case


def old_bridge(case):
    """A bridge deployed before phase 2c (a deploy updates the API first): no notice-kinds header."""
    case.headers = {key: value for key, value in case.headers.items() if key not in CONSOLE}


def phase_2c_bridge(case):
    """A bridge deployed before phase 6a (c): the phase 2c header only."""
    case.headers = {key: value for key, value in case.headers.items() if key != UPGRADE_WAITING_HEADER}
    case.headers[NOTICE_KINDS_HEADER] = "2"


def row(case):
    return case.store.read(case.agent_id)


def claim(case, observed=None, created="41"):
    return case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version=created,
                            observed_version=observed)


def refusing_submit(case, monkeypatch, body, status=409):
    """Hosted refuses the submit itself (every other operation answers as before)."""
    remote = case.remote

    def route(request):
        if json.loads(request.content)["operation"] == "submit":
            remote.calls.append((request, None))
            return httpx.Response(status, json={"error": body})
        return remote(request)

    monkeypatch.setattr(case.foundry.http, "_transport", httpx.MockTransport(route))


def no_session_calls(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("a binding row read or write must not call any session")

    for name in ("_session_metadata", "_read_platform_session", "_latest_version_reader", "_metadata_sessions",
                 "_active_session", "_require_native_version"):
        monkeypatch.setattr(behavior_native_sessions, name, forbidden)
    for name in ("invoke_native", "stop_session", "create_session"):
        monkeypatch.setattr(FoundryHttpClient, name, forbidden)
    monkeypatch.setattr("shared_context.behavior_session_files.SessionFiles.__init__", forbidden)


def test_row_reads_and_writes_make_no_session_call(bound, monkeypatch):
    case = bound
    sessions = native_sessions(case.composition)
    client = case.foundry.for_target(case.remote.target)
    no_session_calls(monkeypatch)
    assert case.store.read(case.agent_id) is None
    claimed = sessions.observed_binding(client, version="41")
    assert (claimed.hosted_session_id, claimed.created_agent_version, claimed.observed.agent_version) == (
        case.sid, "41", "41")
    assert claimed.observed.source == "vm" and not claimed.drift and not claimed.notice_pending
    assert sessions.observed_binding(client, version="40").drift
    view = NativeEnvironmentView(
        agent_id=case.agent_id, request_id="follow", state="ready", previous_hosted_session_id=case.sid,
        previous_agent_version="41", hosted_session_id="fa-native-next", hosted_agent_version="42")
    sessions._switched(client, view)
    assert case.store.read(case.agent_id).hosted_session_id == "fa-native-next"
    assert [kind for kind, _ in case.repository.writes] == ["create", "replace", "replace"]


def test_first_submit_claims_the_current_sid_once(bound):
    case = bound
    assert submit(case).status_code == 202
    claimed = row(case)
    assert (claimed.hosted_session_id, claimed.created_agent_version) == (case.sid, "41")
    assert (claimed.observed.agent_version, claimed.observed.source) == ("41", "vm")
    assert not claimed.drift and not claimed.notice_pending and claimed.previous_sessions == ()
    case.remote.completed("native-rid")
    assert submit(case, rid="native-rid-2", conversation_id="native-cid").status_code == 202
    assert [kind for kind, _ in case.repository.writes] == ["create"]


def test_claim_race_keeps_one_row_and_the_second_reads_it_back(bound):
    case = bound
    case.repository.before_write = lambda: claim(case, observed="39")
    second = claim(case)
    assert second == row(case)
    assert (second.observed.agent_version, second.drift, second.notice_pending) == ("39", True, True)
    assert [kind for kind, _ in case.repository.writes] == ["create"]


def test_cas_conflict_reads_the_row_again_and_recomputes(bound):
    case = bound
    claim(case)
    # Another writer records 40 between this write's read and its replace: the 412 rereads, and 39 is then written
    # on top of 40 without setting the notice bit a second time (the flag was already set by that writer).
    case.repository.before_write = lambda: case.store.record_observed(
        case.agent_id, hosted_session_id=case.sid, agent_version="40", source="vm")
    recorded = case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="39", source="vm")
    assert recorded == row(case)
    assert (recorded.observed.agent_version, recorded.drift, recorded.notice_pending) == ("39", True, True)
    assert recorded.notice() == NativeEnvironmentNotice(from_version="41", to_version="40")  # the first drift
    assert [payload["observed"]["agent_version"] for _, payload in case.repository.writes] == ["41", "40", "39"]


def test_reported_drift_only_records_and_sets_flag_and_bit_in_one_write(bound, monkeypatch):
    case = bound
    claim(case)
    refusing_submit(case, monkeypatch, {"code": "NATIVE_SESSION_CHANGED", "message": "private"})
    plain = submit(case)
    writes = len(case.repository.writes)
    refusing_submit(case, monkeypatch, {"code": "NATIVE_SESSION_CHANGED", "message": "private", "actual_version": "40"})
    reported = submit(case)
    # The turn result is the same refusal with or without the reported version.
    assert (reported.status_code, reported.json()) == (plain.status_code, plain.json())
    assert len(case.repository.writes) == writes + 1
    kind, payload = case.repository.writes[-1]
    assert kind == "replace" and payload["drift"] is True and payload["notice_pending"] is True
    assert payload["observed"]["agent_version"] == "40" and payload["observed"]["source"] == "vm"


def test_reported_version_on_an_unclaimed_agent_claims_with_the_vm_as_source(bound, monkeypatch):
    case = bound
    refusing_submit(case, monkeypatch, {"code": "NATIVE_SESSION_CHANGED", "message": "private", "actual_version": "40"})
    assert submit(case).status_code == 409
    claimed = row(case)
    assert (claimed.observed.agent_version, claimed.observed.source) == ("40", "vm")
    assert claimed.drift and claimed.notice() == NativeEnvironmentNotice(from_version="41", to_version="40")
    assert [kind for kind, _ in case.repository.writes] == ["create"]


def test_old_image_writes_nothing_before_the_vm_accepts_the_observed_version(bound, monkeypatch):
    case = bound
    claim(case, observed="40")  # recorded actual 40 (metadata at claim); phase 3 expects it (V_rec)
    before = case.repository.data.copy()
    refusing_submit(case, monkeypatch, {"code": "NATIVE_SESSION_CHANGED", "message": "private"})
    refused = submit(case)
    assert refused.status_code == 409
    assert case.repository.data == before and len(case.repository.writes) == 1
    monkeypatch.setattr(case.foundry.http, "_transport", httpx.MockTransport(case.remote))
    # Phase 3 expects the recorded 40 and the VM accepts it: the row already says so, so no observation is written;
    # the only write is phase 2c's clear of the drift notice this response delivered.
    assert submit(case).status_code == 202
    assert (row(case).observed.agent_version, row(case).observed.source) == ("40", "claim")
    assert [kind for kind, _ in case.repository.writes] == ["create", "replace"]
    assert row(case).notice_pending is False and row(case).drift is True


def test_drift_then_drift_back_keeps_the_flag(bound):
    case = bound
    claim(case, observed="40")
    # Phase 3 expects the recorded 40; the session runs 41, its creation version, again and says so.
    case.remote.vm_version = "41"
    accepted = submit(case)
    assert accepted.status_code == 202
    current = row(case)
    assert current.observed.agent_version == "41"
    # The flag stays; the notice was delivered with this response and cleared after it was written.
    assert current.drift is True and current.notice_pending is False and current.notice_to_version == "40"
    # The notice names the version the drift went to, not the recorded one (which drifted back).
    assert accepted.json()["environment_notice"] == {
        "kind": "platform_version_changed", "from_version": "41", "to_version": "40"}


def test_once_the_flag_is_set_no_new_notice_bit(bound, monkeypatch):
    case = bound
    claim(case, observed="40")
    cleared, etag = case.store._read(case.agent_id)
    case.repository.replace(case.store.partition_key, case.store.row_key(case.agent_id),
                            cleared.model_copy(update={"notice_pending": False}).model_dump(mode="json"), etag)
    refusing_submit(case, monkeypatch, {"code": "NATIVE_SESSION_CHANGED", "message": "private", "actual_version": "39"})
    submit(case)
    current = row(case)
    assert current.observed.agent_version == "39" and current.drift is True and current.notice_pending is False


def test_claim_outside_a_request_sets_the_bit_and_owner_responses_carry_it(bound):
    case = bound
    # E.g. the deploy-time follow read the source metadata (created on 41, the target's version, now 40): no
    # response to carry it. The next submit expects the recorded 40; the VM runs 41 and says so, so 41 is recorded
    # on top (ADR-0009 phase 3: the binding row's V_rec is the expected version).
    claim(case, observed="40")
    case.remote.vm_version = "41"
    accepted = submit(case)
    assert accepted.status_code == 202
    assert accepted.json()["environment_notice"] == {
        "kind": "platform_version_changed", "from_version": "41", "to_version": "40"}
    assert row(case).observed.agent_version == "41" and row(case).notice_to_version == "40"
    # Phase 2c: written, then cleared by CAS; the next owner response carries nothing (once per Agent, M4).
    assert row(case).notice_pending is False and row(case).drift is True
    case.remote.completed("native-rid")
    again = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert again.status_code == 202 and "environment_notice" not in again.json()


def test_without_a_pending_notice_the_receipt_is_unchanged(bound):
    case = bound
    accepted = submit(case)
    assert accepted.status_code == 202 and "environment_notice" not in accepted.json()
    assert row(case) is not None and row(case).notice_pending is False  # claimed, nothing to carry


def test_non_owner_callers_never_carry_or_clear(bound):
    case = bound
    claim(case, observed="40")
    gateway = NativeTurnGateway(case.composition, enabled=True)
    # A group start (or any other caller of the shared submit) is not the owner's own response.
    receipt, _ = gateway.submit(case.c.human, InstructionSubmit(request_id="group-rid", content="Group question"))
    assert isinstance(receipt, NativeReceipt) and receipt.environment_notice is None
    assert row(case).notice_pending is True
    # The same row is carried by the owner's own response.
    owner, _ = gateway.submit(case.c.human, InstructionSubmit(request_id="owner-rid", content="Owner text"),
                              owner_notice=True)
    assert owner.environment_notice == NativeEnvironmentNotice(from_version="41", to_version="40")


def test_follow_commit_moves_the_row_to_the_new_sid(bound, monkeypatch):
    case = bound
    source, calls, sessions, view = environment_at(case, monkeypatch)
    # The source SID (created on 41) drifted to 40 and the row recorded it: the platform says 40 too (#892).
    sessions[source.session_id] = source.model_copy(update={"agent_version": "40"})
    claim(case, observed="40")
    command = {"request_id": "follow-original", "expected_session_id": source.session_id, "expected_agent_version": "42"}
    ready = case.client.post(PREFIX + "/environment", json=command, headers=case.headers)
    assert ready.status_code == 200 and ready.json()["state"] == "ready", ready.text
    moved = row(case)
    assert moved.hosted_session_id == ready.json()["hosted_session_id"] != source.session_id
    assert moved.created_agent_version == "42" == ready.json()["hosted_agent_version"]
    assert moved.drift is False and moved.notice_pending is False
    assert [(item.hosted_session_id, item.agent_version) for item in moved.previous_sessions] == [
        (source.session_id, "41")]
    assert moved.last_switch.previous_hosted_session_id == source.session_id
    # This fixture's image has no workspace files (files_migrated absent): no file moved, so the honest §8 sentence
    # is the without-files one; the old SID's drift notice left with the SID. The other kinds are covered below.
    assert "files_migrated" not in ready.json() and moved.switch_notice == "without_files" and not moved.notice_pending


def test_rerun_after_a_crash_between_commit_and_row_write_writes_the_same_switch(bound, monkeypatch):
    case = bound
    source, calls, sessions, view = environment_at(case, monkeypatch)
    claim(case)
    command = {"request_id": "follow-original", "expected_session_id": source.session_id, "expected_agent_version": "42"}
    case.repository.fail_writes = 1  # the commit lands; the row write after it is lost
    first = case.client.post(PREFIX + "/environment", json=command, headers=case.headers)
    assert first.status_code == 200 and first.json()["state"] == "ready", first.text
    assert row(case).hosted_session_id == source.session_id
    case.composition._native_sessions = NativeSessions(case.composition)
    rerun = case.client.post(PREFIX + "/environment", json=command, headers=case.headers)
    assert rerun.status_code == 200 and rerun.json() == first.json()
    assert sum(action == "create" for action, _ in calls) == 1
    repaired = row(case)
    assert repaired.hosted_session_id == first.json()["hosted_session_id"] and repaired.created_agent_version == "42"
    assert [item.hosted_session_id for item in repaired.previous_sessions] == [source.session_id]
    writes = len(case.repository.writes)
    again = case.client.post(PREFIX + "/environment", json=command, headers=case.headers)
    assert again.json() == first.json() and len(case.repository.writes) == writes  # idempotent


def test_rerun_on_a_newer_selector_keeps_both_previous_sids(bound):
    case = bound
    claim(case)
    first = native_session_id(case.remote.target, "unused", version="42")
    # The 41→42 commit's row write was lost; the rerun is a new follow 42→43 whose previous SID is 42's.
    view = NativeEnvironmentView(
        agent_id=case.agent_id, request_id="follow-43", state="ready", previous_hosted_session_id=first,
        previous_agent_version="42", hosted_session_id="fa-native-43", hosted_agent_version="43")
    moved = case.store.record_switch(case.agent_id, view)
    assert (moved.hosted_session_id, moved.created_agent_version) == ("fa-native-43", "43")
    assert [(item.hosted_session_id, item.agent_version) for item in moved.previous_sessions] == [
        (case.sid, "41"), (first, "42")]


class DeclaredProfiles:
    """The ``HostedVersions.profile`` part of the version resolver: what each version's definition declares."""

    def __init__(self, **declared):
        self.declared, self.asked = declared, []

    def profile(self, target, version):
        self.asked.append(version)
        value = self.declared[version]
        if isinstance(value, Exception):
            raise value
        return value

    def release(self, target, version):
        return None  # undeclared: decides nothing (``releases`` sets pairs)

    def reads(self, target, version):
        return None


def declared(case, monkeypatch, **profiles):
    resolver = DeclaredProfiles(**profiles)
    monkeypatch.setattr(case.composition.runtime.agent_message_composition, "hosted_versions", resolver, raising=False)
    return resolver


def test_claim_and_switch_rows_record_the_profile_each_version_declares(bound, monkeypatch):
    """ADR-0009 2d-i: 3d-ii supports only v3, so a row never records the API's own v1 for a v3 session."""
    case = bound
    declared(case, monkeypatch, **{"41": "foundry-native-v3", "42": "foundry-native-v3"})
    sessions = native_sessions(case.composition)
    client = case.foundry.for_target(case.remote.target)
    assert sessions.observed_binding(client, version="41").state_profile == "foundry-native-v3"
    view = NativeEnvironmentView(
        agent_id=case.agent_id, request_id="follow", state="ready", previous_hosted_session_id=case.sid,
        previous_agent_version="41", hosted_session_id="fa-native-next", hosted_agent_version="42")
    sessions._switched(client, view)
    moved = row(case)
    assert (moved.hosted_session_id, moved.state_profile) == ("fa-native-next", "foundry-native-v3")
    assert moved.model_dump(mode="json")["state_profile"] == "foundry-native-v3" and moved.supported()


def test_v1_definitions_write_the_same_row_bytes_as_before_2d_i(bound, monkeypatch):
    """Claim, drift and switch with v1-declaring versions: every Table write equals the digest taken on 8bf86af0."""
    case = bound
    declared(case, monkeypatch, **{"41": "foundry-native-v1", "42": "foundry-native-v1"})
    sessions = native_sessions(case.composition)
    client = case.foundry.for_target(case.remote.target)
    sessions.observed_binding(client, version="41")
    sessions.observed_binding(client, version="40")
    sessions._switched(client, NativeEnvironmentView(
        agent_id=case.agent_id, request_id="follow", state="ready", previous_hosted_session_id=case.sid,
        previous_agent_version="41", hosted_session_id="fa-native-next", hosted_agent_version="42"))
    written = b"\n".join(json.dumps(payload, sort_keys=True).encode() for _, payload in case.repository.writes)
    assert len(case.repository.writes) == 3
    assert hashlib.sha256(written).hexdigest() == "430a603e1d76bfd0604f931dfbf0420e1ef2f486337cd3d66f74b8e6877eeb0e"


def test_an_unreadable_definition_writes_no_claim_rather_than_a_wrong_profile(bound, monkeypatch, caplog):
    case = bound
    declared(case, monkeypatch, **{"41": Problem(503, "AGENT_VERSION_FOLLOWING", "unreadable")})
    client = case.foundry.for_target(case.remote.target)
    assert native_sessions(case.composition).observed_binding(client, version="41") is None
    assert row(case) is None and case.repository.writes == []
    assert "NATIVE_BINDING_UNRECORDED operation=observe code=AGENT_VERSION_FOLLOWING" in caplog.text


def test_an_existing_row_records_a_drift_even_when_no_definition_is_readable(bound, monkeypatch):
    """A claim reads the profile only when it inserts, so an existing row costs the claim no ``get_version``; the
    drift's own profile read (``_version_profile``) failing can not drop the drift, and the row keeps its profile."""
    case = bound
    claimed = claim(case)
    unreadable = Problem(503, "AGENT_VERSION_FOLLOWING", "unreadable")
    resolver = declared(case, monkeypatch, **{"40": unreadable, "41": unreadable})
    declares(monkeypatch, {"40": unreadable})
    moved = case.foundry.for_target(case.remote.target.model_copy(update={"agent_version": "40"}))
    recorded = native_sessions(case.composition).observed_binding(moved, version="40")
    assert recorded is not None and recorded == row(case)
    assert (recorded.observed.agent_version, recorded.drift, recorded.notice_pending) == ("40", True, True)
    assert recorded.state_profile == claimed.state_profile
    assert resolver.asked == []


V1, V3 = "foundry-native-v1", "foundry-native-v3"  # ADR-0009 3d-ii: v3 is the one supported profile


def declares(monkeypatch, profiles):
    """The drift path's ``get_version`` (``_native_profile``) per version; an Exception is an unreadable definition."""
    def native_profile(client, **_):
        value = profiles.get(client.target.agent_version, V1)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(behavior_native_sessions, "_native_profile", native_profile)


def drift_in_place(case, monkeypatch, to, declared_profile, *, before=V1):
    """A row created on 41 recording ``before``; the platform resumes the same SID on ``to`` (dev and stage
    2026-10-20), whose definition declares ``declared_profile``, and the VM says so on the next submit."""
    case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version="41", state_profile=before)
    declares(monkeypatch, {to: declared_profile})
    case.remote.vm_version = to
    return submit(case)


@pytest.mark.parametrize("before,to,declared_profile", [(V3, "42", V3)])
def test_a_same_sid_drift_records_the_profile_the_observed_version_declares(bound, monkeypatch, before, to,
                                                                            declared_profile):
    """Onto a newer image: the drift CAS itself writes the profile, so ``supported()``, the cut and the deploy gate
    judge the image the SID now runs, not the one it was created on. 3d-ii sends only to a v3 row; a drift back onto
    a v1 image (the 82→81 case) takes the incompatible path (``test_a_drift_onto_an_unsupported_profile_...``)."""
    case = bound
    writes = len(case.repository.writes) + 1
    assert drift_in_place(case, monkeypatch, to, declared_profile, before=before).status_code == 202
    drifted = row(case)
    assert (drifted.observed.agent_version, drifted.drift, drifted.state_profile) == (to, True, declared_profile)
    _, cas = case.repository.writes[writes]
    assert (cas["observed"]["agent_version"], cas["drift"], cas["state_profile"]) == (to, True, declared_profile)


def test_an_old_images_drift_records_the_profile_once_the_vm_accepts_the_version(bound, monkeypatch):
    case = bound
    monkeypatch.setattr(behavior_native_sessions, "_session_metadata", lambda _client: SimpleNamespace(
        status="active", version_indicator=SimpleNamespace(agent_version="42")))
    case.remote.old_image = True
    assert drift_in_place(case, monkeypatch, "42", V3, before=V3).status_code == 202
    drifted = row(case)
    assert (drifted.observed.agent_version, drifted.observed.source, drifted.state_profile) == (
        "42", "metadata-active", V3)


def test_a_drift_onto_an_unreadable_definition_keeps_the_rows_profile_and_logs_it(bound, monkeypatch, caplog):
    case = bound
    unreadable = Problem(503, "NATIVE_BOOTSTRAP_SOURCE_UNAVAILABLE", "unreadable")
    assert drift_in_place(case, monkeypatch, "42", unreadable, before=V3).status_code == 202
    drifted = row(case)
    assert (drifted.observed.agent_version, drifted.drift, drifted.state_profile) == ("42", True, V3)
    assert "NATIVE_VERSION_PROFILE_UNREAD code=NATIVE_BOOTSTRAP_SOURCE_UNAVAILABLE version=42" in caplog.text


@pytest.mark.parametrize("declared_profile,recorded", [
    (V1, V1), ("foundry-native-v0", "foundry-native-v0"), (None, native_binding.INCOMPATIBLE_STATE_PROFILE),
    ("Not A Profile", native_binding.INCOMPATIBLE_STATE_PROFILE)])
def test_a_drift_onto_an_unsupported_profile_leaves_the_row_saying_so(bound, monkeypatch, declared_profile, recorded):
    """The row then takes the existing incompatible path (``supported()``) in this and every other process; a value
    outside the field's pattern is recorded as incompatible, never stored where it would fail every later read."""
    case = bound
    claimed = claim(case)
    declares(monkeypatch, {"42": declared_profile})
    refusal = before_dispatch(Problem(409, "NATIVE_SESSION_CHANGED", "private"), "version", "42")
    client = case.foundry.for_target(case.remote.target)
    assert native_sessions(case.composition)._drifted(client, refusal, claimed) is None  # the incompatible path
    drifted = row(case)  # read back under the fixed schema
    assert (drifted.observed.agent_version, drifted.drift, drifted.state_profile) == ("42", True, recorded)
    assert not drifted.supported()


NEWER, OLDER = ("1.0.28", "1.0.105"), ("1.0.26", "1.0.103")


def releases(monkeypatch, pairs, reads=None):
    """The SDK/runtime pair each version's image runs; it reads that pair only (none declares ``FA_SDK_READS``). An
    Exception: unreadable. ``reads`` adds what one declares."""
    def release_of(runtime, target, version):
        value = pairs.get(version)
        if isinstance(value, Exception):
            raise value
        return value

    def reads_of(runtime, target, version):
        release = release_of(runtime, target, version)
        return None if release is None else {release, *(reads or {}).get(version, ())}

    monkeypatch.setattr(behavior_native_sessions, "_release_of", release_of)
    monkeypatch.setattr(behavior_native_sessions, "_reads_of", reads_of)


@pytest.mark.parametrize("to,recorded", [(OLDER, native_binding.INCOMPATIBLE_STATE_PROFILE), (NEWER, V3),
                                         (Problem(503, "AGENT_VERSION_FOLLOWING", "unreadable"), V3)])
def test_a_drift_onto_an_image_that_cannot_read_the_saved_state_leaves_the_row_incompatible(bound, monkeypatch, to, recorded):
    """ADR-0009 §3 (c): an image that does not read the pair that wrote the SID's checkpoints refuses them one
    conversation at a time, so the drift takes the incompatible path a v2 drift took. One that reads it, or an
    unreadable definition (which decides nothing), stays supported."""
    case = bound
    claimed = claim(case)
    declares(monkeypatch, {"42": V3})
    releases(monkeypatch, {"41": NEWER, "42": to})
    refusal = before_dispatch(Problem(409, "NATIVE_SESSION_CHANGED", "private"), "version", "42")
    client = case.foundry.for_target(case.remote.target)
    drifted = native_sessions(case.composition)._drifted(client, refusal, claimed)
    assert (drifted is None) == (recorded != V3)
    assert (row(case).observed.agent_version, row(case).state_profile) == ("42", recorded)


def test_a_drift_back_onto_an_older_sdk_image_that_reads_the_saved_state_stays_supported(bound, monkeypatch):
    """The platform resumes the same SID on the older image after a release is taken back: no 409, no new SID."""
    case = bound
    claimed = claim(case)
    declares(monkeypatch, {"42": V3})
    releases(monkeypatch, {"41": NEWER, "42": OLDER}, reads={"42": [NEWER]})
    refusal = before_dispatch(Problem(409, "NATIVE_SESSION_CHANGED", "private"), "version", "42")
    assert native_sessions(case.composition)._drifted(
        case.foundry.for_target(case.remote.target), refusal, claimed) is not None
    assert (row(case).observed.agent_version, row(case).state_profile) == ("42", V3)


def test_a_heal_never_turns_a_drift_onto_an_unreadable_release_supported_again(bound, monkeypatch):
    """The send's heal (``_correct_profile``) reads V_rec's profile again; v3 alone would undo it."""
    case = bound
    drifted_before_the_fix(case)
    declared(case, monkeypatch, **{"42": V3})
    releases(monkeypatch, {"41": NEWER, "42": OLDER})
    sessions = native_sessions(case.composition)
    healed = sessions._correct_profile(case.foundry.for_target(case.remote.target), row(case))
    assert healed.state_profile == native_binding.INCOMPATIBLE_STATE_PROFILE and not row(case).supported()


def test_a_heal_keeps_the_verdict_after_the_sid_drifted_newer_then_back(bound, monkeypatch):
    """41 (older) -> 42 (newer, its runtime writes checkpoints) -> 43 (older): the drift CAS saw 42 and wrote
    incompatible; the row then names only 41 and 43, so a heal that read the releases again would call 43 fine."""
    case = bound
    case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version="41", state_profile=V3)
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="42", source="vm",
                               state_profile=V3)
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="43", source="vm",
                               state_profile=native_binding.INCOMPATIBLE_STATE_PROFILE)
    declared(case, monkeypatch, **{"43": V3})
    releases(monkeypatch, {"41": OLDER, "42": NEWER, "43": OLDER})
    native_sessions(case.composition)._correct_profile(case.foundry.for_target(case.remote.target), row(case))
    assert not row(case).supported()


def test_the_first_drift_still_counts_when_the_drift_back_was_not_read(bound, monkeypatch):
    """41 (older) -> 42 (newer) -> 43 (older, its definition unreadable at that drift, so the row kept v3): the first
    drift's version stays on the row (``notice_to_version``), so the next heal still finds that 43 cannot read it."""
    case = bound
    case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version="41", state_profile=V3)
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="42", source="vm",
                               state_profile=V3)
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="43", source="vm")
    declared(case, monkeypatch, **{"43": V3})
    releases(monkeypatch, {"41": OLDER, "42": NEWER, "43": OLDER})
    native_sessions(case.composition)._correct_profile(case.foundry.for_target(case.remote.target), row(case))
    assert not row(case).supported()


@pytest.mark.parametrize("path", ["send", "observe"])
def test_an_api_never_calls_or_records_a_drift_onto_a_release_it_does_not_know(bound, monkeypatch, path):
    """Guard B on the drift paths: mid-deploy the old API revision sees the VM woken on the new image. Unreadable
    would count as a compatible drift (relocate and send there); an unknown release is neither called nor recorded."""
    case = bound
    unknown = Problem(503, "NATIVE_BOOTSTRAP_SOURCE_UNAVAILABLE", "unknown release", sdk_release_unknown=True)
    declares(monkeypatch, {"41": V3, "42": unknown})
    claimed = claim(case)
    sessions = native_sessions(case.composition)
    client = case.foundry.for_target(case.remote.target)
    if path == "send":
        refusal = before_dispatch(Problem(409, "NATIVE_SESSION_CHANGED", "private"), "version", "42")
        assert sessions._drifted(client, refusal, claimed) is None
    else:
        sessions.observed_binding(client, version="42")
    assert row(case) == claimed


UNKNOWN_RELEASE = Problem(503, "AGENT_VERSION_FOLLOWING", "unknown release", sdk_release_unknown=True)


@pytest.mark.parametrize("selector", ["43", "41-unknown", "unreadable", "41"])
@pytest.mark.parametrize("sid_known", [True, False])
def test_locate_never_sends_to_a_sid_on_a_release_this_api_does_not_know(bound, monkeypatch, selector, sid_known):
    """Mid-deploy the newer API revision moved the Agent to a SID on an image whose release this one cannot decode:
    whatever the selector says (a known version after a rollback, Guard B's refusal, unreadable), the send is a
    same-RID resend, never sent there. A SID on a known release goes on by the row, and when the selector picks the
    SID's own version no definition is read."""
    case = bound
    claimed = claim(case)
    resolver = declared(case, monkeypatch, **{"41": V3 if sid_known else UNKNOWN_RELEASE, "43": V3})
    sessions = native_sessions(case.composition)
    client = case.foundry.for_target(case.remote.target)

    def checked(*_a, **_k):
        if selector == "41-unknown":
            raise UNKNOWN_RELEASE
        if selector == "unreadable":
            raise Problem(503, "AGENT_VERSION_FOLLOWING", "selector unreadable")
        return selector
    monkeypatch.setattr(sessions, "_checked_version", checked)
    if sid_known or selector == "41":
        assert sessions._located(client, claimed, None)[0] == (selector if selector in {"41", "43"} else None)
        assert resolver.asked == ([] if selector == "41" else ["41"])
    else:
        with pytest.raises(Problem) as error:
            sessions._located(client, claimed, None)
        assert error.value.status == 503 and error.value.body["error"]["code"] == "AGENT_VERSION_FOLLOWING"


def test_a_repair_or_claim_never_records_a_version_on_a_release_this_api_does_not_know(bound, monkeypatch):
    """Guard B on M3 and the claim: mid-deploy the newer revision moved the Agent to a SID on the new image (repair),
    or the VM reports that version before any row exists (claim). Falling back to the send profile would record it
    as supported and send there; neither is written, so the caller resends the same RID later."""
    case = bound
    unknown = Problem(503, "AGENT_VERSION_FOLLOWING", "unknown release", sdk_release_unknown=True)
    declared(case, monkeypatch, **{"41": V3, "42": unknown})
    sessions = native_sessions(case.composition)
    client = case.foundry.for_target(case.remote.target)
    assert sessions.observed_binding(client, version="42") is None and row(case) is None
    sessions.observed_binding(client, version="41")
    view = NativeEnvironmentView(
        agent_id=case.agent_id, request_id="follow", state="ready", previous_hosted_session_id=case.sid,
        previous_agent_version="41", hosted_session_id="fa-native-next", hosted_agent_version="42")
    assert sessions._record_switch(client, view, repairing=True) is None
    assert row(case).hosted_session_id == case.sid


def test_a_drift_recorded_without_its_profile_is_corrected_by_the_next_read(bound, monkeypatch):
    """An incompatible row that drifted while the new version was unreadable keeps another version's profile; it is
    marked unread, so the heal still reads the version the SID now runs (only a read incompatible is kept)."""
    case = bound
    case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version="41",
                     state_profile=native_binding.INCOMPATIBLE_STATE_PROFILE)
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="42", source="vm")
    assert row(case).profile_unread
    declared(case, monkeypatch, **{"42": V3})
    native_sessions(case.composition)._correct_profile(case.foundry.for_target(case.remote.target), row(case))
    assert row(case).supported() and not row(case).profile_unread


def test_an_fa_switch_still_records_the_new_sids_profile_without_a_drift_read(bound, monkeypatch):
    case = bound
    declared(case, monkeypatch, **{"41": V1, "42": V3})
    monkeypatch.setattr(behavior_native_sessions, "_native_profile",
                        lambda *_a, **_k: pytest.fail("an FA switch is not a drift: no drift definition read"))
    sessions = native_sessions(case.composition)
    client = case.foundry.for_target(case.remote.target)
    sessions.observed_binding(client, version="41")
    sessions._switched(client, NativeEnvironmentView(
        agent_id=case.agent_id, request_id="follow", state="ready", previous_hosted_session_id=case.sid,
        previous_agent_version="41", hosted_session_id="fa-native-next", hosted_agent_version="42"))
    moved = row(case)
    assert (moved.hosted_session_id, moved.created_agent_version, moved.drift, moved.state_profile) == (
        "fa-native-next", "42", False, V3)


def test_a_v1_row_drifted_onto_a_v3_image_is_no_v1_row_for_the_2d_ii_gate(bound, monkeypatch):
    from shared_context.native_deploy_gate import evaluate

    case = bound
    # The drift CAS a 2d-i send ran (2d-ii never sends to a v1 row, so it is driven directly, as the 409 does).
    claimed = case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version="41", state_profile=V1)
    declares(monkeypatch, {"42": V3})
    refusal = before_dispatch(Problem(409, "NATIVE_SESSION_CHANGED", "private"), "version", "42")
    assert native_sessions(case.composition)._drifted(case.foundry.for_target(case.remote.target), refusal,
                                                      claimed) is not None
    target = SimpleNamespace(agent_id=case.agent_id, agent_name="fa-agent", project_endpoint="https://project")
    report = evaluate([target], case.store.rows, lambda _target, _version: {"environment_variables": {
        "FA_NATIVE_TURNS": V3}}, armed=True, supported=frozenset({V3}))
    assert [(item["row_profile"], item["verdict"]) for item in report["agents"]] == [(V3, "compatible")]
    assert report["refused"] == []


def drifted_before_the_fix(case, profile=V1):
    """A row created on 41 that drifted in place onto 42 before the drift CAS recorded the profile (stage A/B after
    release 31): V_rec is 42, the VM runs 42, and the row still says what 41 declared."""
    case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version="41", state_profile=profile)
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="42", source="vm")
    case.remote.vm_version = "42"


def turn_end(case, monkeypatch, selected="42"):
    """What the background cut driver runs after a turn end (``CutDriver._attempt``), the selector naming ``selected``."""
    monkeypatch.setattr(NativeSessions, "selected_version", lambda self, client: selected)
    return native_sessions(case.composition).cut(case.foundry.for_target(case.remote.target))


def gate(case):
    """The 2d-ii gate's verdict on the row (v3 only from 3d-ii), every definition declaring v3."""
    from shared_context.native_deploy_gate import evaluate

    target = SimpleNamespace(agent_id=case.agent_id, agent_name="fa-agent", project_endpoint="https://project")
    report = evaluate([target], case.store.rows, lambda _target, _version: {"environment_variables": {
        "FA_NATIVE_TURNS": V3}}, armed=True, supported=frozenset({V3}))
    return [(item["row_profile"], item["verdict"]) for item in report["agents"]]


def test_a_row_that_drifted_before_the_fix_is_corrected_at_its_next_turn_end_once(bound, monkeypatch, caplog):
    """No manual Table write: the profile 42 declares is written in one CAS, with no session call for it. From 2d-ii
    the next send does it before locating (the v1 row is unsupported there), so the send stays on the same SID with
    its files, and its turn end writes and logs nothing more."""
    case = bound
    drifted_before_the_fix(case)
    assert row(case).state_profile == V1 and gate(case) == [(V1, "row_profile_unsupported")]
    resolver = declared(case, monkeypatch, **{"42": V3})
    assert submit(case).status_code == 202
    healed = row(case)
    assert (healed.hosted_session_id, healed.observed.agent_version, healed.drift, healed.state_profile) == (
        case.sid, "42", True, V3)
    assert (healed.abandon, healed.last_switch, healed.previous_sessions) == (None, None, ())  # no switch: files stay
    assert {request.url.params["agent_session_id"] for request, _ in case.remote.calls} == {case.sid}
    assert gate(case) == [(V3, "compatible")] and "NATIVE_SESSION_CALL_INCOMPATIBLE" not in caplog.text
    no_session_calls(monkeypatch)
    writes = len(case.repository.writes)
    assert turn_end(case, monkeypatch) == ("current", None, None)
    assert len(case.repository.writes) == writes and row(case) == healed
    assert caplog.text.count("NATIVE_BINDING_PROFILE_CORRECTED") == 1
    assert set(resolver.asked) == {"42"}  # only V_rec's definition (``HostedVersions`` keeps it per process)


@pytest.mark.parametrize("enforce", ["0", "1"])
def test_an_unreadable_definition_on_send_is_a_503_and_the_same_rid_resend_heals_on_the_same_sid(bound, monkeypatch,
                                                                                                caplog, enforce):
    """The send's heal cannot read 42's definition: 503 sent-nowhere (with 2d-i on, resent in the request and then
    ``server_following``: the workbench resends the same RID), and the SID is never marked incompatible
    (``guard.refused`` is per process and permanent). The resend heals and is 202 on the same SID."""
    case = bound
    monkeypatch.setenv("FA_NATIVE_SESSION_GUARD_ENFORCE", enforce)
    case.composition.__dict__.pop("_native_sessions", None)
    monkeypatch.setattr(behavior_native_turn_api, "IN_REQUEST_WAIT_SECONDS", 0)  # the in-request resend's bound
    drifted_before_the_fix(case)
    declared(case, monkeypatch, **{"42": Problem(503, "AGENT_VERSION_FOLLOWING", "unreadable")})
    first = submit(case)
    assert first.status_code == 503, first.text
    error = first.json()["error"]
    assert (error["code"], error["not_dispatched"], error["request_id"]) == ("AGENT_VERSION_FOLLOWING", True,
                                                                             "native-rid")
    assert error.get("server_following", False) is (enforce == "1")
    assert row(case).state_profile == V1 and "NATIVE_SESSION_CALL_INCOMPATIBLE" not in caplog.text
    assert "NATIVE_BINDING_PROFILE_UNREAD code=AGENT_VERSION_FOLLOWING version=42" in caplog.text
    assert native_sessions(case.composition).guard.refused == set() and case.remote.calls == []
    declared(case, monkeypatch, **{"42": V3})
    again = submit(case)
    assert again.status_code == 202, again.text
    assert (row(case).hosted_session_id, row(case).state_profile) == (case.sid, V3)
    assert {request.url.params["agent_session_id"] for request, _ in case.remote.calls} == {case.sid}


def test_a_heal_the_table_does_not_take_is_a_503_too(bound, monkeypatch):
    case = bound
    drifted_before_the_fix(case)
    declared(case, monkeypatch, **{"42": V3})
    case.repository.fail_writes = 1
    assert submit(case).json()["error"]["code"] == "AGENT_VERSION_FOLLOWING"
    assert row(case).state_profile == V1 and native_sessions(case.composition).guard.refused == set()


def test_a_supported_row_costs_the_send_only_guard_b_on_the_version_its_sid_runs(bound, monkeypatch):
    """No heal read for a supported row; the one read is Guard B on the SID's own version, which the selector does
    not name after an in-place drift (``HostedVersions`` keeps it per version and process)."""
    case = bound
    case.store.claim(case.agent_id, hosted_session_id=case.sid, created_agent_version="41", state_profile=V3)
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="42", source="vm",
                               state_profile=V3)
    case.remote.vm_version = "42"
    resolver = declared(case, monkeypatch, **{"42": V3})
    assert submit(case).status_code == 202
    assert resolver.asked == ["42"]


def test_a_drifted_row_no_send_reached_is_corrected_at_its_turn_end_once(bound, monkeypatch, caplog):
    """The turn end's own heal (``cut``), when no send healed the row first: one CAS, no session call, then nothing."""
    case = bound
    drifted_before_the_fix(case)
    resolver = declared(case, monkeypatch, **{"42": V3})
    no_session_calls(monkeypatch)
    writes = len(case.repository.writes)
    assert turn_end(case, monkeypatch) == ("current", None, None)
    healed = row(case)
    assert (healed.hosted_session_id, healed.observed.agent_version, healed.drift, healed.state_profile) == (
        case.sid, "42", True, V3)
    assert len(case.repository.writes) == writes + 1 and gate(case) == [(V3, "compatible")]
    assert turn_end(case, monkeypatch) == ("current", None, None)
    assert len(case.repository.writes) == writes + 1 and row(case) == healed
    assert caplog.text.count("NATIVE_BINDING_PROFILE_CORRECTED") == 1
    assert set(resolver.asked) == {"42"}  # only V_rec's definition (``HostedVersions`` keeps it per process)


@pytest.mark.parametrize("declared_profile,code", [
    (Problem(503, "AGENT_VERSION_FOLLOWING", "unreadable"), "AGENT_VERSION_FOLLOWING"), (None, "NATIVE_TURNS_DISABLED")])
def test_a_drifted_row_whose_version_definition_is_unreadable_or_undeclared_is_left_unchanged(
        bound, monkeypatch, caplog, declared_profile, code):
    case = bound
    drifted_before_the_fix(case)
    before = case.repository.data.copy()
    declared(case, monkeypatch, **{"42": declared_profile})
    no_session_calls(monkeypatch)
    assert turn_end(case, monkeypatch) == ("unbound", None, None)  # 2d-ii: the kept v1 row is unsupported
    assert case.repository.data == before and row(case).state_profile == V1
    assert f"NATIVE_BINDING_PROFILE_UNREAD code={code} version=42" in caplog.text


def test_a_heal_racing_a_drift_back_writes_nothing_over_the_older_version(bound, monkeypatch, caplog):
    """The heal read the row at V_rec 42 (v1) and 42's v3; a send's 409 then records the drift back to 41 (v1) before
    the heal's CAS. 41 never declared v3, so the CAS (SID and V_rec still those?) writes nothing."""
    case = bound
    drifted_before_the_fix(case)
    declared(case, monkeypatch, **{"42": V3})
    case.repository.before_write = lambda: case.store.record_observed(
        case.agent_id, hosted_session_id=case.sid, agent_version="41", source="vm", state_profile=V1)
    writes = len(case.repository.writes)
    assert turn_end(case, monkeypatch, selected="41") == ("unbound", None, None)  # 2d-ii: 41's v1 is unsupported
    kept = row(case)
    assert (kept.hosted_session_id, kept.observed.agent_version, kept.drift, kept.state_profile) == (
        case.sid, "41", True, V1)
    assert [payload["observed"]["agent_version"] for _, payload in case.repository.writes[writes:]] == ["41"]
    assert "NATIVE_BINDING_PROFILE_CORRECTED" not in caplog.text


def test_a_heal_racing_an_fa_switch_writes_nothing_on_the_new_sid(bound, monkeypatch, caplog):
    """An FA switch onto a new SID at the same 42 (the repair fallback: v1, ``profile_unread``) lands before the
    heal's CAS: the old SID's read decides nothing for the new SID, whose own correction is left to its next read."""
    case = bound
    drifted_before_the_fix(case)
    declared(case, monkeypatch, **{"42": V3})
    view = NativeEnvironmentView(
        agent_id=case.agent_id, request_id="repair", state="ready", previous_hosted_session_id=case.sid,
        previous_agent_version="42", hosted_session_id="fa-native-next", hosted_agent_version="42")
    case.repository.before_write = lambda: case.store.record_switch(
        case.agent_id, view, state_profile=V1, profile_unread=True)
    writes = len(case.repository.writes)
    sessions = native_sessions(case.composition)
    sessions._correct_profile(case.foundry.for_target(case.remote.target), row(case))
    kept = row(case)
    assert (kept.hosted_session_id, kept.observed.agent_version, kept.state_profile, kept.profile_unread) == (
        "fa-native-next", "42", V1, True)
    assert [payload["hosted_session_id"] for _, payload in case.repository.writes[writes:]] == ["fa-native-next"]
    assert "NATIVE_BINDING_PROFILE_CORRECTED" not in caplog.text


@pytest.mark.parametrize("declared_profile,logs", [
    (None, 1), (Problem(503, "AGENT_VERSION_FOLLOWING", "unreadable"), 3)])
def test_an_undeclared_version_is_logged_once_and_an_unreadable_one_at_every_turn_end(
        bound, monkeypatch, caplog, declared_profile, logs):
    """A definition never changes, so an undeclared V_rec says nothing new at the next turn end; an unreadable one
    may become readable, so it is read and logged again."""
    case = bound
    drifted_before_the_fix(case)
    declared(case, monkeypatch, **{"42": declared_profile})
    for _ in range(3):
        assert turn_end(case, monkeypatch) == ("unbound", None, None)  # 2d-ii: the kept v1 row is unsupported
    assert caplog.text.count("NATIVE_BINDING_PROFILE_UNREAD") == logs


def test_a_declared_value_stored_as_incompatible_costs_later_turn_ends_no_table_call(bound, monkeypatch):
    """``_storable`` keeps a value outside the field's pattern as ``incompatible``: compared as stored, the next turn
    end sees the row already says so."""
    case = bound
    drifted_before_the_fix(case)
    declared(case, monkeypatch, **{"42": "Not A Profile"})
    assert turn_end(case, monkeypatch) == ("unbound", None, None)
    assert row(case).state_profile == native_binding.INCOMPATIBLE_STATE_PROFILE
    monkeypatch.setattr(NativeBindingStore, "record_profile",
                        lambda *_a, **_k: pytest.fail("the row already records the stored form"))
    assert turn_end(case, monkeypatch) == ("unbound", None, None)


def test_a_recorded_fence_settles_even_when_the_heal_finds_v_rec_unsupported(bound, monkeypatch):
    """The fence is settled at its own destination before the heal: the heal's unsupported profile then makes the
    row ``unbound``, which must not leave the fence for no turn end to settle."""
    from shared_context.native_binding import NativeBindingUpgrade

    case = bound
    drifted_before_the_fix(case)
    fence = NativeBindingUpgrade(hosted_session_id="fa-native-next", agent_version="43", request_id="rid-fence",
                                 started_at=NOW.isoformat())
    case.store.record_upgrade(case.agent_id, hosted_session_id=case.sid, upgrade=fence)
    declared(case, monkeypatch, **{"42": "foundry-native-v0"})
    settled = []
    monkeypatch.setattr(NativeSessions, "_converge", lambda self, client, found, **_: (
        settled.append(found.upgrade) or "committed", found))
    assert turn_end(case, monkeypatch, selected="43") == ("committed", None, None)
    assert settled == [fence]


def test_without_a_version_resolver_a_drifted_row_is_never_given_the_apis_own_profile(bound, monkeypatch):
    """An offline harness's ``_row_profile`` stands in the send profile (v3 from 3d-ii) without reading anything:
    never written over a v1 row, which stays unsupported."""
    case = bound
    drifted_before_the_fix(case, profile=V1)
    before = case.repository.data.copy()
    assert turn_end(case, monkeypatch) == ("unbound", None, None)
    assert case.repository.data == before


def test_a_row_that_never_drifted_costs_the_turn_end_no_definition_read(bound, monkeypatch):
    case = bound
    claim(case)
    resolver = declared(case, monkeypatch)
    assert turn_end(case, monkeypatch, selected="41") == ("current", None, None)
    assert resolver.asked == []


def test_a_drift_recorded_outside_the_bound_path_records_the_profile_too(bound, monkeypatch):
    """``observed_binding``: a reported version on a send the row did not locate, or a legacy-located send."""
    case = bound
    claim(case)
    declares(monkeypatch, {"40": V3})
    moved = case.foundry.for_target(case.remote.target.model_copy(update={"agent_version": "40"}))
    recorded = native_sessions(case.composition).observed_binding(moved, version="40")
    assert (recorded.observed.agent_version, recorded.drift, recorded.state_profile) == ("40", True, V3)


@pytest.mark.parametrize("seen,profile,reads", [("version", V3, ["42"]), ("claimed_version", V1, ["41"])])
def test_a_claim_records_a_vm_reported_drifts_profile_and_never_unconfirmed_metadatas(bound, monkeypatch, seen,
                                                                                       profile, reads):
    """A VM's report (``version``) on an Agent with no row records the profile of the version the SID runs; a
    follow's source metadata (``claimed_version``) is no VM fact, so the claim keeps the creation version's."""
    case = bound
    resolver = declared(case, monkeypatch, **{"41": V1, "42": V3})
    client = case.foundry.for_target(case.remote.target)
    claimed = native_sessions(case.composition).observed_binding(client, **{seen: "42"})
    assert (claimed.created_agent_version, claimed.observed.agent_version, claimed.drift, claimed.state_profile) == (
        "41", "42", True, profile)
    assert resolver.asked == reads


@pytest.mark.parametrize("seen", ["version", "claimed_version"])
def test_a_claim_onto_an_undeclared_version_is_still_written_with_the_creation_profile(bound, monkeypatch, seen):
    """As before the drift profile: an undeclared observed version never blocks the claim."""
    case = bound
    declared(case, monkeypatch, **{"41": V1, "42": None})
    client = case.foundry.for_target(case.remote.target)
    claimed = native_sessions(case.composition).observed_binding(client, **{seen: "42"})
    assert claimed is not None and claimed == row(case)
    assert (claimed.observed.agent_version, claimed.drift, claimed.state_profile) == ("42", True, V1)


def test_a_profile_refusal_naming_the_version_the_vm_woke_on_records_that_versions_profile(bound, monkeypatch):
    """403 ``NATIVE_TURNS_DISABLED`` with ``actual_version``, same SID: the drift CAS writes 40's profile too."""
    case = bound
    claim(case)
    monkeypatch.setattr(NativeSessions, "advance", lambda self, client, command, **_: NativeEnvironmentView(
        agent_id=case.agent_id, request_id=command.request_id, state="pending", reason="source_active",
        previous_hosted_session_id=case.sid, previous_agent_version="41", hosted_session_id="fa-native-next",
        hosted_agent_version="41"))
    declares(monkeypatch, {"40": "foundry-native-v4"})
    refusal = before_dispatch(Problem(403, "NATIVE_TURNS_DISABLED", "private"), "profile", "40")
    refusing_submit(case, monkeypatch, refusal.body["error"], status=403)
    submit(case)
    recorded = row(case)
    assert (recorded.observed.agent_version, recorded.drift, recorded.state_profile) == (
        "40", True, "foundry-native-v4")
    assert not recorded.supported()


def test_an_abandon_decision_that_claims_the_row_records_the_sources_declared_profile(bound, monkeypatch):
    case = bound
    declared(case, monkeypatch, **{"41": "foundry-native-v0"})
    monkeypatch.setattr(behavior_native_sessions, "_session_metadata", lambda _client: SimpleNamespace(status="idle"))
    monkeypatch.setattr(behavior_native_sessions, "_native_profile", lambda _client, **_: "foundry-native-v0")
    sessions = native_sessions(case.composition)
    source = case.foundry.for_target(case.remote.target)
    decided = sessions._abandon_decision(case.store, None, source, waiting=False)
    assert (decided.basis, decided.source_status) == ("incompatible", "idle")
    assert row(case).state_profile == "foundry-native-v0" and not row(case).supported()


@pytest.mark.parametrize("source_profile", [None, Problem(503, "AGENT_VERSION_FOLLOWING", "unreadable")])
def test_an_incompatible_source_without_a_known_profile_is_never_recorded_as_supported(bound, monkeypatch,
                                                                                       source_profile):
    """An enforcing guard in another process reads only the row: a v1 fallback would let it call the SID again."""
    case = bound
    declared(case, monkeypatch, **{"41": source_profile})
    monkeypatch.setattr(behavior_native_sessions, "_session_metadata", lambda _client: SimpleNamespace(status="idle"))
    monkeypatch.setattr(behavior_native_sessions, "_native_profile", lambda _client, **_: None)
    source = case.foundry.for_target(case.remote.target)
    decided = native_sessions(case.composition)._abandon_decision(case.store, None, source, waiting=False)
    assert decided.basis == "incompatible"
    assert row(case).state_profile == native_binding.INCOMPATIBLE_STATE_PROFILE and not row(case).supported()


def test_follow_source_status_read_claims_with_the_version_it_shows(bound, monkeypatch):
    from shared_context.behavior_session_files import FollowFiles

    case = bound
    source, calls, sessions, view = environment_at(case, monkeypatch)
    # Only the status read before the stop is under test; the file transfer's own version guard is not.
    monkeypatch.setattr(FollowFiles, "require_source_version", lambda self, **_: None)

    def get_session(name, sid):
        calls.append(("status", sid))
        drifted = sid == source.session_id
        return AgentSessionResource({
            "agent_session_id": sid, "status": "creating" if drifted else "active",
            "created_at": int(NOW.timestamp()),
            "version_indicator": {"type": "version_ref", "agent_version": "40" if drifted else sessions[sid].agent_version}})

    project_client(monkeypatch, get_session=get_session,
                   list_sessions=lambda name, **_: iter(get_session(name, sid) for sid in sessions))
    pending = case.client.post(PREFIX + "/environment", headers=case.headers, json={
        "request_id": "follow-original", "expected_session_id": source.session_id, "expected_agent_version": "42"})
    assert pending.status_code == 200 and pending.json()["reason"] == "source_active", pending.text
    claimed = row(case)
    assert (claimed.hosted_session_id, claimed.created_agent_version, claimed.observed.agent_version) == (
        source.session_id, "41", "40")
    assert claimed.drift and claimed.notice_pending and claimed.created_at == NOW.isoformat()


def test_a_failed_row_write_never_changes_the_turn(bound, caplog):
    case = bound
    case.repository.fail_writes = 5
    accepted = submit(case)
    assert accepted.status_code == 202 and row(case) is None
    assert NativeReceipt.model_validate_json(accepted.content).request_id == "native-rid"
    assert any("NATIVE_BINDING_UNRECORDED operation=observe code=TABLE_UNAVAILABLE" in record.getMessage()
               for record in caplog.records)


def test_a_failed_row_read_never_changes_the_turn(bound, caplog):
    case = bound
    claim(case, observed="40")
    case.repository.fail_reads = 1  # the locating read before the send (ADR-0009 phase 3)
    plain = submit(case)
    assert plain.status_code == 202 and case.repository.fail_reads == 0, plain.text
    receipt = NativeReceipt.model_validate_json(plain.content)
    # The legacy locator stood in (never a refusal); the row read after the answer still carries the notice, which
    # the route clears once the response is written (phase 2c).
    assert receipt.request_id == "native-rid" and receipt.environment_notice is not None
    assert row(case).notice_pending is False
    assert any("NATIVE_BINDING_UNRECORDED operation=locate code=TABLE_UNAVAILABLE" in record.getMessage()
               for record in caplog.records)
    case.repository.fail_reads, case.repository.fail_writes = 1, 1
    case.remote.completed("native-rid")
    again = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert again.status_code == 202, again.text


def test_responses_submit_route_carries_the_notice_to_the_owner(bound, responses_api):
    case = bound
    claim(case, observed="40")
    body = InstructionSubmit(request_id="responses-rid", content="Original user text").model_dump(mode="json")
    accepted = case.client.post("/work-policy/v1/responses-turns/submit", json=body, headers=case.headers)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["environment_notice"] == {
        "kind": "platform_version_changed", "from_version": "41", "to_version": "40"}


@pytest.mark.parametrize("change", [
    {"drift": False, "notice_to_version": None},  # a pending notice without the drift flag
    {"notice_to_version": None},  # the flag without the version it was set by
    {"drift": False, "notice_pending": False},  # a notice version without the flag
    {"notice_to_version": "41"},  # the "drift" version equals the creation version
    {"previous_sessions": [{"hosted_session_id": "SID", "agent_version": "39"}]},  # the current SID as a previous one
    {"previous_sessions": [{"hosted_session_id": "old", "agent_version": "39"},
                           {"hosted_session_id": "old", "agent_version": "38"}]},  # a previous SID twice
])
def test_a_stored_row_breaking_the_drift_or_previous_sid_rules_reads_back_invalid(bound, change):
    case = bound
    payload = claim(case, observed="40").model_dump(mode="json")
    assert (payload["drift"], payload["notice_pending"], payload["notice_to_version"]) == (True, True, "40")
    changed = {**payload, **change}
    for item in changed["previous_sessions"]:
        if item["hosted_session_id"] == "SID":
            item["hosted_session_id"] = case.sid
    case.repository.data.clear()
    case.repository.create(case.store.partition_key, case.store.row_key(case.agent_id), changed)
    with pytest.raises(Problem) as invalid:
        case.store.read(case.agent_id)
    assert (invalid.value.status, invalid.value.body["error"]["code"]) == (409, "NATIVE_BINDING_INVALID")


@pytest.mark.parametrize("status,code,reason", [
    (409, "NATIVE_SESSION_CHANGED", "version"), (403, "NATIVE_TURNS_DISABLED", "profile")])
def test_a_newer_images_refusal_before_dispatch_records_the_vm_version_and_is_never_a_refusal(
        bound, monkeypatch, status, code, reason):
    """ADR-0009 phase 3 consumes what phase 2a added (``not_dispatched``, ``reason``, ``actual_version``): the VM's
    version goes into the binding row (``vm``), and the owner never sees a version refusal. The version refusal is
    resent once with the same RID at that version; the profile refusal is a same-RID resend by the client
    (``server_following``) after the retained follow (no in-request switch before 2d-i)."""
    case = bound
    claim(case)
    monkeypatch.setattr(NativeSessions, "advance", lambda self, client, command, **_: NativeEnvironmentView(
        agent_id=case.agent_id, request_id=command.request_id, state="pending", reason="source_active",
        previous_hosted_session_id=case.sid, previous_agent_version="41", hosted_session_id="fa-native-next",
        hosted_agent_version="41"))
    refusal = before_dispatch(Problem(status, code, "private"), reason, "40")
    refusing_submit(case, monkeypatch, refusal.body["error"], status=status)
    reported = submit(case)
    recorded = row(case)
    assert (recorded.observed.agent_version, recorded.observed.source) == ("40", "vm")
    assert recorded.drift and recorded.notice() == NativeEnvironmentNotice(from_version="41", to_version="40")
    error = reported.json()["error"]
    # This double refuses every submit, so the one resend at 40 is refused too and the client takes over.
    assert (reported.status_code, error["code"]) == (
        (409, "NATIVE_SESSION_CHANGED") if status == 409 else (503, "AGENT_VERSION_FOLLOWING")), reported.text
    assert error["not_dispatched"] is True and error["server_following"] is True
    assert "actual_version" not in error and "reason" not in error
    submits = [request.headers["x-client-fa-expected-version"] for request, command in case.remote.calls
               if command is None]
    assert submits == (["41", "40"] if status == 409 else ["41"])


def test_store_partition_is_not_the_authority_inventory(bound):
    case = bound
    assert case.store.partition_key.startswith("native-binding:")
    assert case.store.partition_key != case.composition.config.table.scope.partition_key
    assert isinstance(case.store, NativeBindingStore)


def switch_view(case, *, files_migrated, to="fa-native-next", version="42", previous=None):
    return NativeEnvironmentView(
        agent_id=case.agent_id, request_id="follow-switch", state="ready",
        previous_hosted_session_id=previous or case.sid, previous_agent_version="41", hosted_session_id=to,
        hosted_agent_version=version, **({"files_migrated": True, "files_manifest_sha256": "a" * 64}
                                         if files_migrated is True else
                                         {"files_migrated": False, "files_skip_request_id": "skip"}
                                         if files_migrated is False else {}))


@pytest.mark.parametrize(("files_migrated", "abandon", "kind"), [
    (True, None, "environment_updated"),
    (False, None, "environment_switched_without_files"),
    (False, "idle", "environment_switched_without_files"),
    (False, "deleted", "environment_source_retired"),
    (False, "missing", "environment_source_retired"),
])
def test_a_switch_sets_its_section_8_notice_in_the_slot(bound, files_migrated, abandon, kind):
    case = bound
    claim(case, observed="40")  # a drift notice is pending on the old SID; the switch clears it with the SID
    if abandon is not None:
        case.store.decide_abandon(case.agent_id, hosted_session_id=case.sid, basis="incompatible",
                                  source_status=abandon, created_agent_version="41")
    moved = case.store.record_switch(case.agent_id, switch_view(case, files_migrated=files_migrated))
    assert moved.notice() == NativeEnvironmentNotice(kind=kind)
    assert moved.drift is False and moved.notice_pending is False


def test_a_switch_without_the_files_feature_says_no_files_were_moved(bound):
    case = bound
    claim(case)
    moved = case.store.record_switch(case.agent_id, switch_view(case, files_migrated=None))
    assert moved.notice() == NativeEnvironmentNotice(kind="environment_switched_without_files")


def test_an_undelivered_no_files_notice_is_never_hidden_by_a_later_update(bound):
    case = bound
    claim(case)
    case.store.record_switch(case.agent_id, switch_view(case, files_migrated=False))
    later = switch_view(case, files_migrated=True, to="fa-native-43", version="43", previous="fa-native-next")
    moved = case.store.record_switch(case.agent_id, later)
    assert moved.notice() == NativeEnvironmentNotice(kind="environment_switched_without_files")


def test_drift_after_a_switch_never_replaces_its_undelivered_notice(bound):
    case = bound
    claim(case)
    case.store.record_switch(case.agent_id, switch_view(case, files_migrated=False))
    drifted = case.store.record_observed(case.agent_id, hosted_session_id="fa-native-next", agent_version="40",
                                         source="vm")
    assert drifted.drift and drifted.notice_pending  # recorded as before
    assert drifted.notice() == NativeEnvironmentNotice(kind="environment_switched_without_files")
    cleared = case.store.clear_notice(case.agent_id, drifted.notice())
    assert cleared.notice() is None and cleared.drift  # the more severe notice covered the drift one


def test_owner_submit_carries_the_switch_notice_once_and_clears_it_after_writing(bound):
    case = bound
    # Phase 3 locates by this row: a switch (no claim before it) made the fixture's SID the current one on the
    # selected version 41.
    case.store.record_switch(case.agent_id, switch_view(case, files_migrated=False, to=case.sid, version="41",
                                                        previous="older"))
    accepted = submit(case)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["environment_notice"] == {"kind": "environment_switched_without_files"}
    assert row(case).switch_notice is None
    case.remote.completed("native-rid")
    again = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert again.status_code == 202 and "environment_notice" not in again.json()


def test_the_switch_notice_is_not_sent_again_when_the_clock_does_not_tick_between_two_submits(bound, monkeypatch):
    """#912: ``clear_notice`` must refresh the kept row as ``clear_waiting`` does; a tied monotonic() tick
    (Windows, 15.6 ms) otherwise reuses the stale row that still holds the notice."""
    case = bound
    for module in (behavior_native_sessions, behavior_native_turn_api):  # the submit's start and the kept row's tick
        monkeypatch.setattr(module, "monotonic", lambda: 1000.0)
    case.store.record_switch(case.agent_id, switch_view(case, files_migrated=False, to=case.sid, version="41",
                                                        previous="older"))
    accepted = submit(case)
    assert accepted.json()["environment_notice"] == {"kind": "environment_switched_without_files"}
    case.remote.completed("native-rid")
    again = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert again.status_code == 202 and "environment_notice" not in again.json()


def asgi_submit(case, events, send_fails=False):
    """POST /submit straight through the ASGI app; ``events`` records each message sent, in time order."""
    body = json.dumps(InstructionSubmit(request_id="native-rid", content="Original user text").model_dump(
        mode="json")).encode()
    headers = [(key.lower().encode(), value.encode()) for key, value in {
        **case.headers, "content-type": "application/json", "content-length": str(len(body))}.items()]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": PREFIX + "/submit", "raw_path": (PREFIX + "/submit").encode(), "query_string": b"",
             "root_path": "", "headers": headers, "client": ("testclient", 50000), "server": ("testserver", 80)}
    chunks = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return chunks.pop(0) if chunks else {"type": "http.disconnect"}

    async def send(message):
        if send_fails and message["type"] == "http.response.body":
            raise OSError("synthetic: the client went away before the body was written")
        events.append(message["type"])

    async def run():
        try:
            await case.client.app(scope, receive, send)
        except OSError:
            events.append("send-failed")

    with case.client._portal_factory() as portal:  # the fixture's own loop: no new event loop or socket
        portal.call(run)


def test_the_notice_is_cleared_only_after_the_response_body_was_written(bound, monkeypatch):
    case = bound
    claim(case, observed="40")
    original = NativeBindingStore.clear_notice
    events = []

    def clearing(store, agent_id, delivered):
        events.append("clear")
        return original(store, agent_id, delivered)

    monkeypatch.setattr(NativeBindingStore, "clear_notice", clearing)
    asgi_submit(case, events)  # one list: the clear is recorded where it happened relative to the sends
    assert events == ["http.response.start", "http.response.body", "clear"]
    assert row(case).notice_pending is False


def test_a_response_never_written_leaves_the_notice_pending(bound, monkeypatch):
    case = bound
    claim(case, observed="40")
    monkeypatch.setattr(NativeBindingStore, "clear_notice",
                        lambda *_a, **_k: pytest.fail("cleared before the response body was written"))
    events = []
    asgi_submit(case, events, send_fails=True)
    assert events == ["http.response.start", "send-failed"]
    assert row(case).notice_pending is True  # the next owner response shows it again (at least once)


@pytest.mark.parametrize(("meanwhile", "cleared"), [
    ({}, True),  # another writer touched the row (e.g. an observation), same notice: reread and clear again
    ({"switch_notice": "without_files"}, False),  # a newer, more severe notice was never shown: left alone
])
def test_a_clear_conflict_rereads_and_clears_only_the_delivered_notice(bound, meanwhile, cleared):
    case = bound
    delivered = claim(case, observed="40").notice()

    def other_writer():
        current, etag = case.store._read(case.agent_id)
        changed = current.model_copy(update={"created_at": NOW.isoformat(), **meanwhile})
        case.repository.replace(case.store.partition_key, case.store.row_key(case.agent_id),
                                changed.model_dump(mode="json"), etag)

    case.repository.before_write = other_writer
    result = case.store.clear_notice(case.agent_id, delivered)
    assert (result.notice() is None) is cleared
    assert row(case).created_at == NOW.isoformat()  # the other write was kept, never overwritten
    if not cleared:
        assert row(case).notice() == NativeEnvironmentNotice(kind="environment_switched_without_files")


def test_a_failed_clear_keeps_the_notice_for_the_next_owner_response(bound, caplog):
    case = bound
    claim(case, observed="40")
    original = case.repository.replace
    failed = []

    def replace(team, row_key, payload, etag):
        if not failed and payload.get("notice_pending") is False and payload.get("drift") is True:
            failed.append(True)
            raise Problem(503, "TABLE_UNAVAILABLE", "synthetic Table outage")
        return original(team, row_key, payload, etag)

    case.repository.replace = replace
    first = submit(case)
    assert first.status_code == 202 and first.json()["environment_notice"]["to_version"] == "40"
    assert failed and row(case).notice_pending is True
    assert any("NATIVE_BINDING_UNRECORDED operation=clear code=TABLE_UNAVAILABLE" in record.getMessage()
               for record in caplog.records)
    case.remote.completed("native-rid")
    again = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert again.json()["environment_notice"]["to_version"] == "40"  # shown again: at least once
    assert row(case).notice_pending is False


def test_non_owner_reads_and_reconcile_never_clear(bound):
    case = bound
    claim(case, observed="40")
    gateway = NativeTurnGateway(case.composition, enabled=True)
    gateway.submit(case.c.human, InstructionSubmit(request_id="group-rid", content="Group question"))
    # Even an owner_notice=True call outside the owner's HTTP route never clears: nothing was written yet.
    gateway.submit(case.c.human, InstructionSubmit(request_id="owner-rid", content="Owner text"), owner_notice=True)
    read = case.client.get(PREFIX + "/requests/owner-rid", headers=case.headers)
    assert read.status_code == 200 and "environment_notice" not in read.json()
    assert row(case).notice_pending is True


def test_an_old_bridge_gets_todays_drift_notice_only_and_nothing_is_cleared(bound):
    """A bridge without the notice-kinds header strictly decodes only the kinds it knew: no switch kind reaches it,
    so it never answers 502, and nothing is cleared it could not show; the drift notice is carried as before 2c."""
    case = bound
    claim(case, observed="40")  # the drift notice is pending
    current, etag = case.store._read(case.agent_id)
    case.repository.replace(case.store.partition_key, case.store.row_key(case.agent_id),
                            current.model_copy(update={"switch_notice": "without_files"}).model_dump(mode="json"),
                            etag)
    old_bridge(case)
    first = submit(case)
    assert first.status_code == 202, first.text
    assert first.json()["environment_notice"] == {
        "kind": "platform_version_changed", "from_version": "41", "to_version": "40"}
    assert row(case).switch_notice == "without_files" and row(case).notice_pending is True
    case.remote.completed("native-rid")
    case.headers = {**case.headers, **CONSOLE}  # the console is updated
    again = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert again.json()["environment_notice"] == {"kind": "environment_switched_without_files"}
    assert row(case).switch_notice is None and row(case).notice_pending is False


def test_an_old_bridge_with_only_a_switch_notice_pending_gets_no_notice(bound):
    case = bound
    # The switch that created this row moved the Agent to the target's session and version: no drift notice.
    case.store.record_switch(case.agent_id, switch_view(case, files_migrated=False, to=case.sid, previous="older",
                                                        version="41"))
    old_bridge(case)
    accepted = submit(case)
    assert accepted.status_code == 202 and "environment_notice" not in accepted.json()
    assert row(case).switch_notice == "without_files"


def pend_waiting(case):
    """Phase 6a (c): U0's target 42 deferred over 6 hours, the reconciler's note pending in the slot."""
    from shared_context.native_binding import NativeBindingIdleUpgrade

    current, etag = case.store._read(case.agent_id)
    waiting = NativeBindingIdleUpgrade(target_version="42", deferred_since="2026-10-13T00:00:00+00:00", waiting="pending")
    case.repository.replace(case.store.partition_key, case.store.row_key(case.agent_id),
                            current.model_copy(update={"idle_upgrade": waiting}).model_dump(mode="json"), etag)


def test_the_waiting_note_reaches_only_a_6a_c_bridge_once_and_never_teams(bound):
    case = bound
    claim(case)
    pend_waiting(case)
    assert row(case).notice() is None, "Teams' owner read carries no waiting note"
    phase_2c_bridge(case)
    first = submit(case)
    assert first.status_code == 202 and "upgrade_waiting_version" not in first.json()
    assert row(case).idle_upgrade.waiting == "pending", "nothing it could not show was cleared"
    case.remote.completed("native-rid")
    case.headers = {**case.headers, **CONSOLE}
    second = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert second.json()["upgrade_waiting_version"] == "42" and "environment_notice" not in second.json()
    assert row(case).idle_upgrade.waiting == "shown" and row(case).waiting_version() is None
    case.remote.completed("native-rid-2")
    third = submit(case, rid="native-rid-3", conversation_id="native-cid")
    assert "upgrade_waiting_version" not in third.json()


def test_no_waiting_note_once_the_platform_already_runs_the_target(bound):
    """#908: ``record_observed`` keeps ``idle_upgrade`` when the platform moves the VM to v42 itself, so the
    page must not say "有新版本 v42" while the Agent already runs v42."""
    case = bound
    claim(case)
    pend_waiting(case)
    assert row(case).waiting_version() == "42"
    case.store.record_observed(case.agent_id, hosted_session_id=case.sid, agent_version="42", source="vm")
    assert row(case).idle_upgrade.waiting == "pending" and row(case).waiting_version() is None


def test_a_slot_notice_takes_the_status_line_before_the_waiting_note_and_a_2c_bridge_still_gets_it(bound):
    case = bound
    case.store.record_switch(case.agent_id, switch_view(case, files_migrated=False, to=case.sid, version="41",
                                                        previous="older"))
    pend_waiting(case)
    phase_2c_bridge(case)
    first = submit(case)
    assert first.json()["environment_notice"] == {"kind": "environment_switched_without_files"}
    assert "upgrade_waiting_version" not in first.json() and row(case).idle_upgrade.waiting == "pending"
    case.remote.completed("native-rid")
    case.headers = {**case.headers, **CONSOLE}
    second = submit(case, rid="native-rid-2", conversation_id="native-cid")
    assert second.json()["upgrade_waiting_version"] == "42" and row(case).idle_upgrade.waiting == "shown"


def test_clearing_a_lost_fence_never_clears_the_newer_one_that_replaced_it():
    """#858: ``record_upgrade(upgrade=None, lost=...)`` clears only that lost fence."""
    from shared_context.native_binding import NativeBindingUpgrade

    store = NativeBindingStore(InMemoryRepository(), tenant_id="tenant", team_id="team", clock=lambda: NOW)
    store.claim("agent", hosted_session_id="fa-native-source", created_agent_version="41")

    def fence(sid, rid):
        return NativeBindingUpgrade(hosted_session_id=sid, agent_version="42", request_id=rid,
                                    started_at=NOW.isoformat())

    lost, newer = fence("fa-native-lost", "rid-lost"), fence("fa-native-newer", "rid-newer")
    store.record_upgrade("agent", hosted_session_id="fa-native-source", upgrade=newer)
    store.record_upgrade("agent", hosted_session_id="fa-native-source", upgrade=None, lost=lost)
    assert store.read("agent").upgrade == newer
    store.record_upgrade("agent", hosted_session_id="fa-native-source", upgrade=None, lost=newer)
    assert store.read("agent").upgrade is None
