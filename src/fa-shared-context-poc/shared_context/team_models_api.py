"""ADR-0015 owner routes: list the project's deployments with this Team's state, and enable or disable one."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .behavior_api import _body, _principal_dependency, _response
from .errors import Problem
from .team_mcp import TeamMcpFoundryError, default_foundry_factory
from .team_models import TeamModelDecisionInput, deployment_name, reference_facts

PREFIX = "/team-models/v1"
DECISION_BODY_BYTES = 4096


def _problem(error: Problem) -> JSONResponse:
    return JSONResponse(error.body, status_code=error.status, headers={"Cache-Control": "no-store"})


def _owner(composition, principal, action: str):
    models = getattr(composition.runtime, "team_models", None)
    control = composition.runtime.work_policy
    if models is None or control is None:
        raise Problem(503, "TEAM_MODELS_NOT_CONFIGURED", "this API has no Team model settings")
    approval = models.approval
    if (getattr(principal, "kind", None) != "human" or principal.oid != approval.approver_oid
            or principal.team != approval.team or action not in principal.actions):
        raise Problem(403, "TEAM_MODELS_OWNER_ONLY", "only the configured Team owner may change Team models")
    return models, control.builtin_models


def _lister(factory):
    def list_deployments():
        try:
            return factory().list_deployments()
        except (TeamMcpFoundryError, Problem, AttributeError, TypeError, ValueError):
            raise Problem(503, "TEAM_MODELS_LIST_FAILED", "the Foundry project's deployments could not be listed") from None
    return list_deployments


def _fact_fields(model) -> dict:
    return model.model_dump(mode="json", exclude={"id", "display_name"}, exclude_none=True)


def _suggestion(builtin_suggestions, reference, found):
    """Built-in facts for the same model first, else the official-catalog reference for its model and SKU."""
    if found is None:
        return None, None, None
    identity = (found["model_name"], found["model_version"])
    if identity in builtin_suggestions:
        return builtin_suggestions[identity], None, None
    entry = reference.get((*identity, found.get("sku")))
    if entry is None:
        return None, None, None
    return entry.facts.model_dump(mode="json", exclude_none=True), entry.note, list(entry.sources)


def deployments_view(models, builtin, list_deployments, reference=None) -> dict:
    """Rows and ETags come back even when Foundry cannot be listed, so disabling still works (ADR-0015)."""
    reference = reference or {}
    rows = models.rows()
    try:
        listed, foundry_error = {item["name"]: item for item in list_deployments() if item["chat_completion"]}, None
    except Problem as error:
        listed, foundry_error = {}, error.body["error"]["code"]
    suggestions = {}
    for name in sorted(builtin.models):
        if builtin.identities.get(name, (None,))[0]:
            suggestions.setdefault(builtin.identities[name], _fact_fields(builtin.models[name]))
    entries = []
    for name in sorted(set(listed) | set(rows) | set(builtin.models)):
        record, row = rows.get(name, (None, None))
        found, is_builtin = listed.get(name), name in builtin.models
        approval = None if row is None else row.facts
        if approval is not None or is_builtin:
            facts = (approval.facts.model_dump(mode="json", exclude_none=True) if approval is not None
                     else _fact_fields(builtin.models[name]))
            recorded = ((approval.model_name, approval.model_version) if approval is not None
                        else builtin.identities.get(name))
            # Same rule as InstructionModels.public(): the default always shows.
            status = "enabled" if row is None or row.enabled or name == builtin.default else "disabled"
        else:
            facts, recorded = None, None
            status = "needs_facts" if row is None else "unusable"
        identity = None if found is None else (found["model_name"], found["model_version"])
        suggested, note, sources = (None, None, None) if facts is not None else _suggestion(suggestions, reference, found)
        entries.append({
            "deployment": name, "in_foundry": None if foundry_error else found is not None, "builtin": is_builtin,
            "default": name == builtin.default, "status": status,
            "model_name": None if found is None else found["model_name"],
            "model_version": None if found is None else found["model_version"],
            "model_changed": identity is not None and recorded is not None and identity != recorded,
            "facts": facts,
            "approval": None if approval is None else approval.model_dump(mode="json", exclude={"facts"}),
            "suggested_facts": suggested, "suggested_note": note, "suggested_sources": sources,
            "etag": None if record is None else record.etag,
        })
    return {"schema_version": "fa-team-models-v1", "team": models.team, "default_model": builtin.default,
            "foundry_error": foundry_error, "deployments": entries}


async def _no_query_or_body(request: Request) -> None:
    if request.query_params:
        raise Problem(422, "TEAM_MODELS_INVALID_REQUEST", "this read takes no query parameters")
    try:
        async for chunk in request.stream():
            if chunk:
                raise Problem(422, "TEAM_MODELS_INVALID_REQUEST", "read endpoints do not accept a body")
    except ClientDisconnect as exc:
        raise Problem(400, "TEAM_MODELS_INVALID_REQUEST", "request body was disconnected") from exc


def install_team_models_routes(app, composition, *, foundry_factory=None) -> None:
    router = APIRouter()
    identity = _principal_dependency(composition.verifier)
    list_deployments = _lister(foundry_factory or default_foundry_factory(composition))
    reference = reference_facts()

    @router.get(PREFIX + "/deployments")
    async def deployments(request: Request, principal=Depends(identity)):
        try:
            models, builtin = _owner(composition, principal, "read")
            await _no_query_or_body(request)
            return _response(await run_in_threadpool(deployments_view, models, builtin, list_deployments, reference))
        except Problem as error:
            return _problem(error)

    @router.post(PREFIX + "/deployments/{name}/decisions")
    async def decide(name: str, request: Request, principal=Depends(identity)):
        try:
            models, builtin = _owner(composition, principal, "approve")
            deployment_name(name)
            body = await _body(request, TeamModelDecisionInput, max_body_bytes=DECISION_BODY_BYTES)
            etags = request.headers.getlist("if-match")
            if len(etags) > 1:
                raise Problem(422, "TEAM_MODELS_INVALID_REQUEST", "a single if-match header is required")
            record = await run_in_threadpool(
                models.decide, models.approval.approver_oid, name, etags[0] if etags else None, body,
                builtin=builtin, list_deployments=list_deployments, now=datetime.now(timezone.utc))
        except Problem as error:
            return _problem(error)
        response = _response(record.payload)
        response.headers["ETag"] = record.etag
        return response

    app.include_router(router)
