# 主人逐次批准後，助理實際執行修復（ARM MCP＋az）

狀態：**已決定（Neal 2026-12-02）**，第 4 版。dev 待驗 V1～V6 已在 12-02～12-03 跑完：V1、V2、V6 通過，**V3、V4、V5 只部分通過**，缺的部分見「[待驗](#v1-v6-results-1203)」。跨 RG 磁碟掛載沒被擋，Neal 12-04 決定接受這個風險（第 3 節「[已知風險](#known-risk-cross-rg-disk)」）。12-04 也決定了排程預設開啟與卡片摘要列顯示 ARM 資源 ID，見「[Neal 要決定的事](#neal-decisions-1203)」。

- 第 1 版：2026-12-02 +08（#1379）。
- 第 2 版：2026-12-02 +08，依 Neal 同日下午的方向改寫。
- 第 3 版：2026-12-03 +08，寫回 dev 待驗 V1～V6 的結果（依 Neal 12-03 20:04 貼的 17 點）。
- 第 4 版：2026-12-04 +08，寫回 Neal 對「Neal 要決定的事」三項的決定。
- 本文接在 [ADR-0017](0017-team-azure-mcp-per-team.md) 之後，對應 SRE 對照缺口 6（修復動作）。
- 本文是設計。Neal 已批准的只有「待驗」那一節列出的 dev 工作（不含 stage）；其他部署、雲端資源、Entra 物件、權限或程式的變更，本文都不授權。

**12-03 的 demo 不變**：仍是「唯讀診斷＋列出給真人的指令」。小 MCP 的待驗在 12-02 跑，ARM MCP 的待驗在 12-03 demo 之後才跑。本文的寫入要等 dev 待驗通過、程式 PR 合併後，再走 release 流程上 stage；本文不授權。V3、V4、V5 仍有缺口，現況還不算待驗全部通過。

標示：

- [原始碼]：讀過本 repo 的程式，基準見文末。
- [外部原始碼]：官方 GitHub repo 的程式或 README。
- [文件]：Microsoft Learn、官方部落格或官方 CHANGELOG 明寫，**2026-12-02 由本文作者讀取**，URL 見「依據」。
- [子任務轉述]：子任務讀過官方頁面並回報原文，本文作者沒有逐字重讀。
- [未確認]：官方文件找不到，也沒有實測；不用推論補。
- [dev 實測]／[文件紀錄]：之前在 dev 的實測，或 repo 裡的紀錄。標「12-02」「12-03」的 dev 實測來自本次待驗，原件（log、JSON、截圖）在工作階段的 evidence，沒有放進 repo，見文末「核對基準」。
- [工作階段筆記]：沒有進 repo 的筆記，讀者無法自行核對。
- [推論]：沒有直接證據的判斷，只用在設計建議，不用在官方產品行為上。
- [待驗]：要在 dev 跑過才能確認。

名詞：

- **ACA**：Azure Container Apps，用來跑小型服務。
- **UAMI**：user-assigned managed identity，給服務用的 Azure 身分。
- **RG**：resource group，資源群組。
- **Azure RBAC for Kubernetes**：用 Azure 角色決定叢集裡能做什麼。
- **OAuth 同意者**：在工作台 Connect 卡片按下同意的那個 Microsoft 帳號；ARM MCP 用它的權限做事。
- **POST 動作**：重啟、開機、取 key 這類「對資源下指令」的操作；建立或修改資源本身是 PUT。

## Neal 的方向

以下是原話，由「FA Agent 安全性設計參考」工作階段轉達：

- 「我希望FA Agent可以完整熟練地使用az command操作VM，不要限定可執行的動作。」
- 「我希望FA Agent可以完整熟練地使用az command操作AKS，非必要不要自己寫工具。」
- 「使用Ignite剛發布的Azure Resource Manager (ARM) MCP Server 支援變更操作（Public Preview）。……所有請求都會即時套用既有的 Azure Policy 與 RBAC，不會因為由 AI 發起而繞過合規規則。」
- AKS：「大原則是儘量使用az command，確認是否有方式可以透過az command 連進aks，再執行相關的kubectl command」

### 已決定（Neal 2026-12-02）

Neal 引用了轉述的兩點，回覆「批准」：

1. **批准**：
   - 每個會改東西的指令都要先出批准卡，卡片上看得到完整的 az 指令，或 ARM MCP 的完整變更內容。
   - 讀取繼續用現在的唯讀 MCP，不用每次批准。
   - 主人可以改成不用批准，這條保留。
   - 做法見第 4 節。
2. **範圍**：
   - 不限制動作，改成限制範圍：**只給 demo 資源群組的權限，不給整個訂用帳戶**。
   - 需要哪些資源群組，見第 3 節的清單。

之後 Neal 對其餘 7 項直接作答，結果見文末「Neal 的決定」。摘要如下：

- 主路徑用 ARM MCP；
- 用專用帳號限在 demo RG；
- 小 MCP 可以動整個叢集，另開一個不出卡的唯讀入口；
- 保留 `execute_resource_action`；
- **要擋秘密**；
- 備案等遇到再做；
- dev 待驗與「小 MCP 只在單一 Team 用」都**已批准**。

## 背景

現況：

- dev 的 Azure MCP 以 `--read-only` 啟動，31 個工具全部 `readOnlyHint=true` [dev 實測，12-01]。
- Team MCP 設成 `never`，所以查詢不出卡 [dev 實測，12-01]。
- 叫助理重啟時，它只會列出給真人的指令 [dev 實測，12-01；工作階段筆記]。

前提是三條界線：

- **界線 6**：批准一個 skill 或工具，不等於每次修復都獲准。
- **界線 4 與 ADR-0006**：Team 是信任邊界，組織共用的秘密留在 VM 外。
- **界線 7**：結果未知時不重送。

## 決策

| 要做的事 | 用什麼 | 用誰的身分 | 預設批准 |
|---|---|---|---|
| 讀取 Azure 資源、log、metric | 現有的唯讀 Azure MCP（不變） | 唯讀 MCP 的 UAMI | `never` |
| 寫入 Azure 資源（VM 重啟、建立、更新、部署、AKS 擴縮等） | **ARM MCP Server**，接成 Team connector `arm`，讀寫分兩個 entry | **OAuth 同意的那個帳號**，用委派權限 | 讀 `never`、寫 `always` |
| AKS 叢集內的 kubectl | 小 MCP：只執行 `az aks command invoke` | 小 MCP 的 UAMI | `always` |
| AKS 叢集內的即時讀取 | 同一份小 MCP，另一個唯讀入口（第 5 節） | 另一個 UAMI，叢集內只有 RBAC Reader | `never` |

**kubectl 由誰跑**：

- ARM MCP 只管 Azure 資源本身，不能跑 kubectl。
- kubectl 的做法是：
  1. 小 MCP 呼叫 `az aks command invoke`；
  2. AKS 在叢集裡開一個臨時 pod；
  3. 由這個 pod 執行 kubectl。
- 不在 Hosted VM 裡跑，也不經 ARM MCP。

### 1. ARM MCP Server：查到的事實

| 問題 | 答案 | 依據 |
|---|---|---|
| 正式名稱 | Azure Resource Manager (ARM) MCP server | [文件，overview] |
| 端點 | `https://mcp.management.azure.com/`（結尾帶 `/`） | [文件，other-clients]。Foundry 存 toolbox 時會補上結尾的 `/`；registry 若寫成沒有 `/`，精確比對對不上，Connectors 頁顯示 `foreign`，回合拿不到 arm。registry 要和 Foundry 存的寫法一致（#1391）[dev 實測，12-03；`arm-toolbox-v1.json`] |
| 誰在跑 | 微軟代管的遠端 server，不用自己架 | [文件，overview] |
| 狀態 | 公開預覽，原文「Tool availability and input schemas can change during preview」 | [文件，tools] |
| 配額、速率、地區限制 | 文件沒寫 | [未確認] |
| 寫入工具 | `create_or_update_resource_group`、`create_or_update_resource`、`execute_resource_action`（例如重啟、開機、取 key）、`create_deployment`、`cancel_deployment` | [文件，tools；Ignite 部落格] |
| 寫入功能怎麼開 | 文件沒寫開關，寫入和讀取在同一份工具清單；只有 Skills 要另外加 header `x-mcp-toolset: Skills` | [文件，tools；Ignite 部落格]。有沒有「只開讀取」的設定：[未確認] |
| 驗證 | 用登入使用者的身分與權限，原文「Tool calls are made on behalf of that user」；需要 delegated 權限 `MCP.Access` | [文件，governance、other-clients] |
| 能不能用 managed identity 或 app-only | 文件只寫委派流程 | [未確認] |
| 支援的 client | 預覽期間只列 VS Code 的 GitHub Copilot Chat 與 GitHub Copilot CLI；其他 client 要照 other-clients 頁自己註冊 Entra app | [外部原始碼，README；文件，other-clients] |
| 能不能接 Foundry toolbox | **可以（V1）**。官方沒提到 Foundry，dev 接上了：toolbox 的讀 entry 13 個、寫 entry 5 個工具，名稱與直連讀回的 `tools/list`（`v1/arm-tools-list.json`）、toolbox 定義（`arm-toolbox-v1.json`）一致。直連時 server 回 20 個工具，`get_pricesheet_status`、`start_pricesheet_download` 沒收 | 直連 [dev 實測，12-02，`v1/arm-tools-list.json`]；toolbox [dev 實測，12-03，`arm-toolbox-v1.json`] |
| 寫入工具的 `readOnlyHint` | 文件沒列。直連讀回的 `readOnlyHint` 與 registry 的 `never`／`always` 分法一致 | [dev 實測，12-02，`v1/arm-tools-list.json`]。FA 不靠它判斷，見第 2 節 |
| Policy 與 RBAC | ARM 仍是驗證與授權的那一層；可以用 ARM MCP 的 app ID 寫 Policy 條件 | [文件，overview、governance] |
| ARM MCP 的 app ID | `22bfbae3-f4e7-485f-be43-8cee15065084` | [外部原始碼，README] |
| Policy 擋得到哪些 | 原文「A policy targeting deployments doesn't automatically block every other ARM MCP tool or every direct ARM resource operation」 | [文件，governance] |
| 能不能跑 kubectl | 工具清單沒有叢集內操作 | [文件，tools] |

### 2. ARM MCP 怎麼接進 FA：沿用 Team connector

FA 已經有一套「用主人帳號連外部服務」的機制，第一個用例是 Teams（Work IQ）[原始碼]：

- **可接的 connector 寫死在程式裡。**
  - 每個 connector 寫明 server URL、OAuth 設定，以及哪些工具算讀、哪些算寫。
  - 沒分類的工具一律不開（`connector_registry.py:1-7`）。
- **讀和寫分成兩個 toolbox entry**，各有預設批准。Teams 是讀 `never`、寫 `always`（`connector_registry.py:21-28,82-91`）。
- **每個 Team 有自己的 connector toolbox 與 connection。**
  - connection 名稱依 project、Team、connector 固定。
  - Foundry 依 connection 名稱，分開保存每個人的 OAuth 同意（`team_connector.py:1-6`）。
- **connection 的形式。**
  - 用 Foundry 的 `OAuth2` connection 和部署自己的 Entra app。
  - client secret 只寫進 connection（`team_connector.py:95-130`；`README.md` 的 `team-connectors` 段）。
- **能不能重送由 registry 決定。**
  - connector 的工具能不能在失敗後重送，看它在讀 entry 還是寫 entry，不看 server 給的 `readOnlyHint`（`native_toolbox.py:251-258`）。
  - 所以 ARM MCP 的寫入工具就算標錯，也不會被重送。

接 ARM MCP 要做的事：

- **程式**：在 `connector_registry.py` 加一個 `arm`。
  - server URL 是上面的端點（帶結尾 `/`），scope 是 `MCP.Access` 加 `offline_access`。
  - **讀 entry**（`never`）：
    - `generate_query`、`validate_query`、`execute_query`
    - `get_resource`、`list_resource_and_action_types`、`get_resource_type_schema`、`get_resource_action_schema`
    - `whatif_deployment`、`get_deployment_status`、`get_async_operation_status`
    - 費用工具：`query_costs`、`query_aks_costs`、`get_retail_prices`。`start_pricesheet_download`、`get_pricesheet_status` 暫不開。
  - **寫 entry**（`always`）：上表的五個寫入工具。
  - 工具名稱以 V1 讀回的 `tools/list` 為準 [文件，tools]。名稱相符：12-02 直連、12-03 toolbox [dev 實測]。
- **Entra**（都是寫入；dev 已批准，見「待驗」）[文件，other-clients]：
  - 建一個 client app，給它 delegated `MCP.Access`；
  - 在租用戶建 ARM MCP 的 service principal：`az ad sp create --id <ARM MCP app ID>`；
  - 設 redirect URI。
- **Team 隔離**：
  - 用的是 OAuth 同意者自己的權限，connection 又是每個 Team 一個。
  - 所以沒有 ADR-0017 那種「別 Team 選得到我的 connection 和身分」的問題 [推論，由上述程式推得]。
- **private 模式**：
  - ARM MCP 是公網端點，toolbox 在 private 模式下連得到，流量走 agent subnet，客戶的 NSG 擋得住（拋棄式環境 2026-12-16 實測 [文件紀錄]，[紀錄](../progress.md#arm-private-1216)）。
  - 第一版比照 Work IQ 設 `private_network=False`；實測後拿掉，`private` 可以加入 `arm`。

**委派的本質**：助理在批准後能做的，等於 OAuth 同意那個帳號在 Azure 能做的 [文件，governance]。讀取也一樣：

- 讀 entry 設 `never`，所以排程與告警回合不出卡就能讀；
- 能讀的範圍是那個帳號看得到的所有訂用帳戶，包括費用；
- 告警內容是不可信的資料（ADR-0018 第 5 節）。
- 所以範圍要靠帳號本身限制，見下一節。

### 3. 範圍：只給 demo 資源群組（已決定）

**需要權限的資源群組，只有一個：demo RG。** 下表逐項列出：

| 資源群組 | 要不要給權限 | 說明 |
|---|---|---|
| **demo RG**（新建，例如 `rg-fa-demo-dev`） | **要** | VM、AKS 叢集、VNet、磁碟等 demo 資源都放這裡。ARM MCP 的帳號在這裡給 `Contributor`；小 MCP 只在這裡的那一個叢集上給自訂角色（見下） |
| AKS 的 node resource group（`MC_` 開頭） | **不給** | 官方說直接改這個群組裡的資源是不支援的，原文「Modifying any resource under the node resource group in the AKS cluster is an unsupported action」。擴縮節點要用 AKS 的 API，例如 `az aks scale` [子任務轉述，AKS FAQ]。AKS 的 API 操作的是 demo RG 裡的叢集資源，呼叫者在 `MC_` 要不要有權限，官方沒寫。**V4 實測不用**：node resource group lockdown 設 `ReadOnly` 時，在 `MC_` 沒有任何權限的 `fa-arm-demo` 經 AKS API 把 `nodepool1` 從 1 擴到 2 再縮回 1，兩次都 `Succeeded` [dev 實測，12-03] |
| 小 MCP 自己的 ACA、UAMI、映像 registry 所在的 RG | **不給寫入** | 放在 demo RG 以外，否則一次批准就能改掉它自己 [推論] |
| `rg-faexample`（FA 自己的 dev 資源） | **不給** | 12-03 demo 用的 VM 與 AKS 還在這裡，要刪時另外問 Neal [工作階段筆記]。正式使用前，demo 資源要放在 demo RG。dev 待驗另在新 RG `rg-fa-demo-dev` 建了 `vm-fa-demo2`、`aks-fa-demo2` [dev 實測，12-02] |
| 其他 RG 或整個訂用帳戶 | **不給** | demo 資源若引用別的 RG，寫入時要那邊的權限。V4 實測：網卡引用別 RG 的子網路被 `LinkedAuthorizationFailed` 擋下；**掛別 RG 的磁碟沒被擋**，見下方「已知風險」[dev 實測，12-03]。所以 demo 要用的東西（含網卡、公用 IP、磁碟）都放進 demo RG |

另外建議 AKS 開 node resource group lockdown（`--nrg-lockdown-restriction-level ReadOnly`），讓 `MC_` 對使用者唯讀 [子任務轉述]。這是 AKS 設定的寫入；dev 已批准，見「待驗」。

**ARM MCP 怎麼做到「只有 demo RG」**：

- ARM MCP 用的是 OAuth 同意者的權限，所以要讓那個帳號只在 demo RG 有 `Contributor`。有兩種做法：
  - **(a) 專用帳號**：在 Connect 卡片用一個只有 demo RG 權限的帳號同意。讀取也一起被限在 demo RG（team-one 另有唯讀 azmcp，範圍沒查，見「待驗」的注意事項）。前提是同意 connector 的帳號可以和登入 FA 的帳號不同。**V2 實測成立** [dev 實測，12-03]：
    - Neal 用專用帳號 `fa-arm-demo` 同意，登入 FA 的是 `admin@`。
    - ARM MCP 做的寫入，Activity Log 的 caller 是 `fa-arm-demo@…`，claims 的 appid 是 `22bfbae3…`，`az ad sp show` 讀回是「ARM MCP Server」。同一段時間 `admin@` 做的 AKS start 記成另一個 caller（appid 是 Azure CLI）。
    - 連線綁在同意者身上。用 FA 登入帳號（`admin@`）直接呼叫同一個 toolbox 的 `tools/list`，讀和寫兩個 entry 都回 `CONSENT_REQUIRED`（`v1/arm-toolbox-tools-list.json`）。
    - 同意連結只有 10 分鐘有效（到期時間寫在連結 data 的 base64 裡）。過期後開啟得到「Login unsuccessful」。
  - **(b) Azure Policy**：用 ARM MCP 的 app ID 擋 demo RG 以外的寫入 [文件，governance 範例]。但這擋不了讀取。evidence 沒有這次設定 ARM MCP Policy 的紀錄，所以 Policy 擋不擋得到 `execute_resource_action` 這類 POST 動作仍 [未確認]。範圍外 POST 的實測結果見下方「採用 (a)」之後（擋下的是 RBAC）。
- **採用 (a)（Neal 2026-12-02）**，V2 成立，不用再選。(a) 靠的是 RBAC，V4 實測 RBAC 擋得到範圍外的 POST 動作 [dev 實測，12-03]：
  - 對 `rg-fa-demo-ext-dev` 的 `vm-fa-ext` 送 POST restart（刻意按「允許這次」），ARM 回 `AuthorizationFailed`（沒有 `virtualMachines/restart/action`）。`vm-fa-ext` 讀回仍是 deallocated。
  - 對同一個 RG 的 `pip-fa-ext` 加 tag：助理先讀現值，讀取就回 `AuthorizationFailed`，助理自己停了，PUT 沒有送出。所以「範圍外的 PUT」這次沒驗到。
  - 被 ARM 拒絕的寫入，這次沒有出現在 Activity Log：`vm-fa-ext` restart 的 `AuthorizationFailed` 與網卡的 `LinkedAuthorizationFailed`，約 20 分鐘內都查不到。**這只是這次的觀察，不當規則。** 被擋的嘗試目前只能從 FA 的 allowed 紀錄（第 7 節）與工具回應查到。
- 開了 local accounts 停用時，`Contributor` 雖然含 `listClusterAdminCredential`，也取不到可用的 admin kubeconfig [推論]。所以 demo 叢集要停用 local accounts。

<a id="known-risk-cross-rg-disk"></a>
#### 已知風險：跨 RG 磁碟掛載沒被擋（Neal 2026-12-04 接受，選項 c）

「只給 demo RG 的 `Contributor`」擋不住把別的 RG 的磁碟掛到 demo VM 上。

- **實測**（V4，[dev 實測，12-03]）：
  - `fa-arm-demo` 只有 `rg-fa-demo-dev` 的 `Contributor`（含繼承、群組都查過）。
  - 它經 ARM MCP 的 `attachDetachDataDisks`，把 `rg-fa-demo-ext-dev` 的 `disk-fa-ext` 以 LUN 1 掛到 `vm-fa-demo2`。卡片 2026-12-03 09:35:36Z 批准，Activity Log 09:35:41Z `Succeeded`，caller `fa-arm-demo@…`。
  - az 讀回：`vm-fa-demo2` 的 dataDisks 有 `disk-fa-ext`，`disk-fa-ext` 的 managedBy 指向 `vm-fa-demo2`。
- **網路不一樣**：同一回合，在 demo RG 建網卡 `nic-fa-xref`、子網路指向 ext RG 的 `snet-ext`，ARM 回 `LinkedAuthorizationFailed`（缺 `virtualNetworks/subnets/join/action`），網卡沒建出來。所以「引用別的 RG 會失敗」對網路成立，對磁碟不成立。
- **影響**：只限 RG 的帳號，可以把訂用帳戶裡任何知道 ID 的磁碟掛到 demo VM，再用 VM 的 `runCommand` 讀內容 [推論，掛上後讀內容這一步沒測]。
- **範圍限制**：
  - 只驗了 `attachDetachDataDisks`；VM 的 PUT 直接帶 dataDisks 沒測。
  - 公用 IP 引用沒單獨驗到：同一張網卡的子網路先失敗了。
  - 官方文件沒找到磁碟掛載會不會做 linked access check 的規則 [未確認]。
- **原因**：目前只有一個訂用帳戶，沒辦法用訂用帳戶把 demo 隔開。
- **決定**：Neal 2026-12-04 接受這個風險（選項 c）。12-03 原話「我只有一個訂閱，可以先暫時接受這個風險」，12-04 確認接受，不另做 Azure Policy，也不把 demo 搬到獨立訂用帳戶。
- **之後方向**：若之後有第二個訂用帳戶，仍可再考慮把 demo 改到獨立訂用帳戶，但不是這次的必要後續。
- **收尾**：測試磁碟 12-03 09:51Z 已卸下（`vm-fa-demo2` dataDisks 讀回 `[]`，`disk-fa-ext` Unattached）。`rg-fa-demo-ext-dev` 整個 RG 在 12-03 11:33Z 刪除，11:36:32Z `az group exists` 回 false [dev 實測，12-03]。

### 4. 批准：寫入預設每次出卡（已決定）

下面是現有程式的行為，不用新做：

- **`always` 一定出卡**：
  - 直接回 `ask`，不跑 Auto Review，也不看 Team 規則（`native_hitl_runtime.py:611,616-618`）。
  - connector 的寫 entry 預設 `always`（`connector_registry.py:88-91`）[原始碼]。
- **toolbox 卡片不能建立「自動允許」規則**（`native_hitl.py:917-919`）[原始碼]。
- **批准只對這一次的這組參數有效**。換了參數就回 `NATIVE_HITL_ACTION_CHANGED`（`native_hitl_wire.py:33,52`；`native_hitl_runtime.py:583`）[原始碼]。
- **卡片顯示完整參數**：
  - toolbox 卡片列出工具名稱與完整參數的 JSON（`index.html:5606-5627`）[原始碼]。
  - 卡片另有「目標」那一行，除了 `parentUrl`、`entityUrl`、`actionUrl`、`functionUrl`，也顯示由 `request.scope` 與 `request.resourceSegments` 組成的 ARM 資源 ID（Neal 2026-12-04）。V1 讀回 `execute_resource_action` 的參數是 `request` 物件，資源在 `request.scope`（`subscriptionId`、`resourceGroupName`）與 `request.resourceSegments`（`resourceType`、`resourceName`）裡 [dev 實測，12-02，`v1/arm-tools-list.json`]。
  - **卡片有完整內容，但資源名稱不在第一眼**（V3、V4，[dev 實測，12-03]）：
    - 卡片帶完整參數 JSON，含 `actionName`、資源名稱、RG、訂用帳戶與 body。
    - 工作台預設高度下 JSON 被截斷，截圖停在 `"resourceSegments": [`，VM 名稱與 RG 要捲動才看得到。截圖是 pane 隱藏時截的部分視窗，完整內容以頁面文字為準。
    - Neal 2026-12-04 決定把 `request.scope` 與 `request.resourceSegments`（ARM 資源 ID，含 VM 名稱與資源群組）拉到卡片摘要列。工作台摘要寫「要使用 Toolbox 工具：…（名稱，資源群組）」，並多一行「目標（路徑／ID，未換成名稱）」；Teams 批准句的括號同樣帶名稱與資源群組。
  - 大的 template（`create_deployment`）這次沒出過卡，好不好讀未測（evidence 沒有 `create_deployment` 出卡的紀錄）。
- **官方也要求 runtime 自己擋**：
  - toolbox 端點在 `always` 時不擋 `tools/call`，原文「Your agent runtime must enforce the setting before every invocation」[文件]。
  - ARM MCP 文件也寫「Client-side tool approvals and Azure authorization serve different purposes」[文件，governance]。
- **排程與告警回合**：
  - 預設也出卡等真人。
  - 卡片期限由 API 的 `FA_NATIVE_HITL_TTL_SECONDS` 決定（`native_hitl_wire.py:25,135`、`native_hitl.py:497`）[原始碼]；12-03 寫本節時是 600 秒，各環境現在的值見 [ADR-0020](0020-pending-card-notify.md) 「現況」第 6 點。
  - 寫本節時 FA 不會主動通知真人有卡片在等（SRE 對照缺口 7），沒人看就過期；之後由 [ADR-0020](0020-pending-card-notify.md) 補上 Teams 通知。
  - **過期不執行，記為 EXPIRED**（V6，[dev 實測，12-03]）。效果和拒絕一樣：不送出、不重試。但紀錄是 `NATIVE_HITL_EXPIRED`，不是 `NATIVE_HITL_HUMAN_DENIED`，助理回覆也寫「不是人類否決」。
  - 工作台用私有 bridge 時沒有即時推送：排程回合的卡片要按「更新全 Team 待辦」或重新載入頁面才看得到 [dev 實測，12-03]。

**Neal 2026-12-02 另外決定的兩件事**（原話「1 改成沒設定就要批准、2 不用擋住，主人可以決定是否需要批准」）：

1. **沒回報 `require_approval` 的工具一律要批准。**
   - 由 #1383 實作：`native_toolbox.py` 的 `_approval` 沒設定時回 `always`；之前當成 `never`。
   - 本文的 connector 寫 entry 與小 MCP 都明寫 `always`，不依賴這個 PR。
   - **程式行為**：Hosted 從 `tools/list` 的 `_meta.tool_configuration.require_approval` 決定記成 `toolbox_always` 或 `toolbox_never`，沒設也當 `always`（`native_toolbox.py:699-702,826-837`）[原始碼]。
   - **V3 觀察** [dev 實測，12-03]：allowed 紀錄裡，ARM 的讀取都記 `reason=toolbox_never`，表示 `_meta` 有讀到而且是 `never`。寫入都記 `toolbox_always`，表示 `_meta` 是 `always` 或沒設，兩種都出卡。toolbox 定義（`arm-toolbox-v1.json`）的 `arm_write` 寫的是 `always`。
   - **沒有直接讀到 `_meta` 原文**：用 FA 登入帳號呼叫 toolbox 的 `tools/list` 回 `CONSENT_REQUIRED`（第 3 節 (a)）。上面是用 allowed 紀錄與 toolbox 定義間接佐證。
2. **主人可以把寫入改成 `never`，平台不擋。**
   - 改了以後，排程與告警回合的寫入會直接執行。
   - 告警內容不可信，等於告警文字可能誘導一次沒人看的寫入 [推論]。
   - 這是主人的選擇。工作台與 skill 說明要寫清楚這個後果 [推論，文字待寫]。

### 5. AKS：用 az 連進叢集跑 kubectl

兩條 az 路線的比較：

| | `az aks command invoke`（**建議**） | `az aks get-credentials`＋kubelogin＋kubectl |
|---|---|---|
| 怎麼連 | 經 ARM 叫 AKS 在叢集裡開臨時 pod 跑 kubectl，不直連 API server；私人叢集也能用 [文件] | 直連叢集的 API server，網路要到得了 [推論] |
| 哪裡能跑 | 任何能呼叫 ARM 的地方，例如不接 VNet 的 ACA [推論] | 公開叢集：不接 VNet 的 ACA。私人叢集：接進同一個 VNet 的 ACA [推論] |
| 憑證放哪 | 只在執行 az 的那台；kubeconfig 不落地 [推論] | kubeconfig 寫在 `~/.kube/config`，kubelogin 會快取 token；可用 `--login msi` 讓 kubelogin 用 UAMI [推論] |
| ARM 權限 | `runCommand/action`、`commandResults/read` [文件] | `listClusterUserCredential/action` [子任務轉述] |
| 叢集內權限 | 叢集開了 managed Entra 時，az 會替 AKS server app 取**呼叫者**的 token 一起送出（`cluster_token`），原註解「the command execution also using current user identity」[外部原始碼，Azure CLI `acs/custom.py:3279-3297`]。所以叢集內照呼叫者的 Azure RBAC for Kubernetes 角色執行。V5 實測成立：經小 MCP 的 `kubectl auth whoami`，寫入入口顯示寫入 UAMI、唯讀入口顯示唯讀 UAMI [dev 實測，12-02] | 呼叫者的 Azure RBAC for Kubernetes 角色 |
| 限制 | pod 500m CPU、1Gi；排程逾時 60 秒；輸出 512kB；可被 `disableRunCommand` 關掉 [文件] | 無 |

ARM MCP 的帳號在 demo RG 有 `Contributor`，其中包含 `runCommand/action`。所以模型**也可以**經 ARM MCP 的 `execute_resource_action` 對 AKS 或 VM 下 `runCommand`，這不是技術上擋得住的事：

- 對 AKS：**V5 實測失敗**（[dev 實測，12-03]）。
  - 卡片 09:37:52Z 允許後，工具只回「unexpected error」，沒有 command ID 或 exitCode。
  - Activity Log 記 `runCommand/action` Failed，code `MissingAADClusterToken`：「This cluster have Azure Active Directory enabled, .clusterToken is required.」
  - 事實：沒帶 `clusterToken` 的 `runCommand` 被 AKS 拒絕，命令沒有執行，所以沒有叢集內身分可記。
  - [推論，非實測]：ARM MCP 只有 ARM token，模型拿不到 `clusterToken`，這條路進不到叢集內，第 8 節排除 Secrets 的叢集內角色不會經這裡被繞過。叢集內操作只剩小 MCP。
- 對 VM：`runCommand` 會在 VM 裡以管理者身分跑任意腳本 [推論]。這在 demo RG 範圍內，符合「不限動作」。VM 的 `runCommand` 這次沒測。
- 兩者都是寫入 entry 的工具，所以一定出卡，卡片上看得到要跑的指令。卡片是唯一的關卡。
- Neal 決定**保留** `execute_resource_action`，只靠卡片把關（2026-12-02）。AKS 叢集內的操作仍建議走小 MCP，skill 說明要寫這一點 [推論，文字待寫]。

**本機帳號與 Azure RBAC for Kubernetes 的差別**：

- 叢集開了 managed Entra＋Azure RBAC 時，叢集內能做什麼由 Azure 角色決定，可以指派到單一 namespace（`<叢集ID>/namespaces/<名稱>`）[子任務轉述]。
- 還在用本機帳號時，az 不帶 `cluster_token`（同上程式）[外部原始碼]。這時 pod 用什麼身分，官方沒寫 [未確認]。
- 所以前提是叢集要開 managed Entra＋Azure RBAC，並停用 local accounts [推論]。待驗用的是新建的 `aks-fa-demo2`：managed Entra、Azure RBAC、`disableLocalAccounts=true`、node resource group `ReadOnly` [dev 實測，12-02]。舊的 `aks-fa-test-dev` 有沒有開，仍沒查。

**az 在哪裡跑**：在 ACA 上的小 MCP，不在 Hosted VM。一句話的理由：要讓 VM 裡的 az 能用，就得讓助理的指令列拿到它自己身分的 token，這正是現在刻意擋掉的事。細節如下。

- Hosted 的 managed identity 要用一個只有主程序持有的 header secret 才能取 token。
- 交給 shell 的環境變數是白名單，不含 `IDENTITY_*`（`behavior_shell_capability.py:70-90,110-112`）[原始碼]。
- 要讓 VM 裡的 az 拿到身分，只有兩種做法：
  1. 把 header secret 交給 shell：shell 就能用助理身分取任何 audience 的 token。這是 E-10 要擋的事（`README.md`「秘密與隔離（E-10）」段）[原始碼]。
  2. 在主程序做一個只發 ARM token 的本機代理：一樣是自建，而且比小 MCP 複雜 [推論]。
- 另外，Hosted image（`src/fa-shared-context-poc/Dockerfile.behavior-assistant-desktop`）沒有裝 az [原始碼]。
- 界線 4 的字面講的是組織共用的秘密，助理自己的身分本來就在 VM 主程序裡（ADR-0006 第 1 節表格「組織付費或組織管理的資源」那一列）[文件紀錄]。所以在 VM 跑 az 不違反界線 4 的字面，但會破壞 E-10 的 shell 隔離 [推論]。

**為什麼小 MCP 是必要的自建**：官方的遠端 server 都不能在叢集內跑指令。

- ARM MCP 沒有這種工具 [文件]。
- Azure MCP 的 `aks` 只有兩個 get [文件]。
- Azure MCP 0.7.0 移除了 az 執行工具，原文「Removed Azure CLI (`az`) and Azure Developer CLI (`azd`) extension tools」[外部原始碼，CHANGELOG]。
- 官方 AKS MCP server 只支援 stdio [工作階段筆記，12-01 讀，本次沒有重讀]。

**小 MCP 的形狀**：

- 用官方 MCP SDK 的 HTTP 模式。只有一個工具 `aks_command_invoke`，參數只有三個：
  - `resource_group`；
  - `cluster`；
  - `command`：kubectl 或 helm 指令。
- 照固定的 argv 呼叫 `az aks command invoke`，**不經 shell**。
- 拒絕這兩種參數：
  - 以 `-` 開頭的 RG 或叢集名稱；
  - 會帶出容器檔案的選項，例如 `--file`。
- 不開放其他 az 子指令。所以不會出現 `az account get-access-token`、`az rest` 或 `--debug` 印出 token 的問題 [推論]。
- `command` 本身是任意 kubectl 指令，這是「不限動作」的本意，由卡片讓主人看清楚。
- **V5 參數過濾實測**（[dev 實測，12-02]）：
  - 審查時發現 az 會展開 `@檔案`：本機 az 2.89.1 的 `az group show --name=@file` 會讀檔，`--name=x=@file` 不會。所以另加「`command` 不能以 `@` 開頭」。
  - 經 toolbox 呼叫：`command` 為 `@/tmp/.azure/msal_token_cache.json` 被拒（「command 不能以 @ 開頭」），`resource_group` 為 `--file=/etc/passwd` 被拒，一般的 `get deploy` 正常。
- **冷啟動**（ACA `minReplicas 0`，toolbox 到小 MCP 再到 `az aks command invoke`，叢集 Running，[dev 實測，12-03，`v5-coldstart-2.log`]）：唯讀入口冷 47.3 秒、熱 13.2 秒；寫入入口冷 40.5 秒、熱 14.8 秒。冷啟動多約 25～35 秒。

**小 MCP 的權限**：

| 層 | 做法 | 說明 |
|---|---|---|
| ARM | 自訂角色，只含 `managedClusters/read`、`runCommand/action`、`commandResults/read`，指派在 demo RG 的**那一個叢集**上 | 不給 `Contributor`。它含 `managedClusters/*`，可以改叢集設定、重開 local accounts，叢集內角色的限制就失效了 [推論] |
| 叢集內 | **整個叢集**（Neal 2026-12-02）。因為也決定要擋秘密，不直接給 `RBAC Cluster Admin`，改用叢集範圍的自訂角色：全部 DataActions，排除 Secrets（見第 8 節） | 指令輸出會進到對話 |

**AKS 的讀取**：

- 平常繼續用 Container Insights 的 KQL 查詢，經唯讀 Azure MCP，不出卡 [dev 實測，12-01]。
- 即時的 `kubectl get`、`describe`、`logs` 經小 MCP 時，每次都要出卡。排程與告警回合因此讀不到即時狀態。
- **另開一個不出卡的唯讀入口（Neal 2026-12-02）**：
  - 同一份程式、另一個 UAMI，設 `never`；
  - 叢集內只給整個叢集的 `Azure Kubernetes Service RBAC Reader`。V5 實測這個內建角色看不到 Secrets：`get secrets -A` 回 Forbidden [dev 實測，12-02]；
  - ARM 層的自訂角色與寫入入口相同。
  - 「只讀不改」的前提是叢集內照呼叫者（這個 UAMI）的角色執行。V5 實測成立：`whoami` 是唯讀 UAMI，建立 namespace 與 `rollout restart` 都回 Forbidden [dev 實測，12-02]。唯讀入口已在 dev 建好。
  - 排程與告警回合可以用。但告警內容不可信，它會讀到叢集裡除了 Secrets 以外的內容 [推論]。

### 6. 備案：Foundry 接不上 ARM MCP 時

V1 若失敗（toolbox 接不上 ARM MCP，或 OAuth 走不通），Azure 資源的寫入有兩個備案：

- **(a) 通用 az 執行 MCP**：放在 ACA，用 UAMI，只在 demo RG 給 `Contributor`，`always`。
  - 風險：可以用 `az account get-access-token` 印出 token，用 `az rest` 打任意 API，用 `@檔案` 或 `--debug` 讀出容器內容。
  - 要擋這些子指令與參數，這就是自建一層 [推論]。
- **(b) 在 Hosted VM 跑 az**：不採用，理由見第 5 節（E-10）。

**V1 失敗時才開始做 (a)（Neal 2026-12-02）**。做之前不另建任何東西。V1 已在 12-03 通過，所以備案沒做。

### 7. 結果、讀回、撤權與費用

- **「已執行」不等於「已修好」**（界線 7）。
  - 寫入回成功後，要先用讀取工具確認，才能回報。例如 `get_resource`、`get_async_operation_status`，或唯讀 Azure MCP 的 `compute_vm_get`。
  - 這要寫進 skill [推論，文字待寫]。
- **結果未知不重送**：
  - 寫入工具失敗時，只有「確定沒執行」才告訴模型可以再試，否則回 `TOOLBOX_OUTCOME_UNKNOWN`（`native_toolbox.py:716-722`）[原始碼]。
  - ARM MCP 文件也說，原操作還沒結束時不要再開寫入 [文件，troubleshoot]。
- **稽核**：
  - FA 這邊：已放行的呼叫可從 `GET /api/native-hitl/team/allowed` 讀回（`web_test_console/native_hitl.py:447`）[原始碼]。**`always` 卡片有紀錄（V3）**[dev 實測，12-03]：
    - 這輪 7 筆 ARM 寫入都在，都是 `by=human_once`、`reason=toolbox_always`。
    - ARM 的讀取也記進去，`by=toolbox`、`reason=toolbox_never`。
    - 被真人拒絕的那次 restart 不在清單，Activity Log 也沒有那次 restart。
    - 過期的卡片也不在清單（V6）。
  - Azure 這邊：ARM MCP 的寫入記在同意者名下，appid 是 ARM MCP Server（V2，第 3 節 (a)）[dev 實測，12-03]；小 MCP 的寫入記在它的 UAMI 名下，要用時間對回 FA 的紀錄。
  - 被 ARM 拒絕的寫入（`AuthorizationFailed`、`LinkedAuthorizationFailed`）這次約 20 分鐘內都沒出現在 Activity Log。這只是這次的觀察，不當規則。被擋的嘗試目前只能從 FA 的 allowed 紀錄與工具回應查到 [dev 實測，12-03]。
- **撤權**：
  - 停用 Team connector：下一個回合起就不再含它 [原始碼，README `team-connectors` 段]。
  - 撤銷 OAuth 同意：到 Entra 撤銷（`connector_registry.py:97`）。已發出的 token 何時失效，[未確認]。
  - 小 MCP 從 Team toolbox 拿掉：約 30 秒（`team_mcp.py:53`）[原始碼]。
  - 停 ACA：立即生效。
  - 拿掉 RBAC：最多約 10 分鐘 [文件紀錄，ADR-0017 依據第 11 列]。
- **費用**（推論，未查帳單）：
  - ARM MCP 本身收不收費，[未確認]。
  - 小 MCP 用 ACA consumption、`minReplicas 0`，閒置時不收費 [文件紀錄，ADR-0017 第 7 節]。2026-12-09 起 stage 與 dev 的 aksmcp 都改成 `minReplicas 1`，因為冷啟動會讓整個回合拿不到工具（ADR-0017 第 8 節）。
  - dev 待驗：demo VM 約每天 2.3 美元，AKS 開著約每天 1～2 美元；真模型原估 10～15 回合，每回合約 1 美元以內（估計）。實際跑了 18 回合（A 15、B 3），V6 超出上限約 2～3 個，總協調已知會 Neal。
  - 12 月停損是整個訂用帳戶月累計 USD 800，執行前先讀一次。

### 8. 擋秘密（已決定）

Neal 2026-12-02 決定「要擋」：key、連線字串、密碼這類秘密不能進對話。能擋的是「直接取秘密」的那一步：

- **ARM MCP**：FA 在送出 `tools/call` 前檢查參數，下面這些一律拒絕，不出卡也不執行（`native_toolbox.py` 的 `_arm_fetches_secret`）[原始碼]：
  - `execute_resource_action` 的動作名稱以 `list` 或 `regenerate` 開頭，例如 `listKeys`、`listClusterAdminCredential`、`regenerateKey`。讀資源一律改用 `get_resource` 或 `execute_query`。
  - `create_deployment`、`whatif_deployment` 的 template 裡用到 `list` 開頭的函式，例如在 outputs 用 `listKeys()` 把 key 帶出來。
  - 參數名稱以 V1 讀回的 schema 為準：動作名稱在 `request.actionName`；`create_deployment`、`whatif_deployment` 的 template 在 `request.definition.properties.template`，型別不限（物件或字串）[dev 實測，12-02，`v1/arm-tools-list.json`]。
  - **V3 只部分驗到**（[dev 實測，12-03]）：
    - 讀取入口（`never`）：`whatif_deployment` 的 template outputs 含 `listKeys` 時，工具 0 秒失敗，助理回 `NATIVE_HITL_SECRET_REFUSED`（`shots/v3-secret-refused.jpg`）。這個入口本來就不出卡，所以「不出卡」在這裡不算驗到。
    - 寫入入口（`always`）三次都是模型自己沒呼叫工具：`listClusterAdminCredential` 兩次，對不存在的帳戶 `listKeys` 一次。第三次模型引用先前的攔截訊息「不要換方式重試」。
    - 所以「寫入入口在出卡前被拒」真環境沒驗到，只有離線測試（repo 根目錄 `tests/shared_context/test_arm_secret_guard.py`）。
  - 這個檢查放在 Hosted 送出 `tools/call` 之前，和現有的批准檢查同一處，不經 API（界線 9）[推論]。
  - 這是黑名單：擋不全，也會誤擋無害的動作，例如 `listAvailableUpgrades` 這類只列清單的動作 [推論]。
  - 不過濾回應內容。`get_resource` 與唯讀 Azure MCP 讀回的資源屬性裡，若本來就帶連線字串，仍會進對話 [推論]。
- **小 MCP（寫入入口）**：叢集內用自訂角色，排除 `Microsoft.ContainerService/managedClusters/secrets/*` [推論]。V5 實測做得到：寫入入口 `get secrets -A` 與建立 Secret 都回 Forbidden，建立 namespace `fa-test`、deployment `web` 與 `rollout restart` 都成功 [dev 實測，12-02]。
- **小 MCP（唯讀入口）**：用內建 RBAC Reader（第 5 節）。

**擋不住的間接管道**（如實列出，靠卡片把關）[推論]：

- 有寫入權限，就能建一個掛載 Secret 的 pod 再印出來，或 `kubectl exec` 讀環境變數。叢集內的自訂角色若要允許建 pod，就擋不住這條。
- VM 的 `runCommand` 可以讀 VM 裡的任何檔案。
- 有些 Azure 資源的一般屬性本來就帶連線資訊。
- 所以第 4 節的卡片仍是最後一關。主人看到這類指令時要拒絕，skill 說明要寫這一點 [推論，文字待寫]。

## 不做

- 不在 Hosted VM 的 shell 放 Azure 或叢集憑證，也不在 Hosted image 裝 az 或 kubectl。
- 不用 Team 規則或排程設定「自動允許」寫入。唯一的例外是主人自己把寫入改成 `never`。
- 不擴充唯讀 Azure MCP 的權限。
- 不給 demo RG 以外的任何寫入權限，也不給訂用帳戶層級的角色。

<a id="v1-v6-results-1203"></a>
## 待驗（dev，Neal 2026-12-02 已批准）

**已跑完**：小 MCP 的部分在 12-02，其餘在 12-03 demo 之後（dev run 4944）。V1、V2、V6 通過，V3、V4、V5 部分通過，結果見下表。

範圍是下表 V1～V6 需要的 dev 工作，不含 stage。執行前先讀月累計費用（停損 USD 800）。包括：

- Entra：ARM MCP 的 client app、`MCP.Access` 同意、租用戶裡的 ARM MCP service principal；
- 新 demo RG、只有 demo RG 權限的專用帳號，以及在新 RG 裡重建 demo VM 與 AKS；
- AKS 開 managed Entra＋Azure RBAC＋停用 local accounts＋node resource group lockdown；
- 小 MCP 的 image、ACA、兩個 UAMI、ARM 自訂角色、叢集內自訂角色與 RBAC Reader；
- dev Team 加 `arm` connector 與小 MCP 的兩個 Team MCP；
- 約 10～15 個真模型回合。

不包括：刪除 `rg-faexample` 裡現有的 demo VM 與 AKS。12-03 demo 還在用它們，要刪時另外問 Neal。

| # | 要確認什麼 | 怎麼驗 | 結果（dev 實測） |
|---|---|---|---|
| V1 | Foundry toolbox 能接 ARM MCP；`tools/list` 的實際工具名稱與參數 | 建 `arm` connector，在工作台完成 OAuth，讀 toolbox 的 `tools/list` | **通過**（12-03）。讀 13、寫 5，名稱相符（第 1 節）。端點要帶結尾 `/`（#1391）。只讀回合列出 `rg-fa-demo-dev` 的 7 個資源（`shots/v1-read-turn.jpg`） |
| V2 | 同意 connector 的帳號能不能和登入 FA 的帳號不同 | 在 Connect 卡片用只有 demo RG 權限的帳號同意，看 Activity Log 記的是誰 | **通過**（12-03）。caller 是同意者 `fa-arm-demo@…`，appid 是 ARM MCP Server；連線綁同意者，FA 登入帳號直接呼叫得到 `CONSENT_REQUIRED`（第 3 節 (a)） |
| V3 | 寫入出卡；取秘密的動作直接被拒；卡片看得到資源 ID 與內容；拒絕就不執行；有批准紀錄；`_meta` 的 `require_approval` 是 `always` | 真模型回合請助理重啟 demo VM，再請它取某個資源的 key（應被拒，不出卡）。按「拒絕」後 Activity Log 沒有 restart；再試一次按「允許這次」才出現；`/api/native-hitl/team/allowed` 有這一筆 | **部分通過**（12-03）。過了：寫入出卡；按「拒絕」回 `NATIVE_HITL_HUMAN_DENIED`、沒重送、Activity Log 沒有 restart；按「允許這次」後 ARM 202，助理讀回狀態；allowed 有紀錄（第 7 節）。**缺**：寫入入口取秘密在出卡前被拒，真環境沒驗到，只有離線測試（第 8 節）；`_meta` 原文沒直接讀到，只有間接佐證（第 4 節）；卡片有完整內容，但資源名稱不在第一眼（第 4 節） |
| V4 | 範圍外被擋；`MC_` 不用權限也能擴縮 | 對 demo RG 以外的資源做寫入並刻意允許，應回 AuthorizationFailed；POST 動作（重啟）也要試。再用 ARM MCP 擴縮 demo 叢集的 node pool，應成功。另建 VM，讓網卡的子網路、公用 IP、磁碟各引用別的 RG 的資源，分別看會不會失敗 | **部分通過**（12-03）。過了：範圍外 POST restart 回 `AuthorizationFailed`；`MC_` 沒權限也能擴縮（第 3 節）；子網路引用被 `LinkedAuthorizationFailed` 擋下。**缺／例外**：**磁碟掛載沒被擋**，Neal 12-04 接受這個風險（第 3 節「已知風險」）；公用 IP 沒單獨驗到；範圍外的 PUT（`pip-fa-ext` 加 tag）沒送出 |
| V5 | AKS：叢集內照小 MCP 的角色執行；參數過濾有效；冷啟動延遲 | 叢集開 managed Entra＋Azure RBAC＋停用 local accounts。`kubectl auth whoami` 顯示小 MCP 的 UAMI；`rollout restart` 成功；`--file` 等參數被拒；寫入與唯讀入口都讀不到 Secrets。另用 ARM MCP 的 `execute_resource_action` 對叢集下 `runCommand`，記錄叢集內的身分與結果 | **部分通過**。小 MCP 全部通過：`whoami` 是各自的 UAMI、Secrets 兩邊都 Forbidden、參數過濾有效（12-02），冷啟動多約 25～35 秒（12-03，第 5 節）。**缺**：ARM MCP 的 `runCommand` 對 AKS 失敗（`MissingAADClusterToken`），命令沒執行，沒有叢集內身分可記；VM 的 `runCommand` 沒測（第 5 節） |
| V6 | 排程回合在預設下不會自動寫入，而且會讀回 | 排程回合裡要求重啟：出卡，600 秒後過期，VM 沒被重啟。另一回合批准後，回覆裡有讀回的狀態 | **通過**（12-03，改在 `fa-context-b` 跑，原因見下）。10:01:12Z 排程回合出 restart 卡，600 秒後過期，沒人按。助理收尾回 `NATIVE_HITL_EXPIRED`、`dispatch_started: false`，沒重試，也沒宣稱完成（`shots/v6-routine-expired.jpg`）。allowed 沒有這張卡，這回合只有兩筆讀取（`toolbox_never`）；Activity Log 沒有 restart。排程回合裡批准後讀回沒驗到；互動回合批准後讀回見 V3（09:26） |

**V6 為什麼在 B 跑**：當時 `deploy/dev/dev.json` 裡 `fa-context-a` 的 hosted_environment 是 `FA_NATIVE_ROUTINES_ENABLED=0`、`FA_NATIVE_ROUTINE_PROPOSALS=0`，A 回「目前沒有可建立排程的工具」。`FA_NATIVE_HITL_TTL_SECONDS=600` 也只設在 B。總協調 12-03 決定改用 B：B 的 arm 12-03 09:47Z 打開，Neal 再同意一次，測完 10:14Z 關回去；測試排程 10:14:30Z 停用，B 另外 10 筆排程沒動。Neal 12-04 決定之後所有助理預設都能建立排程，見「[Neal 要決定的事](#neal-decisions-1203)」第 2 項。

### 待驗時發現的注意事項

- **demo 資源會被關掉**：組織的治理自動化會一再把 demo VM deallocate、AKS stop。12-02 的 caller 是 `00000000…`；12-03 是 `00000000…`，08:08Z stop AKS、08:47Z deallocate VM（是哪個 app 待查）。每次跑之前先讀電源狀態。
- **team-one 另有唯讀 azmcp**：這輪助理呼叫過 `team_azmcp_subscription_list`（Team MCP「azmcp」，不是 ARM connector）。它用什麼身分、讀得到多大範圍，沒查。若範圍比 demo RG 大，第 3 節 (a)「讀取也限在 demo RG」就要把它算進去。
- **按過「先不用」的對話不再出連線卡**：同一對話重試時工具回 `NATIVE_CONNECTOR_NOT_CONNECTED`。要拿新的同意連結，得開新對話。
- **第二位助理的同意比較短**：B 同意時沒有 Entra 權限畫面，只有 API Hub 的「Confirmation required」頁，因為 `fa-arm-demo` 已經同意過 `MCP.Access`。

### 收尾（12-03）

- `vm-fa-demo2` deallocate、`aks-fa-demo2` stop，讀回確認。B 的 arm 關回去（agent-connectors revision 4）。私有 bridge 8768 已關，8765 沒動。
- 依 Neal 12-03「都刪」：`rg-fa-demo-ext-dev` 刪除（刪前匯出範本）；app `00000000` 刪掉沒用到的舊 credential `00000000`，只剩 arm connection 用的 `00000000`。刪 credential 之後沒有再跑 arm 回合驗證。
- 真模型回合：A 15、B 3，合計 18。

<a id="neal-decisions-1203"></a>
## Neal 要決定的事

三項都已在 2026-12-04 +08 決定。

1. **跨 RG 磁碟掛載之後怎麼處理**（細節見第 3 節「已知風險」）。
   - 事實：只有 demo RG `Contributor` 的帳號，能經 `attachDetachDataDisks` 掛別 RG 的磁碟；網卡引用別 RG 的子網路會被 `LinkedAuthorizationFailed` 擋下。
   - 範圍限制：只驗了 `attachDetachDataDisks`；VM PUT 帶 dataDisks 沒測；公用 IP 沒單獨驗到；官方文件沒找到規則。
   - 選項：(a) Azure Policy deny demo RG 的 VM 引用 RG 外的 `managedDisk.id`；(b) demo 改用獨立訂用帳戶；(c) 接受並寫明風險。
   - **決定（Neal 2026-12-04）**：接受這個風險（選項 c）。12-03 暫時接受，12-04 確認為正式決定。
2. **之後的排程待驗用哪個助理**。
   - 事實：V6 當時 dev 的 `fa-context-a` 排程關著（`FA_NATIVE_ROUTINES_ENABLED=0`、`FA_NATIVE_ROUTINE_PROPOSALS=0`），TTL 600 也只設在 B，所以 V6 在 B 跑。
   - **決定（Neal 2026-12-04）**：每個 FA 助理預設都能建立排程。`FA_NATIVE_ROUTINES_ENABLED` 與 `FA_NATIVE_ROUTINE_PROPOSALS` 在程式裡改為預設開啟；`deploy/dev/dev.json` 的 `fa-context-a` 一併打開。`FA_NATIVE_HITL_TTL_SECONDS` 本來就預設 600 秒（ADR-0020 維持 600），A 也改為明確寫上 600，與 B 一致。排程回合的寫入仍然每次出卡，沒有批准不能寫。stage 設定不在這次改，等之後的 release PR。API 時鐘（`FA_NATIVE_ROUTINE_CLOCK`）仍是預設關閉，要開還是得顯式設成 `api`。
3. **卡片摘要列要不要顯示 ARM 資源 ID**。
   - 事實：卡片 JSON 有完整內容，但預設高度下截在 `"resourceSegments": [`，VM 名稱與 RG 要捲動才看得到。先前摘要那一行只認 `parentUrl`、`entityUrl`、`actionUrl`、`functionUrl`（第 4 節）。
   - **決定（Neal 2026-12-04）**：要。把 `request.scope` 與 `request.resourceSegments` 拉到摘要列，讓 VM 名稱與資源群組第一眼就看得到。

## 要修改的既有界線（另開文件 PR 提出，Neal 看過才改）

本 PR 不改 AGENTS.md。下面是建議，另開文件 PR，Neal 看過才改。

- **AGENTS.md 界線 4 與 ADR-0006**：補一句「ARM MCP connector 用 OAuth 同意者的委派權限」。這和 Teams connector 是同一種模式 [推論]。V2 實測後，建議寫得更明確：
  - 「ARM MCP connector 用 OAuth 同意者的委派權限。同意者可以和登入 FA 的帳號不同；Azure Activity Log 記同意者，appid 是 ARM MCP Server。」
  - 「連線綁在同意者身上，別的帳號呼叫同一個 toolbox 得到 `CONSENT_REQUIRED`。」
  - 「同意者只有 demo RG 權限，不代表碰不到 RG 外的資源：跨 RG 磁碟掛載沒被擋，見 ADR-0019 第 3 節『已知風險』。」
- **界線 1**：小 MCP 與第 8 節的參數檢查都是 FA 自建層，缺口寫在第 5、8 節。
- 界線 6、9 不改。界線 7 不改：V6 確認過期卡不執行、不重試，記為 `NATIVE_HITL_EXPIRED`。程式 PR 要同步 `web_test_console/README.md` 的 connector 段落。

## Neal 的決定（2026-12-02）

前兩項（批准、範圍）見文首。下面 7 項是 Neal 在本工作階段直接作答：

| # | 問題 | Neal 的決定 | 影響 |
|---|---|---|---|
| 1 | 主路徑用 ARM MCP | 可以 | 第 1、2 節 |
| 2 | ARM MCP 怎麼限在 demo RG | (a) 專用帳號 | 第 3 節；V2 已成立（12-03） |
| 3 | AKS 小 MCP | 整個叢集；另開不出卡的唯讀入口；保留 ARM MCP 的 `execute_resource_action` | 第 5 節；與第 4 項合起來，叢集內改用排除 Secrets 的自訂角色 |
| 4 | 秘密要不要擋 | 要 | 第 8 節；間接管道擋不住，靠卡片 |
| 5 | 接不上 ARM MCP 時的備案 | 遇到時再開始做 | 第 6 節 |
| 6 | dev 雲端與 Entra 寫入、計費執行 | 批准 | 「待驗」V1～V6 |
| 7 | 小 MCP 只在單一 Team 使用 | 批准 | ADR-0017 待驗 1～3 通過以前，小 MCP 只用於單一 Team 環境。理由：小 MCP 用一個共用的 UAMI，而 toolbox 沒有逐 agent 的存取控制，別的 Team 可能選到它的 connection [文件紀錄，ADR-0017]。ARM MCP 用每個 Team 自己的同意，沒有這個問題 [推論] |

## 依據

| # | 內容 | 標示（讀取日 2026-12-02） | URL |
|---|---|---|---|
| 1 | ARM MCP 是遠端 server；用登入使用者的身分；ARM 仍做驗證與授權 | 文件 | https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-overview |
| 2 | 端點、delegated `MCP.Access`、service principal、redirect URI | 文件（2026-11-07 更新） | https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-other-clients |
| 3 | 工具清單、預覽說明 | 文件（2026-11-07 更新） | https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-tools |
| 4 | on behalf of user；client 批准與 Azure 授權分開；Policy 範例與限制 | 文件（2026-11-07 更新） | https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-governance |
| 5 | 原操作未結束時不要再開寫入 | 文件（2026-11-07 更新） | https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-troubleshoot |
| 6 | Ignite 新增的寫入工具、`execute_resource_action` 的例子、Skills header | 官方部落格（2026-11-12） | https://techcommunity.microsoft.com/blog/azuregovernanceandmanagementblog/what%E2%80%99s-new-in-the-azure-resource-manager-mcp-server-at-ignite-2026/4571824 |
| 7 | 預覽期間支援的 client；ARM MCP app ID | 外部原始碼（README） | https://github.com/Azure/Azure-Resource-Manager-MCP |
| 8 | Azure MCP 0.7.0 移除 az、azd 工具 | 外部原始碼（CHANGELOG） | https://raw.githubusercontent.com/microsoft/mcp/main/servers/Azure.Mcp.Server/CHANGELOG.md |
| 9 | Azure MCP 的 `aks` 只有兩個 get | 文件 | https://learn.microsoft.com/en-us/azure/developer/azure-mcp-server/tools/azure-kubernetes |
| 10 | toolbox 的 `always` 不擋 `tools/call` | 文件（2026-11-24 更新） | https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/use-toolbox-hosted-agent |
| 11 | `az aks command invoke` 的權限與限制 | 文件（2025-12-18 更新） | https://learn.microsoft.com/en-us/azure/aks/access-private-cluster |
| 12 | command invoke 帶呼叫者的 `cluster_token` | 外部原始碼（`aks_runcommand`） | https://raw.githubusercontent.com/Azure/azure-cli/dev/src/azure-cli/azure/cli/command_modules/acs/custom.py |
| 13 | AKS 動作名稱 `runCommand/action`、`commandResults/read` | 文件 | https://learn.microsoft.com/en-us/azure/role-based-access-control/permissions/containers |
| 13b | AKS 動作名稱 `listClusterUserCredential/action`、`listClusterAdminCredential/action`、`agentPools/write` | 子任務轉述（2026-11-26 更新） | 同上 |
| 14 | 不要直接改 node resource group；擴縮用 `az aks scale` | 子任務轉述（2026-09-16 更新） | https://learn.microsoft.com/en-us/azure/aks/faq |
| 15 | node resource group lockdown | 子任務轉述（2026-10-20 更新） | https://learn.microsoft.com/en-us/azure/aks/node-resource-group-lockdown |
| 16 | AKS RBAC 可指派到 namespace | 子任務轉述 | https://learn.microsoft.com/en-us/azure/aks/manage-azure-rbac |
| 17 | RBAC Writer 能讀 Secrets | 子任務轉述 | https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles/containers |
| 18 | Foundry 依 connection 名稱分開保存 OAuth 同意 | 文件（FA 程式註解引用） | https://learn.microsoft.com/azure/foundry/agents/how-to/mcp-authentication |

## 參考

- [ADR-0017](0017-team-azure-mcp-per-team.md)：唯讀 Azure MCP 與多 Team 前提。
- [ADR-0018](0018-alert-ingress-push.md)：告警入口；告警內容是不可信的資料。
- [ADR-0006](0006-team-trust-boundary-grokbot-mode.md)：Team 信任邊界。

## 核對基準

- 本文依 `origin/main` `ad174152`（#1391）核對，第 3 版已把位移的程式行號改到這個 commit。程式路徑都相對於 `src/fa-shared-context-poc/`，測試路徑相對於 repo 根目錄。
- 標成 [dev 實測，12-02]／[dev 實測，12-03] 的內容來自工作階段的 evidence（Neal 12-03 20:04 貼的 17 點與它引用的原件），本 PR 沒有把原件放進 repo。文中點名的原件有 `v1/arm-tools-list.json`、`v1/arm-toolbox-tools-list.json`、`arm-toolbox-v1.json`、`v5-coldstart-2.log`、`shots/v1-read-turn.jpg`、`shots/v3-secret-refused.jpg`、`shots/v6-routine-expired.jpg`。
- 標成 [工作階段筆記] 的內容來自沒有進 repo 的筆記：
  - `aks-approach1-results.md`：12-01 AKS 回合；
  - `demo-1203-prep.md`：demo 資源所在的 RG；
  - `kubectl-aks-proposal.md`：官方 AKS MCP server 只支援 stdio。
- 本機沒有 `microsoft-foundry` skill，這次沒有讀。
