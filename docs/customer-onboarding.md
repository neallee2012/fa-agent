# 客戶上線手冊：到 Teams 收到第一則 SRE 告警回覆

照這份手冊做完，你的訂閱裡會有一套 FA（Foundry Agents，代管 AI 助理平台）。Azure Monitor 告警觸發時，助理會自己查原因，把結果送到你的 Teams。需要改 Azure 資源時，助理會先送一張批准卡等你按。

> **先看這三點（2026-12-25）**
>
> - 這條流程從安裝到告警結案，在全新環境跑完兩次：`public`（2026-12-23～24）和 `private`（2026-12-25）。`private` 那次，主人、Entra 管理員和同意帳號是三個不同的帳號。各段驗過的範圍見[還沒有驗過的事](#never-run)。
> - `azd` 會建好 Teams 和告警需要的 FA 設定。人要做的是 ARM 的 Entra app、Teams 的第一則訊息、連線同意、skill、告警綁定和 Azure 的告警規則。
> - 環境建好後，不跑告警也會計費，估算見 [README](../README.md) 的「費用」。每個開始處理的告警會跑助理回合，另有模型費用。先只接一條測試用的告警規則。

<a id="who"></a>
## 誰要參與

| 角色 | 做什麼 | 需要的權限 |
|---|---|---|
| Team 主人，也是部署的人 | 跑 `azd`、用工作台、在 Teams 收通知、按批准卡 | 見 [azd 說明的事前準備](../deploy/azd/README.md#prerequisites) |
| 訂閱 Owner | 給主人部署權限、註冊 provider、給同意帳號角色、建告警規則 | 訂閱 Owner |
| Entra 管理員 | 建 ARM 的 Entra app 與同意帳號，執行 `azd` 交出來的檔案 | Application Administrator 以上；建帳號另需 User Administrator |
| 網路團隊 | 只有 `private` 需要。準備 VNet、DNS 與出站放行 | 你們的 VNet 與防火牆 |

本手冊假設：

1. 每個 Team 只有一位主人，由主人自己部署。Teams 的發布範圍是「Just you」，只有執行發布的帳號看得到 app，所以 `azd` 第一次接上 Teams 時只接受主人的帳號。它不需要 Microsoft 365 管理員核准。
2. 主人要和 Foundry project 在同一個租用戶，不能是來賓帳號。
3. 另外準備一個專用的**同意帳號**，只給它要管理的那幾個資源群組的權限。

<a id="conventions"></a>
## 指令怎麼跑

本頁指令用 PowerShell 7，在 repo 根目錄執行。每次開新的終端機，先跑這一段：

```powershell
$env:AZURE_CONFIG_DIR = "$HOME\.azure-fa"   # 和部署時用同一個目錄
$env:PYTHONUTF8 = "1"
az login --tenant "<租用戶 ID>"   # 登入過就跳過
$sub = "<訂閱 ID>"
```

<a id="steps"></a>
## 步驟總覽

| 步驟 | 誰 | 結果 |
|---|---|---|
| [1. 選網路模式](#step-1) | 主人、網路團隊 | 決定 `public` 或 `private` |
| [2. 準備 ARM 的 Entra app 與同意帳號](#step-2) | Entra 管理員、訂閱 Owner | client ID、secret、同意帳號 |
| [3. 打開開關並部署](#step-3) | 主人、Entra 管理員 | 工作台能聊天，Teams 與告警已設定 |
| [4. 在 Teams 傳第一則訊息](#step-4) | 主人 | 助理在 Teams 回覆 |
| [5. 加入 ARM connector 並同意](#step-5) | 主人、Entra 管理員 | 助理讀得到 Azure 資源 |
| [6. 加入 SRE skill](#step-6) | 主人 | 新對話帶著查因方法 |
| [7. 建立告警綁定](#step-7) | 主人 | 綁定顯示「啟用中」 |
| [8. 建 action group 與告警規則](#step-8) | 主人；告警規則由該資源群組的 Contributor 建 | 告警會送到 FA |
| [9. 跑安裝檢查](#step-9) | 主人 | 每一項都有答案 |
| [10. 觸發第一則告警](#step-10) | 訂閱 Owner、主人 | Teams 收到回覆 |

<a id="step-1"></a>
## 1. 選網路模式

**誰**：主人和網路團隊。

- 一般試用選 `public`，這是預設值。直接到步驟 2。
- 規定模型與 agent 端點不能走公網時，選 `private`。先讀[網路模式](../deploy/azd/README.md#network-mode)與[使用既有 VNet](../deploy/azd/README.md#byo-vnet)。

選 `private` 時，在步驟 3 的 `azd up` 之前做完兩件事：

1. 訂閱 Owner 另外註冊 `Microsoft.ContainerService` 與 `Microsoft.DocumentDB`。
2. 出站經過防火牆時，網路團隊先放行[出站放行清單](#private-egress)。

**讀回**：`az provider show --namespace Microsoft.DocumentDB --subscription $sub --query registrationState -o tsv` 印出 `Registered`。另一個 provider 也一樣。

**跳過會怎樣**：部署後不能在 `public` 和 `private` 之間切換，選錯要重建整個環境。防火牆沒先放行時，助理版本會停在 `failed`，見[常見問題](#troubleshooting)。

<a id="step-2"></a>
## 2. 準備 ARM 的 Entra app 與同意帳號

**誰**：Entra 管理員做第 1 到 5 項，其中第 5 項的角色由訂閱 Owner 給。

助理經微軟的 ARM MCP server 讀寫 Azure 資源。它用的是同意帳號的權限，不是 FA 自己的權限。

1. 照[官方說明](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-other-clients)第 1、2 節，建一個新的 app，加上 ARM MCP 的委派權限 `MCP.Access`。app ID 與權限 ID 以官方頁面連到的 GitHub repo 為準。
2. 照同一頁第 4 節，在租用戶建立 ARM MCP 的 service principal。
3. 建一把 client secret，用安全的方式交給主人。不要放進 azd 環境或 repo。
4. 對這個 app 的 `MCP.Access` 按「Grant admin consent」。你們允許使用者自己同意時，可以略過。
5. 建一個專用的使用者帳號當同意帳號。訂閱 Owner 只在要讓助理管理的資源群組上給它 **Contributor**。只要助理查原因、不要它動手時，給 **Reader**。不用給整個訂閱的角色：FA 靠 Azure 送來的通知知道告警解除，不靠助理去查。

redirect URI 到步驟 5 才會知道，現在先不填。

**讀回**：app 的「API permissions」頁有 `MCP.Access`。下面的指令只列出你選的資源群組：

```powershell
az role assignment list --assignee "<同意帳號的 UPN>" --all --include-groups --subscription $sub --query "[].{role:roleDefinitionName, scope:scope}" -o table
```

**跳過會怎樣**：沒有 client ID，步驟 3 會在建立任何資源之前停下。同意帳號的權限給太大時，助理能要求的變更也跟著變大。

> 已知風險：權限只限一個資源群組，也擋不住「把別的資源群組的磁碟掛到 VM」這一種寫入，見 [ADR-0019](adr/0019-owner-approved-remediation.md#known-risk-cross-rg-disk)。每次寫入都要主人批准，按之前先看清楚資源。

<a id="step-3"></a>
## 3. 打開開關並部署

**誰**：主人。Entra 管理員依畫面提示協助。

1. 照[部署到你的 Azure](../README.md#deploy-to-your-azure) 的 PowerShell 指令做到 `prereq`，把 `blocked` 的項目處理完。先不要跑 `azd up`。
2. 設定三個值。這裡只放 client ID，不放 secret。

   ```powershell
   azd env set FA_CONNECTOR_ARM_CLIENT_ID "<步驟 2 的 client ID>"
   azd env set FA_ENABLE_TEAMS 1
   azd env set FA_ENABLE_SRE 1
   ```

3. 選 `private` 時，再執行 `azd env set FA_NETWORK_MODE private`。用你們自己的 VNet 時，也照[使用既有 VNet](../deploy/azd/README.md#byo-vnet)設好它的值。
4. 執行 `azd up`。過程中會問你網路模式和模型，照步驟 1 的決定選。還會請你輸入 `y` 批准首次安裝。`private` 還會請你輸入這台電腦的 IP，用來開[暫時窗口](../deploy/azd/README.md#private-deploy-window)。
5. 部署停下並寫出 `.azure/<環境名稱>/fa/alert-app-admin.ps1` 時，把這個檔案交給 Entra 管理員執行。旁邊有 `admin-consent` 資料夾時，一起交給他。
6. 管理員做完後，執行 `azd hooks run postdeploy` 接續。

這一次部署會建好 Teams relay 並發布給主人，也會建好告警專用的 Entra app。細節見[接上 Teams](../deploy/azd/README.md#teams)與[告警與 SRE](../deploy/azd/README.md#enable-sre)。

**環境已經裝好時**：設同樣三個值，改跑 `azd deploy`。完成後在工作台傳一則訊息，等助理回覆完，再等幾分鐘。`azd deploy` 不會替助理換版，助理在一個回合結束後才在背景換到新版。不做這件事，第一則告警可能還跑在舊設定上，不會出現批准卡。

**讀回**：最後的輸出列出 Teams 和告警還要人做的事。主人登入 `azd env get-value FA_CONSOLE_URL` 印出的工作台，開新對話，請助理執行 `date`。助理回覆日期，就是通過。

**跳過會怎樣**：後面每一步都要用到這一步建立的資源。部署中斷時不要刪掉重來，見[中斷後接續](../deploy/azd/README.md#resume)。

> 部署過之後，不要清空 `FA_CONNECTOR_ARM_CLIENT_ID`，也不要把 `FA_ENABLE_SRE` 改回 `0`。之後的 `azd deploy` 會停下。要停收告警時，停用步驟 7 的綁定。

<a id="step-4"></a>
## 4. 在 Teams 傳第一則訊息

**誰**：Team 主人，用部署時的同一個帳號。

1. 在 Teams 左側按「…」（檢視更多應用程式），從清單打開 `FA <環境名稱> A`。清單裡沒有時，到「Apps」的「Your agents」加入。
2. 在**個人聊天**傳一句「你好」。
3. 出現登入卡時，完成登入，再傳一次。

**讀回**：助理在 Teams 回覆。冷啟動時第一則可能要一分鐘左右。

**跳過會怎樣**：**主人沒先在個人聊天傳過訊息，FA 就不知道要把通知送到哪裡。** 告警回合照樣會跑、會花錢，但 Teams 什麼都收不到。畫面上也不會有錯誤，只有 API log 會記 `no_reference`。

登入卡打得開但登入完成不了時，請網路團隊從使用者的電腦放行 `*.azureml.ms` 的 443（[官方排錯頁](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/troubleshoot-publish-copilot)）。

<a id="step-5"></a>
## 5. 加入 ARM connector 並同意

**誰**：Team 主人。第 2 項的後兩行由 Entra 管理員執行。

1. 工作台左下 ⚙ →「Agent Team 設定」→「Connectors」，貼上步驟 2 的 secret，按「加入 Azure Resource Manager」。寫入保持「每次寫入都要我批准」。
2. 讀出這條連線的 redirect URI，加進 ARM 的 Entra app。格式是 `https://global.consent.azure-apim.net/redirect/<id>`。`--web-redirect-uris` 會整份取代，app 已有其他網址時要一起寫。

   ```powershell
   # 主人執行這兩行，把印出的網址交給 Entra 管理員
   $list = az rest --url "https://management.azure.com$(azd env get-value FA_PROJECT_RESOURCE_ID)/connections?api-version=2025-04-01-preview" | ConvertFrom-Json
   ($list.value | Where-Object name -like "*-arm").properties.redirectUrl
   # Entra 管理員執行
   az ad app update --id "<ARM app 的 client ID>" --web-redirect-uris "<redirect URI>"
   az ad app show --id "<ARM app 的 client ID>" --query web.redirectUris
   ```

3. 主人在**工作台**和助理 A 開新對話，傳「列出 `<資源群組>` 裡的資源」。對話會出現「需要連線」卡。
4. 卡上可能有兩個按鈕（1/2、2/2）。在按鈕上按右鍵，選**在無痕視窗開啟**，每一個都用步驟 2 的**同意帳號**登入，勾選「I have verified this request and trust the source」，再按「Allow access」。用平常的視窗開，瀏覽器可能直接沿用主人帳號，助理就會拿到主人的全部權限，畫面也不會提醒。卡片 9 分鐘內有效，過期就再傳一次訊息拿新的卡。
5. 回到對話，按「我連好了，繼續」。

**讀回**：兩件事都要對。

- 助理列出的資源和 `az resource list -g <資源群組> --subscription $sub -o table` 一致。
- 確認連到的是同意帳號。請 Entra 管理員到 Entra 的「登入記錄」，用 ARM app 的 client ID 篩選，使用者要是同意帳號。記錄會晚幾分鐘才出現。工作台不會顯示連到哪個帳號。不是同意帳號時，先不要往下做：助理會一直有那個帳號的權限。先在「Connectors」停用 Azure，再請 Entra 管理員撤銷 ARM app 的權限，因為停用不會撤銷授權。撤銷後換帳號重連的步驟還沒有驗過。

**跳過會怎樣**：告警回合和 Teams 回合**都不會出「需要連線」卡**。沒有先在工作台同意，告警來的時候助理就沒有 ARM 工具，只能根據告警內容回覆。同意是每位助理各自的。Teams 只接助理 A，所以要在助理 A 上做。

讀取不出批准卡，寫入一定要主人批准。Azure 的 Activity Log 會把這些寫入記在同意帳號名下。更多說明見[擴充 FA](extending.md)。

<a id="step-6"></a>
## 6. 加入 SRE skill

**誰**：Team 主人。

1. 開 [`docs/skill-drafts/sre-diagnosis/SKILL.md`](skill-drafts/sre-diagnosis/SKILL.md)。
2. 工作台「Agent Team 設定」→「Team Skills」→「新增 skill」，名稱填 `sre-diagnosis`。用途貼檔案開頭的 `description`，本文貼第二個 `---` 之後的全部文字。按「建立草稿」。
3. 在下方清單核對內容，按「批准」。
4. 到助理 A 右側的 ⚙ →「Skills」勾選它，按「套用到新對話」。
5. 和助理 A 開一段**新對話**，傳「你有哪些 skill？」。留著這段對話，下一步要用。

**讀回**：助理的回答裡有 `sre-diagnosis`。

**跳過會怎樣**：助理仍會處理告警，但沒有固定的查因方法。舊對話不會套用新選的 skill，所以要開新對話。

<a id="step-7"></a>
## 7. 建立告警綁定

**誰**：Team 主人。

1. 在工作台打開步驟 6 的那段對話。告警會沿用它的模型和 skill。
2. 按助理 A 右側的 ⚙ →「告警」→「建立告警綁定」。
3. 「資源範圍」填 `/subscriptions/<訂閱 ID>/resourceGroups/<資源群組>`。只有這個範圍的告警會被接受。
4. 「給助理的指示」寫助理的任務。範例：

   ```text
   這個綁定處理 <資源群組> 的告警。
   我要的結果：
   - 查出原因並附上證據。查不出就說查不出、還缺什麼。
   - 原因查清楚後，能用下面允許的變更恢復，就提出批准卡。
   - 用繁體中文回覆，時間用台北時間。
   允許的變更：
   - 只限 <資源群組>：啟動被停止的 VM。
   - 其他變更都不要做，寫清楚讓我處理。
   環境背景：
   - <測試 VM> 是要一直開著的測試 VM。它被停止時，查完原因就開回來。
   - <例如：其他 VM 每天 22:00 會自動關機，這是刻意的，不要啟動。>
   ```

5. 表單下方會寫出沿用哪一段對話。確認是步驟 6 那一段，再按「保存」和「確定」。

**讀回**：那一列顯示「啟用中」。按「複製」貼出來看，webhook 網址的開頭和 `azd env get-value FA_API_URL` 印出的一樣。

**跳過會怎樣**：步驟 8 沒有綁定可接，告警進不來。沒寫測試 VM 要一直開著時，助理可能把你在步驟 10 的停機當成刻意的，只回報、不出批准卡。

要改內容或停收告警時，在同一列按「修改」或「停用」。綁定不能刪除。畫面說還不確定有沒有存到時，按「用原編號重送」，不要另外新增。

<a id="step-8"></a>
## 8. 建 action group 與告警規則

**誰**：Team 主人，用部署時的同一個帳號，在 repo 根目錄執行。不用打開 Azure 入口網站。

1. 執行：

   ```powershell
   python deploy/azd/connect_alerts.py
   ```

   它讀出你在步驟 7 建好的綁定，替每個還沒接上的綁定建一個 action group，放在 FA 自己的資源群組，並印出 action group 的 ID。已經有的不會動。它用你自己的帳號執行，不會給 FA 新的權限。之後多建一個綁定，就再跑一次。

2. 沒做完時，畫面會寫原因：
   - **你還不是告警 app 的 owner**：裝的是 `v2026.12.22-75` 時會遇到，之後的版本會自動加入主人。請照下面的指令請 Entra 管理員加入你，再重跑第 1 項。

     ```powershell
     # 主人執行，把印出的兩個值交給管理員
     azd env get-value FA_ALERT_APP_OBJECT_ID
     az ad signed-in-user show --query id -o tsv
     # Entra 管理員執行
     az ad app owner add --id "<第一個值>" --owner-object-id "<第二個值>"
     ```

   - **帳號沒有權限**：你在 FA 的資源群組要有 Contributor 或 [Monitoring Contributor](https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles/monitor#monitoring-contributor)。照步驟 3 自己部署的人已經有。

3. 建一條測試用的 metric 規則，指到一台可以停機的測試 VM。執行的人在該資源群組要有 Contributor，也要[讀得到 action group](https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/alerts-overview)。主人的帳號通常兩樣都有；換別人執行時，請在 FA 的資源群組給他 Reader。規則和 VM 都要在步驟 7 填的資源群組裡。要新建 VM 時，先用 `az vm list-skus -l <區域> --size Standard_D2 -o table` 看你的訂閱能用哪些大小。VM 開機至少 5 分鐘後再建規則：剛開機的第一分鐘，實測這個指標是 0.5，規則可能誤觸發，並開一個付費回合。

   ```powershell
   az monitor metrics alert create --subscription $sub -g "<資源群組>" -n fa-first-alert `
     --scopes "<測試 VM 的完整 resource ID>" --condition "avg VmAvailabilityMetric < 1" `
     --window-size 5m --evaluation-frequency 1m --auto-mitigate true `
     --action "<第 1 項印出的 action group ID>"
   ```

**讀回**：做步驟 9。

**跳過會怎樣**：告警送不到 FA。規則不要選 Activity Log 類型，[它不會送出「已解除」](https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/alerts-overview#stateless-alerts)，事件會停在「需要你處理」。

想自己在入口網站建也可以：動作類型選「Secure Webhook」，Object ID 填 `azd env get-value FA_ALERT_APP_OBJECT_ID` 的值，URI 填工作台綁定那一列「複製」的 webhook 網址，common alert schema 選 **Yes**（沒開的話 FA 讀不懂通知，會拒絕）。建的人要是告警 app 的 owner。

入口網站上 action group 的「Test」按鈕送的是假的資源，預期 FA 回 403（程式上是 `ALERT_SCOPE_DENIED`）。這只證明 Azure 連得到 FA 而且身分通過，不代表整條流程正常。

<a id="step-9"></a>
## 9. 跑安裝檢查

**誰**：Team 主人，用自己的帳號 `az login`。

```powershell
python deploy/azd/onboarding_check.py
```

它只讀取，不改任何東西。每一項印一行，後面附下一步。說明見[檢查 Teams 與告警有沒有接好](../deploy/azd/README.md#onboarding-check)。

**讀回**：沒有任何一行是 `沒過`。`讀不到` 表示這個帳號或這台電腦看不到，不代表做對了。下面這些 `讀不到` 是預期的：

- 「主人在 Teams 說過話」：`azd` 建的資料表不開公網，從你的電腦讀不到。步驟 4 收到回覆就先往下走，步驟 10 會證明通知送得到。
- `private`：relay、Hosted 版本和告警綁定那幾項要連到 Foundry。改在連得到 VNet 的電腦上跑，例如接了 VPN 的電腦。

**跳過會怎樣**：接錯的地方要等告警沒有回應時才會發現。

它查不到這些事，要靠步驟 10 確認：

- 同意帳號有沒有同意、權限對不對，以及 skill 有沒有套用。
- Azure 的告警實際上能不能送到 FA。它不送測試告警，也不送 Teams 訊息。
- 別的訂閱裡的 action group，metric、log、Activity Log 以外的告警規則，以及會壓掉通知的 alert processing rule。

<a id="step-10"></a>
## 10. 觸發第一則告警

**誰**：訂閱 Owner 停機，Team 主人在 Teams 等。

1. 停掉測試 VM：`az vm stop --ids "<測試 VM 的完整 resource ID>"`。
2. 等規則觸發。`az vm stop` 的 VM 仍會計費，做完要啟動或解除配置。
3. 主人在 Teams 看診斷結果。出現批准卡時，先看助理寫的目的和原因，再核對資源名稱和參數，然後按「允許」。卡片可以等一天，上面寫著有效到幾點。

**讀回**：三件事都看到，才算完成。

- Teams 收到以「告警「fa-first-alert」」開頭的結果，內容有證據。
- 按「允許」後，等一兩分鐘，`az vm get-instance-view --ids "<VM resource ID>" --query "instanceView.statuses[1].displayStatus" -o tsv` 印出 `VM running`。以這個結果為準。助理送出啟動後不一定等得到結果，可能回報「還沒確認恢復」。
- 規則解除後，Teams 收到結案通知。

**跳過會怎樣**：正式告警第一次來時，你才會發現哪一步沒做對。

一個綁定一次只處理一則告警。前一則還沒結束時，新的告警會記下來，但不會另開一個回合。

**測完以後**：不再測時，停用 `fa-first-alert` 規則和步驟 7 的綁定。整套不用時，先讀 [azd 說明的刪除段落](../deploy/azd/README.md#刪除)再刪環境。這些不在 `azd` 的環境裡，要另外刪：

- 告警規則和測試 VM。`connect_alerts.py` 建的 action group 在 FA 的資源群組，會跟著環境刪掉；自己手動建的要另外刪。
- 步驟 2 建的 ARM Entra app 和同意帳號，以及同意帳號的角色指派。
- Teams 裡的 `FA <環境名稱> A`，由主人解除安裝。
- Agent 的 Entra 身分：`public` 環境用 `v2026.12.22-75` 拆除會留下它們，照刪除段落的指令手動刪。之後的版本會自動刪。

<a id="teams-routines"></a>
## 之後：只用 Teams 管理排程

`FA_ENABLE_TEAMS` 開著時，主人不開工作台也能請助理定期做事。`v2026.12.22-75` 可以在 Teams 建立和批准；每一輪都送結果，以及在 Teams 停用，要之後的版本才有。只有助理 A 接了 Teams，其他助理的排程請在工作台管理。

| 要做什麼 | 在個人聊天怎麼做 |
|---|---|
| 建立 | 用一句話請助理排程，寫明時間和時區，例如「每天 09:00（台北時間）檢查 `<資源群組>` 的 VM 狀態」 |
| 批准 | 核對批准卡上的時間、時區和內容，再按「允許」。沒按就不會建立 |
| 看結果 | 每一輪結束後，結果會送到這個聊天。之後的版本裡，助理回報沒有新消息的那一輪不送，結果留在工作台。沒收到時，到工作台的對話選單看「排程」；送不出去的通知只重試幾次 |
| 停用 | 傳「停用排程」，在卡片上勾選後按「停用勾選的排程」，結果會寫在同一張卡上；要全部停用就傳「停用所有排程」，卡片會先全部勾選。停用後不能直接恢復，之後要用就請助理重新建立 |

每一輪都是一個付費回合。升級到會送結果的版本後，**既有的排程也會開始把結果送到主人的 Teams**，不需要的先停用。

<a id="private-egress"></a>
## `private` 的出站放行清單

**誰**：網路團隊，在第一次 `azd up` 之前做。全部是 TCP 443。不要對這些網域做 TLS 檢查，官方要求如此。

「實測」來自 2026-12-15 的測試環境：westus3、使用既有 VNet、助理 subnet 的出站經過預設拒絕的 Azure Firewall。「官方」附來源。「推論」沒有直接證據。

### 助理 subnet

| 網域 | 用途 | 依據 | 擋住會怎樣 |
|---|---|---|---|
| `control-<region>.identity.azure.net`、`<region>.login.microsoft.com`、`login.microsoftonline.com` | 助理取得身分權杖 | 官方 [1]。實測時已放行，沒有單獨測擋住的結果 | 助理建立與執行會失敗 |
| `*.identity.azure.net`、`*.login.microsoftonline.com`、`*.login.microsoft.com`，或服務標籤 `AzureActiveDirectory` | 同上 | 官方 [1][2] | 同上 |
| `<registry>.azurecr.io` | 拉助理映像 | 官方 [2]、實測 | 助理版本變成 `failed` |
| `<registry>.<region>.data.azurecr.io` | 拉助理映像的資料端點 | 實測。官方 [3] 說明這種端點 | 同上 |
| `mcr.microsoft.com`、`*.data.mcr.microsoft.com` | 平台映像 | 官方 [2]、實測 | 同上 |
| `<名稱>.blob.core.windows.net` | registry 的映像層 | 實測。官方 [2][4] 寫的是 `*.blob.core.windows.net` | 同上 |
| `<API 名稱>.<環境>.<region>.azurecontainerapps.io` | 助理呼叫 FA API | 實測時放行 `*.azurecontainerapps.io` | 助理讀不到自己的資料，無法完成回合（推論） |
| `smba.trafficmanager.net` | 把回覆送到 Teams | 實測 | Teams 完全沒有回覆，relay log 有 `FA_RELAY_SEND_FAILED` |
| `mcp.management.azure.com` | ARM connector | 推論。實測只用 NSG：放行服務標籤 `AzureFrontDoor.Frontend` 才會通（2026-12-16，[紀錄](progress.md#arm-private-1216)） | 讀取約 63 秒後失敗，log 有 `NATIVE_TOOLBOX_FAILED` |
| `*.in.applicationinsights.azure.com` | 執行紀錄 | 實測時放行，沒有測過擋住 | 可能看不到助理的 log（推論） |

**registry、blob 與 API 的名稱在部署前不知道。** 其中 blob 是微軟代管的儲存體，不在你的訂閱裡。做法有兩種：

- 先放行 `*.azurecr.io`、`*.data.azurecr.io`、`*.blob.core.windows.net`、`*.azurecontainerapps.io`，部署後從防火牆 log 找出實際名稱，再縮小規則。
- 你們不能接受萬用字元時，registry 的[專用資料端點](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-dedicated-data-endpoints)可以取代 blob 網域。這是官方選項，FA 沒有測過。

### 擋住也沒有影響功能

2026-12-15 的測試擋掉這些網域，聊天、批准卡和 Teams 通知都正常：

- `agent365.svc.cloud.microsoft`、`<region>.livediagnostics.monitor.azure.com`、`settings.sdk.monitor.azure.com`。用途是遙測（推論）。
- `accounts.google.com`、`update.googleapis.com`、`safebrowsing.googleapis.com`。來源是助理 VM 裡的瀏覽器（推論）。

助理要上網查資料時，你還要放行它要去的網站。

### API subnet

這個 subnet **沒有量過**。2026-12-15 的測試讓它經 NAT 直接出站。要把它也接上防火牆時，先照[官方的 Container Apps 清單](https://learn.microsoft.com/en-us/azure/container-apps/use-azure-firewall#application-rules)放行，再從防火牆 log 補：

- 官方列為所有情境都要的：`mcr.microsoft.com`、`*.data.mcr.microsoft.com`、`packages.aks.azure.com`、`acs-mirror.azureedge.net`。
- 官方列為使用 registry 與受控識別時要的：`<registry>.azurecr.io`、`*.blob.core.windows.net`、`login.microsoft.com`、`*.identity.azure.net`、`login.microsoftonline.com`、`*.login.microsoftonline.com`、`*.login.microsoft.com`。

### 入站

FA API 和工作台在 `private` 仍有公開網址，所以 Azure Monitor 送得到告警（2026-12-25 [實測](progress.md#onboarding-private-1225)）。Teams 的訊息只經過 `enable_m365_public_endpoint` 打開的那一條路徑進來。

`private` 不支援 Teams（Work IQ）與 GitHub 這兩個 connector。

<a id="troubleshooting"></a>
## 常見問題

Teams 或告警不通時，先跑[步驟 9 的檢查](#step-9)，它會指出是哪一段。

下表說「API log」時，用這行讀最近 300 筆：

```powershell
az containerapp logs show -g "rg-<環境名稱>" -n (azd env get-value FA_API_APP) --subscription $sub --tail 300
```

| 看到什麼 | 原因 | 怎麼辦 |
|---|---|---|
| `azd up` 停在 `version N failed to provision`，或 `relay version N failed to start` | 多半是助理 subnet 的出站被擋，版本停在 `failed` | 從防火牆 log 找出被擋的主機並放行，再跑訊息裡的指令。重跑會建下一個版本。不用刪失敗的版本，也不要動 intent 檔。其他情況見[中斷後接續](../deploy/azd/README.md#resume) |
| `azd` 停在 `publishing to Teams ... is the Team owner's` | 登入 `az` 的不是 Team 主人 | 主人用自己的帳號登入，再跑 `azd hooks run postdeploy` |
| 管理員已執行 `alert-app-admin.ps1`，部署仍停在同一處 | 主人的帳號讀不到應用程式設定 | 請管理員給主人 Directory Readers，再重跑 |
| Teams 傳訊息後完全沒反應 | relay 送不出回覆，或 FA API 拒絕 relay | `private` 先查 `smba.trafficmanager.net`，再跑步驟 9 |
| Teams 能聊天，但收不到告警結果或批准卡 | 主人沒在個人聊天傳過訊息 | 做步驟 4 第 2 項，再跑步驟 9 |
| 建 action group 出現 `AadWebhookResourceNotOwnedByCaller` | 你或 Azure Monitor 不是告警 app 的擁有者。入口網站的 Object ID 選單也只列出你擁有的 app | 先由主人重跑 `azd deploy`，它會補上 Azure Monitor；`v2026.12.22-75` 之後的版本也會補上主人。建的人還不是擁有者時，照步驟 8 第 2 項加入。自己用 `az monitor action-group create` 建而兩者都已是擁有者時，改用步驟 8 的 `connect_alerts.py` |
| 告警觸發了，助理沒有動 | FA 拒絕了通知 | 在 API log 找 `FA_ALERT_SOURCE_DENIED reason=`：`missing` 是網址錯，`inactive` 是綁定停用，`sender` 是告警 app 的角色不對，`agent` 是綁定的助理已不能用。沒有這行時，查規則和資源是否在綁定的範圍裡 |
| 助理查了原因，但沒有出批准卡 | 指示沒有允許這個變更、助理判斷停機是刻意的，或同意帳號只有 Reader | 改步驟 7 的指示，或步驟 2 的角色 |
| 按過「允許」後，Teams 說「助理中途停了，沒有做完」 | 動作可能已經做了，只是助理沒能確認結果 | 先查實際狀態，例如用步驟 10 的指令看 VM 是不是 `VM running`。已經恢復就不用再做；還沒恢復，就在同一個聊天請助理繼續 |
| 助理說沒有權限讀告警狀態，缺少 `Microsoft.AlertsManagement/alerts/read` | 助理想自己確認告警解除了沒，但同意帳號只能看你選的資源群組 | 不用加權限。FA 收到 Azure 的解除通知，就會在 Teams 告訴你。一直沒收到時，助理會接著查，或出一張卡問你要不要結案 |
| 助理的 ⚙ 裡看得到「告警」，但顯示「這個環境還沒開放告警入口」 | `FA_ENABLE_SRE` 沒有部署 | 做步驟 3 |
| 同意頁顯示 redirect 不符 | ARM app 少了這條連線的 redirect URI | 做步驟 5 第 2 項 |
| 同意頁顯示「Login unsuccessful」 | 登入連結已過期 | 再傳一次訊息，用新的卡 |
| `private` 的 `azd down` 停在 `to be purged: not reached within 10 min` | Azure 清除 Foundry 帳號有時要 20 多分鐘，較早的版本只等 10 分鐘 | 再跑一次同一個指令，它會從停下的地方接續。可能要重跑兩三次，不用自己動手刪 |

<a id="never-run"></a>
## 還沒有驗過的事

**從安裝到告警結案，在全新環境走完兩次。** 兩次都在第一次 `azd up` 之前就設好步驟 3 的三個值。

- `public`（2026-12-23～24，公開版 `v2026.12.22-75`，[紀錄](progress.md#onboarding-fresh-1223)）：步驟 8 第一次失敗，手動補上告警 app 的擁有者後才通過，之後的版本由 `azd` 自動補。同意時登入的是部署的管理員，不是同意帳號。
- `private`（2026-12-25，程式和公開版 `v2026.12.25-77` 相同，[紀錄](progress.md#onboarding-private-1225)）：主人、Entra 管理員和同意帳號是三個不同的帳號。告警跑了兩次，VM 都有恢復。第二次正常結案；第一次的結案通知寫「需要你處理」，因為助理那次的回答停不下來，遇到時照[常見問題](#troubleshooting)處理；之後的版本會早點停並說清楚，還沒有在真的環境驗過。測完用 `azd down` 完整拆除；當時的版本中途停了兩次，重跑就接完。

這些只有離線測試：

- `alert-app-admin.ps1` 從零建立告警 app。2026-12-25 管理員真的執行過這個檔案，但當時 app 已經在，只補了缺的角色指派和擁有者。
- 助理版本失敗後重跑、自動建下一個版本。
- 排程沒做完、助理太忙、出過批准卡時的結果通知。
- `public` 拆除時自動刪除 Agent 的 Entra 身分。2026-12-24 那次是手動刪的。`private` 拆除時會先刪 Agent，這些身分由平台清掉（2026-12-25 讀回）。

這些情況還沒有測過：

- **用 `connect_alerts.py` 接真的告警。** 2026-12-28 在 dev 用它建出 action group，Azure 的測試通知送得到 FA、身分通過（照預期回 403，因為測試資源不在綁定範圍裡）；還沒有用它建的 action group 收過真的告警。上面兩次全新環境的 action group 是手動建的。
- **Entra 真的拒絕主人。** 測過的租用戶允許使用者自己註冊 app、自己同意，也早就有 Azure Monitor 的「AZNS AAD Webhook」服務主體，所以安裝時不用停下來找管理員。交給管理員那一段，拒絕是模擬的：檔案由管理員照原文執行，主人再跑「建授權」和「建告警 app」兩步時都顯示已完成，但沒有完整重跑 `azd hooks run postdeploy`。
- **經過防火牆。** ARM connector 出站只測過 NSG；API subnet 的出站放行清單沒有測過。
- **從連得到 VNet 的電腦跑 `private` 的安裝檢查。** 從外面跑時，15 項有 8 項讀不到（[步驟 9](#step-9)）。
- **在 `azd` 建的 relay 上按「拒絕」。** 2026-12-15 在 `private` 測過拒絕，那次的 relay 是手動建的。
- **在 `azd` 裝的環境只用 Teams 管理排程。** 建立、批准、看結果和停用，都只在作者的 dev 環境走過（[建立到看結果](progress.md#routine-teams-dev-1223)、[停用的勾選卡](progress.md#release-77-1225)）。

## Verified against

- 程式基準：`origin/main` `30e0f711`（2026-12-24 重核 `c249c709` 之後的差異：告警 app 擁有者、拆除、Teams 排程；其他段落沿用 `c249c709` 的核對）。「停用」一列依 PR #1588 的勾選卡重核。2026-12-25 用 `c884bcd6` 實跑 `private`，改了步驟 5、入站、常見問題和[還沒有驗過的事](#never-run)。
- 已讀程式：`deploy/azd/fa_azd.py`（`preprovision`、`deploy`、`upgrade`、`window_ip`）、`teams.py`、`sre.py`、`alert-app-admin.ps1`、`profile.py`（`build`）、`onboarding_check.py`、`deploy/stage/seed_agents.py`；`infra/shared-context/foundation.bicep`；`src/fa-shared-context-poc/` 的 `shared_context/native_alerts.py`、`behavior_native_capture.py`、`native_hitl_wire.py`、`native_teams_relay.py`（`_stop_routine`、`stop_routines`）、`native_result_notice.py`（`routine_text`），以及 `web_test_console/index.html`、`alert_bindings.py`；`src/fa-teams-relay/main.py`（`routines_card`、`Stop`）。
- 實際驗證：連結、錨點與 PowerShell 語法。步驟 5 查 redirect URI 的兩行，2026-12-22 在作者的 dev 環境唯讀跑過。2026-12-23～24 和 2026-12-25 照本頁在全新環境跑過，範圍見[還沒有驗過的事](#never-run)。
- 證據與限制：`private` 的實測來自 2026-12-15、12-16 與 12-25 的測試環境，三個都已拆除。12-15 的原始紀錄沒有放進 repo。步驟 7 關於測試 VM 的指示，依據是 dev 的實測（[ADR-0028](adr/0028-sre-as-application.md)）。
- 官方來源（2026-12-22 查閱，括號是頁面更新日）：
  - [1] [Foundry 虛擬網路](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/virtual-networks)（2026-12-16）
  - [2] [Container Apps 搭配 Azure Firewall](https://learn.microsoft.com/en-us/azure/container-apps/use-azure-firewall)（2026-05-19）
  - [3] [registry 的專用資料端點](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-dedicated-data-endpoints)（2026-12-14）
  - [4] [registry 的防火牆規則](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-firewall-access-rules)（2026-12-14）
  - [從虛擬網路發布到 Teams](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/publish-copilot-virtual-network)（2026-12-10）、[發布到 Teams](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/publish-copilot)（2026-12-16）
  - [ARM MCP 的 client 設定](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-resource-manager-mcp-other-clients)（2026-12-10）
  - [action group 與 secure webhook](https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/action-groups)（2026-07-29）
