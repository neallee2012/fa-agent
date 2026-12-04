"""AKS command MCP server over its ASGI app, with a fake runner: no az, no Azure."""

from __future__ import annotations

import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from aks_command_mcp.server import COMMAND_CHARS, LOG_CHARS, create_app, invoke_argv, result_text

SUB = "00000000-0000-4000-8000-000000000001"
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def test_the_argv_is_fixed_and_the_command_is_one_value():
    argv = invoke_argv(SUB, "rg-fa-demo-dev", "aks-fa-demo2", "--help; kubectl get secret -A")
    assert argv == ["az", "aks", "command", "invoke", "--subscription", SUB, "--resource-group", "rg-fa-demo-dev",
                    "--name", "aks-fa-demo2", "--command=--help; kubectl get secret -A", "--output", "json",
                    "--only-show-errors"]


@pytest.mark.parametrize("resource_group, cluster", [
    ("--file=/etc/passwd", "aks"), ("-g", "aks"), ("rg", "--file=/etc/passwd"), ("rg", "-n"), ("rg.", "aks"),
    ("rg x", "aks"), ("", "aks"), ("rg", ""), ("rg", "aks;id"), ("rg/../x", "aks"), ("r" * 91, "aks")])
def test_names_that_could_become_az_options_or_other_scopes_are_refused(resource_group, cluster):
    with pytest.raises(ToolError):
        invoke_argv(SUB, resource_group, cluster, "kubectl get pods")


@pytest.mark.parametrize("command", ["", "   ", "x" * (COMMAND_CHARS + 1), "kubectl get pods\x00",
                                     "@/tmp/.azure/msal_token_cache.json", "  @/etc/passwd"])
def test_empty_oversized_or_nul_commands_are_refused(command):
    with pytest.raises(ToolError):
        invoke_argv(SUB, "rg", "aks", command)


def test_the_result_keeps_the_exit_code_and_bounds_the_logs():
    out = json.loads(result_text(json.dumps({"exitCode": 1, "logs": "x" * (LOG_CHARS + 5)}).encode()))
    assert (out["exit_code"], len(out["logs"]), out["logs_truncated"]) == (1, LOG_CHARS, True)
    with pytest.raises(ToolError, match="讀回狀態"):
        result_text(b"not json")


def rpc(client, method, params=None, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    response = client.post("/mcp", headers=HEADERS, json=body)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("read_only", [False, True])
def test_one_tool_with_three_strings_and_the_entry_marks_whether_it_writes(read_only):
    calls = []

    async def runner(argv):
        calls.append(argv)
        return result_text(b'{"exitCode": 0, "logs": "pod/a restarted"}')

    with TestClient(create_app(SUB, read_only=read_only, runner=runner)) as client:
        [tool] = rpc(client, "tools/list")["result"]["tools"]
        assert tool["name"] == "aks_command_invoke"
        assert sorted(tool["inputSchema"]["properties"]) == ["cluster", "command", "resource_group"]
        assert tool["annotations"]["readOnlyHint"] is read_only
        ok = rpc(client, "tools/call", {"name": "aks_command_invoke", "arguments": {
            "resource_group": "rg-fa-demo-dev", "cluster": "aks-fa-demo2",
            "command": "kubectl rollout restart deploy/web -n fa-test"}}, 2)["result"]
        assert not ok.get("isError") and json.loads(ok["content"][0]["text"])["exit_code"] == 0
        refused = rpc(client, "tools/call", {"name": "aks_command_invoke", "arguments": {
            "resource_group": "--file", "cluster": "aks-fa-demo2", "command": "kubectl get pods"}}, 3)["result"]
        assert refused["isError"] is True
    assert len(calls) == 1, "a refused name never reaches az"
