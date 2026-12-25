"""ADR-0019: the approval-card summary shows the ARM resource id from request.scope and resourceSegments."""

from types import SimpleNamespace

from shared_context.toolbox_card_targets import (
    arm_resource_hint, arm_resource_id, arm_resource_names, toolbox_target_lines,
)


SUB = "00000000-0000-4000-8000-000000000001"
SCOPE = {"type": "ResourceGroup", "subscriptionId": SUB, "resourceGroupName": "rg-fa-demo-dev"}
REQUEST = {
    "actionName": "restart", "scope": SCOPE, "providerNamespace": "Microsoft.Compute", "apiVersion": "2024-07-01",
    "resourceSegments": [{"resourceType": "virtualMachines", "resourceName": "vm-fa-demo2"}],
}
ARM = (f"/subscriptions/{SUB}/resourceGroups/rg-fa-demo-dev/providers/Microsoft.Compute"
       "/virtualMachines/vm-fa-demo2")


def test_arm_resource_id_joins_scope_and_segments():
    assert arm_resource_id(REQUEST) == ARM
    assert arm_resource_hint(REQUEST) == "vm-fa-demo2，rg-fa-demo-dev"
    assert toolbox_target_lines({"request": REQUEST}) == [f"目標（路徑／ID，未換成名稱）：{ARM}"]


def test_url_targets_stay_and_arm_id_is_appended():
    parent = "https://graph.example.test/v1.0/chats/19:fake-chat/messages"
    lines = toolbox_target_lines({"parentUrl": parent, "request": REQUEST})
    assert lines == [
        f"目標（路徑／ID，未換成名稱）：{parent}",
        f"目標（路徑／ID，未換成名稱）：{ARM}",
    ]


def test_malformed_or_missing_request_adds_no_arm_line():
    assert arm_resource_id(None) is None
    assert arm_resource_id({}) is None
    assert arm_resource_id({"scope": {"subscriptionId": SUB}}) is None
    assert arm_resource_hint({"scope": SCOPE, "resourceSegments": [{"resourceType": "virtualMachines"}]}) == ""
    assert toolbox_target_lines({"query": "x"}) == []
    assert toolbox_target_lines(None) == []


def test_nested_segments_and_subscription_scope():
    nested = {**REQUEST, "resourceSegments": [
        {"resourceType": "virtualMachines", "resourceName": "vm-fa-demo2"},
        {"resourceType": "extensions", "resourceName": "enablevmaccess"},
    ]}
    assert arm_resource_id(nested).endswith("/virtualMachines/vm-fa-demo2/extensions/enablevmaccess")
    assert arm_resource_names(nested) == ("vm-fa-demo2", "enablevmaccess")
    assert arm_resource_hint(nested) == "enablevmaccess，rg-fa-demo-dev"
    only_group = {"scope": SCOPE}
    assert arm_resource_id(only_group) == f"/subscriptions/{SUB}/resourceGroups/rg-fa-demo-dev"
    assert arm_resource_hint(only_group) == f"/subscriptions/{SUB}/resourceGroups/rg-fa-demo-dev"
    assert arm_resource_names(only_group) == ("rg-fa-demo-dev",) and arm_resource_names({"scope": {"subscriptionId": SUB}}) == ()


def test_a_guid_or_an_overlong_name_is_not_one_the_owner_would_know():
    for name in (SUB, "v" * 101):
        assert arm_resource_names({**REQUEST, "resourceSegments": [{"resourceType": "x", "resourceName": name}]}) == ()


def test_teams_summary_adds_the_vm_name_and_resource_group():
    from shared_context.native_teams_relay import _summary

    pending = SimpleNamespace(command=SimpleNamespace(action=SimpleNamespace(
        category="mcp", tool="execute_resource_action", arguments={"request": REQUEST})))
    assert _summary(pending) == "（execute_resource_action，vm-fa-demo2，rg-fa-demo-dev）"
    shell = SimpleNamespace(command=SimpleNamespace(action=SimpleNamespace(category="shell", tool="shell", arguments={})))
    assert _summary(shell) == "（shell）"


def test_teams_summary_does_not_require_arguments():
    from shared_context.native_teams_relay import _summary

    pending = SimpleNamespace(command=SimpleNamespace(action=SimpleNamespace(category="shell", tool="shell")))
    assert _summary(pending) == "（shell）"
