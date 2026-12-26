"""ADR-0009 phase 3b: the pre-deploy compatibility gate and the version/image retention rule.

The gate runs from the **new** API image before that image serves anything (deploy/stage/ci_deploy.py ``gate``, in
the sync job, so it uses the API identity's Table and Foundry access). ``SUPPORTED_STATE_PROFILES`` imported here is
therefore exactly the new API's supported set. Its verdict reads two things only: every binding row of the Team (the Table)
and the version definitions those rows name (``get_version``). It never lists, reads, invokes, wakes or stops a
session, and it writes nothing. For the operator only (ADR-0009 4d, Neal 2026-10-20), it also lists the project
vetoes in the same Table (``DEPLOY_VERSION_VETOED``: consider moving the selector back); they never refuse a deploy.

M1 (expand/contract): the API may stop speaking an old wire only when no binding row still records an old profile.
So a row is refused when its recorded profile, or the profile its recorded actual version's definition declares, is
outside the new API's set. A served Agent without a row is reported (``unclaimed``), not refused: there is no
recorded profile to check (ADR §7). The gate refuses a deploy **only when armed** (ADR §7: it is connected after the v1->v2
migration, otherwise the first v2 deploy is always blocked); unarmed it reports what it would refuse and passes.

Retention (ADR §7 "保留舊版本"): the versions a row references (the current SID's creation and recorded versions and
the previous SID's version) and their images are never deleted nor swept; ``retention_candidates`` is the guard any
cleanup list goes through. SDK-independent, so the API can import it.
"""

from __future__ import annotations

import argparse
import json
import logging
from typing import Callable, Iterable

from .errors import Problem
from .native_binding import SUPPORTED_STATE_PROFILES, NativeBindingRow, NativeBindingStore
from .native_responses_wire import NATIVE_V3_PROFILE
from .native_version_veto import NativeVersionVetoStore
from .sdk_pin import KNOWN_RELEASES, READS_ENV, RELEASE_ENV, RELEASES_BEFORE_READS, UNDECLARED_RELEASE

# v2: the report also lists the project vetoes (``vetoed_versions``).
GATE_SCHEMA = "fa-deploy-compat-gate-v2"
log = logging.getLogger(__name__)


def definition_profile(definition) -> str | None:
    """The native state profile a Hosted definition enables (``FA_NATIVE_TURNS``), None when it enables none."""
    environment = definition.get("environment_variables") if isinstance(definition, dict) else None
    value = environment.get("FA_NATIVE_TURNS") if isinstance(environment, dict) else None
    return value if isinstance(value, str) else None


# Every v3 image published before the definition declared its pair (stage releases 40-43) runs this one; fixed here so
# a later pin never relabels them.
_UNDECLARED_RELEASES = {NATIVE_V3_PROFILE: UNDECLARED_RELEASE}


def definition_release(definition) -> tuple[str, str] | None:
    """ADR-0009 §3 (c): the (sdk, runtime) pair a Hosted definition's image runs (``RELEASE_ENV``, else the pair every
    undeclared v3 image ran); None when it says neither."""
    environment = definition.get("environment_variables") if isinstance(definition, dict) else None
    value = environment.get(RELEASE_ENV) if isinstance(environment, dict) else None
    if isinstance(value, str):
        sdk, _, runtime = value.partition("/")
        return sdk, runtime
    return _UNDECLARED_RELEASES.get(definition_profile(definition))


def definition_reads(definition) -> frozenset | None:
    """Every pair whose saved state a Hosted definition's image reads (``READS_ENV`` for this image, or
    ``RELEASES_BEFORE_READS`` for a version published by a build before it); None when it names no pair at all."""
    environment = definition.get("environment_variables") if isinstance(definition, dict) else None
    value = environment.get(READS_ENV) if isinstance(environment, dict) else None
    image, _, pairs = value.rpartition("=") if isinstance(value, str) else ("", "", "")
    if image and image == definition_image(definition):  # another image's: copied by a build that does not know it
        return frozenset(tuple(pair.split("/")) for pair in pairs.split(","))
    release = definition_release(definition)
    if release in RELEASES_BEFORE_READS:
        return frozenset(RELEASES_BEFORE_READS[:RELEASES_BEFORE_READS.index(release) + 1])
    return None if release is None else frozenset({release})


def reads_all(releases, reads=KNOWN_RELEASES) -> bool:
    """The one compatibility rule (ADR-0009 §3 (c)): a build that reads ``reads`` (this one, unless given) can take
    over state the ``releases`` images wrote. None claims nothing."""
    return all(release is None or tuple(release) in reads for release in releases)


def definition_image(definition) -> str | None:
    """The container image a Hosted definition runs (the field ``image_source`` replaces)."""
    if not isinstance(definition, dict):
        return None
    container = definition.get("container_configuration")
    value = container.get("image") if isinstance(container, dict) else definition.get("image")
    return value if isinstance(value, str) and value else None


def referenced_versions(row: NativeBindingRow) -> tuple[str, ...]:
    """ADR §7: the current SID's versions (created, first drift and recorded actual) and the previous SID's version.
    Their images stay: the platform may still start them."""
    versions = [row.created_agent_version, row.notice_to_version or row.created_agent_version, row.observed.agent_version]
    if row.previous_sessions and row.previous_sessions[-1].agent_version is not None:
        versions.append(row.previous_sessions[-1].agent_version)
    return tuple(dict.fromkeys(versions))


def saving_versions(row: NativeBindingRow) -> tuple[str, ...]:
    """Every version the row names that wrote this Agent's state, earlier SIDs' included: what a target must read.
    Their definitions say with which pair, so none may be deleted while the row names it."""
    # shortcut: a third in-place drift of one SID can hide a version; keep the written pairs on the row (a new field)
    # if that ever happens.
    return tuple(dict.fromkeys((*referenced_versions(row), *(
        item.agent_version for item in row.previous_sessions if item.agent_version is not None))))


class _Unread(str):
    """A definition read that failed, kept as its error code."""


def evaluate(agents: Iterable, rows: Callable[[], Iterable[NativeBindingRow]],
             read_definition: Callable[[object, str], dict], *, armed: bool,
             supported: frozenset[str] = SUPPORTED_STATE_PROFILES, retired: Iterable[str] = (),
             vetoes: Callable[[], Iterable] = tuple, known=KNOWN_RELEASES) -> dict:
    """The gate's report. ``agents`` are the served targets (``agent_id``, ``agent_name``, ``project_endpoint``);
    ``rows()`` reads every binding row; ``read_definition(target, version)`` returns the version's
    definition; ``retired`` are tombstoned Agent IDs, whose rows no turn reaches; ``vetoes()`` reads
    every project veto (ADR-0009 4d), listed for the operator and never a refusal. No other I/O. ``known``: what
    the new build reads; the API and the image of one deploy are the same build, so ADR-0009 §3 (c) is one check here."""
    agents = list(agents)
    by_id = {target.agent_id: target for target in agents}
    retired = frozenset(retired)
    report = {"gate": GATE_SCHEMA, "armed": armed, "supported": sorted(supported), "agents": [],
              "unserved_rows": [], "retired_rows": [], "unclaimed": [], "refused": [],
              "protected": {"versions": [], "images": []}, "vetoed_versions": []}
    try:
        report["vetoed_versions"] = [{"agent_name": item.agent_name, "version": item.agent_version,
                                      "vetoed_at": item.vetoed_at} for item in vetoes()]
    except Exception as error:  # an operator hint only: reported, never a refusal
        code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
        report["vetoed_versions_unread"] = code
    try:
        found = {row.agent_id: row for row in rows()}
    except Exception as error:  # an unreadable Table proves nothing: refused when armed
        code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
        report["refused"].append({"agent_id": None, "reason": "rows_unread", "code": code})
        return _decide(report, armed)
    definitions = {}

    def definition(target, version):
        key = (target.agent_id, version)
        if key not in definitions:
            try:
                definitions[key] = read_definition(target, version)
            except Exception as error:  # unread is reported, and refused when it decides compatibility
                code = error.body["error"]["code"] if isinstance(error, Problem) else type(error).__name__
                definitions[key] = _Unread(code)
        return definitions[key]

    for target in agents:
        row = found.get(target.agent_id)
        entry = {"agent_id": target.agent_id, "agent_name": target.agent_name}
        if row is None:
            # Reported, never refused: ADR §7 checks the profiles binding rows record, and a row-less Agent records
            # none (a newly onboarded Agent, or one no API has observed since phase 1). Its first observation claims
            # the row with the profile its version declares (``NativeBindingStore.claim``, 2d-i). Whether its session is the gen-0
            # SID the selected version derives cannot be told without ``get_session``, which the gate never calls
            # (``native_session_id`` also derives a version-less SID); the 2d-ii gate list claims or retires these
            # Agents before arming (ADR-0009 M1).
            entry["verdict"] = "unclaimed"
            report["agents"].append(entry)
            report["unclaimed"].append(target.agent_id)
            continue
        version = row.observed.agent_version
        current = definition(target, version)
        declared = None if isinstance(current, _Unread) else definition_profile(current)
        entry.update(hosted_session_id=row.hosted_session_id, version=version, row_profile=row.state_profile,
                     definition_profile=declared)
        if row.state_profile not in supported:
            entry["verdict"] = "row_profile_unsupported"
        elif isinstance(current, _Unread):
            entry.update(verdict="definition_unread", code=str(current))
        elif declared not in supported:
            entry["verdict"] = "definition_profile_unsupported"
        else:
            wrote = [definition(target, item) for item in saving_versions(row)]
            unread = next((item for item in wrote if isinstance(item, _Unread)), None)
            if unread is not None:
                entry.update(verdict="definition_unread", code=str(unread))
            else:
                entry["verdict"] = ("compatible" if reads_all(map(definition_release, wrote), known)
                                    else "definition_release_unknown")
        report["agents"].append(entry)
        if entry["verdict"] != "compatible":
            report["refused"].append({"agent_id": target.agent_id, "reason": entry["verdict"]})
        for saving in saving_versions(row):
            report["protected"]["versions"].append(
                {"agent_id": target.agent_id, "agent_name": target.agent_name, "version": saving})
        for referenced in referenced_versions(row):
            image = definition_image(definition(target, referenced))
            if image is not None and image not in report["protected"]["images"]:
                report["protected"]["images"].append(image)
    for agent_id, row in sorted(found.items()):
        if agent_id in by_id:
            continue
        if agent_id in retired:
            # A retired Agent is never invoked again, so its recorded profile cannot block a deploy; its versions
            # stay protected here (removing them is the separate, approved retire --delete-foundry step).
            report["retired_rows"].append({"agent_id": agent_id, "row_profile": row.state_profile})
            for saving in saving_versions(row):
                report["protected"]["versions"].append({"agent_id": agent_id, "agent_name": None, "version": saving})
            continue
        # A row of an Agent this API no longer serves: no turn reaches its session, so only its recorded profile
        # is checked; its versions stay protected (their definitions are not readable without a served target).
        report["unserved_rows"].append({"agent_id": agent_id, "row_profile": row.state_profile})
        if row.state_profile not in supported:
            report["refused"].append({"agent_id": agent_id, "reason": "row_profile_unsupported"})
        for saving in saving_versions(row):
            report["protected"]["versions"].append({"agent_id": agent_id, "agent_name": None, "version": saving})
    return _decide(report, armed)


def _decide(report, armed):
    if not report["refused"]:
        report["decision"] = "pass"
    elif not armed:
        report["decision"] = "observe"
    else:
        report["decision"] = "refuse"
    return report


def _digest(reference: str) -> str:
    """A digest reference names one manifest whatever registry path or tag spells it."""
    return reference.rsplit("@", 1)[-1] if "@sha256:" in reference else reference


def retention_candidates(candidates: Iterable, protected: dict) -> tuple[list, list]:
    """(deletable, kept): the guard every version or image cleanup list goes through (ADR §7). ``candidates`` are
    ``{"agent_name", "version"}`` items or image references; anything a binding row references is kept. Deleting
    what remains still needs its own approval."""
    versions = {(item["agent_name"], item["version"]) for item in protected["versions"]}
    agent_ids = {(item["agent_id"], item["version"]) for item in protected["versions"]}
    images = set(protected["images"])
    deletable, kept = [], []
    for item in candidates:
        if isinstance(item, str):
            held = item in images or _digest(item) in {_digest(image) for image in images}
        else:
            held = ((item.get("agent_name"), item.get("version")) in versions
                    or (item.get("agent_id"), item.get("version")) in agent_ids)
        (kept if held else deletable).append(item)
    return deletable, kept


def deploy_binding_store(composition) -> NativeBindingStore:
    """The Team's binding store without ``installation()`` (which starts workers): the same partition the API's
    ``binding_store`` uses, since the configuration binds every Team binding to the identity's Team."""
    from .storage import TableRepository
    config = composition.config
    store = NativeBindingStore(TableRepository(composition.clients[0]), tenant_id=str(config.identity.tenant_id),
                               team_id=config.identity.team_id)
    if store.partition_key == config.table.scope.partition_key:
        raise Problem(503, "NATIVE_BINDING_UNAVAILABLE", "binding rows cannot share the legacy authority inventory")
    return store


def run_gate(composition, foundry_for, *, armed: bool) -> dict:
    from .behavior_agent_versions import _agents
    from .behavior_team_registry import retired_agent_ids
    _, agents = _agents(composition)
    retired = retired_agent_ids(composition.runtime.store, composition.config)
    store = deploy_binding_store(composition)

    listed = {}

    def read_definition(target, version):
        # One listing per Agent, not one read per version: a row names up to 64 earlier sessions, and an armed gate
        # that runs out of its three minutes refuses the deploy.
        if target.agent_id not in listed:
            listed[target.agent_id] = {item.get("version"): item.get("definition") for item in
                                       foundry_for(target.project_endpoint).list_versions(target.agent_name)}
        if version not in listed[target.agent_id]:
            raise Problem(503, "AGENT_VERSION_UNREADABLE", "the version definition could not be read")
        return listed[target.agent_id][version]

    return evaluate([target for target, _ in agents], store.rows, read_definition, armed=armed,
                    retired=retired, vetoes=NativeVersionVetoStore(store.repository).rows)


def main(argv=None):
    from .behavior_server import build_server
    from .behavior_server_config import load_configuration
    parser = argparse.ArgumentParser(prog="deploy-compat-gate", description=(
        "Read every binding row and the version definitions they name; refuse (exit 1) when armed and a recorded "
        "profile is not supported by this image. Never calls a session."))
    parser.add_argument("--config", required=True)
    parser.add_argument("--armed", action="store_true")
    args = parser.parse_args(argv)
    try:
        with build_server(load_configuration(args.config)) as composition:
            report = run_gate(composition, composition.hosted_versions._foundry_for, armed=args.armed)
    except Problem as error:
        report = _decide({"gate": GATE_SCHEMA, "armed": args.armed, "refused": [
            {"agent_id": None, "reason": "gate_unavailable", "code": error.body["error"]["code"]}]},
            args.armed)
    except (ValueError, OSError):
        report = _decide({"gate": GATE_SCHEMA, "armed": args.armed, "refused": [
            {"agent_id": None, "reason": "gate_unavailable", "code": "DEPLOY_GATE_CONFIGURATION_INVALID"}]},
            args.armed)
    line = json.dumps(report, sort_keys=True, ensure_ascii=False)
    (log.warning if report["decision"] == "refuse" else log.info)("DEPLOY_COMPAT_GATE %s", line)
    print(f"DEPLOY_COMPAT_GATE {line}")
    for item in report.get("vetoed_versions", ()):
        hint = (f"DEPLOY_VERSION_VETOED agent={item['agent_name']} version={item['version']} "
                f"vetoed_at={item['vetoed_at']} suggest=selector_rollback: consider moving the selector back")
        log.warning(hint)
        print(hint)
    return 1 if report["decision"] == "refuse" else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
