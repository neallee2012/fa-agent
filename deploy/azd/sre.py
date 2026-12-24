"""FA_ENABLE_SRE=1: the settings and the Entra app the Azure Monitor alert path needs (ADR-0018, ADR-0028).

Off by default; off, nothing here changes the profile. On:
- apply() adds the alert settings to the API and the detached approval cards to API and Hosted;
- prepare() makes the audience-only app whose token an action group's secure webhook sends. Steps and the role an admin
  needs: https://learn.microsoft.com/azure/azure-monitor/alerts/action-groups#configure-authentication-for-secure-webhook
  (page updated 2026-07-29). Two FA measurements differ from that page (ADR-0018 appendix B): the AZNS principal and
  the person creating the action group must both own the app, which the page's script does not do, and v1 tokens are enough.
It runs as the person deploying. Without the right it writes a script for an Entra admin and stops; the API identity
never gets a permission to assign app roles.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import entra

FLAG, ARM_CLIENT = "FA_ENABLE_SRE", "FA_CONNECTOR_ARM_CLIENT_ID"
AZNS_APP_ID = "461e8683-5575-4561-ac7f-899cc907d62a"  # Microsoft's "AZNS AAD Webhook", the same in every tenant
ROLE = "ActionGroupsSecureWebhook"
ADMIN_SCRIPT = Path(__file__).resolve().parent / "alert-app-admin.ps1"
API_SETTINGS = {
    "FA_ALERT_INGRESS": "1",
    "FA_ALERT_RESULT_NOTICE": "1",
    # At least the longest FA_HOSTED_IDLE_TIMEOUT_SECONDS (3600); ci_deploy.api_alert_retry_cap checks it.
    "FA_ALERT_RETRY_BACKOFF_MAX_SECONDS": "3900",
    "FA_ALERT_VERIFY_WINDOW_MINUTES": "30",
    "FA_NATIVE_HITL_DETACHED_EXECUTOR": "1",
}


def enabled(values: Mapping[str, str]) -> bool:
    """Whether SRE is on; stops when it is on without the one value only the customer can give."""
    value = (values.get(FLAG) or "").strip().lower()
    if value not in {"", "0", "1", "true", "false"}:
        raise SystemExit(f"{FLAG} 只能設成 1 或 0。")
    if value not in {"1", "true"}:
        return False
    if not (values.get(ARM_CLIENT) or "").strip():
        raise SystemExit(f"{FLAG}=1 還缺 {ARM_CLIENT}：請先用 azd env set 填入 Azure 連接器那個 Entra app 的 client ID。")
    return True


def apply(values: Mapping[str, str], profile: dict[str, Any]) -> None:
    if not enabled(values):
        return
    for key in ("FA_ALERT_AUDIENCE", "FA_ALERT_AZNS_OID"):
        if not values.get(key):
            raise SystemExit(f"{FLAG}=1 還缺 {key}：請執行 azd deploy，它會建好告警用的 Entra app 並填入這個值。")
        profile["api_environment"][key] = values[key]
    profile["api_environment"].update(API_SETTINGS)
    for agent in profile["agents"]:
        if agent["kind"] == "assistant":
            agent["hosted_environment"]["FA_NATIVE_HITL_DETACHED"] = "1"


def unique_name(environment: str, subscription_id: str, resource_group: str) -> str:
    return f"fa-alert-{environment}-{entra.environment_key(subscription_id, resource_group)}"


def made_apps(ctx: Any) -> list[str]:
    """The Entra app `azd down` also removes: none when SRE was never on. A mistyped flag must not stop a teardown."""
    if not (ctx.get("FA_ALERT_APP_OBJECT_ID") or ctx.get(FLAG, "0") != "0"):
        return []
    return [unique_name(ctx.env, ctx.need("AZURE_SUBSCRIPTION_ID"), ctx.group)]


def app_body(environment: str, unique: str) -> dict[str, Any]:
    return {
        "displayName": f"FA Alerts ({environment})",
        "signInAudience": "AzureADMyOrg",
        "api": {"requestedAccessTokenVersion": 1},  # v2 would put the app ID, not the api:// URI, in `aud`
        "appRoles": [{"id": entra.scope_id(unique, ROLE), "value": ROLE, "displayName": ROLE, "isEnabled": True,
                      "description": f"Azure Monitor action groups may call the FA alert ingress of {environment}.",
                      "allowedMemberTypes": ["Application"]}],
    }


def _role_id(app: Mapping[str, Any]) -> str | None:
    return next((role["id"] for role in app.get("appRoles") or [] if role.get("value") == ROLE
                 and role.get("isEnabled") and "Application" in role.get("allowedMemberTypes", [])), None)


def ensure(graph: entra.Graph, environment: str, unique: str, team_owner: str) -> dict[str, str]:
    """Read each fact and write only what is missing, so a rerun by someone who may only read still passes."""
    try:
        app = graph("GET", f"/applications(uniqueName='{unique}')", None, {})
    except LookupError:
        app = {}
    if _role_id(app) is None or (app.get("api") or {}).get("requestedAccessTokenVersion") not in (None, 1):
        app = entra.upsert_application(graph, unique, app_body(environment, unique))
    audience, uris = f"api://{app['appId']}", app.get("identifierUris") or []
    if audience not in uris:
        graph("PATCH", f"/applications/{app['id']}", {"identifierUris": [*uris, audience]}, {})
    resource = entra.ensure_service_principal(graph, app["appId"])["id"]
    azns = entra.ensure_service_principal(graph, AZNS_APP_ID)["id"]
    owners = f"/applications/{app['id']}/owners"
    owned_by = {item["id"] for item in graph("GET", f"{owners}?$select=id", None, {})["value"]}
    # Azure Monitor refuses a secure webhook unless AZNS and the person creating the action group both own the app.
    for principal in (azns, team_owner):
        if principal not in owned_by:
            graph("POST", f"{owners}/$ref",
                  {"@odata.id": f"https://graph.microsoft.com/v1.0/directoryObjects/{principal}"}, {})
    wanted = {"principalId": azns, "resourceId": resource, "appRoleId": _role_id(app)}
    assigned = f"/servicePrincipals/{resource}/appRoleAssignedTo"
    if not any(wanted.items() <= item.items() for item in graph("GET", assigned, None, {})["value"]):
        graph("POST", assigned, wanted, {})
    return {"FA_ALERT_AUDIENCE": audience, "FA_ALERT_AZNS_OID": azns, "FA_ALERT_APP_OBJECT_ID": app["id"]}


def admin_script(folder: Path, tenant: str, environment: str, unique: str, team_owner: str) -> Path:
    """The whole setup as one file for an admin without this repo; it holds names only, no secret."""
    text = ADMIN_SCRIPT.read_text(encoding="utf-8")
    for mark, value in (("@@TENANT@@", tenant), ("@@UNIQUE_NAME@@", unique),
                        ("@@TEAM_OWNER@@", team_owner),
                        ("@@APP_BODY@@", json.dumps(app_body(environment, unique), indent=2))):
        text = text.replace(mark, value)
    path = folder / ADMIN_SCRIPT.name
    path.write_text(text, encoding="utf-8-sig")  # Windows PowerShell 5.1 reads a file without BOM as ANSI
    return path


def prepare(ctx: Any) -> None:
    """At the start of every deploy, before anything else is written. `ctx` is fa_azd.Context."""
    if not enabled(ctx.values):
        return
    tenant = ctx.need("AZURE_TENANT_ID")
    # ctx.graph uses the default account of `az`, which a later `azd deploy` may run from another shell.
    if [item["id"] for item in ctx.graph("GET", "/organization?$select=id", None, {})["value"]] != [tenant]:
        raise SystemExit("az 目前登入的租用戶和 AZURE_TENANT_ID 不同：請先 az login --tenant 到這個環境的租用戶。")
    unique = unique_name(ctx.env, ctx.need("AZURE_SUBSCRIPTION_ID"), ctx.group)
    team_owner = ctx.need("FA_TEAM_OWNER_OID").lower()
    try:
        found = ensure(ctx.graph, ctx.env, unique, team_owner)
    except entra.GraphForbidden as error:
        path = admin_script(ctx.work, tenant, ctx.env, unique, team_owner)
        raise SystemExit(
            f"FA: 這個帳號不能完成告警用的 Entra 設定（{error}）。請把 {path} 交給 Entra 管理員（Application "
            f"Administrator）執行，做法寫在檔案開頭。執行完再跑 `{ctx.resume}` 就會接續。如果管理員已經執行成功，"
            "卻還停在這裡，表示這個帳號讀不到應用程式設定，請管理員給它 Directory Readers。") from None
    except LookupError:
        raise SystemExit(f"FA: Entra 剛建立的物件還讀不到。請等一分鐘再跑 `{ctx.resume}`，會從缺的那一步接續。") from None
    for key, value in found.items():
        ctx.set(key, value)
    print("FA: 告警用的 Entra app 已就緒。", flush=True)


def manual_steps(ctx: Any) -> None:
    if not enabled(ctx.values):
        return
    print(f"""FA: 告警入口的設定已部署。還要人做的事：
1. 準備一個專用的同意帳號，只在要管的資源群組給 Contributor。它的權限就是助理修復能動到的範圍。
2. 主人在工作台的 Connectors 加入 Azure，在 Connect 卡用這個同意帳號登入同意。
3. 主人在工作台打開助理 A 的 ⚙ 設定，在「告警」分頁建立告警綁定，複製 webhook 網址。
4. 在 Azure 建 action group，動作選 Secure Webhook，開啟 common alert schema。
   Object ID 填 {ctx.get('FA_ALERT_APP_OBJECT_ID')}，URI 填第 3 步複製的 webhook 網址。
   建的人要是這個 app 的 owner。Team 主人已經是；換別人建時，主人先執行：
   az ad app owner add --id {ctx.get('FA_ALERT_APP_OBJECT_ID')} --owner-object-id <那個人的 object ID>
5. 建告警規則並接上這個 action group。要用會自動解除的指標或記錄規則；活動記錄規則不會送出解除，事件無法自動結案。""",
          flush=True)
    if (ctx.get("FA_ENABLE_TEAMS") or "").strip().lower() not in {"1", "true"}:
        print("FA: 注意：FA_ENABLE_TEAMS 沒有開。SRE 的批准卡和處理結果要靠 Teams 送給主人，沒接 Teams 時主人不會收到通知，"
              "修復後 30 分鐘的觀察也不會執行。卡片仍可在工作台決定。",
              flush=True)
