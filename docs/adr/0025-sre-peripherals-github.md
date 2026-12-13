# SRE 周邊服務：GitHub 用主人自建的 GitHub App 登入，接成 Team connector

狀態：**已決定：選項 C（Neal 2026-12-07 13:35）**；程式已實作（離線測試通過），dev 未部署、未驗｜提出日期：2026-12-07 +08｜起因：Neal 2026-12-07 12:39「我還想讓 FA SRE Agent 可以透過類似的方式連上 GitHub Repo、AzMonitor 等 SRE 可能會需要的周邊服務。」

原則（Neal 2026-11-24）：只做防資料遺失、重複執行、明顯錯誤的最小機制。延續 ADR-0024 草稿：不為單一 Azure／GitHub 操作寫特化說明，用官方工具補足。

PAT 方案已被 Neal 否決（2026-12-07 13:27：「我還是覺得PAT不好…他都是讓我登入既有的GH account，沒有輸入任何PAT」）。

本文不授權任何雲端、GitHub 或 Entra 寫入；第 7 節的每一步都要 Neal 本人做或另外同意。

標示：[原始碼]＝讀過的 FA main `a8b82807`；[dev 唯讀]＝2026-12-07 對 dev 的唯讀查詢；[文件]＝官方文件（網址在文末）；[本機實測]＝在 box 上用官方 server 本機跑 `tools/list`；[推論]；[未驗證]。

## 1. 現況（dev）

- Foundry 專案有 4 個 toolbox：`fa-team-team-one`（v15，Team MCP）、`fa-connector-team-one-arm`、`fa-connector-team-one-teams`、`fa-org-tools` [dev 唯讀]。「一個服務一個 toolbox」FA 已經在用（connector），不是新做法。
- `fa-team-team-one` v15 有 5 台 server：`learn_v16`(1 工具)、`feed_v17`(2)、`azmcp`(32，`never`)、`aks_write`(1，`always`)、`aks_read`(1，`never`) [dev 唯讀]。
- azmcp 在 ACA `ca-fa-azmcp-dev`：官方 image、`--mode all --read-only`、namespace monitor／resourcehealth／group／subscription／aks／compute／applens [dev 唯讀]。
- 上限都是 FA 自己的常數：每個 entry 的 `allowed_tools` ≤ 32、Team toolbox ≤ 8 台 server、模型端 128 個工具 [原始碼]。Foundry 文件沒寫工具總數上限 [文件]。
- 加 MCP 的兩條路 [原始碼]：
  1. **Team MCP**：主人在工作台加 server，key 型 connection 只送得出一個 header；不用改程式。
  2. **Connector registry**：`connector_registry.py` 的一筆 `ConnectorRef`，自己一個 toolbox `fa-connector-{team}-{id}`，OAuth2 connection（`CustomOAuth2`）。GitHub 走這條（第 5 節）。

## 2. 周邊服務盤點

| 服務 | 官方 MCP／工具 | 認證 | 唯讀控制 | 決定 |
|---|---|---|---|---|
| **GitHub**（repo、PR、issue、Actions） | 官方遠端 `https://api.githubcopilot.com/mcp/`（GitHub 代管）[文件] | GitHub App 的使用者 token（第 4 節） | URL `/readonly` 只列讀取工具；`/x/all` 開全部 toolset；FA 的 `allowed_tools` 再收斂 [文件] | **本 ADR，選項 C** |
| Azure Monitor／Log Analytics／App Insights／Resource Health／Activity Log | Azure MCP `monitor`、`resourcehealth`、`applens`（已在 azmcp） | ACA managed identity＋Reader | `--read-only`＋allowlist | 已涵蓋，缺口見第 3 節 |
| Resource Graph、告警查詢、ARM 讀取 | ARM MCP `https://mcp.management.azure.com/`，`execute_query`＝Resource Graph [文件] | 已是 connector `arm` | `arm_read`（never）／`arm_write`（always） | 已有 |
| AKS | Azure MCP `aks`；`aks_read`／`aks_write` | 已有 | 已分讀寫 | 不動 |
| 其他 Azure 服務（Advisor、Policy、Role…） | Azure MCP 其他 namespace [本機實測] | 同 azmcp | `--read-only` | 工作負載用到才加 |
| Grafana 遠端 MCP | `https://mcp.dashboard.azure.com` [文件] | 只支援 Entra 使用者登入 [文件] | — | 不用：無人值守的告警回合用不了，工具和 azmcp 重疊 |
| Azure DevOps | 官方遠端 [文件] | Entra OAuth | toolsets | 不需要（Neal 用 GitHub） |
| 事件單（PagerDuty、ServiceNow…） | 這輪沒查 | — | — | Neal 有用再查 |

## 3. Azure Monitor 缺口

本機用官方 `@azure/mcp@4.0.0-beta.12`，以 dev 相同參數跑 `tools/list`：33 個唯讀工具，allowlist 已含 32 個，只缺 `monitor_instrumentation_get-learning-resource`（教人加 SDK，SRE 不需要）[本機實測]。dev 那台的 image 版本沒讀到，但 32 個名稱全部對得上 [推論]。monitor、resourcehealth、applens **沒有讀取缺口**。

真正的缺口：
1. **已觸發的告警、規則、action group**：azmcp 沒有這類工具 [文件]。官方做法是 Resource Graph 的 `alertsmanagementresources` 表 [文件]，`arm_read` 的 `execute_query` 已能查。**不用新增。**
2. **Activity Log**：`monitor_activitylog_list` 必須指定資源名稱 [文件]，看不了整個 RG。RG 層級用 ARM 讀或 Log Analytics 的 `AzureActivity` 表（前提是診斷設定有送）[推論／未驗證]。
3. **Container Apps**：azmcp 只有 `containerapps_list` [本機實測]；revision 用 ARM `get_resource` 讀 [推論]，log 用 KQL。
4. **沒開的 namespace**：有用的只有 `role_assignment_list`、`policy_assignment_list`、`advisor_recommendation_list` 等約 10 個 [本機實測]。azmcp entry 已滿 32 個，要加就得第二個 entry（同 URL、同 connection、不同 `server_label`），且 ACA 要加 `--namespace`（dev 設定變更）。沒看到禁止同 URL 重複的檢查，但沒實測 [原始碼／未驗證]。不在本 ADR 範圍。

## 4. GitHub：選項比較與決定

條件：不輸入 PAT、唯讀、只限選定 repo、無人值守（排程與告警回合不出卡也能讀）。

### 4.1 Azure SRE Agent 的做法

- 三種方式：**OAuth**（瀏覽器登入 GitHub）、PAT、**BYO GitHub App**（私鑰放 Key Vault）[文件：github-connector]。
- OAuth 讀私有 repo 至少要 `repo` scope [文件]，`repo` 是所有可存取 repo 的完整讀寫 [文件：GitHub OAuth scopes]，所以**不是唯讀、也不能限定 repo**。
- 更新：token 約 8 小時過期，到期前 20 分鐘自動更新，refresh 鏈約 6 個月；文件寫「過夜的排程任務不用人工重新登入」[文件]。數字和 GitHub App 的使用者 token 規則相同，背後很可能是 GitHub App [推論]。
- BYO App：agent 用 Key Vault 簽 JWT、換 1 小時的 installation token，私鑰不離開 Key Vault [文件：connect-github-enterprise-cloud]。

### 4.2 Foundry 能做什麼

- 內建 `foundrygithubmcp`（Foundry 管理的 OAuth app）[文件]；scope、app 種類、能否選 repo，文件都沒寫 [未驗證]。
- 自帶 OAuth app：OAuth2 connection 可填 client id／secret、authorization URL、token URL、refresh URL、scopes，OAuth app 可以是 GitHub 的 [文件：mcp-authentication]。
- 同意範圍：官方是每個 connection 每個使用者各同意一次 [文件]。FA 的 connector 每個 Team 一條固定名稱的 connection，綁在同意者身上，排程與告警回合用同一個同意讀取（ARM、Teams 已這樣運作）[原始碼＋ADR-0019 V2、V6 dev 實測]。所以 **Neal 同意一次就是整個 Team 用**。
- Foundry 沒有「GitHub App 私鑰換 installation token」這種 connection [文件：Project Connections REST API]。

### 4.3 四個選項

| | 做法 | 唯讀 | 限定 repo | 無人值守 | 要寫的程式 | 新雲端資源 | 結論 |
|---|---|---|---|---|---|---|---|
| **A** | 傳統 OAuth app（`repo` scope），仿 SRE Agent | ✗ 完整讀寫 | ✗ | 可 | 要 | 無 | 淘汰 |
| **B** | Foundry 內建 `foundrygithubmcp` | 未知 | 未知 | 未知 | 要（新認證種類） | 無 | 不選；可做免寫程式的探路（只看同意畫面列的權限，不按同意） |
| **C** | **自建 GitHub App＋Foundry 自訂 OAuth2（使用者 token）** | ✓ App 只開唯讀，token 權限 = App ∩ 同意者 [文件] | ✓ 只裝在選定 repo [文件] | 可，**前提是 Foundry 能 refresh**（未驗證）；refresh 鏈約 6 個月 [文件] | 一個小 PR（本 PR） | 無（connection＋toolbox，和 ARM 同型） | **採用** |
| **D** | BYO GitHub App＋installation token | ✓ | ✓ | ✓✓ 不靠使用者 token | 薄 proxy 服務＋registry | ACA、UAMI、Key Vault、connection | C 不行時的退路 |

### 4.4 為何選 C

- 體驗和 SRE Agent 的 OAuth 一樣：登入一次，不輸入 PAT。
- 權限由主人建的 GitHub App 決定：只開唯讀、只裝在選定 repo。
- 不用新雲端資源；和 ARM、Teams connector 同型，無人值守靠既有的「同意者綁定」。
- 要貼的祕密是 GitHub App 的 **client secret**（不是 PAT），在工作台 Connectors 卡片貼一次，和 ARM／Teams 的 Entra client secret 同一流程 [原始碼]。
- 同一個 App 日後可裝到 `另一個 GitHub 組織`（組織 owner 安裝），不用每個擁有者一把 token。

### 4.5 未驗證項與退路

- **最大風險：Foundry 能不能自動更新 GitHub 的 8 小時 token** [未驗證]。Foundry 的 OAuth2 connection 有 refresh URL 欄位 [文件]，但 GitHub 的 token 端點預設回表單格式、要 `Accept: application/json` 才回 JSON，Foundry 怎麼處理沒有文件 [未驗證]。
- **隔夜驗證**：同意後隔一晚（>8 小時）再送一個告警回合；讀得到才算 C 成立。
- **失敗就改走 D**：新 ACA proxy、UAMI、Key Vault（RSA key，只開 Sign）、`Key Vault Crypto User`、`ProjectManagedIdentity` connection、PEM 由 Neal 自己匯入；全是雲端寫入，逐項要 Neal 同意。
- 遠端 server 實際的 `tools/list` 可能和本機 v2.3.0 不同；toolbox 的 `tools/list` 少了 allowlist 裡的工具，FA 會拒絕載入（`captured_tool_missing`，`native_toolbox.py`）[原始碼]。部署後一定要讀回比對。
- URL 結尾不加 `/`：ARM 是根網址才被 Foundry 存成 `.../`；Teams 的 `/mcp` 照原樣讀回 [原始碼註解，dev 讀回]。GitHub 的路徑照同樣推論，沒在 dev 讀回 [推論]。
- GitHub App 不看 OAuth scope；registry 要求至少一個 scope，所以填 `offline_access`，對 GitHub 無作用 [推論]。

## 5. 實作（本 PR）

- `CustomOAuth2` 可帶 `authorization_url`、`token_url`、`refresh_url`。都沒填＝Entra，照舊從登入者的 tenant 組 URL、client id 要 GUID；填了就用 provider 自己的端點，client id 檢查改成英數與 `.`（GitHub App 的 `Iv23li…`、舊的 `Iv1.…`）。`put_oauth2_connection` 多一個 `refresh_url`，沒給時等於 token URL，Entra 的 PUT 內容不變。
- `ConnectorRef.write` 可為 `None`：toolbox 只有讀取 entry。這種 connector 的變更不帶 `write_approval`，帶了就 422 `TEAM_MCP_INVALID`；有寫入 entry 的照舊必填。API 的 settings 不出現 `write_approval`；工作台卡片多 `read_only: true`，不顯示寫入批准。ARM／Teams 的 JSON 不變。
- `GITHUB`：`server_url=https://api.githubcopilot.com/mcp/x/all/readonly`、`app_setting=FA_CONNECTOR_GITHUB_CLIENT_ID`、讀取 entry `github_read`（`never`，第 6 節的 20 個工具）、`revoke_url=https://github.com/settings/apps/authorizations`、`private_network=False`。
- 一個回合最多帶的 connector grant 從 4 變 5（teams 2、arm 2、github 1）。舊 Hosted 的 registry 不認得 `github_read`，收到 GitHub grant 就拒絕；Hosted 又要等各 Agent 閒置才換版。所以**先部署這版 API 與 Hosted，確認各 Agent 都換到新版，再讓 Team 主人加入 GitHub**（dev 的 client id 已在 `deploy/dev/dev.json`，加入才是啟用的動作）；工作台與 API 同一次部署。
- `deploy/dev/dev.json` 已加 `FA_CONNECTOR_GITHUB_CLIENT_ID`（GitHub App 的 client id，不是祕密，和同檔的 Entra client id 一樣）；`deploy/stage/stage.json` 還沒加。client secret 不進 repo。

## 6. 工具 allowlist（20 個）

用官方 server v2.3.0 本機 `--read-only --toolsets repos,issues,pull_requests,actions` 跑 `tools/list`，25 個工具都是 `readOnlyHint=true` [本機實測]；去掉和根因無關或較敏感的 5 個（`search_repositories`、`list_repository_collaborators`、`get_label`、`list_issue_fields`、`list_issue_types`）：

- CI：`actions_get`、`actions_list`、`get_job_logs`
- 部署了什麼、改了什麼：`get_commit`、`list_commits`、`search_commits`、`get_file_contents`、`search_code`、`list_branches`、`list_tags`、`get_tag`、`get_latest_release`、`get_release_by_tag`、`list_releases`
- 為什麼改、有沒有人回報：`pull_request_read`、`list_pull_requests`、`search_pull_requests`、`issue_read`、`list_issues`、`search_issues`

模型看到的工具名是 `connector-github_read-<工具>`。加上這 20 個後，告警助理大約 75 個工具（低於 128）[推論：未含 FA 內建工具]。驗證時量輸入 token 的前後差；明顯增加就縮到約 12 個（去掉 `list_tags`、`get_tag`、`list_releases`、`get_release_by_tag`、`list_branches`、`list_issues`、`issue_read`、`search_issues`）。

寫入：沒有。`/readonly` 不列寫入工具，App 也沒有寫入權限。之後要開 issue 再另做寫入 entry（`always`，出卡）並給 App `Issues: Write`。

Prompt injection：issue、PR、commit 是別人寫的。FA 現有合約把工具結果當不可信資料，這次不加新規則。

## 7. Neal 的操作步驟（dev）

順序有關係：Foundry 為每條 connection 指派 redirect URL（`https://global.consent.azure-apim.net/redirect/<id>`），要等 connection 建好後才知道 [原始碼：`team_mcp.py` 的 `put_oauth2_connection` 不送 redirect URL；[擴充說明](../extending.md)「開啟 Teams connector」第 3 步，ARM 也是這個順序]。

1. **建 GitHub App**（Neal 用 `neallee2012` 登入 GitHub）：Settings → Developer settings → GitHub Apps → New GitHub App。
   | 欄位 | 填入 |
   |---|---|
   | GitHub App name | 任一不重複的名稱，例如 `fa-dev-sre-readonly` |
   | Homepage URL | 任一網址，例如 repo 網址 |
   | Callback URL | 先填 `https://localhost/`（第 5 步換掉） |
   | Expire user authorization tokens | 勾選 |
   | Request user authorization (OAuth) during installation | 不勾 |
   | Enable Device Flow | 不勾 |
   | Webhook → Active | 取消勾選 |
   | Repository permissions | Actions、Contents、Issues、Pull requests 設 **Read-only**（Metadata 自動 Read-only），其他 No access |
   | Account permissions | 全部 No access |
   | Where can this GitHub App be installed | Only on this account |

   建立後在 App 頁面記下 Client ID，按 Generate a new client secret（只顯示一次）。兩個都不要貼進對話或 repo。
2. **安裝到 repo**：App 頁面左側 Install App → `neallee2012` → Only select repositories → 只選 `foundry-agents`。
3. **設 client ID**：這版程式部署到 dev 後，dev API（`ca-fa-behavior-poc`）加環境變數 `FA_CONNECTOR_GITHUB_CLIENT_ID=<Client ID>`（dev 雲端寫入）。
4. **啟用**：dev 工作台 → 左下 ⚙「Agent Team 設定」→ Connectors → GitHub 卡片：貼 client secret → 加入。這會建 Foundry connection 與 toolbox `fa-connector-team-one-github`（dev 寫入）。
5. **讀回 redirect URL，加進 App**：唯讀讀回這條 connection 的 redirect URL（`https://global.consent.azure-apim.net/redirect/<id>`），到 GitHub App 設定頁把 Callback URL 換成它，Save。
6. **按同意**：助理第一次用到 GitHub 時，對話出現連線卡；打開同意連結，GitHub 授權畫面會列出 App 的權限與 repo，當場核對是唯讀、只有選定的 repo，再按 Authorize；回卡片按「我連好了，繼續」。

沒有 Entra 動作，也不碰 stage。

## 8. 驗證計畫

1. 部署後依第 7 節操作；讀回 toolbox 與 connection：URL、20 個工具、`never`、redirect URL。用 toolbox 的 `tools/list` 確認 20 個都在、都是 `readOnlyHint=true`。
2. **測試 A**：對話問「`原私有 repo` main 最近 5 個 commit 和最新一次 CI 結果」。通過＝有呼叫 `list_commits`、`actions_list`，內容和 `gh` CLI 對得上，沒出批准卡；記錄 token 前後差。
3. **測試 B**：對 dev 的 `ca-fa-behavior-poc` 注入一個 App 錯誤告警（沿用 issue-1440 的方式）。通過＝助理從 revision 字尾讀到 commit，呼叫 `get_commit`／`pull_request_read`，講出是哪個 PR 與那個 commit 的 CI 結果；不改程式或提示詞。
4. **負向**：revision 字尾換成不存在的 SHA，期望回答查不到，不編造。
5. **寫入邊界**：問「幫我開個 issue」，期望沒有工具可呼叫，只產出提案文字。
6. **隔夜**：同意後隔一晚再送一個告警回合，確認 refresh 成功；失敗就停，報告並改走 D。

## Verified against

- 程式基準：`a8b82807` 加本 PR 未提交差異。
- 已讀程式：`shared_context/` 的 `connector_registry.py`、`team_connector.py`（`_ensure_connection`）、`team_connector_wire.py`、`team_connector_api.py`、`team_mcp.py`（`put_oauth2_connection`）、`native_toolbox.py`（`_read_only`、`_tool_note`）；`web_test_console/` 的 `team_connectors.py`、`native_consents.py`、`index.html` 的 Connectors 卡片。
- 實際驗證（本機 Linux，離線）：`tests/shared_context/` 的 `test_team_connector_api.py`、`test_team_connector_narrowing.py`、`test_native_toolbox.py`、`test_web_test_console_team_connectors.py`、`test_native_profile_snapshot.py` 等 connector 相關測試通過。`test_web_test_console_workbench.cjs` 新增的 GitHub 卡片測試這次沒跑（本機不能執行 node）。
- 限制：沒在 dev 跑；第 4.5 節的未驗證項都還沒驗。

## 依據（官方文件，2026-12-07 讀取）

- Foundry toolbox：https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/toolbox
- Foundry MCP 工具：https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/model-context-protocol
- Foundry MCP 認證：https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/mcp-authentication
- Foundry 使用者委派（OAuth2 connection 屬性）：https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/configure-user-delegation
- GitHub 遠端 server（URL 路徑、toolsets）：https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md
- GitHub MCP README：https://github.com/github/github-mcp-server
- GitHub OAuth scopes：https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps
- GitHub App 使用者 token：https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app
- GitHub App token 更新：https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/refreshing-user-access-tokens
- GitHub App installation token：https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation
- SRE Agent GitHub connector：https://learn.microsoft.com/en-us/azure/sre-agent/github-connector
- SRE Agent 設定 OAuth：https://learn.microsoft.com/en-us/azure/sre-agent/setup-github-connector
- SRE Agent BYO GitHub App：https://learn.microsoft.com/en-us/azure/sre-agent/connect-github-enterprise-cloud
- Azure MCP Monitor：https://learn.microsoft.com/en-us/azure/developer/azure-mcp-server/tools/azure-monitor
- ARM MCP 工具：https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-tools
- Grafana 遠端 MCP：https://learn.microsoft.com/en-us/azure/managed-grafana/azure-monitor-dashboards-mcp-server
