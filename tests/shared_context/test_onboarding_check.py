"""deploy/azd/onboarding_check.py against a fake `az`, offline and synthetic: a right installation passes, each broken
step is 沒過 on its own line, and an unreadable step is never 通過 or 沒過."""

import copy
import importlib.util
import json
from pathlib import Path
import sys
from urllib.parse import quote, unquote

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


BASE = load("azd_profile_cases", ROOT / "tests" / "shared_context" / "test_azd_profile.py")
check = load("fa_onboarding_check", ROOT / "deploy" / "azd" / "onboarding_check.py")

SUB = f"/subscriptions/{BASE.SUBSCRIPTION}"
VALUES = BASE.values(FA_NETWORK_MODE="private", FA_COSMOS_ENDPOINT=BASE.COSMOS)
PROJECT, API, AUDIENCE = VALUES["FA_PROJECT_ENDPOINT"], VALUES["FA_API_URL"], VALUES["FA_API_AUDIENCE"]
AGENT, OTHER = VALUES["FA_AGENT_A_ID"], VALUES["FA_AGENT_B_ID"]
RELAY, AZNS, APP, APP_ID, APP_SP, ROLE, API_OID = (f"7182930{n}-8888-4999-8aaa-bbbbccccddd{n}" for n in range(7))
ALERT_AUDIENCE = f"api://{APP_ID}"
BINDING = "ab" * 16
SCOPE = f"{SUB}/resourcegroups/rg-dev"  # as the API stores it: lower case
IN, SIBLING = f"{SUB}/resourceGroups/rg-dev/providers", f"{SUB}/resourceGroups/rg-dev-stage/providers"
GROUP = f"{IN}/microsoft.insights/actionGroups/ag-fa"
GROUP_2, BINDING_2 = GROUP + "-2", "cd" * 16
INVOCATIONS = f"{PROJECT}/agents/fa-relay/endpoint/protocols/invocations"
AGENTS = f"{PROJECT}/agents?api-version=v1&limit=100"
APP_URL = f"{check.ARM}{SUB}/resourceGroups/rg-dev/providers/Microsoft.App/containerApps/ca-api-dev?{check.fa_azd.APP_API}"
ACCOUNT_URL = (f"{check.ARM}{SUB}/resourceGroups/rg-dev/providers/Microsoft.CognitiveServices/accounts/cog-tok3n"
               f"?{check.fa_azd.ACCOUNT_API}")
BINDING_URL = f"{API}/alerts/v1/agents/{AGENT}/bindings/{BINDING}"


def agent_url(name, version=""):
    return f"{PROJECT}/agents/{name}{version}?api-version=v1"


RELAY_URL = agent_url("fa-relay")


def versions_url(name):
    return f"{PROJECT}/agents/{name}/versions?api-version=v1&limit=100"


def provider(path, version):
    return f"{check.ARM}{SUB}/providers/{path}?api-version={version}"


def graph(path):
    return f"{check.GRAPH}/v1.0/{path}"


GROUPS = provider("Microsoft.Insights/actionGroups", "2023-01-01")
METRIC, LOG, ACTIVITY = (provider(kind.path, kind.version) for kind in check.RULE_KINDS)
APPS = graph(f"applications?$filter=identifierUris/any(u:u eq '{ALERT_AUDIENCE}')&$select=id,appId,appRoles,api")
ORGANIZATION = graph("organization?$select=id")
AZNS_URL = graph(f"servicePrincipals?$filter=appId eq '{check.AZNS_APP_ID}'&$select=id")
APP_SP_URL = graph(f"servicePrincipals?$filter=appId eq '{APP_ID}'&$select=id")
ASSIGNED = graph(f"servicePrincipals/{APP_SP}/appRoleAssignedTo")
OWNERS = graph(f"applications/{APP}/owners?$select=id")


def reach():
    """The row the API itself writes, through its own store code, and the URL it is read back at."""
    from shared_context.native_teams_reach import RelayReference, TeamsReach, reach_key
    from shared_context.native_teams_relay import CHAT_PARTITION
    from shared_context.errors import Problem
    from shared_context.storage import serialize
    import base64

    class Records:
        def get(self, partition, key):
            raise Problem(404, "NOT_FOUND", "record does not exist")

        def create(self, partition, key, payload):
            self.saved = partition, key, base64.b64encode(serialize(payload)).decode()

    records = Records()
    TeamsReach(records, CHAT_PARTITION.format(tenant=BASE.TENANT, team="team-dev"), AGENT,
               reach_key(RELAY, AGENT, BASE.OWNER)).remember(RelayReference.model_validate({
                   "serviceUrl": "https://teams.example/", "bot": {"id": "bot"},
                   "conversation": {"id": "c", "tenantId": BASE.TENANT, "conversationType": "personal"}}), 1)
    partition, key, payload = records.saved
    return (f"https://{VALUES['FA_TABLE_ACCOUNT']}.table.core.windows.net/workstate(PartitionKey='{partition}',RowKey='{key}')",
            {"PartitionKey": partition, "RowKey": key, "Payload": payload})


REACH_URL, REACH_ROW = reach()


def error(code, reason="Not Found"):
    return check.fa_azd.Result(1, "", f'ERROR: {reason}({{"error":{{"code":"{code}","message":"m"}}}})')


def rule(name, actions, under=IN, **detail):
    return {"value": [{"id": f"{under}/Microsoft.Insights/rules/{name}", "name": name, "properties": {
        "enabled": True, "scopes": [f"{IN}/Microsoft.Compute/virtualMachines/vm"], "actions": actions, **detail}}]}


def version(number, status="active", **environment):
    return {"version": number, "status": status, "definition": {"environment_variables": environment}}


SWITCHES = {"BEHAVIOR_API_URL": API, "FA_TEAMS_RELAY_NOTIFY_CALLER": API_OID, "FA_TEAMS_RELAY_SEND_REFERENCE": "1"}


class Azure:
    """`az` by URL. Anything a test does not declare is a refused read, never an empty answer."""

    def __init__(self):
        env = {"FA_TEAMS_RELAY_ENABLED": "1", "FA_TEAMS_RELAY_AGENTS": json.dumps({RELAY: AGENT}),
               "FA_TEAMS_NOTIFY_RELAYS": json.dumps({AGENT: {"relay_oid": RELAY, "invocations_url": INVOCATIONS}}),
               "AZURE_CLIENT_ID": BASE.API_CLIENT, "FA_ALERT_RESULT_NOTICE": "1",
               "FA_ALERT_INGRESS": "1", "FA_ALERT_AUDIENCE": ALERT_AUDIENCE, "FA_ALERT_AZNS_OID": AZNS}
        names = [name for _, name, _ in check.fa_profile.agent_names(VALUES)]
        self.answers = copy.deepcopy({
            APP_URL: {"identity": {"userAssignedIdentities": {
                "id-other": {"clientId": APP_ID, "principalId": APP_SP},
                "id-api": {"clientId": BASE.API_CLIENT, "principalId": API_OID}}}, "properties": {
                "latestRevisionName": "ca--2", "latestReadyRevisionName": "ca--2",
                "template": {"containers": [{"env": [{"name": k, "value": v} for k, v in env.items()]}]}}},
            ACCOUNT_URL: {"properties": {"publicNetworkAccess": "Disabled"}},
            AGENTS: {"has_more": True, "last_id": "fa-dev-a", "data": [
                {"name": "fa-dev-a", "versions": {"latest": {"instance_identity": {"principal_id": "other"}}}}]},
            AGENTS + "&after=fa-dev-a": {"has_more": False, "data": [
                {"name": "fa-relay", "versions": {"latest": {"instance_identity": {"principal_id": RELAY}}}}]},
            **{agent_url(name): {
                "state": "enabled", "agent_endpoint": {"version_selector": {"version_selection_rules": [
                    {"type": "FixedRatio", "agent_version": "10", "traffic_percentage": 100}]}},
                "versions": {"latest": version("10")}} for name in names},
            RELAY_URL: {"state": "enabled", "versions": {"latest": version("10", **SWITCHES)}, "agent_endpoint": {
                "version_selector": {"version_selection_rules": [
                    {"type": "FixedRatio", "agent_version": "@latest", "traffic_percentage": 100}]},
                "protocols": ["activity", "invocations"],
                "protocol_configuration": {"activity": {"enable_m365_public_endpoint": True}, "invocations": {}},
                "authorization_schemes": [{"type": "Entra"}, {"type": "BotServiceRbac"}]}},
            **{versions_url(name): {"data": [{"version": "10", "status": "active"}, {"version": "9", "status": "failed"}]}
               for name in (*names, "fa-relay")},
            REACH_URL: REACH_ROW,
            ORGANIZATION: {"value": [{"id": BASE.TENANT}]},
            APPS: {"value": [{"id": APP, "appId": APP_ID, "api": {"requestedAccessTokenVersion": None}, "appRoles": [
                {"id": ROLE, "value": "ActionGroupsSecureWebhook", "isEnabled": True}]}]},
            AZNS_URL: {"value": [{"id": AZNS}]}, APP_SP_URL: {"value": [{"id": APP_SP}]},
            ASSIGNED: {"value": [{"principalId": AZNS, "appRoleId": ROLE}]},
            OWNERS: {"value": [{"id": "someone"}, {"id": AZNS}]},
            GROUPS: {"value": [{"id": GROUP, "name": "ag-fa", "properties": {"enabled": True, "webhookReceivers": [{
                "serviceUri": f"{API}/alerts/v1/bindings/{BINDING}", "useAadAuth": True, "objectId": APP,
                "identifierUri": ALERT_AUDIENCE, "useCommonAlertSchema": True}]}}]},
            f"{API}/work-policy/v1/agents": {"agents": [
                {"agent_id": OTHER, "display_name": "B", "state": "ready"},
                {"agent_id": AGENT, "display_name": "A", "state": "ready"}]},
            BINDING_URL.replace(AGENT, OTHER): error("ALERT_BINDING_MISSING"),
            BINDING_URL: {"binding": {"enabled": True, "scopes": [SCOPE]}},
            METRIC: rule("cpu", [{"actionGroupId": GROUP.upper()}]),
            LOG: {"value": []}, ACTIVITY: {"value": []},
        })
        self.ci_check = check.fa_azd.Result(0, "", "")

    def env(self, name, value):
        for item in self.answers[APP_URL]["properties"]["template"]["containers"][0]["env"]:
            if item["name"] == name:
                item["value"] = value

    def drop_env(self, name):
        container = self.answers[APP_URL]["properties"]["template"]["containers"][0]
        container["env"] = [item for item in container["env"] if item["name"] != name]

    def second_binding(self, **binding):
        """Another action group and binding on the same assistant; no rule names it yet."""
        group = copy.deepcopy(self.answers[GROUPS]["value"][0])
        group.update(id=GROUP_2, name="ag-fa-2")
        group["properties"]["webhookReceivers"][0]["serviceUri"] = f"{API}/alerts/v1/bindings/{BINDING_2}"
        self.answers[GROUPS]["value"].append(group)
        self.answers[BINDING_URL.replace(BINDING, BINDING_2).replace(AGENT, OTHER)] = error("ALERT_BINDING_MISSING")
        self.answers[BINDING_URL.replace(BINDING, BINDING_2)] = {
            "binding": {"enabled": True, "scopes": [SCOPE], **binding}}

    def relay_switch(self, name, value):
        self.answers[RELAY_URL]["versions"]["latest"]["definition"]["environment_variables"][name] = value

    def pin(self, name, status):
        """Traffic goes to version 4, whose own status is ``status``; the newest version stays active."""
        endpoint = self.answers[agent_url(name)]["agent_endpoint"]
        endpoint["version_selector"]["version_selection_rules"][0]["agent_version"] = "4"
        self.answers[agent_url(name, "/versions/4")] = version("4", status, **SWITCHES)

    def move_binding(self):
        answers = self.answers
        other = BINDING_URL.replace(AGENT, OTHER)
        answers[other], answers[BINDING_URL] = answers[BINDING_URL], answers[other]

    def receiver(self, **change):
        self.answers[GROUPS]["value"][0]["properties"]["webhookReceivers"][0].update(change)

    def __call__(self, args, **_):
        if "rest" not in args:
            assert args[-1] == "check"
            self.checked = Path(args[args.index("--config") + 1])
            return self.ci_check
        assert args[args.index("--method") + 1] == "get"
        answer = self.answers.get(unquote(args[args.index("--url") + 1]), error("AuthorizationFailed", "Forbidden"))
        return answer if isinstance(answer, check.fa_azd.Result) else check.fa_azd.Result(0, json.dumps(answer), "")


@pytest.fixture
def azure():
    return Azure()


@pytest.fixture
def run(azure, capsys):
    def go(**profile):
        built = {**check.fa_profile.build(VALUES), **profile}
        capsys.readouterr()  # building the synthetic profile warns
        passed = check.report(check.Facts(built, Path("profile.json"), check.fa_azd.Context(
            values={}, run=azure, az_cmd=["az"], sleep=lambda _: None)))
        printed = capsys.readouterr()
        assert not printed.err
        lines = printed.out.splitlines()
        states = {line[line.index("]") + 2:line.index("：")]: line[1:line.index("]")] for line in lines[:-1]}
        assert list(states) == [item.title for item in check.CHECKS]
        assert passed == (set(states.values()) == {"通過"})
        return states, "\n".join(lines)
    return go


def test_a_right_installation_passes_and_prints_no_full_identifier(run):
    states, text = run()
    assert set(states.values()) == {"通過"}
    assert check.LONG_ID.search(text) is None and API not in text


def endpoint(azure):
    return azure.answers[RELAY_URL]["agent_endpoint"]


def edit(azure, url, **change):
    azure.answers[url].update(change)


BROKEN = {
    "部署設定彼此相容": [lambda a: setattr(a, "ci_check", check.fa_azd.Result(1, "", "x\nbad flag"))],
    "助理的 Hosted 版本": [
        lambda a: edit(a, versions_url("fa-dev-a"), data=[{"version": "10", "status": "active"},
                                                          {"version": "11", "status": "failed"}]),
        lambda a: a.pin("fa-dev-c", "failed"),
        lambda a: edit(a, agent_url("fa-dev-a"), state="disabled"),
        lambda a: a.answers.update({versions_url("fa-dev-b"): error("not_found"),
                                    agent_url("fa-dev-b"): error("not_found")})],
    "API 新設定已生效": [lambda a: a.answers[APP_URL]["properties"].update(latestReadyRevisionName="ca--1")],
    "API 的 relay 對照": [
        lambda a: a.env("FA_TEAMS_RELAY_ENABLED", "1\r"),
        lambda a: a.env("FA_TEAMS_RELAY_AGENTS", json.dumps({RELAY: AGENT, AZNS: AGENT})),
        lambda a: a.env("FA_TEAMS_RELAY_AGENTS", json.dumps({RELAY: OTHER})),
        lambda a: a.env("FA_TEAMS_NOTIFY_RELAYS", json.dumps({AGENT: {
            "relay_oid": RELAY, "invocations_url": INVOCATIONS.replace("fa-relay", "fa-old")}}))],
    "relay 的 Hosted 版本": [
        lambda a: a.answers[RELAY_URL]["versions"]["latest"].update(status="failed"),
        lambda a: a.pin("fa-relay", "failed"),
        lambda a: edit(a, RELAY_URL, state="disabled"),
        lambda a: a.relay_switch("BEHAVIOR_API_URL", "https://other.example"),
        lambda a: a.relay_switch("FA_TEAMS_RELAY_NOTIFY_CALLER", " "),
        lambda a: a.relay_switch("FA_TEAMS_RELAY_NOTIFY_CALLER", APP_SP),
        lambda a: a.relay_switch("FA_TEAMS_RELAY_SEND_REFERENCE", "0"),
        # The owner's speaking leaves no record, so the remedy is the switch and not "speak".
        lambda a: (a.relay_switch("FA_TEAMS_RELAY_SEND_REFERENCE", ""),
                   a.answers.update({REACH_URL: error("ResourceNotFound")}))],
    "relay 宣告兩種協定": [
        lambda a: endpoint(a).update(protocols=["activity"]),
        lambda a: endpoint(a)["protocol_configuration"].pop("invocations")],
    "relay 的授權方式": [
        lambda a: endpoint(a).update(authorization_schemes=[{"type": "BotServiceRbac"}]),
        lambda a: endpoint(a).update(authorization_schemes=[{"type": "Entra"}])],
    "private 模式的 Teams 入口": [lambda a: endpoint(a)["protocol_configuration"].update(activity={})],
    "主人在 Teams 說過話": [lambda a: a.answers.update({REACH_URL: error("ResourceNotFound")})],
    "API 的告警入口設定": [lambda a: a.env("FA_ALERT_INGRESS", "0"), lambda a: a.env("FA_ALERT_AZNS_OID", APP),
                  lambda a: a.env("FA_ALERT_RESULT_NOTICE", "0"), lambda a: a.drop_env("FA_ALERT_RESULT_NOTICE"),
                  lambda a: a.answers[APPS]["value"][0].update(api={"requestedAccessTokenVersion": 2})],
    "告警 app 的 app role": [
        lambda a: edit(a, ASSIGNED, value=[{"principalId": "someone", "appRoleId": ROLE}]),
        lambda a: a.answers[APPS]["value"][0].update(appRoles=[])],
    "告警 app 的 owner": [lambda a: edit(a, OWNERS, value=[{"id": "someone"}]),
                      lambda a: edit(a, OWNERS, value=[{"id": AZNS}])],
    "action group 指到綁定": [
        lambda a: a.receiver(objectId=APP_SP), lambda a: a.receiver(useAadAuth=False),
        lambda a: a.receiver(tenantId=RELAY),
        lambda a: a.receiver(identifierUri="api://other"), lambda a: a.receiver(useCommonAlertSchema=False)],
    "告警綁定": [
        lambda a: a.answers.update({BINDING_URL: error("ALERT_BINDING_MISSING")}),
        lambda a: a.answers[BINDING_URL]["binding"].update(enabled=False),
        lambda a: a.answers[BINDING_URL]["binding"].pop("scopes"),
        lambda a: a.second_binding(enabled=False),
        Azure.move_binding],
    "告警規則會送 Resolved": [
        lambda a: a.answers[METRIC]["value"][0]["properties"].update(autoMitigate=False),
        lambda a: a.answers[METRIC]["value"][0]["properties"].update(enabled=False),
        lambda a: edit(a, ACTIVITY, **rule("stopped", {"actionGroups": [{"actionGroupId": GROUP}]})),
        lambda a: edit(a, LOG, **rule("errors", {"actionGroups": [GROUP]}, autoMitigate=False)),
        lambda a: edit(a, METRIC, **rule("cpu", [{"actionGroupId": GROUP}], under=SIBLING)),
        lambda a: edit(a, LOG, **rule("errors", {"actionGroups": [GROUP]}, under=SIBLING)),
        lambda a: a.answers[METRIC]["value"][0]["properties"].update(scopes=[f"{SIBLING}/Microsoft.Compute/vm"]),
        Azure.second_binding],
}


def test_every_check_has_a_broken_case():
    assert list(BROKEN) == [item.title for item in check.CHECKS]


@pytest.mark.parametrize("title,change", [(title, change) for title, changes in BROKEN.items() for change in changes])
def test_a_broken_step_is_named_and_everything_else_is_not_called_wrong(azure, run, title, change):
    change(azure)
    states, _ = run()
    assert [name for name, state in states.items() if state == "沒過"] == [title]


@pytest.mark.parametrize("url,titles", [
    (REACH_URL, ["主人在 Teams 說過話"]),
    (OWNERS, ["告警 app 的 owner"]),
    (GROUPS, ["action group 指到綁定", "告警綁定", "告警規則會送 Resolved"]),
    (BINDING_URL, ["告警綁定", "告警規則會送 Resolved"]),
    (ACTIVITY, ["告警規則會送 Resolved"]),
    (versions_url("fa-dev-a"), ["助理的 Hosted 版本"]),
    (agent_url("fa-dev-a"), ["助理的 Hosted 版本"]),
])
@pytest.mark.parametrize("answer", [error("AuthorizationFailure", "Forbidden"), error("Other"), {}, []])
def test_what_cannot_be_read_is_neither_passed_nor_wrong_and_names_who_can(azure, run, url, titles, answer):
    azure.answers[url] = answer
    states, text = run()
    assert {name: state for name, state in states.items() if state != "通過"} == dict.fromkeys(titles, "讀不到")
    assert text.count("下一步：") == len(titles)


def test_a_log_rule_that_queries_outside_the_scopes_is_unknown_because_its_targets_may_differ(azure, run):
    azure.answers[LOG] = rule("errors", {"actionGroups": [GROUP]},
                              scopes=[f"{SIBLING}/Microsoft.Insights/components/ai"])
    states, text = run()
    assert {name for name, state in states.items() if state != "通過"} == {"告警規則會送 Resolved"}
    assert states["告警規則會送 Resolved"] == "讀不到" and "alertTargetIDs" in text


def test_a_log_rule_split_by_resource_is_unknown_even_when_it_queries_inside_the_scopes(azure, run):
    azure.answers[LOG] = rule("errors", {"actionGroups": [GROUP]},
                              criteria={"allOf": [{"resourceIdColumn": "_ResourceId"}]})
    assert run()[0]["告警規則會送 Resolved"] == "讀不到"


def test_graph_of_another_tenant_is_not_read_as_a_missing_app(azure, run):
    azure.answers[ORGANIZATION] = {"value": [{"id": RELAY}]}
    states, text = run()
    assert states["API 的告警入口設定"] == "讀不到" and "az account set" in text
    assert "沒過" not in states.values()


def test_an_identifier_cut_by_the_error_limit_is_not_printed(azure, run):
    azure.answers[OWNERS] = check.fa_azd.Result(1, "", "ERROR: " + "x " * 135 + RELAY)
    assert RELAY[:12] not in run()[1]


def test_a_disabled_rule_is_told_to_be_enabled(azure, run):
    azure.answers[METRIC]["value"][0]["properties"]["enabled"] = False
    assert "ag-fa 的 1 條規則都停用，至少要啟用一條" in run()[1]


def test_a_pinned_version_that_works_passes(azure, run):
    azure.pin("fa-relay", "active")
    assert set(run()[0].values()) == {"通過"}


def test_traffic_split_over_versions_is_not_judged(azure, run):
    endpoint(azure)["version_selector"]["version_selection_rules"][0]["traffic_percentage"] = 50
    assert run()[0]["relay 的 Hosted 版本"] == "讀不到"


def test_a_crash_of_ci_deploy_itself_says_nothing_about_the_profile(azure, run):
    azure.ci_check = check.fa_azd.Result(1, "", "Traceback (most recent call last):\n  File x\nKeyError: 'agents'")
    assert run()[0]["部署設定彼此相容"] == "讀不到"


@pytest.mark.parametrize("stderr", [
    "ERROR: Service Unavailable(<!DOCTYPE html>)",
    "ERROR: HTTPSConnectionPool(host='{host}', port=443): Max retries exceeded with url: {path} (Caused by x)",
])
@pytest.mark.parametrize("unread", [(BINDING_URL, REACH_URL), (f"{API}/work-policy/v1/agents", REACH_URL)])
def test_a_failed_read_prints_no_identifier_host_or_key(azure, run, stderr, unread):
    for url in unread:
        host, _, path = url.removeprefix("https://").partition("/")
        azure.answers[url] = check.fa_azd.Result(1, "", stderr.format(host=host.upper(), path="/" + quote(path)))
    states, text = run()
    assert states["告警綁定"] == states["主人在 Teams 說過話"] == "讀不到"
    key = REACH_URL.split("RowKey='")[1].split("'")[0]
    for secret in (API.removeprefix("https://"), BASE.TENANT, AGENT, BINDING, key, key.removeprefix("tz-")):
        assert secret not in text.lower()


def test_a_mistake_upstream_is_told_once(azure, run):
    azure.env("FA_TEAMS_NOTIFY_RELAYS", json.dumps({AGENT: {"relay_oid": AZNS, "invocations_url": INVOCATIONS}}))
    states, _ = run()
    assert [name for name, state in states.items() if state == "沒過"] == ["API 的 relay 對照"]
    assert states["主人在 Teams 說過話"] == states["relay 宣告兩種協定"] == "讀不到"


def test_public_foundry_needs_no_m365_endpoint_but_a_closed_account_does(azure, run):
    endpoint(azure)["protocol_configuration"]["activity"] = {}
    public = check.fa_profile.build(BASE.values())
    assert run(**public)[0]["private 模式的 Teams 入口"] == "沒過"
    azure.answers[ACCOUNT_URL]["properties"]["publicNetworkAccess"] = "Enabled"
    assert run(**public)[0]["private 模式的 Teams 入口"] == "通過"


def test_the_copied_constants_match_the_api():
    from shared_context import native_alerts

    assert (check.WEBHOOK_PREFIX, check.WEBHOOK_ROLE, check.AZNS_APP_ID) == (
        native_alerts.WEBHOOK_PREFIX, native_alerts.WEBHOOK_ROLE, native_alerts.AZNS_APP_ID)


def test_scopes_are_compared_as_the_api_compares_them():
    from types import SimpleNamespace
    from shared_context.native_alerts import AlertBinding

    for item in (SCOPE, f"{IN}/x", f"{SIBLING}/x", SUB, "/tenants/other"):
        theirs = AlertBinding.covers(SimpleNamespace(scopes=[SCOPE]),
                                     SimpleNamespace(alertTargetIDs=(item,), alertRuleId=None))
        assert check.covers([SCOPE], [item]) == theirs
    assert not check.covers([SCOPE], [])


def test_main_names_no_whole_tenant_when_az_is_signed_in_elsewhere(tmp_path):
    path = tmp_path / "profile.json"
    check.fa_profile.write(path, check.fa_profile.build(VALUES))
    account = json.dumps({"id": BASE.SUBSCRIPTION, "tenantId": RELAY})
    with pytest.raises(SystemExit) as stopped:
        check.main(["--config", str(path)], run=lambda *_, **__: check.fa_azd.Result(0, account, ""))
    assert "tenant" in str(stopped.value) and BASE.TENANT not in str(stopped.value) and RELAY not in str(stopped.value)


def test_main_reads_a_profile_or_the_azd_environment_and_exits_by_the_result(azure, tmp_path):
    def az(args, **options):
        if args[:3] == ["azd", "env", "get-values"]:
            return check.fa_azd.Result(0, json.dumps(VALUES), "")
        if "account" in args:
            return check.fa_azd.Result(0, json.dumps({"id": BASE.SUBSCRIPTION, "tenantId": BASE.TENANT}), "")
        return azure(args, **options)

    path = tmp_path / "profile.json"
    check.fa_profile.write(path, check.fa_profile.build(VALUES))
    assert check.main([], run=az) == check.main(["--config", str(path)], run=az) == 0
    assert azure.checked == path  # ci_deploy reads release.json next to the profile
    azure.answers[REACH_URL] = error("AuthorizationFailure", "Forbidden")
    assert check.main([], run=az) == 1
