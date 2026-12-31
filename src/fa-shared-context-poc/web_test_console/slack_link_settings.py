"""The Slack tab's proxy to the owner's Slack link (ADR-0006 補充 2026-12-27): read it, or make one change.

Every change but ``complete`` can be sent again: the API keeps one open sign-in and one linked account, and confirming
names the account the page showed. ``complete`` works once; after a lost reply the page shows how far it came. The API
decides every permission.
"""

import json

from shared_context.slack_link import LinkChange, LinkView

from .adapter import ConsoleError, PullAdapter, decode, owner_token, require
from .routine_settings import RoutineSettings

PREFIX = "/slack/v1/"
PATH = "/api/slack-link"
MESSAGES = {
    "SLACK_UNAVAILABLE": "這套 FA 還沒有打開 Slack 的功能；要打開請找部署的人。",
    "SLACK_LINK_OWNER_ONLY": "只有這個 Team 的真人主人能連結 Slack，而且目前登入要具備 Behavior.Approve。",
    "SLACK_LINK_CHANGED": "這次沒有完成，可能是登入過期、用過了、不是從你的工作台開始的，或這位助理還沒設定好。請重新讀取，照畫面現在的狀態再按一次。",
    "SLACK_TOKEN_REFUSED": "Slack 沒有用這個 token 建立 app。請貼「Access Token」（xoxe.xoxp- 開頭），不是 Refresh Token；過期或用過了，請到 Slack 重新產生一個。FA 沒有保存剛才貼的內容。",
    "SLACK_LINK_UNKNOWN": "還不確定這次有沒有生效。請重新讀取；沒有變的話，再按一次就好。如果剛才是在建立 app，請先到 Slack 的 app 頁看有沒有多一個 FA，有就刪掉，再產生新的 token。",
    "SLACK_LINK_INPUT_INVALID": "這個操作的格式不符；沒有送出。",
    "SLACK_LINK_RESPONSE_INVALID": "Slack 連結的回應格式不符；不當成完成，請重新讀取。",
}


class SlackLinkSettings:
    def __init__(self, console):
        self.console = console
        self.adapter = PullAdapter(console.config, console.backend)
        self.agent_id = RoutineSettings(console).agent_id

    def _send(self, method, token, body=None):
        try:
            raw, headers = self.adapter.send(method, PREFIX + self.agent_id + "/link", body, token)
        except ConsoleError as error:
            # The API folds its own codes by status; here the owner is told the likely meaning of each.
            code = {403: "SLACK_LINK_OWNER_ONLY", 404: "SLACK_UNAVAILABLE", 409: "SLACK_LINK_CHANGED",
                    422: "SLACK_TOKEN_REFUSED", 503: "SLACK_LINK_UNKNOWN"}.get(error.upstream_status)
            if code is None:
                raise
            raise ConsoleError(code, 403 if error.upstream_status == 403 else 409, error.upstream_status) from None
        require(headers.get("cache-control") == "no-store", "SLACK_LINK_RESPONSE_INVALID", 502)
        view = decode(LinkView, raw, "SLACK_LINK_RESPONSE_INVALID")
        require(view.agent_id == self.agent_id, "SLACK_LINK_RESPONSE_INVALID", 502)
        return {**view.model_dump(mode="json"), "schema_version": "fa-console-slack-link-v1",
                "can_manage": bool(self.console.vault.allows("Behavior.Approve"))}

    def read(self):
        return self._send("GET", owner_token(self.console, "SLACK_LINK_OWNER_ONLY"))

    def change(self, data):
        try:
            command = LinkChange.model_validate_json(json.dumps(data))
        except (ValueError, TypeError):
            raise ConsoleError("SLACK_LINK_INPUT_INVALID", 400) from None
        body = command.model_dump(mode="json")
        if command.token is not None:
            # The dump masks the token; only this one outgoing body carries it.
            body["token"] = command.token.get_secret_value()
        return self._send("POST", owner_token(self.console, "SLACK_LINK_OWNER_ONLY", write=True), body)


def install_slack_link_routes(app, requested_console):
    from fastapi import Depends, Request
    from starlette.concurrency import run_in_threadpool

    from .console_routes import read_json_input, require_no_input

    @app.get(PATH)
    async def link(request: Request, console=Depends(requested_console)):
        await require_no_input(request)
        return await run_in_threadpool(SlackLinkSettings(console).read)

    @app.post(PATH)
    async def change(request: Request, console=Depends(requested_console)):
        body = await read_json_input(request, 2048, lambda value: type(value) is dict, "SLACK_LINK_INPUT_INVALID")
        return await run_in_threadpool(SlackLinkSettings(console).change, body)
