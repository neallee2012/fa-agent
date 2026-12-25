"""Approval-card target lines for a toolbox call: connector URL keys, and an ARM resource ID.

Workbench and Teams both show the same lines. The ARM id is built from ``request.scope`` and
``request.resourceSegments`` (ADR-0019, Neal 2026-12-04) so the VM name and resource group are visible
without opening the full arguments JSON.
"""

import re

TOOLBOX_TARGET_KEYS = ("parentUrl", "entityUrl", "actionUrl", "functionUrl")
TARGET_PREFIX = "目標（路徑／ID，未換成名稱）："
_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def arm_resource_id(request):
    """Canonical ARM id, or None when scope / segments are missing or not strings."""
    if not isinstance(request, dict):
        return None
    scope = request.get("scope")
    if not isinstance(scope, dict):
        return None
    subscription = scope.get("subscriptionId")
    if not isinstance(subscription, str) or not subscription:
        return None
    parts = ["/subscriptions", subscription]
    group = scope.get("resourceGroupName")
    if isinstance(group, str) and group:
        parts.extend(["resourceGroups", group])
    namespace = request.get("providerNamespace")
    segments = request.get("resourceSegments")
    if segments is None and not (isinstance(namespace, str) and namespace):
        return "/".join(parts) if len(parts) >= 4 else None
    if not (isinstance(namespace, str) and namespace and isinstance(segments, list) and segments):
        return None
    parts.extend(["providers", namespace])
    for segment in segments:
        if not isinstance(segment, dict):
            return None
        kind, name = segment.get("resourceType"), segment.get("resourceName")
        if not isinstance(kind, str) or not kind or not isinstance(name, str) or not name:
            return None
        parts.extend([kind, name])
    return "/".join(parts)


def arm_resource_names(request):
    """The names in an ARM target that its owner would know: each resource's, or the group's when the target is the whole
    group. Left out: GUIDs, and names too long for the one sentence the assistant writes for the owner."""
    if arm_resource_id(request) is None:
        return ()
    segments = request.get("resourceSegments")
    names = [segment["resourceName"] for segment in segments] if segments else [request["scope"]["resourceGroupName"]]
    return tuple(name for name in names if len(name) <= 100 and not _GUID.fullmatch(name))


def arm_resource_hint(request, shape="{name}，{group}"):
    """Compact 'name，rg' (or the ARM id) for the summary line, or empty when there is no ARM target."""
    identifier = arm_resource_id(request)
    if identifier is None:
        return ""
    scope = request.get("scope") if isinstance(request, dict) else None
    group = scope.get("resourceGroupName") if isinstance(scope, dict) else None
    segments = request.get("resourceSegments") if isinstance(request, dict) else None
    name = None
    if isinstance(segments, list) and segments and isinstance(segments[-1], dict):
        value = segments[-1].get("resourceName")
        if isinstance(value, str) and value:
            name = value
    if name and isinstance(group, str) and group:
        return shape.format(name=name, group=group)
    return identifier


def toolbox_target_lines(arguments):
    """One '目標…' line per connector URL, then one for the ARM resource id when present."""
    arguments = arguments if isinstance(arguments, dict) else {}
    lines = []
    for key in TOOLBOX_TARGET_KEYS:
        value = arguments.get(key)
        if isinstance(value, str):
            lines.append(TARGET_PREFIX + value)
    identifier = arm_resource_id(arguments.get("request"))
    if identifier is not None:
        lines.append(TARGET_PREFIX + identifier)
    return lines
