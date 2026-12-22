"""FA_ENABLE_TEAMS (deploy/azd/teams.py) with a fake Foundry project: no az, Docker or Teams call.

The fake answers in the shapes recorded on a real private environment on 2026-12-15 (the service adds
container_protocol_versions and draft, and a new Agent has an Entra scheme only). All IDs are synthetic.
"""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from shared_context.native_card_notice import workbench_url
from shared_context.native_teams_reach import notify_relays
from shared_context.native_teams_relay import teams_relay_agents
from test_azd_hooks import OTHER, OWNER, SEEDED, deploy_case, failed, hooks, ok
from test_azd_profile import API_CLIENT, CONSOLE_CLIENT, azd_profile, load, values

ROOT = Path(__file__).resolve().parents[2]
RELAY_OID, API_OID = CONSOLE_CLIENT, API_CLIENT  # reused synthetic IDs
IMAGE = "crtok3n.azurecr.io/fa-teams-relay@sha256:" + "1" * 64
NAMES = {"FA_TEAMS_RELAY_ENABLED", "FA_TEAMS_RELAY_AGENTS", "FA_TEAMS_NOTIFY_RELAYS", "FA_WORKBENCH_URL",
         "FA_NATIVE_HITL_CARD_NOTICE", "FA_NATIVE_HITL_RESULT_NOTICE"}
ON = {"FA_ENABLE_TEAMS": "1", "FA_CONSOLE_URL": "https://ca-console-dev.example.com",
      "FA_API_IDENTITY_PRINCIPAL_ID": API_OID, "FA_TEAMS_RELAY_IMAGE": IMAGE}


@pytest.fixture
def teams(hooks):
    return hooks.teams


class Foundry:
    """One project's data plane for the relay Agent."""

    def __init__(self, refuse=None, version_status="active", scheme="Entra"):
        self.agent, self.writes, self.refuse, self.version_status = None, [], refuse, version_status
        self.scheme = scheme

    def __call__(self, args):
        method, url = args[args.index("--method") + 1], args[args.index("--url") + 1].split("?")[0]
        assert args[args.index("--resource") + 1] == "https://ai.azure.com"
        path = url.split("/agents/fa-dev-teams-relay-a")[1]
        if method == "get":
            if self.agent is None:
                return failed('ERROR: Not Found({\n  "error": {"code": "not_found"}})')
            return ok(self.agent["versions"]["latest"] if path else self.agent)
        body = json.loads(Path(args[args.index("--body") + 1][1:]).read_text(encoding="utf-8"))
        self.writes.append((method, path, body))
        if self.refuse == path:
            return failed('ERROR: Forbidden({"error": {"message": "The acting user does not have the required '
                          'permission on the workspace."}})')
        if path == "/versions":
            sent = {key: body.get(key) for key in ("definition", "metadata")}
            if self.agent and sent == self.sent:  # Foundry answers an identical body with the version it has
                return ok(self.agent["versions"]["latest"])
            self.sent = sent
            number = str(int(self.agent["versions"]["latest"]["version"]) + 1) if self.agent else "1"
            latest = {"version": number, "status": self.version_status, "draft": False,
                      "definition": {**body["definition"], "container_protocol_versions": []}}
            self.agent = self.agent or {"instance_identity": {"principal_id": RELAY_OID.upper()}, "agent_endpoint": {
                "authorization_schemes": [{"type": self.scheme, "isolation_key_source": {"kind": "Entra"}}],
                "protocol_configuration": {"activity": {"kept": 1}, "invocations": {}, "later": {"kept": 2}},
                "publish_approval_status": "not_published"}}
            self.agent["versions"] = {"latest": latest}
            return ok({**latest, "status": "creating"})
        endpoint = self.agent["agent_endpoint"]
        if method == "patch":
            endpoint.update(body["agent_endpoint"])  # each object is replaced whole
            return ok(self.agent)
        assert path == "/microsoft365/publish"
        endpoint["publish_approval_status"] = "no_approval_needed"
        if not any(item["type"].startswith("BotService") for item in endpoint["authorization_schemes"]):
            endpoint["authorization_schemes"].append({"type": "BotServiceRbac"})
        return ok({"teamsAppId": "app", "titleId": "T_1"})


def connect(hooks, tmp_path, foundry, me=OWNER, **extra):
    def run(args, timeout=None, **_):
        line = " ".join(args)
        if "get" in args and "ai.azure.com" in line:
            assert timeout == 90  # the private deployment window is open meanwhile
        if args[:3] == ["azd", "env", "set"]:
            return ok()
        return ok({"id": me, "userPrincipalName": "o@example.com"}) if "graph.microsoft.com" in line else foundry(args)
    ctx = hooks.Context(values=values(**{**ON, **extra}), run=run, az_cmd=["az"], state_root=tmp_path,
                        sleep=lambda seconds: None)
    hooks.teams.connect(ctx, hooks.require_owner, hooks.wait_until)
    return ctx


def test_an_unset_or_off_flag_changes_nothing(hooks, azd_profile, tmp_path, monkeypatch):
    plain = json.dumps(azd_profile.build(values()))
    # A recorded console URL or API identity (every azd environment has them) must not leak in either.
    for flag in ("", "0", "false"):
        assert json.dumps(azd_profile.build(values(**{**ON, "FA_ENABLE_TEAMS": flag, "FA_TEAMS_RELAY_IMAGE": ""}))) == plain
    assert not NAMES & set(json.loads(plain)["api_environment"])
    for api_exists in (False, True):
        steps, ctx = deploy_case(hooks, tmp_path, monkeypatch, api_exists=api_exists, FA_SESSIONS_PREPARED="true")
        assert not any("teams" in step for step in steps)
        assert not any("TEAMS" in " ".join(call) or "graph.microsoft" in " ".join(call) for call in ctx.run.calls)


def test_a_wrong_flag_value_stops(azd_profile):
    with pytest.raises(SystemExit, match="FA_ENABLE_TEAMS must be 1"):
        azd_profile.build(values(FA_ENABLE_TEAMS="yes"))


@pytest.mark.parametrize("mode", ["public", "private"])
def test_connect_creates_publishes_and_records_once(hooks, tmp_path, mode):
    foundry = Foundry()
    ctx = connect(hooks, tmp_path, foundry, FA_NETWORK_MODE=mode,
                  FA_API_URL="https://ca-api-dev.example.com\r")
    paths = [(method, path) for method, path, _ in foundry.writes]
    assert paths == [("post", "/versions"), *([("patch", "")] if mode == "private" else []),
                     ("post", "/microsoft365/publish")]
    definition = foundry.writes[0][2]["definition"]
    assert definition["environment_variables"] == {
        "BEHAVIOR_API_URL": "https://ca-api-dev.example.com", "BEHAVIOR_API_AUDIENCE": ctx.values["FA_API_AUDIENCE"],
        "FA_TEAMS_RELAY_SEND_REFERENCE": "1", "FA_TEAMS_RELAY_NOTIFY_CALLER": API_OID}
    assert definition["container_configuration"] == {"image": IMAGE}
    published = foundry.writes[-1][2]
    assert published["publishScope"] == "Shared" and published["performBotRegistration"] is True
    assert len(published["agentDisplayName"]) <= 30 and len(published["developerName"]) <= 32
    endpoint = foundry.agent["agent_endpoint"]
    assert [item["type"] for item in endpoint["authorization_schemes"]] == ["Entra", "BotServiceRbac"]
    assert endpoint["authorization_schemes"][0]["isolation_key_source"] == {"kind": "Entra"}
    route = {"enable_m365_public_endpoint": True} if mode == "private" else {}
    assert endpoint["protocol_configuration"] == {"activity": {"kept": 1, **route}, "invocations": {},
                                                  "later": {"kept": 2}}
    assert ctx.values["FA_TEAMS_RELAY_OID"] == RELAY_OID

    # A rerun writes nothing, needs no owner; a slow status is not a second publish.
    foundry.writes.clear()
    endpoint["publish_approval_status"] = "not_published"
    kept = {key: ctx.values[key] for key in ("FA_TEAMS_RELAY_OID", "FA_TEAMS_TITLE_ID", "FA_API_URL")}
    connect(hooks, tmp_path, foundry, me=OTHER, FA_NETWORK_MODE=mode, **kept)
    assert foundry.writes == []

    # A new relay image is a new version of the same Agent; a deleted relay is created and published again.
    connect(hooks, tmp_path, foundry, FA_NETWORK_MODE=mode, **kept, FA_TEAMS_RELAY_IMAGE=IMAGE.replace("1" * 64, "2" * 64))
    assert [path for _, path, _ in foundry.writes] == ["/versions"]
    foundry.agent = None
    connect(hooks, tmp_path, foundry, FA_NETWORK_MODE=mode, **kept)
    assert foundry.writes[-1][1] == "/microsoft365/publish"


@pytest.mark.parametrize("path", ["/versions", "/microsoft365/publish"])
def test_a_refused_write_says_what_to_do_and_records_no_relay(hooks, tmp_path, monkeypatch, path):
    foundry = Foundry(refuse=path)
    recorded = {}
    original = hooks.Context.set
    monkeypatch.setattr(hooks.Context, "set", lambda ctx, key, value: (recorded.update({key: value}),
                                                                       original(ctx, key, value))[1])
    with pytest.raises(SystemExit, match="does not have the required permission.*Foundry User role.*then rerun"):
        connect(hooks, tmp_path, foundry)
    assert "FA_TEAMS_RELAY_OID" not in recorded  # so the API stays without Teams
    foundry.refuse = None
    connect(hooks, tmp_path, foundry)
    assert [item[1] for item in foundry.writes].count("/versions") == (2 if path == "/versions" else 1)


def test_the_azure_rbac_name_of_the_entra_scheme_is_accepted(hooks, tmp_path):
    ctx = connect(hooks, tmp_path, Foundry(scheme="AzureRbac"))
    assert ctx.values["FA_TEAMS_RELAY_OID"] == RELAY_OID


@pytest.mark.parametrize("mode", ["public", "private"])
def test_a_relay_open_to_the_whole_tenant_stops_before_any_write(hooks, tmp_path, mode):
    foundry = Foundry()
    connect(hooks, tmp_path, foundry, FA_NETWORK_MODE=mode)
    foundry.agent["agent_endpoint"]["authorization_schemes"][1]["type"] = "BotServiceTenant"
    foundry.writes.clear()
    with pytest.raises(SystemExit, match="BotServiceTenant.*the relay was not changed"):
        connect(hooks, tmp_path, foundry, FA_NETWORK_MODE=mode)
    assert foundry.writes == []


@pytest.mark.parametrize("mode", ["public", "private"])
def test_only_the_owner_opens_the_route_and_publishes(hooks, tmp_path, mode):
    foundry = Foundry()
    with pytest.raises(hooks.Stop, match="publishing to Teams.*is the Team owner's"):
        # A recorded relay that is gone passes deploy()'s own check, so connect() must stop by itself.
        connect(hooks, tmp_path, foundry, me=OTHER, FA_NETWORK_MODE=mode, FA_TEAMS_RELAY_OID=RELAY_OID,
                FA_TEAMS_TITLE_ID="T_0")
    assert [path for _, path, _ in foundry.writes] == ["/versions"]


def test_a_rerun_after_a_failed_version_creates_a_new_one(hooks, tmp_path):
    foundry = Foundry(version_status="failed")
    with pytest.raises(SystemExit, match="version 1 failed to start.*Fix the cause.*rerun") as stopped:
        connect(hooks, tmp_path, foundry)
    assert "delete" not in str(stopped.value)  # a private project refuses it once the deployment window closed
    foundry.version_status = "active"
    connect(hooks, tmp_path, foundry)
    assert foundry.agent["versions"]["latest"]["version"] == "2"


def test_the_profile_passes_the_ci_checks_and_the_apis_own_parsers(azd_profile, tmp_path):
    seeding = azd_profile.build(values(**ON), require_runtime=False)
    assert not NAMES & set(seeding["api_environment"])  # the relay does not exist yet
    profile = azd_profile.build(values(**ON, FA_TEAMS_RELAY_OID=RELAY_OID.upper() + "\r"))
    assert profile["agents"] == seeding["agents"]  # so the seed version of assistant A is not replaced at once
    notices = {"FA_NATIVE_HITL_CARD_NOTICE", "FA_NATIVE_HITL_RESULT_NOTICE"}
    assert notices <= set(profile["agents"][0]["hosted_environment"])
    assert not notices & set(profile["agents"][1]["hosted_environment"])
    api, agent = profile["api_environment"], values()["FA_AGENT_A_ID"]
    assert NAMES <= set(api) and all(value.isprintable() for value in api.values())
    agents = teams_relay_agents(api)
    assert agents == {RELAY_OID: agent}
    relay = notify_relays(api, agents)[agent]
    assert relay.invocations_url == (values()["FA_PROJECT_ENDPOINT"]
                                     + "/agents/fa-dev-teams-relay-a/endpoint/protocols/invocations")
    turned_off = azd_profile.build(values(**{**ON, "FA_ENABLE_TEAMS": ""}, FA_TEAMS_RELAY_OID=RELAY_OID))
    off, hosted = turned_off["api_environment"], turned_off["agents"][0]["hosted_environment"]
    assert {hosted[name] for name in notices} == {"0"}  # sync keeps the old value of a name that only vanishes
    assert NAMES <= set(off)  # ci_deploy stops on a deployed name the profile lacks
    assert teams_relay_agents(off) is None and notify_relays(off, None) == {}
    assert workbench_url(api) == workbench_url(off) == ON["FA_CONSOLE_URL"]
    assert api["FA_NATIVE_HITL_ENABLED"] == "1"  # the card notice refuses to start without it
    path = tmp_path / "profile.json"
    # The second is what upgrade() checks before the relay exists.
    for item in (profile, azd_profile.build(values(**ON)), turned_off):
        azd_profile.write(path, item)
        ci = load("ci_deploy_teams", ROOT / "deploy" / "stage" / "ci_deploy.py")
        ci.use_profile(path)
        ci.check()


def test_deploy_connects_inside_the_data_plane_steps_and_ends_with_the_owners_step(hooks, tmp_path, monkeypatch,
                                                                                  capsys):
    summary = hooks.summary
    monkeypatch.setattr(hooks, "require_owner", lambda ctx, step: None)
    for upgrade in (False, True):
        steps = []
        for name in ("image", "connect"):
            monkeypatch.setattr(hooks.teams, name, lambda *args, name=name: steps.append(f"teams:{name}"))
        extra = {"FA_SESSIONS_PREPARED": "true"} if upgrade else {}
        _, ctx = deploy_case(hooks, tmp_path, monkeypatch, api_exists=upgrade, steps=steps, FA_ENABLE_TEAMS="1",
                             FA_TEAM_OWNER_OID=OWNER, **extra)
        assert steps.index("images") < steps.index("teams:image") < steps.index("teams:connect")
        at = steps.index("teams:connect")
        assert steps[at - 1] == ("memory_store" if upgrade else "seed")
        assert steps[at + 1:at + 3] == (["profile", "ci:check"] if upgrade else ["agent_roles", "profile"])
        assert at < steps.index("ci:api" if upgrade else "api_app")
    summary(ctx)
    out = capsys.readouterr().out
    assert "only the Team owner can do it" in out and "FA dev A" in out


def test_a_stopped_first_install_follows_the_flag_on_off_and_on(hooks, azd_profile, tmp_path, monkeypatch):
    monkeypatch.setattr(hooks, "require_owner", lambda ctx, step: None)
    for name in ("image", "connect"):
        monkeypatch.setattr(hooks.teams, name, lambda *args: None)
    recorded = {"FA_TEAMS_RELAY_IMAGE": IMAGE, "FA_TEAMS_RELAY_OID": RELAY_OID}
    for flag in ("1", "0", "1"):
        # The same API image is serving since the first of these runs, as an older checkout recorded it.
        steps, _ = deploy_case(hooks, tmp_path, monkeypatch, api_exists=True, FA_CONSOLE_DEPLOYED="true",
                               FA_CONSOLE_IMAGE_DEPLOYED="c", FA_API_IMAGE_DEPLOYED="a", FA_ENABLE_TEAMS=flag,
                               **recorded, **SEEDED)
        assert steps.count("ci:api") == 1 and steps.index("profile") < steps.index("ci:api")
        api = azd_profile.build(values(**{**ON, **recorded, "FA_ENABLE_TEAMS": flag}))["api_environment"]
        assert api["FA_TEAMS_RELAY_ENABLED"] == flag


def test_a_teams_only_private_deploy_needs_the_window(hooks, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(hooks, "deployer_ipv4", lambda: "198.51.100.7")
    monkeypatch.setattr(hooks, "confirm_window", lambda ctx, name, ip, steps: seen.append(steps))
    ctx = hooks.Context(values=values(**ON, FA_NETWORK_MODE="private"), state_root=tmp_path)
    assert hooks.window_ip(ctx, seeding=False) == "198.51.100.7" and seen == ["connect assistant A to Teams"]


def test_the_image_is_rebuilt_only_when_its_source_changes(hooks, teams, tmp_path, monkeypatch):
    copied = {word for line in (teams.RELAY / "Dockerfile").read_text(encoding="utf-8").splitlines()
              if line.startswith("COPY ") for word in line.split()[1:-1]}
    assert copied | {"Dockerfile"} == set(teams.IMAGE_INPUTS)
    built = []
    ctx = hooks.Context(values=values(FA_ENABLE_TEAMS="1"), run=lambda args, **_: ok(), state_root=tmp_path)
    for _ in range(2):
        teams.image(ctx, lambda: built.append(1) or IMAGE)
    assert len(built) == 1 and ctx.values["FA_TEAMS_RELAY_IMAGE"] == IMAGE
    monkeypatch.setattr(teams, "source_hash", lambda: "changed")
    teams.image(ctx, lambda: built.append(1) or IMAGE)
    assert len(built) == 2


def test_ci_deploy_builds_the_relay_from_its_own_folder(monkeypatch, capsys):
    ci = load("ci_deploy_relay_build", ROOT / "deploy" / "stage" / "ci_deploy.py")
    calls = []
    monkeypatch.setattr(ci, "STAGE", {"registry": "crtok3n.azurecr.io", "registry_name": "crtok3n",
                                      "subscription_id": "s"})
    monkeypatch.setattr(ci, "run", lambda *args: IMAGE if args[0] == "docker" else "")
    monkeypatch.setattr(ci, "_push", lambda tag: None)
    monkeypatch.setattr(ci.subprocess, "run", lambda args, **_: calls.append(args) or SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    ci.build("relay")
    folder = ROOT / "src" / "fa-teams-relay"
    assert calls[0][-1] == str(folder) and str(folder / "Dockerfile") in calls[0]
    assert capsys.readouterr().out.strip() == IMAGE
