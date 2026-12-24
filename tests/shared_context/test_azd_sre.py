"""FA_ENABLE_SRE (deploy/azd/sre.py) with fakes only: no az, Graph or ARM call, nothing here ran on Azure.

The admin's PowerShell script runs for real when pwsh is present, against the same fake Graph over a local port, so
the hook must accept exactly what the script leaves behind.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace
from urllib.parse import unquote
import uuid

import pytest

from test_azd_profile import API_CLIENT, CONSOLE_CLIENT, OWNER, SUBSCRIPTION, TENANT, load, values

ROOT = Path(__file__).resolve().parents[2]
ARM = API_CLIENT  # any synthetic GUID
AZNS_APP = "461e8683-5575-4561-ac7f-899cc907d62a"
AZNS_OID = "3d4e5f60-4444-4555-8666-777788889999"
AUDIENCE = f"api://{CONSOLE_CLIENT}"
READY = {"FA_ENABLE_SRE": "1", "FA_CONNECTOR_ARM_CLIENT_ID": ARM, "FA_ALERT_AUDIENCE": AUDIENCE,
         "FA_ALERT_AZNS_OID": AZNS_OID}
ALERT_API = {"FA_ALERT_INGRESS": "1", "FA_ALERT_AUDIENCE": AUDIENCE, "FA_ALERT_AZNS_OID": AZNS_OID,
             "FA_ALERT_RESULT_NOTICE": "1", "FA_ALERT_RETRY_BACKOFF_MAX_SECONDS": "3900",
             "FA_ALERT_VERIFY_WINDOW_MINUTES": "30", "FA_NATIVE_HITL_DETACHED_EXECUTOR": "1"}


@pytest.fixture(scope="module")
def hooks():
    return load("fa_azd_hooks_sre", ROOT / "deploy" / "azd" / "fa_azd.py")


@pytest.fixture(scope="module")
def sre(hooks):
    return sys.modules["sre"]


class FakeGraph:
    """The Graph objects the alert app needs. `denied`: path parts whose writes this account may not make."""

    def __init__(self, denied=(), azns=True):
        self.apps, self.owners, self.assigned, self.writes = {}, {}, {}, []
        self.sps = {AZNS_APP: {"id": AZNS_OID, "appId": AZNS_APP}} if azns else {}
        self.denied = denied

    def __call__(self, method, path, body, headers):
        path = unquote(path)
        if method != "GET":
            if any(part in path for part in self.denied):
                raise sys.modules["entra"].GraphForbidden("Authorization_RequestDenied")
            self.writes.append((method, path.split("/")[-1].split("(")[0]))
        if path == "/organization?$select=id":
            return {"value": [{"id": TENANT}]}
        if path.startswith("/applications(uniqueName="):
            name = path.split("'")[1]
            if method == "PATCH":
                assert headers == {"Prefer": "create-if-missing"}
                new = {"id": str(uuid.uuid4()), "appId": str(uuid.uuid4()), "identifierUris": []}
                self.apps.setdefault(name, new).update(body)
                return None
            if name not in self.apps:
                raise LookupError("Request_ResourceNotFound")
            return self.apps[name]
        if path.startswith("/servicePrincipals(appId=") or path.startswith("/servicePrincipals?$filter=appId eq "):
            app_id = path.split("'")[1]
            if "$filter" in path:
                return {"value": [self.sps[app_id]] if app_id in self.sps else []}
            if app_id not in self.sps:
                raise LookupError("Request_ResourceNotFound")
            return self.sps[app_id]
        if path == "/servicePrincipals":
            self.sps[body["appId"]] = {"id": str(uuid.uuid4()), "appId": body["appId"]}
            return self.sps[body["appId"]]
        kind, key, *rest = path.split("?")[0].strip("/").split("/")
        if kind == "applications" and not rest:
            next(app for app in self.apps.values() if app["id"] == key).update(body)
            return None
        if rest == ["owners", "$ref"]:
            self.owners.setdefault(key, []).append({"id": body["@odata.id"].rsplit("/", 1)[1]})
            return None
        store = {"owners": self.owners, "appRoleAssignedTo": self.assigned}[rest[0]]
        if method == "GET":
            return {"value": store.get(key, [])}
        assert body["resourceId"] == key
        store.setdefault(key, []).append(body)
        return None


def context(hooks, tmp_path, graph, **extra):
    env = {**values(FA_ENABLE_SRE="1", FA_CONNECTOR_ARM_CLIENT_ID=ARM), **extra}

    def run(args, **kwargs):
        assert args[:3] == ["azd", "env", "set"], args
        return SimpleNamespace(code=0, stdout="", stderr="")
    ctx = hooks.Context(values=env, run=run, state_root=tmp_path, az_cmd=["az"], resume="azd hooks run postdeploy")
    ctx.graph = graph
    return ctx


def assert_ready(graph, ctx):
    (app,), = [list(graph.apps.values())]
    assert ctx.values["FA_ALERT_AUDIENCE"] == f"api://{app['appId']}" and app["identifierUris"] == [
        f"api://{app['appId']}"]
    assert ctx.values["FA_ALERT_APP_OBJECT_ID"] == app["id"]
    azns = graph.sps[AZNS_APP]["id"]
    assert ctx.values["FA_ALERT_AZNS_OID"] == azns
    (role,) = app["appRoles"]
    assert role["value"] == "ActionGroupsSecureWebhook" and role["allowedMemberTypes"] == ["Application"]
    assert app["api"]["requestedAccessTokenVersion"] == 1 and "passwordCredentials" not in app
    # Only AZNS gets the role. Azure Monitor wants it and whoever creates the action group as owners: never the API identity.
    assert {key: {item["id"] for item in owned} for key, owned in graph.owners.items()} == {app["id"]: {azns, OWNER}}
    resource = graph.sps[app["appId"]]["id"]
    assert graph.assigned == {resource: [{"principalId": azns, "resourceId": resource, "appRoleId": role["id"]}]}


@pytest.mark.parametrize("off", [{}, {"FA_ENABLE_SRE": ""}, {"FA_ENABLE_SRE": "0"}])
def test_off_leaves_the_profile_as_it_was(sre, off):
    azd_profile = sys.modules["profile"]
    # Left-over values of an earlier try must not leak in either.
    extra = {**READY, "FA_CONNECTOR_ARM_CLIENT_ID": ""}
    extra.pop("FA_ENABLE_SRE")
    profile = azd_profile.build(values(**extra, **off))
    assert profile == azd_profile.build(values())
    assert not [key for key in profile["api_environment"] if key.startswith("FA_ALERT") or "DETACHED" in key]
    assert all("FA_NATIVE_HITL_DETACHED" not in agent.get("hosted_environment", {}) for agent in profile["agents"])


def test_on_adds_the_alert_settings_and_passes_the_stage_checks(sre, tmp_path):
    azd_profile = sys.modules["profile"]
    off = azd_profile.build(values(FA_CONNECTOR_ARM_CLIENT_ID=ARM))
    on = azd_profile.build(values(**READY))
    assert on["api_environment"] == {**off["api_environment"], **ALERT_API}
    assert on["api_environment"]["FA_TEAM_CONNECTORS_ENABLED"] == "1"
    for before, after in zip(off["agents"], on["agents"]):
        if after["kind"] == "assistant":
            before["hosted_environment"]["FA_NATIVE_HITL_DETACHED"] = "1"
        assert after == before
    path = tmp_path / "profile.json"
    azd_profile.write(path, on)
    ci = load("ci_deploy_azd_sre", ROOT / "deploy" / "stage" / "ci_deploy.py")
    ci.use_profile(path)
    ci.check()


def test_teams_and_sre_together_keep_both_groups_of_settings(sre):
    def settings(extra):
        return sys.modules["profile"].build(values(**extra))["api_environment"].items()
    teams = {"FA_ENABLE_TEAMS": "1", "FA_TEAMS_RELAY_OID": CONSOLE_CLIENT, "FA_CONSOLE_URL": "https://console.invalid"}
    alone = (settings(teams) | settings(READY)) - settings({})
    assert {"FA_TEAMS_RELAY_ENABLED", "FA_NATIVE_HITL_CARD_NOTICE", "FA_ALERT_INGRESS"} <= dict(alone).keys()
    assert alone <= settings({**teams, **READY})


def test_the_api_accepts_the_settings(sre):
    sys.path.insert(0, str(ROOT / "src" / "fa-shared-context-poc"))
    from shared_context.native_alert_watch import alert_verify_settings
    from shared_context.native_alerts import alert_ingress_settings
    from shared_context.native_detached_executor import executor_enabled
    environment = sys.modules["profile"].build(values(**READY))["api_environment"]
    settings = alert_ingress_settings(environment)
    assert (settings.audience, settings.azns_oid, settings.retry_cap_seconds) == (AUDIENCE, AZNS_OID, 3900)
    assert alert_verify_settings(environment).window_minutes == 30 and executor_enabled(environment)


@pytest.mark.parametrize("change,name", [({"FA_CONNECTOR_ARM_CLIENT_ID": ""}, "FA_CONNECTOR_ARM_CLIENT_ID"),
                                         ({"FA_ALERT_AUDIENCE": ""}, "FA_ALERT_AUDIENCE"),
                                         ({"FA_ALERT_AZNS_OID": ""}, "FA_ALERT_AZNS_OID"),
                                         ({"FA_ENABLE_SRE": "yes"}, "FA_ENABLE_SRE")])
def test_a_missing_value_is_named_in_one_line(sre, change, name):
    with pytest.raises(SystemExit) as stop:
        sys.modules["profile"].build(values(**{**READY, **change}))
    assert name in str(stop.value) and "\n" not in str(stop.value)


def test_a_missing_connector_stops_preprovision_before_azure_is_read(hooks, tmp_path):
    ctx = context(hooks, tmp_path, None, FA_CONNECTOR_ARM_CLIENT_ID="")
    with pytest.raises(SystemExit, match="FA_CONNECTOR_ARM_CLIENT_ID"):
        hooks.preprovision(ctx)


@pytest.mark.parametrize("azns", [True, False])
def test_an_account_with_the_right_sets_everything_up_once(hooks, sre, tmp_path, azns):
    graph = FakeGraph(azns=azns)
    ctx = context(hooks, tmp_path, graph)
    sre.prepare(ctx)
    assert_ready(graph, ctx)
    done = len(graph.writes)
    sre.prepare(ctx)
    assert len(graph.writes) == done
    assert not (tmp_path / "dev" / "fa" / "alert-app-admin.ps1").exists()


@pytest.mark.parametrize("missing", ["AZNS owner", "Team owner", "assignment", "uri", "role"])
def test_a_rerun_repairs_only_what_is_missing(hooks, sre, tmp_path, missing):
    graph = FakeGraph()
    ctx = context(hooks, tmp_path, graph)
    sre.prepare(ctx)
    app = next(iter(graph.apps.values()))
    owners = graph.owners[app["id"]]
    {"AZNS owner": lambda: owners.pop(0), "Team owner": lambda: owners.pop(1),
     "assignment": graph.assigned.clear, "uri": app["identifierUris"].clear,
     "role": app["appRoles"].clear}[missing]()
    graph.writes.clear()
    sre.prepare(ctx)
    assert len(graph.writes) == 1
    assert_ready(graph, ctx)


def test_deploy_stops_for_the_admin_before_anything_else(hooks, tmp_path):
    ctx = context(hooks, tmp_path, FakeGraph(denied=("/",)))
    with pytest.raises(SystemExit, match="alert-app-admin.ps1"):
        hooks.deploy(ctx)  # context()'s runner fails on any az, docker or script call


@pytest.mark.parametrize("extra,removed", [({"FA_ENABLE_SRE": "1"}, True), ({}, False),
                                           ({"FA_ALERT_APP_OBJECT_ID": "object-1"}, True)])
def test_teardown_removes_the_alert_app_only_when_sre_was_on(hooks, sre, tmp_path, monkeypatch, extra, removed):
    ctx = context(hooks, tmp_path, None, **{"FA_ENABLE_SRE": "", **extra})
    alert, gone = sre.unique_name("dev", SUBSCRIPTION, "rg-dev"), []

    def graph(method, path, body, headers):
        if method == "DELETE":
            return gone.append(path)
        if path.split("'")[1] != alert:
            raise LookupError("Request_ResourceNotFound")
        return {"id": "object-1"}
    ctx.graph = graph
    monkeypatch.setattr(hooks, "check_account", lambda ctx: {"tenantId": TENANT})
    monkeypatch.setattr(hooks, "backup_role", lambda ctx: ("/roles/r", None))
    monkeypatch.setattr(hooks, "delete_agent_identities", lambda ctx: None)
    hooks.postdown(ctx)
    assert gone == (["/applications/object-1"] if removed else [])


def test_off_makes_no_graph_call(hooks, sre, tmp_path, capsys):
    ctx = context(hooks, tmp_path, None, FA_ENABLE_SRE="")
    sre.prepare(ctx)
    sre.manual_steps(ctx)
    assert capsys.readouterr().out == ""


def test_another_tenant_is_refused_before_any_write(hooks, sre, tmp_path):
    graph = FakeGraph()
    ctx = context(hooks, tmp_path, graph, AZURE_TENANT_ID=SUBSCRIPTION)
    with pytest.raises(SystemExit, match="租用戶"):
        sre.prepare(ctx)
    assert graph.writes == []


@pytest.fixture
def served():
    """serve(graph) -> local URL answering like Graph."""
    servers = []

    def serve(graph):
        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                headers = {"Prefer": self.headers["Prefer"]} if self.headers["Prefer"] else {}
                assert self.headers["Authorization"] == "Bearer fake-token"
                data = json.dumps(graph(self.command, self.path.removeprefix("/v1.0"), body, headers) or {}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PATCH = answer

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"
    yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


def run_admin_script(path, url, tenant=TENANT):
    """The script as written, with `az` and the Graph host replaced."""
    stub = f"""
function az {{ if ($args[0] -eq 'account' -and $args[1] -eq 'show') {{ '{tenant}' }} else {{ 'fake-token' }} }}
function Invoke-RestMethod($Method, $Uri, $Headers, $ContentType, $Body) {{
    $PSBoundParameters['Uri'] = $Uri.Replace('https://graph.microsoft.com', '{url}')
    Microsoft.PowerShell.Utility\\Invoke-RestMethod @PSBoundParameters
}}
. '{path}'
"""
    return subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", stub], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120, check=False)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell 7")
@pytest.mark.parametrize("denied,azns", [(("appRoleAssignedTo",), True), (("servicePrincipals", "applications"), False)])
def test_without_the_right_an_admin_script_finishes_it_and_the_next_run_goes_on(hooks, sre, tmp_path, served, denied,
                                                                                azns):
    graph = FakeGraph(denied=denied, azns=azns)
    ctx = context(hooks, tmp_path, graph)
    with pytest.raises(SystemExit) as stop:
        sre.prepare(ctx)
    script = tmp_path / "dev" / "fa" / "alert-app-admin.ps1"
    assert str(script) in str(stop.value) and "azd hooks run postdeploy" in str(stop.value)
    assert "FA_ALERT_AUDIENCE" not in ctx.values
    assert "@@" not in script.read_text(encoding="utf-8-sig")
    graph.denied, url = (), served(graph)
    for _ in range(2):  # an admin may run it twice
        result = run_admin_script(script, url)
        assert result.returncode == 0, result.stderr
    graph.denied = ("/",)  # back to the deployer, who may still write nothing
    sre.prepare(ctx)
    assert_ready(graph, ctx)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell 7")
def test_the_admin_script_refuses_another_tenant(sre, tmp_path, served):
    graph = FakeGraph()
    script = sre.admin_script(tmp_path, TENANT, "dev", "fa-alert-dev-x", OWNER)
    assert run_admin_script(script, served(graph), tenant=SUBSCRIPTION).returncode != 0
    assert graph.writes == []


@pytest.mark.parametrize("teams", ["", "1", "true"])
def test_the_summary_lists_what_is_left_and_warns_without_teams(hooks, tmp_path, capsys, teams):
    ctx = context(hooks, tmp_path, None, FA_ENABLE_TEAMS=teams, FA_ALERT_APP_OBJECT_ID="object-1")
    hooks.summary(ctx)
    out = capsys.readouterr().out
    for word in ("同意帳號", "Contributor", "告警綁定", "action group", "object-1", "告警規則"):
        assert word in out
    assert ("FA_ENABLE_TEAMS 沒有開" in out) is (teams not in ("1", "true"))
