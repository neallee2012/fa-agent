"""ADR-0015: Team owner model settings over the Team Skill row store; facts are immutable once effective."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from conftest import A, C, InMemoryRepository
from shared_context.behavior_api import _install_error_handlers
from shared_context.behavior_auth import BehaviorAuthSettings, BehaviorJwtVerifier, BehaviorPrincipal
from shared_context.behavior_instruction_models import InstructionModels
from shared_context.behavior_store import BehaviorStore
from shared_context.behavior_team_registry import TeamRegistry
from shared_context.behavior_work_policy import WorkPolicyControl
from shared_context.errors import Problem
from shared_context.m3_auth import ApprovalSettings
from shared_context.team_mcp import TeamMcpFoundryError
from shared_context.team_models import (
    MAX_DECISIONS, REFERENCE_FILE, TeamModelDecisionInput, TeamModels, TeamModelsView, reference_facts,
)
from shared_context.team_models_api import PREFIX, deployments_view, install_team_models_routes
from test_behavior_store import FakeTable, SCOPE
from test_m3_auth import CLIENT_ID, HUMAN_OID, jwk_client, signing_key, token  # noqa: F401

ROOT = Path(__file__).resolve().parents[2] / "src" / "fa-shared-context-poc"
NOW = datetime(2026, 11, 27, tzinfo=timezone.utc)
SECOND_OWNER = "99999999-9999-9999-9999-999999999999"
NEW = "gpt-6.2-sol-1"
FACTS = {"context_window_tokens": 1050000, "max_prompt_tokens": 272000, "max_output_tokens": 128000,
         "input_microusd_per_million": 2500000, "output_microusd_per_million": 15000000,
         "supports_reasoning_effort": True, "supports_reasoning_summary": True}
FOUNDRY = [
    {"name": "gpt-4.1-mini", "model_name": "gpt-4.1-mini", "model_version": "2025-04-14", "model_publisher": "OpenAI",
     "chat_completion": True},
    {"name": "gpt-5.4-mini", "model_name": "gpt-5.4-mini", "model_version": "2026-03-17", "model_publisher": "OpenAI",
     "chat_completion": True},
    {"name": NEW, "model_name": "gpt-6.2-sol", "model_version": "2026-11-17", "model_publisher": "OpenAI",
     "chat_completion": True},
    {"name": "Decision-1", "model_name": "Microsoft-Decision-1", "model_version": "1", "model_publisher": "Microsoft",
     "chat_completion": False},
    {"name": "text-embedding-3-small", "model_name": "text-embedding-3-small", "model_version": "1",
     "model_publisher": "OpenAI", "chat_completion": False},
]


def builtin(names=("gpt-4.1-mini", "gpt-5.4-mini"), default="gpt-5.4-mini"):
    catalog = json.loads((ROOT / "model-catalog.json").read_text(encoding="utf-8"))
    facts = json.loads((ROOT / "model-facts.json").read_text(encoding="utf-8"))
    return InstructionModels([entry for entry in catalog if entry["deployment"] in names], facts, default)


def team_models(repository=None):
    repository = repository or InMemoryRepository()
    return TeamModels(SimpleNamespace(
        repository=repository, approval=ApprovalSettings(HUMAN_OID, CLIENT_ID, A.team),
        _partition=lambda team: "m3-tenant-" + team))


def decision(decision_id, action="enable", facts=None):
    return TeamModelDecisionInput.model_validate_json(json.dumps(
        {"decision_id": decision_id, "action": action, **({} if facts is None else {"facts": facts})}))


class Foundry:
    def __init__(self, items=FOUNDRY):
        self.items, self.calls = list(items), 0

    def __call__(self):
        self.calls += 1
        if self.items is None:
            raise Problem(503, "TEAM_MODELS_LIST_FAILED", "list failed")
        return tuple(self.items)


@pytest.fixture
def setup():
    models, image, foundry = team_models(), builtin(), Foundry()

    def decide(name, body, etag=None, image=image):
        return models.decide(HUMAN_OID, name, etag, body, builtin=image, list_deployments=foundry, now=NOW)

    def current(name):
        return models.rows()[name][0]

    return SimpleNamespace(models=models, image=image, foundry=foundry, decide=decide, current=current,
                           resolve=lambda image=image: models.resolve(image, A.team))


def view_of(*args):
    """The bridge decodes this view with TeamModelsView, so drift fails here before it reaches the console."""
    view = deployments_view(*args)
    TeamModelsView.model_validate_json(json.dumps(view))
    return view


def menu(models):
    return [item["id"] for item in models.public()["models"]]


def code(info):
    return info.value.body["error"]["code"]


def test_a_team_without_rows_sees_exactly_the_built_in_list(setup):
    assert setup.resolve() is setup.image
    assert menu(setup.resolve()) == ["gpt-4.1-mini", "gpt-5.4-mini"]


def test_enabling_a_new_deployment_fixes_its_facts_and_prices_its_usage(setup):
    record = setup.decide(NEW, decision("d1", facts=FACTS))
    approval = record.payload["facts"]
    assert (approval["model_name"], approval["model_version"]) == ("gpt-6.2-sol", "2026-11-17")
    assert approval["approver_oid"] == HUMAN_OID and record.payload["enabled"] is True
    selected = setup.resolve().select(NEW)
    assert (selected.input_microusd_per_million, selected.output_microusd_per_million) == (2500000, 15000000)
    assert selected.capacity_snapshot().limits.max_prompt_tokens == 272000
    assert NEW in menu(setup.resolve())


def test_server_list_supplies_model_identity_not_the_request(setup):
    with pytest.raises(ValidationError):
        decision("d1", facts={**FACTS, "model_name": "spoofed"})
    setup.foundry.items = [item for item in FOUNDRY if item["name"] != NEW]
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d1", facts=FACTS))
    assert code(info) == "TEAM_MODEL_NOT_DEPLOYED"
    setup.foundry.items = [{**FOUNDRY[2], "chat_completion": False}]
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d1", facts=FACTS))
    assert code(info) == "TEAM_MODEL_NOT_DEPLOYED"
    setup.foundry.items = None
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d1", facts=FACTS))
    assert code(info) == "TEAM_MODELS_LIST_FAILED"


@pytest.mark.parametrize("change", [
    {"max_output_tokens": None}, {"input_microusd_per_million": 0}, {"output_microusd_per_million": 0},
    {"supports_reasoning_effort": None},
])
def test_required_and_positive_facts_are_enforced_by_the_body(change):
    facts = {key: value for key, value in {**FACTS, **change}.items() if value is not None}
    with pytest.raises(ValidationError):
        decision("d1", facts=facts)


@pytest.mark.parametrize("change", [
    {"max_prompt_tokens": 2000000},                                   # input above the context window
    {"context_window_tokens": 128010, "max_prompt_tokens": None},     # leaves under 50 input tokens
    {"context_window_tokens": None, "max_prompt_tokens": None},       # no input limit at all
])
def test_contradictory_or_unusable_limits_are_422_not_a_later_turn_failure(setup, change):
    facts = {key: value for key, value in {**FACTS, **change}.items() if value is not None}
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d1", facts=facts))
    assert info.value.status == 422 and code(info) == "TEAM_MODEL_FACTS_INVALID"
    assert setup.models.rows() == {}


def test_a_built_in_model_toggles_with_image_facts(setup):
    record = setup.decide("gpt-4.1-mini", decision("d1", "disable"))
    assert record.payload["facts"] is None
    assert "gpt-4.1-mini" not in menu(setup.resolve())
    assert setup.resolve().select("gpt-4.1-mini") == setup.image.select("gpt-4.1-mini")
    setup.decide("gpt-4.1-mini", decision("d2"), etag=record.etag)
    assert "gpt-4.1-mini" in menu(setup.resolve())
    assert setup.resolve().select("gpt-4.1-mini").context_window_tokens is None


def test_facts_cannot_change_and_first_enable_needs_them(setup):
    record = setup.decide(NEW, decision("d1", facts=FACTS))
    for name, body, etag in (
        (NEW, decision("d2", facts={**FACTS, "input_microusd_per_million": 1}), record.etag),
        ("gpt-4.1-mini", decision("d3", facts=FACTS), None),
        ("other-deployment", decision("d4"), None),
        ("other-deployment", decision("d5", "disable"), None),
        (NEW, decision("d6", "disable", facts=FACTS), record.etag),
    ):
        with pytest.raises(Problem) as info:
            setup.decide(name, body, etag)
        assert info.value.status == 422, name
    assert setup.current(NEW).payload == record.payload


def test_twenty_toggles_keep_facts_and_bound_the_row(setup):
    record = setup.decide(NEW, decision("d0", facts=FACTS))
    approval, sizes = record.payload["facts"], []
    for index in range(1, 41):
        record = setup.decide(NEW, decision(f"d{index:03d}", "disable" if index % 2 else "enable"), record.etag)
        sizes.append(len(json.dumps(record.payload)))
    assert record.payload["facts"] == approval and record.payload["enabled"] is True
    assert len(record.payload["decisions"]) == MAX_DECISIONS
    assert sizes[MAX_DECISIONS] == sizes[-2] and sizes[MAX_DECISIONS + 1] == sizes[-1]


def test_replay_returns_the_current_row_and_a_changed_replay_conflicts(setup):
    first = setup.decide(NEW, decision("d1", facts=FACTS))
    assert setup.decide(NEW, decision("d1", facts=FACTS)).payload == first.payload
    later = setup.decide(NEW, decision("d2", "disable"), first.etag)
    setup.foundry.items = []
    assert setup.decide(NEW, decision("d1", facts=FACTS)).payload == later.payload
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d1", "disable"), later.etag)
    assert code(info) == "TEAM_MODEL_DECISION_CONFLICT"


def test_etag_rules(setup):
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d1", facts=FACTS), etag='W/"stale"')
    assert info.value.status == 412
    record = setup.decide(NEW, decision("d1", facts=FACTS))
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d2", "disable"))
    assert info.value.status == 428
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d2", "disable"), etag='W/"stale"')
    assert info.value.status == 412
    assert setup.decide(NEW, decision("d2", "disable"), etag=record.etag).payload["enabled"] is False


def test_a_decision_older_than_the_window_cannot_replay(setup):
    record = setup.decide("gpt-4.1-mini", decision("d0", "disable"))
    for index in range(1, MAX_DECISIONS + 1):
        record = setup.decide("gpt-4.1-mini", decision(f"d{index}", "enable" if index % 2 else "disable"), record.etag)
    with pytest.raises(Problem) as info:
        setup.decide("gpt-4.1-mini", decision("d0", "disable"))
    assert info.value.status == 428
    assert setup.current("gpt-4.1-mini").payload == record.payload


@pytest.mark.parametrize("winner", ["other", "mine"])
def test_racing_first_enables(setup, winner):
    repository = setup.models.repository
    original = repository.create

    def create(team, row, payload):
        repository.create = original
        setup.decide(NEW, decision(winner, facts=FACTS))
        return original(team, row, payload)

    repository.create = create
    if winner == "other":
        with pytest.raises(Problem) as info:
            setup.decide(NEW, decision("mine", facts=FACTS))
        assert code(info) == "ALREADY_EXISTS"
    else:
        assert setup.decide(NEW, decision("mine", facts=FACTS)).payload["decisions"][0]["decision_id"] == "mine"


def test_a_double_submit_on_an_existing_row_replays_instead_of_412(setup):
    record = setup.decide(NEW, decision("d1", facts=FACTS))
    repository = setup.models.repository
    original = repository.replace

    def replace(team, row, payload, etag):
        repository.replace = original
        setup.decide(NEW, decision("d2", "disable"), record.etag)
        return original(team, row, payload, etag)

    repository.replace = replace
    assert setup.decide(NEW, decision("d2", "disable"), record.etag).payload == setup.current(NEW).payload
    current = setup.current(NEW).etag

    def other(team, row, payload, etag):
        repository.replace = original
        setup.decide(NEW, decision("other", "enable"), current)
        return original(team, row, payload, etag)

    repository.replace = other
    with pytest.raises(Problem) as info:
        setup.decide(NEW, decision("d3", "enable"), current)
    assert info.value.status == 412


def test_disable_and_reenable_need_no_foundry_list(setup):
    record = setup.decide(NEW, decision("d1", facts=FACTS))
    setup.foundry.items, calls = None, setup.foundry.calls
    record = setup.decide(NEW, decision("d2", "disable"), record.etag)
    setup.decide(NEW, decision("d3"), record.etag)
    assert setup.foundry.calls == calls


def test_the_default_cannot_be_disabled_and_always_shows(setup):
    with pytest.raises(Problem) as info:
        setup.decide("gpt-5.4-mini", decision("d1", "disable"))
    assert code(info) == "TEAM_MODEL_DEFAULT_REQUIRED"
    setup.decide("gpt-4.1-mini", decision("d1", "disable"))
    released = builtin(default="gpt-4.1-mini")
    assert "gpt-4.1-mini" in menu(setup.resolve(released))


def test_release_removal_and_addition(setup):
    setup.decide("gpt-4.1-mini", decision("d1", "disable"))
    removed = builtin(names=("gpt-5.4-mini",))
    with pytest.raises(Problem):
        setup.resolve(removed).select("gpt-4.1-mini")
    record = setup.current("gpt-4.1-mini")
    setup.foundry.items = [{**FOUNDRY[0]}]
    setup.decide("gpt-4.1-mini", decision("d2", facts=FACTS), record.etag, image=removed)
    assert setup.resolve(removed).select("gpt-4.1-mini").input_microusd_per_million == 2500000
    assert setup.resolve().select("gpt-4.1-mini").input_microusd_per_million == 2500000


def test_disabled_models_stay_selectable_for_existing_conversations(setup):
    record = setup.decide(NEW, decision("d1", facts=FACTS))
    setup.decide(NEW, decision("d2", "disable"), record.etag)
    assert NEW not in menu(setup.resolve())
    assert setup.resolve().select(NEW).output_microusd_per_million == 15000000


def test_table_failures_are_503_and_every_page_is_read(setup, monkeypatch):
    setup.decide("gpt-4.1-mini", decision("d1", "disable"))
    record = setup.decide(NEW, decision("d2", facts=FACTS))
    setup.decide(NEW, decision("d3", "disable"), record.etag)
    monkeypatch.setattr("shared_context.team_models.PAGE_ROWS", 1)
    assert set(setup.models.rows()) == {"gpt-4.1-mini", NEW}
    assert menu(setup.resolve()) == ["gpt-5.4-mini"]

    def broken(*_args, **_kwargs):
        raise Problem(503, "UPSTREAM_TABLE", "down")
    setup.models.repository.list_prefix = broken
    with pytest.raises(Problem) as info:
        setup.resolve()
    assert code(info) == "TEAM_MODELS_UNAVAILABLE"


def test_a_corrupt_row_is_503(setup):
    setup.decide("gpt-4.1-mini", decision("d1", "disable"))
    key = next(iter(setup.models.repository.data))
    setup.models.repository.data[key].payload["enabled"] = "no"
    with pytest.raises(Problem) as info:
        setup.resolve()
    assert code(info) == "TEAM_MODELS_UNAVAILABLE"


def test_a_second_agent_sees_changes_without_restart(setup):
    peer = team_models(setup.models.repository)
    assert peer.resolve(setup.image, A.team) is setup.image
    setup.decide(NEW, decision("d1", facts=FACTS))
    assert NEW in menu(peer.resolve(setup.image, A.team))
    assert peer.resolve(setup.image, C.team) is setup.image


def test_control_models_reads_the_team_each_time(setup):
    control = SimpleNamespace(runtime=SimpleNamespace(team_models=setup.models), builtin_models=setup.image,
                              policy=SimpleNamespace(template=SimpleNamespace(team_id=A.team)))
    assert WorkPolicyControl.models.fget(control) is setup.image
    setup.decide(NEW, decision("d1", facts=FACTS))
    assert NEW in menu(WorkPolicyControl.models.fget(control))
    control.runtime = SimpleNamespace()
    assert WorkPolicyControl.models.fget(control) is setup.image


def test_view_lists_chat_deployments_with_state_and_suggestions(setup):
    setup.decide("gpt-4.1-mini", decision("d1", "disable"))
    foundry = Foundry([*FOUNDRY, {**FOUNDRY[1], "name": "gpt-5.4-mini-copy"}])
    view = {item["deployment"]: item for item in view_of(setup.models, setup.image, foundry)["deployments"]}
    assert set(view) == {"gpt-4.1-mini", "gpt-5.4-mini", NEW, "gpt-5.4-mini-copy"}
    assert view["gpt-4.1-mini"]["status"] == "disabled" and view["gpt-4.1-mini"]["etag"]
    assert view["gpt-5.4-mini"]["status"] == "enabled" and view["gpt-5.4-mini"]["default"] is True
    assert view[NEW]["status"] == "needs_facts" and view[NEW]["suggested_facts"] is None
    assert view["gpt-5.4-mini-copy"]["suggested_facts"]["input_microusd_per_million"] == 750000
    assert not any(item["model_changed"] for item in view.values())
    assert view["gpt-5.4-mini-copy"]["suggested_sources"] is None
    moved = Foundry([{**FOUNDRY[0], "model_version": "2026-01-01"}])
    view = {item["deployment"]: item for item in view_of(setup.models, setup.image, moved)["deployments"]}
    assert view["gpt-4.1-mini"]["model_changed"] is True
    assert view["gpt-5.4-mini"]["in_foundry"] is False


KIMI = {"name": "kimi-new", "model_name": "Kimi-K2.6", "model_version": "2026-04-20", "model_publisher": None,
        "chat_completion": True, "sku": "GlobalStandard"}


def test_the_shipped_reference_loads_and_every_entry_passes_the_enable_checks():
    reference = reference_facts()
    kimi = reference[("Kimi-K2.6", "2026-04-20", "GlobalStandard")]
    assert kimi.facts.supports_image_input is True and kimi.sources
    assert reference[("Kimi-K2.6", "2026-04-20", "DataZoneStandard")].facts.input_microusd_per_million == 1045000


def test_a_catalog_model_gets_its_official_values_by_sku_and_enabling_with_them_works(setup):
    reference = reference_facts()
    datazone = {**KIMI, "name": "kimi-dz", "sku": "DataZoneStandard"}
    unknown = {**KIMI, "name": "kimi-ptu", "sku": "ProvisionedManaged"}
    foundry = Foundry([*FOUNDRY, KIMI, datazone, unknown])
    view = {item["deployment"]: item for item in
            view_of(setup.models, setup.image, foundry, reference)["deployments"]}
    assert view["kimi-new"]["suggested_facts"]["input_microusd_per_million"] == 950000
    assert view["kimi-new"]["suggested_facts"]["supports_image_input"] is True
    assert view["kimi-new"]["suggested_sources"] and view["kimi-new"]["suggested_note"]
    assert view["kimi-dz"]["suggested_facts"]["input_microusd_per_million"] == 1045000
    assert view["kimi-ptu"]["suggested_facts"] is None
    setup.foundry.items.append(KIMI)
    setup.decide("kimi-new", decision("k1", facts=view["kimi-new"]["suggested_facts"]))
    assert "kimi-new" in menu(setup.resolve()) and setup.resolve().select("kimi-new").supports_image_input is True
    view = {item["deployment"]: item for item in
            view_of(setup.models, setup.image, foundry, reference)["deployments"]}
    assert view["kimi-new"]["status"] == "enabled" and view["kimi-new"]["suggested_facts"] is None


def test_a_broken_or_duplicated_reference_is_refused(tmp_path):
    entry = json.loads(REFERENCE_FILE.read_text(encoding="utf-8"))[0]
    path = tmp_path / "reference.json"
    path.write_text(json.dumps([entry, entry]), encoding="utf-8")
    with pytest.raises(ValueError):
        reference_facts(path)
    path.write_text(json.dumps([{**entry, "facts": {**entry["facts"], "max_output_tokens": 262144}}]), encoding="utf-8")
    with pytest.raises(Problem):
        reference_facts(path)


@pytest.fixture
def api(auth, jwk_client, signing_key):  # noqa: F811
    models, image = team_models(), builtin()
    foundry = SimpleNamespace(items=list(FOUNDRY), fail=False)

    class Client:
        def list_deployments(self):
            if foundry.fail:
                raise TeamMcpFoundryError(403)
            return tuple(foundry.items)

    table = FakeTable()
    store = BehaviorStore(table, SCOPE)
    store.initialize()
    teams = TeamRegistry(store, tenant_id=auth.tenant_id, operator_oid=HUMAN_OID, legacy_team_id=A.team,
                         legacy_owner_oid=HUMAN_OID, agent_oids=tuple(auth.actors))
    operator = BehaviorPrincipal(auth.tenant_id, HUMAN_OID, A.team, "human", None,
                                 frozenset({"read", "submit", "approve"}))
    teams.register_owner(operator, "second-owner", C.team, SECOND_OWNER)
    verifier = BehaviorJwtVerifier(auth, BehaviorAuthSettings(HUMAN_OID, CLIENT_ID, A.team), jwk_client, teams=teams)
    app = FastAPI()
    _install_error_handlers(app)
    install_team_models_routes(app, SimpleNamespace(
        verifier=verifier, runtime=SimpleNamespace(team_models=models,
                                                   work_policy=SimpleNamespace(builtin_models=image))),
        foundry_factory=Client)

    def headers(identity="owner"):
        scopes = {"owner": "Behavior.Read Behavior.Approve", "read_only": "Behavior.Read",
                  "other_human": "Behavior.Read Behavior.Approve"}[identity]
        oid = SECOND_OWNER if identity == "other_human" else HUMAN_OID
        return {"Authorization": "Bearer " + token(signing_key, {"oid": oid, "scp": scopes}),
                "Content-Type": "application/json"}

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, headers=headers, foundry=foundry, models=models)


def test_routes_enable_list_and_refuse_non_owners(api):
    url = PREFIX + "/deployments"
    assert api.client.get(url, headers=api.headers("other_human")).status_code == 403
    body = {"decision_id": "d1", "action": "enable", "facts": FACTS}
    refused = api.client.post(url + "/" + NEW + "/decisions", headers=api.headers("read_only"), json=body)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "TEAM_MODELS_OWNER_ONLY"
    enabled = api.client.post(url + "/" + NEW + "/decisions", headers=api.headers(), json=body)
    assert enabled.status_code == 200 and enabled.headers["ETag"] and enabled.json()["enabled"] is True
    stale = api.client.post(url + "/" + NEW + "/decisions", headers={**api.headers(), "If-Match": 'W/"x"'},
                            json={"decision_id": "d2", "action": "disable"})
    assert stale.status_code == 412
    listed = api.client.get(url, headers=api.headers())
    assert listed.status_code == 200
    assert {item["deployment"]: item["status"] for item in listed.json()["deployments"]}[NEW] == "enabled"
    api.foundry.items.append(KIMI)
    kimi = {item["deployment"]: item for item in api.client.get(url, headers=api.headers()).json()["deployments"]}
    assert kimi["kimi-new"]["suggested_facts"]["supports_image_input"] is True and kimi["kimi-new"]["suggested_sources"]
    api.foundry.fail = True
    degraded = api.client.get(url, headers=api.headers())
    assert degraded.status_code == 200 and degraded.json()["foundry_error"] == "TEAM_MODELS_LIST_FAILED"
    row = {item["deployment"]: item for item in degraded.json()["deployments"]}[NEW]
    assert row["in_foundry"] is None and row["etag"] == enabled.headers["ETag"]
    disabled = api.client.post(url + "/" + NEW + "/decisions", headers={**api.headers(), "If-Match": row["etag"]},
                               json={"decision_id": "d3", "action": "disable"})
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    bad = api.client.post(url + "/bad%20name/decisions", headers=api.headers(), json=body)
    assert bad.status_code == 422
    missing = {**body, "decision_id": "d4", "facts": {k: v for k, v in FACTS.items() if k != "max_output_tokens"}}
    assert api.client.post(url + "/other/decisions", headers=api.headers(), json=missing).status_code == 422


def test_foundry_list_parses_sdk_deployments():
    from azure.ai.projects.models import ModelDeployment
    from shared_context.team_mcp import TeamMcpFoundryClient
    items = [ModelDeployment({"name": NEW, "type": "ModelDeployment", "modelName": "gpt-6.2-sol",
                              "modelVersion": "2026-11-17", "modelPublisher": "OpenAI",
                              "capabilities": {"chat_completion": "true"},
                              "sku": {"name": "GlobalStandard", "capacity": 1}}),
             ModelDeployment({"name": "Decision-1", "type": "ModelDeployment", "modelName": "Microsoft-Decision-1",
                              "modelVersion": "1", "modelPublisher": "Microsoft",
                              "capabilities": {"chat_completion": "false"}})]
    client = TeamMcpFoundryClient("https://example.invalid/api/projects/p", object())
    client._call = lambda op: op(SimpleNamespace(deployments=SimpleNamespace(list=lambda: iter(items))))
    assert client.list_deployments() == (
        {"name": NEW, "model_name": "gpt-6.2-sol", "model_version": "2026-11-17", "model_publisher": "OpenAI",
         "chat_completion": True, "sku": "GlobalStandard"},
        {"name": "Decision-1", "model_name": "Microsoft-Decision-1", "model_version": "1",
         "model_publisher": "Microsoft", "chat_completion": False, "sku": None})


def test_absurd_prices_and_limits_are_refused():
    with pytest.raises(ValidationError):
        decision("d1", facts={**FACTS, "input_microusd_per_million": 10**19})
    with pytest.raises(ValidationError):
        decision("d1", facts={**FACTS, "max_output_tokens": 10**9})
