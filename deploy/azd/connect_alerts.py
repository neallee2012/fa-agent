"""Point Azure Monitor at FA: one action group for each enabled alert binding that has none, so nobody has to open the
Azure portal (docs/customer-onboarding.md step 8). Run it again after adding a binding; what is there is left alone.

  python deploy/azd/connect_alerts.py                                      the selected azd environment
  python deploy/azd/connect_alerts.py --config deploy/stage/stage.json     a deploy profile

It runs as the Team owner, who can read the bindings and already owns the alert app; the API gets no new permission.
The write is the stable ARM PUT: https://learn.microsoft.com/azure/templates/microsoft.insights/2023-01-01/actiongroups.
`az monitor action-group create` calls a preview API version, and once answered AadWebhookResourceNotOwnedByCaller on dev
where the REST call worked (docs/handoff/notes/t58-progress.md).
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fa_azd
from onboarding_check import ARM, OWNER, Facts, Unreadable, Wrong, open_facts, shorten


API_VERSION = "2023-01-01"


def create(facts: Facts, group_id: str, name: str, webhook_path: str, app: str, audience: str) -> None:
    body = {"location": "Global", "properties": {"enabled": True, "groupShortName": name, "webhookReceivers": [{
        "name": "fa", "serviceUri": facts.profile["api_url"].rstrip("/") + webhook_path, "useAadAuth": True,
        "objectId": app, "identifierUri": audience, "tenantId": facts.profile["tenant_id"],
        "useCommonAlertSchema": True}]}}
    with tempfile.TemporaryDirectory(prefix="fa-alerts-") as folder:
        path = Path(folder) / "group.json"
        fa_azd._write_json(path, body)
        facts.ctx.az("rest", "--method", "put", "--url", f"{ARM}{group_id}?api-version={API_VERSION}",
                     "--body", f"@{path}", timeout=120)


def connect(facts: Facts) -> int:
    """How many Azure bindings have an action group now."""
    try:
        pointed = {binding: group for group, _, binding in facts.receivers if binding}
    except Wrong:  # no action group calls this API yet
        pointed = {}
    app, audience = facts.alert_app["id"], facts.setting("FA_ALERT_AUDIENCE")
    # The resource group of FA itself: `azd down` then removes the action groups with everything else.
    subscription, resource_group = facts.profile["subscription_id"], facts.profile["resource_group"]
    taken = {group["id"].lower() for group in facts.provider("Microsoft.Insights/actionGroups", API_VERSION)}
    # Every read comes before the first write. A binding without scopes takes no Azure Monitor alert.
    wanted = [(agent["display_name"], view)
              for agent in facts.agents if agent["state"] == "ready"
              for view in facts.api(f"/alerts/v1/agents/{quote(agent['agent_id'])}/bindings")["bindings"]
              if view["binding"]["enabled"] and view["binding"].get("scopes")]
    for assistant, view in wanted:
        binding = view["binding"]
        where = f"助理「{assistant}」，範圍 {'、'.join(binding['scopes'])}"
        group = pointed.get(binding["binding_id"])
        if group is not None:
            print(f"已經有了，沒有改它：{where}\n  action group：{group['id']}", flush=True)
            continue
        name = f"fa-{hashlib.sha256(binding['binding_id'].encode()).hexdigest()[:8]}"  # a short name has at most 12
        group_id = (f"/subscriptions/{subscription}/resourceGroups/{resource_group}"
                    f"/providers/Microsoft.Insights/actionGroups/{name}")
        if group_id.lower() in taken:  # a PUT would replace whatever somebody put there
            raise fa_azd.Stop(f"{resource_group} 裡已經有 action group {name}，但它沒有指到這個綁定。"
                              "請先看它是誰建的，不要了再刪掉重跑")
        create(facts, group_id, name, view["webhook_path"], app, audience)
        print(f"建好了：{where}\n  action group：{group_id}", flush=True)
    return len(wanted)


def main(argv: list[str] | None = None, run: fa_azd.Runner = fa_azd.default_runner) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", help="a deploy profile; without it, the selected azd environment")
    args = parser.parse_args(argv)
    with open_facts(args.config, run, "connect_alerts.py") as facts:
        try:
            connected = connect(facts)
        except Unreadable as error:
            raise SystemExit(shorten(f"沒有做完，讀不到需要的資料：{error}。{error.who or OWNER}")) from None
        except Wrong as error:
            raise SystemExit(shorten(f"沒有做完：{error}。請先跑 onboarding_check.py，把告警設定那幾項處理好")) from None
        except fa_azd.Stop as error:
            hint = next((text for code, text in (
                ("AadWebhookResourceNotOwnedByCaller", "你還不是告警 app 的 owner，請照上線手冊步驟 8 加入"),
                ("AuthorizationFailed", "你的帳號在 FA 的資源群組要有 Contributor 或 Monitoring Contributor"),
            ) if code in str(error)), "處理好再跑一次，已經建好的不會重建")
            raise SystemExit(shorten(f"沒有做完：{error}。{hint}")) from None
        except subprocess.TimeoutExpired:
            raise SystemExit("等了 120 秒沒有回應，不確定有沒有建好。再跑一次，它會先讀回再決定") from None
    if not connected:
        print("沒有啟用中的 Azure 告警綁定。請先在工作台的助理設定「告警」分頁建立，再跑一次。", flush=True)
        return 1
    print("下一步：建告警規則時，--action 填上面 action group 的 ID，再跑 onboarding_check.py 檢查設定。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
