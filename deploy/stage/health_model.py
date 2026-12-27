"""Stage Azure Monitor health model `fa-stage-health`: one table, apply, readback check.

Operator tool. Creating the model and its children needs Contributor on the stage resource group; the script makes
no role assignments. Signals stay Unknown until the model's system identity can read what they watch: Reader on the
stage RG, rg-fa-aksmcp-stage and the Foundry account, Monitoring Reader on log-fa-stage (see docs/progress.md
2026-12-16 for the assignments Neal approved).

Container Registry, the Container Apps environment and Bot Service report no Resource Health signal (they stayed
Unknown on 2026-12-16), so they are not in the model. The API's http-5xx signal reads Unknown until a 5xx exists in
the window: Azure Monitor returns no series for a dimension value it has never seen.

usage: python deploy/stage/health_model.py --config deploy/stage/stage.json plan|apply|verify|status [--prune]
  plan    print the table, no Azure call
  verify  compare the live model with the table both ways; "differs" lines are live edits `apply` would
          overwrite, "extra" lines are what `apply --prune` would delete
  apply   create the model if missing and PUT every entity and relationship in the table; deletes nothing
          unless --prune is given (deleting a live entity needs its own approval)
  status  print each entity's health state and each signal's state and value
(az responses are read from a UTF-8 file: az prints through the console code page and drops CJK display names)
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared-context"))
from deployment_config import load_config

API = "2026-11-01"
MODEL = "fa-stage-health"
MODEL_LOCATION = "australiaeast"  # Learn health models FAQ: keep the model out of the monitored region (westus3)
AUTH = "model-identity"
APP = "Microsoft.App/containerApps"
REFRESH = "PT5M"
# Fields Azure sets on read; everything else on a live object comes from a PUT and must match the table.
READ_ONLY = {"healthState", "provisioningState", "status", "signalName"}  # signalName: resourceHealth id Azure assigns
# shortcut: these stage names are not profile fields; change them here when stage is rebuilt under new names.
AKSMCP_RG = "rg-fa-aksmcp-stage"
AKSMCP_APPS = ("ca-fa-aksmcp-read-stage", "ca-fa-aksmcp-write-stage")
CONSOLE_STORAGE = "stfaconsolestagedemo"
PUBSUB = "wps-fa-stage-demo"
WORKSPACE = "log-fa-stage"
DEMO_VM = "vm-fa-demo-stage"
DEMO_APP = "fa-demo-orders"
ALERT_GROUP = "ag-fa-alert-ingress-stage"


def metric(name, ns, metric_name, agg, op, unhealthy, degraded=None, dims=None, unit=None):
    rules = {"unhealthyRule": {"operator": op, "threshold": unhealthy}}
    if degraded is not None:
        rules["degradedRule"] = {"operator": op, "threshold": degraded}
    signal = {"name": name, "signalKind": "AzureResourceMetric", "metricNamespace": ns, "metricName": metric_name,
              "aggregationType": agg, "timeGrain": REFRESH, "refreshInterval": REFRESH, "evaluationRules": rules}
    if dims:
        signal["dimensionFilter"] = dims
    if unit:
        signal["dataUnit"] = unit
    return signal


def query(name, kql, op, unhealthy, degraded, unit):
    return {"name": name, "signalKind": "LogAnalyticsQuery", "queryText": kql, "refreshInterval": REFRESH,
            "dataUnit": unit, "evaluationRules": {"unhealthyRule": {"operator": op, "threshold": unhealthy},
                                                  "degradedRule": {"operator": op, "threshold": degraded}}}


def azure_resource(resource_id, *signals):
    group = {"azureResourceId": resource_id, "resourceHealth": {"enabled": "Enabled"}}
    if signals:
        group["signals"] = list(signals)
    return {"azureResource": group}


def container_app(resource_id, with_5xx=False):
    signals = [metric("replicas", APP, "Replicas", "Maximum", "LessThan", 1)]
    if with_5xx:
        signals.append(metric("http-5xx", APP, "Requests", "Total", "GreaterThanOrEqual", 5, 1,
                              dims="statusCodeCategory eq '5xx'", unit="Count"))
    return azure_resource(resource_id, *signals)


def failed_pct(requests, window):
    # Fewer than 5 calls in the window reads 0: one failure out of two calls is not an outage.
    return f"""AppRequests
| where TimeGenerated > ago({window}) and {requests}
| summarize total = count(), failed = countif(Success == false)
| project failed_pct = iff(total < 5, 0.0, 100.0 * failed / total)"""


def worst_agent_failed_pct(window):
    # The worst agent, not all calls together: a busy one hides one that fails every call. Some calls to the Teams
    # relay read 500 although the reply arrived (2026-12-26), so it is not counted.
    return f"""AppRequests
| where TimeGenerated > ago({window}) and AppRoleName == 'agentsv2' and Name == 'invoke_agent'
| extend agent = tostring(Properties['gen_ai.agent.name'])
| where agent !startswith 'fa-teams-relay'
| summarize total = count(), failed = countif(Success == false) by agent
| summarize failed_pct = coalesce(max(iff(total < 5, 0.0, 100.0 * failed / total)), 0.0)"""


def crashes(app):
    # Seen without any visitor: a workbench that keeps dying is counted when nobody has it open. A release ends with 0.
    # 30 minutes: with minutes between two restarts, a shorter window can drop below 3 and read as recovered.
    return f"""ContainerAppSystemLogs
| where TimeGenerated > ago(30m) and ContainerAppName == '{app}' and Reason == 'ContainerTerminated'
| where Log !has "exit code '0'"
| summarize crashes = count()"""


def console_failed_pct(app, floor, only=""):
    return f"""ContainerAppHTTPLogs
| where TimeGenerated > ago(15m) and ContainerAppName == '{app}'{only}
| summarize total = count(), failed = countif(StatusCode >= 500)
| project failed_pct = iff(total < {floor}, 0.0, 100.0 * failed / total)"""


def api_tracebacks(api_app):
    # The API runs uvicorn with access_log off, so its logs carry no HTTP status; 5xx comes from the Requests metric.
    return f"""ContainerAppConsoleLogs
| where TimeGenerated > ago(15m) and ContainerAppName == '{api_app}'
| where Log has 'Traceback'
| summarize tracebacks = count()"""


def entities(profile):
    """name -> (displayName, parent, impact, signalGroups or None for a grouping entity).

    Limited impact caps a branch at Degraded: a connector outage or the demo CPU fault turns the root yellow,
    never red."""
    sub = f"/subscriptions/{profile['subscription_id']}/resourceGroups"
    stage = f"{sub}/{profile['resource_group']}/providers"
    shared = f"{sub}/{profile['foundry_resource_group']}/providers"
    aksmcp = f"{sub}/{AKSMCP_RG}/providers"
    law = f"{stage}/Microsoft.OperationalInsights/workspaces/{WORKSPACE}"
    storage = f"{stage}/Microsoft.Storage/storageAccounts"
    vm = "Microsoft.Compute/virtualMachines"
    api, console, feed = profile["api_app"], profile["console_app"], profile["feed_app"]
    table, backup = profile["runtime"]["table_account"], profile["runtime"]["blob_account"]

    def logs(*signals):
        return {"azureLogAnalytics": {"logAnalyticsWorkspaceResourceId": law, "signals": list(signals)}}

    return {
        "entry": ("使用者入口", MODEL, "Standard", None),
        # A share, not a count: one 26 s restart failed five requests of one open page and paged Sev1 (2026-12-26).
        # Below 10 requests reads 0: one page opened during a restart is about five. Writes are judged apart, because
        # frequent good reads would hide them.
        "console": (f"工作台 {console}", "entry", "Standard",
                    {**container_app(f"{stage}/{APP}/{console}"),
                     **logs(query("http-failed-pct-15m", console_failed_pct(console, 10),
                                  "GreaterThanOrEqual", 50, 5, "Percent"),
                            query("http-write-failed-pct-15m",
                                  console_failed_pct(console, 5, " and Method !in ('GET', 'HEAD', 'OPTIONS')"),
                                  "GreaterThanOrEqual", 50, 5, "Percent"),
                            query("crashes-30m", crashes(console), "GreaterThanOrEqual", 3, 1, "Count"))}),
        "api": (f"API {api}", MODEL, "Standard",
                {**container_app(f"{stage}/{APP}/{api}", True),
                 **logs(query("tracebacks-15m", api_tracebacks(api), "GreaterThanOrEqual", 5, 1, "Count"))}),
        "hosted": ("Hosted 助理執行", MODEL, "Standard",
                   {**azure_resource(f"{shared}/Microsoft.CognitiveServices/accounts/{profile['foundry_account']}"),
                    **logs(query("invoke-failed-pct-1h",
                                 worst_agent_failed_pct("1h"),
                                 "GreaterThanOrEqual", 30, 10, "Percent"))}),
        "data": ("共享資料", MODEL, "Standard", None),
        "context-storage": (f"Table 與 Blob {table}", "data", "Standard",
                            azure_resource(f"{storage}/{table}",
                                           metric("availability", "Microsoft.Storage/storageAccounts", "Availability",
                                                  "Average", "LessThan", 99, 100, unit="Percent"))),
        "pubsub": (f"串流 {PUBSUB}", "data", "Standard",
                   azure_resource(f"{stage}/Microsoft.SignalRService/WebPubSub/{PUBSUB}")),
        "connectors": ("連接器", MODEL, "Limited", None),
        "feed-mcp": (f"Feed MCP {feed}", "connectors", "Standard", container_app(f"{stage}/{APP}/{feed}")),
        "aksmcp-read": (f"AKS MCP 讀取 {AKSMCP_APPS[0]}", "connectors", "Standard",
                        container_app(f"{aksmcp}/{APP}/{AKSMCP_APPS[0]}")),
        "aksmcp-write": (f"AKS MCP 寫入 {AKSMCP_APPS[1]}", "connectors", "Standard",
                         container_app(f"{aksmcp}/{APP}/{AKSMCP_APPS[1]}")),
        "platform": ("平台基礎", MODEL, "Limited", None),
        "console-storage": ("工作台 Storage", "platform", "Standard", azure_resource(f"{storage}/{CONSOLE_STORAGE}")),
        "backup-storage": ("記憶備份 Storage", "platform", "Standard", azure_resource(f"{storage}/{backup}")),
        "log": (f"Log Analytics {WORKSPACE}", "platform", "Standard", azure_resource(law)),
        "demo": ("SRE demo 目標", MODEL, "Limited", None),
        "demo-vm": (f"Demo VM {DEMO_VM}", "demo", "Standard",
                    azure_resource(f"{stage}/{vm}/{DEMO_VM}",
                                   metric("vm-availability", vm, "VmAvailabilityMetric", "Average", "LessThan", 1),
                                   metric("cpu", vm, "Percentage CPU", "Average", "GreaterThan", 90, 60,
                                          unit="Percent"))),
        "demo-app": (f"Demo 訂單服務 {DEMO_APP}", "demo", "Standard",
                     logs(query("orders-failed-pct-15m", failed_pct(f"AppRoleName == '{DEMO_APP}'", "15m"), "GreaterThanOrEqual",
                                20, 5, "Percent"))),
    }


def desired(profile):
    """(model resource id, entities, relationships) the stage model should hold."""
    if profile["environment"] != "stage":
        raise SystemExit("health_model.py describes the stage resources; pass the stage profile")
    model_id = (f"/subscriptions/{profile['subscription_id']}/resourceGroups/{profile['resource_group']}"
                f"/providers/Microsoft.CloudHealth/healthmodels/{MODEL}")
    worst_of = {"dependencies": {"aggregationType": "WorstOf", "ignoreUnknown": True}}
    alert_group = f"/subscriptions/{profile['subscription_id']}/resourceGroups/{profile['resource_group']}" \
                  f"/providers/microsoft.insights/actionGroups/{ALERT_GROUP}"
    # Only the root turning Unhealthy alerts. Limited branches (demo, connectors, platform) cannot reach it, so the
    # demo keeps its own rules and an outage there never pages from here. Each Fired opens a paid SRE turn when the
    # binding is free: the ingress has no cooldown, so a signal flapping at its threshold opens one turn per flip.
    # The owner reads ``description`` in Teams.
    alerts = {"unhealthy": {"severity": "Sev1", "actionGroupIds": [alert_group],
                            "description": "FA 平台（stage）至少有一個重要部分不正常，可能是工作台、助理，或它們背後的服務。實際影響還要查過才知道。"}}
    ents = {MODEL: {"displayName": "FA Agent stage", "impact": "Standard", "signalGroups": worst_of,
                    "alerts": alerts}}
    rels = {}
    for name, (display, parent, impact, groups) in entities(profile).items():
        signal_groups = {key: {"authenticationSetting": AUTH, **group} for key, group in (groups or {}).items()}
        ents[name] = {"displayName": display, "impact": impact, "signalGroups": signal_groups or worst_of}
        rels[f"{parent}-{name}"] = {"parentEntityName": parent, "childEntityName": name}
    return model_id, ents, rels


def az(method, path, body=None):
    url = f"https://management.azure.com{path}?api-version={API}"
    out = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
    out.close()
    cmd = ["az", "rest", "--method", method, "--url", url, "--output-file", out.name]
    request = None
    if body is not None:
        request = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(body, request, ensure_ascii=False)
        request.close()
        cmd += ["--body", f"@{request.name}", "--headers", "Content-Type=application/json"]
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                                shell=os.name == "nt")
        if result.returncode != 0:
            if method == "get" and "NotFound" in result.stderr:
                return None
            raise SystemExit(f"{method.upper()} {path} failed: {result.stderr.strip()[:600]}")
        text = Path(out.name).read_text(encoding="utf-8")
    finally:
        os.unlink(out.name)
        if request:
            os.unlink(request.name)
    return json.loads(text) if text.strip() else {}


def live(model_id, child):
    """The model's live children by name, or a clear stop when the model does not exist."""
    # shortcut: reads only the first page; follow nextLink once the model holds more than one page of children.
    listing = az("get", f"{model_id}/{child}")
    if listing is None:
        raise SystemExit(f"health model {model_id} does not exist; run apply first")
    return {item["name"]: item["properties"] for item in listing["value"]}


def differs(want, got):
    """True when the live object differs from the table in any field but the read-only ones Azure sets."""
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return True
        keys = {key for key, value in got.items() if value is not None and key not in READ_ONLY} | set(want)
        return any(differs(want.get(key), got.get(key)) for key in keys)
    if isinstance(want, list):
        if not isinstance(got, list):
            return True
        if not all(isinstance(item, dict) for item in want):  # resource id lists; ARM may change their case
            return [str(item).lower() for item in want] != [str(item).lower() for item in got]
        by_name = {item.get("name"): item for item in got if isinstance(item, dict)}
        return len(want) != len(got) or any(differs(item, by_name.get(item.get("name"))) for item in want)
    return want != got


def drift(model_id, ents, rels):
    """(problems, extra entities, extra relationships) of the live model against the table."""
    have_ents, have_rels = live(model_id, "entities"), live(model_id, "relationships")
    extra_ents = sorted(set(have_ents) - set(ents))
    extra_rels = sorted(set(have_rels) - set(rels))
    problems = [f"missing entity {n}" for n in ents if n not in have_ents]
    problems += [f"missing relationship {n}" for n in rels if n not in have_rels]
    problems += [f"entity {n} differs from the table" for n, want in ents.items()
                 if n in have_ents and differs(want, have_ents[n])]
    problems += [f"relationship {n} differs from the table" for n, want in rels.items()
                 if n in have_rels and differs(want, have_rels[n])]
    problems += [f"extra entity {n}" for n in extra_ents] + [f"extra relationship {n}" for n in extra_rels]
    return problems, extra_ents, extra_rels


def apply(model_id, ents, rels, prune=False):
    """PUT the model, its auth setting and every table entry (an unchanged PUT is a no-op on Azure's side)."""
    if az("get", model_id) is None:
        az("put", model_id, {"location": MODEL_LOCATION, "identity": {"type": "SystemAssigned"}, "properties": {}})
    az("put", f"{model_id}/authenticationsettings/{AUTH}",
       {"properties": {"authenticationKind": "ManagedIdentity", "managedIdentityName": "SystemAssigned",
                       "displayName": "model identity"}})
    for name, props in ents.items():
        az("put", f"{model_id}/entities/{name}", {"properties": props})
        print("entity", name, flush=True)
    for name, props in rels.items():
        az("put", f"{model_id}/relationships/{name}", {"properties": props})
        print("relationship", name, flush=True)
    _, extra_ents, extra_rels = drift(model_id, ents, rels)
    if not prune:
        for name in extra_rels + extra_ents:
            print("kept (not in the table; --prune deletes it)", name, flush=True)
        return
    for name in extra_rels:  # relationships first: an entity with a relationship still pointing at it is not removed
        az("delete", f"{model_id}/relationships/{name}")
        print("removed relationship", name, flush=True)
    for name in extra_ents:
        az("delete", f"{model_id}/entities/{name}")
        print("removed entity", name, flush=True)


def verify(model_id, ents, rels):
    problems, _, _ = drift(model_id, ents, rels)
    print("\n".join(problems) or f"OK: {len(ents)} entities and {len(rels)} relationships match the table")
    return not problems


def status(model_id):
    for name, props in sorted(live(model_id, "entities").items()):
        signals = [s for g in props.get("signalGroups", {}).values() if isinstance(g, dict)
                   for s in (g.get("signals") or [])]
        values = ", ".join(f"{s['name']}={s.get('status', {}).get('healthState')}({s.get('status', {}).get('value')})"
                           for s in signals)
        print(f"{props.get('healthState', '?'):9} {name:16} {props.get('displayName')}  {values}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", help="deployment profile (deploy/stage/stage.json)")
    parser.add_argument("--prune", action="store_true", help="apply also deletes live entries missing from the table")
    parser.add_argument("step", choices=["plan", "apply", "verify", "status"])
    args = parser.parse_args(argv)
    model_id, ents, rels = desired(load_config(args.config))
    if args.step == "plan":
        print(json.dumps({"model": model_id, "entities": ents, "relationships": rels}, ensure_ascii=False, indent=1))
    elif args.step == "apply":
        apply(model_id, ents, rels, prune=args.prune)
        return 0 if verify(model_id, ents, rels) else 1
    elif args.step == "verify":
        return 0 if verify(model_id, ents, rels) else 1
    else:
        status(model_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
