"""Code-owned references for the Team connectors FA can add; not a connector catalog and never a token store.

Each ``ConnectorRef`` keeps only what FA must write and Foundry does not provide: the server URL, how its project
connection authenticates, and which tools are reads or writes. Tool descriptions and schemas come from the
toolbox's ``tools/list``, plus an entry's fixed ``tool_notes``; a tool in neither list stays closed until a PR
classifies it. SDK-independent.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .behavior_wire import WireModel
from .team_mcp_wire import ApprovalSetting, ServerLabel, TeamToolName, _check_server_url


class ConnectorEntry(WireModel):
    """One toolbox MCP entry: ``require_approval`` is per server, so reads and writes are separate entries.
    ``tool_notes`` adds a fixed usage note to a tool's listed description where the server's own schema misleads."""

    server_label: ServerLabel
    allowed_tools: Annotated[tuple[TeamToolName, ...], Field(min_length=1, max_length=32)]
    default_approval: ApprovalSetting
    tool_notes: Mapping[TeamToolName, Annotated[str, Field(min_length=1, max_length=400)]] = {}

    @model_validator(mode="after")
    def notes_for_allowed_tools(self):
        if not set(self.tool_notes) <= set(self.allowed_tools):
            raise ValueError("a tool note names a tool outside allowed_tools")
        return self


class CustomOAuth2(WireModel):
    """A Foundry ``OAuth2`` project connection with the deployment's own OAuth app. ``app_setting`` names the API
    environment variable holding the app's client ID; the client secret is never configured or stored by FA.
    Without endpoints the app is an Entra app at the signed-in tenant's authority; with them, another provider's."""

    kind: Literal["custom_oauth2"] = "custom_oauth2"
    app_setting: Annotated[str, Field(pattern=r"^FA_CONNECTOR_[A-Z0-9_]{1,40}$")]
    scopes: Annotated[tuple[Annotated[str, Field(min_length=1, max_length=256)], ...], Field(min_length=1)]
    authorization_url: str | None = None
    token_url: str | None = None
    # None: Foundry refreshes at token_url.
    refresh_url: str | None = None

    @model_validator(mode="after")
    def provider_endpoints(self):
        if (self.authorization_url is None) != (self.token_url is None) or (
                self.refresh_url is not None and self.token_url is None):
            raise ValueError("a provider's authorization and token URLs are set together")
        for url in (self.authorization_url, self.token_url, self.refresh_url):
            if url is not None:
                _check_server_url(url)
        return self


ConnectorId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]{0,15}$")]


class ConnectorRef(WireModel):
    id: ConnectorId
    display_name: str
    server_url: str
    authentication: CustomOAuth2
    read: ConnectorEntry
    # None: the server lists no write tools, so the toolbox has only the read entry.
    write: ConnectorEntry | None
    revoke_url: str
    disclosure: str
    # False: FA_NETWORK_MODE=private refuses adding or re-enabling it (ADR-0010).
    private_network: bool = True

    @model_validator(mode="after")
    def distinct_entries(self):
        _check_server_url(self.server_url)
        if self.write is None:
            return self
        if self.read.server_label == self.write.server_label:
            raise ValueError("read and write are separate toolbox entries")
        if set(self.read.allowed_tools) & set(self.write.allowed_tools):
            raise ValueError("a tool is either a read or a write")
        return self

    @property
    def entries(self) -> tuple[ConnectorEntry, ...]:
        return (self.read,) if self.write is None else (self.read, self.write)


TEAMS = ConnectorRef(
    id="teams",
    display_name="Microsoft Teams",
    server_url="https://workiq.svc.cloud.microsoft/mcp",
    authentication=CustomOAuth2(
        app_setting="FA_CONNECTOR_TEAMS_CLIENT_ID",
        scopes=("api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask", "offline_access")),
    read=ConnectorEntry(
        server_label="teams_read",
        allowed_tools=("fetch", "fetch_blob", "get_schema", "list_agents", "search_paths"),
        default_approval="never"),
    # The server marks call_function readOnlyHint=true, but it calls an arbitrary function URL; ask hands work to
    # another Work IQ agent that may act. Both stay writes.
    write=ConnectorEntry(
        server_label="teams_write",
        allowed_tools=("ask", "call_function", "create_entity", "delete_entity", "do_action", "update_entity"),
        default_approval="always",
        # get_schema lists the message body as itemBody with "@odata.type"; Teams answers that with 400 (dev 2026-10-10).
        tool_notes={"create_entity": (
            'To post a Teams chat or channel message: parentUrl ends with /messages; jsonBody is '
            '{"body":{"contentType":"text" or "html","content":"..."}}. Do not put @odata.type inside body '
            '(Teams rejects it with 400).')}),
    revoke_url="https://entra.microsoft.com",
    disclosure=("Microsoft Teams 經 Work IQ 連線。Agent 能讀取的不只 Teams，也可能包含你的 Microsoft 365 "
                "郵件與檔案。"),
    # Work IQ is not supported in a network-isolated project (ADR-0010, toolbox network isolation docs).
    private_network=False,
)

# ADR-0019: Microsoft's hosted ARM MCP server (public preview), acting with the consenting account's delegated Azure
# permissions; that account's role assignments are the scope. Tool names match the server's tools/list (ArmMcpService
# 1.347.0.0, read 2026-12-02); start_pricesheet_download and get_pricesheet_status stay closed. The URL ends in "/"
# because Foundry stores a root URL that way and connector_servers compares it exactly (dev read-back 2026-12-03).
ARM = ConnectorRef(
    id="arm",
    display_name="Azure Resource Manager",
    server_url="https://mcp.management.azure.com/",
    authentication=CustomOAuth2(
        app_setting="FA_CONNECTOR_ARM_CLIENT_ID",
        scopes=("api://22bfbae3-f4e7-485f-be43-8cee15065084/MCP.Access", "offline_access")),
    read=ConnectorEntry(
        server_label="arm_read",
        allowed_tools=(
            "generate_query", "validate_query", "execute_query", "get_resource", "list_resource_and_action_types",
            "get_resource_type_schema", "get_resource_action_schema", "whatif_deployment", "get_deployment_status",
            "get_async_operation_status", "query_costs", "query_aks_costs", "get_retail_prices"),
        default_approval="never"),
    write=ConnectorEntry(
        server_label="arm_write",
        allowed_tools=("create_or_update_resource_group", "create_or_update_resource", "execute_resource_action",
                       "create_deployment", "cancel_deployment"),
        default_approval="always",
        # tools/list + successful 2026-12-03 writes use ResourceGroup scope; scope.type Resource repeats the path
        # and ARM returns BadRequest "The request URL is not valid" (dev 2026-12-06).
        tool_notes={
            "execute_resource_action": (
                'request.scope={"type":"ResourceGroup","subscriptionId":"...","resourceGroupName":"..."}; '
                'name the resource only via request.providerNamespace and '
                'request.resourceSegments=[{resourceType,resourceName}]. Never scope.type="Resource" or put the '
                'resource in scope. Set request.actionName and request.apiVersion. On BadRequest "The request URL '
                'is not valid", do not retry by changing api-version; report.'),
            "create_or_update_resource": (
                'request.scope={"type":"ResourceGroup","subscriptionId":"...","resourceGroupName":"..."}; '
                'name the resource only via request.providerNamespace and '
                'request.resourceSegments=[{resourceType,resourceName}]. Never scope.type="Resource" or put the '
                'resource in scope. Set request.apiVersion and request.body. On BadRequest "The request URL is '
                'not valid", do not retry by changing api-version; report.')}),
    revoke_url="https://entra.microsoft.com",
    disclosure=("Azure Resource Manager 用同意連線的那個 Microsoft 帳號的 Azure 權限讀取和變更資源。"
                "Agent 能讀到、改到的範圍等於那個帳號的權限，請用只有需要範圍權限的帳號同意。"),
    # Public endpoint; toolbox reach to it in private mode is unverified (ADR-0019 section 2).
    private_network=False,
)

# ADR-0025 option C: GitHub's remote MCP server with a user access token from a GitHub App the Team owner creates, so
# the token reaches only the App's read-only permissions on the repos it is installed on. /x/all/readonly lists no
# write tools, so there is no write entry. The URL has a path, so no trailing "/" (only ARM's root URL read back with
# one; Teams' /mcp reads back as written); unverified on GitHub. Tools: github-mcp-server v2.3.0 tools/list, all
# readOnlyHint=true (local run 2026-12-07); the remote list may differ.
GITHUB = ConnectorRef(
    id="github",
    display_name="GitHub",
    server_url="https://api.githubcopilot.com/mcp/x/all/readonly",
    authentication=CustomOAuth2(
        app_setting="FA_CONNECTOR_GITHUB_CLIENT_ID",
        # GitHub Apps ignore OAuth scopes; the field requires one. Whether Foundry refreshes GitHub's 8-hour user
        # tokens at refresh_url is unverified (ADR-0025: overnight alert run).
        scopes=("offline_access",),
        authorization_url="https://github.com/login/oauth/authorize",
        token_url="https://github.com/login/oauth/access_token",
        refresh_url="https://github.com/login/oauth/access_token"),
    read=ConnectorEntry(
        server_label="github_read",
        allowed_tools=(
            "actions_get", "actions_list", "get_job_logs", "get_commit", "list_commits", "search_commits",
            "get_file_contents", "search_code", "list_branches", "list_tags", "get_tag", "get_latest_release",
            "get_release_by_tag", "list_releases", "pull_request_read", "list_pull_requests", "search_pull_requests",
            "issue_read", "list_issues", "search_issues"),
        default_approval="never"),
    write=None,
    # The account's "Authorized GitHub Apps" page, where the user access token is revoked.
    revoke_url="https://github.com/settings/apps/authorizations",
    disclosure=("GitHub 用同意連線的那個 GitHub 帳號讀取，範圍再受你建立的 GitHub App 限制：只有 App 的唯讀權限，"
                "只限 App 安裝的 repo（由你選定）。Agent 不能寫入。"),
    private_network=False,
)

CONNECTORS = MappingProxyType({ref.id: ref for ref in (TEAMS, ARM, GITHUB)})
