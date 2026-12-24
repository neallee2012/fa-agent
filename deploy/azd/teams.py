"""FA_ENABLE_TEAMS=1: chat with assistant A in Microsoft Teams through one relay (src/fa-teams-relay, ADR-0020).

fa_azd.py calls connect() with the other Foundry data-plane steps, before the API is deployed: every value the relay
needs is a provision output, so the API starts once with the relay's identity already known. Each run reads the live
Agent first and writes only what is missing. deploy/azd/README.md#teams lists the sources of the REST shapes.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parents[2]
RELAY = ROOT / "src" / "fa-teams-relay"
IMAGE_INPUTS = ("Dockerfile", "requirements.txt", "main.py")  # the Dockerfile and what it copies
AI_RESOURCE = "https://ai.azure.com"
READ_TIMEOUT = 90  # seconds, as fa_azd.WINDOW_AZ_TIMEOUT: a hung read would keep the private deployment window open
PROTOCOLS = ("activity", "invocations")
# Assistant A's Hosted environment and the API carry the same two flags, as in deploy/stage/stage.json.
NOTICES = ("FA_NATIVE_HITL_CARD_NOTICE", "FA_NATIVE_HITL_RESULT_NOTICE")
OFF = {"FA_TEAMS_RELAY_ENABLED": "0", "FA_TEAMS_RELAY_AGENTS": "{}", "FA_TEAMS_NOTIFY_RELAYS": "{}",
       **{name: "0" for name in NOTICES}}


def enabled(values: Mapping[str, str]) -> bool:
    value = (values.get("FA_ENABLE_TEAMS") or "").strip().lower()
    if value not in {"", "0", "false", "1", "true"}:
        raise SystemExit("FA_ENABLE_TEAMS must be 1 (on) or 0 (off)")
    return value in {"1", "true"}


def _value(values: Mapping[str, str], key: str) -> str:
    """Trimmed: a trailing CR once reached an API setting copied from Windows command output."""
    value = (values.get(key) or "").strip()
    if not value or not value.isprintable():
        raise SystemExit(f"FA: stopped: azd environment value {key} is missing or has a control character; "
                         "run `azd provision` first")
    return value


def relay_name(values: Mapping[str, str]) -> str:
    return f"fa-{_value(values, 'AZURE_ENV_NAME').lower()}-teams-relay-a"


def agent_url(values: Mapping[str, str]) -> str:
    return f"{_value(values, 'FA_PROJECT_ENDPOINT').rstrip('/')}/agents/{relay_name(values)}"


def _turned_off(values: Mapping[str, str]) -> bool:
    """Off now, but on in an earlier run (image() records its image first). The settings then stay with off values:
    ci_deploy.py refuses to drop a setting the deployed API has, and its sync keeps a Hosted one that only vanishes."""
    return not enabled(values) and bool((values.get("FA_TEAMS_RELAY_IMAGE") or "").strip())


def hosted_environment(values: Mapping[str, str]) -> dict[str, str]:
    """Assistant A's flags. They do not wait for the relay's identity, so the seed version already has them."""
    if _turned_off(values):
        return {name: "0" for name in NOTICES}
    return {name: "1" for name in NOTICES} if enabled(values) else {}


def api_environment(values: Mapping[str, str]) -> dict[str, str]:
    """Nothing until connect() recorded the relay's identity."""
    if _turned_off(values):
        return {**OFF, "FA_WORKBENCH_URL": _value(values, "FA_CONSOLE_URL")}
    if not enabled(values) or not (values.get("FA_TEAMS_RELAY_OID") or "").strip():
        return {}
    oid, agent = str(uuid.UUID(_value(values, "FA_TEAMS_RELAY_OID"))), _value(values, "FA_AGENT_A_ID")
    return {"FA_TEAMS_RELAY_ENABLED": "1", "FA_TEAMS_RELAY_AGENTS": json.dumps({oid: agent}),
            "FA_TEAMS_NOTIFY_RELAYS": json.dumps({agent: {
                "relay_oid": oid, "invocations_url": f"{agent_url(values)}/endpoint/protocols/invocations"}}),
            **{name: "1" for name in NOTICES}, "FA_WORKBENCH_URL": _value(values, "FA_CONSOLE_URL")}


def source_hash() -> str:
    return hashlib.sha256(b"\0".join((RELAY / name).read_bytes() for name in IMAGE_INPUTS)).hexdigest()


def image(ctx: Any, build: Callable[[], str]) -> None:
    """Build the relay image, unless this environment already has one of the same source."""
    if not enabled(ctx.values):
        return
    source = source_hash()
    if ctx.get("FA_TEAMS_RELAY_SOURCE") == source and ctx.get("FA_TEAMS_RELAY_IMAGE"):
        return
    ctx.set("FA_TEAMS_RELAY_IMAGE", build())
    ctx.set("FA_TEAMS_RELAY_SOURCE", source)


def definition(values: Mapping[str, str]) -> dict[str, Any]:
    return {"kind": "hosted", "cpu": "0.5", "memory": "1Gi",
            "container_configuration": {"image": _value(values, "FA_TEAMS_RELAY_IMAGE")},
            "environment_variables": {
                "BEHAVIOR_API_URL": _value(values, "FA_API_URL"),
                "BEHAVIOR_API_AUDIENCE": _value(values, "FA_API_AUDIENCE"),
                "FA_TEAMS_RELAY_SEND_REFERENCE": "1",
                "FA_TEAMS_RELAY_NOTIFY_CALLER": _value(values, "FA_API_IDENTITY_PRINCIPAL_ID")},
            "protocol_versions": [{"protocol": name, "version": "2.0.0"} for name in PROTOCOLS],
            "session_configuration": {"idle_timeout_seconds": 300}}


def _read(ctx: Any, url: str) -> dict[str, Any] | None:
    try:
        return ctx.az("rest", "--method", "get", "--url", f"{url}?api-version=v1", "--resource", AI_RESOURCE,
                      timeout=READ_TIMEOUT, read_again=True)
    except SystemExit as error:
        if "ERROR: Not Found(" in str(error):
            return None
        raise


def _write(ctx: Any, method: str, url: str, what: str, body: dict[str, Any]) -> dict[str, Any]:
    path = ctx.work / "teams" / f"{what.replace(' ', '-')}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    kind = "application/merge-patch+json" if method == "patch" else "application/json"
    result = ctx.run([*ctx.az_cmd, "rest", "--method", method, "--url", f"{url}?api-version=v1", "--resource",
                      AI_RESOURCE, "--headers", f"Content-Type={kind}", "--body", f"@{path}", "-o", "json"])
    if result.code == 0:
        return json.loads(result.stdout) if result.stdout.strip() else {}
    # az prints only the reason on the first line; what is wrong is in the JSON body after it.
    error = " ".join(result.stderr.split())[:600]
    if "ERROR: Forbidden(" in error:
        advice = ("the signed-in account may not write this Foundry project: ask its administrator for the "
                  "Foundry User role on the project, wait a few minutes")
    else:
        advice = f"read {url} back first (the write may have been applied), fix what the error names"
    raise SystemExit(f"FA: stopped: Teams: could not {what}: {error}. To go on: {advice}, then rerun `{ctx.resume}`; "
                     "it continues from what exists. FA_ENABLE_TEAMS=0 deploys without Teams")


def _version(ctx: Any, url: str, agent: dict[str, Any] | None, wait_until: Callable[..., None]) -> None:
    """The wanted relay version exists and is active."""
    wanted = definition(ctx.values)
    latest = ((agent or {}).get("versions") or {}).get("latest") or {}
    current = latest.get("definition") or {}
    # Only what this file sets is compared: the service adds fields such as container_protocol_versions.
    if latest.get("status") == "failed" or any(current.get(key) != value for key, value in wanted.items()):
        print(f"FA: Teams: creating a version of relay {url.rsplit('/', 1)[-1]}", flush=True)
        body = {"description": "FA Teams relay of assistant A.", "definition": wanted}
        if latest.get("status") == "failed":
            # Foundry may answer an identical body with the version it has; on dev, other metadata made a new one.
            body["metadata"] = {"fa_retry_after": str(latest["version"])}
        latest = _write(ctx, "post", f"{url}/versions", "create the relay version", body)
    number = latest["version"]

    def active() -> tuple[bool, str]:
        version = _read(ctx, f"{url}/versions/{number}") or {}
        state = version.get("status")
        if state == "failed":
            raise SystemExit(
                f"FA: stopped: Teams: relay version {number} failed to start: "
                f"{str(version.get('error') or 'the service gave no reason')[:300]}. Fix the cause (behind a firewall, "
                f"check what the agent subnet may reach), then rerun `{ctx.resume}`; it creates a new version")
        return state == "active", state or "not listed"
    wait_until(ctx, f"Teams relay version {number} to start", active, attempts=60, every=10)


def _schemes(endpoint: dict[str, Any]) -> set[Any]:
    return {item.get("type") for item in endpoint.get("authorization_schemes") or []}


def _public_route(endpoint: dict[str, Any]) -> bool:
    activity = (endpoint.get("protocol_configuration") or {}).get("activity") or {}
    return activity.get("enable_m365_public_endpoint") is True


def connect(ctx: Any, require_owner: Callable[[Any, str], None], wait_until: Callable[..., None]) -> None:
    """One relay for assistant A, published to its owner only; records the relay's identity once all of it is done."""
    if not enabled(ctx.values):
        return
    url, private = agent_url(ctx.values), ctx.get("FA_NETWORK_MODE") == "private"
    agent = _read(ctx, url)
    if "BotServiceTenant" in _schemes((agent or {}).get("agent_endpoint") or {}):
        # Publishing keeps an existing scheme, so a "Just you" publish would leave the relay open to everyone.
        raise SystemExit(f"FA: stopped: Teams: relay {url.rsplit('/', 1)[-1]} is open to the whole tenant "
                         "(BotServiceTenant), but FA connects the Team owner only; the relay was not changed. Replace "
                         "that scheme with BotServiceRbac (deploy/azd/README.md#teams), or set FA_ENABLE_TEAMS=0, then "
                         f"rerun `{ctx.resume}`")
    if agent is None and ctx.get("FA_TEAMS_TITLE_ID"):
        ctx.set("FA_TEAMS_TITLE_ID", "")  # that relay is gone; the new one is not published yet
    _version(ctx, url, agent, wait_until)

    def live() -> dict[str, Any]:
        return (_read(ctx, url) or {}).get("agent_endpoint") or {}

    endpoint = live()
    # The recorded title covers a status that has not caught up with an earlier publish.
    publish = endpoint.get("publish_approval_status") in (None, "not_published") and not ctx.get("FA_TEAMS_TITLE_ID")
    if publish:  # before the route opens
        require_owner(ctx, "publishing to Teams (only the account that publishes sees the app)")
    if private and not (_public_route(endpoint) and "BotServiceRbac" in _schemes(endpoint)):
        # Both objects are replaced whole, so everything read is sent back. A public project needs no PATCH:
        # publishing adds the Bot Service scheme itself.
        protocols = {**{name: {} for name in PROTOCOLS}, **(endpoint.get("protocol_configuration") or {})}
        protocols["activity"] = {**(protocols["activity"] or {}), "enable_m365_public_endpoint": True}
        schemes = list(endpoint.get("authorization_schemes") or [])
        if "BotServiceRbac" not in _schemes(endpoint):
            schemes.append({"type": "BotServiceRbac"})
        _write(ctx, "patch", url, "open the Teams route",
               {"agent_endpoint": {"protocol_configuration": protocols, "authorization_schemes": schemes}})
    if publish:
        site = _value(ctx.values, "FA_CONSOLE_URL")
        print("FA: Teams: publishing the relay for the Team owner only (Just you)", flush=True)
        published = _write(ctx, "post", f"{url}/microsoft365/publish", "publish to Teams", {
            "agentDisplayName": f"FA {ctx.env} A", "shortDescription": f"FA assistant A of {ctx.env}",
            "fullDescription": f"Chat with FA assistant A of the {ctx.env} environment. Only its Team owner can use it.",
            "performBotRegistration": True, "publishScope": "Shared", "publishAsAutopilot": False,
            "appVersion": "1.0.0", "developerName": "Foundry Agents",
            "developerWebsiteUrl": site, "privacyUrl": site, "termsOfUseUrl": site})
        ctx.set("FA_TEAMS_TITLE_ID", str(published.get("titleId") or published.get("teamsAppId") or "published"))

    def ready() -> tuple[bool, str]:
        now = live()
        missing = [name for name in PROTOCOLS if name not in (now.get("protocol_configuration") or {})]
        missing += [] if {"Entra", "AzureRbac"} & _schemes(now) else ["Entra authorization"]  # two names of one scheme
        missing += [] if "BotServiceRbac" in _schemes(now) else ["BotServiceRbac authorization"]
        missing += ["enable_m365_public_endpoint"] if private and not _public_route(now) else []
        return not missing, "missing " + ", ".join(missing)
    wait_until(ctx, "the Teams relay endpoint to read back complete", ready, attempts=12, every=5)

    identity = (_read(ctx, url) or {}).get("instance_identity") or {}
    try:
        oid = str(uuid.UUID(identity.get("principal_id")))
    except (TypeError, ValueError):
        raise SystemExit(f"FA: stopped: Teams: {url} has no instance identity; read it back, then rerun "
                         f"`{ctx.resume}`") from None
    if ctx.get("FA_TEAMS_RELAY_OID") != oid:
        ctx.set("FA_TEAMS_RELAY_OID", oid)


NEXT_STEP = """FA: Teams: one step is left, and only the Team owner can do it: open "{name}" in Teams and send it
any message (for example "hi"). Look under "..." (more apps) on the left first, then "Your agents" in the store.
Until then the assistant cannot send its cards and results to Teams.
"""
