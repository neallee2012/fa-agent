"""AKS command MCP server (ADR-0019 section 5): one tool that runs ``az aks command invoke`` as this app's identity.

AKS runs the command in a temporary pod inside the cluster, and with managed Entra the CLI sends this identity's own
token for the cluster, so Azure RBAC for Kubernetes decides what the command may do. No other az subcommand is
reachable: the argv is fixed, never goes through a shell, and the model only fills the resource group, the cluster
and the command text. Inbound callers are checked by Container Apps authentication in front of this app, not here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

MCP_PATH = "/mcp"
# Azure naming rules. A name starting with "-" would be read by az as one of its own options: CLUSTER cannot start
# with it, RESOURCE_GROUP can, so invoke_argv refuses that explicitly.
RESOURCE_GROUP = re.compile(r"^[A-Za-z0-9_().-]{0,89}[A-Za-z0-9_()-]$")
CLUSTER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
COMMAND_CHARS = 8_000
LOG_CHARS = 48_000  # AKS caps command output at 512 kB; FA keeps a tool result well under 64K
ERROR_CHARS = 2_000
TIMEOUT_SECONDS = 240.0
_log = logging.getLogger(__name__)


def invoke_argv(subscription: str, resource_group: str, cluster: str, command: str) -> list[str]:
    if resource_group.startswith("-") or RESOURCE_GROUP.fullmatch(resource_group) is None:
        raise ToolError("resource_group 不是合法的資源群組名稱。")
    if CLUSTER.fullmatch(cluster) is None:
        raise ToolError("cluster 不是合法的 AKS 叢集名稱。")
    if not command.strip() or len(command) > COMMAND_CHARS or "\x00" in command:
        raise ToolError(f"command 要是 1～{COMMAND_CHARS} 字元的 kubectl 或 helm 指令。")
    if command.lstrip().startswith("@"):
        # az replaces an "--opt=@path" value with that file's content: a container file (az's token cache) would
        # become the command and come back in its output. Verified with az 2.89.1 on 2026-12-02.
        raise ToolError("command 不能以 @ 開頭。")
    # "--command=" keeps a command that starts with "-" as the value; nothing the model sends becomes an az option.
    return ["az", "aks", "command", "invoke", "--subscription", subscription, "--resource-group", resource_group,
            "--name", cluster, f"--command={command}", "--output", "json", "--only-show-errors"]


def result_text(stdout: bytes) -> str:
    try:
        data = json.loads(stdout)
        exit_code, logs = data["exitCode"], data.get("logs") or ""
    except (ValueError, KeyError, TypeError):
        raise ToolError("az aks command invoke 的回應格式無法辨識；指令可能已在叢集執行，先讀回狀態再決定。") from None
    truncated = len(logs) > LOG_CHARS
    return json.dumps({"exit_code": exit_code, "logs": logs[:LOG_CHARS], "logs_truncated": truncated},
                      ensure_ascii=False)


async def run_az(argv: list[str]) -> str:
    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise ToolError("az aks command invoke 逾時；指令可能已在叢集執行，先讀回狀態再決定要不要重送。") from None
    if process.returncode != 0:
        _log.warning("AKS_COMMAND_INVOKE_FAILED returncode=%s", process.returncode)
        detail = stderr.decode("utf-8", "replace").strip()[-ERROR_CHARS:]
        raise ToolError("az aks command invoke 失敗：" + detail)
    return result_text(stdout)


def create_app(subscription: str, *, read_only: bool, runner=run_az):
    server = FastMCP("fa-aks-command", stateless_http=True, json_response=True, log_level="WARNING",
                     streamable_http_path=MCP_PATH,
                     transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    access = ("這個入口在叢集內只有唯讀角色，寫入會被叢集拒絕。" if read_only
              else "這個入口能改叢集裡的資源（Secrets 除外），每次執行前主人都會看到完整指令。")

    @server.tool(
        name="aks_command_invoke",
        description=("在 AKS 叢集裡執行一個 kubectl 或 helm 指令（經 az aks command invoke，由叢集內的臨時 pod 執行，"
                     "約要 10～60 秒）。" + access + "回傳 exit_code 與輸出。"),
        annotations=ToolAnnotations(readOnlyHint=read_only, destructiveHint=not read_only, openWorldHint=False))
    async def aks_command_invoke(resource_group: str, cluster: str, command: str) -> str:
        return await runner(invoke_argv(subscription, resource_group, cluster, command))

    return server.streamable_http_app()
