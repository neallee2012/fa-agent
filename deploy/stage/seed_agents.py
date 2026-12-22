"""Create the first (seed) Hosted version of each environment Agent, then add the endpoint protocols (ADR-0008, #415 W8).

Operator tool, run once from a workstation with the project-specific AZURE_CONFIG_DIR login (Foundry User on the
stage project). Later builds get their versions from `behavior_agent_versions sync`, which copies the newest
active version and replaces only the image, so the environment here is what every later build inherits.

Safety (no blind resend): every create/PATCH writes an intent file first (open mode "x"); an existing intent means
"read back only". A create with an unknown outcome is never posted again; the version is read back by fa_build.
A failed version is a known outcome: when GET confirms every version of the agent is failed, a rerun creates the
next one, from the same or a changed build, once per latest version (its own intent file). Nothing is ever deleted.

usage: python deploy/stage/seed_agents.py --out <dir> --image <registry/repo@sha256:...> --core <code_sha256()>

The code identity is printed by the matching API/Hosted image; it is not the container manifest digest.
"""
import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from azure.ai.projects import AIProjectClient
from azure.core.exceptions import AzureError
from azure.identity import AzureCliCredential

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared-context"))
from deployment_config import load_config, write_x as _write_x

sys.path.insert(0, str(HERE.parents[1] / "src" / "fa-shared-context-poc"))
from shared_context.behavior_agent_versions import METADATA_DEFINITION, definition_matches, definition_sha256
from shared_context.sdk_pin import PINNED_RELEASE_TEXT, RELEASE_ENV

STAGE = None  # the selected profile, loaded by main() from --config or FA_DEPLOY_CONFIG
PROTOCOLS = [{"protocol": name, "version": "2.0.0"} for name in ("invocations", "invocations_ws", "responses")]
ENDPOINT_KEYS = ("invocations", "invocations_ws")
LIKELY_CAUSE = ("Check first whether a firewall blocks outbound hosts of the agent subnet, such as the container "
                "registry and the blob host that stores its image layers")


def _env(kind):
    base = {
        "PYTHONUTF8": "1",
        "BEHAVIOR_HOSTED_ENABLED": "true",
        "BEHAVIOR_API_URL": STAGE["api_url"],
        "BEHAVIOR_API_AUDIENCE": STAGE["api_audience"],
    }
    if kind == "executor":
        return base
    return {**base, **STAGE["assistant_environment"]}


def definition(agent, image):
    return {
        "kind": "hosted",
        "container_configuration": {"image": image},
        "cpu": "2",
        "memory": "4Gi",
        # ADR-0009 M11 C6: the pair this image runs, as sync declares it; undeclared reads as 1.0.26/1.0.103.
        "environment_variables": {**_env(agent["kind"]), **agent.get("hosted_environment", {}),
                                  RELEASE_ENV: PINNED_RELEASE_TEXT},
        "protocol_versions": PROTOCOLS,
        "session_configuration": {"idle_timeout_seconds": STAGE["hosted_idle_timeout_seconds"]},
    }


def _now():
    return datetime.now(timezone.utc).isoformat()


def _versions(project, name):
    try:
        return [item.as_dict() for item in project.agents.list_versions(name, limit=20, order="desc")]
    except AzureError as error:
        if getattr(error, "status_code", None) == 404:
            return []
        raise SystemExit(f"{name}: version lookup {type(error).__name__}; no create was sent") from None


def _of_definition(versions, core, expected):
    return [item for item in versions if (item.get("metadata") or {}).get("fa_build") == core
            and isinstance(item.get("definition"), dict) and definition_matches(item["definition"], expected)]


def _latest(versions):
    return max((int(item["version"]) for item in versions), default=0)


def _pending(intent, versions):
    """No version yet answers this intent's create, so its outcome is unknown."""
    if "after_version" in intent:
        return intent["after_version"] >= _latest(versions)
    # Written before `after_version` existed: only a version of that intent's own build and definition answers it.
    return not any(meta.get("fa_build") == intent.get("core")
                   and meta.get(METADATA_DEFINITION) in (None, intent.get("definition_sha256"))
                   for meta in ((item.get("metadata") or {}) for item in versions))


def _check_core(core, image):
    if re.fullmatch(r"[0-9a-f]{64}", core) is None or core == image.rpartition("@sha256:")[2].lower():
        raise SystemExit("--core must be a 64-hex code identity from the matching API/Hosted image's code_sha256(), "
                         "not its image digest")


def _create(project, name, body):
    try:
        project.agents.create_version(name, body)
    except AzureError as error:
        print(json.dumps({"agent": name, "create": "unknown", "error": type(error).__name__}), flush=True)


def _failure(version):
    error = version.get("error") or {}
    return f"version {version['version']} failed to provision ({error.get('code')}: {error.get('message')})"


def _body_sha256(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def seed(project, out, agent, image, core):
    _check_core(core, image)
    name = agent["name"]
    intent = out / f"seed-{name}-intent.json"
    desired = definition(agent, image)
    expected = definition_sha256(desired)
    body = {"definition": desired, "metadata": {
                "fa_build": core, "fa_source": "stage-seed", METADATA_DEFINITION: expected},
            "description": agent["description"]}
    body_hash = _body_sha256(body)
    legacy = {**body, "metadata": {"fa_build": core, "fa_source": "stage-seed"}}
    hashes = {body_hash, _body_sha256(legacy)}
    intents = [json.loads(path.read_text(encoding="utf-8"))
               for path in (intent, *out.glob(f"seed-{name}-after-*-intent.json")) if path.exists()]
    may_create = bool(intents)
    intent_value = {"at": _now(), "agent": name, "core": core, "image": image, "automatic_retry": False,
                    "definition_sha256": expected, "body_sha256": body_hash}
    if not intents:
        versions = _versions(project, name)
        if _of_definition(versions, core, expected):
            raise SystemExit(f"{name}: this exact definition already exists; read it back without another create")
        intents.append({**intent_value, "after_version": _latest(versions)})
        _write_x(intent, intents[-1])
        _create(project, name, body)
    for _ in range(120):
        versions = _versions(project, name)
        same_body = any(item.get("body_sha256") in hashes for item in intents)
        ours = sorted(_of_definition(versions, core, expected), key=lambda item: int(item["version"]))
        observed = []
        for version in ours:
            # The listed status can turn active minutes before GET does; only GET decides (behavior_agent_versions._ready).
            item = project.agents.get_version(name, version["version"]).as_dict()
            if item.get("status") in {"active", "failed"}:
                if not isinstance(item.get("definition"), dict) or not definition_matches(item["definition"], expected):
                    raise SystemExit(f"{name}: the exact seed definition did not read back")
                if item["status"] == "active" and same_body:
                    return item
            observed.append(item)
        ours_failed = all(item.get("status") == "failed" for item in observed)
        all_failed = bool(versions) and ours_failed and all(
            project.agents.get_version(name, item["version"]).as_dict().get("status") == "failed"
            for item in versions if item not in ours)
        last = _latest(versions)
        pending = any(_pending(item, versions) for item in intents)
        if all_failed and not pending:
            if may_create:
                print(f"{name}: version {last} failed to provision; creating the next version. {LIKELY_CAUSE}", flush=True)
                intents.append({**intent_value, "after_version": last})
                _write_x(out / f"seed-{name}-after-{last}-intent.json", intents[-1])
                # Its own fa_source: on dev, one definition with different metadata made two
                # versions; an identical body is untested.
                _create(project, name, {**body, "metadata": {**body["metadata"],
                                                             "fa_source": f"stage-seed-after-{last}"}})
            elif observed:
                return observed[-1]
        elif not same_body:
            raise SystemExit(f"{name}: original seed intent differs; do not replace it or repeat the create")
        elif observed and ours_failed and not all_failed:
            raise SystemExit(f"{name}: {_failure(observed[-1])}, but this agent has another version that is not failed; "
                             "no next version was created")
        may_create = False  # a version that fails during this run is reported, not retried in the same run
        time.sleep(5)
    raise SystemExit(f"{name}: version not settled; read back later (rerun), do not create again. {LIKELY_CAUSE}")


def patch_endpoint(client, headers, out, name):
    url = f"{STAGE['project_endpoint']}/agents/{name}"
    current = (client.get(url, params={"api-version": "v1"}, headers=headers).raise_for_status().json()
               .get("agent_endpoint") or {}).get("protocol_configuration") or {}
    if all(key in current for key in ENDPOINT_KEYS):
        return {"agent": name, "endpoint": "already", "protocol_configuration": sorted(current)}
    intent = out / f"endpoint-{name}-intent.json"
    if intent.exists():
        return {"agent": name, "endpoint": "intent-exists-read-only", "protocol_configuration": sorted(current)}
    new = {**current, **{key: current.get(key, {}) for key in ENDPOINT_KEYS}}
    body = {"agent_endpoint": {"protocol_configuration": new}}
    _write_x(intent, {"at": _now(), "agent": name, "body": body, "automatic_retry": False})
    try:
        response = client.patch(url, params={"api-version": "v1"}, content=json.dumps(body),
                                headers={**headers, "Content-Type": "application/merge-patch+json"})
        status = response.status_code
    except httpx.HTTPError as error:
        status = f"unknown:{type(error).__name__}"
    after = client.get(url, params={"api-version": "v1"}, headers=headers)
    configuration = (after.json().get("agent_endpoint") or {}).get("protocol_configuration") if after.status_code == 200 else None
    return {"agent": name, "endpoint_patch": status, "protocol_configuration": sorted(configuration or {})}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", help="environment profile; required unless FA_DEPLOY_CONFIG is set")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--core", required=True, help="64-hex code_sha256() printed by the matching API/Hosted image")
    args = parser.parse_args()
    global STAGE
    STAGE = load_config(args.config, require_runtime=False)
    _check_core(args.core, args.image)
    if not args.image.startswith(STAGE["registry"] + "/fa-behavior-assistant-desktop@sha256:"):
        raise SystemExit("image must be the selected registry's desktop image by digest")
    args.out.mkdir(parents=True, exist_ok=True)
    results = []
    with AzureCliCredential(subscription=STAGE["subscription_id"], process_timeout=30) as credential:
        with AIProjectClient(endpoint=STAGE["project_endpoint"], credential=credential, allow_preview=True,
                             retry_total=0, logging_enable=False) as project:
            for agent in STAGE["agents"]:
                version = seed(project, args.out, agent, args.image, args.core)
                results.append({"agent": agent["name"], "version": version["version"], "status": version["status"],
                                "agent_guid": version.get("agent_guid"),
                                "principal_id": (version.get("instance_identity") or {}).get("principal_id"),
                                **({"message": f"{_failure(version)}. {LIKELY_CAUSE}. Fix the cause and rerun: that "
                                               "creates the next version, and nothing needs deleting"}
                                   if version["status"] == "failed" else {})})
        token = credential.get_token("https://ai.azure.com/.default").token
        with httpx.Client(timeout=60, trust_env=False, follow_redirects=False) as client:
            headers = {"Authorization": "Bearer " + token}
            # A PATCH is never resent, so an agent without an active version keeps its one PATCH for a later run.
            for name in [item["agent"] for item in results if item["status"] == "active"]:
                results.append(patch_endpoint(client, headers, args.out, name))
        del token
    (args.out / "seed-result.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    for result in results:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
