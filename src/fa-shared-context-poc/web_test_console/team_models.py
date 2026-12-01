"""The 模型 tab's proxy to the behavior API's /team-models/v1 routes (ADR-0015 phase 2).

The API decides every permission and every write; this console only forwards the owner's read and one decision at a
time. The page chooses the decision ID and resends it unchanged, so the API's replay (same ID and body returns the
current row) keeps a lost reply from becoming a second decision.
"""

from functools import partial
import json
import re

from shared_context.errors import Problem
from shared_context.team_models import TeamModelDecisionInput, TeamModelRow, TeamModelsView, deployment_name

from .adapter import ConsoleError, PullAdapter, decode, owner_token, require, strict_json

PREFIX = "/team-models/v1"
MAX_READ_BYTES = 256 * 1024
# The API's own decision body bound.
MAX_WRITE_BYTES = 4096
TEAM_MODEL_ERRORS = frozenset({
    "TEAM_MODELS_NOT_CONFIGURED", "TEAM_MODELS_OWNER_ONLY", "TEAM_MODELS_LIST_FAILED", "TEAM_MODELS_UNAVAILABLE",
    "TEAM_MODELS_INVALID_REQUEST", "TEAM_MODEL_DECISION_CONFLICT", "TEAM_MODEL_DECISION_INVALID",
    "TEAM_MODEL_DEFAULT_REQUIRED", "TEAM_MODEL_FACTS_INVALID", "TEAM_MODEL_NOT_DEPLOYED",
    "ETAG_CONFLICT", "ETAG_REQUIRED", "ALREADY_EXISTS",
})
# ETAG_CONFLICT, ETAG_REQUIRED, ALREADY_EXISTS and TEAM_MODELS_UNAVAILABLE keep the text their first route gave them (Team skills,
# chat sends); the 模型 tab shows its own sentence for every code.
MESSAGES = {
    "TEAM_MODELS_NOT_CONFIGURED": "這個環境還沒開放 Team 模型設定；要加模型請找部署線。",
    "TEAM_MODELS_OWNER_ONLY": "只有這個 Team 的真人主人能看模型設定；啟用或停用還需要目前登入具備 Behavior.Approve。",
    "TEAM_MODELS_LIST_FAILED": "暫時列不出 Foundry 上的部署，這次沒有啟用；已有事實的模型仍可停用或再啟用。請稍後重新讀取。",
    "TEAM_MODELS_INVALID_REQUEST": "部署名稱或請求格式不符；沒有寫入。請重新讀取後再操作。",
    "TEAM_MODEL_DECISION_CONFLICT": "這個決定編號已用在另一個決定；不會覆寫。請重新讀取後再操作。",
    "TEAM_MODEL_DECISION_INVALID": "這個部署現在不能這樣操作（例如事實已生效就不能再填）；沒有寫入。請重新讀取。",
    "TEAM_MODEL_DEFAULT_REQUIRED": "預設模型不能停用；沒有寫入。",
    "TEAM_MODEL_FACTS_INVALID": "上限互相矛盾，或留給輸入的空間太小；沒有啟用。請核對 context、prompt 與最大輸出 token。",
    "TEAM_MODEL_NOT_DEPLOYED": "Foundry 上沒有這個名稱的對話部署；沒有啟用。請重新讀取清單。",
    "TEAM_MODEL_RESPONSE_INVALID": "模型設定的回應格式不符；不當成完成。請用原編號重送，同一編號只會記一次。",
    "TEAM_MODEL_INPUT_INVALID": "模型設定的內容不完整或格式不符；沒有送出。",
}
_ETAG_BYTES = 256

_decode = partial(decode, code="TEAM_MODEL_RESPONSE_INVALID")


class TeamModelsAdapter(PullAdapter):
    def call(self, method, path, token, *, body=None, if_match=None):
        try:
            raw, headers = self.send(method, PREFIX + path, body, token, limit=MAX_READ_BYTES, if_match=if_match)
        except ConsoleError as error:
            if error.code == "NO_RESULT" and error.upstream_status == 404:
                raise ConsoleError("TEAM_MODELS_NOT_CONFIGURED", 409, 404) from None
            raise
        require(headers.get("cache-control") == "no-store", "TEAM_MODEL_RESPONSE_INVALID", 502)
        return raw, headers


def _command(name, data):
    try:
        deployment_name(name)
    except Problem:
        raise ConsoleError("TEAM_MODEL_INPUT_INVALID", 400) from None
    require(type(data) is dict, "TEAM_MODEL_INPUT_INVALID", 400)
    etag = data.get("etag")
    require(etag is None or type(etag) is str and 0 < len(etag) <= _ETAG_BYTES and etag.isprintable(),
            "TEAM_MODEL_INPUT_INVALID", 400)
    try:
        command = TeamModelDecisionInput.model_validate_json(json.dumps(
            {key: value for key, value in data.items() if key != "etag"}))
    except (ValueError, TypeError):
        raise ConsoleError("TEAM_MODEL_INPUT_INVALID", 400) from None
    return command, etag


class TeamModels:
    def __init__(self, console):
        self.console = console
        self.adapter = TeamModelsAdapter(console.config, console.backend)

    def _token(self, *, write=False):
        return owner_token(self.console, "TEAM_MODELS_OWNER_ONLY", write=write)

    def deployments(self):
        raw, _ = self.adapter.call("GET", "/deployments", self._token())
        view = _decode(TeamModelsView, raw).model_dump(mode="json")
        # The page shows the buttons only to a login that may decide; the API still decides every write.
        return {**view, "can_manage": bool(self.console.vault.allows("Behavior.Approve"))}

    def decide(self, name, data):
        command, etag = _command(name, data)
        raw, headers = self.adapter.call("POST", f"/deployments/{name}/decisions", self._token(write=True),
                                         body=command.model_dump(mode="json", exclude_none=True), if_match=etag)
        row = _decode(TeamModelRow, raw)
        require(row.deployment == name and headers.get("etag")
                and any((item.decision_id, item.action) == (command.decision_id, command.action)
                        for item in row.decisions), "TEAM_MODEL_RESPONSE_INVALID", 502)
        return {"row": row.model_dump(mode="json"), "etag": headers["etag"], "decision_id": command.decision_id,
                "original_request_resent": False}


def install_team_models_routes(app, requested_console):
    from fastapi import Depends, Request
    from starlette.concurrency import run_in_threadpool

    def control(console):
        from .standing import StandingConsoleConfig
        require(type(console.config) is StandingConsoleConfig, "TEAM_MODELS_NOT_CONFIGURED")
        return TeamModels(console)

    async def read(request):
        require(not request.query_params, "LOCAL_REQUEST_DENIED", 403)
        async for chunk in request.stream():
            require(not chunk, "LOCAL_REQUEST_DENIED", 403)

    async def body(request):
        require(not request.query_params, "LOCAL_REQUEST_DENIED", 403)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            require(len(raw) <= MAX_WRITE_BYTES, "TEAM_MODEL_INPUT_INVALID", 413)
        try:
            return strict_json(bytes(raw))
        except (ValueError, TypeError):
            raise ConsoleError("TEAM_MODEL_INPUT_INVALID", 400) from None

    @app.get("/api/team-models/deployments")
    async def deployments(request: Request, console=Depends(requested_console)):
        await read(request)
        return await run_in_threadpool(control(console).deployments)

    @app.post("/api/team-models/deployments/{name}/decisions")
    async def decide(name: str, request: Request, console=Depends(requested_console)):
        return await run_in_threadpool(control(console).decide, name, await body(request))


def is_team_model_write(path):
    return re.fullmatch(r"/api/team-models/deployments/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}/decisions", path) is not None
