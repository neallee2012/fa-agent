"""ADR-0019 section 8: an arm connector call that would take out a secret is refused before any card or send.

Offline: the toolbox is the httpx MockTransport from test_native_toolbox; the HITL path is the real runtime with
the real HITL API from test_native_toolbox_approval. Argument shapes follow the ARM MCP tools/list read 2026-12-02.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from shared_context import native_toolbox
from shared_context.m2_copilot import ToolFailure
from shared_context.native_hitl_runtime import NativeHitlRuntime
from shared_context.native_hitl_wire import NativeHitlPendingQuery
from shared_context.team_connector_wire import connector_entry_id
from shared_context.team_mcp_wire import TeamMcpServer, toolbox_grant
from test_m3_auth import jwk_client, signing_key  # noqa: F401  (fixtures)
from test_native_hitl import hitl  # noqa: F401  (fixture)
from test_native_toolbox import ENDPOINT, SCHEMA, Toolbox, bind, call, context
from test_native_toolbox_approval import permit, setup

SUB = "00000000-0000-4000-8000-000000000001"
SCOPE = {"type": "ResourceGroup", "subscriptionId": SUB, "resourceGroupName": "rg-fa-demo-dev"}
TARGET = {"subscriptionId": SUB, "resourceGroupName": "rg-fa-demo-dev", "deploymentName": "d1"}
KEYS_OUTPUT = {"outputs": {"k": {"type": "string", "value": "[listKeys(resourceId('Microsoft.Storage/storageAccounts', 's'), '2023-05-01').keys[0].value]"}}}


def action(name, *, provider="Microsoft.Compute", segments=(("virtualMachines", "vm-fa-demo2"),)):
    return {"request": {"actionName": name, "scope": SCOPE, "providerNamespace": provider, "apiVersion": "2024-07-01",
                        "resourceSegments": [{"resourceType": t, "resourceName": n} for t, n in segments]}}


def deployment(template):
    return {"request": {"targetScope": TARGET, "definition": {"properties": {"mode": "Incremental", "template": template}}}}


def put_deployment(template):
    return {"request": {"scope": SCOPE, "providerNamespace": "Microsoft.Resources", "apiVersion": "2024-03-01",
                        "resourceSegments": [{"resourceType": "deployments", "resourceName": "d1"}],
                        "body": {"properties": {"mode": "Incremental", "template": template}}}}


REFUSED = [
    ("execute_resource_action", action("listKeys", provider="Microsoft.Storage", segments=(("storageAccounts", "s"),))),
    ("execute_resource_action", action("ListClusterAdminCredential", provider="Microsoft.ContainerService",
                                       segments=(("managedClusters", "aks-fa-demo2"),))),
    ("execute_resource_action", action(" regenerateKey ")),
    ("execute_resource_action", action("/listKeys")),
    ("execute_resource_action", action("config/appsettings/list")),
    ("execute_resource_action", {"request": {"scope": SCOPE}}),
    ("execute_resource_action", {"request": {**action("restart")["request"], "ActionName": "listKeys"}}),
    ("create_deployment", deployment({"resources": [{"type": "Microsoft.Resources/deployments", "name": "n",
                                                     "properties": {"templateLink": {"uri": "https://x.test/t.json"}}}]})),
    ("create_deployment", deployment(KEYS_OUTPUT)),
    ("whatif_deployment", deployment(KEYS_OUTPUT)),
    ("whatif_deployment", deployment(json.dumps(KEYS_OUTPUT).replace("listKeys", "\\u006cistKeys"))),
    ("create_deployment", deployment({"outputs": {"c": {"value": "[LISTACCOUNTSAS ('x', '1', parameters('p'))]"}}})),
    ("create_or_update_resource", put_deployment(KEYS_OUTPUT)),
]
ALLOWED = [
    ("execute_resource_action", action("restart")),
    ("execute_resource_action", action("runCommand", provider="Microsoft.ContainerService",
                                       segments=(("managedClusters", "aks-fa-demo2"),))),
    ("create_deployment", deployment({"resources": [{"type": "Microsoft.Network/publicIPAddresses", "name": "ip"}]})),
    ("create_or_update_resource", {"request": {**action("x")["request"], "body": {"tags": {"note": "list(1)"}}}}),
    ("get_resource", {"resourceId": "/subscriptions/x/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/s"
                                    "/listKeys"}),
]


@pytest.fixture(autouse=True)
def platform(monkeypatch):
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", ENDPOINT)
    monkeypatch.setattr(native_toolbox, "_CALLS", native_toolbox._Calls())
    monkeypatch.setattr(native_toolbox, "_DECLINED", set())


@pytest.mark.parametrize("raw, arguments", REFUSED)
def test_secret_fetches_are_recognised(raw, arguments):
    assert native_toolbox._arm_fetches_secret(raw, arguments) is True


@pytest.mark.parametrize("raw, arguments", ALLOWED)
def test_other_calls_pass_the_check(raw, arguments):
    assert native_toolbox._arm_fetches_secret(raw, arguments) is False


def arm_grant(label, tools):
    server = TeamMcpServer(server_label=label, server_url="https://mcp.management.azure.com/", allowed_tools=tools,
                           version="v1")
    return toolbox_grant(connector_entry_id(label), "fa-connector-team-one-arm", server)


def listed(label, tools, approval="never"):
    meta = {"tool_configuration": {"type": "mcp", "server_label": label, "require_approval": approval}}
    return [{"name": f"{label}___{tool}", "description": tool, "inputSchema": SCHEMA, "_meta": meta} for tool in tools]


def test_without_hitl_a_never_tool_refuses_a_secret_fetch_without_sending_it_and_another_source_is_unaffected():
    arm = arm_grant("arm_read", ("whatif_deployment",))
    other = toolbox_grant("team-mcp-team-one-ops", "fa-team-team-one", TeamMcpServer(
        server_label="ops", server_url="https://ops.example.test/mcp", allowed_tools=("whatif_deployment",),
        version="v1"))
    toolbox = Toolbox(listed("arm_read", ("whatif_deployment",)) + listed("ops", ("whatif_deployment",)))
    tools = bind(toolbox, context(grants=(arm, other)))
    for template in (KEYS_OUTPUT, json.dumps(KEYS_OUTPUT)):
        with pytest.raises(ToolFailure) as refused:
            call(tools[arm.tools[0]][0], deployment(template), f"call-{type(template).__name__}")
        assert refused.value.public_code == "NATIVE_HITL_SECRET_REFUSED"
        assert "沒有出卡，也沒有執行" in refused.value.public_message
    assert toolbox.calls == []
    call(tools[arm.tools[0]][0], deployment({"resources": []}), "call-plain")
    call(tools[other.tools[0]][0], deployment(KEYS_OUTPUT), "call-other")
    assert len(toolbox.calls) == 2


def test_binding_registers_the_check_only_for_arm_tools():
    arm = arm_grant("arm_write", ("execute_resource_action",))
    registered = {}
    ctx = context(grants=(arm,))
    ctx.hitl = SimpleNamespace(set_toolbox_approval=lambda name, approval: None,
                               refuse_toolbox_call=registered.__setitem__)
    bind(Toolbox(listed("arm_write", ("execute_resource_action",), "always")), ctx)
    [(name, check)] = registered.items()
    assert name == arm.tools[0] and check(action("listKeys")) and not check(action("restart"))


def test_with_hitl_a_refused_call_opens_no_card_and_a_harmless_one_still_waits_for_the_owner(hitl, tmp_path):
    case = setup(hitl, tmp_path, "always")
    case.gate.refuse_toolbox_call("WebIQ-web", lambda arguments: "listKeys" in json.dumps(arguments))

    async def run():
        await case.bind()
        # Bounded: without the check this call would wait for the owner instead of failing.
        refused = await asyncio.wait_for(permit(case, "call-secret", {"search_query": "listKeys"}), 5)
        page = await case.client.pending(NativeHitlPendingQuery(turn=case.gate.turn))
        waiting = asyncio.create_task(permit(case, "call-plain"))
        for _ in range(200):
            if (await case.client.pending(NativeHitlPendingQuery(turn=case.gate.turn))).references:
                break
            await asyncio.sleep(0.005)
        else:
            pytest.fail("a harmless call did not wait for the owner")
        waiting.cancel()
        return refused, page.references
    refused, references = asyncio.run(run())
    assert refused == (False, "NATIVE_HITL_SECRET_REFUSED") and references == ()
    assert case.toolbox.calls == [] and "call-secret" not in case.gate.calls
    assert isinstance(case.gate, NativeHitlRuntime)
