"""Read back, one line per step, whether each onboarding step after `azd up` was done right (deploy/azd/README.md
#onboarding-check). Read only: every Azure, Graph, Foundry and FA API call is a GET.

  python deploy/azd/onboarding_check.py                                      the selected azd environment
  python deploy/azd/onboarding_check.py --config deploy/stage/stage.json     a deploy profile

CHECKS is the whole model. A check returns what it saw (通過), raises Wrong (沒過), or a read it needs raises Unreadable
(讀不到). A read says "it does not exist" only on the error code that means exactly that; any other failure is
Unreadable, so an unknown never passes and is never reported as a mistake. Exit 0 only when every check passes.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import io
import json
import re
import subprocess
import sys
import tempfile
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple
from urllib.parse import quote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fa_azd
import profile as fa_profile
from deployment_config import config_path, load_config

ARM = "https://management.azure.com"
GRAPH = "https://graph.microsoft.com"
STORAGE = "https://storage.azure.com"
AZNS_APP_ID = "461e8683-5575-4561-ac7f-899cc907d62a"  # Azure Monitor's first-party app, the same in every tenant
WEBHOOK_ROLE = "ActionGroupsSecureWebhook"
# Copies of shared_context values (deploy scripts never import it); test_onboarding_check pins them.
CHAT_PARTITION = "teams-chat-v1-{tenant}-{team}"
REACH_SCHEMA = "fa-teams-reach-v1"
WEBHOOK_PREFIX = "/alerts/v1/bindings/"
BINDING_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
NOTIFY_CALLER, SEND_REFERENCE = "FA_TEAMS_RELAY_NOTIFY_CALLER", "FA_TEAMS_RELAY_SEND_REFERENCE"
# A GUID, a 32-hex binding ID or a reach key's hash, also in an encoded URL, where no word boundary precedes it.
LONG_ID = re.compile(r"([0-9a-f]{8})(?:(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{24,})", re.IGNORECASE)


class Wrong(Exception):
    """The step was read back and is not right."""


class Unreadable(Exception):
    """Nothing is known about the step. ``who`` replaces the check's own answer to who can read it."""

    def __init__(self, reason: str, who: str | None = None):
        super().__init__(reason)
        self.who = who


def reach_key(relay_oid: str, agent_id: str, owner_oid: str) -> str:
    return "tz-" + hashlib.sha256("|".join((relay_oid, agent_id, owner_oid)).encode("utf-8")).hexdigest()[:40]


def covers(scopes: list[str], arm_ids: list[str]) -> bool:
    """native_alerts.AlertBinding.covers: every ID is one of the scopes or under it."""
    return bool(arm_ids) and all(any(item.lower() == scope or item.lower().startswith(scope + "/") for scope in scopes)
                                 for item in arm_ids)


class Bound(NamedTuple):
    """A binding that action groups point at. ``agent_id`` is None, and ``binding`` empty, when no Agent has it."""
    groups: dict[str, str]  # lower-case action group ID -> name; the binding ID itself is never printed
    agent_id: str | None
    binding: dict[str, Any]

    @property
    def label(self) -> str:
        return f"{'、'.join(self.groups.values())} 指到的綁定"


class Facts:
    """What the checks read, each URL once."""

    def __init__(self, profile: dict[str, Any], config: Path, ctx: fa_azd.Context):
        self.profile, self.config, self.ctx = profile, config, ctx
        self.endpoint = profile["project_endpoint"].rstrip("/")
        self._cache: dict[str, Any] = {}

    def read(self, url: str, resource: str = ARM, missing: str | None = None, headers: tuple[str, ...] = ()) -> Any:
        """The JSON at ``url``, or None when the answer carries the error code ``missing``."""
        if url not in self._cache:
            try:
                self._cache[url] = self._get(url, resource, missing, headers)
            except Unreadable as error:
                self._cache[url] = error
        if isinstance(self._cache[url], Unreadable):
            raise self._cache[url]
        return self._cache[url]

    def _get(self, url, resource, missing, headers):
        args = [*self.ctx.az_cmd, "rest", "--method", "get", "--url", url, "--resource", resource, "-o", "json"]
        if headers:
            args += ["--headers", *headers]
        try:
            with contextlib.redirect_stdout(io.StringIO()):  # its retry line names the whole URL
                result = fa_azd.read_retrying(self.ctx, args, timeout=90)
        except subprocess.TimeoutExpired:
            raise Unreadable("等了 90 秒沒有回應") from None
        except fa_azd.Stop:
            raise Unreadable("Azure 暫時沒有回應，重讀幾次都一樣；晚點再跑一次") from None
        if result.code != 0:
            codes = re.findall(r'"code":\s*"([^"]+)"', result.stderr)
            if missing in codes:
                return None
            # az may quote the URL; _first_error may cut an ID so short that shorten() no longer knows it.
            reason = re.sub(r"\S*/\S*|[0-9a-fA-F-]{9,}$", "…", fa_azd._first_error(result.stderr))
            raise Unreadable(codes[0] if codes else reason or "az 沒有說明原因")
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise Unreadable("回應不是 JSON") from None

    def items(self, url: str, resource: str = ARM) -> list[dict[str, Any]]:
        """Every page of an ARM, Graph or Foundry list."""
        found, following, seen = [], url, set()
        while following:
            if following in seen:
                raise Unreadable("清單的下一頁指回同一頁")
            seen.add(following)
            page = self.read(following, resource)
            found += page["data"] if "data" in page else page["value"]
            following = page.get("nextLink") or page.get("@odata.nextLink") or (
                f"{url}&after={quote(page['last_id'])}" if page.get("has_more") else None)
        return found

    def provider(self, path: str, version: str) -> list[dict[str, Any]]:
        return self.items(f"{ARM}/subscriptions/{self.profile['subscription_id']}/providers/{path}?api-version={version}")

    def graph(self, path: str, **query: str) -> list[dict[str, Any]]:
        # Graph answers for the default account of `az`, which check_account does not look at.
        if [item["id"] for item in self.items(f"{GRAPH}/v1.0/organization?$select=id", GRAPH)] != [self.profile["tenant_id"]]:
            raise Unreadable("az 的預設帳號在別的租用戶", who="先 az account set 到這個環境的訂閱，再跑一次")
        options = "&".join(f"${key}={quote(value, safe=',')}" for key, value in query.items())
        return self.items(f"{GRAPH}/v1.0/{path}" + (f"?{options}" if options else ""), GRAPH)

    def api(self, path: str, missing: str | None = None) -> Any:
        return self.read(self.profile["api_url"].rstrip("/") + path, self.profile["api_audience"], missing)

    @cached_property
    def api_resource(self) -> dict[str, Any]:
        return self.read(f"{ARM}/subscriptions/{self.profile['subscription_id']}/resourceGroups/"
                         f"{self.profile['resource_group']}/providers/Microsoft.App/containerApps/"
                         f"{self.profile['api_app']}?{fa_azd.APP_API}")

    @property
    def api_app(self) -> dict[str, Any]:
        return self.api_resource["properties"]

    def setting(self, name: str) -> str:
        """An environment value of the API as Azure has it: the profile says only what the next deploy would write."""
        entry = next((item for item in self.api_app["template"]["containers"][0]["env"] if item["name"] == name), None)
        if entry is None:
            raise Wrong(f"API 沒有設 {name}")
        if entry.get("secretRef"):
            raise Unreadable(f"{name} 放在 secret 裡，讀不到值")
        value = entry.get("value") or ""
        if value != value.strip():
            raise Wrong(f"{name} 的值前後多了空白或換行")
        return value

    def mapping(self, name: str) -> dict[str, Any]:
        try:
            value = json.loads(self.setting(name))
        except ValueError:
            value = None
        if not isinstance(value, dict) or not value:
            raise Wrong(f"{name} 是空的，或不是 JSON 物件")
        return value

    @cached_property
    def api_oid(self) -> str:
        """The object ID the API signs in with, as its relay sees it."""
        identities = self.api_resource["identity"]["userAssignedIdentities"].values()
        return {item["clientId"]: item["principalId"] for item in identities}[self.setting("AZURE_CLIENT_ID")]

    @cached_property
    def hosted(self) -> dict[str, str]:
        """Instance identity oid -> Hosted Agent name, for every Agent of the project."""
        listed = self.items(f"{self.endpoint}/agents?api-version=v1&limit=100", fa_azd.AI_RESOURCE)
        identities = ((item["versions"]["latest"].get("instance_identity") or {}, item["name"]) for item in listed)
        return {identity["principal_id"]: name for identity, name in identities if identity.get("principal_id")}

    @cached_property
    def relays(self) -> dict[str, tuple[str, str]]:
        """agent_id -> (oid, Hosted Agent name) of the relay that sends this Agent's notices."""
        entries = needs(RELAY_MAP, lambda: self.mapping("FA_TEAMS_NOTIFY_RELAYS"))
        if any(entry["relay_oid"] not in self.hosted for entry in entries.values()):
            raise blocked(RELAY_MAP)
        return {agent: (entry["relay_oid"], self.hosted[entry["relay_oid"]]) for agent, entry in entries.items()}

    def hosted_agent(self, name: str, version: str = "") -> dict[str, Any] | None:
        return self.read(f"{self.endpoint}/agents/{name}{version}?api-version=v1", fa_azd.AI_RESOURCE, "not_found")

    def relay_endpoint(self, name: str) -> dict[str, Any]:
        return self.hosted_agent(name).get("agent_endpoint") or {}

    def served(self, name: str) -> dict[str, Any] | None:
        """The version the endpoint sends traffic to, as behavior_agent_versions.endpoint_version resolves it."""
        agent = self.hosted_agent(name)
        if agent is None:
            return None
        rules = agent["agent_endpoint"]["version_selector"]["version_selection_rules"]
        latest = agent["versions"]["latest"]
        if len(rules) != 1 or rules[0]["type"] != "FixedRatio" or rules[0]["traffic_percentage"] != 100:
            raise Unreadable(f"{name} 的流量不是全部給同一版，這支腳本不會判斷")
        wanted = rules[0]["agent_version"]
        if wanted in ("@latest", latest["version"]):
            return latest
        version = self.hosted_agent(name, f"/versions/{wanted}")
        if version is None:
            raise Wrong(f"{name} 的流量指到不存在的第 {wanted} 版")
        return version

    def relay_environment(self, name: str) -> dict[str, str]:
        return self.served(name)["definition"].get("environment_variables") or {}

    @cached_property
    def agents(self) -> list[dict[str, Any]]:
        """The API's own Agent directory: it also lists Agents added with "+", which no profile names."""
        return self.api("/work-policy/v1/agents")["agents"]

    @cached_property
    def alert_app(self) -> dict[str, Any]:
        audience = self.setting("FA_ALERT_AUDIENCE")
        found = self.graph("applications", filter=f"identifierUris/any(u:u eq '{audience}')", select="id,appId,appRoles,api")
        if not found:
            raise Wrong("租用戶裡沒有 app 用 FA_ALERT_AUDIENCE 這個識別碼")
        return found[0]

    @cached_property
    def azns(self) -> str:
        found = self.graph("servicePrincipals", filter=f"appId eq '{AZNS_APP_ID}'", select="id")
        if not found:
            raise Wrong("租用戶裡還沒有「AZNS AAD Webhook」這個服務主體")
        return found[0]["id"]

    @cached_property
    def receivers(self) -> list[tuple[dict[str, Any], dict[str, Any], str | None]]:
        """(action group, webhook receiver, binding ID or None) of every receiver that calls this API."""
        host, found = urlsplit(self.profile["api_url"]).hostname, []
        for group in self.provider("Microsoft.Insights/actionGroups", "2023-01-01"):
            for receiver in group["properties"].get("webhookReceivers") or []:
                url = urlsplit(receiver["serviceUri"])
                if url.hostname == host:
                    binding = url.path.removeprefix(WEBHOOK_PREFIX)
                    valid = (url.scheme == "https" and url.port in (None, 443) and url.path != binding
                             and BINDING_ID.fullmatch(binding))
                    found.append((group, receiver, binding if valid else None))
        if not found:
            raise Wrong("這個訂閱裡沒有 action group 指到這個 API（建在別的訂閱時，請到那邊核對）")
        return found

    @cached_property
    def bindings(self) -> list[Bound]:
        """Every binding an action group points at, read as its owner."""
        groups: dict[str, dict[str, str]] = {}
        for group, _, binding_id in needs(ACTION_GROUP, lambda: self.receivers):
            if binding_id:
                groups.setdefault(binding_id, {})[group["id"].lower()] = group["name"]
        if not groups:
            raise blocked(ACTION_GROUP)
        found = []
        for binding_id, named in groups.items():
            views = ((agent["agent_id"], self.api(f"/alerts/v1/agents/{quote(agent['agent_id'])}/bindings/{binding_id}",
                                                  "ALERT_BINDING_MISSING"))
                     for agent in self.agents if agent["state"] == "ready")
            agent_id, view = next((item for item in views if item[1] is not None), (None, {"binding": {}}))
            found.append(Bound(named, agent_id, view["binding"]))
        return found


def blocked(title: str) -> Unreadable:
    return Unreadable(f"要先讓「{title}」通過，才查得到這一步", who="先處理那一步，再跑一次")


def needs(title: str, get: Callable[[], Any]) -> Any:
    """A fact an earlier check already reports on: its mistake is told once, there."""
    try:
        return get()
    except Wrong:
        raise blocked(title) from None


def verdict(problems: list[str], passed: str) -> str:
    if problems:
        raise Wrong("；".join(problems))
    return passed


def deploy_profile(facts: Facts) -> str:
    result = facts.ctx.run([sys.executable, "-X", "utf8", str(fa_azd.STAGE_DIR / "ci_deploy.py"), "--config",
                            str(facts.config), "check"])
    if result.code != 0 and "Traceback (most recent call last)" in result.stderr:
        raise Unreadable("ci_deploy.py 自己中斷了，沒有檢查完")
    return verdict([] if result.code == 0 else [(result.stderr.strip().splitlines() or ["沒有說明原因"])[-1]],
                   "ci_deploy.py check 沒有擋下")


def versions(facts: Facts, names: list[str]) -> list[str]:
    """What is wrong with the version each Agent serves, or with its newest one."""
    problems = []
    for name in names:
        # shortcut: the newest 100 versions, newest first as the service lists them; page if that order ever changes.
        page = facts.read(f"{facts.endpoint}/agents/{name}/versions?api-version=v1&limit=100", fa_azd.AI_RESOURCE,
                          missing="not_found")
        served = facts.served(name)
        if page is None or not page["data"] or served is None:
            problems.append(f"{name} 還沒有任何版本")
            continue
        if facts.hosted_agent(name)["state"] != "enabled":
            problems.append(f"{name} 被停用了")
        newest = max(page["data"], key=lambda item: int(item["version"]))
        if served["status"] != "active":
            problems.append(f"{name} 服務中的第 {served['version']} 版是 {served['status']}")
        if newest["version"] != served["version"] and newest["status"] != "active":
            problems.append(f"{name} 最新的第 {newest['version']} 版是 {newest['status']}")
    return problems


def assistant_versions(facts: Facts) -> str:
    names = [agent["name"] for agent in facts.profile["agents"]]
    return verdict(versions(facts, names), f"{'、'.join(names)} 服務中的版本是 active")


def api_ready(facts: Facts) -> str:
    latest, ready = facts.api_app["latestRevisionName"], facts.api_app["latestReadyRevisionName"]
    return verdict([] if latest == ready else [f"最新的 {latest} 沒有起來，現在服務的是 {ready}"], f"{latest} 已就緒")


def relay_map(facts: Facts) -> str:
    if facts.setting("FA_TEAMS_RELAY_ENABLED") != "1":
        raise Wrong("FA_TEAMS_RELAY_ENABLED 不是 1")
    allowed, notify = facts.mapping("FA_TEAMS_RELAY_AGENTS"), facts.mapping("FA_TEAMS_NOTIFY_RELAYS")
    problems = [f"FA_TEAMS_RELAY_AGENTS 的 {oid} 不是這個 project 裡任何 Hosted Agent 的身分"
                for oid in allowed if oid not in facts.hosted]
    configured = {agent["agent_id"] for agent in facts.profile["agents"]}
    for agent_id in sorted({*allowed.values(), *notify} - configured):
        if agent_id not in {agent["agent_id"] for agent in facts.agents}:
            problems.append(f"對照裡的助理 {agent_id} 不存在")
    for agent_id, entry in notify.items():
        oid = entry["relay_oid"]
        if allowed.get(oid) != agent_id:
            problems.append(f"FA_TEAMS_NOTIFY_RELAYS 的 {oid} 在 FA_TEAMS_RELAY_AGENTS 沒有對到同一位助理")
        if oid in facts.hosted and entry["invocations_url"] != (
                f"{facts.endpoint}/agents/{facts.hosted[oid]}/endpoint/protocols/invocations"):
            problems.append(f"invocations_url 不是 {facts.hosted[oid]} 的 invocations 網址")
    return verdict(problems, f"{len(allowed)} 個 relay 身分都對得上，通知由 "
                   + "、".join(facts.hosted.get(entry["relay_oid"], "") for entry in notify.values()) + " 送")


def relay_versions(facts: Facts) -> str:
    names = sorted({name for _, name in facts.relays.values()})
    problems = versions(facts, names)
    for name in names:
        environment = facts.relay_environment(name)
        caller = environment.get(NOTIFY_CALLER, "").strip()
        if not caller:
            problems.append(f"{name} 沒有設 {NOTIFY_CALLER}，不收 API 送的通知")
        elif caller != facts.api_oid:
            problems.append(f"{name} 的 {NOTIFY_CALLER} 不是 API 身分的 object ID，API 送的通知會被拒絕")
        if environment.get("BEHAVIOR_API_URL", "").rstrip("/") != facts.profile["api_url"].rstrip("/"):
            problems.append(f"{name} 的 BEHAVIOR_API_URL 不是這個環境的 API")
        if environment.get(SEND_REFERENCE) != "1":
            problems.append(f"{name} 的 {SEND_REFERENCE} 不是 1，主人說話也不會留下對話位址")
    return verdict(problems, f"{'、'.join(names)} 服務中的版本是 active，收通知與記對話位址的設定都有")


def relay_protocols(facts: Facts) -> str:
    problems = []
    for _, name in facts.relays.values():
        endpoint = facts.relay_endpoint(name)
        problems += [f"{name} 的 {field} 少了 {protocol}" for field in ("protocols", "protocol_configuration")
                     for protocol in ("activity", "invocations") if protocol not in (endpoint.get(field) or ())]
    return verdict(problems, "activity 與 invocations 在兩個欄位都有")


def relay_schemes(facts: Facts) -> str:
    problems = []
    for _, name in facts.relays.values():
        kept = {scheme["type"] for scheme in facts.relay_endpoint(name).get("authorization_schemes") or []}
        problems += [f"{name} 少了 {' 或 '.join(either)}（{purpose}）" for either, purpose in
                     ((("Entra", "AzureRbac"), "API 送通知要用"), (("BotServiceRbac", "BotServiceTenant"), "Teams 要用"))
                     if not kept & set(either)]
    return verdict(problems, "API 與 Teams 兩邊的授權方式都有")


def relay_public_path(facts: Facts) -> str:
    profile = facts.profile
    if profile["api_environment"].get("FA_NETWORK_MODE") != "private":
        account = facts.read(f"{ARM}/subscriptions/{profile['subscription_id']}/resourceGroups/"
                             f"{profile['foundry_resource_group']}/providers/Microsoft.CognitiveServices/accounts/"
                             f"{profile['foundry_account']}?{fa_azd.ACCOUNT_API}")["properties"]
        if (account["publicNetworkAccess"] == "Enabled"
                and (account.get("networkAcls") or {}).get("defaultAction") != "Deny"):
            return "Foundry 是 public 模式，不需要這個設定"
    return verdict([f"{name} 的 activity 沒有開 enable_m365_public_endpoint" for _, name in facts.relays.values()
                    if ((facts.relay_endpoint(name).get("protocol_configuration") or {}).get("activity") or {})
                    .get("enable_m365_public_endpoint") is not True], "enable_m365_public_endpoint 是 true")


def teams_reach(facts: Facts) -> str:
    runtime, problems = facts.profile["runtime"], []
    partition = CHAT_PARTITION.format(tenant=facts.profile["tenant_id"], team=runtime["team_id"])
    for agent_id, (oid, name) in facts.relays.items():
        row = facts.read(f"https://{runtime['table_account']}.table.core.windows.net/{runtime['table_name']}"
                         f"(PartitionKey='{partition}',RowKey='{reach_key(oid, agent_id, runtime['human_oid'])}')",
                         STORAGE, missing="ResourceNotFound",
                         headers=("Accept=application/json;odata=nometadata", "x-ms-version=2020-12-06"))
        if row is None and needs(RELAY_VERSION, lambda: facts.relay_environment(name)).get(SEND_REFERENCE) != "1":
            raise blocked(RELAY_VERSION)
        if row is None:
            problems.append(f"主人還沒透過 {name} 跟助理說過話（relay 重建過也要重說一次）")
            continue
        stored = json.loads(base64.b64decode(row["Payload"]))
        if (stored["schema"], stored["agent_id"]) != (REACH_SCHEMA, agent_id) or not stored["reference"]["serviceUrl"]:
            raise Unreadable("紀錄的格式和這版腳本不同", who="用和 API 同一版的 repo 再跑一次")
    return verdict(problems, "已存下主人在 Teams 的對話位址")


def alert_settings(facts: Facts) -> str:
    if facts.setting("FA_ALERT_INGRESS") != "1":
        raise Wrong("FA_ALERT_INGRESS 不是 1")
    if facts.setting("FA_ALERT_RESULT_NOTICE") != "1":
        raise Wrong("FA_ALERT_RESULT_NOTICE 不是 1，告警處理的結果不會送到 Teams")
    app, azns = facts.alert_app, facts.azns
    problems = [] if facts.setting("FA_ALERT_AZNS_OID") == azns else ["FA_ALERT_AZNS_OID 不是這個租用戶的 AZNS 服務主體"]
    if (app.get("api") or {}).get("requestedAccessTokenVersion") not in (None, 1):
        problems.append("告警 app 的 requestedAccessTokenVersion 是 2，權杖的對象不會是 FA_ALERT_AUDIENCE，每則告警都會被拒收")
    return verdict(problems,
                   f"入口與結果通知已開，audience 是 app {app['appId']}，AZNS 身分也對")


def alert_role(facts: Facts) -> str:
    app, azns = needs(ALERT_SETTINGS, lambda: (facts.alert_app, facts.azns))
    role = next((role["id"] for role in app["appRoles"] if role["value"] == WEBHOOK_ROLE and role["isEnabled"]), None)
    if role is None:
        raise Wrong(f"app 沒有啟用中的 app role {WEBHOOK_ROLE}")
    principals = facts.graph("servicePrincipals", filter=f"appId eq '{app['appId']}'", select="id")
    if not principals:
        raise Wrong("告警 app 還沒有服務主體")
    assigned = facts.graph(f"servicePrincipals/{principals[0]['id']}/appRoleAssignedTo")
    return verdict([] if any((item["principalId"], item["appRoleId"]) == (azns, role) for item in assigned) else
                   [f"{WEBHOOK_ROLE} 沒有指派給 AZNS"], f"{WEBHOOK_ROLE} 已指派給 AZNS")


def alert_owner(facts: Facts) -> str:
    app, azns = needs(ALERT_SETTINGS, lambda: (facts.alert_app, facts.azns))
    owners = {owner["id"] for owner in facts.graph(f"applications/{app['id']}/owners", select="id")}
    return verdict([text for bad, text in ((azns not in owners, "AZNS 不是告警 app 的 owner"),
                                           (not owners - {azns}, "沒有人是告警 app 的 owner，誰都建不了 action group"))
                    if bad], "AZNS 是告警 app 的 owner，另外也有人是；建 action group 的人要在其中")


def action_group(facts: Facts) -> str:
    app = needs(ALERT_SETTINGS, lambda: facts.alert_app)
    audience, problems = facts.setting("FA_ALERT_AUDIENCE"), []
    for group, receiver, binding in facts.receivers:
        wrong = [text for bad, text in (
            (not group["properties"]["enabled"], "已停用"),
            (binding is None, f"網址不是 {WEBHOOK_PREFIX}<綁定 ID>"),
            (not receiver.get("useAadAuth"), "沒有開 secure webhook"),
            (receiver.get("identifierUri") != audience, "識別碼 URI 和 FA_ALERT_AUDIENCE 不同"),
            (receiver.get("objectId") != app["id"], "Object ID 不是告警 app 的（別填成服務主體的）"),
            (receiver.get("tenantId") not in (None, "", facts.profile["tenant_id"]), "租用戶不是這個環境的"),
            (not receiver.get("useCommonAlertSchema"), "沒有開 common alert schema")) if bad]
        if wrong:
            problems.append(f"{group['name']}：{'、'.join(wrong)}")
    return verdict(problems, "、".join(group["name"] for group, _, _ in facts.receivers) + " 指到綁定的 webhook_path")


def binding(facts: Facts) -> str:
    names = {agent["agent_id"]: agent["display_name"] for agent in facts.agents if agent["state"] == "ready"}
    problems = []
    for bound in facts.bindings:
        if bound.agent_id is None:
            problems.append(f"{bound.label}不屬於任何可用的助理（查過 {'、'.join(names.values())}）")
        elif not bound.binding["enabled"]:
            problems.append(f"{bound.label}已停用")
        elif not bound.binding.get("scopes"):
            problems.append(f"{bound.label}是給非 Azure 來源用的，不收 Azure Monitor")
        elif bound.agent_id not in facts.relays:
            problems.append(f"{bound.label}屬於助理「{names[bound.agent_id]}」，它不在 FA_TEAMS_NOTIFY_RELAYS，結果送不到 Teams")
    return verdict(problems, f"{len(facts.bindings)} 個綁定都在、已啟用，助理也有送通知的 relay")


class RuleKind(NamedTuple):
    label: str
    path: str
    version: str
    groups: Callable[[dict[str, Any]], list[str]]  # action group IDs in a rule's properties
    resolves: Callable[[dict[str, Any]], bool]
    fires_on_scopes: bool  # an alert's targets are the rule's own scopes; a log rule may name other resources


def auto_mitigates(rule: dict[str, Any]) -> bool:
    return rule.get("autoMitigate") is not False  # Azure's default is true, and it leaves the field out then


def names_other_resources(rule: dict[str, Any]) -> bool:
    """A log rule split by a resource ID column alerts on the resources in its rows, not on what it queries."""
    criteria = rule.get("criteria")
    return any(item.get("resourceIdColumn") for item in (criteria or {}).get("allOf") or [])


RULE_KINDS = (
    RuleKind("metric", "Microsoft.Insights/metricAlerts", "2018-03-01",
             lambda rule: [action["actionGroupId"] for action in rule.get("actions") or []], auto_mitigates, True),
    RuleKind("log", "Microsoft.Insights/scheduledQueryRules", "2023-12-01",
             lambda rule: (rule.get("actions") or {}).get("actionGroups") or [], auto_mitigates, False),
    RuleKind("Activity Log", "Microsoft.Insights/activityLogAlerts", "2020-10-01",
             lambda rule: [group["actionGroupId"] for group in rule["actions"]["actionGroups"]],
             lambda rule: False, False),
)
# shortcut: only these kinds are listed; add a row when customers alert from health models, Prometheus or Smart Detector.
NOT_LISTED = "只看 metric、log、Activity Log 三種；健康模型、Prometheus、Smart Detector 沒查"


def alert_rules(facts: Facts) -> str:
    usable = [bound for bound in facts.bindings if bound.binding.get("enabled") and bound.binding.get("scopes")]
    if not usable:
        raise blocked(BINDING)
    rules = [(kind, rule) for kind in RULE_KINDS for rule in facts.provider(kind.path, kind.version)]
    good, problems, unsure = [], [], []
    for bound in usable:
        scopes = bound.binding["scopes"]
        ours = [(kind, rule) for kind, rule in rules
                if bound.groups.keys() & {group.lower() for group in kind.groups(rule["properties"])}]
        enabled = [(kind, rule) for kind, rule in ours if rule["properties"].get("enabled", True)]
        if not ours:
            problems.append(f"{'、'.join(bound.groups.values())} 沒有接任何規則（{NOT_LISTED}）")
        elif not enabled:
            problems.append(f"{'、'.join(bound.groups.values())} 的 {len(ours)} 條規則都停用，至少要啟用一條")
        for kind, rule in enabled:
            name, detail = f"{rule['name']}（{kind.label}）", rule["properties"]
            if not kind.resolves(detail):
                problems.append(f"{name} 不會送 Resolved")
            elif not covers(scopes, [rule["id"]]):
                problems.append(f"{name} 建在綁定的 scopes 外面，告警帶著規則 ID 時 API 會拒收")
            elif covers(scopes, detail["scopes"]) and not names_other_resources(detail):
                good.append(rule["name"])
            elif kind.fires_on_scopes:
                problems.append(f"{name} 監看的資源在綁定的 scopes 外面，API 會拒收")
            else:
                unsure.append(name)
    if unsure and not problems:
        raise Unreadable(f"{'、'.join(unsure)} 查詢的資源在綁定的 scopes 外面，或依資源 ID 欄位拆分；從設定看不出告警會送哪些資源",
                         who="觸發一次，核對告警的 alertTargetIDs 在不在綁定的 scopes 裡；或把那個資源加進 scopes")
    return verdict(problems, f"{'、'.join(dict.fromkeys(good))} 會送 Resolved，也在綁定的 scopes 裡（{NOT_LISTED}）")


class Check(NamedTuple):
    title: str
    run: Callable[[Facts], str]
    fix: str  # printed with 沒過
    who: str  # printed with 讀不到


RELAY_MAP, RELAY_VERSION = "API 的 relay 對照", "relay 的 Hosted 版本"
ALERT_SETTINGS, ACTION_GROUP, BINDING = "API 的告警入口設定", "action group 指到綁定", "告警綁定"
READER = "請訂閱上有 Reader 的人跑"
FOUNDRY = "請在這個 project 有 Foundry User 的人跑；private 模式要在連得到 private endpoint 的機器上跑"
ENTRA = "請 Entra 的 Directory Reader 或應用程式管理員跑"
OWNER = "請 Team 主人本人 az login 後跑（API 只回答主人）"
TEAMS = "azd 環境設 FA_ENABLE_TEAMS=1 再 azd deploy；做過還是沒過，或 relay 是自己建的，"
SRE = "azd 環境設 FA_ENABLE_SRE=1 再 azd deploy，會補上缺的；"
PATCH = (f"{TEAMS}要 PATCH agent_endpoint。PATCH 會整個取代 protocol_configuration 與 authorization_schemes，"
         "所以要連原本的內容一起送")

CHECKS = (
    Check("部署設定彼此相容", deploy_profile, "照訊息改 profile，再重新部署", "請在完整的 repo 裡跑"),
    Check("助理的 Hosted 版本", assistant_versions,
          "修好失敗原因（private 模式先看防火牆記錄有沒有擋住主機），再重跑 azd up", FOUNDRY),
    Check("API 新設定已生效", api_ready, "看那個 revision 的 console log；多半是某個環境變數的值不合格", READER),
    Check(RELAY_MAP, relay_map, f"{TEAMS}要照它的 instance identity 改好對照，再重新部署 API",
          f"{READER}；Foundry 的部分{FOUNDRY}"),
    Check(RELAY_VERSION, relay_versions, f"先修好失敗原因。{TEAMS}要補上環境變數並建新版本，流量指到新版本",
          f"{FOUNDRY}；API 身分的部分{READER}"),
    Check("relay 宣告兩種協定", relay_protocols, PATCH, FOUNDRY),
    Check("relay 的授權方式", relay_schemes, PATCH, FOUNDRY),
    Check("private 模式的 Teams 入口", relay_public_path, PATCH, f"{READER}；{FOUNDRY}"),
    Check("主人在 Teams 說過話", teams_reach, "請主人在 Teams 開啟助理，登入後說一句話；沒有這一步，通知送不出去",
          "請有 Storage Table Data Reader 的人，在資料表網路規則放行的機器上跑"),
    Check(ALERT_SETTINGS, alert_settings, f"{SRE}其他環境改好 FA_ALERT_* 後重新部署",
          f"{READER}；Entra 的部分{ENTRA}"),
    Check("告警 app 的 app role", alert_role, f"{SRE}其他環境請 Entra 管理員把 {WEBHOOK_ROLE} 指派給 AZNS AAD Webhook", ENTRA),
    Check("告警 app 的 owner", alert_owner, f"{SRE}其他環境請 Entra 管理員把 AZNS AAD Webhook 服務主體和建 action group 的人都加為這個 app 的 owner", ENTRA),
    Check(ACTION_GROUP, action_group, "還沒有時，請 Team 主人跑 connect_alerts.py 建立；已經有的，改它的 secure webhook，網址在工作台助理設定的「告警」分頁複製", READER),
    Check(BINDING, binding, "請主人在工作台助理設定的「告警」分頁建立或啟用綁定，再跑 connect_alerts.py；助理要接好 Teams",
          f"{OWNER}；relay 的部分{FOUNDRY}"),
    Check("告警規則會送 Resolved", alert_rules, "停用的規則要啟用；不送 Resolved 的改用會自動解除的 metric 或 log 規則（Activity Log 規則永遠不送）；"
          "範圍不合的請主人改綁定的 scopes", f"{READER}；綁定的部分{OWNER}"),
)


def shorten(text: str) -> str:
    return LONG_ID.sub(r"\1…", text)


def report(facts: Facts) -> bool:
    count = {"通過": 0, "沒過": 0, "讀不到": 0}
    for check in CHECKS:
        try:
            state, text = "通過", check.run(facts)
        except Wrong as error:
            state, text = "沒過", f"{error}。下一步：{check.fix}"
        except Unreadable as error:
            state, text = "讀不到", f"{error}。下一步：{error.who or check.who}"
        except (AttributeError, LookupError, TypeError, ValueError) as error:
            state, text = "讀不到", f"讀回的內容看不懂（{type(error).__name__}: {error}）。下一步：{check.who}"
        count[state] += 1
        host = re.escape(urlsplit(facts.profile["api_url"]).hostname)
        print(shorten(re.sub(host, "（API 網址）", f"[{state}] {check.title}：{text}", flags=re.IGNORECASE)), flush=True)
    print("共 {} 項：{}".format(len(CHECKS), "、".join(f"{state} {number}" for state, number in count.items())))
    return count["通過"] == len(CHECKS)


@contextlib.contextmanager
def open_facts(config_argument: str | None, run: fa_azd.Runner, resume: str) -> Iterator[Facts]:
    """The facts of a deploy profile, or of the selected azd environment, once az is on its subscription."""
    sys.stdout.reconfigure(encoding="utf-8")  # a cp1252 Windows console cannot print the results
    sys.stderr.reconfigure(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="fa-onboarding-") as folder:
        if config_argument:
            config = config_path(config_argument)
            profile = load_config(config)
        else:
            config = Path(folder) / "profile.json"
            profile = fa_profile.build(fa_azd.azd_values(run))
            fa_profile.write(config, profile)
        ctx = fa_azd.Context(values={"AZURE_SUBSCRIPTION_ID": profile["subscription_id"],
                                     "AZURE_TENANT_ID": profile["tenant_id"]}, run=run, resume=resume)
        try:
            fa_azd.check_account(ctx)
        except fa_azd.Stop as error:  # it names the whole tenant
            raise SystemExit(shorten(str(error))) from None
        yield Facts(profile, config, ctx)


def main(argv: list[str] | None = None, run: fa_azd.Runner = fa_azd.default_runner) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", help="a deploy profile; without it, the selected azd environment")
    args = parser.parse_args(argv)
    with open_facts(args.config, run, "onboarding_check.py") as facts:
        return 0 if report(facts) else 1


if __name__ == "__main__":
    sys.exit(main())
