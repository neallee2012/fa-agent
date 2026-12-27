"""deploy/stage/health_model.py builds one connected stage tree from the profile and only deletes when told to."""

import copy
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "stage" / "health_model.py"
STAGE = json.loads((ROOT / "deploy" / "stage" / "stage.json").read_text(encoding="utf-8"))
CHILD_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-]{1,258}[a-zA-Z0-9]$")  # CloudHealth child resource names


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("offline_stage_health_model", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resource_ids(entity):
    for group in entity["signalGroups"].values():
        for key in ("azureResourceId", "logAnalyticsWorkspaceResourceId"):
            if key in group:
                yield group[key]


def test_the_table_is_one_valid_tree_under_the_profile_subscription(script):
    model_id, ents, rels = script.desired(STAGE)
    assert model_id.startswith(f"/subscriptions/{STAGE['subscription_id']}/resourceGroups/{STAGE['resource_group']}/")
    assert all(CHILD_NAME.match(name) for name in [*ents, *rels, script.AUTH])
    parent = {rel["childEntityName"]: rel["parentEntityName"] for rel in rels.values()}
    for name in ents:
        seen = {name}
        while name != script.MODEL:
            name = parent[name]
            assert name not in seen, f"cycle through {name}"
            seen.add(name)
    for name, entity in ents.items():
        signals = [s["name"] for g in entity["signalGroups"].values() for s in g.get("signals", [])]
        assert len(signals) == len(set(signals)), f"duplicate signal name in {name}"
    ids = [rid for entity in ents.values() for rid in resource_ids(entity)]
    assert ids and all(rid.startswith(f"/subscriptions/{STAGE['subscription_id']}/") for rid in ids)


def test_profile_names_reach_the_ids_and_the_queries(script):
    renamed = {**STAGE, "subscription_id": "00000000-0000-0000-0000-000000000001", "api_app": "ca-api-renamed"}
    model_id, ents, _ = script.desired(renamed)
    assert renamed["subscription_id"] in model_id
    assert STAGE["subscription_id"] not in json.dumps(ents)
    assert "ca-api-renamed" in ents["api"]["signalGroups"]["azureLogAnalytics"]["signals"][0]["queryText"]
    assert STAGE["api_app"] not in json.dumps(ents["api"], ensure_ascii=False)
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", SCRIPT.read_text(encoding="utf-8"))


def test_the_workbench_is_judged_by_its_share_of_failed_requests(script):
    # One restart under one open page made 5 errors in 5 minutes and paged Sev1 (2026-12-26).
    console = script.desired(STAGE)[1]["console"]["signalGroups"]
    assert [s["name"] for s in console["azureResource"]["signals"]] == ["replicas"]
    everything, writes, _ = console["azureLogAnalytics"]["signals"]
    for failed in (everything, writes):
        assert failed["queryText"].startswith("ContainerAppHTTPLogs\n")
        assert f"ContainerAppName == '{STAGE['console_app']}'" in failed["queryText"]
        assert "countif(StatusCode >= 500)" in failed["queryText"]
        assert "100.0 * failed / total" in failed["queryText"]
        assert failed["evaluationRules"]["unhealthyRule"]["threshold"] == 50
        assert failed["evaluationRules"]["degradedRule"]["threshold"] == 5
    assert "total < 10" in everything["queryText"] and "Method" not in everything["queryText"]
    assert "total < 5," in writes["queryText"] and "Method !in ('GET'" in writes["queryText"]


def test_a_workbench_that_keeps_crashing_counts_without_visitors(script):
    crashes = script.desired(STAGE)[1]["console"]["signalGroups"]["azureLogAnalytics"]["signals"][-1]
    assert crashes["name"] == "crashes-30m" and "ago(30m)" in crashes["queryText"]
    assert crashes["queryText"].startswith("ContainerAppSystemLogs\n")
    assert f"ContainerAppName == '{STAGE['console_app']}'" in crashes["queryText"]
    assert "Log !has \"exit code '0'\"" in crashes["queryText"]  # a release stops the old container with 0
    assert crashes["evaluationRules"]["unhealthyRule"]["threshold"] == 3  # 2026-12-26 had two, and both recovered


def test_one_failing_agent_is_not_hidden_by_the_busy_one(script):
    hosted, = script.desired(STAGE)[1]["hosted"]["signalGroups"]["azureLogAnalytics"]["signals"]
    assert "agent !startswith 'fa-teams-relay'" in hosted["queryText"]
    assert "by agent\n| summarize failed_pct = coalesce(max(iff(total < 5, 0.0," in hosted["queryText"]


def test_a_non_stage_profile_is_refused(script):
    with pytest.raises(SystemExit, match="stage profile"):
        script.desired({**STAGE, "environment": "dev"})


class FakeAzure:
    """The live model as Azure returns it: the table plus whatever an operator added, with server-side fields."""

    def __init__(self, ents=None, rels=None):
        self.calls = []
        self.exists = ents is not None
        self.children = {"entities": {}, "relationships": {}}
        for kind, table in (("entities", ents or {}), ("relationships", rels or {})):
            for name, props in table.items():
                self.children[kind][name] = self.served(props)

    @staticmethod
    def served(props):
        """What a GET returns after a PUT: the body plus the read-only fields Azure sets (read off live stage)."""
        props = {**copy.deepcopy(props), "provisioningState": "Succeeded"}
        if "signalGroups" in props:
            props["healthState"] = "Healthy"
            for group in props["signalGroups"].values():
                if "resourceHealth" in group:
                    group["resourceHealth"]["signalName"] = "ResourceHealth-assigned-by-azure"
                for signal in group.get("signals", []):
                    signal["status"] = {"healthState": "Healthy", "value": 0.0}
        return props

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        tail = path.rsplit("/healthmodels/", 1)[1].split("/")
        if len(tail) == 1:
            if method == "put":
                self.exists = True
            return {"properties": {}} if self.exists else None
        if not self.exists:
            return None
        if len(tail) == 2 and method == "get":
            return {"value": [{"name": n, "properties": p} for n, p in self.children[tail[1]].items()]}
        if method == "put" and tail[1] in self.children:
            self.children[tail[1]][tail[2]] = self.served(body["properties"])
        if method == "delete":
            del self.children[tail[1]][tail[2]]
        return {}


def with_operator_extra(script):
    model_id, ents, rels = script.desired(STAGE)
    fake = FakeAzure(ents, rels)
    fake.children["entities"]["portal-added"] = {"displayName": "added in the portal"}
    fake.children["relationships"]["entry-portal-added"] = {"parentEntityName": "entry",
                                                           "childEntityName": "portal-added"}
    return model_id, ents, rels, fake


def test_apply_keeps_entries_outside_the_table_unless_pruning(script, monkeypatch, capsys):
    model_id, ents, rels, fake = with_operator_extra(script)
    monkeypatch.setattr(script, "az", fake)
    script.apply(model_id, ents, rels)
    assert not [call for call in fake.calls if call[0] == "delete"]
    assert "kept (not in the table; --prune deletes it) portal-added" in capsys.readouterr().out
    assert not script.verify(model_id, ents, rels)


def test_prune_deletes_only_the_extras_and_relationships_first(script, monkeypatch):
    model_id, ents, rels, fake = with_operator_extra(script)
    monkeypatch.setattr(script, "az", fake)
    script.apply(model_id, ents, rels, prune=True)
    deletes = [path.rsplit("/", 2)[-2:] for method, path in fake.calls if method == "delete"]
    assert deletes == [["relationships", "entry-portal-added"], ["entities", "portal-added"]]
    assert script.verify(model_id, ents, rels)


def test_verify_reports_a_threshold_changed_in_the_portal(script, monkeypatch, capsys):
    model_id, ents, rels = script.desired(STAGE)
    fake = FakeAzure(ents, rels)
    signal = fake.children["entities"]["api"]["signalGroups"]["azureResource"]["signals"][1]
    signal["evaluationRules"]["unhealthyRule"]["threshold"] = 1000
    monkeypatch.setattr(script, "az", fake)
    assert not script.verify(model_id, ents, rels)
    assert "entity api differs from the table" in capsys.readouterr().out


def test_verify_reports_a_rule_added_in_the_portal(script, monkeypatch, capsys):
    model_id, ents, rels = script.desired(STAGE)
    fake = FakeAzure(ents, rels)
    replicas = fake.children["entities"]["console"]["signalGroups"]["azureResource"]["signals"][0]
    replicas["evaluationRules"]["degradedRule"] = {"operator": "LessThan", "threshold": 2}
    monkeypatch.setattr(script, "az", fake)
    assert not script.verify(model_id, ents, rels)
    assert "entity console differs from the table" in capsys.readouterr().out


def test_the_root_alert_survives_arm_case_and_reports_a_swapped_action_group(script, monkeypatch, capsys):
    model_id, ents, rels = script.desired(STAGE)
    groups = ents[script.MODEL]["alerts"]["unhealthy"]["actionGroupIds"]
    assert groups == [f"/subscriptions/{STAGE['subscription_id']}/resourceGroups/{STAGE['resource_group']}"
                      f"/providers/microsoft.insights/actionGroups/ag-fa-alert-ingress-stage"]
    fake = FakeAzure(ents, rels)
    live_alert = fake.children["entities"][script.MODEL]["alerts"]["unhealthy"]
    live_alert["actionGroupIds"] = [groups[0].replace("microsoft.insights", "Microsoft.Insights")]
    monkeypatch.setattr(script, "az", fake)
    assert script.verify(model_id, ents, rels)
    live_alert["actionGroupIds"] = [groups[0].replace("ag-fa-alert-ingress-stage", "ag-other")]
    assert not script.verify(model_id, ents, rels)
    assert f"entity {script.MODEL} differs from the table" in capsys.readouterr().out


def test_a_missing_model_is_created_by_apply_and_stops_verify(script, monkeypatch):
    model_id, ents, rels = script.desired(STAGE)
    fake = FakeAzure()
    monkeypatch.setattr(script, "az", fake)
    with pytest.raises(SystemExit, match="does not exist"):
        script.verify(model_id, ents, rels)
    script.apply(model_id, ents, rels)
    assert ("put", model_id) in fake.calls
    assert script.verify(model_id, ents, rels)
