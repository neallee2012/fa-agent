"""#1399: a binding's in-flight alert that keeps failing is retried less and less often by the routine clock."""

import json
import re
from pathlib import Path

import pytest

from instruction_flow_helpers import instruction_models  # fixture
from test_native_alert_ingress import (  # fixture
    ALERT_AUDIENCE, AZNS_OID, alert, alert_api, alert_responses, bind, jwk_client, native_api, post, responses_api,
    routine_api, signing_key, synthetic_standing_v1, token, view_of, webhook_token)
from test_native_responses import responses  # fixture
from test_native_turns import IDENTITY, local_env, native_retry_policy  # fixture


def stuck_read(*_args):
    from types import SimpleNamespace
    from shared_context.behavior_foundry import _turn_refusal
    raise _turn_refusal(SimpleNamespace(response=SimpleNamespace(status_code=409)), json.dumps({"error": {
        "code": "NATIVE_STATE_INVALID", "message": "x"}}).encode(), "read")


def test_a_stuck_alert_is_read_at_growing_intervals_up_to_900_seconds_and_resumes_when_it_can(alert_api, monkeypatch):
    from shared_context.native_routines import NativeRoutineService

    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    rid = post(case, binding_id, alert("alert-1")).json()["request_id"]
    now, reads, original = [0.0], [], NativeRoutineService._original

    def read(client, read_rid):
        reads.append(now[0])
        if now[0] < 2000:
            stuck_read()
        return original(client, read_rid)

    monkeypatch.setattr(NativeRoutineService, "_original", staticmethod(read))
    case.clock.monotonic = lambda: now[0]
    while now[0] < 2000:
        case.clock.tick()
        now[0] += 60
    # The first retry is the next tick; then 60, 120, 240, 480 and the 900 cap.
    assert reads == [0, 60, 120, 240, 480, 960, 1860]
    assert view_of(case, binding_id)["in_flight"] == rid
    # Backoff only waits; once Hosted answers again, the next due try sends the alert and frees the binding.
    case.remote.completed(rid)
    now[0] = 2800
    case.clock.tick()
    assert reads[-1] == 2800 and view_of(case, binding_id)["in_flight"] is None


def test_a_new_alert_after_a_backed_off_one_is_tried_on_the_next_tick(alert_api, monkeypatch):
    from shared_context.native_routines import NativeRoutineService

    case = alert_api
    binding_id = bind(case)["binding"]["binding_id"]
    first = post(case, binding_id, alert("alert-1")).json()["request_id"]
    now, reads, original, stuck = [0.0], [], NativeRoutineService._original, [True]

    def read(client, read_rid):
        reads.append((now[0], read_rid))
        if stuck[0]:
            stuck_read()
        return original(client, read_rid)

    monkeypatch.setattr(NativeRoutineService, "_original", staticmethod(read))
    case.clock.monotonic = lambda: now[0]
    for _ in range(3):
        case.clock.tick()
        now[0] += 60
    assert [at for at, _ in reads] == [0, 60, 120]
    # The binding is freed as a settled alert would; the next alert's webhook send is refused too, so it stays in flight.
    case.clock.alerts._settle(first)
    second = post(case, binding_id, alert("alert-2")).json()["request_id"]
    assert second != first and view_of(case, binding_id)["in_flight"] == second
    stuck[0] = False
    now[0] += 1
    case.clock.tick()
    assert reads[-1] == (now[0], second) and second in case.remote.records


def run_stuck(case, monkeypatch, until):
    from shared_context.native_routines import NativeRoutineService

    binding_id = bind(case)["binding"]["binding_id"]
    post(case, binding_id, alert("alert-1"))
    now, reads = [0.0], []

    def read(client, read_rid):
        reads.append(now[0])
        stuck_read()

    monkeypatch.setattr(NativeRoutineService, "_original", staticmethod(read))
    case.clock.monotonic = lambda: now[0]
    while now[0] < until:
        case.clock.tick()
        now[0] += 60
    return reads


@pytest.fixture
def cap_env(request, monkeypatch):
    """Sets the environment variable before ``alert_api`` builds the app (list it first among a test's fixtures)."""
    monkeypatch.setenv("FA_ALERT_RETRY_BACKOFF_MAX_SECONDS", request.param)


@pytest.mark.parametrize("cap_env, reads", [
    # The waits double (60 ... 1920) and then stop at the 3600 cap, which the 900 default would have reached long before.
    ("3600", [0, 60, 120, 240, 480, 960, 1920, 3840, 7440]),
    ("120", [0, 60, 120, 240, 360, 480, 600, 720]),
], indirect=["cap_env"])
def test_the_api_clock_backs_off_up_to_the_cap_the_environment_sets(cap_env, alert_api, monkeypatch, reads):
    until = reads[-1] + 60
    assert run_stuck(alert_api, monkeypatch, until) == reads


def test_the_outage_mail_rule_reads_the_failures_the_clock_logs(alert_api, monkeypatch, caplog):
    rule = (Path(__file__).parents[2] / "infra/shared-context/outage-email.bicep").read_text(encoding="utf-8")
    pattern = re.search(r"extract\(@'(FA_ALERT_CLOCK_BACKOFF [^']+)'", rule)[1]
    run_stuck(alert_api, monkeypatch, until=180)
    found = [re.search(pattern, line) for line in caplog.messages]
    assert [int(match[1]) for match in found if match] == [2, 3]  # the rule mails the owner from 3


def test_the_cap_setting_defaults_to_900_and_refuses_what_is_out_of_bounds():
    from shared_context.errors import Problem
    from shared_context.native_alerts import alert_ingress_settings

    base = {"FA_ALERT_INGRESS": "1", "FA_NATIVE_ROUTINES_ENABLED": "1", "FA_NATIVE_ROUTINE_CLOCK": "api",
            "FA_ALERT_AUDIENCE": ALERT_AUDIENCE, "FA_ALERT_AZNS_OID": AZNS_OID}
    assert alert_ingress_settings(base).retry_cap_seconds == 900
    for value, cap in (("60", 60), ("3600", 3600), ("86400", 86400)):
        assert alert_ingress_settings({**base, "FA_ALERT_RETRY_BACKOFF_MAX_SECONDS": value}).retry_cap_seconds == cap
    for value in ("", "0", "59", "86401", "-1", "09000", "1.5", "1h", " 900", "9" * 7):
        with pytest.raises(Problem) as error:
            alert_ingress_settings({**base, "FA_ALERT_RETRY_BACKOFF_MAX_SECONDS": value})
        assert error.value.body["error"]["code"] == "ALERT_INGRESS_DISABLED", value
    # Off means off: the cap is only read with the ingress on.
    assert alert_ingress_settings({"FA_ALERT_INGRESS": "0", "FA_ALERT_RETRY_BACKOFF_MAX_SECONDS": "x"}) is None
