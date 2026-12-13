"""Offline tests for importing Team toolbox skills (ADR-0014): zip parsing, draft-equivalent checks, the SDK read."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import struct
import zipfile
import zlib

import pytest
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError

from shared_context.m3_models import skill_pack_sha256
from shared_context.team_mcp import TeamMcpFoundryClient, TeamMcpFoundryError
from shared_context.team_skill_draft_wire import OwnerSkillDraftInput
from shared_context.team_toolbox_skills import (
    MAX_SKILL_ZIP_BYTES, MAX_TOOLBOX_SKILLS, TeamToolboxSkill, TeamToolboxSkills, ToolboxPackSummary, toolbox_skill,
)

NAME = "state-change-authorization"
BODY = f"---\nname: {NAME}\ndescription: Decide whether a change is authorized.\n---\n\n# Authorization\n\n- Check.\n"


def not_found():
    error = ResourceNotFoundError("missing")
    error.status_code = 404
    return error


def archive(files: dict[str, str | bytes]) -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path, content in files.items():
            bundle.writestr(path, content)
    return raw.getvalue()


def corrupt_member() -> bytes:
    data = bytearray(archive({"SKILL.md": BODY * 20}))
    start = 30 + len("SKILL.md")  # the member's deflate data follows its local header
    data[start:start + 4] = b"\xff\xff\xff\xff"
    return bytes(data)


def encrypted_member() -> bytes:
    data = bytearray(archive({"SKILL.md": BODY}))
    data[6] |= 1
    data[data.index(b"PK\x01\x02") + 8] |= 1
    return bytes(data)


@pytest.mark.parametrize("path",["SKILL.md", f"{NAME}/SKILL.md"])
def test_a_single_skill_md_is_importable_and_the_owner_draft_accepts_it_as_is(path):
    skill = toolbox_skill(NAME, "1", "Decide whether a change is authorized.", archive({path: BODY}))
    assert skill.refusal is None and skill.body == BODY
    assert skill.sha256 == hashlib.sha256(BODY.encode("utf-8")).hexdigest()
    OwnerSkillDraftInput.model_validate({"schema_version": "fa-team-owner-skill-draft-v1", "title": skill.name,
                                         "arguments": {"purpose": skill.description, "body": skill.body}})


@pytest.mark.parametrize(("name", "description", "bundle", "refusal"), [
    (NAME, "ok", None, "too_large"),
    (NAME, "ok", archive({"SKILL.md": BODY, "scripts/run.py": "print(1)"}), "script_file"),
    (NAME, "ok", archive({"README.md": BODY}), "no_skill_md"),
    (NAME, "ok", archive({"other/SKILL.md": BODY}), "no_skill_md"),
    (NAME, "ok", archive({"SKILL.md": "x" * 8193}), "too_large"),
    (NAME, "ok", b"not a zip", "unavailable"),
    (NAME, "ok", corrupt_member(), "unavailable"),
    (NAME, "ok", encrypted_member(), "unavailable"),
    (NAME, "ok", archive({"SKILL.md": b"\xff\xfe"}), "invalid_body"),
    (NAME, "ok", archive({"SKILL.md": "﻿" + BODY}), "invalid_body"),
    (NAME, "ok", archive({"SKILL.md": BODY.replace("Check", "Ch​eck")}), "invalid_body"),
    (NAME, "x" * 513, archive({"SKILL.md": BODY}), "invalid_purpose"),
    (NAME, None, archive({"SKILL.md": BODY}), "invalid_purpose"),
    ("n" * 65, "ok", archive({"SKILL.md": BODY}), "invalid_name"),
])
def test_anything_the_owner_draft_would_refuse_is_marked_not_importable(name, description, bundle, refusal):
    skill = toolbox_skill(name, "1", description, bundle)
    assert (skill.refusal, skill.body, skill.sha256) == (refusal, None, None)


class FakeSkills:
    def __init__(self, bundles, defaults):
        self.bundles, self.defaults, self.calls = bundles, defaults, []

    def get(self, name):
        self.calls.append(("get", name))
        if name not in self.defaults:
            raise not_found()
        return {"name": name, "default_version": self.defaults[name]}

    def get_version(self, name, version):
        self.calls.append(("get_version", name, version))
        if (name, version) not in self.bundles:
            raise not_found()
        return {"name": name, "version": version, "description": "About " + name}

    def download_version(self, name, version):
        self.calls.append(("download_version", name, version))
        data = self.bundles[(name, version)]
        return iter(data[index:index + 1024] for index in range(0, len(data), 1024))


class FakeToolboxes:
    def __init__(self, skills, default="6"):
        self.skills, self.default = skills, default

    def get(self, name):
        return {"name": name, "default_version": self.default}

    def get_version(self, name, version):
        assert version == self.default
        return {"version": version, "tools": [], "skills": self.skills}


def client_for(monkeypatch, toolboxes, skills):
    import azure.ai.projects as projects

    class FakeProject:
        def __init__(self, **kwargs):
            self.toolboxes, self.beta = toolboxes, type("Beta", (), {"skills": skills})()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(projects, "AIProjectClient", FakeProject)
    return TeamMcpFoundryClient("https://project.test", object())


def test_the_default_version_skills_are_read_pinned_or_at_the_skill_default(monkeypatch):
    skills = FakeSkills({("pinned", "3"): archive({"SKILL.md": "# Pinned\n"}),
                         ("follows", "2"): archive({"SKILL.md": "# Follows\n"}),
                         ("huge", "1"): b"x" * (MAX_SKILL_ZIP_BYTES + 1)},
                        {"follows": "2", "huge": "1", "empty": None})
    references = [{"type": "skill_reference", "name": "pinned", "version": "3"},
                  {"type": "skill_reference", "name": "follows"},
                  {"type": "inline", "content": "x"},
                  {"type": "skill_reference", "name": "gone"},
                  {"type": "skill_reference", "name": "empty"},
                  {"type": "skill_reference", "name": "huge"}]
    default, found, omitted = client_for(monkeypatch, FakeToolboxes(references), skills).toolbox_skills("fa-team-t")
    assert (default, omitted) == ("6", 0)
    assert [(item.name, item.skill_version, item.refusal) for item in found] == [
        ("pinned", "3", None), ("follows", "2", None), ("inline", None, "unsupported_type"),
        ("gone", None, "unavailable"), ("empty", None, "unavailable"), ("huge", "1", "too_large")]
    assert found[1].description == "About follows" and found[1].body == "# Follows\n"
    assert ("get", "pinned") not in skills.calls


def test_more_references_than_the_page_shows_are_counted_and_not_read(monkeypatch):
    references = [{"type": "skill_reference", "name": f"s{index}"} for index in range(MAX_TOOLBOX_SKILLS + 3)]
    skills = FakeSkills({}, {})
    _, found, omitted = client_for(monkeypatch, FakeToolboxes(references), skills).toolbox_skills("fa-team-t")
    assert len(found) == MAX_TOOLBOX_SKILLS and omitted == 3
    assert {call[1] for call in skills.calls} == {f"s{index}" for index in range(MAX_TOOLBOX_SKILLS)}


def test_no_toolbox_or_no_default_lists_nothing_and_a_server_error_is_not_a_refusal(monkeypatch):
    class Missing(FakeToolboxes):
        def get(self, name):
            raise not_found()

    assert client_for(monkeypatch, Missing([]), FakeSkills({}, {})).toolbox_skills("t") == (None, [], 0)
    assert client_for(monkeypatch, FakeToolboxes([], default=None), FakeSkills({}, {})).toolbox_skills("t") == (
        None, [], 0)

    class Failing(FakeSkills):
        def get(self, name):
            raise HttpResponseError("down")

    with pytest.raises(TeamMcpFoundryError):
        client_for(monkeypatch, FakeToolboxes([{"type": "skill_reference", "name": "a"}]),
                   Failing({}, {})).toolbox_skills("t")


def test_an_importable_skill_always_carries_its_body_and_hash():
    with pytest.raises(ValueError):
        TeamToolboxSkill(name="a", body="# A\n")
    with pytest.raises(ValueError):
        TeamToolboxSkill(name="a", refusal="too_large", body="# A\n", sha256="a" * 64)


DIAGNOSTICS_DESCRIPTION = (
    "Debug Azure production issues using AppLens, Azure Monitor, resource health, and safe triage. "
    "WHEN: debug production issues, troubleshoot app service, can't connect to VM.")


def tree(skill: str) -> dict[str, bytes]:
    """A synthetic tree shaped like the uploaded official skill: SKILL.md and nested references."""
    return {"SKILL.md": f"---\nname: {skill}\n---\n\n# {skill}\n".encode(),
            "references/kql-queries.md": b"# KQL\n\nAzureActivity | take 10\n",
            "troubleshooting/compute/references/cannot-connect-to-vm.md": b"# Cannot connect\n\nCheck the NSG.\n"}


def listed(files, name="azure-diagnostics", description=DIAGNOSTICS_DESCRIPTION):
    return toolbox_skill(name, "1", description, archive(files))


@pytest.mark.parametrize("prefix", ["", "azure-diagnostics/"])
def test_a_multi_file_skill_is_listed_as_a_pack_with_its_digest_and_no_bodies(prefix):
    files = tree("azure-diagnostics")
    skill = listed({prefix + path: data for path, data in files.items()})
    assert skill.refusal is None and skill.body is None and skill.sha256 is None
    assert skill.description == "Debug Azure production issues using AppLens, Azure Monitor, resource health, and safe triage."
    assert (skill.pack.file_count, skill.pack.total_bytes) == (len(files), sum(len(data) for data in files.values()))
    expected = skill_pack_sha256([(path, len(data), hashlib.sha256(data).hexdigest()) for path, data in files.items()])
    assert skill.pack.pack_sha256 == expected
    dumped = skill.model_dump_json()
    assert json.loads(dumped)["body"] is None and files["SKILL.md"].decode()[:40] not in dumped


def test_one_changed_byte_changes_the_pack_digest():
    files = tree("azure-diagnostics")
    changed = {**files, "SKILL.md": files["SKILL.md"] + b"\n"}
    assert listed(files).pack.pack_sha256 != listed(changed).pack.pack_sha256


def test_the_official_resource_lookup_description_is_cut_before_its_trigger_list():
    description = ('List, find, and show Azure resources across subscriptions or resource groups. Handles prompts like '
                   '"list my VMs". USE FOR: list websites, resource inventory. DO NOT USE FOR: deploying.')
    skill = listed(tree("azure-resource-lookup"), "azure-resource-lookup", description)
    assert skill.description == ('List, find, and show Azure resources across subscriptions or resource groups. '
                                 'Handles prompts like "list my VMs".')


@pytest.mark.parametrize("path", [
    "scripts/aks-baseline.sh", "SCRIPTS/notes.md", "hooks/pre.md", "references/Hooks/x.md", "tool.ps1", "a/b.psm1",
    "run.py", "x.js", "x.mjs", "x.cjs", "x.ts", "x.bat", "x.cmd", "x.exe", "x.dll", "lib/x.so",
])
def test_scripts_hooks_and_executables_refuse_the_whole_skill(path):
    assert listed({"SKILL.md": BODY, "references/a.md": "# A\n", path: "echo 1\n"}).refusal == "script_file"


@pytest.mark.parametrize("path", ["image.png", "data.yaml", "README", "x.html"])
def test_other_file_types_refuse_the_whole_skill(path):
    assert listed({"SKILL.md": BODY, path: "x\n"}).refusal == "unsupported_file"


@pytest.mark.parametrize("path", [
    "../escape.md", "/abs.md", "a\\b.md", "a/../b.md", "a/./b.md", "a//b.md", ".hidden/a.md", "a/.b.md",
    "/".join("abcdefghi") + ".md", "a" * 200 + "/" + "b" * 60 + ".md",
])
def test_unsafe_paths_refuse_the_whole_skill(path):
    assert listed({"SKILL.md": BODY, path: "x\n"}).refusal == "unsafe_path"


def member(path: str, content: str, *, mode: int | None = None, compression: int = zipfile.ZIP_DEFLATED) -> tuple:
    info = zipfile.ZipInfo(path)
    info.compress_type = compression
    if mode is not None:
        info.external_attr = mode << 16
    return info, content


def packed(*members) -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as bundle:
        for info, content in members:
            bundle.writestr(info, content)
    return raw.getvalue()


@pytest.mark.parametrize(("compression", "refusal"), [
    (zipfile.ZIP_STORED, None), (zipfile.ZIP_DEFLATED, None),
    (zipfile.ZIP_BZIP2, "unavailable"), (zipfile.ZIP_LZMA, "unavailable"),
])
def test_only_stored_or_deflated_members_are_read(compression, refusal):
    bundle = packed(member("SKILL.md", BODY), member("references/a.md", "# A\n", compression=compression))
    assert toolbox_skill(NAME, "1", "ok", bundle).refusal == refusal


@pytest.mark.parametrize(("mode", "refusal"), [
    (None, None), (stat.S_IFREG | 0o644, None),
    (stat.S_IFREG | 0o755, "script_file"), (stat.S_IFREG | 0o744, "script_file"),
    (stat.S_IFLNK | 0o777, "unsafe_path"),
])
def test_a_symlink_or_an_executable_member_refuses_the_whole_skill(mode, refusal):
    bundle = packed(member("SKILL.md", BODY), member("references/a.md", "# A\n", mode=mode))
    assert toolbox_skill(NAME, "1", "ok", bundle).refusal == refusal


def test_a_duplicate_path_refuses_the_whole_skill():
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as bundle:
        bundle.writestr("SKILL.md", BODY)
        bundle.writestr("references/a.md", "one\n")
        with pytest.warns(UserWarning):
            bundle.writestr("references/a.md", "two\n")
    assert toolbox_skill(NAME, "1", "ok", raw.getvalue()).refusal == "unsafe_path"


@pytest.mark.parametrize(("files", "refusal"), [
    ({"SKILL.md": "x" * (16 * 1024 + 1), "a.md": "a\n"}, "too_large"),
    ({"SKILL.md": BODY, "a.md": "a" * (64 * 1024 + 1)}, "too_large"),
    ({"SKILL.md": BODY, **{f"r/{index}.md": "r" * (60 * 1024) for index in range(9)}}, "too_large"),
    ({"SKILL.md": BODY, **{f"r/{index}.md": "r\n" for index in range(65)}}, "too_many_files"),
    ({"SKILL.md": BODY, "a.md": b"\xff\xfe"}, "invalid_body"),
    ({"SKILL.md": BODY, "a.md": "text\x00hidden"}, "invalid_body"),
    ({"SKILL.md": BODY.replace("Check", "Ch​eck"), "a.md": "a\n"}, "invalid_body"),
    ({"references/a.md": "a\n"}, "no_skill_md"),
])
def test_a_pack_over_its_bounds_or_with_hidden_text_is_refused(files, refusal):
    assert listed(files).refusal == refusal


def test_a_pack_at_its_bounds_is_listed():
    files = {"SKILL.md": "s" * (16 * 1024), "r/big.md": "b" * (64 * 1024),
             **{f"r/{index:02}.md": "r" * 7000 for index in range(62)},
             "r/last.md": "r" * (512 * 1024 - 16 * 1024 - 64 * 1024 - 62 * 7000)}
    skill = listed(files)
    assert (skill.refusal, skill.pack.file_count, skill.pack.total_bytes) == (None, 65, 512 * 1024)


def understated(content: bytes, crc_of: bytes) -> bytes:
    """64 resources of ``content`` whose central directory claims one byte each, with the CRC of ``crc_of``."""
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("SKILL.md", BODY)
        for index in range(64):
            bundle.writestr(f"r/{index:02}.md", content)
    data = bytearray(raw.getvalue())
    entry = data.find(b"PK\x01\x02")
    while entry != -1:
        if data[entry + 46:entry + 48] == b"r/":
            struct.pack_into("<I", data, entry + 16, zlib.crc32(crc_of))
            struct.pack_into("<I", data, entry + 24, 1)
        entry = data.find(b"PK\x01\x02", entry + 4)
    return bytes(data)


@pytest.mark.parametrize(("crc_of", "refusal", "total_bytes"), [
    (b"r" * (64 * 1024), "unavailable", None),
    (b"r", None, len(BODY) + 64),
])
def test_a_pack_whose_headers_understate_its_files_is_read_no_further_and_the_list_still_answers(
        monkeypatch, crc_of, refusal, total_bytes):
    skills = FakeSkills({("lying", "1"): understated(b"r" * (64 * 1024), crc_of),
                         ("honest", "1"): archive(tree("honest"))}, {"lying": "1", "honest": "1"})
    references = [{"type": "skill_reference", "name": "lying"}, {"type": "skill_reference", "name": "honest"}]
    _, (lying, honest), _ = client_for(monkeypatch, FakeToolboxes(references), skills).toolbox_skills("fa-team-t")
    assert (lying.refusal, lying.pack and lying.pack.total_bytes) == (refusal, total_bytes)
    assert (honest.refusal, honest.pack.file_count) == (None, 3)


def test_a_pack_still_needs_a_valid_name_and_purpose():
    files = tree("azure-diagnostics")
    assert listed(files, name="n" * 65).refusal == "invalid_name"
    assert listed(files, description="x" * 513).refusal == "invalid_purpose"
    assert listed(files, description="WHEN: only triggers").refusal == "invalid_purpose"


def test_a_one_file_skill_keeps_its_8_kib_body_bound():
    assert toolbox_skill(NAME, "1", "ok", archive({"SKILL.md": "x" * 8193})).refusal == "too_large"
    assert toolbox_skill(NAME, "1", "ok", archive({"SKILL.md": "x" * 8192})).body == "x" * 8192


def test_the_worst_case_list_fits_the_team_mcp_response_bound():
    from shared_context.behavior_api import _response
    from shared_context.team_mcp_api import TEAM_MCP_HTTP_BYTES

    body = '"\\' * 4096
    single = TeamToolboxSkill(name="n" * 64, skill_version="v" * 128, description='"' * 512, body=body,
                              sha256="a" * 64)
    pack = TeamToolboxSkill(name="n" * 64, skill_version="v" * 128, description='"' * 512,
                            pack=ToolboxPackSummary(file_count=65, total_bytes=512 * 1024, pack_sha256="a" * 64))
    for item in (single, pack):
        value = TeamToolboxSkills(team_id="t" * 64, toolbox="fa-team-" + "t" * 56, default_version="9" * 10,
                                  skills=(item,) * MAX_TOOLBOX_SKILLS, omitted=10 ** 6)
        assert len(_response(value, max_bytes=TEAM_MCP_HTTP_BYTES).body) <= TEAM_MCP_HTTP_BYTES
