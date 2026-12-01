# 推送式告警入口：Azure Monitor action group webhook 開一個回合

狀態：**草稿，未經 Neal 決定**｜提出日期：2026-12-01 +08｜對齊 Azure SRE Agent 缺口 4（事件入口）。本文不授權部署、雲端寫入、Entra 寫入或程式實作。

標示：[原始碼]＝讀了本 repo 的程式；[文件]＝Microsoft Learn，2026-12-01 讀取，URL 在「參考」；[實測]＝2026-12-01 在 dev 的實測（唯讀查詢見附錄 A；排程回合無人值守的結果見第 5 節）；[推論]＝沒有直接證據的判斷；[待驗]＝要在 dev 跑才能確認。

## 背景

- FA 的回合只有四種來源：真人對話、Teams relay、API 排程時鐘、同 Team 助理轉交。沒有任何外部事件入口 [原始碼]。這是對照 Azure SRE Agent 時列出的「事件入口」缺口；對照清單是工作階段筆記，沒有進 repo。
- Azure SRE Agent 接告警的方式是**拉**：每分鐘掃描 Azure Monitor alerts，同一條規則 7 天內併成一個 thread [文件，`azure-monitor-alerts`]。
- FA 已有的 Azure 唯讀查詢（Team MCP 接 Azure MCP Server，P1，2026-12-01 dev 通過）**查不到 metric 告警與 log 告警的觸發紀錄**：工具清單 28 個，沒有列告警的工具；dev 的兩個 workspace 沒有任何告警表 [實測，附錄 A]。所以「VM 內排程巡檢、用 Azure MCP 拉告警」今天做不到，除非另外加工具或改雲端設定。
- 界線 9 列出 API 的職責。新增對外入口要 ADR。前例是 [ADR-0006 補充：API 兼任排程時鐘](0006-team-trust-boundary-grokbot-mode.md#api-routine-clock)，但那個時鐘**刻意沒有 HTTP 入口**；本文提的是 FA 第一個「不是真人、也不是 FA 自己的程式」呼叫的回合入口。身分白名單的前例比較接近 Teams relay（[Teams 聊天設計](../teams-chat-design.md)：relay 身分在白名單、一個 relay 只代表一個 Agent）。

## 建議的決策

Azure Monitor action group 的 **secure webhook** 送 common alert schema 到 FA API 的新路由；API 核對來源、用主人事先建立的「告警綁定」決定 Team 與 Agent、算出固定 RID、保存意圖後回 202，回合照既有路徑在該 Agent 的 Hosted 裡跑。第一版只做**唯讀調查與報告**。

```mermaid
sequenceDiagram
    participant M as Azure Monitor action group
    participant A as FA API
    participant H as Agent 的 Hosted VM
    M->>A: POST /alerts/v1/bindings/{binding_id}（secure webhook token＋common schema）
    A->>A: 驗 token；讀綁定；核告警規則在綁定範圍內；算 RID
    A->>A: CAS 保存意圖（同 RID 只接一次）
    A-->>M: 202（重送讀回原回條，也回 202）
    A->>H: 照排程時鐘的路徑送出回合（rid:<RID>）
    H->>H: 用 Team MCP 唯讀查詢、寫報告到綁定的對話
```

### 1. 來源驗證：secure webhook，不收普通 webhook

- **官方做法** [文件，`action-groups` 的 Configure authentication for Secure webhook]：
  - FA API 的 Entra app registration 上建一個 app role `ActionGroupsSecureWebhook`，指派給 Action Group 的第一方服務主體「AZNS AAD Webhook」（appId `461e8683-5575-4561-ac7f-899cc907d62a`）。官方提供 Graph PowerShell 腳本，執行者要有 Entra Application Administrator 角色。
  - 官方原文另寫：服務主體「must be assigned an owner role of the Microsoft Entra application」才能建立、修改或測試 secure webhook。主詞是哪一個服務主體，頁面沒寫清楚 [待驗]。
  - action group 的 secure webhook 欄位填 FA API app registration 的 Object ID。
  - Secure webhook 與普通 webhook 都**不支援** managed identity；managed identity 只給 Runbook、Function、Event Hub、Logic App [文件]。
- **FA 怎麼驗**：沿用 `JwtVerifier.verified_claims`（RS256、tenant 簽章金鑰、`aud`、`iss`、`tid`、`oid` 必填）[原始碼，`shared_context/auth.py:148-170`]，再加兩項：
  - `oid` 必須等於本租用戶裡 AZNS AAD Webhook 服務主體的 object ID（設定值，比照 Teams relay 的身分白名單）。
  - `roles` 必須含 `ActionGroupsSecureWebhook`。
  - 官方頁面有兩點提示：受保護的 API 要用 application permission，不要用 delegated permission；也提示 API 要設成接受 V2.0 access token [文件]。但頁面**沒寫** token 的 audience，也沒寫要核哪些 claim，所以上面兩項是推論 [待驗：在 dev 用 action group 的「測試」功能送一次，讀回實際 token 的 claims]。依 V2.0 的提示，`AuthSettings.issuers` 要包含 v2 issuer，這點也待驗。`verified_claims` 只收單一 audience；若 secure webhook 的 `aud` 和工作台 token 不同，要多收一個 audience [待驗]。
- **這個 token 證明不了什麼**：整個租用戶裡任何人建的 action group，送出的 token 都是同一個 AZNS 身分 [推論，由「一個第一方 app」的設計推得]。所以 token 只證明「是本租用戶的 Azure Monitor 送來的」，**不能**證明是哪個 Team 的告警。Team 一律由下一節的綁定決定。
- **不收普通 webhook**：普通 webhook 只能把帳密放在 URL（basic auth），不能帶憑證 [文件]。秘密在 URL 會出現在 action group 設定與 log 裡。第一版不做；之後若有租用戶外的來源要接，另案討論。
- **需要的 Entra 寫入**：在 FA API 的 app registration 加 app role、指派給 AZNS 服務主體。這是 IAM／Entra 寫入，**每個環境都要 Neal 批准**。

### 2. 告警怎麼對到 Team 與 Agent：主人建立「告警綁定」

API **不從 payload 猜** Team 或 Agent（告警名稱、標籤、`customProperties` 都可以被任何能建告警規則的人填）。

- Team 主人在工作台（Entra 入口，已核主人身分）建立一個**告警綁定**，內容：
  - 綁定的 Agent（必須是主人自己 Team 的；退役的 Agent 拒絕，比照 `AGENT_RETIRED`）。
  - 允許的告警來源範圍：一到數個 ARM 範圍前綴（訂用帳戶或資源群組）。API 用 payload 的 `data.essentials.alertTargetIDs`（受影響資源的完整 ARM ID 清單）比對：**每一個**都要在某個前綴底下，清單是空的也拒絕；不符就回 403、不開回合。
    - 不用 `alertRule`：它是規則的顯示名稱，不是 ARM ID [文件，`alerts-common-schema` 欄位表]。`alertRuleId` 才是規則 ID，但官方註明「may not appear in all alert payloads」；有的話也要在範圍內。`alertId` 是 `/subscriptions/<sub>/providers/Microsoft.AlertsManagement/alerts/<guid>`，沒有資源群組，比不了資源群組前綴 [文件，範例]。
    - 剩餘風險：租用戶裡任何能對範圍內資源建告警規則的人（需要能讀該資源），都能讓這個綁定開回合。後果只是對主人自己宣告範圍內的資源多跑幾次唯讀調查，加上費用；第 4 節的上限會擋住大量觸發 [推論]。
  - 綁定的對話：建立時新開一段對話，之後這個綁定的告警回合都寫進這段對話（比照 2026-12-01 起排程回原對話）。
  - 給模型的固定指示（主人寫，例如「只查詢、整理可能原因、列出建議」）。這段和排程內容一樣是主人批准的行為內容。
- 建立綁定比照排程：一律要主人按卡批准，Auto Review 與 Team 規則都不能放行 [原始碼，`native_hitl_runtime.py:598-600` 排程的做法]。停用與刪除比照排程（刪除是標記，不刪資料）。
- API 回給主人一個 webhook URL：`https://<API>/alerts/v1/bindings/{binding_id}`。`binding_id` 用隨機值，不可猜；但它**不是秘密**，安全靠第 1 節的 token 加本節的範圍比對。
- 主人自己去 Azure 建 action group 並填這個 URL。FA 不替主人建 Azure 資源。

### 3. 穩定 RID、去重與回應碼

- **RID**：比照 `native_routine_request_id` [原始碼，`native_routine_wire.py:44-51`]：

  ```text
  material_digest({"kind": "fa-native-alert-occurrence-v1", "tenant_id", "team_id", "agent_id",
                   "binding_id", "alert_id": data.essentials.alertId,
                   "monitor_condition": data.essentials.monitorCondition})
  ```

  `alertId` 在 Fired 與 Resolved 兩次通知裡是否相同，官方沒寫 [文件]；把 `monitorCondition` 放進 RID，這個問題就不影響去重：Fired 與 Resolved 一定是不同 RID，同一次通知的重送一定是同一個 RID。
- **保存**：比照排程的 `_reserve`：同一筆 CAS 寫意圖（create-only）與綁定的 head；同 RID 再來只讀回原意圖，內容不同回 409 [原始碼，`native_routines.py:377-410`]。送出回合沿用 Hosted 的 `rid:<RID>` 去重。
- **回應碼**：
  - 意圖確定保存後才回 202；同 RID 重送也回 202。
  - 意圖沒保存成功回 503，讓 Azure Monitor 重送。官方只對 408、429、503、504 與連線錯誤重試，最多再 5 次，間隔 5、20、5、40、5 秒 [文件]。
  - token 錯回 401、範圍外或綁定停用回 403。這些 Azure Monitor 不重試，告警就此丟掉，這是正確結果。
- **會丟告警的情況，照實寫**：
  - 重試都失敗後，**所有** action group 15 分鐘內不再呼叫這個端點 [文件]。FA API 停機超過約 75 秒（重試間隔加總，不含每次呼叫的逾時；[推論]），這段時間的告警會丟，Azure 不補送。
  - 每次呼叫的逾時秒數官方沒寫 [文件]。API 在保存意圖後就回，不等回合。
  - 所以本入口是「至少嘗試送達」，不是 exactly-once，也不保證每個告警都有回合。需要補漏的話，見第 7 節的拉取式作為後援。

### 4. 告警風暴

- [實測] 同一條 Resource Health 告警規則 30 天觸發 45 次，常常同一秒兩筆（附錄 A）。一條 metric 規則 30 天 21 次。
- 規則：**每個綁定同時最多一個未完成的告警回合**。回合未結束時新到的告警只保存意圖並回 202，不開回合；回合結束後，下一個回合一次帶入期間累積的告警。比照 SRE Agent 同規則併成一個 thread 的想法 [文件]，但 FA 的做法更簡單。
- **一個回合帶多個告警時用哪個 RID**：用綁定 head 裡最早一筆未處理意圖的 RID。開回合的同一筆 CAS 把其他被帶入的意圖標成「併入 `<RID>`」，之後它們只讀回那個回合的回條，不另開回合。每筆通知仍有自己的 RID 與意圖，重送照第 3 節去重。
- **誰來推動已保存的意圖**：webhook 處理時，綁定沒有未完成回合就當場送出；否則交給 API 排程時鐘的同一個每分鐘 tick [原始碼，`native_routine_clock.py`]，每次 tick 也掃有未處理意圖、且沒有未完成回合的綁定。API 在回 202 後重啟、或風暴結束後不再有新 webhook，都靠這個 tick 接手。所以本入口要求 `FA_NATIVE_ROUTINE_CLOCK=api` 也開著；時鐘關閉時，綁定忙碌期間到的告警會停在意圖，直到下一個 webhook [推論，實作時決定是否拆成獨立旗標]。
- 同一個 Agent 的所有回合本來就依序排隊（ADR-0006 第 2 節），這條規則是避免排隊裡塞滿同一個綁定的回合、費用失控。
- 用量照常記到 Team 的帳本；`budget_enforced=true` 時，入口照既有預算檢查，超過就記錄不開回合 [推論，要在實作時讀既有預算檢查的接點]。

### 5. 回合裡的批准：沒有真人原話

- 告警回合和排程回合一樣沒有真人原話。Auto Review 遇到 `human_request is None`（而且不是同 Team 轉交）直接回 `ask`，理由 `human_request_unavailable` [原始碼，`native_hitl_runtime.py:348-351`]。
- 所以：
  - Team MCP 設成 `never` 的工具（例如 Azure MCP 唯讀工具）直接執行 [原始碼，`native_hitl_runtime.py:601-603`]。排程回合已在 2026-12-01 的 dev 實測確認：4 次 Azure MCP 呼叫都由 `toolbox_never` 放行，`approval` 為空，沒有出卡 [實測]。告警回合是新的來源，實作後還要再驗一次。
  - 其他工具（shell、沒設 `never` 的 MCP、寫入）一律出卡，卡片 600 秒過期，這點尚未實測（stage、dev、azd 預設都是 `FA_NATIVE_HITL_TTL_SECONDS=600`）。沒有人在看工作台，卡片就過期、那一步失敗。
- 第一版接受這個行為：告警回合只做查詢與報告。修復動作與「主人預先核准的範本」是缺口 6 的事，不在本文。
- 新增一個回合來源標記 `alert`，行為和排程相同（不能套 `team_agent` 的規則放行）。
- **payload 是資料，不是指令**（界線 6）：只把 `data.essentials` 與裁切後的 `data.alertContext` 以資料區塊放進回合，不放進 system 指示。log 告警的 payload 最大 256 KB [文件]，入口裁到固定上限（實作時決定，例如比照 Teams relay 的訊息上限）。
- **結果誰看得到**：只寫在綁定的對話。FA 目前沒有主動通知（缺口 7），主人沒開工作台就不知道有告警回合、也看不到待批准卡。告警入口的實用價值和缺口 7 綁在一起。

### 6. private 模式收不收得到

- 官方：webhook 端點「must also be publicly accessible」；action group 只有 Event Hubs 支援 Private Link 與 network security perimeter [文件]。
- ADR-0010 的 `private` 模式：Foundry 入站私有，但**工作台與 API 留在公網（Entra）** [原始碼／文件，`0010-azd-private-network-option.md:16,486`]。所以照設計，stage 轉 private 後 API 仍可從公網到達，webhook 應該收得到 [推論，**待驗**]。
- 之後若做全內網的 `isolated`，webhook 一定收不到；那時要改用 Event Hubs（action group 唯一支援 Private Link 的動作）加內網消費者，或改用拉取式。
- Azure 提供 `ActionGroup` service tag（入站用、不分區域）[文件，`service-tags-overview`]。Container Apps ingress 的 IP 限制能不能直接用 service tag，沒有查 [待驗]；不能的話要自己維護 IP 清單，第一版不做 IP 限制，靠 token。

### 7. 和拉取式（排程巡檢）比較

| | 推（本文） | 拉：VM 內間隔排程巡檢 |
|---|---|---|
| 延遲 | 告警觸發後幾秒到幾分鐘 [推論] | 取決於間隔；目前只有每日排程，間隔型排程在另一份設計中 |
| 看得到哪些告警 | 三種都有（metric、log、activity log 都能觸發 action group）[文件] | 今天 Azure MCP 看不到 metric 與 log 告警的觸發；activity log 告警只能逐一查告警規則資源的 activity log，而且要在 MCP 身分的 RBAC 範圍內 [實測＋推論，附錄 A] |
| 要補什麼 | API 新路由、綁定、Entra app role（Neal 批准） | 一個能列 `Microsoft.AlertsManagement/alerts` 的工具（dev 部署的 28 個 Azure MCP 工具與官方 `monitor` 指令文件都沒有）；或改訂用帳戶診斷設定把 activity log 送進 workspace（只能拿到 activity log 告警） |
| 信任邊界 | API 多一個非真人呼叫者；Team 由主人的綁定決定 | 不變：查詢用 Team 自己的 Azure MCP，API 不拿 Azure 讀取權 |
| 漏接 | API 停機超過重試窗口就丟，不補送 | 下一次巡檢會看到仍在 Fired 的告警；已 Resolved 的可能錯過 |
| 費用 | 只有真的觸發才開回合 | 每次巡檢都是一個回合，不論有沒有告警 |
| 網路 | 端點必須公網可達 | 不需要對外入口 |

- 建議：**推為主、拉為輔**。推負責即時，拉（等間隔型排程與列告警的工具都有了）負責補漏與整理狀態。兩條路徑的 RID 不同，同一個告警可能被處理兩次；這只是重複調查，不是重複寫入（第一版沒有寫入），接受 [推論]。
- 拉的方式不能讓 API 拿 Azure 讀取權去掃：API 只有一個身分，會跨 Team（界線 4）。

## 要修改的既有界線（提議文字，等 Neal 決定後才改）

- **AGENTS.md 界線 9**：API 的職責加上「已綁定告警的入口（secure webhook，Team 只由主人建立的綁定決定）」；程式預設關，旗標名稱實作時定。
- **ADR-0006**：新增補充一節「API 接受 Azure Monitor 告警入口」，內容是第 1～5 節的摘要，比照 `api-routine-clock` 的寫法。
- **界線 4**：不改文字。告警 token 不是 Entra 使用者，但入口不需要「真人身分等於主人」：綁定本身已由主人經 Entra 入口批准，告警回合等同主人預先批准的排程回合。這一點要 Neal 確認。

## 要 Neal 決定的事

1. 方向：推為主、拉為輔，還是先只做拉（等間隔排程）？
2. 綁定的對話：每個綁定一段固定對話（本文建議，和排程一致），還是每個告警規則一段？固定對話 context 會變大。
3. 告警回合等同「主人預先批准的排程回合」，所以不需要入口時的真人身分，可以接受嗎？
4. Entra 寫入（app role＋指派給 AZNS 服務主體）先在 dev 做一次探針嗎？

## 待驗清單（都要在 dev 跑，都需要批准）

| # | 要確認什麼 | 要做什麼 | 費用（推論） |
|---|---|---|---|
| V1 | secure webhook token 的 `aud`、`roles`、`oid`、版本 | dev API app 加 app role、指派 AZNS；建一個 action group，用「測試」功能送到一個只記錄 header 的端點 | action group 與 webhook 幾乎免費；Entra 寫入不計費 |
| V2 | 「owner role」那句的主詞 | 同 V1，看不加 owner 時能不能建立／測試 | 0 |
| V3 | private 模式 API 收得到 webhook | 在 private 環境做 V1 | 若要新建 private 環境，另估 |
| V4 | Container Apps ingress 能否用 `ActionGroup` service tag | 讀文件或在 dev 試設定 | 0 |
| V5 | Fired 與 Resolved 的 `alertId` 是否相同 | 一條有狀態的 metric 告警觸發再恢復 | metric 告警規則每月約 0.1 美元 [推論] |
| V6 | Azure MCP 能否看到 activity log 告警的觸發 | 見附錄 A 最後一段 | 約 0 |

## 附錄 A：唯讀探測結果（2026-12-01）

身分：使用者本機 az（`AZURE_CONFIG_DIR=$HOME/.azure-fa`）與 dev Azure MCP（`ca-fa-azmcp-dev`，經 `mcp.py` 用使用者 token 呼叫，MCP 自己用 Container App 的 managed identity 查 Azure，該身分只有 dev 資源群組 `rg-faexample` 等範圍的 Reader、Monitoring Reader、Log Analytics Reader）。沒有建立或修改任何資源。

**樣本**：dev 訂用帳戶目前沒有任何 metric、log 或 activity log 告警規則；但 30 天內已刪除的 `rg-othersample` 留下三種已觸發的告警（ARM `Microsoft.AlertsManagement/alerts`，用使用者 az 讀）：

| 種類 | 規則 | 30 天觸發次數 | 例子（UTC／台灣時間） |
|---|---|---|---|
| Metric（Platform） | `al-othersample-gateway-availability` | 21 | 11-16 09:18／17:18 |
| Log（Log Alerts V2） | `al-othersample-shgw-ready-pods` | 1 | 11-18 01:28／09:28 |
| Activity log（Resource Health） | `al-othersample-apim-resource-health` | 45 | 11-16 08:39／16:39，同一秒兩筆 |

**結果**：

| 種類 | Azure MCP 查得到嗎 | 從哪裡查得到 |
|---|---|---|
| Metric 告警 | **查不到**。沒有列告警的工具；activity log 在觸發時刻前後沒有 `Alert` 類別的紀錄 | 只有 ARM `Microsoft.AlertsManagement/alerts`（或 Resource Graph `alertsmanagementresources`，本機缺擴充套件沒跑） |
| Log 告警 | **查不到**。同上；activity log 在觸發時刻沒有 `Alert` 紀錄 | 同上 |
| Activity log 告警 | **沒驗證到**。activity log 在告警規則資源上記一筆 `Microsoft.Insights/ActivityLogAlerts/Activated/action`（描述「called on action groups」）；`monitor_activitylog_list` 是逐資源查詢，對 dev 範圍內的 Container App 回得到紀錄，但對這條已刪、且不在 MCP 身分範圍的規則回空，原因分不出是「已刪」還是「沒權限」 | az `monitor activity-log list`（訂用帳戶範圍）；理論上 MCP 對範圍內的規則也查得到 [推論] |

其他讀到的事實：

- `log-fa-dev` 30 天有資料的表：ContainerApp*、App*、Usage；`log-fa-akstest-dev`：Container Insights 各表與 Usage。兩個都沒有 `Alert`、`AzureActivity`、`AzureDiagnostics`，含 "Alert" 字樣的列也是 0。
- 訂用帳戶的 activity log 診斷設定只有 `MCAPSGov-LogsToLAWS`，只送 Administrative 與 Security 到另一個訂用帳戶的治理 workspace。要讓 Azure MCP 用 KQL 查 activity log，必須改這個雲端設定（要批准）；即使改了，也只看得到 activity log 告警，看不到 metric 與 log 告警。
- `resourcehealth_health-events_list`（訂用帳戶，11-01 起）回 0 筆；它列的是 Azure 服務事件，不是告警。
- 訂用帳戶至少有 6 條 Application Insights Smart Detection 規則（輸出被截斷）（Failure Anomalies，含 `appi-fa-dev` 與 `appi-fa-stage`），讀到的 30 天告警清單裡沒有它們。

**要證明 V6 必須新建資源（沒有做）**：在 `rg-faexample` 建一條 activity log 告警規則（條件例如某個資源的 Administrative 寫入）並掛一個沒有通知對象或只有 email 給操作者的 action group（實測看到的 `Activated` 紀錄寫著「called on action groups」，不掛可能不留紀錄，[推論]），做一次會觸發它的唯讀以外操作，再用 `monitor_activitylog_list` 查這條規則。activity log 告警規則不收費 [推論，未查價格頁]；觸發操作本身是一次雲端寫入，要批准。

## 參考

官方（2026-12-01 讀取）：

- Action groups（secure webhook、重試、公網可達、managed identity 表）：https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/action-groups
- Common alert schema：https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/alerts-common-schema
- Payload 範例：https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/alerts-payload-samples
- 告警概觀（stateful／stateless、activity log 告警都是 stateless）：https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/alerts-overview
- 服務限制（每個 action group 10 個 webhook、每訂用帳戶每分鐘 1,500 次 webhook 呼叫）：https://learn.microsoft.com/en-us/azure/azure-monitor/service-limits
- Azure Monitor 端點存取（ActionGroup service tag）：https://learn.microsoft.com/en-us/azure/azure-monitor/ip-addresses
- Service tags：https://learn.microsoft.com/en-us/azure/virtual-network/service-tags-overview
- Azure SRE Agent 告警接入：https://learn.microsoft.com/en-us/azure/sre-agent/azure-monitor-alerts
- Azure MCP Server 工具：https://learn.microsoft.com/en-us/azure/developer/azure-mcp-server/tools/azure-monitor

官方文件之間的矛盾，照原樣記下：`action-groups` 說 SMS、語音、推播、email 以外的通知「aren't rate limited」，`service-limits` 列出 webhook 每訂用帳戶每分鐘 1,500 次的上限。payload 範例頁取回時被截斷，`customProperties` 出現在哪些告警種類的說法來自摘要，不是原文。

## 核對基準

`origin/main` 88e1b921（#1357）。讀過：`AGENTS.md`、ADR-0006（含 `api-routine-clock`）、ADR-0008、ADR-0010、`shared_context/auth.py`、`native_routine_wire.py`、`native_routines.py`、`native_hitl_runtime.py`、`docs/teams-chat-design.md`、SRE 缺口清單（工作階段筆記 `fa-vs-azure-sre-agent-gaps.md`，沒有進 repo）。
