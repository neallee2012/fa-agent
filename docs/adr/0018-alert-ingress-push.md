# 推送式告警入口：Azure Monitor action group webhook 開一個回合

狀態：**已決定，已實作；程式預設關，dev 已開，stage 第 67 版起已開**（Neal 2026-12-02，原話：「1 推為主、2 每個告警開新對話、3 可以、4 做探針」；見「Neal 的決定」）｜提出日期：2026-12-01 +08｜對齊 Azure SRE Agent 缺口 4（事件入口）。dev 12-04 收到第一次真告警（卡住，已修）；stage 12-05 10:06 收到真告警並開出回合。告警回合的結果送到 Teams 在 stage 還沒實測（見「實作」的 12-05 紀錄）。本文不授權部署、雲端寫入、Entra 寫入或程式實作；dev 探針（V1、V2）的範圍見待驗清單。第 3 節「Resolved 進 Fired 的對話」與第 5 節「告警回合只做查詢與報告」已由 [ADR-0023](0023-alert-incident-lifecycle.md) 取代。

標示：[原始碼]＝讀了本 repo 的程式；[文件]＝Microsoft Learn，2026-12-01 讀取，URL 在「參考」；[實測]＝在 dev 的實測（12-01 唯讀查詢見附錄 A、排程回合無人值守的結果見第 5 節；12-02 V1／V2 探針見附錄 B）；[推論]＝沒有直接證據的判斷；[待驗]＝要在 dev 跑才能確認。

本文的「一個告警」指一個告警實例，也就是同一個 `data.essentials.alertId`；它的 Fired 與 Resolved 是同一個告警的兩次通知，Azure 的重送是同一次通知再送一次。

## 背景

- FA 的回合只有四種來源：真人對話、Teams relay、API 排程時鐘、同 Team 助理轉交。沒有任何外部事件入口 [原始碼]。這是對照 Azure SRE Agent 時列出的「事件入口」缺口；對照清單是工作階段筆記，沒有進 repo。
- Azure SRE Agent 接告警的方式是**拉**：每分鐘掃描 Azure Monitor alerts，同一條規則 7 天內併成一個 thread [文件，`azure-monitor-alerts`]。
- FA 已有的 Azure 唯讀查詢（Team MCP 接 Azure MCP Server，P1，2026-12-01 dev 通過）**查不到 metric 告警與 log 告警的觸發紀錄**：工具清單 28 個，沒有列告警的工具；dev 的兩個 workspace 沒有任何告警表 [實測，附錄 A]。所以「VM 內排程巡檢、用 Azure MCP 拉告警」今天做不到，除非另外加工具或改雲端設定。
- 界線 9 列出 API 的職責。新增對外入口要 ADR。前例是 [ADR-0006 補充：API 兼任排程時鐘](0006-team-trust-boundary-grokbot-mode.md#api-routine-clock)，但那個時鐘**刻意沒有 HTTP 入口**；本文提的是 FA 第一個「不是真人、也不是 FA 自己的程式」呼叫的回合入口。身分白名單的前例比較接近 Teams relay（[Teams 聊天設計](../teams-chat-design.md)：relay 身分在白名單、一個 relay 只代表一個 Agent）。

## 決策

Azure Monitor action group 的 **secure webhook** 送 common alert schema 到 FA API 的新路由；API 核對來源、用主人事先建立的「告警綁定」決定 Team 與 Agent、算出固定 RID、保存意圖後回 202，回合照既有路徑在該 Agent 的 Hosted 裡跑，**每個告警開一段新對話**。第一版只做**唯讀調查與報告**。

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
    H->>H: 用 Team MCP 唯讀查詢、寫報告到這個告警的新對話
```

### 1. 來源驗證：secure webhook，不收普通 webhook

- **官方做法** [文件，`action-groups` 的 Configure authentication for Secure webhook]：
  - FA API 的 Entra app registration 上建一個 app role `ActionGroupsSecureWebhook`，指派給 Action Group 的第一方服務主體「AZNS AAD Webhook」（appId `461e8683-5575-4561-ac7f-899cc907d62a`）。官方提供 Graph PowerShell 腳本，執行者要有 Entra Application Administrator 角色。
  - 官方原文另寫：服務主體「must be assigned an owner role of the Microsoft Entra application」才能建立、修改或測試 secure webhook。[實測，附錄 B] 主詞是 AZNS 服務主體：app 沒有 owner、或只有操作者是 owner 時，建立 action group 都回 `AadWebhookResourceNotOwnedByCaller`；把 AZNS 服務主體加為 app owner 後才成功。建 action group 的人也必須是 owner（2026-12-23）。官方腳本沒有做這一步。
  - action group 的 secure webhook 欄位填 app registration 的 Object ID（不是服務主體的）[文件＋實測]。
  - Secure webhook 與普通 webhook 都**不支援** managed identity；managed identity 只給 Runbook、Function、Event Hub、Logic App [文件]。
- **FA 怎麼驗**：沿用 `JwtVerifier.verified_claims`（RS256、tenant 簽章金鑰、`aud`、`iss`、`tid`、`oid` 必填）[原始碼，`shared_context/auth.py:148-170`]，再加兩項：
  - `oid` 必須等於本租用戶裡 AZNS AAD Webhook 服務主體的 object ID（設定值，比照 Teams relay 的身分白名單）。
  - `roles` 必須含 `ActionGroupsSecureWebhook`。
  - 官方頁面沒寫 token 的 audience 與 claims [文件]。[實測，附錄 B] dev 探針讀回：`aud` 是 action group 填的 identifier URI，`iss` 是 v1 的 `https://sts.windows.net/<tenant>/`，`ver` 1.0，`oid` 與 `sub` 都是本租用戶 AZNS 服務主體的 object ID，`appid` 是 `461e8683-…`，`roles` 是 `["ActionGroupsSecureWebhook"]`。上面兩項核對都拿得到。v1 issuer 已在 `AuthSettings` 允許的清單裡；官方「接受 V2.0 token」的提示不是必要條件。
  - **token 有效約 24 小時**（`exp − iat` = 86,700 秒），而且**沒有綁定 payload**：拿到一個 token 的人，一天內可以帶任意內容打任何綁定 URL [實測＋推論]。所以 token 不能進 log；範圍比對（第 2 節）與 RID 去重是主要防線；告警是否真的存在，API 無法核（API 不拿 Azure 讀取權，界線 4）。
- **這個 token 證明不了什麼**：整個租用戶裡任何人建的 action group，送出的 token 都是同一個 AZNS 身分 [推論，由「一個第一方 app」的設計推得]。所以 token 只證明「是本租用戶的 Azure Monitor 送來的」，**不能**證明是哪個 Team 的告警。Team 一律由下一節的綁定決定。
- **不收普通 webhook**：普通 webhook 只能把帳密放在 URL（basic auth），不能帶憑證 [文件]。秘密在 URL 會出現在 action group 設定與 log 裡。第一版不做；之後若有租用戶外的來源要接，另案討論。
- **需要的 Entra 寫入**：app role、指派給 AZNS 服務主體，**再把 AZNS 服務主體和建 action group 的人都設為 app 的 owner**；租用戶沒有 AZNS 服務主體時先建立。這些是 IAM／Entra 寫入，**每個環境都要 Neal 批准**。
- **用獨立的 app registration，不用主 API app** [推論，依實測]：owner 能改 app 的憑證與設定。主 API app `fa-context-poc-api` 是 dev 與 stage 共用、工作台登入也用的 audience，不應讓一個全租用戶共用的第一方身分當 owner。告警入口改用一個只當 audience 的 app（例如每環境一個），API 為這條路由多收這一個 audience；`verified_claims` 目前只收單一 audience，實作時要改。

### 2. 告警怎麼對到 Team 與 Agent：主人建立「告警綁定」

API **不從 payload 猜** Team 或 Agent（告警名稱、標籤、`customProperties` 都可以被任何能建告警規則的人填）。

- Team 主人在工作台（Entra 入口，已核主人身分）建立一個**告警綁定**，內容：
  - 綁定的 Agent（必須是主人自己 Team 的；退役的 Agent 拒絕，比照 `AGENT_RETIRED`）。
  - 允許的告警來源範圍：一到數個 ARM 範圍前綴（訂用帳戶或資源群組）。API 用 payload 的 `data.essentials.alertTargetIDs`（受影響資源的完整 ARM ID 清單）比對：**每一個**都要在某個前綴底下，清單是空的也拒絕；不符就回 403、不開回合。
    - 不用 `alertRule`：它是規則的顯示名稱，不是 ARM ID [文件，`alerts-common-schema` 欄位表]。`alertRuleId` 才是規則 ID，但官方註明「may not appear in all alert payloads」；有的話也要在範圍內。`alertId` 是 `/subscriptions/<sub>/providers/Microsoft.AlertsManagement/alerts/<guid>`，沒有資源群組，比不了資源群組前綴 [文件，範例]。
    - 剩餘風險：租用戶裡任何能對範圍內資源建告警規則的人（需要能讀該資源），都能讓這個綁定開回合。後果只是對主人自己宣告範圍內的資源多跑幾次唯讀調查，加上費用；第 4 節的上限會擋住大量觸發 [推論]。
  - 對話：**每個告警開一段新對話**（Neal 2026-12-02 第 2 題），不寫進批准綁定的那段對話，也不共用一段固定對話。
    - 理由：2026-12-02 stage B 的 x-daily-digest 排程接在同一段對話後面，3 次重跑開頭就帶著 74,852 tokens、52 則訊息，每次模型呼叫都送出整段，撞到每分鐘 token 上限 [實測，[progress](../progress.md#stage-v63-1202)]。告警比排程頻繁（附錄 A：一條規則 30 天 45 次），固定對話會更快變長。
    - 新對話只解決「不同告警互相累積」；同一個回合裡讀工具結果造成的變長不在此列（[第 64 版](../progress.md#stage-v64-1202)另修）。
    - 模型與 session：比照排程，用主人批准綁定的那段對話決定模型與 Hosted session，但不接在它後面。排程在 2026-10-23～12-01 就是這樣跑的，程式留著這條路：`continuing` 為否時 `conversation` 傳 `None`，由回合開新對話 [原始碼，`native_routines.py:700-712`]。
    - 新對話的 ID 由 RID 決定：`conversation_id` 沒給時是 `control_key("assistant-conversation-id", scope, human_oid, request_id)` [原始碼，`behavior_instruction.py:24-26`]。所以同一次通知怎麼重送，都落在同一段對話，不會開出兩段。
  - 主人的 `oid` 與這個 Agent 的範圍識別（就是工作台送回合時用的那組），供 API 算出每個告警對話的 ID（第 3 節）；RID 本身不含這兩項。
  - 給模型的固定指示（主人寫，例如「只查詢、整理可能原因、列出建議」）。這段和排程內容一樣是主人批准的行為內容。
- 建立綁定比照排程：一律要主人按卡批准，Auto Review 與 Team 規則都不能放行 [原始碼，`native_hitl_runtime.py:607-609` 排程的做法]。停用與刪除比照排程（刪除是標記，不刪資料）。
- API 回給主人一個 webhook URL：`https://<API>/alerts/v1/bindings/{binding_id}`。`binding_id` 用隨機值，不可猜；但它**不是秘密**，安全靠第 1 節的 token 加本節的範圍比對。
- 主人自己去 Azure 建 action group 並填這個 URL。FA 不替主人建 Azure 資源。**2026-12-28 補充**：主人改跑 `deploy/azd/connect_alerts.py` 建，不用打開入口網站（Neal：「儘量不要開啟Azure」）。指令用主人自己的帳號執行；FA 的 API 和助理仍然不建 Azure 資源，也沒有新增權限。

### 3. 穩定 RID、去重與回應碼

- **RID**：比照 `native_routine_request_id` [原始碼，`native_routine_wire.py:44-51`]：

  ```text
  material_digest({"kind": "fa-native-alert-occurrence-v1", "tenant_id", "team_id", "agent_id",
                   "binding_id", "alert_id": data.essentials.alertId,
                   "monitor_condition": data.essentials.monitorCondition})
  ```

  `alertId` 在 Fired 與 Resolved 兩次通知裡是否相同，官方沒寫 [文件]；把 `monitorCondition` 放進 RID，這個問題就不影響去重：Fired 與 Resolved 一定是不同 RID，同一次通知的重送一定是同一個 RID。
- **Fired 與 Resolved 怎麼落在同一段對話（V5）**（沒有實作，已不採用：[ADR-0023](0023-alert-incident-lifecycle.md) 起 Resolved 不開回合，只記進該告警的觀察紀錄；沒在觀察中的 Resolved 照舊只列進「未開回合」清單。以下子項保留當時的設計）：
  - Fired 開新對話；依第 2 節，對話 ID 由 Fired 的 RID 決定。
  - Resolved 到時，API 用同樣的欄位、`monitor_condition` 換成 `"Fired"` 算出 Fired 的 RID，就能算出那段對話的 ID，不必另存對照表。Resolved 自己的 RID 不同，所以送出時要明確帶這個對話 ID（`command.conversation_id`），否則預設會另開一段。對話存在，Resolved 的回合就送進這段對話，排在同一位 Agent 的佇列裡（ADR-0006 第 2 節）。
  - Fired 的意圖已保存、但回合還沒送出（第 4 節由時鐘補送的情況）時，Resolved 先保存意圖，等 Fired 送出後再由時鐘送進同一段對話，不算「沒有對話」。
  - Fired 根本沒到、或第 4 節標成「未開回合」時，Resolved 只保存意圖並列在綁定的「未開回合」清單，不開新對話：為已經恢復的告警從頭調查，價值低。
  - 這整套靠「Fired 與 Resolved 的 `alertId` 相同」。若 V5 實測不同，Resolved 一律落入上一點，主人只看得到清單裡的恢復紀錄；那時再決定改用別的欄位配對 [待驗，V5]。action group 的「測試」送的是假 payload，證明不了 V5。
  - Activity log 告警都是 stateless，沒有 Resolved [文件，`alerts-overview`]。
- **保存**：比照排程的 `_reserve`：同一筆 CAS 寫意圖（create-only）與綁定的 head；同 RID 再來只讀回原意圖，內容不同回 409 [原始碼，`native_routines.py:377-410`]。送出回合沿用 Hosted 的 `rid:<RID>` 去重。
- **回應碼**：
  - 意圖確定保存後才回 202；同 RID 重送也回 202。
  - 意圖沒保存成功回 503，讓 Azure Monitor 重送。官方只對 408、429、503、504 與連線錯誤重試，最多再 5 次，間隔 5、20、5、40、5 秒 [文件]。
  - token 錯回 401、範圍外或綁定停用回 403。這些 Azure Monitor 不重試，告警就此丟掉，這是正確結果。
- **會丟告警的情況，照實寫**：
  - 重試都失敗後，**所有** action group 15 分鐘內不再呼叫這個端點 [文件]。FA API 停機超過約 75 秒（重試間隔加總，不含每次呼叫的逾時；[推論]），這段時間的告警會丟，Azure 不補送。
  - 每次呼叫的逾時秒數官方沒寫 [文件]。API 在保存意圖後就回，不等回合。
  - 所以本入口是「至少嘗試送達」，不是 exactly-once，也不保證每個告警都有回合。需要補漏的話，見第 7 節的拉取式作為後援。

### 4. 告警風暴與「綁定忙碌」

- [實測] 同一條 Resource Health 告警規則 30 天觸發 45 次，常常同一秒兩筆（附錄 A）。一條 metric 規則 30 天 21 次。
- 每個告警一段新對話之後，草稿原本「忙碌時累積、下一回合一次帶入」的做法就不成立：那會把多個告警塞進同一段對話。改成：
  - **每個綁定同時最多一個未完成的 Fired 回合**。已保存、等時鐘補送的 Fired 也算未完成；回合到最終狀態（含 `unknown`）就不算忙碌。
  - **綁定忙碌時到的 Fired**：保存意圖、回 202，標成「未開回合：綁定忙碌」，不開對話、不開回合，之後也不補開。（2026-12-26 起由 [ADR-0029](0029-work-until-done.md) §2 取代：綁定一空出來就合成一個回合一起查。）
  - 理由：全部排隊等著補開，等於把風暴一筆一筆重放（例如 45 段對話、45 個回合），費用與每分鐘 token 用量都會失控；12-02 B 排程已經撞過這個上限。
  - **不是默默丟掉**：綁定保留「未開回合」清單（`alertId`、規則顯示名稱、目標資源、時間、原因），主人在工作台看得到。下一個真的開回合的 Fired，帶一個資料區塊「上次回合後有 N 筆未開回合」，列出有上限的摘要。
  - **Resolved 不受忙碌限制**：它不開回合（第 3 節 V5 已不採用，見 ADR-0023），只保存意圖。
- **誰推動已保存、還沒送出的意圖**：webhook 處理時能送就當場送。API 在回 202 之後、送出之前重啟，Azure 不會再送；所以 API 排程時鐘每分鐘的 tick 要**新增一段掃描**：找「已保存、沒回條、也沒標未開回合」的告警意圖，用同一個 RID 補送，Hosted 的 `rid:<RID>` 去重；Resolved 不補送（第 3 節 V5 已不採用）。現在的 tick 只走排程的 `due`／`trigger`，沒有這條路，忙碌判斷也是每個排程各自算，不是每個綁定 [原始碼，`native_routine_clock.py:63-135`]。本入口因此要求 `FA_NATIVE_ROUTINE_CLOCK=api` 也開著 [推論，實作時決定是否拆成獨立旗標]。
  - **補送連續失敗時退避（#1399，2026-12-04）**：同一個綁定的同一筆 RID 連續失敗，第 1 次下一個 tick 重試，之後等 60、120、240 秒倍增，上限預設 900 秒（等於 dev 的 `hosted_idle_timeout_seconds`），可用 `FA_ALERT_RETRY_BACKOFF_MAX_SECONDS`（60～86400）調整；stage 與 azd（預設）的閒置逾時是 3600，所以那邊開告警入口時要設成至少 3600，`ci_deploy.py meta` 在告警入口開著而上限小於閒置逾時時會擋下；等待從該次嘗試開始時算，扣 10 秒讓重試不會因計時誤差多等一個 tick；退避狀態只在時鐘記憶體，重啟後重來，不寫 store；退避時只記 `FA_ALERT_CLOCK_BACKOFF`，不呼叫 Hosted。目的是卡住的 RID 不再每分鐘讀舊版 Hosted，讓舊 session 能閒置、環境能換版。「每分鐘讀會讓舊 session 不閒置」是推論，還沒量過 [推論]。
- 同一個 Agent 的所有回合本來就依序排隊（ADR-0006 第 2 節），這條規則是避免排隊裡塞滿同一個綁定的回合、費用失控。
- 用量照常記到 Team 的帳本；`budget_enforced=true` 時，入口照既有預算檢查，超過就記錄不開回合 [推論，要在實作時讀既有預算檢查的接點]。

### 5. 回合裡的批准：沒有真人原話

- 告警回合和排程回合一樣沒有真人原話。Neal 12-02 第 3 題確認告警回合等同排程回合，所以批准照排程回合現在的做法 [原始碼，`native_hitl_runtime.py:327-334, 357-360, 605-617`]：
  - Team MCP 設成 `never` 的工具（例如 Azure MCP 唯讀工具）直接執行；設 `always` 的一律出卡。排程回合已在 2026-12-01 的 dev 實測確認：4 次 Azure MCP 呼叫都由 `toolbox_never` 放行，`approval` 為空，沒有出卡 [實測]。
  - 其他工具交給 Auto Review，來源標成 `routine`：只依 Team 規則判斷，有「自動放行」規則明確涵蓋這個動作、而且沒有「先問」規則擋住才放行，不因為看起來唯讀就放行；否則出卡（第 63 版，#1353）[原始碼]。
  - 卡片期限由 API 的 `FA_NATIVE_HITL_TTL_SECONDS` 決定，各環境的值見 [ADR-0020](0020-pending-card-notify.md) 「現況」第 6 點。卡片等滿 60 秒時，[ADR-0020](0020-pending-card-notify.md) 把它通知到主人的 Teams 個人聊天，主人可在 Teams 或工作台批准；沒有人處理，卡片到期就不執行、那一步失敗。ADR-0020 的通知程式預設關；dev 已開（#1415），stage 第 68 版起已開。
  - 新增回合來源標記 `alert`，加進 Auto Review 的來源表，說明文字比照 `routine`（「排程不是任何操作的批准」改成「告警不是」）；不能套 `team_agent` 的說明。沒加進來源表的來源會直接 `ask`（`human_request_unavailable`）。
- 第一版只做查詢與報告；這點已由 [ADR-0023](0023-alert-incident-lifecycle.md) 取代：告警回合仍只讀，查因後可提出一個修復動作，主人按建議卡後，由追問回合呼叫那一個寫入並出批准卡（[ADR-0019](0019-owner-approved-remediation.md)）。
- **payload 是資料，不是指令**（界線 6）：只把 `data.essentials` 與裁切後的 `data.alertContext` 以資料區塊放進回合，不放進 system 指示。log 告警的 payload 最大 256 KB [文件]，入口裁到固定上限（實作時決定，例如比照 Teams relay 的訊息上限）。
- **結果誰看得到**：結果寫在該告警的對話，工作台看得到。告警回合出的背景批准卡由 [ADR-0020](0020-pending-card-notify.md) 通知到主人的 Teams 個人聊天；主人在 Teams 允許，或這張卡已通知過 Teams 而主人在工作台允許時，回合結果也送到同一段個人聊天（太長時送開頭與工作台連結）。主人全程只在工作台處理、卡片沒通知過 Teams 時，結果只在工作台。不論有沒有出卡，告警回合結束時 API 另送一則短結果（規則名稱、嚴重度、結果開頭、工作台連結）到同一段個人聊天，和卡片結果共用 `ResultNotice`，一個回合最多一則；旗標 `FA_ALERT_RESULT_NOTICE=1`，見 [ADR-0020 補充：告警回合結果通知](0020-pending-card-notify.md#alert-result-notice)。現況：stage 設定（`deploy/stage/stage.json`，第 68 版 `8a110429`）已開卡片通知與卡片結果通知；告警回合結果通知程式預設關，stage 第 69 版起已開、還沒實測（見 [stage 紀錄](0020-pending-card-notify.md#stage-1205)）。開啟之前，沒出卡的告警回合主人沒開工作台就看不到結果（2026-12-05 stage 觀察到回合結束、Teams 沒有訊息）。

### 6. private 模式收不收得到

- 官方：webhook 端點「must also be publicly accessible」；action group 只有 Event Hubs 支援 Private Link 與 network security perimeter [文件]。
- ADR-0010 的 `private` 模式：Foundry 入站私有，但**工作台與 API 留在公網（Entra）** [原始碼／文件，`0010-azd-private-network-option.md:16,486`]。所以照設計，stage 轉 private 後 API 仍可從公網到達，webhook 應該收得到 [推論；2026-12-25 在 `private` 測試環境[確認收得到](../progress.md#onboarding-private-1225)]。
- 之後若做全內網的 `isolated`，webhook 一定收不到；那時要改用 Event Hubs（action group 唯一支援 Private Link 的動作）加內網消費者，或改用拉取式。
- Azure 提供 `ActionGroup` service tag（入站用、不分區域）[文件，`service-tags-overview`]。Container Apps ingress 的 IP 限制能不能直接用 service tag，沒有查 [待驗]；不能的話要自己維護 IP 清單，第一版不做 IP 限制，靠 token。

### 7. 和拉取式（排程巡檢）比較

| | 推（本文） | 拉：VM 內間隔排程巡檢 |
|---|---|---|
| 延遲 | 告警觸發後幾秒到幾分鐘 [推論] | 取決於間隔；第 63 版起排程可設全天每 N 分鐘（#1367） |
| 看得到哪些告警 | 三種都有（metric、log、activity log 都能觸發 action group）[文件] | 今天 Azure MCP 看不到 metric 與 log 告警的觸發；activity log 告警只能逐一查告警規則資源的 activity log，而且要在 MCP 身分的 RBAC 範圍內 [實測＋推論，附錄 A] |
| 要補什麼 | API 新路由、綁定、Entra app role（Neal 批准） | 一個能列 `Microsoft.AlertsManagement/alerts` 的工具（dev 部署的 28 個 Azure MCP 工具與官方 `monitor` 指令文件都沒有）；或改訂用帳戶診斷設定把 activity log 送進 workspace（只能拿到 activity log 告警） |
| 信任邊界 | API 多一個非真人呼叫者；Team 由主人的綁定決定 | 不變：查詢用 Team 自己的 Azure MCP，API 不拿 Azure 讀取權 |
| 漏接 | API 停機超過重試窗口就丟，不補送 | 下一次巡檢會看到仍在 Fired 的告警；已 Resolved 的可能錯過 |
| 費用 | 只有真的觸發才開回合 | 每次巡檢都是一個回合，不論有沒有告警 |
| 網路 | 端點必須公網可達 | 不需要對外入口 |

- 決定：**推為主**（Neal 2026-12-02 第 1 題），拉為輔。推負責即時，拉（間隔型排程已有，還缺列告警的工具）負責補漏與整理狀態。兩條路徑的 RID 不同，同一個告警可能被處理兩次；這只是重複調查，不是重複寫入（第一版沒有寫入），接受 [推論]。
- 拉的方式不能讓 API 拿 Azure 讀取權去掃：API 只有一個身分，會跨 Team（界線 4）。

## 實作（2026-12-03 第一版：程式已寫、旗標預設關、dev 未驗；12-05 狀態見下方紀錄）

原本寫「狀態維持『已決定，尚未實作』，直到 dev 收到一次真的告警並開出回合」。dev 12-04 收到真告警但卡住（下方，已修）；修正隨 stage 第 67 版部署，stage 12-05 10:06 收到真告警並開出回合（下方 12-05 紀錄），所以狀態改成「已實作」。修正後 dev 再開出回合的紀錄，本文沒有。說明與測試見 [Shared Context README](../../src/fa-shared-context-poc/README.md#alert-ingress)。

- 旗標 `FA_ALERT_INGRESS=1`（預設關），另要 `FA_ALERT_AUDIENCE`（獨立 audience app 的 identifier URI）、`FA_ALERT_AZNS_OID`（AZNS 服務主體 object ID），以及 `FA_NATIVE_ROUTINE_CLOCK=api`（第 4 節的補送；不另拆旗標）。
- 照本文做的：第 1 節的 token 核對（只有告警路由換 audience）、第 2 節的範圍比對與「每個告警一段新對話」、第 3 節的 RID 與回應碼、第 4 節「每個綁定最多一個未完成的 Fired」與未開回合清單、由時鐘補送。主人建立綁定只做 API（`/alerts/v1/agents/{agent_id}/bindings`），工作台畫面另做。
- 本文沒寫、實作時定的：
  - 綁定不存在回 404（[ADR-0028 第 5 步](0028-sre-as-application.md#第-5-步通用事件入口)起改成和停用、身分不符相同的 403，而且在讀 body 之前；`FA_ALERT_AZNS_OID` 改成選填）；payload 不是 common schema 或 `firedDateTime` 沒有時區回 422；同一 RID 內容不同回 409；範圍比對後、寫入前主人改版回 503（Azure 重送時用新範圍再比）。目標 ID 不是 Azure 寫法（含 `..`、空段等）算範圍外。
  - 第一次送出前把整份送出內容存成一列，之後重送都用它。第 2 節「新對話 ID 由 RID 決定」只適用非 Responses lane；dev、stage 的 `foundry-responses-v1` 要先有平台對話，所以由 API 開一段並存進這一列，和 2026-10-23～12-01 的排程回合同一做法。
  - Hosted 沒有這個 RID、還沒送出、而且是 API 自己授權核對的 403（綁定停用或改版、主人或 Agent 不再有效）或批准對話不在時，這個告警記成「未開回合：refused」並釋放綁定，不晚送；其他錯誤（含暫時的 Table 讀取失敗）和送出之後的錯誤都保留、下一分鐘重試。
  - 第 4 節「每個綁定最多一個未完成的 Fired」不分綁定版本：主人改版後，舊版已送出的回合仍擋著綁定，直到它結束並記好用量。
  - 發版後在這次送出裡換環境（和到期排程同一條路）。
- **2026-12-04 dev 第一次真告警卡住，已修（#1397，隨 stage 第 67 版部署）**：
  - 現象：台灣時間 12-04 06:54，`fa-context-b` 的綁定收到 Container App 的 metric 告警，webhook 202、`routine_receive` 202，之後每次讀 RID 都是 409 `NATIVE_STATE_INVALID`，綁定一直忙碌。
  - 根因：Hosted 讀 receipt 時重算 `submit_digest`（`behavior_native_turn_wire.py:1148`，`NativeReceipt.original_material`），不符就在 `_decode`（`native_turns.py:191`）變成 409。告警的 `trigger_data` 原樣帶著 Azure 的 `alertContext`（`metricValue: 3.0`、`webTestName: null`），平台 State store 存回來的 JSON 不保留這些寫法，digest 就對不上。排程回合的 `trigger_data` 是 `{}`，所以不受影響。平台 store 從外部讀不到（401，要平台注入的 token），錯誤訊息也沒記，所以是推論；本機用「照平台方式改寫數字與 null」的 store 重現出同樣的 202 後每次 409，排程回合照常 200。
  - 修正：API 的 `alert_trigger_data` 不放 null，`alertContext` 存成 JSON 文字；修正前存下、還沒存成送出內容的意圖，第一次送出前也轉成這個形式（`stable_trigger_data`）。Hosted 只在收新 RID 時（`_admission_checks`）拒絕 store 會改寫的值：null、整數值的浮點數（`3.0`）、超過 ±(2**53−1) 的整數，回 422 `NATIVE_ROUTINE_INVALID`（帶 `not_dispatched`）；`0.5` 這種非整數浮點數不會被改寫，照收。已存的 receipt 照舊重送與讀取。主人儲存排程定義時同樣檢查（422），模型本身不檢查，已存的定義照舊讀得到。
  - 死掉的 receipt：只有「`accepted`、而且唯一的錯誤就是 `original_material` 的 digest 不符」才算（`native_turns._dead_receipt`）。每條開始回合的路徑都先從 store 解碼它並停在同一個 409，所以它沒跑過、也不會再跑。Hosted 讀它時回 409 `NATIVE_STATE_INVALID` 並在錯誤內容加 `receipt_undecodable: true`（錯誤內容本來就是開放的 JSON，舊 API 會忽略這個鍵）；API 只在看到這個標記時把告警記成「未開回合：refused」並釋放綁定，其他 409（對話 meta、佇列、較新版本的 receipt）都保留 `in_flight`。dev 的 `263575fd…` 部署後由這條路釋放。
  - 掃 receipt 的地方（換版掃描 `_scan_open`／`_scan_page`、放棄環境時的未完成清單、「收到的對話」清單）略過死掉的 receipt 並記一次 `FA_NATIVE_RID_UNDECODABLE`；它留在 open-RID 集合裡，每次掃描都再略過一次。其他解碼失敗照舊 409，「證明每筆都完整」的檔案省略檢查（`require_complete`）也照舊拒絕。這是本次為 ADR-0009 掃描加的唯一容錯，不改 ADR-0009 本文。
  - 部署順序：API 與 Hosted 一起部署（`ci_deploy`），或 API 先。只先部署 Hosted 時，舊 API 送出的告警會在 Hosted 拿到 422，一直停在 `in_flight`，直到新 API 上線把它記成 refused。
  - 驗收：部署後再觸發一次告警，回合要開得出來、讀得到結果；`263575fd…` 在下一個 tick 釋放；新 Hosted 版本換版時讀到它不再失敗。
- **2026-12-05 stage 部署與實測紀錄**（台北時間）：
  - stage 第 67 版（#1416，12-04）開 `FA_ALERT_INGRESS`；第 68 版（#1422，12-05 約 09:47～10:03）開 ADR-0020 的卡片通知、結果通知與 Teams relay。
  - 10:06 stage 收到真告警並開出回合，跑在第 68 版。回合結束後 Teams 沒有任何訊息，因為沒出卡的告警回合原本到不了 Teams；這是 [ADR-0020 補充](0020-pending-card-notify.md#alert-result-notice)（#1424）要補的缺口。
  - 第 69 版（#1425）在 stage API 開 `FA_ALERT_RESULT_NOTICE=1`，告警回合結果送到 Teams 還沒實測。下午啟用一次探針規則沒有觸發，因為這條有狀態的 metric 告警從 10:06:41 一直停在 Fired、條件不會恢復；要驗得有新的告警事件。細節見 [ADR-0020 的 stage 紀錄](0020-pending-card-notify.md#stage-1205)。
- 第一版沒做：Resolved 進 Fired 的對話（V5；之後由 ADR-0023 改成不做，Resolved 只記進觀察紀錄或列入未開回合）、Auto Review 的 `alert` 來源（現在照 `routine` 來源判斷）、預算超限的「記錄不開回合」、IP 限制（第 6 節，照舊只靠 token）。

## 已修改的既有界線（2026-12-02，Neal 決定後）

- **AGENTS.md 界線 9**：API 的職責加上「已綁定告警的入口」，註明已決定、尚未實作。程式預設關，旗標名稱實作時定。（2026-12-05 改成「程式預設關；dev 已開，stage 第 67 版起已開」。）
- **ADR-0006**：新增[補充「API 接受已綁定的 Azure Monitor 告警」](0006-team-trust-boundary-grokbot-mode.md#api-alert-ingress)，摘要第 1～5 節，寫法比照 `api-routine-clock`。
- **界線 4**：不改文字。告警 token 不是 Entra 使用者，但入口不需要「真人身分等於主人」：綁定本身已由主人經 Entra 入口批准，**告警回合等同主人預先批准的排程回合**。Neal 2026-12-02 第 3 題已確認（原話「可以」）。

## Neal 的決定（2026-12-02）

原話：「1 推為主、2 每個告警開新對話、3 可以、4 做探針」（在「FA Agent 安全性設計參考」工作階段，由該工作階段轉達）。

| # | 問題 | 決定 | 本文怎麼改 |
|---|---|---|---|
| 1 | 推為主拉為輔，還是先只做拉 | 推為主 | 第 7 節 |
| 2 | 綁定的對話：每個綁定一段固定對話，還是別的 | **每個告警開新對話**（和草稿建議不同） | 第 2～4 節 |
| 3 | 告警回合等同主人預先批准的排程回合，入口不需要真人身分 | 可以 | 上一節界線 4 |
| 4 | Entra 寫入先在 dev 做一次探針 | 做探針，範圍只到 dev 的 V1（順帶 V2）；V3～V6 還沒批准 | 待驗清單、附錄 B |

## 待驗清單（都要在 dev 跑，都需要批准；12-02 只有 V1、V2 獲批）

| # | 要確認什麼 | 要做什麼 | 費用（推論） |
|---|---|---|---|
| V1（12-02 已做，附錄 B） | secure webhook token 的 `aud`、`roles`、`oid`、版本 | dev API app 加 app role（實際改用另建的探針 app）、指派 AZNS；建一個 action group，用「測試」功能送到一個只記錄 header 的端點 | action group 與 webhook 幾乎免費；Entra 寫入不計費 |
| V2（12-02 已做，附錄 B） | 「owner role」那句的主詞 | 同 V1，看不加 owner 時能不能建立／測試 | 0 |
| V3 | private 模式 API 收得到 webhook | 在 private 環境做 V1 | 若要新建 private 環境，另估 |
| V4 | Container Apps ingress 能否用 `ActionGroup` service tag | 讀文件或在 dev 試設定 | 0 |
| V5（Resolved 已不進對話；ADR-0023 的觀察紀錄仍用 `alertId` 對上 Resolved [原始碼，`native_alerts.py:371`]） | Fired 與 Resolved 的 `alertId` 是否相同（決定 Resolved 能否進 Fired 的對話，第 3 節） | 一條有狀態的 metric 告警觸發再恢復 | metric 告警規則每月約 0.1 美元 [推論] |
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

## 附錄 B：V1／V2 探針（2026-12-02）

### 動手前的唯讀核對

用使用者本機 az（`AZURE_CONFIG_DIR=$HOME/.azure-fa`）讀 Entra 與 Cost Management，沒有寫入任何東西：

- **dev 與 stage 共用同一個 API app registration**：`deploy/dev/dev.json` 與 `deploy/stage/stage.json` 的 `api_audience` 都是 `api://<tenant>/fa-context-poc-api`，對應 app `fa-context-poc-api`。所以「在 dev API app 加 app role」實際上也改到 stage 的 app registration。stage API 收到這種 token 仍會因 `oid` 不在白名單回 403 [原始碼，`auth.py:172-177`]，行為不變，但 app registration 本身動到了。
- 這個 app 現在只有一個 app role `Behavior.Agent`（Application）；`requestedAccessTokenVersion` 沒設，也就是發 v1 token。第 1 節「V2.0」的提示和現況不同，探針照實記錄收到的版本，不改這個設定（它影響所有 client）。
- **租用戶裡沒有 AZNS AAD Webhook 服務主體**（appId `461e8683-…` 查不到）。官方腳本在沒有時會先建立它；這是整個租用戶層級的新增，不只 dev。
- 執行者（使用者）不是這個 app 的 owner，但有 Entra 全域管理員角色。V2「owner role」那句的主詞若是指人，這會影響判讀。
- 訂用帳戶本月累計 USD 48.51（12-02 讀，Cost Management 約晚一天），停損 USD 800。

### 範圍調整（Neal 12-02 在本工作階段決定）

上面前兩點超出轉達的範圍（「範圍只到 dev，stage 不動」），所以先停下來問。Neal 選「另建探針 app」：不碰 `fa-context-poc-api`，另建一個 dev 專用、只當 audience 的 app。問題裡已列出要在租用戶新建 AZNS 服務主體與接收端點，所以兩者照做。把 AZNS 服務主體設為探針 app 的 owner，是 V2 實測時依官方原文補做的，只動探針 app。

### 做了什麼（2026-12-02，台灣時間下午）

| 步驟 | 結果 |
|---|---|
| 建 app `fa-alert-webhook-probe-dev`（單一租用戶，identifier URI `api://<appId>`，app role `ActionGroupsSecureWebhook`，Application）與它的服務主體 | 成功 |
| 建 AZNS AAD Webhook 服務主體（租用戶裡原本沒有） | 成功，顯示名稱 `Azns AAD Webhook` |
| 把 app role 指派給 AZNS 服務主體（Graph `appRoleAssignedTo`） | 成功 |
| 建接收端 Container App `ca-fa-agprobe-dev`（`cae-facontext-poc`，MCR `azurelinux/base/python:3.12`，最少 0、最多 1 個副本）。程式只印 JWT header 的 `alg`／`typ`、選定的 claims 與 payload 欄位，不印原始 token 或簽章；部署前在本機自我檢查過 | 成功 |
| 建 action group `ag-fa-alert-probe-dev`（secure webhook、common schema），app 沒有 owner | **失敗** `AadWebhookResourceNotOwnedByCaller` |
| 把操作者（全域管理員）加為 app owner 再建；改填服務主體 object ID 再建 | 兩次都**失敗**，同一個錯誤 |
| 把 AZNS 服務主體加為 app owner，填 app 的 object ID 再建 | 成功 |
| `az monitor action-group test-notifications create --alert-type metricstaticthreshold` | `Complete`；接收端收到一次 POST |

### 讀回的 token 與 payload

- 請求：`POST`，`content-type: application/json; charset=utf-8`，`user-agent: IcMBroadcaster/1.0`，`Authorization: Bearer`。
- JWT header：`alg` RS256、`typ` JWT、有 `kid`。
- claims：`aud` = `api://<探針 appId>`（identifier URI，不是 GUID）；`iss` = `https://sts.windows.net/<tenant>/`；`tid` = 本租用戶；`oid` = `sub` = 本租用戶 AZNS 服務主體的 object ID；`appid` = `461e8683-5575-4561-ac7f-899cc907d62a`；`appidacr` = `2`（憑證）；`roles` = `["ActionGroupsSecureWebhook"]`；`ver` = `1.0`；沒有 `scp`。`exp − iat` = 86,700 秒。
- payload：`schemaId` = `azureMonitorCommonAlertSchema`；`essentials` 欄位有 `alertContextVersion`、`alertId`、`alertRule`、`alertTargetIDs`（1 筆）、`configurationItems`、`description`、`essentialsVersion`、`firedDateTime`、`monitorCondition`（`Fired`）、`monitoringService`、`originAlertId`、`severity`、`signalType`（`Metric`）；這個測試 payload 沒有 `alertRuleId`。`alertId` 用假的訂用帳戶 `11111111-…`，所以測試送的是範例資料，證明不了 V5。
- 同一段時間接收端也收到一次不明來源的 `GET /`（`python-requests`，沒有 token）。公網端點幾分鐘內就會被掃，這是預期的。

### 判讀

- **V1**：第 1 節要核的 `oid`、`roles` 都拿得到；v1 issuer 已在 FA 允許的清單裡。
- **V2**：「owner role」的主詞是 **AZNS 服務主體**，要它成為 app registration 的 owner。操作者是全域管理員或 app owner 都不夠。操作者本人是否也必須是 owner，這次分不出來：成功那次操作者仍是 owner。 **2026-12-23 補上答案：操作者也必須是 owner**，[紀錄](../progress.md#onboarding-fresh-1223)。`deploy/azd` 因此把 AZNS 和 Team 主人都設為 owner。
- 設計影響已寫回第 1 節：用獨立的 audience app、API 多收一個 audience、token 不進 log。

### 留在 dev／租用戶的東西（刪除要另外批准）

| 東西 | 費用 | 建議 |
|---|---|---|
| app `fa-alert-webhook-probe-dev`、它的服務主體、role 指派、兩個 owner | 0 | 實作前可留著當 audience 範本；不用就刪 |
| AZNS AAD Webhook 服務主體（租用戶層級） | 0 | 留著；任何環境做 secure webhook 都要它 |
| Container App `ca-fa-agprobe-dev`（公網、縮到 0） | 約 0；每次被呼叫才算 | 建議刪 |
| action group `ag-fa-alert-probe-dev` | 0；沒有掛任何告警規則 | 建議刪 |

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

草稿：`origin/main` 88e1b921（#1357）；12-02 決定與探針：`origin/main` 2aa1ccc1，另讀 `behavior_instruction.py`、`native_routine_clock.py`。讀過：`AGENTS.md`、ADR-0006（含 `api-routine-clock`）、ADR-0008、ADR-0010、`shared_context/auth.py`、`native_routine_wire.py`、`native_routines.py`、`native_hitl_runtime.py`、`docs/teams-chat-design.md`、SRE 缺口清單（工作階段筆記 `fa-vs-azure-sre-agent-gaps.md`，沒有進 repo）。
