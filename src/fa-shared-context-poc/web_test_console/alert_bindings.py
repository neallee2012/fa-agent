"""The 告警 tab's proxy to one Agent's alert bindings (ADR-0018 §2): list them, or save one new version.

Creating, changing, enabling and disabling are the same write: the whole desired binding under a request ID the page
chose. That ID is also the saved version's ID, so the page can look for it in the list after an unknown reply, and the
API answers a resend of the same body with the version it already saved. The API decides every permission.
"""

import json
import re

from shared_context.native_alerts import MAX_LIST_BYTES, AlertBindingChange, AlertBindingList, AlertBindingView

from .adapter import ConsoleError, PullAdapter, decode, owner_token, require, strict_json
from .routine_settings import RoutineSettings, routines_available

PREFIX = "/alerts/v1/agents/"
PATH = "/api/alert-bindings"
# The API's own body bound for one binding.
MAX_CHANGE_BYTES = 24 * 1024
_REQUEST_ID = re.compile(r"[a-f0-9]{32}")
# What the API refuses before it writes.
ALERT_BINDING_ERRORS = frozenset({"ALERT_BINDING_CHANGED", "ALERT_BINDING_CONFLICT", "ALERT_BINDING_SCOPE",
                                  "ALERT_BINDING_INVALID", "ALERT_SENDER_REFUSED"})
MESSAGES = {
    "ALERT_BINDINGS_UNAVAILABLE": "這個環境還沒開放告警入口；要開啟請找部署的人。",
    "ALERT_BINDING_OWNER_ONLY": "只有這個 Team 的真人主人能看告警綁定；要建立、修改或停用，目前登入還要具備 Behavior.Approve。",
    "ALERT_BINDING_CONVERSATION_MISSING": "找不到這個綁定要沿用模型的對話；沒有保存。請先在這位助理的對話裡送出一則訊息，再建立綁定。",
    "ALERT_BINDING_CHANGED": "這個綁定剛被改過，這次沒有保存。請重新讀取，核對目前內容後再改。",
    "ALERT_BINDING_CONFLICT": "這個變更編號已用在另一個內容；不會覆寫。請重新讀取後再改。",
    "ALERT_BINDING_SCOPE": "這個綁定不屬於這位助理；沒有保存。",
    "ALERT_BINDING_INVALID": "保存的綁定資料無法核對；沒有保存，請通知部署的人。",
    "ALERT_SENDER_REFUSED": "Azure Monitor 的身分不能當寄件者，要用資源範圍綁定；沒有保存。",
    "ALERT_BINDING_INPUT_INVALID": "範圍或指示不符格式；沒有送出。範圍一行一個，只能是訂用帳戶或資源群組，最多 10 個；指示最多約 8000 bytes。",
    "ALERT_BINDING_RESPONSE_INVALID": "告警綁定的回應格式不符；不當成完成，請重新讀取。",
}


class AlertBindings:
    def __init__(self, console):
        self.console = console
        # Alert routes live at the API root and name the Agent in their path, as the routine routes do.
        self.adapter = PullAdapter(console.config, console.backend)
        self.agent_id = RoutineSettings(console).agent_id

    def _send(self, method, token, body=None):
        try:
            raw, headers = self.adapter.send(method, PREFIX + self.agent_id + "/bindings", body, token,
                                             limit=MAX_LIST_BYTES)
        except ConsoleError as error:
            # An API from before the list route answers GET with 405. Only an enabled binding reads its conversation.
            missing = ("ALERT_BINDING_CONVERSATION_MISSING" if body and body["enabled"] else "ALERT_BINDINGS_UNAVAILABLE")
            code = {403: "ALERT_BINDING_OWNER_ONLY", 404: missing, 405: "ALERT_BINDINGS_UNAVAILABLE"}.get(
                error.upstream_status)
            if code is None or error.code in ALERT_BINDING_ERRORS:
                raise
            raise ConsoleError(code, 403 if error.upstream_status == 403 else 409, error.upstream_status) from None
        require(headers.get("cache-control") == "no-store", "ALERT_BINDING_RESPONSE_INVALID", 502)
        return raw

    def _view(self, view):
        require(view.binding.agent_id == self.agent_id, "ALERT_BINDING_RESPONSE_INVALID", 502)
        return {**view.model_dump(mode="json"), "webhook_url": self.console.config.backend_origin + view.webhook_path}

    def list(self):
        page = decode(AlertBindingList, self._send("GET", owner_token(self.console, "ALERT_BINDING_OWNER_ONLY")),
                      "ALERT_BINDING_RESPONSE_INVALID")
        return {"schema_version": "fa-console-alert-bindings-v1", "agent_id": self.agent_id,
                "can_manage": bool(self.console.vault.allows("Behavior.Approve")),
                "bindings": [self._view(view) for view in page.bindings]}

    def save(self, data):
        try:
            command = AlertBindingChange.model_validate_json(json.dumps(data))
        except (ValueError, TypeError):
            raise ConsoleError("ALERT_BINDING_INPUT_INVALID", 400) from None
        require(_REQUEST_ID.fullmatch(command.request_id), "ALERT_BINDING_INPUT_INVALID", 400)
        token = owner_token(self.console, "ALERT_BINDING_OWNER_ONLY", write=True)
        view = decode(AlertBindingView, self._send("POST", token, command.model_dump(mode="json")),
                      "ALERT_BINDING_RESPONSE_INVALID")
        require(view.binding.request_id == command.request_id, "ALERT_BINDING_RESPONSE_INVALID", 502)
        return self._view(view)


def install_alert_binding_routes(app, requested_console):
    from fastapi import Depends, Request
    from starlette.concurrency import run_in_threadpool

    from .console_routes import read_json_input, require_no_input

    def control(console):
        # The alert ingress needs the API's routine clock, so an environment without routines has no bindings.
        require(routines_available(console), "ALERT_BINDINGS_UNAVAILABLE")
        return AlertBindings(console)

    @app.get(PATH)
    async def bindings(request: Request, console=Depends(requested_console)):
        await require_no_input(request)
        return await run_in_threadpool(control(console).list)

    @app.post(PATH)
    async def save(request: Request, console=Depends(requested_console)):
        body = await read_json_input(request, MAX_CHANGE_BYTES, lambda value: type(value) is dict,
                                     "ALERT_BINDING_INPUT_INVALID")
        return await run_in_threadpool(control(console).save, body)
