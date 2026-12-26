# 在 Microsoft Teams 和 FA Agent 對話：設計

> 狀態：**設計，主線是 N2**。Neal 2026-10-10 決定「先不改 ADR-0006，以 N2 為主，N1 當比較組」，並說「Teams Bot 這部分可以繼續往下走」。本文不是部署、雲端寫入、租戶設定或 Git 發布的批准。修訂日期 2026-10-10（台灣時間），repo 基準 `origin/main` `a5672bfb`。
>
> 範圍：使用者在 Teams 裡直接和自己的 FA Agent 聊天，Teams 是**對話入口**，和工作台並存。這和 [connector 設計](connector-design.md) 不同；那份是 Agent 把 Teams 當工具（Work IQ MCP）去讀寫訊息。
>
> 標示：**已實測**＝10-10 在 dev 用 echo 探針親眼看到；**官方文件**＝Microsoft 或 xAI 的官方頁；**推論**＝由前兩者推出，還沒實測。

## 一句話結論

用 Foundry 官方的「發布到 Teams」，但發布的不是 FA Agent 本身，而是一個很小的轉送 agent（下稱 relay）。relay 收到每則 Teams 訊息後，用自己的身分呼叫 FA API；FA API 核對發話人是 Team 主人、用 Teams 的 `ActivityId` 算出 RID 去重，照 ADR-0006 在那個 FA Agent 自己的 VM 上跑回合，再把最後的回覆文字交回 relay，由平台送回 Teams。

為什麼選它：bot 資源、Teams app、第一次登入卡和長回合的「Please wait…」都由平台處理，每個 Agent 上線只要一鍵發布，FA 只多維護一個不叫模型的小 image 和一條 API 路由；ADR-0006 的入口核對、去重、每 Agent 一台 VM、用量入帳全都不變（推論，依下面的實測）。自建 Azure Bot 指向 FA API（上一版推薦的路徑 b）改成備案：只有客戶堅持所有入站都經自己的 Front Door／WAF，或一定要串流、主動送訊時才用。

echo 探針證明了（已實測 10-10）：官方發布路徑在 dev 能用；容器每則訊息都拿得到發話人的 Entra oid（header `x-agent-user-id`）和每則唯一的 `metadata.ActivityId`；長到 120 秒的回覆也送得到，而且每則訊息只進容器一次。它也證明了兩個限制：容器拿不到任何使用者 token，而且平台是「每個 Teams 對話一台 VM」，不是每個 Agent 一台。這兩點就是 N1 不能直接用、N2 要經 FA API 的原因。

## 原則

本設計只用下面的取捨，原文照錄。FA 自建的每一塊都寫出它補的是哪個官方缺口。

- 「請以"足以防止資料損失、重送、與明顯錯誤"的最小機制為原則，在完成布署前，不得套用商業/軍規式的流程、指標、證據層級或繁瑣的gate。」（Neal）
- 「不要比 grokbot 嚴格。」（Neal，10-01）
- SDK-first／Hosted 原生優先（`AGENTS.md` 第 1 條、ADR-0006 實作原則）。

Neal 10-10 已決定、本文照做的事：

- 主線 N2，N1 只當比較組；ADR-0006 不改。
- 上線摩擦要低、維護要少，優先用官方原生支援。
- 批准照 Grok：真人互動回合的批准一直等使用者（PR #751、#753 已實作，內部上限 24 小時）；背景回合 600 秒。
- 接受 relay 這條信任邊（10-10，原文「同意，照預設接受」）：FA API 信任設定裡的 relay agent 身分轉來的平台 `x-agent-user-id`（Entra oid），再由 FA API 比對它等於 Team 主人的 oid。細節見「信任：多出來的一條邊」。

## 三個做法比較

| 項目 | N1：官方發布 FA Agent 本身 | **N2：官方發布 relay（主線）** | 自建 Azure Bot → FA API（備案） |
|---|---|---|---|
| 誰跑回合 | 被發布的 agent，每個 Teams 對話一台 VM（已實測） | FA Agent 自己的 VM，經 FA API（推論，T2 實測）；relay 每個 Teams 對話一台小 VM，不叫模型 | FA Agent 自己的 VM，經 FA API |
| 和 ADR-0006 | 不合：繞過入口核對、去重、每 Agent 一台 VM、交付與入帳 | 合；多一條信任邊（見「信任」） | 合 |
| 上線步驟 | 一鍵發布 | 每個 Agent 一鍵發布一個 relay；使用者第一次點一次登入卡 | 建 Bot、寫 manifest、上傳 Teams app、設 messaging endpoint |
| FA 要維護 | 在 VM 裡重做主人核對、去重、入帳，等於第二套入口 | 一個小 image＋一條 API 路由＋一張對照列 | Teams 通道程式、簽章驗證、對話位址表、交付紀錄、主動送訊、批准卡 |
| 客戶 VNet | 入口在 Foundry 公開邊緣，只放 Microsoft 來源 IP | 同 N1 | 入口在 FA API，可經客戶 Front Door＋WAF＋Private Link |
| 去重鍵 | `metadata.ActivityId`，要自己做 | RID＝hash(relay 身分, `ActivityId`)，沿用 Hosted `rid:<RID>` | RID＝hash(bot, conversation, `activity.id`) |
| 發話人身分 | `x-agent-user-id`＝oid（已實測），沒有 token | 同 N1，由 FA API 比對 Team 主人 | Bot Connector 簽章裡的 `from.aadObjectId`（官方文件） |
| 長回合 | 平台顯示「Please wait…」，120 秒已實測 | 同 N1；超過 relay 的等待上限改回固定文字 | 先回 200，回合結束後主動送一則（官方文件） |
| 串流、卡片 | 不支援串流與 citation（官方文件） | 同 N1 | Teams 串流與 Adaptive Card 都能用（官方文件） |

N1 的比較資料就是 echo 探針本身（它就是被直接發布的 agent），不另外把 FA Agent 直接發布。

## echo 探針量到什麼

探針是一次性的 Hosted agent，只實作 Responses、從不叫模型，回報的 id 都只寫 sha256 前 12 碼。程式未進 repo，放在 `connector-p0-recon` worktree 的 `probes/teams-publish-echo/main.py`（`azure-ai-agentserver-responses==2.2.0`、`azure-ai-agentserver-core==2.2.0`）。以下全部是 2026-10-10 在 dev（`cog-fasample-memory-demo`／`faexample`）**已實測**。

| # | 量到的事 |
|---|---|
| 1 | 探針 #1 `teams-publish-echo`：照官方 REST 文件自己建 bot（`msaAppId`＝agent 的 `instance_identity.client_id`、SingleTenant、endpoint `https://<acct>.services.ai.azure.com/api/projects/<proj>/agents/<agent>/endpoint/protocols/activityProtocol`、開 Teams 頻道），再用 Microsoft 365 publish API 以 `publishScope: Shared` 發布。Teams 訊息全部被默默丟掉：沒建 Hosted session、沒有容器 log、App Insights 沒有 request；Bot Service 的 Teams 頻道只有早上兩筆「There was an error sending this message to your bot.」，之後的訊息什麼都沒有。 |
| 2 | 探針 #2 `teams-publish-echo2`（同一個 image）用 Foundry 入口網站一鍵發布（「Just you」）。Foundry 自動建了 bot `teams-publish-echo-example`（S1、SingleTenant、app id 一樣是 agent 的 instance identity），endpoint 是 `.../agents/teams-publish-echo2/endpoint/protocols/activityprotocol?api-version=2025-11-15-preview`。其他 bot 屬性和 #1 相同（沒有 OAuth connection 設定、同 tenant、串流關、schema 1.3）。**#2 能用。** 差別只在 endpoint 有沒有 `api-version`；「少了 `api-version` 造成默默丟訊息」是推論，還沒用改 #1 的方式證明。 |
| 3 | 第一則訊息：平台先顯示「Please wait while I process your request」，接著出「User Sign-in」卡；使用者（admin@contoso）登入一次後，原訊息照常送進容器並得到回覆。 |
| 4 | 同一個 Teams 對話落在同一個 Hosted session（同一台 VM）、同一個 `conversation` id，請求計數 1→2。`/foundry_new_preview` 由平台處理（回「Conversation reset…」，不進容器）；下一則訊息換新 session，也換新 `conversation`。所以官方路徑是**每個 Teams 對話（每個 caller）一台 VM**。 |
| 5 | 每個請求都帶 `x-agent-user-id`，值是發話人的 Entra **object id（oid）**：sha256(oid) 前 12 碼相符；同一個人從 Teams 和直接打 API 得到同一個值。沒有 `x-ms-user-identity`。容器收不到 Authorization、token、cookie 類 header，metadata 也沒有像 JWT 的值，所以 relay 沒有 OBO 可用的 token。 |
| 6 | Request body 欄位：`agent_reference`、`background`、`context_management`、`conversation`、`include`、`input`、`metadata`、`model`、`store`、`stream`。metadata 有 `ActivityId`（每則 Teams 訊息都不同，可當 RID／去重鍵）、`ActivityProtocolConversationId`，以及 `x-ms-telemetry-*`。沒有用 `previous_response_id`，用的是 `conversation`。 |
| 7 | 長回覆：`sleep 20`／`60`／`120` 都送到。Teams 顯示「Please wait…」加進度條和 Stop 鍵，最後換成答案。`arrivals` 顯示每則訊息正好一個容器請求（HTTP 200，492 ms／20.4 s／60.4 s／120.4 s），沒有重試或重送。沒有串流。Stop 沒有測。 |
| 8 | 發布後 agent endpoint 的協定是 activity＋responses，`authorization_schemes` 是 Entra＋BotServiceRbac。BotServiceRbac 要求 caller 在 tenant 內、而且對 project 有 Foundry 權限（admin@contoso 有 Foundry User）。 |
| 9 | 留在 dev 的資源（Neal 同意保留，沒有刪）：agent `teams-publish-echo`、`teams-publish-echo2`；bot `teams-publish-echo-example-bot`（F0）、`teams-publish-echo-example`（S1；Teams 是標準頻道，不計訊息費）；兩個只有 admin@contoso 看得到的 Teams app。 |

## N2 設計

### 資料形狀

```text
TeamsRelay                     # 部署設定，每個 FA Agent 一筆，不存 Table
  relay_agent      Foundry 上 relay agent 的名稱
  relay_oid        relay agent 的 instance identity；FA API 只收這個身分的呼叫
  agent_id         這個 relay 接的 FA Agent
                   # Team 和主人 oid 從 Agent 的 Team 登記讀，不另填

RelayTurn                      # relay → FA API；同一則訊息每次內容都一樣，可以重打
  activity_id      Activity 版：activity.id；Responses 版：body metadata.ActivityId
  chat_id          Activity 版：activity.conversation.id；Responses 版：body conversation（平台的 conversation id）
  user_oid         header x-agent-user-id（Activity 版從 SDK 的 get_request_context().user_id 讀）
  text             這則訊息的文字

RID（不存）  tr-<sha256(relay_oid | chat_id | activity_id)[:40]>   # 43 字元，符合 sc/models.py 的 ID_PATTERN

TeamsChat                      # 一個平台 conversation 每一代一列，只建一次，不改不刪
  key              tc-<sha256(relay_oid | chat_id)[:40]>；reset 過的對話是 tc-<sha256(relay_oid | chat_id | 最新的 reset RID)[:40]>
  conversation_id  FA 的 CID

TeamsChatReset                 # 和 TeamsChat 同一個 Team partition，另一列；只用 ETag CAS 改，不刪（TA1，決定 4）
  key              tn-<sha256(relay_oid | chat_id)[:40]>
  resets           這段對話的 /foundry_new_preview 訊息 RID，最多 8 筆，最新的在最後

RelayReset                     # relay → FA API，POST /teams-relay/v1/resets（TA1）
  activity_id、chat_id、user_oid

TeamsPending                   # 和 TeamsChat 同一個 Team partition，另一列；建立後只用 ETag CAS 改，不刪
  key              tp-<sha256(relay_oid | agent_id | 主人 oid)[:40]>
  pending          最多 8 筆 {rid, to, at}：Teams 還沒拿到回覆的回合（見「補上先前的回覆」）

relay 請求的 header  X-FA-Relay-Ack: 1   # 只在一對一對話；這個 relay 會 ack；/turns、/decisions 沒有它就不記錄、不附加

RelayReply                     # FA API → relay
  state    done | running | needs_approval | busy | refused | failed
  text     顯示在 Teams 的文字；done 是回合最後的回覆，其他是固定文字；最終狀態可附上先前的回覆；卡片已經說完時是空的（2026-12-25，ADR-0020 補充）
  confirm  選填：這段文字帶到的已記錄 RID，relay 收到後 ack
  not_dispatched  選填 true：這次輪詢什麼都沒收下（running＋「還在跑」文字）；relay 不把它算成收到。讀不到回條證明不了先前的輪詢沒被收下，所以從不叫人重傳；舊 relay 忽略這個欄位

RelayAck                       # relay → FA API，POST /teams-relay/v1/acks
  chat_id、user_oid、request_ids（＝confirm）
```

為什麼這樣最少：

- RID 由對話和 `ActivityId` 算出，同一則訊息不管重打幾次都是同一個 RID（不同對話的同一個 `ActivityId` 是不同回合），不需要新的去重表。唯一的去重仍是既有的 Hosted `rid:<RID>` 建立或讀回（`sc/native_turns.py`，同 RID 不同內容回 409 `NATIVE_RID_CONFLICT`）。
- `TeamsChat` 存在只因為 FA 的 CID 是第一個回合時由平台建立（`sc/behavior_native_responses_api.py` 的 `submit_native_turn`，`conversation_id` 為空時呼叫 `create_conversation`），而平台的 conversation id 不是 FA 的 ID 格式，需要一筆對照。
- 和上一版相比刪掉了 `TeamsDelivery`、Teams 簽章驗證和主動送訊：回覆放在同一個 HTTP 回應裡，由平台送到 Teams，FA 不碰 Teams 的送訊 API，所以沒有「同一則回覆送兩次」的問題。例外（[ADR-0020](adr/0020-pending-card-notify.md)，程式預設關、dev 未驗）：API 身分呼叫 relay 的 `invocations` 時，relay 在主人的個人聊天主動送一則訊息，內容只能是固定格式的背景批准卡通知，或 API 組好的背景回合結果。結果那一種要等 ADR-0020 第六、七片才會有人送。

`chat_id` 選平台的 `conversation` 而不是 `ActivityProtocolConversationId`：使用者打 `/foundry_new_preview` 時平台會換新 conversation（已實測），用它當 key，FA 也跟著開新對話，畫面上說「Conversation reset」而 FA 還接著舊對話的錯位就不會發生（推論）。這是預設，Neal 可改（決定第 4 項）。

**Activity 版（TA1，2026-12-02）。** 原生 Activity 的 relay 沒有平台的 `conversation`，也沒有 `x-agent-conversation-id` header（E1，[計畫 Appendix A](teams-activity-relay-plan.md#appendix-a-prototype-evidence)），`chat_id` 只能取 `activity.conversation.id`。`/foundry_new_preview` 會以文字進 relay，Teams 的對話 id 不變（E1）。Neal 12-02 決定維持決定 4：relay 認出這個指令文字（去頭尾空白後全文相同），打 `POST /teams-relay/v1/resets`；API 在 `TeamsChatReset` 記下這則訊息的 RID，之後這段對話的 `TeamsChat` key 換成含最新 reset RID 的新 key，所以下一則訊息開新的 FA 對話，舊對話留在工作台。`TeamsChat` 每一列仍只建一次、形狀不變；reset 時還在跑的舊回合之後的輪詢不補寫 `TeamsChat`，免得把新的一代綁回舊對話（代價見 [Shared Context README](../src/fa-shared-context-poc/README.md#teams-relay)「開新對話」）。Activity 版是另一個 relay agent，relay oid 不同，所以 dev 上既有的 Teams 對話換到它時各自從新的 FA 對話開始一次，舊 relay 的對話照舊。

### 每則訊息的流程

```mermaid
sequenceDiagram
    actor U as Team 主人（Teams）
    participant P as Foundry 發布（Bot Service＋Activity 橋接）
    participant R as relay（每個 Teams 對話一台小 VM，不叫模型）
    participant A as FA API
    participant V as FA Agent VM（ADR-0006，每 Agent 一台）
    U->>P: 傳訊息
    P->>R: message activity（x-agent-user-id、activity.id、conversation.id）
    R-->>U: 正在輸入（馬上一次，之後 SDK 每 3 秒續送）；個人聊天改開串流，顯示「助理正在處理這則訊息。」
    loop 約每 3 秒，直到 done、needs_approval、busy、refused 或 280 秒
        R->>A: POST relay 路由（relay 身分的 token＋RelayTurn）
        A->>A: 核 relay 身分；user_oid 等於主人；算 RID；讀 TeamsChat
        A->>V: 第一次：既有 submit_native_turn；之後只讀原回條
        A-->>R: RelayReply
    end
    R->>P: send_activity（RelayReply.text；個人聊天以 streamType final 關掉串流），經 Bot Connector 送進同一段對話
    P-->>U: 回覆
```

上圖是 Activity 版（TA1）。舊的 Responses 版（`fa-teams-relay-a`，TA1 驗收後由 Neal 決定是否取消發布）收的是平台的 Responses 請求，等 110 秒，回覆放在同一個 HTTP 回應裡，畫面顯示「Please wait…」。Activity 版的 inbound 請求約 25 秒就被呼叫端關掉，handler 照樣跑完，回覆另經 Bot Connector 送出（E1），所以長回合的回覆會自己出現；每則訊息只送一則最終回覆（E1 沒看到 Teams 重送同一個 `activity.id`，relay 不另做程序內去重）。

規則：

1. **relay 只轉送。** 它讀 header 和 metadata、組 `RelayTurn`，用 relay agent 自己的 instance identity 取 FA API 的 token。這和 FA Agent 今天經 API 薄轉送讀寫 Team 資料用的是同一種 agent token（ADR-0006 第 3 節）。relay 不存任何東西、不叫模型；它只用 SDK 的 `send_activity` 回覆收到的這則訊息，不另外呼叫 Teams API。唯一的例外是上面 ADR-0020 的主動送訊（`continue_conversation`，只收 API 身分的 `invocations`，程式預設關、dev 未驗）。
2. **API 先核 relay 身分。** token 的 oid 不在 `TeamsRelay` 設定裡就回 403，不送回合。
3. **再核主人。** 平台沒帶 `x-agent-user-id` 時 relay 自己回同一句固定文字，不呼叫 API。`user_oid` 缺少或不等於這個 Agent 的 Team 主人 oid：回 `refused`，文字固定「這個助理只回應它的主人。」，不送回合、不記錄。沒有匿名或「預設主人」的退路。
4. **RID 去重。** API 用 `tr-` RID 呼叫既有的 `submit_native_turn`；RID 已存在就只讀原回條，絕不開第二個回合；同一則訊息的兩個請求同時第一次送出時，後到的那個會因為已帶上剛寫的 CID 被 Hosted 回 409，API 改讀原回條回它的狀態。relay 的輪詢、平台可能的重送、relay VM 重啟後重打，都落在同一個 RID。
5. **對話對照。** 有 `TeamsChat` 就帶它的 CID；沒有就以新對話送出，回合被接下後建立 `TeamsChat`（只建一次）。如果在兩者之間當掉，同一則訊息重打時從原回條讀出 CID 補寫；若使用者先傳了另一則新訊息，那則等前一則被收下後沿用它的 CID 並補寫 `TeamsChat`（規則 7），不會分成兩段；只有補寫本身也失敗、或前一則的記號已過期時，才可能另開一個 FA 對話，不掉資料也不重送，舊對話留在工作台。
6. **互動回合。** Teams 來的回合算真人互動回合，批准照 #751 一直等使用者。
7. **忙碌。** 同一個 Agent 的回合照既有排他佇列排隊，排著就是 `running`。Responses 對話一次只跑一則，前一則還沒結束時，Hosted 會拒收人送的新回合；所以 API 送出前先讀這段對話的 slot：被這個 session 還沒結束的回合占著時，這則先不送、回 `running`（`not_dispatched`），relay 照常輪詢，前一則一結束就送出，兩則都會回覆、順序不變（Neal 2026-12-02「要，改成排隊」，TA1 Lane 8）。前一則是主人的、還沒送進平台時，API 先替它補送（同一個 RID），免得沒人推它而一直卡著；別的 session 留下的持有者照 Hosted 規則直接接單排隊。等到 relay 的等待上限還沒輪到時，因為沒有任何一次確認收下，Teams 顯示「暫時無法確認助理有沒有收到；請先到工作台查看，再決定要不要重傳。」。前一則在等主人處理（批准卡、提問、Connect）時不會自己結束，所以這則不送出，馬上回 `needs_approval`：「這則還沒送出，請先處理下面的事，再傳一次。在那之前，助理的其他工作（包括告警）都會等著。」，接著是前一則自己會顯示的東西：個人聊天是同一張批准卡（目的、原因、內容和按鈕）或提問卡，打字「允許 代碼」「拒絕 代碼」照收；群組與頻道是原本的文字；Connect 卡，以及代碼只在自己的通知裡、而那則通知沒送到這段聊天的卡，請主人到工作台（2026-12-25 起，[ADR-0020 補充](adr/0020-pending-card-notify.md#held-card)；之前是一長段文字，要主人打代碼）。告警與排程回合出了批准卡會自己做完，不算在等主人，這則照一般排隊。在等主人的回合屬於另一段對話時，這則會送出、排在它後面；個人聊天收下這則時就說助理在等主人處理另一個對話的事，並附上那張卡，這時狀態行到此結束；之後照常輪詢，280 秒內這則的回覆自己送到，過了就說這則還沒開始做、回覆會附在下一則訊息的回覆前面（2026-12-26 起，同一段補充）。Hosted 收下一則要幾秒（dev 2026-12-02 量到約 3 秒），而且先寫回條、後換 slot，這段時間對話還記著更早那一則，所以 API 也記下這段聊天「最新一則要送出的訊息」（`tq-` 列，ETag CAS，每次重設後各自一列）：前一則還沒有回條，或有回條但 slot 還沒換成它時，這則一樣先不送；前一則還沒有回條時，它的 relay 輪詢最多每 10 秒更新一次時間，記號超過 150 秒沒更新就不再擋（relay 停了；一次輪詢本身超過 150 秒的極端情況仍可能插隊而被拒收）。前一則送出時被 4xx 拒絕，或這則回了上面那句「這則還沒送出」，記號都會清掉，下一則不用白等。全新聊天的第一則已被收下、但還沒寫進 TeamsChat 時，第二則沿用並補寫它的對話，不會分成兩段。三則以上幾乎同時送時，第一則之後的幾則誰先輪詢誰先送，不保證照送出順序。個人聊天的最終回覆會取代該則的狀態行，留在狀態行原本的位置；兩則在 relay 冷啟動時同時到達（dev 2026-12-03 量到相隔 6 ms），第二則的狀態行可能先貼出，畫面上兩則回覆的上下順序就和送出順序相反，但送達順序和回條的回合順序仍正確（Neal 2026-12-03「算通過，記下限制」，TA1 Lane 8）。前一則排在版本切換前留下的回合後面時，slot 一時不會換成它，這則最多多等 150 秒才送出，之後照 Hosted 規則排在它後面。仍會回 `busy`「助理還在做前一件事，這則沒有執行。請稍後再傳一次。」的：前面那一則不是從這段 Teams 聊天送的（工作台、排程），而且剛好在讀完和送出之間占走 slot，或上述記號已過期的極端情況；不自動重送。
8. **回覆。** `done` 時 `text` 是回合最後的回覆文字。Teams 傳來的檔案或圖片，relay 仍回「這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。」。送出的方向可以帶圖：API 開 `FA_TEAMS_RELAY_IMAGES=1` 時，這則訊息自己的回合交付了截圖，`done` 回覆另列 `images`；relay 先送文字，再向 `/teams-relay/v1/images` 取圖，在個人聊天每張單獨一則送出（必要時縮成 JPEG），送不出去時補一行「這則回覆有 N 張圖片，請到工作台查看。」（[ADR-0021](adr/0021-teams-reply-images.md)，預設關，未在 Teams 實測）。

### 長回合、批准、停止

- **等待上限（預設，Neal 可改）。** Activity 版 relay 最多等 280 秒：E1 量到 relay session 在呼叫端關掉請求後約 317 秒停，回覆最晚要在收到訊息後約 342 秒內送出，Neal 2026-12-02 接受約 280 秒。等待期間 Teams 顯示「正在輸入」；個人聊天改顯示一行「助理正在處理這則訊息。」，是串流的 informative 更新（SDK 看到串流就停掉輸入中提示），最終回覆以 `streamType: final` 關掉同一個串流、取代它（排在等主人的回合後面時，由先送出的那張卡的說明關掉，見規則 7）；Teams 拒收這個 final 時，同一段文字改用一般訊息再送一次（官方上限 10 分鐘，遠大於 280 秒；[Stream agent messages](https://learn.microsoft.com/en-us/microsoftteams/platform/bots/streaming-ux)）。2026-12-25 起回覆可以只有卡片，這時由第一張 Teams 收下的卡片關掉串流（離線測試，還沒在 Teams 看過）。串流由 relay 自己送 `streamInfo` activity，不用 SDK 的 `StreamingResponse`：後者在使用者按停止（403 `ContentStreamNotAllowed`）時吞掉錯誤、不送最終回覆，relay 會誤以為送到而 ack。群組、頻道、Copilot 視窗與直接呼叫（`expectReplies`）不開串流。relay session 在回合中途沒了時，沒有人能關掉那個串流：狀態行會留到 10 分鐘上限，之後 Teams 自己改成「此回應已停止」；回覆照下一項附在下一則訊息裡（dev 2026-12-02 TA1 Lane 6）。以下是舊的 Responses 版：relay 最多等 110 秒（已實測 120 秒仍送得到）。超過時顯示 API 最後一次回的 `running` 文字並結束這次請求：會記錄先前回覆的 API 回「助理還在做；做完後，回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。」（排在等主人的回合後面時，說這則還沒開始做，見規則 7），較舊的 API 回「助理還在做，做完的結果會在工作台。」（relay 自己不另外承諾）。回 `not_dispatched` 的輪詢不算收到。如果這段時間 API 從沒回過 2xx（一直 5xx 或連不上；`not_dispatched` 不算收到），或回了 4xx，改回「暫時無法確認助理有沒有收到；請先到工作台查看，再決定要不要重傳。」，不自動重送。回合本身照常跑完。N2 沒有主動送訊，所以結果不會自己出現在 Teams；它會附在下一則訊息的回覆裡（見下一項）。背景卡例外：在 Teams 允許背景卡，或通知過 Teams 的背景卡在工作台被允許時，結果改走 [ADR-0020](adr/0020-pending-card-notify.md) 第 3 節送到個人聊天，不寫 `TeamsPending`。不寫 `TeamsPending` 隨第五片、結果送出隨第六、七片上線，上線後都預設關。T2 會用 echo 探針量平台真正的上限，再決定要不要拉長。
- **補上先前的回覆（2026-10-14，總協調依 Neal「使用者幾乎感覺不到；不掉、不重送、不拒絕」決定，CODE／offline，未部署）。** 不用新的 Teams API 或憑證，relay 仍不存東西：
  - **只對會 ack 的 relay，只在一對一對話。** relay 只在一對一對話（Activity 版：`conversation.conversation_type` 為 `personal`；Copilot 視窗的一對一在線上是 `groupChat`，所以沒有補上。Responses 版：`metadata.ActivityProtocolConversationId` 以 `a:` 開頭，Microsoft 範例中 Teams 個人對話的格式；群組與頻道是 `19:…@thread…`，其他值或沒有都算不是）的 `/turns` 和 `/decisions` 帶 header `X-FA-Relay-Ack: 1`（用 header 不用 body 欄位：API 的 body 嚴格，舊 API 會拒絕新欄位，但會忽略不認得的 header）。沒有這個 header 時 API 不記錄、不附加，回覆和補上功能之前完全一樣。
  - **記錄。** API 回某個回合 `running`（或等批准）時，把它的 RID 記在 `TeamsPending`（依記錄順序，最多 8 筆；滿了丟最舊的一筆，它仍在工作台；上限調低後讀到較長的舊列也一樣只留最新的幾筆，不拒絕；記錄或上次附上已超過 24 小時的也丟掉，已經太舊，例如 relay 退回舊版一段時間後再升級時留下的紀錄。退版不到 24 小時又升級時，舊紀錄仍可能附上一次，這是刻意接受的取捨：寧可多附一次，不掉）。這是和 `TeamsChat` 分開的一列，`TeamsChat` 的內容永遠不變。記錄只用 ETag CAS，不碰回合本身，RID 與原回條照邊界 7 不變。記錄寫不進去時只記 log，這則照常回覆；`running` 時改回「助理還在做，做完的結果會在工作台。」，不承諾下一則。
  - **附上。** 主人經同一個 relay 傳的下一則訊息（含「允許／拒絕 代碼」，也含 `/foundry_new_preview` 之後的新對話）回最終狀態時，API 依記錄順序讀這些回合：完成的附上原回覆；`unknown` 附「（這一則沒有完成，請到工作台查看。）」；排隊被拒（`busy_refused`）附「（當時助理在忙，這一則沒有執行；需要的話請再傳一次。）」；還在跑的留著。格式是「先前的回覆：」（2026-12-26 前寫「先前的回覆（剛完成）：」）、每則以「「原訊息前 30 字」」開頭、`——`，最後是這則自己的回覆；每一段之間空一行，因為 Teams 會把只隔一個換行的兩行接成一行（dev 2026-12-25）。這則訊息也逾時（只回 `running`）時什麼都不附，全部留到再下一則。多出來的讀取有上限：`running` 輪詢不多讀；最終回覆（每則訊息一次，回應遺失重打才再一次）最多讀 8 筆紀錄（300 秒內已交給別則的跳過），每筆一次回條讀取，加上已結束的回覆內容或等待中的卡片。
  - **等批准的先前訊息。** 已記錄的回合後來停在批准卡（或提問、Connect 卡）時，每個最終回覆都在「先前的訊息還在等你處理：」下附上它的批准文字（含「允許／拒絕 代碼」）。這段不列入 `confirm`，所以處理之前每次都會出現，處理完、回合結束後再照常附上它的回覆。
  - **順序。** 一般回覆是先前的回覆在前、這則在後。批准指令的結果和要求批准的回覆放最前面，`——` 之後才是先前的回覆，代碼不會被擠到下面；因前一則在等主人而沒送出的那則（規則 7）除外，先前的回覆排在前面，讓「下面的事」緊接著卡片（2026-12-25 起）；代碼查不到、重複、已處理、過期這類固定回答原樣回，不附任何東西。
  - **長度。** 合計以 UTF-16 計不超過 24,000 bytes（保守預設：Teams 官方公布最低的上限是 incoming webhook 的 28 KB，bot 訊息的上限各處說法不一）。單則太長就截斷並附「……（太長，完整內容在工作台）」；放不下的留到下一則，並加一句「還有更早的回覆，會附在你下一則訊息的回覆裡，也可以到工作台查看。」。
  - **通常只附一次。** 附上的 RID 先以 CAS 標成交給這則訊息，回覆帶 `confirm`；relay 收到最終回覆後打 `POST /teams-relay/v1/acks`（Responses 版在交給平台之前，Activity 版在 `send_activity` 成功之後；送不出就不 ack，紀錄留著），API 才刪掉這些紀錄。交給某則訊息的 RID 300 秒內不會再交給別則（relay 最多等 280 秒），所以兩則訊息同時結束也不會各附一次；同一則訊息因回應遺失重打，拿到同樣內容。
  - **交付未知就保留（刻意的取捨）。** N2 拿不到 Teams 的送達回條，最接近的證明是「relay 已收到這個最終回覆」。ack 沒送到（逾時、5xx、relay 在最後一刻放棄）時紀錄不刪，300 秒後下一則訊息會再附一次：寧可罕見地重複，也不遺失。relay 交給平台之後平台沒送到 Teams 的風險，和今天每一則一般回覆相同。
  - **界線。** 紀錄在這個 Agent 的 Team partition，key 是 relay 身分＋Agent＋主人 oid；只有核對過是主人之後才記錄、附上或清除，別的 relay 或非主人既看不到也清不掉。v1 只有主人和助理的一對一對話（群組與頻道不在 v1），所以跨對話附上只會出現在主人自己的對話裡；程式上 relay 也只在一對一對話帶 ack header，群組或頻道的訊息不記錄也不附上。之後若支援群組，要先改回以對話為範圍。真實個人對話的 `a:` 前綴還沒在 dev 讀回；若不符，只是補上功能不作用、回覆照舊。
  - **新舊版本混用。** 任一邊先部署都可以：新 relay 配舊 API 時舊 API 忽略 header，照舊回覆，逾時文字也是舊 API 自己的；新 API 配舊 relay 時沒有 header，什麼都不記錄。退回舊 API 時 `TeamsChat` 沒變，舊 API 照常讀；`TeamsPending` 只是被忽略。
  - 程式與測試見 [Shared Context README](../src/fa-shared-context-poc/README.md#teams-relay)「補上先前的回覆」。
- **批准（Neal 2026-10-11 核准「方案 B」：在 Teams 用固定文字指令批准，指令不進模型）。** API 看到這個 RID 在等批准時回 `needs_approval`，批准卡的文字對每張開著的卡附一個 6 位代碼（sha256(pending_id) 取十進位後六碼）：「這一步需要你批准（工具名）。允許請回覆「允許 123456」，拒絕請回覆「拒絕 123456」；也可以到工作台處理。」2026-12-25 起個人聊天只出一張批准卡，不送這段文字，也不寫代碼（[ADR-0020 補充](adr/0020-pending-card-notify.md#one-card)）；打字指令照樣收。
  - relay 轉成回合前，先用 `^(允許|拒絕)\s+([0-9]{6})$` 全文比對去頭尾空白後的訊息；符合就改打 `POST /teams-relay/v1/decisions`（body：`chat_id`、`activity_id`、`user_oid`、`choice`＝`allow_once`／`deny`、`code`），不符合（含「允許他吧」）照常當一般訊息。
  - API 用和回合路由相同的 relay 身分白名單與主人核對，從 TeamsChat 找出 CID，在該 Agent 的批准卡中以代碼比對（含已決定的卡，所以重送讀得到結果）；卡要屬於這個 CID，或（會 ack 的 relay）屬於 `TeamsPending` 記著的回合，所以附在別的對話裡的代碼在顯示它的地方也能用，`/foundry_new_preview` 後第一則就打代碼也一樣。背景卡（`wait` 為 `background`）改用另一條規則：只認 [ADR-0020](adr/0020-pending-card-notify.md) 的通知已由這個 relay 送出、而且附了代碼的卡（`CardNotice` 為 `sent`、`shown`），不看 CID 也不看 `TeamsPending`；不符合就回「這一步需要你批准，請到工作台處理。」。這條規則隨 ADR-0020 第五片上線，預設關，關的時候照本段舊規則。沒有符合的卡（包括這段對話沒有 CID、也沒有記著的回合）回「找不到對應的批准卡，可能已經處理過或過期了。還在等你批准的，請到工作台看。」，但個人聊天裡按的是先前對話的舊卡、而且那一步已經不等了，就說它後來怎麼了（2026-12-25 起，[補充](adr/0020-pending-card-notify.md#held-card)）；多於一張「分不出是哪一張批准卡，請到工作台處理。」；剛好一張就以主人身分送既有的 `NativeHitlDecision`。這條路由只收批准，沒有規則變更、提問回答或 Connect 決定。
  - 冪等：同一個選擇再送，讀回已存的決定並回同一個成功結果（工作台的「依規則允許」也算允許）；相反選擇說出當時的決定，例如「你之前已經拒絕這一步了，這次的「允許」沒有生效。還需要的話，請在這裡寫出要做什麼。」，個人聊天裡另一則訊息或另一張卡送同一個選擇時也說，但工作台先決定、Teams 還沒拿到那個回合的回覆時，第一則同樣選擇的訊息和在 Teams 決定的一樣接下去（告警與排程的批准卡除外，結果另外送；2026-12-25 起，[ADR-0020 補充](adr/0020-pending-card-notify.md#held-card)）；已過期回「這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。」；還沒過期、回合先結束而關掉的回「這張卡已經關閉，這一步沒有執行。還需要的話，請在這裡寫出要做什麼。」（2026-12-26 起）；規則已放行而開始執行回「這張卡已經處理過了。」。
  - 每則 Teams 訊息有自己的決定 ID（含 chat_id、activity_id 與當下規則版本），relay 輪詢沿用同一個 ID；輪詢期間主人改了規則時換成新規則版本的 ID，仍只寫同一個選擇；同一個 ID 遇到回應未知只讀原紀錄，不重送。決定寫入時被別的寫入搶先（412 `BEHAVIOR_CONFLICT`，含規則剛換版後的第二次）而卡片仍在等，回「這次沒有送成，請再試一次。」；Neal 再打一次或再按一次是新的明確決定，用新的 ID。
  - 成功後回原回合的狀態（`running`／`done`／`failed`，沿用既有文字）；拒絕也一樣，等到上限回合還在跑時，`running` 的文字前面加「已拒絕，這一步沒有執行。」（2026-12-26 起，[ADR-0020 補充](adr/0020-pending-card-notify.md#deny-result)；以前拒絕時回合還在跑，就立刻回這一句結案）。背景卡的拒絕仍只回這一句。回覆只說這張卡後來怎麼了時（例如背景卡的這一句），按鈕按下的卡片直接寫上它，不另外送訊息（[ADR-0020 補充](adr/0020-pending-card-notify.md#plain-texts)）。relay 約每 3 秒重送同一個 body，直到最終狀態或既有的等待上限（Activity 版 280 秒；舊 Responses 版 110 秒），沿用既有的「還在跑」／「暫時無法確認」文字，沒有第二套等待規則。
  - 排程提案（routine）卡（Neal 2026-12-15 決定開放）：回覆用白話列出排程，例如「這一步需要你批准（排程：每天 18:43（Asia/Taipei）執行：…）」，代碼和按鈕和一般互動卡相同；2026-12-24 起個人聊天改在卡片上寫目的、原因、排程和內容（[ADR-0020 補充](adr/0020-pending-card-notify.md#readable-steps)）。允許時 API 在記錄決定的同一次寫入裡，經工作台 `/decisions` 用的同一個 `RoutineProposalDecisions` 寫入卡上的排程定義：兩筆一起成功或都不寫，所以決定被搶先（例如工作台先拒絕）、卡片過期或回合結束時不會留下排程；定義的 ID 由卡決定，relay 重送讀回同一份，不寫第二份。拒絕直接記錄、不寫定義。排程提案功能關閉時回「這個環境還沒開放從對話建立排程；沒有建立排程，也沒有記錄決定。」（log `FA_TEAMS_RELAY_ROUTINE_REFUSED code=NATIVE_ROUTINE_PROPOSALS_DISABLED`）。排程每一輪結束後，結果會送到個人聊天，助理回報沒有新消息的那一輪除外（[ADR-0020](adr/0020-pending-card-notify.md#routine-result-notice)），最後一段寫怎麼停用。主人在個人聊天打「停用排程」會收到一張卡，每份生效中的排程一個核取方塊，勾選後按「停用勾選的排程」；「停用所有排程」是同一張卡、預先全部勾選，按下就是確認；結果直接寫在那張卡上，不另外送訊息（Neal 2026-12-24）。只停卡片列出的那個版本，列出後新增或改過的不動；一張卡只收一次送出，要停其他的就再傳一次「停用排程」。只認整句，由 API 在 `/turns` 和 `/routines` 直接處理，不進模型；勾選卡 dev 未驗。不能在這裡啟用、修改或刪除排程。停用原本要輸入代碼，那一版 dev 2026-12-23 走通（[紀錄](progress.md#routine-teams-dev-1223)）。排程、告警、轉交回合出的工具批准卡（背景卡）不是排程提案卡：原本不在下面信任邊的範圍內（但程式沒有依 `wait` 擋，見 ADR-0020 第 3 節）；第五片之後限通知已在這個 relay 完整顯示過的卡（上面的找卡規則），預設關、dev 未驗。提問從 2026-12-11 起在回覆裡顯示問題與選項，個人聊天可打字回答（ADR-0020 `unattended-question` 一節）；2026-12-25 起個人聊天改成一張卡，每個選項一個按鈕，按鈕可能看不全時才編號，打編號也只在這時算回答，選項的完整文字永遠優先（[補充](adr/0020-pending-card-notify.md#one-card)）；Connect 卡「助理要用的服務還沒連線。請到工作台完成連線，結果也會在那裡。」維持只能在工作台。回合照 #751 一直等主人。
  - Adaptive Card 已探測，被平台擋下：2026-10-11 在 dev，只回 activity 的 hosted agent 一直沒進 Running（"Agent ... is not in Running state yet"），所以 v1 不在 Teams 出卡。這是舊 Responses relay 的結果。Activity relay（TA1）從 2026-12-04 起，對 [ADR-0020](adr/0020-pending-card-notify.md) 的背景卡通知另送每張卡一則附「允許」「拒絕」按鈕的 Adaptive Card；按下送出和打字完全相同的 `/decisions` body（ADR-0020 第 3 節「按鈕」）。dev 未驗。
- **停止。** v1 不支援。Teams 的 Stop 鍵會不會觸發 relay 的 `cancellation_signal` 還沒測（已實測時沒按）。T2 用 echo 探針 `sleep 60` 按一次 Stop（不花模型錢）；如果會觸發，之後一個小切片把它接到既有的 `/work-policy/v1/responses-turns/cancel`，帶同一個 RID。

### 信任：多出來的一條邊

ADR-0006 第 1 節是「入口確認一次下指令的是團隊主人本人」，今天靠的是工作台送來的真人委派 token。N2 的入口換成：relay 的 agent token，加上平台放在 header 裡的發話人 oid。FA API 自己看不到真人的 token。

為什麼可以接受（推論）：

- `x-agent-user-id` 由平台依登入者的 token 設定；同一個人從 Teams 和直接打 API 得到同一個值（已實測）。官方 runtime contract 說閘道只轉 `x-client-*`、追蹤類和內容協商 header（官方文件），所以呼叫者自己塞的 `x-agent-user-id` 進不了容器。例外見下面的「不變條件」。
- relay 的程式是 FA 自己的，image 固定 digest，和 FA Agent 一樣由部署線發布。
- FA API 只收設定裡那個 relay 身分的呼叫，而且一個 relay 只能代表它對應的那一個 Agent。
- 直接呼叫 relay endpoint 的人，`x-agent-user-id` 就是他自己的 oid，不是主人就被規則 3 擋下。
- 批准決定也走這條邊（Neal 2026-10-11 核准）：Teams 面沒有 `Behavior.Approve` 委派 token，relay 身分加上 API 核對過等於主人的平台 oid，代替那張 token。範圍：互動回合批准卡的 allow_once／deny；Neal 2026-12-03 決定再加背景回合的工具批准卡，限 [ADR-0020](adr/0020-pending-card-notify.md) 的通知已在這個 relay 完整顯示過的卡（ADR-0020 第五片，程式預設關、dev 未驗）。兩種卡都仍只有 allow_once／deny，仍只經 `POST /teams-relay/v1/decisions`，且 `FA_TEAMS_RELAY_ENABLED=1`、relay 身分在白名單；Neal 2026-12-15 再加互動回合的排程提案卡（允許時排程定義和決定同一次寫入，和工作台同一套檢查）；規則變更與 Connect 決定仍只能在工作台（提問從 2026-12-11 起可在個人聊天回答，見上面）。驗證方式不變；就批准決定來說，擴大的只是適用的卡，不經批准卡的寫入見下一點。
- 停用排程也走這條邊（Neal 2026-12-22 同意做，12-24 改成勾選卡）：relay 身分因此多了一種不經批准卡的寫入，由 `/turns` 列出、`POST /teams-relay/v1/routines` 一次停用最多 20 份（舊訊息裡的「停用排程 代碼」仍經 `/turns` 停用那一份）；它若被盜用，對方能看到主人生效中的排程（時間與指令的開頭和結尾）並停掉它們，但不能藉這個指令建立、啟用、修改或刪除排程，也不能執行工具。

已知風險：官方 contract 要求把 `x-agent-user-id` 當成不透明的值（官方文件，ADR-0007 第 225 行已記），「它等於 Entra oid」只是 10-10 的實測。平台若改格式，比對會失敗，結果是 Teams 一律回「只回應主人」，而不是放錯人進來。備案是第一次使用時在工作台把這個值和主人配對一次，等平台真的改格式時再加。Neal 10-10 已接受這條邊（原文「同意，照預設接受」）。

不變條件（2026-12-02 補）：上面「呼叫者塞的 header 進不了容器」有一個例外。依官方文件（protocol 2.0.0，未在 FA 的 relay 上實測），持有 `Microsoft.CognitiveServices/accounts/AIServices/agents/endpoints/UserIdentityImpersonation/action` 的身分可以帶 `x-ms-user-identity` 指定代表哪位使用者，平台會把那位使用者當成 `x-agent-user-id` 交給容器；沒有這個權限時平台回 403（https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/multiplex-session-users ）。所以任何身分都不在 relay agent 或包含它的範圍（project、account、resource group、subscription）取得這個權限，否則持有者可以冒充 Team 主人。同一頁說內建角色不含它，要自訂角色才能授予。

2026-12-02 用 `az role definition list --custom-role-only true` 讀回 dev 與 stage 共用訂用帳戶的 6 個自訂角色，actions 與 dataActions 都沒有任何 `Microsoft.CognitiveServices` 項目。這只證明這個訂用帳戶目前沒有自訂角色能授予它，沒有讀 role assignment，也沒有任何機制強制這條規則；之後新增自訂角色時要再查一次。

## 容易踩的坑

| 坑 | 依據 | 做法 |
|---|---|---|
| 自己用 REST 建 bot 時，endpoint 少了 `?api-version=2025-11-15-preview`，Teams 訊息會默默消失 | 已實測現象；原因是推論 | 用入口網站一鍵發布。要用 REST 時，照抄一鍵發布產生的 endpoint，不照官方 REST 範例 |
| 第一次使用會出「User Sign-in」卡 | 已實測 | 上線說明告訴使用者點一次；原訊息登入後會照常回覆 |
| `/foundry_new_preview` 由平台處理，不進容器 | 已實測（echo 探針；經 relay 的實測見 [progress](progress.md#teams-relay-observed-1011)） | FA 用平台 conversation 當對話 key，自然跟著開新對話 |
| 沒有串流、沒有 citation；長回合只顯示「Please wait…」 | 已實測；官方文件 | 回最後一則完整回覆；超過等待上限改回固定文字 |
| relay 每個 Teams 對話一台 VM | 已實測 | relay 用 0.5 vCPU／1 GiB、閒置 300 秒；不叫模型，只花 VM 時間（推論：依 ADR-0006 的 2 vCPU／4 GiB 約 US$0.25／小時換算，約 US$0.06／小時） |
| 一鍵發布自動建 S1 的 bot | 已實測 | Teams 是標準頻道，不計訊息費 |
| 「Just you」（BotServiceRbac）要 caller 對 project 有 Foundry 權限 | 已實測；官方文件 | v1 只有 Neal 一位主人，沒問題；多位主人時見決定第 3 項 |
| `x-agent-user-id` 官方說不透明 | 官方文件 | 比對失敗一律拒絕（見「信任」） |

## 客戶 VNet 部署

10-10 先研究、交給 Neal 的結論；Neal 已說入站經 Bot Service → Azure Front Door WAF → Private Link → 客戶 VNet 可以接受，並說「等結果出來再一起看」。本節不是實測。

- **bot 一定有公開入口。** 這是 Teams 的硬性要求（官方文件）。差別只在入口落在哪裡。
- **N1、N2 的入口是 Foundry 的公開邊緣。** 開 `enable_m365_public_endpoint` 後，Activity 路由只放 Bot Service／M365 的來源 IP，客戶 VNet 不需要任何入站（官方文件：https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/publish-copilot-virtual-network ）。
- **自建 bot 的入口是 FA API。** Bot Service → Front Door Premium＋WAF → Private Link → Container Apps 是官方支援的組合（官方文件：https://learn.microsoft.com/en-us/azure/frontdoor/private-link 、https://learn.microsoft.com/en-us/azure/container-apps/how-to-integrate-with-azure-front-door ）。
- **Front Door 不能擋在官方發布前面。** Front Door 的 Private Link 不支援 Foundry 當 origin（官方文件），而且 Foundry 會檢查 Bot Service 的來源 IP（推論）。
- **Foundry 的 VNet 注入只能在建立帳戶時設定**（官方文件：https://learn.microsoft.com/azure/foundry/how-to/virtual-networks#limitations ）。目前 dev 帳戶改不了。
- **Teams connector（經 toolbox 的 Work IQ）只需要出站。** 客戶防火牆要放行例如 `workiq.svc.cloud.microsoft`、`api.githubcopilot.com`、`login.microsoftonline.com`（官方文件：https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/work-iq ）。兩份官方頁對 Work IQ 是否支援網路隔離的說法不一致，要實測。

對決策的意思：客戶若接受「Foundry 有一條只放 Microsoft 來源 IP 的公開路由」，N2 不需要客戶開任何入站；客戶若堅持所有入站都經自己的 Front Door／WAF，就只能用自建 bot。

待實測：Work IQ 在網路隔離下能不能用、token 更新要連哪些位址；使用者所在網路能不能完成同意；bot 關掉 public access 後 Teams 頻道還通不通；WAF 會不會誤擋 bot 的驗證 header。

## 實作切片

每片一個 PR，由小到大。開發 PR 照 `AGENTS.md`：兩軸 review 清零、GitHub CLEAN 後由該工作階段合併；stage 一律走 release PR 由 Neal 決定。

**T1，relay 與 API 路由（程式，旗標預設關）。**

- 檔案：新目錄 `src/fa-teams-relay/`（`main.py` 用 `ResponsesAgentServerHost` 加一個 handler 做輪詢；`Dockerfile`；完整釘版的 `requirements.txt`，沿用 echo 探針已核過的 `azure-ai-agentserver-*` 2.2.0；測試）。API 新模組（例如 `sc/native_teams_relay.py`，不 import 舊的 `sc/teams_*.py`）加一條路由，旗標 `FA_TEAMS_RELAY_ENABLED` 預設關，`TeamsRelay` 用一個 env 設定。回合沿用 `submit_native_turn` 和既有的原回條讀取；`TeamsChat` 用既有的只建一次寫入。
- 驗證：targeted pytest 測主人拿到回覆文字；非主人拿到固定文字且沒有回合；同一個 `ActivityId` 打兩次只有一個回合；不在設定裡的身分回 403；`TeamsChat` 只建一次；`running`、`needs_approval`、`busy` 的文字。relay 用 Starlette `TestClient` 打真的 ASGI app，FA API 用假 server。
- 要 Neal 批准的：無雲端寫入。commit、push 照當次批准。
- 實作（2026-10-10，CODE/offline，未部署）：`src/fa-teams-relay/`、`sc/native_teams_relay.py`（設定 `FA_TEAMS_RELAY_AGENTS`）；多一個狀態 `failed`（回合 `unknown`），見 [Shared Context README](../src/fa-shared-context-poc/README.md#teams-relay)。

**T2，dev 上線與實測。**

- 雲端與租戶寫入（每一項都要 Neal 批准）：ACR build relay image；在 dev 建 relay agent；用入口網站一鍵發布「Just you」給 dev 測試 Agent（會自動建 S1 bot 和一個只有 admin@contoso 看得到的 Teams app）；部署 dev API，打開旗標、設定 relay 對照。
- 實測：一般回覆；同一個 activity 重送只有一個回合（直接打 relay 的 Responses endpoint，自帶同一個 `metadata.ActivityId`）；非主人拿到固定文字；超過 110 秒的回合拿到「還在跑」，工作台有結果；需要批准的回合拿到工作台指引，批准後工作台完成；Teams Stop 會不會觸發 `cancellation_signal`（echo 探針，不花模型錢）。可選：把 bot #1 的 endpoint 補上 `api-version`，證明坑 1 的原因（也是雲端寫入）。
- 費用：relay 的 VM 時間加 FA Agent 回合的模型費，算在 dev USD600 內。

**T3，stage release。**

- 開 release PR（改 `deploy/stage/release.json`），附 T2 的 dev 測試報告；Neal 決定是否合併。合併後替 `fa-stage-a` 發布 relay，也是租戶寫入，要 Neal 批准。

之後再說、不排進 v1 的：Stop 對接、更長的等待、群組與頻道、Teams 內批准卡。「把上一輪結果補在下一則回覆」已在 2026-10-14 做成程式（見「補上先前的回覆」），未部署。

## Grok Bot 對照

Grok Bot 沒有官方的 Teams 聊天入口，Teams 只以 connector 出現；最接近的範本是它的 Slack Team Bot（官方文件：https://docs.x.ai/grok-bot/team-bots 、https://docs.x.ai/grok-bot/security 、https://docs.x.ai/grok-bot/approvals-security-and-privacy 、https://docs.x.ai/grok-bot/chat-and-collaboration ，總協調 10-10 讀）。N2 對齊的部分：

- 一個 Team Bot 對一個 app、有自己的名字 → 每個 FA Agent 一個 relay、一個 Teams app。
- 私訊每則都回，一個私訊是一個對話 → v1 只做一對一，一個平台 conversation 是一個 FA 對話。
- 沒連結或不在 team 的人只收到私下說明 → 非主人收到一則固定文字，不報錯。
- 對話中發起的批准一直等，背景工作約 10 分鐘過期 → 照 #751。
- 預設方案沒有企業式治理 → v1 不加。

不如 Grok 的地方：Grok 在聊天裡點卡批准、有「Stop now」；N2 v1 的批准改回覆「允許／拒絕 代碼」，提問、Connect 卡和 Stop 仍回工作台。原因是官方發布路徑不支援卡片與串流，這是 N2 換取「零自建通道」的代價。（這是 v1 的情形；現在個人聊天的批准和提問都能按卡片，Connect 卡和 Stop 仍回工作台。）

## 自建 bot 備案

上一版推薦的路徑 b 保留為備案：Azure Bot（身分用 API 的 UAMI，不建 secret）把 messaging endpoint 指到 FA API，API 驗 Bot Connector 簽章、核 `from.aadObjectId`、從 `activity.id` 算 RID，回合結束後主動送回覆。它需要 Teams 通道程式、對話位址表和交付紀錄；Teams 15 秒沒回會重送（官方文件：https://learn.microsoft.com/en-us/microsoftteams/platform/bots/bot-concepts ），主動送訊要自己存 `serviceUrl`（官方文件：https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/conversations/send-proactive-messages ）。

2026-09-17 的「FA Personal POC」從未端到端，程式綁在已退役的 v1.2 模型（`docs/progress.md` 09-17、09-20 段）。這批程式與部署範本已在 2026-10-30 刪除。真的走備案時，從 git 歷史（`e8d974f0`）取 `infra/teams/personal-bot.bicep`、`deploy/teams/manifest.template.json` 和 `shared_context/teams_identity.py` 裡的簽章核對值當範本，不重用 `teams_*.py` 的執行碼。

## Neal 要決定的事

每項都附預設；Neal 不回，就照預設做。

relay 信任邊已由 Neal 10-10 決定，不在此列（見「原則」）。

1. **等待上限與逾時文字。** 預設 280 秒（Activity 版，Neal 2026-12-02 接受；舊 Responses 版 110 秒），超過回「助理還在做；做完後，回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。」（排在等主人的回合後面時，見規則 7），完成的結果附在下一則訊息的回覆裡（2026-10-14 程式，未部署）。T2 量到平台上限後可拉長。
2. **Teams 裡的批准。** 已決定（Neal 2026-10-11）：回文字加 6 位代碼，回覆「允許 代碼」／「拒絕 代碼」批准（見「長回合、批准、停止」）。之後若平台支援卡片，再改成卡片。（個人聊天已改成按卡片，見 [ADR-0020 補充](adr/0020-pending-card-notify.md#one-card)。）
3. **發布範圍。** 預設 v1 用「Just you」，只有主人本人能用，主人要有 project 的 Foundry 權限。有第二位主人時改「People in your organization」：要 M365 admin 核准一次，誰能叫由 FA API 的主人核對決定。
4. **對話邊界。** 預設以平台 conversation 當 FA 對話，`/foundry_new_preview` 就是開新對話。另一個做法是以 `ActivityProtocolConversationId` 當 key，同一個 Teams chat 永遠是同一個 FA 對話。
5. **一個 relay 對一個 Agent。** 預設照 Grok，每個 Agent 一個 relay、一個 Teams app；不做一個 bot 分派多個 Agent。
6. **echo 探針的 dev 資源。** 預設保留到 T2 做完（Stop 與坑 1 還要用），之後再請 Neal 決定刪不刪。
7. **09-17 的舊 Teams 程式。** 預設新路徑不引用；刪除另開 issue，等 N2 上 stage 後一次刪。

## 不確定與待實測

- 少了 `api-version` 是不是探針 #1 默默丟訊息的原因：推論，T2 可選驗證。
- 平台對單則訊息最久等多少秒：只量到 120 秒。
- Teams 的 Stop 鍵會不會觸發 `cancellation_signal`：沒測。
- 平台會不會重送同一個 activity：10-10 沒看到重送；重送時是否帶同一個 `ActivityId` 沒有官方說法，設計已用 RID 吸收。
- `x-agent-user-id` 等於 oid 是實測，不是官方保證。
- 客戶 VNet 一節的待實測項。

## Verified against

- 程式基準：`origin/main` `a5672bfb`；本文是設計，沒有改程式。
- 已讀程式：`sc/behavior_native_responses_api.py` 的 `PREFIX`（`/work-policy/v1/responses-turns`）與 `submit_native_turn`；`sc/behavior_native_turn_wire.py` 的 `NativeAgentReceive`；`sc/behavior_native_turn_api.py` 的 `NATIVE_RID_CONFLICT` 與 cancel 路由；`sc/behavior_work_policy.py` 的主人 oid 核對（`principal.oid!=b.human_oid`）；`sc/models.py` 的 `ID_PATTERN`。`sc/` 指 `src/fa-shared-context-poc/shared_context/`。
- 已讀文件：`AGENTS.md`；`docs/CONVENTIONS.md`；`docs/adr/0006-team-trust-boundary-grokbot-mode.md`（第 1～5 節）；`docs/adr/0007-foundry-hosted-native-first.md:225`；`docs/progress.md` 的 `teams-chat-design-1010` 段；上一版本文。
- 實際驗證：echo 探針兩次，2026-10-10，dev `cog-fasample-memory-demo`／`faexample`，資源見探針表第 9 列；探針程式 `connector-p0-recon/probes/teams-publish-echo/main.py`（未進 repo）。本次修訂沒有新的雲端或租戶操作。
- 官方頁（2026-10-10 讀，部分由總協調讀）：https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/publish-copilot 、https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/publish-copilot-virtual-network 、https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents 、https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agent-contract 、https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agent-permissions 、https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/troubleshoot-publish-copilot 、https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/isolate-sessions-per-user 、https://learn.microsoft.com/azure/foundry/how-to/virtual-networks#limitations 、https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/work-iq 、https://learn.microsoft.com/en-us/azure/frontdoor/private-link 、https://learn.microsoft.com/en-us/azure/container-apps/how-to-integrate-with-azure-front-door 、https://learn.microsoft.com/en-us/microsoftteams/platform/bots/bot-concepts 、https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/conversations/send-proactive-messages 。
- 證據與限制：本文只放 hash 與資源名稱，沒有 token、secret、原始 oid、同意連結或對話內容。客戶 VNet 一節是官方文件與推論，沒有實測。
