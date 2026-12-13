"""ADR-0024: the owner imports a Team toolbox skill pack as one draft, approves it once, and Agents read its files."""

from __future__ import annotations

import copy
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import A, TENANT, FakeMemory, InMemoryRepository
from shared_context.behavior_api import _install_error_handlers
from shared_context.behavior_auth import BehaviorAuthSettings, BehaviorJwtVerifier
from shared_context.errors import Problem
from shared_context.m3_artifacts import ArtifactService
from shared_context.m3_auth import ApprovalSettings
from shared_context.m3_models import skill_pack_sha256
from shared_context.m3_skills import ApprovedSkillSource
from shared_context.m3_store import InMemoryArtifactStore
from shared_context.service import ContextService
from shared_context.storage import serialize
from shared_context.team_mcp import TeamMcpService
from shared_context.team_mcp_wire import team_toolbox_name
from shared_context.team_skills_api import PREFIX, install_team_skills_routes
from test_m3_auth import CLIENT_ID, HUMAN_OID, jwk_client, signing_key, token  # noqa: F401
from test_team_skills_api import decision_body
from test_team_toolbox_skills import FakeSkills, FakeToolboxes, archive, client_for, tree

SKILL = "azure-diagnostics"
TOOLBOX = team_toolbox_name(A.team)
NESTED = "troubleshooting/compute/references/cannot-connect-to-vm.md"


def files_with_nested():
    files = tree(SKILL)
    files.setdefault(NESTED, b"# Cannot connect\n\nCheck the NSG.\n")
    return files


def digest(files):
    return skill_pack_sha256([(path, len(data), hashlib.sha256(data).hexdigest()) for path, data in files.items()])


@pytest.fixture
def toolbox_import(auth, jwk_client, signing_key, monkeypatch):  # noqa: F811
    context = ContextService(InMemoryRepository(), FakeMemory(), auth)
    service = ArtifactService(context, InMemoryArtifactStore(TENANT), ApprovalSettings(HUMAN_OID, CLIENT_ID, A.team))
    verifier = BehaviorJwtVerifier(auth, BehaviorAuthSettings(HUMAN_OID, CLIENT_ID, A.team), jwk_client)
    files = files_with_nested()
    skills = FakeSkills({(SKILL, "1"): archive(files), ("one-file", "1"): archive({"SKILL.md": "# One\n"})},
                        {SKILL: "1", "one-file": "1"})
    toolboxes = FakeToolboxes([{"type": "skill_reference", "name": SKILL, "version": "1"},
                               {"type": "skill_reference", "name": "one-file"}])
    foundry = client_for(monkeypatch, toolboxes, skills)
    runtime = SimpleNamespace(team_mcp=TeamMcpService(verifier, foundry_factory=lambda: foundry, single_team=True))
    composition = SimpleNamespace(verifier=verifier, runtime=runtime,
                                  assistant=SimpleNamespace(authority=SimpleNamespace(artifacts=service)))
    app = FastAPI()
    _install_error_handlers(app)
    install_team_skills_routes(app, composition)

    def headers(scopes="Behavior.Read Behavior.Approve"):
        return {"Authorization": "Bearer " + token(signing_key, {"oid": HUMAN_OID, "scp": scopes}),
                "Content-Type": "application/json"}

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, service=service, headers=headers, files=files, skills=skills,
                              toolboxes=toolboxes, composition=composition, blobs=service.store)


def body(pack_sha256, *, name=SKILL, skill_version="1"):
    return {"schema_version": "fa-team-toolbox-skill-import-v1", "name": name, "skill_version": skill_version,
            "pack_sha256": pack_sha256}


def post(c, value, scopes="Behavior.Read Behavior.Approve"):
    return c.client.post(PREFIX + "/toolbox-imports", headers=c.headers(scopes), json=value)


def approve(c, entry, **changes):
    record = c.client.get(PREFIX + f"/skills/{entry['artifact_id']}", headers=c.headers())
    return c.client.post(PREFIX + f"/skills/{entry['artifact_id']}/decisions", headers={
        **c.headers(), "If-Match": record.headers["etag"]}, json={**decision_body(entry["latest_version"]), **changes})


def reviews(c):
    """Every review entry: a pack's resource rows share the artifact range, so its skill may be on a later page."""
    entries, after = [], None
    while True:
        page = c.client.get(PREFIX + "/reviews", headers=c.headers(), params={"after": after} if after else None).json()
        entries += page["entries"]
        after = page.get("next_after")
        if after is None:
            return entries


def code(response):
    return response.status_code, response.json()["error"]["code"]


def test_the_listed_pack_becomes_one_unapproved_draft_with_every_file(toolbox_import):
    c = toolbox_import
    created = post(c, body(digest(c.files)))
    assert created.status_code == 200, created.text
    entry = created.json()["entry"]
    assert created.json()["schema_version"] == "fa-team-toolbox-skill-import-result-v1"
    assert (entry["status"], entry["title"], entry["owner"]) == ("awaiting_decision", SKILL, "team-owner")
    assert entry["latest_version"]["skill_pack"] == {
        "schema_version": "fa-toolbox-skill-pack-v1", "toolbox": TOOLBOX, "skill": SKILL, "skill_version": "1",
        "pack_sha256": digest(c.files)}
    artifact, version_id = entry["artifact_id"], entry["latest_version"]["version_id"]

    content = c.client.get(PREFIX + f"/skills/{artifact}/versions/{version_id}/content", headers=c.headers())
    assert content.content == c.files["SKILL.md"]
    version = c.client.get(PREFIX + f"/skills/{artifact}/versions/{version_id}", headers=c.headers()).json()
    assert version["skill_purpose"]["description"] == "About " + SKILL
    assert [item["name"] for item in version["skill_resources"]["entries"]] == sorted(set(c.files) - {"SKILL.md"})
    nested = c.client.get(PREFIX + f"/skills/{artifact}/versions/{version_id}/resources/{NESTED}", headers=c.headers())
    assert nested.status_code == 200, nested.text
    assert nested.json()["text"].encode("utf-8") == c.files[NESTED]

    again = post(c, body(digest(c.files)))
    assert again.status_code == 200 and again.json()["entry"] == entry
    assert [item["artifact_id"] for item in reviews(c)] == [artifact]


def test_a_digest_other_than_foundrys_current_files_saves_nothing(toolbox_import):
    c = toolbox_import
    before = copy.deepcopy(c.service.repository.data)
    assert code(post(c, body("0" * 64))) == (409, "TEAM_TOOLBOX_SKILL_CHANGED")
    assert c.service.repository.data == before


@pytest.mark.parametrize(("name", "skill_version"), [("azure-resource-lookup", "1"), (SKILL, "2")])
def test_a_skill_version_the_team_toolbox_does_not_reference_is_refused(toolbox_import, name, skill_version):
    c = toolbox_import
    c.skills.bundles[(name, skill_version)] = archive(c.files)
    before = copy.deepcopy(c.service.repository.data)
    assert code(post(c, body(digest(c.files), name=name, skill_version=skill_version))) == (
        409, "TEAM_TOOLBOX_SKILL_NOT_ATTACHED")
    assert c.service.repository.data == before
    assert ("download_version", name, skill_version) not in c.skills.calls


def test_only_the_owner_with_approve_imports_and_a_one_file_skill_uses_the_form(toolbox_import):
    c = toolbox_import
    assert code(post(c, body(digest(c.files)), scopes="Behavior.Read")) == (403, "TEAM_SKILLS_OWNER_ONLY")
    one = {"SKILL.md": b"# One\n"}
    assert code(post(c, body(digest(one), name="one-file"))) == (422, "TEAM_TOOLBOX_SKILL_NOT_PACK")
    assert post(c, {**body(digest(c.files)), "extra": 1}).status_code == 422


def test_without_team_mcp_the_import_is_unavailable(toolbox_import):
    c = toolbox_import
    c.composition.runtime.team_mcp = None
    assert code(post(c, body(digest(c.files)))) == (503, "TEAM_TOOLBOX_SKILLS_UNAVAILABLE")


def test_one_approval_binds_the_version_and_digest_and_a_changed_file_is_a_separate_draft(toolbox_import):
    c = toolbox_import
    entry = post(c, body(digest(c.files))).json()["entry"]
    assert code(approve(c, entry, metadata_sha256="0" * 64))[0] == 409
    approved = approve(c, entry)
    assert approved.status_code == 200, approved.text

    catalog = ApprovedSkillSource(c.service).catalog(A, A.team, (entry["artifact_id"],),
                                                     schema_version="fa-approved-skill-catalog-v2")
    read = ApprovedSkillSource(c.service).read(A, A.team, (entry["artifact_id"],), catalog.entries[0],
                                               include_resources=True)
    assert read.text.encode("utf-8") == c.files["SKILL.md"] and len(read.resources.entries) == len(c.files) - 1

    changed = {**c.files, NESTED: c.files[NESTED] + b"\nAlso check the VM agent.\n"}
    c.skills.bundles[(SKILL, "2")] = archive(changed)
    c.toolboxes.skills[0] = {"type": "skill_reference", "name": SKILL, "version": "2"}
    second = post(c, body(digest(changed), skill_version="2"))
    assert second.status_code == 200, second.text
    assert second.json()["entry"]["artifact_id"] != entry["artifact_id"]
    assert second.json()["entry"]["status"] == "awaiting_decision"
    listed = {item["artifact_id"]: item["status"] for item in reviews(c)}
    assert listed[entry["artifact_id"]] == "effective"


def test_an_agent_reads_a_pack_file_by_its_relative_path_and_a_tampered_blob_is_refused(toolbox_import):
    c = toolbox_import
    entry = post(c, body(digest(c.files))).json()["entry"]
    assert approve(c, entry).status_code == 200
    artifact, version_id = entry["artifact_id"], entry["latest_version"]["version_id"]
    read = c.service.skill_resource(A, A.team, artifact, version_id, NESTED)
    assert read.text.encode("utf-8") == c.files[NESTED] and read.resource.name == NESTED

    with patch.object(c.blobs, "read", return_value=c.files[NESTED] + b"tampered"):
        with pytest.raises(Problem) as refused:
            c.service.skill_resource(A, A.team, artifact, version_id, NESTED)
    assert refused.value.body["error"]["code"] == "M3_FILE_INTEGRITY"


def test_a_64_file_pack_with_the_longest_paths_fits_one_table_row(toolbox_import):
    c = toolbox_import
    segment = "s" * 31
    files = {"SKILL.md": b"# Wide\n"}
    for index in range(64):
        path = "/".join([segment] * 7 + [f"{index:02}" + "f" * 27 + ".md"])
        assert len(path) == 256
        files[path] = f"file {index}\n".encode()
    c.skills.bundles[(SKILL, "1")] = archive(files)
    entry = post(c, body(digest(files))).json()["entry"]
    record = c.service.get(A, A.team, entry["artifact_id"])
    assert len(record.payload["versions"][0]["skill_resources"]["entries"]) == 64
    serialize(record.payload)
