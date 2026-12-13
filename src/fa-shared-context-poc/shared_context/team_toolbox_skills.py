"""Skills attached to the Team's own Foundry toolbox, offered to the Team owner as drafts to import (ADR-0014, ADR-0024).

The API reads the default version's skill references and each skill's zip with the pinned azure-ai-projects SDK. This
module only parses those bytes and decides whether one can be imported. A one-file skill fills the owner's draft form,
so approval binds the sha256 of FA's own copy. A skill with more files is a pack: the list shows its ``pack_sha256``,
and the import downloads the same version again and parses it with the same ``toolbox_candidate``, so the digest the
owner confirmed is the digest of what is saved. SDK-independent.
"""

from __future__ import annotations

import hashlib
import io
import re
import stat
import zipfile
import zlib
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError, model_validator

from .behavior_wire import Digest, Identifier, WireModel
from .m3_models import (
    PACK_BODY_PATH, PACK_SKILL_BOUNDS, ResourcePath, SkillPurpose, policy_text_is_visible, skill_pack_sha256, skill_resource_text,
)
from .team_mcp_wire import ToolboxVersion
from .team_skill_draft_wire import OWNER_TITLE_MAX, OwnerSkillDraftInput, owner_title

# Eight bodies at their bound, escaped as JSON, stay inside the Team MCP route's 256 KiB response.
MAX_TOOLBOX_SKILLS = 8
MAX_SKILL_BODY_BYTES = 8192
# Bounds the zip read before parsing; a pack of 512 KiB of text compresses well below it.
MAX_SKILL_ZIP_BYTES = 1024 * 1024
# Only importable skills carry a description, already held to the owner draft's 512-byte purpose.
MAX_DESCRIPTION_CHARS = 1024
PACK_MEDIA_TYPES = {".md": "text/markdown", ".txt": "text/plain", ".json": "application/json"}
_SCRIPT_DIRECTORIES = frozenset({"scripts", "hooks"})
_SCRIPT_SUFFIXES = (".sh", ".ps1", ".psm1", ".py", ".js", ".mjs", ".cjs", ".ts", ".bat", ".cmd", ".exe", ".dll", ".so")
_RESOURCE_PATH = TypeAdapter(ResourcePath)
# ZipExtFile.read(n) bounds deflate output; BZIP2 and LZMA decompress a whole compressed chunk however large it expands.
_BOUNDED_COMPRESSION = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
# Foundry skill descriptions end with trigger lists ("WHEN: ...", "USE FOR: ..."); the approved purpose is what precedes.
_TRIGGERS = re.compile(r"(?:^|\s)(?:WHEN|USE FOR):")

SkillRefusal = Literal[
    "unsupported_type", "unavailable", "too_large", "too_many_files", "no_skill_md", "unsafe_path", "script_file",
    "unsupported_file", "invalid_name", "invalid_purpose", "invalid_body",
]


@dataclass(frozen=True)
class PackFile:
    path: str
    data: bytes

    @property
    def media_type(self) -> str:
        return PACK_MEDIA_TYPES[self.path[self.path.rindex("."):].lower()]


@dataclass(frozen=True)
class ToolboxPack:
    """A skill zip as FA reads it: SKILL.md and every other file (by relative path), all checked text."""

    skill_md: bytes
    resources: tuple[PackFile, ...]

    @property
    def file_count(self) -> int:
        return 1 + len(self.resources)

    @property
    def total_bytes(self) -> int:
        return len(self.skill_md) + sum(len(item.data) for item in self.resources)

    @property
    def pack_sha256(self) -> str:
        return skill_pack_sha256([(PACK_BODY_PATH, len(self.skill_md), hashlib.sha256(self.skill_md).hexdigest())] + [
            (item.path, len(item.data), hashlib.sha256(item.data).hexdigest()) for item in self.resources])


@dataclass(frozen=True)
class ToolboxCandidate:
    """An importable toolbox skill: the purpose FA would approve and its files."""

    purpose: str
    pack: ToolboxPack


class ToolboxPackSummary(WireModel):
    file_count: Annotated[int, Field(ge=2, le=1 + PACK_SKILL_BOUNDS.resources)]
    total_bytes: Annotated[int, Field(ge=1, le=PACK_SKILL_BOUNDS.total_bytes)]
    pack_sha256: Digest


class TeamToolboxSkill(WireModel):
    name: Annotated[str, Field(min_length=1, max_length=256)]
    skill_version: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    description: Annotated[str, Field(max_length=MAX_DESCRIPTION_CHARS)] | None = None
    body: Annotated[str, Field(min_length=1, max_length=MAX_SKILL_BODY_BYTES)] | None = None
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    pack: ToolboxPackSummary | None = Field(default=None, exclude_if=lambda value: value is None)
    refusal: SkillRefusal | None = None

    @model_validator(mode="after")
    def importable_has_content(self):
        single, pack = self.body is not None and self.sha256 is not None, self.pack is not None
        if (self.refusal is None) != (single or pack) or single and pack:
            raise ValueError("an importable skill has its body and sha256 or its pack; a refused one has neither")
        return self


class TeamToolboxSkills(WireModel):
    schema_version: Literal["fa-team-toolbox-skills-v1"] = "fa-team-toolbox-skills-v1"
    team_id: Identifier
    toolbox: str
    default_version: ToolboxVersion | None
    skills: Annotated[tuple[TeamToolboxSkill, ...], Field(max_length=MAX_TOOLBOX_SKILLS)]
    # References past the first MAX_TOOLBOX_SKILLS, not read.
    omitted: Annotated[int, Field(ge=0)] = 0


class TeamToolboxSkillImport(WireModel):
    """The owner's import of one pack exactly as listed: this skill version with this digest."""

    schema_version: Literal["fa-team-toolbox-skill-import-v1"]
    name: Annotated[str, Field(min_length=1, max_length=OWNER_TITLE_MAX)]
    skill_version: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")]
    pack_sha256: Digest


def refused(name: str, refusal: SkillRefusal, *, skill_version=None) -> TeamToolboxSkill:
    return TeamToolboxSkill(name=name[:256] or "?", skill_version=skill_version, refusal=refusal)


def skill_purpose_text(description: str | None) -> str:
    return _TRIGGERS.split(description or "", maxsplit=1)[0].strip()


def _path_refusal(path: str) -> SkillRefusal | None:
    try:
        _RESOURCE_PATH.validate_python(path)
    except ValidationError:
        return "unsafe_path"
    segments = path.split("/")
    lowered = path.lower()
    if _SCRIPT_DIRECTORIES & {segment.lower() for segment in segments} or lowered.endswith(_SCRIPT_SUFFIXES):
        return "script_file"
    if "." not in segments[-1] or lowered[lowered.rindex("."):] not in PACK_MEDIA_TYPES:
        return "unsupported_file"
    return None


def _members(name: str, bundle: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo] | SkillRefusal:
    files = [info for info in bundle.infolist() if not info.is_dir()]
    prefix = name + "/"
    strip = bool(files) and all(info.filename.startswith(prefix) for info in files)
    members: dict[str, zipfile.ZipInfo] = {}
    for info in files:
        path = info.filename[len(prefix):] if strip else info.filename
        mode = info.external_attr >> 16
        refusal = ("unavailable" if info.compress_type not in _BOUNDED_COMPRESSION
                   else "unsafe_path" if path in members or stat.S_ISLNK(mode)
                   else "script_file" if mode & 0o111
                   else _path_refusal(path))
        if refusal is not None:
            return refusal
        members[path] = info
    return members


def _read(bundle: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    with bundle.open(info) as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise zipfile.BadZipFile("a member is larger than its declared size")
    return data


def parse_skill_archive(name: str, archive: bytes) -> ToolboxPack | SkillRefusal:
    """Every file of a skill zip, or the first reason it cannot be read as one. Nothing is silently dropped."""
    bounds = PACK_SKILL_BOUNDS
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            members = _members(name, bundle)
            if isinstance(members, str):
                return members
            body = members.pop(PACK_BODY_PATH, None)
            if body is None:
                return "no_skill_md"
            if len(members) > bounds.resources:
                return "too_many_files"
            if (body.file_size > bounds.body_bytes or any(info.file_size > bounds.resource_bytes for info in members.values())
                    or body.file_size + sum(info.file_size for info in members.values()) > bounds.total_bytes):
                return "too_large"
            skill_md = _read(bundle, body, bounds.body_bytes)
            resources = tuple(PackFile(path, _read(bundle, members[path], bounds.resource_bytes))
                              for path in sorted(members))
    # Corrupt (zlib.error, EOFError), encrypted (RuntimeError) or odd archives refuse this one skill, not the list.
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError, OSError, ValueError,
            NotImplementedError):
        return "unavailable"
    try:
        text = skill_md.decode("utf-8")
        for item in resources:
            skill_resource_text(item.data, hashlib.sha256(item.data).hexdigest(), bounds.resource_bytes)
    except (UnicodeError, ValueError):
        return "invalid_body"
    if not text.strip() or not policy_text_is_visible(text, multiline=True):
        return "invalid_body"
    return ToolboxPack(skill_md, resources)


def toolbox_candidate(name: str, description: str | None, archive: bytes | None) -> ToolboxCandidate | SkillRefusal:
    """One toolbox skill as FA would import it; ``archive`` is None when its zip exceeded the read cap. The list and
    the import both call this, so a pack's digest is computed the same way both times."""
    if archive is None:
        return "too_large"
    pack = parse_skill_archive(name, archive)
    if isinstance(pack, str):
        return pack
    purpose = skill_purpose_text(description)
    if not pack.resources:
        if len(pack.skill_md) > MAX_SKILL_BODY_BYTES:
            return "too_large"
        try:
            OwnerSkillDraftInput.model_validate({"schema_version": "fa-team-owner-skill-draft-v1", "title": name,
                                                 "arguments": {"purpose": purpose, "body": pack.skill_md.decode()}})
        except ValidationError as error:
            location = error.errors()[0]["loc"]
            return ("invalid_name" if location[0] == "title"
                    else "invalid_purpose" if location[-1] == "purpose" else "invalid_body")
        return ToolboxCandidate(purpose, pack)
    try:
        owner_title(name)
    except ValueError:
        return "invalid_name"
    try:
        SkillPurpose(schema_version="fa-skill-purpose-v1", description=purpose)
    except ValidationError:
        return "invalid_purpose"
    return ToolboxCandidate(purpose, pack)


def toolbox_skill(name: str, skill_version: str, description: str | None, archive: bytes | None) -> TeamToolboxSkill:
    """One referenced skill as an import candidate: a one-file skill with its body, a pack with its summary only."""
    candidate = toolbox_candidate(name, description, archive)
    if isinstance(candidate, str):
        return refused(name, candidate, skill_version=skill_version)
    pack = candidate.pack
    if not pack.resources:
        return TeamToolboxSkill(name=name, skill_version=skill_version, description=candidate.purpose,
                                body=pack.skill_md.decode(), sha256=hashlib.sha256(pack.skill_md).hexdigest())
    return TeamToolboxSkill(name=name, skill_version=skill_version, description=candidate.purpose, pack=ToolboxPackSummary(
        file_count=pack.file_count, total_bytes=pack.total_bytes, pack_sha256=pack.pack_sha256))
