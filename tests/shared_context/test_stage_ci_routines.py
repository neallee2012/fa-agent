"""Stage CI accepts the native routine flags with the same rules as Agent sync and the API (README#native-routines-stage).

The checks run in `ci_deploy.py meta`, before any build or write, so a bad value never leaves the API updated and
the Agents not following. Offline: ci_deploy is loaded from its file; Agent sync and the API checks are the real code.
"""

import copy
import importlib.util
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared_context import behavior_agent_versions as versions
from shared_context.errors import Problem

ROOT = Path(__file__).resolve().parents[2]
A, B = "fa-stage-a", "fa-stage-b"
HOSTED_ON = {"FA_NATIVE_ROUTINES_ENABLED": "1", "FA_NATIVE_ROUTINE_PROPOSALS": "1"}
API_ON = {"FA_NATIVE_ROUTINES_ENABLED": "1", "FA_NATIVE_ROUTINE_CLOCK": "api", "FA_NATIVE_ROUTINE_PROPOSALS": "1"}


def load_ci():
    spec = importlib.util.spec_from_file_location("offline_stage_ci_routines", ROOT / "deploy" / "stage" / "ci_deploy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.use_profile(ROOT / "deploy" / "stage" / "stage.json")
    # ADR-0009 2d-ii deploys only with the 2d-i switch on (2d-ii merges after stage has it on); a test of the off
    # profile sets "0" itself.
    module.STAGE["api_environment"]["FA_NATIVE_SESSION_GUARD_ENFORCE"] = "1"
    return module


def routines_off(stage):
    """The stage settings before the enabling PR, so each case starts from "off" whatever stage.json holds now."""
    for place in (stage["api_environment"], stage["console_environment"],
                  *(item.get("hosted_environment") or {} for item in stage["agents"])):
        for key in (*API_ON, *HOSTED_ON):
            place.pop(key, None)
    return stage


@pytest.fixture
def ci(monkeypatch):
    module = load_ci()
    routines_off(module.STAGE)
    monkeypatch.setattr(module, "release", lambda: "test")
    return module


def agent(ci, name):
    return next(item for item in ci.STAGE["agents"] if item["name"] == name)


def turn_on(ci):
    """What the separate enabling PR sets (README#native-routines-stage)."""
    for name in (A, B):
        agent(ci, name)["hosted_environment"].update(HOSTED_ON)
    ci.STAGE["api_environment"].update(API_ON)
    ci.STAGE["console_environment"]["FA_NATIVE_ROUTINES_ENABLED"] = "1"


def stops(call, *args):
    try:
        call(*args)
    except SystemExit:
        return True
    return False


def refused(environment, idle=3600):
    try:
        versions._check_environment(environment, idle)
    except Problem as error:
        assert error.body["error"]["code"] == "HOSTED_ENVIRONMENT_INVALID"
        return True
    return False


def test_ci_reads_the_one_hosted_key_list_that_sync_accepts():
    ci = load_ci()
    assert ci.hosted_flags() == versions._ENVIRONMENT_FLAGS
    assert {"FA_NATIVE_ROUTINES_ENABLED", "FA_NATIVE_ROUTINE_PROPOSALS"} <= ci.hosted_flags()
    assert ci.HOSTED_VALUE_KEYS < ci.hosted_flags()


def test_ci_and_sync_accept_and_refuse_the_same_hosted_overlays():
    ci = load_ci()
    values = ["0", "1", "2", "true", "", "api", "foundry-native-v1", "foundry-native-v2", "foundry-native-v3",
              "foundry-native-v4", "600",
              "0600", "65", "94", "95", "0.65", "Asia/Taipei", "a\nb", "x" * 2049, "foundry", "cosmos", "gpt-5.4-mini"]
    cases = [{key: value} for key, value in itertools.product(sorted(versions._ENVIRONMENT_FLAGS), values)]
    cases += [{"AZURE_CLIENT_SECRET": "synthetic"}, {"FA_NATIVE_ROUTINE_CLOCK": "api"}, {}, ["not", "a", "dict"],
              {**HOSTED_ON, "FA_NATIVE_HITL_ENABLED": "1"}, {"FA_NATIVE_ROUTINES_ENABLED": 1}]
    for environment in cases:
        assert stops(ci._check_hosted, "agent", environment, 3600) == refused(environment), environment
    for idle in (119, 120, 3600, 3601, "3600"):
        assert stops(ci._check_hosted, "agent", {}, idle) == refused({}, idle), idle


def test_ci_and_sync_refuse_exactly_the_compaction_percents_the_runtime_would_not_start_with():
    """Agent sync and ci_deploy each copy native_compaction_threshold's rule; all three must agree."""
    from shared_context.behavior_native_turn_wire import native_compaction_threshold
    ci = load_ci()
    for value in ("0", "1", "9", "10", "65", "89", "90", "94", "95", "99", "100", "065", "6.5", " 65", "65%", ""):
        environment = {"FA_NATIVE_COMPACTION_PERCENT": value}
        try:
            native_compaction_threshold(environment)
        except Problem:
            assert refused(environment) and stops(ci._check_hosted, "agent", environment, 3600), value
        else:
            assert not refused(environment) and not stops(ci._check_hosted, "agent", environment, 3600), value

def test_ci_and_sync_accept_exactly_the_unattended_ask_seconds_the_runtime_reads_as_written():
    """FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS: sync and ci_deploy take 0..3600 in canonical digits, which the Hosted
    runtime reads as that many seconds; anything else they refuse before any Agent is written. Unset asks no one."""
    from shared_context.native_hitl_wire import unattended_ask_seconds
    ci = load_ci()
    assert unattended_ask_seconds({}) == 0
    for value in ("0", "1", "9", "10", "300", "999", "1000", "2999", "3000", "3599", "3600"):
        environment = {"FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS": value}
        assert unattended_ask_seconds(environment) == int(value), value
        assert not refused(environment) and not stops(ci._check_hosted, "agent", environment, 3600), value
    for value in ("3601", "4000", "9999", "-1", "0300", "00", " 300", "300s", "1e3", "3.5", "３００", ""):
        environment = {"FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS": value}
        assert refused(environment) and stops(ci._check_hosted, "agent", environment, 3600), value


def test_ci_and_sync_accept_the_cosmos_memory_overlay_azd_writes():
    # ADR-0011 (deploy/azd/profile.py): private with memory on gives every assistant these two values.
    ci = load_ci()
    memory = {"FA_MEMORY_BACKEND": "cosmos", "FA_MEMORY_EXTRACTION_MODEL": "gpt-5.4-mini", "FA_TEAM_MEMORY_ENABLED": "1"}
    assert versions._check_environment(memory, 3600) == memory
    assert not stops(ci._check_hosted, "agent", memory, 3600)
    for bad in ({**memory, "FA_MEMORY_BACKEND": "Cosmos"}, {**memory, "FA_MEMORY_BACKEND": "1"},
                {**memory, "FA_MEMORY_EXTRACTION_MODEL": ""}, {**memory, "FA_MEMORY_EXTRACTION_MODEL": "a\nb"}):
        assert refused(bad) and stops(ci._check_hosted, "agent", bad, 3600), bad


def test_ci_accepts_a_v3_hosted_definition_and_the_api_on_v3(ci, monkeypatch):
    """ADR-0009 2d-i: a Hosted definition declares the Hosted profile (only through the 2d-i switch, P9; v3 from 3d-i).
    ADR-0009 3d-ii: the API's own FA_NATIVE_TURNS is v3 as well; the v1 string stops the routine clock check."""
    from shared_context.native_responses_wire import ACCEPTED_STATE_PROFILES, UNLABELED_STATE_PROFILE
    assert ci.HOSTED_STATE_PROFILES == ACCEPTED_STATE_PROFILES
    monkeypatch.setattr(ci, "missing_2di", lambda commit=None: [])
    ci.STAGE["api_environment"][ci.SESSION_GUARD] = "1"
    assert ci.hosted_environment()[agent(ci, A)["agent_id"]]["FA_NATIVE_TURNS"] == "foundry-native-v3"  # 3d-i
    ci.STAGE["api_environment"].update({**API_ON, "FA_NATIVE_HITL_ENABLED": "1", "FA_NATIVE_TURNS": "foundry-native-v3"})
    assert ci.api_routines() is True
    ci.STAGE["api_environment"]["FA_NATIVE_TURNS"] = UNLABELED_STATE_PROFILE
    with pytest.raises(SystemExit):
        ci.api_routines()
    ci.STAGE["api_environment"]["FA_NATIVE_TURNS"] = "foundry-native-v2"
    with pytest.raises(SystemExit):
        ci.api_routines()


def test_the_enabling_settings_pass_meta_and_reach_sync_api_and_the_workbench(ci, capsys):
    turn_on(ci)
    ci.meta()
    assert "release=test" in capsys.readouterr().out
    overlay = ci.hosted_environment()
    for name in (A, B):
        environment = overlay[agent(ci, name)["agent_id"]]
        assert {key: environment[key] for key in HOSTED_ON} == HOSTED_ON
        assert versions._check_environment(environment, ci.STAGE["hosted_idle_timeout_seconds"]) == environment
    script = ci._sync_script("registry.invalid/hosted@sha256:" + "a" * 64)
    assert "FA_NATIVE_ROUTINES_ENABLED" in script and "FA_NATIVE_ROUTINE_PROPOSALS" in script
    assert ci.api_routines() is True
    assert ci.console_overlay(ci.STAGE["console_environment"])["FA_NATIVE_ROUTINES_ENABLED"] == "1"


def test_the_api_starts_with_the_enabling_settings_and_with_them_set_to_zero(monkeypatch):
    from shared_context.native_routine_auth import routine_clock_enabled
    from shared_context.native_routine_wire import native_routines_enabled, routine_proposals_enabled
    for environment, on in ((API_ON, True), ({key: "0" for key in API_ON}, False)):
        assert routine_clock_enabled(environment) is on and native_routines_enabled(environment) is on
        assert routine_proposals_enabled(environment) is on


def test_whatever_the_api_would_refuse_at_startup_stops_in_meta_first(ci):
    from shared_context.native_routine_auth import routine_clock_enabled
    from shared_context.native_routine_wire import native_routines_enabled, routine_proposals_enabled
    options = (None, "0", "1", "api", "true")
    base = copy.deepcopy(ci.STAGE["api_environment"])
    for routines, clock, proposals in itertools.product(options, repeat=3):
        environment = {key: value for key, value in zip(API_ON, (routines, clock, proposals)) if value is not None}
        ci.STAGE["api_environment"] = {**base, **environment}
        api_refuses = False
        for check in (routine_clock_enabled, native_routines_enabled, routine_proposals_enabled):
            try:
                check(environment)
            except Problem:
                api_refuses = True
        if api_refuses:
            assert stops(ci.api_routines), environment


@pytest.mark.parametrize("change", [
    # Hosted: a value Agent sync refuses, or a schedule tool that would never be offered.
    ("hosted", {"FA_NATIVE_ROUTINES_ENABLED": "true"}),
    ("hosted", {"FA_NATIVE_ROUTINE_PROPOSALS": "yes"}),
    ("hosted", {"FA_NATIVE_ROUTINE_PROPOSALS": "1"}),
    ("hosted", {"FA_NATIVE_ROUTINE_CLOCK": "api"}),
    # API: a value the API refuses at startup, a clock that never starts, or cards that would always be refused.
    ("api", {"FA_NATIVE_ROUTINES_ENABLED": "on"}),
    ("api", {"FA_NATIVE_ROUTINE_CLOCK": "job", "FA_NATIVE_ROUTINES_ENABLED": "1"}),
    ("api", {"FA_NATIVE_ROUTINE_CLOCK": "api"}),
    ("api", {"FA_NATIVE_ROUTINE_PROPOSALS": "1", "FA_NATIVE_ROUTINES_ENABLED": "1"}),
    ("api", {**API_ON, "FA_NATIVE_HITL_ENABLED": "0"}),
    ("api_no_turns", API_ON),
    # Across components: the Agents and the workbench reach routines only through the API.
    ("hosted", {**HOSTED_ON, "FA_NATIVE_HITL_ENABLED": "1"}),
    ("console", {"FA_NATIVE_ROUTINES_ENABLED": "1"}),
    # Workbench: only "0" or "1".
    ("console", {"FA_NATIVE_ROUTINES_ENABLED": "yes"}),
    ("console", {"FA_NATIVE_ROUTINE_CLOCK": "api"}),
])
def test_meta_stops_on_bad_routine_settings_before_any_build(ci, capsys, change):
    where, values = change
    if where == "hosted":
        agent(ci, A)["hosted_environment"].update(values)
    elif where == "console":
        ci.STAGE["console_environment"].update(values)
    else:
        ci.STAGE["api_environment"].update(values)
        if where == "api_no_turns":
            ci.STAGE["api_environment"].pop("FA_NATIVE_TURNS")
    with pytest.raises(SystemExit):
        ci.meta()
    assert capsys.readouterr().out == "", "nothing reaches $GITHUB_OUTPUT, so no build or write starts"


def test_turning_off_means_zero_not_a_deleted_key():
    """Sync keeps a served value the overlay no longer names, and the API update refuses a deployed ENV the repo
    dropped; only an explicit "0" turns a routine flag off."""
    served = {"kind": "hosted", "image": "old", "environment_variables": {**HOSTED_ON, "FA_NATIVE_HITL_ENABLED": "1"},
              "session_configuration": {"idle_timeout_seconds": 3600}}
    source = lambda: (copy.deepcopy(served), "agent:1")
    dropped, _ = versions.desired_source(source, {"FA_NATIVE_HITL_ENABLED": "1"}, idle_timeout_seconds=3600)()
    off, _ = versions.desired_source(source, {key: "0" for key in HOSTED_ON}, idle_timeout_seconds=3600)()
    assert dropped["environment_variables"]["FA_NATIVE_ROUTINE_PROPOSALS"] == "1", "a deleted key stays on"
    assert {key: off["environment_variables"][key] for key in HOSTED_ON} == {key: "0" for key in HOSTED_ON}


def test_turning_off_the_api_by_deleting_keys_stops_instead_of_dropping_them(ci, monkeypatch):
    deployed = [{"name": key, "value": value} for key, value in {**ci.STAGE["api_environment"], **API_ON}.items()]

    def rest(method, path, body=None):
        assert method == "GET", "nothing is written"
        return {"properties": {"template": {"containers": [{"name": "app", "image": "old", "env": copy.deepcopy(deployed)}]},
                               "configuration": {"secrets": []}}}

    monkeypatch.setattr(ci, "rest", rest)
    with pytest.raises(SystemExit) as stopped:
        ci._update_container("containerApps", ci.STAGE["api_app"], "img", "s1", environment=ci.STAGE["api_environment"])
    assert "FA_NATIVE_ROUTINE_CLOCK" in str(stopped.value)


@pytest.mark.parametrize("replicas,stopped", [(0, True), ("missing", True), (None, True), (1, False), (2, False)])
def test_guard_stops_when_the_api_clock_would_not_stay_resident(ci, monkeypatch, replicas, stopped):
    turn_on(ci)
    scale = {} if replicas == "missing" else {"minReplicas": replicas}
    monkeypatch.setattr(ci, "rest", lambda method, path, body=None: {"properties": {
        "template": {"scale": scale, "containers": [{"env": [{"name": ci.API_CONFIG_ENV, "value": ci._config_bytes().decode()}]}]},
        "configuration": {"secrets": [{"name": "fa-feed-mcp-signing-key"}]},
        "latestReadyRevisionName": ci.STAGE["api_app"] + "--abcdef1-r1-1"}})

    class PastTheClockCheck(Exception):
        pass

    def run(*args, **kwargs):
        raise PastTheClockCheck()

    monkeypatch.setattr(ci.subprocess, "run", run)
    expected = SystemExit if stopped else PastTheClockCheck
    with pytest.raises(expected) as raised:
        ci.guard()
    if stopped:
        assert "minReplicas" in str(raised.value)


def test_stage_json_turns_routines_on_for_a_b_the_api_and_the_workbench(capsys):
    """The enabling settings (README#native-routines-stage); off later means every key to "0", never a deleted key."""
    stage = json.loads((ROOT / "deploy" / "stage" / "stage.json").read_text(encoding="utf-8"))
    assert {key: stage["api_environment"][key] for key in API_ON} == API_ON
    assert stage["console_environment"]["FA_NATIVE_ROUTINES_ENABLED"] == "1"
    for item in stage["agents"]:
        hosted = item.get("hosted_environment") or {}
        expected = HOSTED_ON if item["name"] in {A, B} else {}
        assert {key: hosted[key] for key in HOSTED_ON if key in hosted} == expected, item["name"]
    ci = load_ci()
    ci.release = lambda: "test"
    ci.meta()
    assert "release=test" in capsys.readouterr().out and ci.api_routines() is True


def test_turning_stage_off_sets_every_routine_key_to_zero_and_passes_meta(capsys):
    ci = load_ci()
    ci.release = lambda: "test"
    for place in (ci.STAGE["api_environment"], ci.STAGE["console_environment"],
                  *(item.get("hosted_environment") or {} for item in ci.STAGE["agents"])):
        for key in (*API_ON, *HOSTED_ON):
            if key in place:
                place[key] = "0"
    ci.meta()
    assert "release=test" in capsys.readouterr().out and ci.api_routines() is False


def test_stage_refuses_the_dev_only_cut_fault_hook(capsys):
    """ADR-0009 gate 2's fault hook holds every files fence to its bound: dev only, refused in meta for stage."""
    ci = load_ci()
    ci.release = lambda: "test"
    ci.STAGE["api_environment"]["FA_NATIVE_CUT_FAULT"] = "after_pending"
    with pytest.raises(SystemExit, match="FA_NATIVE_CUT_FAULT"):
        ci.meta()
    ci.STAGE["environment"] = "dev"
    ci.api_faults()


def test_meta_refuses_exactly_the_capability_limits_the_api_would_not_start_with(monkeypatch):
    """ci_deploy keeps its own copy of selection_max's rule (it never imports shared_context): both must agree."""
    from shared_context.behavior_capabilities import DEFAULT_SELECTION_MAX, MAX_CAPABILITIES, selection_max
    ci = load_ci()
    assert (ci.CAPABILITY_DEFAULT, ci.CAPABILITY_BOUND) == (DEFAULT_SELECTION_MAX, MAX_CAPABILITIES)
    bound = MAX_CAPABILITIES
    for value in ("0", "1", "012", "twelve", "-1", "", str(DEFAULT_SELECTION_MAX), str(bound), str(bound + 1)):
        monkeypatch.setenv("FA_CAPABILITY_SELECTION_MAX", value)
        ci.STAGE["api_environment"]["FA_CAPABILITY_SELECTION_MAX"] = value
        try:
            selection_max()
        except Problem:
            with pytest.raises(SystemExit, match="FA_CAPABILITY_SELECTION_MAX"):
                ci.api_capability_limit()
        else:
            assert ci.api_capability_limit() is (int(value) > DEFAULT_SELECTION_MAX), value
            assert value not in {str(bound + 1), "0"}
    ci.STAGE["api_environment"]["FA_CAPABILITY_SELECTION_MAX"] = 32  # a JSON number: the API only ever reads strings
    with pytest.raises(SystemExit, match="FA_CAPABILITY_SELECTION_MAX"):
        ci.api_capability_limit()
    ci.STAGE["api_environment"].pop("FA_CAPABILITY_SELECTION_MAX")
    assert ci.api_capability_limit() is False


def test_meta_refuses_exactly_the_skill_limits_the_api_would_not_start_with(monkeypatch):
    from shared_context.m3_skills import DEFAULT_SKILL_SELECTION_MAX, MAX_SKILLS, skill_selection_max
    ci = load_ci()
    assert (ci.SKILL_DEFAULT, ci.SKILL_BOUND) == (DEFAULT_SKILL_SELECTION_MAX, MAX_SKILLS)
    for value in ("0", "1", "04", "four", "-1", "", "4", "5", str(MAX_SKILLS), str(MAX_SKILLS + 1), "100"):
        monkeypatch.setenv("FA_SKILL_SELECTION_MAX", value)
        ci.STAGE["api_environment"]["FA_SKILL_SELECTION_MAX"] = value
        try:
            skill_selection_max()
        except Problem:
            with pytest.raises(SystemExit, match="FA_SKILL_SELECTION_MAX"):
                ci.api_skill_limit()
        else:
            assert ci.api_skill_limit() is (int(value) > DEFAULT_SKILL_SELECTION_MAX), value
    ci.STAGE["api_environment"]["FA_SKILL_SELECTION_MAX"] = 32  # a JSON number: the API only ever reads strings
    with pytest.raises(SystemExit, match="FA_SKILL_SELECTION_MAX"):
        ci.api_skill_limit()
    ci.STAGE["api_environment"].pop("FA_SKILL_SELECTION_MAX")
    assert ci.api_skill_limit() is False


def test_meta_refuses_exactly_the_alert_retry_caps_the_api_would_not_start_with():
    """ci_deploy keeps its own copy of retry_cap_seconds' rule (it never imports shared_context): both must agree."""
    from shared_context.native_alerts import RETRY_CAP_DEFAULT, RETRY_CAP_ENV, RETRY_CAP_MAX, RETRY_CAP_MIN, retry_cap_seconds
    ci = load_ci()
    assert (RETRY_CAP_DEFAULT, RETRY_CAP_MIN, RETRY_CAP_MAX) == (900, 60, 86400)
    ci.STAGE["hosted_idle_timeout_seconds"] = 60  # the idle rule is tested below; here only the value's own bounds
    for value in ("0", "59", "60", "061", "900", "3600", "86400", "86401", "1000000", "-1", "", "1h", " 900"):
        ci.STAGE["api_environment"][RETRY_CAP_ENV] = value
        try:
            expected = retry_cap_seconds({RETRY_CAP_ENV: value})
        except Problem:
            with pytest.raises(SystemExit, match=RETRY_CAP_ENV):
                ci.api_alert_retry_cap()
        else:
            ci.api_alert_retry_cap()
            assert expected == int(value) and 60 <= expected <= 86400, value
    ci.STAGE["api_environment"][RETRY_CAP_ENV] = 3600  # a JSON number: the API only ever reads strings
    with pytest.raises(SystemExit, match=RETRY_CAP_ENV):
        ci.api_alert_retry_cap()


@pytest.mark.parametrize("ingress, cap, idle, stops_meta", [
    ("1", None, 3600, True),     # the default 900 does not reach stage's 3600
    ("1", "900", 3600, True),
    ("1", "3599", 3600, True),
    ("1", "3600", 3600, False),
    ("1", "7200", 3600, False),
    ("1", None, 900, False),     # dev: the default is its idle timeout
    ("0", None, 3600, False),    # ingress off: the cap is never read
    (None, None, 3600, False),
])
def test_meta_refuses_an_alert_ingress_whose_retry_cap_is_below_the_hosted_idle_timeout(ingress, cap, idle, stops_meta):
    ci = load_ci()
    ci.STAGE["hosted_idle_timeout_seconds"] = idle
    for key, value in (("FA_ALERT_INGRESS", ingress), ("FA_ALERT_RETRY_BACKOFF_MAX_SECONDS", cap)):
        ci.STAGE["api_environment"].pop(key, None)
        if value is not None:
            ci.STAGE["api_environment"][key] = value
    assert stops(ci.api_alert_retry_cap) is stops_meta


def test_check_runs_the_alert_retry_cap_rule_and_dev_json_passes_it():
    """meta/check is where the rule bites: stage with the ingress on and the default cap stops, dev's own profile passes."""
    ci = load_ci()
    ci.check()
    ci.STAGE["api_environment"]["FA_ALERT_INGRESS"] = "1"
    ci.STAGE["api_environment"].pop("FA_ALERT_RETRY_BACKOFF_MAX_SECONDS", None)
    with pytest.raises(SystemExit, match="FA_ALERT_RETRY_BACKOFF_MAX_SECONDS"):
        ci.check()
    ci.STAGE["api_environment"]["FA_ALERT_RETRY_BACKOFF_MAX_SECONDS"] = "3900"
    ci.check()
    dev = load_ci()
    dev.use_profile(ROOT / "deploy" / "dev" / "dev.json")
    assert dev.STAGE["api_environment"]["FA_ALERT_INGRESS"] == "1" and dev.STAGE["hosted_idle_timeout_seconds"] == 900
    dev.api_alert_retry_cap()


def test_check_refuses_an_alert_ingress_without_the_approval_card_the_fix_now_runs_through():
    """ADR-0028: the suggestion card is gone, so an alert's fix runs only through a detached approval card."""
    ci = load_ci()
    ci.use_profile(ROOT / "deploy" / "dev" / "dev.json")
    assert ci.STAGE["api_environment"]["FA_ALERT_INGRESS"] == "1"
    ci.api_alert_fix_path()
    ci.STAGE["api_environment"].pop("FA_NATIVE_HITL_DETACHED_EXECUTOR")
    with pytest.raises(SystemExit, match="缺：api_environment$"):
        ci.check()
    ci.STAGE["api_environment"]["FA_NATIVE_HITL_DETACHED_EXECUTOR"] = "1"
    ci.STAGE["agents"][1]["hosted_environment"]["FA_NATIVE_HITL_DETACHED"] = "0"
    with pytest.raises(SystemExit, match="缺：fa-context-b$"):
        ci.api_alert_fix_path()
    ci.STAGE["api_environment"]["FA_ALERT_INGRESS"] = "0"
    assert stops(ci.api_alert_fix_path) is False
