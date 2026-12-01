"""ADR-0015: the Team owner enables or disables Foundry deployments; owner-entered facts never change once effective."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from azure.core.exceptions import AzureError
from pydantic import Field, TypeAdapter, ValidationError

from .behavior_instruction_models import InstructionModel
from .behavior_wire import Digest, Identifier, ModelDeployment, WireModel
from .errors import Problem
from .m3_artifacts import ArtifactService

ROW_PREFIX = "model:"
MAX_DECISIONS = 32
PAGE_ROWS = 100
_deployment_name = TypeAdapter(ModelDeployment)

# Facts never change once effective, so an absurd typo is refused here, not by every later usage report.
Tokens = Annotated[int, Field(gt=0, le=10**8)]
# A zero price would let the FA budget reserve nothing for this model.
Price = Annotated[int, Field(gt=0, le=10**10)]


class TeamModelFacts(WireModel):
    max_output_tokens: Tokens
    input_microusd_per_million: Price
    output_microusd_per_million: Price
    supports_reasoning_effort: bool
    context_window_tokens: Tokens | None = None
    max_prompt_tokens: Tokens | None = None
    supports_reasoning_summary: bool | None = None
    supports_image_input: bool | None = None


class ModelReference(WireModel):
    model_name: Annotated[str, Field(min_length=1, max_length=256)]
    model_version: Annotated[str, Field(min_length=1, max_length=256)]
    sku: Annotated[str, Field(min_length=1, max_length=64)]
    facts: TeamModelFacts
    note: Annotated[str, Field(max_length=1000)]
    sources: Annotated[tuple[str, ...], Field(min_length=1)]


REFERENCE_FILE = Path(__file__).with_name("model_reference.json")


class TeamModelDecisionInput(WireModel):
    decision_id: Identifier
    action: Literal["enable", "disable"]
    facts: TeamModelFacts | None = None


class TeamModelApproval(WireModel):
    model_name: Annotated[str, Field(min_length=1, max_length=256)]
    model_version: Annotated[str, Field(max_length=256)] | None
    facts: TeamModelFacts
    sha256: Digest
    approver_oid: Annotated[str, Field(min_length=1, max_length=64)]
    approved_at: datetime


class TeamModelDecision(WireModel):
    decision_id: Identifier
    action: Literal["enable", "disable"]
    sha256: Digest


class TeamModelRow(WireModel):
    schema_version: Literal["fa-team-model-v1"]
    team: Identifier
    deployment: ModelDeployment
    facts: TeamModelApproval | None
    enabled: bool
    decisions: Annotated[tuple[TeamModelDecision, ...], Field(max_length=MAX_DECISIONS)]
    revision: Annotated[int, Field(ge=1)]


class TeamModelShownFacts(WireModel):
    """TeamModelFacts' keys as shown; built-in image facts may leave any of them out (InstructionModel)."""
    max_output_tokens: Annotated[int, Field(gt=0)] | None = None
    input_microusd_per_million: Annotated[int, Field(ge=0)] | None = None
    output_microusd_per_million: Annotated[int, Field(ge=0)] | None = None
    supports_reasoning_effort: bool | None = None
    context_window_tokens: Annotated[int, Field(gt=0)] | None = None
    max_prompt_tokens: Annotated[int, Field(gt=0)] | None = None
    supports_reasoning_summary: bool | None = None
    supports_image_input: bool | None = None


class TeamModelApprovalView(WireModel):
    model_name: Annotated[str, Field(min_length=1, max_length=256)]
    model_version: Annotated[str, Field(max_length=256)] | None
    sha256: Digest
    approver_oid: Annotated[str, Field(min_length=1, max_length=64)]
    approved_at: datetime


class TeamModelDeploymentView(WireModel):
    deployment: ModelDeployment
    in_foundry: bool | None
    builtin: bool
    default: bool
    status: Literal["enabled", "disabled", "needs_facts", "unusable"]
    model_name: str | None
    model_version: str | None
    model_changed: bool
    facts: TeamModelShownFacts | None
    approval: TeamModelApprovalView | None
    suggested_facts: TeamModelShownFacts | None
    suggested_note: str | None
    suggested_sources: tuple[str, ...] | None
    etag: str | None


class TeamModelsView(WireModel):
    """GET /team-models/v1/deployments, shared by the API and the workbench bridge."""
    schema_version: Literal["fa-team-models-v1"]
    team: Identifier
    default_model: ModelDeployment
    foundry_error: str | None
    deployments: tuple[TeamModelDeploymentView, ...]


def _sha256(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def facts_model(name: str, facts: TeamModelFacts) -> InstructionModel:
    return InstructionModel(id=name, display_name=name, **facts.model_dump(exclude_none=True))


def unavailable() -> Problem:
    return Problem(503, "TEAM_MODELS_UNAVAILABLE", "the Team's model settings could not be read; try again")


def invalid(message: str) -> Problem:
    return Problem(422, "TEAM_MODEL_DECISION_INVALID", message)


def deployment_name(name: str) -> str:
    try:
        return _deployment_name.validate_python(name)
    except ValidationError:
        raise Problem(422, "TEAM_MODELS_INVALID_REQUEST", "a Foundry deployment name is required") from None


def check_facts(name: str, facts: TeamModelFacts) -> None:
    """Refuse contradictory limits or a too-small input budget now, not as a 503 or 413 on a later turn."""
    from .behavior_skill_catalog import catalog_input_limit
    try:
        catalog_input_limit(facts_model(name, facts).capacity_snapshot())
    except Problem as error:
        raise Problem(422, "TEAM_MODEL_FACTS_INVALID", "the limits contradict each other or leave no input budget",
                      cause=error.body["error"]["code"]) from None


def reference_facts(path: Path = REFERENCE_FILE) -> dict:
    """(model, version, SKU) to values copied from the official catalog and Azure prices; only a form suggestion."""
    entries = TypeAdapter(tuple[ModelReference, ...]).validate_json(path.read_bytes())
    reference = {}
    for entry in entries:
        key = (entry.model_name, entry.model_version, entry.sku)
        if key in reference:
            raise ValueError(f"duplicate model reference {key}")
        check_facts(entry.model_name, entry.facts)
        reference[key] = entry
    return reference


class TeamModels:
    """One row per deployment beside the Team's skills (same partition and ETag contract), read uncached."""

    def __init__(self, artifacts: ArtifactService):
        self.repository, self.approval = artifacts.repository, artifacts.approval
        self.team = artifacts.approval.team
        self.partition = artifacts._partition(self.team)

    @staticmethod
    def _parse(record) -> TeamModelRow:
        return TeamModelRow.model_validate_json(json.dumps(record.payload))

    def rows(self) -> dict:
        """Every row, all pages; any failure is 503, never zero rows (that would unprice or re-show models)."""
        rows, after = {}, None
        try:
            while True:
                page, more = self.repository.list_prefix(self.partition, ROW_PREFIX, PAGE_ROWS, after=after)
                for key, record in page:
                    row = self._parse(record)
                    if key != ROW_PREFIX + row.deployment or row.team != self.team:
                        raise ValueError("model row does not match its key")
                    rows[row.deployment] = (record, row)
                if not more:
                    return rows
                if not page:
                    raise ValueError("a page without rows reported more rows")
                after = page[-1][0]
        except (Problem, AzureError, OSError, ValidationError, ValueError, TypeError, KeyError) as error:
            raise unavailable() from error

    def resolve(self, builtin, team_id: str):
        """The models one Agent sees; an Agent of another Team (none today) keeps the built-in list."""
        if team_id != self.team:
            return builtin
        rows = self.rows()
        if not rows:
            return builtin
        facts, disabled = {}, set()
        for name, (_, row) in rows.items():
            if row.facts is not None:
                facts[name] = facts_model(name, row.facts.facts)
            if not row.enabled:
                disabled.add(name)
        return builtin.with_team(facts, disabled)

    def _get(self, name: str):
        try:
            record = self.repository.get(self.partition, ROW_PREFIX + name)
        except Problem as error:
            if error.status == 404:
                return None, None
            raise unavailable() from error
        except (AzureError, OSError) as error:
            raise unavailable() from error
        try:
            row = self._parse(record)
        except (ValidationError, ValueError, TypeError) as error:
            raise unavailable() from error
        if row.deployment != name or row.team != self.team:
            raise unavailable()
        return record, row

    @staticmethod
    def _replay(record, row, body: TeamModelDecisionInput, content: str):
        prior = None if row is None else next(
            (item for item in row.decisions if item.decision_id == body.decision_id), None)
        if prior is None:
            return None
        if prior.sha256 != content:
            raise Problem(409, "TEAM_MODEL_DECISION_CONFLICT", "a decision ID cannot be reused for another decision")
        return record

    def decide(self, approver_oid: str, name: str, etag: str | None, body: TeamModelDecisionInput, *,
               builtin, list_deployments, now: datetime):
        """Replay first (AGENTS rule 7), then ETag, then the three write kinds; enabling with facts fixes them."""
        name = deployment_name(name)
        content = _sha256({"action": body.action,
                           "facts": None if body.facts is None else body.facts.model_dump(mode="json")})
        record, row = self._get(name)
        replayed = self._replay(record, row, body, content)
        if replayed is not None:
            return replayed
        if record is None:
            if etag is not None:
                raise Problem(412, "ETAG_CONFLICT", "this deployment has no Team setting yet; send no If-Match")
        else:
            ArtifactService._match(record, etag)
        has_facts = row is not None and row.facts is not None
        known = has_facts or name in builtin.models
        approval = None if row is None else row.facts
        if body.action == "disable":
            if body.facts is not None:
                raise invalid("disabling takes no facts")
            if not known:
                raise invalid("only an enabled or built-in deployment can be disabled")
            if name == builtin.default:
                raise Problem(422, "TEAM_MODEL_DEFAULT_REQUIRED", "the default model cannot be disabled")
        elif body.facts is None:
            if not known:
                raise invalid("the first enable of this deployment needs its facts")
        else:
            if known:
                raise invalid("facts are fixed once effective; create another deployment name for new facts")
            deployment = self._deployed(list_deployments, name)
            check_facts(name, body.facts)
            approval = TeamModelApproval(
                model_name=deployment["model_name"], model_version=deployment["model_version"],
                facts=body.facts, sha256=_sha256(body.facts.model_dump(mode="json")),
                approver_oid=approver_oid, approved_at=now)
        decisions = ((() if row is None else row.decisions)
                     + (TeamModelDecision(decision_id=body.decision_id, action=body.action, sha256=content),))
        payload = TeamModelRow(
            schema_version="fa-team-model-v1", team=self.team, deployment=name, facts=approval,
            enabled=body.action == "enable", decisions=decisions[-MAX_DECISIONS:],
            revision=1 if row is None else row.revision + 1,
        ).model_dump(mode="json")
        try:
            if record is not None:
                return self.repository.replace(self.partition, ROW_PREFIX + name, payload, record.etag)
            return self.repository.create(self.partition, ROW_PREFIX + name, payload)
        except Problem as error:
            if error.status not in {409, 412}:
                raise
            # A double click or resend of the same decision finds its own decision instead of a 409 or 412.
            record, row = self._get(name)
            replayed = self._replay(record, row, body, content)
            if replayed is None:
                raise
            return replayed

    @staticmethod
    def _deployed(list_deployments, name: str) -> dict:
        deployments = list_deployments()
        deployment = next((item for item in deployments if item["name"] == name), None)
        if deployment is None or not deployment["chat_completion"] or not deployment["model_name"]:
            raise Problem(422, "TEAM_MODEL_NOT_DEPLOYED", "this name is not a chat deployment in the Foundry project")
        return deployment
