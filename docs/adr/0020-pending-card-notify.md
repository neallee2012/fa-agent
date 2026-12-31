# 背景回合的批准卡：主動通知主人，並可在 Teams 批准

狀態：**已決定**。Neal 2026-12-03 20:19（台北時間）決定了觸發方式、管道、背景卡在 Teams 也能批准、期限維持 600 秒、stage 隨本功能開 Teams relay；21:00 決定了去重照預設、通知等 60 秒、背景卡在 Teams 批准後回合結果也回到 Teams（見「已決定」）。目前沒有待 Neal 決定的問題。實作現況（2026-12-05）：程式預設關；dev 與 stage 已開卡片與結果通知，stage 第 69 版起另開告警回合結果通知，尚未實測（見 [stage 紀錄](#stage-1205)）。｜提出日期：2026-12-03 +08｜本修訂：2026-12-03 21:00 +08｜對齊 SRE 對照缺口 7（主動通知）。部署、雲端寫入、Entra 或 IAM 寫入、Teams 租戶寫入與程式實作，本文都不授權；stage 部署每次仍要 Neal 核准；待驗清單裡的每一項也都要另外批准。

標示：[原始碼]＝讀了本 repo 的程式，基準見文末；[文件]＝Microsoft Learn，2026-12-03 初稿時讀取，本修訂沒有重讀，URL 在「參考」；[子任務轉述]＝子任務讀了官方頁並回報原文，本文作者沒有逐字重讀；[紀錄]＝repo 裡的 progress、ADR 或設計文件；[推論]＝沒有直接證據的判斷；[未實測]／[未讀]＝照字面。

本文的「背景卡」指 `wait` 為 `background` 的**工具批准卡**：排程回合、告警回合（ADR-0018）與助理轉交回合出的卡。「互動卡」指真人自己的回合出的卡，`wait` 為 `interactive`。排程提案卡、提問卡、Connect 卡不在本文的決定範圍內（第 3 節最後一段）。

## 背景

- **問題**：背景回合出了批准卡，沒有人在看工作台，卡片 600 秒後過期，那一步失敗。FA 目前沒有任何管道告訴主人「有一張卡在等你」。
- **已知實例**：
  - stage B 台灣時間 2026-12-03 08:30 的 x-daily-digest：步驟 2 的 `run_command` 不在放行規則內，批准卡等 600 秒逾時被拒，沒產出摘要 [紀錄，`docs/progress.md:32`]。同日 15 點左右，依 Neal「你幫我存」在 stage `team-stage` 加了一條較寬的自動允許規則（規則版本 68→69），12-04 08:45 讀回 [紀錄，`docs/progress.md:33-34`；`docs/status/CURRENT-STATE.md:34`]。這是「讓這一步不需要卡」，不是通知。
  - ADR-0019 的待驗 V6 已在 12-03 於 dev 的 `fa-context-b` 跑過並通過：排程回合要求重啟時出卡，600 秒後過期，VM 沒被重啟，記為 `NATIVE_HITL_EXPIRED`，不重試 [紀錄，`docs/progress.md:17`；`docs/adr/0019-owner-approved-remediation.md:432`]。ADR-0019 第 4 節把「沒人看就過期」寫成缺口 7 [紀錄，同檔 `:238-239`]。這正是本文要補的缺口。
- **ADR-0018 已經把告警入口的價值和缺口 7 綁在一起**：「主人沒開工作台就不知道有告警回合、也看不到待批准卡」[紀錄，`docs/adr/0018-alert-ingress-push.md:120`]。
- **現有的「通知」只到得了開著的工作台**：API 在卡片寫入成功後送一個只含 ID 的 Web PubSub 提示（`hitl.approval`）[原始碼，`shared_context/native_hitl_api.py:30-37, 182-183`]。這是 best effort，只送給連著線的瀏覽器。工作台在沒有推送時每 60 秒讀一次 Team 待辦；開了 Web PubSub 時，載入讀一次，之後只在新卡事件與 5 分鐘安全讀時再讀 [原始碼，`shared_context/realtime_push.py:1-7`；`web_test_console/README.md:1246`]。沒開工作台就收不到。
- **Teams 已經有一條 FA 自己的入口**：TA1（#1389）把 relay 改成原生 Activity，2026-12-03 15:13 合併 [紀錄，`docs/progress.md#ta1-stage-b-1203`，`:27-31`]。E2 探針證明了主動送訊在個人聊天可行：探針存下對話位址，閒置 427 秒後由 `invocations` 協定在另一個 session 呼叫 `continue_conversation`，Neal 在個人聊天看到 [紀錄，`docs/teams-activity-relay-plan.md:47, 265`]。Copilot 視窗那段對話 log 是 `ok=True`，但 Neal 沒確認看到 [同上，`:265`]。主動送訊當時明確延後，要「另寫計畫」[紀錄，同檔 `:226, 300`]。本文就是那份計畫的決策部分，範圍只限背景工具批准卡。

## 現況：卡片在哪裡建立、怎麼過期、怎麼決定

這一節是事實，後面的設計都以它為準。

1. Hosted 的工具呼叫需要批准時，`NativeHitlRuntime` 送 `POST /native-hitl/v1/pending` 給 API，帶上這個回合的等待種類：回合有真人原話就是 `interactive`，否則是 `background` [原始碼，`shared_context/native_hitl_runtime.py:490, 684-701`；路由 `native_hitl_api.py:196`]。
2. **API 建立並保存卡片，也決定期限**：`expires_at = now + wait_seconds[command.wait]` [原始碼，`shared_context/native_hitl.py:497`]。兩個期限來自 `hitl_settings`：`FA_NATIVE_HITL_TTL_SECONDS` 預設 600（背景），`FA_NATIVE_HITL_INTERACTIVE_TTL_SECONDS` 預設 86400（互動）[原始碼，`shared_context/native_hitl_wire.py:24-25, 120-134`；`native_hitl.py:234-240`]。
3. 同一次寫入另建一列只供查詢的「開著的卡」列，key 以到期時間開頭（`hitl-open-<到期時間>-<卡片 ID>`），註解寫明「Discovery only ... never authority」[原始碼，`shared_context/native_hitl.py:114-135`]。Team 待辦與 Teams 的批准代碼都靠掃這個 key 範圍找卡 [原始碼，`shared_context/native_hitl_attention.py:120-131, 191-230, 238-253`]。
4. **Hosted 在這段時間一直等**：`_allowed` 迴圈前 60 秒每 0.25 秒讀一次，之後每 3 秒讀一次，到期就丟 `NATIVE_HITL_EXPIRED` [原始碼，`shared_context/native_hitl_runtime.py:58-59, 483, 515-516, 661-703`]。程式註解對 60 秒的解讀是「after the first minute the person is away」[原始碼，同檔 `:58`]。
5. **等卡的回合佔著這位 Agent 的佇列**：同一 Agent 的回合依序排隊 [紀錄，`AGENTS.md:34`，界線 2]。前一則在等主人處理（批准卡、提問、Connect）時不會自己結束，Teams 新訊息馬上回「這則還沒送出」並再顯示那張卡（2026-12-25 起，見[補充](#held-card)）[紀錄，`docs/teams-chat-design.md:152`]。ADR-0018 的告警回合也「排在同一位 Agent 的佇列裡」[紀錄，`docs/adr/0018-alert-ingress-push.md:83, 108`]。
6. 部署設定（寫這段時）：dev、stage、azd 預設的 `FA_NATIVE_HITL_TTL_SECONDS` 都是 600，同時設在 API 與 Hosted 的環境。有效的期限由 API 那一份決定（第 2 點）。2026-12-09 核對：stage 與 dev 的 API 已是 1800（`deploy/stage/stage.json:111`、`deploy/dev/dev.json:111`），azd 預設仍是 600（`deploy/azd/profile.defaults.json:10, 50, 64`）。
7. 背景回合不會出「排程提案卡」：排程提案只能由真人回合發起，背景回合直接拒絕 `NATIVE_HITL_ROUTINE_HUMAN_ONLY` [原始碼，`shared_context/native_hitl_runtime.py:740-742`]。
8. **一張卡只收一個決定，先寫入者勝出**：決定寫入走 `NativeHitlService.submit`，同一個請求 ID 再送只讀回原結果 [原始碼，`native_hitl.py:472-490`]；卡片狀態已不是 `pending` 就回 409 `NATIVE_HITL_STATE_CONFLICT`，已過期回 410 `NATIVE_HITL_EXPIRED`，已過授權點回 409 `NATIVE_HITL_ALREADY_AUTHORIZED` [原始碼，同檔 `:908-916, 925-929`]。允許時建立一筆 create-only 的一次性授權 [原始碼，同檔 `:944-950`]。工作台（`POST /native-hitl/v1/decisions`，主人身分加 `Behavior.Approve`）與 Teams（`POST /teams-relay/v1/decisions`，以主人身分送同一個 `NativeHitlDecision`）寫的是同一張卡、同一條路 [原始碼，`native_hitl_api.py:197-198`；`native_teams_relay.py:655-659`]。
9. 查詢待辦有兩條不同的路，不要混用：
   - API 的 `GET /native-hitl/v1/attention`（#1350，只讀開著的卡）只收 Team 主人的 Entra 身分加 `Behavior.Read`，Agent token 不能用 [原始碼，`shared_context/native_hitl_api.py:103-112`；`src/fa-shared-context-poc/README.md:1202`]。
   - 工作台橋接的 `GET /api/native-hitl/team/attention` 是工作台自己的薄 GET，轉到上面那條 [原始碼，`web_test_console/native_hitl.py:434`；`web_test_console/adapter.py:492`]。

## 已決定（Neal 2026-12-03）

兩組決定都由協調者轉述。這裡記的是轉述的內容，不是逐字稿。

**20:19（台北時間）**

| # | 決定 | 本文怎麼改 |
|---|---|---|
| 1 | **用告警或事件觸發，不要 API 排程時鐘每分鐘掃描開著的卡。** 卡片等超過一段時間（21:00 定為 60 秒）後發出一個事件，由這個事件喚醒送通知的一方 | 第 1 節整節改寫：主路徑是事件驅動，沿用 ADR-0018 的入口模式，喚醒 Teams relay；初稿的「時鐘每分鐘掃描」刪除 |
| 2 | **這一版只用 Teams，不做 Email** | 第 2 節由建議改成已決定 |
| 3 | **背景卡在 Teams 和工作台都要看得見、也能操作。** 可以在 Teams 直接批准，和工作台同步；先寫入的決定勝出，另一邊安全失敗，不重複批准 | 第 3 節整節改寫，推翻初稿「第一版只導回工作台、通知不帶代碼」。這是擴大 Neal 2026-10-11 方案 B 的信任邊（見「對既有界線的影響」） |
| 4 | **期限維持 600 秒**（決定當時；stage、dev 的 API 後來改成 1800，見上方「現況」第 6 點） | 第 4 節由建議改成已決定 |
| 6 | **stage 和這個功能一起開 Teams relay** | 第 2 節「stage」一段。實際的 stage 部署每次仍要 Neal 核准（`AGENTS.md:53`；[ADR-0008](0008-environment-tiers-staging-cicd.md#2-部署規則)），本文不授權 |

20:19 那次沒有答第 5 項（去重）。

**21:00（台北時間）**

協調者轉述的原意：「除了第三點以外，其他都照你建議；第三點我希望回覆要回到 Teams」。「第三點」指上一版文末的第 3 項。

| # | 決定 | 本文怎麼改 |
|---|---|---|
| 5 | **去重照建議的預設**：每張卡最多成功通知一次；送出結果未知時最多再試 2 次，合計 3 次；同一分鐘、同一 Agent 的多張卡合成一則；不同 Agent 不合併；卡片過期或已處理後不另外通知 | 第 5 節由預設改成已決定 |
| 7 | **通知事件等 60 秒**：背景卡等滿 60 秒才發「背景卡逾時」事件 | 第 1、4、5 節與待驗清單裡的「N 秒」都改成 60 秒 |
| 8 | **背景卡在 Teams 批准後，回合結果也要回到 Teams**，不只回「已允許，結果在工作台。」。這一項推翻了上一版的建議 | 第 3 節「在 Teams 批准之後回什麼」整段改寫；第 5 節加結果送出的去重；「對既有界線的影響」加 ADR-0018 第 5 節的改法 |

第 8 項的原話只講「在 Teams 批准後」。從工作台批准的情況，本文在第 3 節寫成這一版的設計：這張卡已經對 Teams 送過通知，結果也送到 Teams；從沒送過，結果只留在工作台。這是從第 8 項延伸的設計，不是另一個待決的問題。

## 決策

一句話：**背景卡等滿 60 秒時，正在等這張卡的 Hosted 向 API 送一個「背景卡逾時」事件；API 當入口核對來源、CAS 去重、回 202，再喚醒這位 Agent 的 Teams relay，在主人的個人聊天送一則看得懂要批准什麼、附「允許／拒絕 代碼」的訊息。主人在 Teams 或工作台都能決定，同一張卡只有第一個寫入的決定生效。允許之後，回合的結果也回到同一段個人聊天：Teams 那則「允許 代碼」還在等時，結果就是它的最終回覆；不然由 Hosted 在回合結束時送「結果可送」事件，API 去重後喚醒 relay 主動送一則。** 期限維持 600 秒，不用排程時鐘。

```mermaid
sequenceDiagram
    participant H as Agent 的 Hosted VM（等卡的回合）
    participant A as FA API
    participant R as Teams relay（Activity 版，另一個 Foundry agent）
    actor U as Team 主人
    participant W as 工作台
    H->>A: POST /native-hitl/v1/pending（wait=background）
    A-->>H: 卡片 ID、expires_at（600 秒）
    Note over H: 照常輪詢；卡已等滿 60 秒
    H->>A: 背景卡逾時事件（卡片 ID，Agent token）
    A->>A: 核對同 Team 同 Agent、background、pending、已滿 60 秒
    A->>A: CAS 建立通知列；依固定模板算出 UTF-16 大小，放得下才附代碼（shown）
    A-->>H: 202
    A->>R: invocations：對話位址＋卡片 ID、放得下的完整內容與代碼、放不下的只帶「請到工作台」
    R->>U: continue_conversation 送一則訊息
    R-->>A: 送出成功
    A->>A: CAS 標 sent，並寫入事先算好的 shown
    alt 在 Teams 回「允許 123456」或「拒絕 123456」
        U->>R: 允許 123456
        R->>A: POST /teams-relay/v1/decisions
    else 在工作台按允許或拒絕
        U->>W: 允許或拒絕
        W->>A: POST /native-hitl/v1/decisions
    end
    A->>A: 同一張卡：先寫入者勝出，另一邊讀回已處理
    H->>A: 下一次輪詢讀到允許，回合繼續
    Note over H: 回合到達終態（notify_terminal 跑完 finish_turn 與 provider.on_terminal 之後，回條已是終態）
    H->>A: 結果可送事件（回合 RID，Agent token）
    A->>A: 讀回條與結果，核對資格，ResultNotice CAS
    Note over A,R: 事件與 /decisions 最後一次輪詢誰先到不固定；兩邊都用 ResultNotice 去重
    alt Teams 那則「允許 代碼」的 relay 請求還在 280 秒內
        A-->>H: 202 inline（Hosted 由終態通知 task 稍後重送）
        R->>A: /decisions 輪詢讀到回合已結束
        A-->>R: 結果文字（太長送開頭＋工作台連結），confirm 帶回合 RID
        R->>U: send_activity，當這則的最終回覆
        R->>A: /acks，API 把 ResultNotice 標 sent（via reply）
    else 280 秒已過，或在工作台允許而這張卡通知過 Teams
        A-->>H: 202 sending
        A->>R: invocations：對話位址＋API 組好的結果文字
        R->>U: continue_conversation 送一則結果
        R-->>A: 送出成功
        A->>A: ResultNotice 標 sent（via proactive）
    end
```

### 1. 觸發：背景卡等滿 60 秒，Hosted 發事件，API 當入口，喚醒 Teams relay

方向是 Neal 已決定的（「已決定」第 1 項）。下面的做法是本文的建議。

#### 為什麼主路徑不能是時鐘

Neal 已否決「API 排程時鐘每分鐘掃描開著的卡」。本文的主路徑因此沒有任何定時掃描：通知只在一張具體的卡發出事件時才發生，事件只講這一張卡。初稿第 2 節的時鐘、「每個 tick」流程與「要求時鐘也開著」都已刪除。

#### 事件從哪裡來：正在等卡的 Hosted

- **Hosted 本來就在等這張卡**：`_allowed` 迴圈每 0.25 秒到 3 秒讀一次卡片，知道自己從什麼時候開始等（`since`），也知道卡片期限（`pending_expires_at`）[原始碼，`native_hitl_runtime.py:661-703`]。在這個迴圈裡加一個條件：`wait` 是 `background`、已等滿 60 秒、還沒收到「已送或已放棄」的回覆，就送一次事件。
- **為什麼是 60 秒（Neal 2026-12-03 21:00 已決定）**：Hosted 的輪詢程式本來就把「第一分鐘沒回應」當成主人不在 [原始碼，`native_hitl_runtime.py:58`]。開著工作台的主人通常在一分鐘內看到 Web PubSub 提示並處理，不必再響 Teams [推論]。送出時卡片還剩約 540 秒，扣掉送達與 relay 重試仍有 7 分鐘以上 [推論]。改成 30 秒會讓主人多 30 秒，代價是正在看工作台的主人也常收到 Teams 通知。
- **事件是 best effort，失敗也不中斷等卡。** 今天 `_allowed` 只吞讀卡時的 412 `BEHAVIOR_CONFLICT`，其他 `Problem` 會讓工具呼叫失敗 [原始碼，`native_hitl_runtime.py:667-676`]。送事件若照 `/pending` 那樣把錯誤往外丟，時鐘差、舊 API（還沒有新路由、回 404）或入口拒絕都可能讓等待直接結束，比今天「沒有通知、卡片照常等到期」更糟。因此事件比照 Web PubSub 提示：只做一次嘗試、記一行 log，**永不從 `_allowed` 丟出**，也不影響等待與到期 [原始碼，`realtime_push.py:5-7`]。通知列不在 HITL 控制寫入的 guard row 上，送事件不必拿 `_write_lock` [原始碼，`native_hitl_runtime.py:495-497`]。Hosted 收到「未滿 60 秒」時，視為還不到時間，等下一個間隔再送。收到 5xx 或 404（新 Hosted 打到舊 API）時，等 60 秒再送；其他 4xx 停止重送。以上都不中斷等卡。待驗見 N11。
- **事件只帶卡片 ID**，不帶文字、對話位址或收件人。內容、期限、屬於哪個 Team 與 Agent，API 全部從自己保存的卡片讀（「現況」第 2、3 點）。Hosted 能說的只有「我在等的這張卡等了多久」。
- **Hosted 不碰 Teams**：送訊身分與對話位址都不進 VM。這和 Web PubSub 提示只由 API 發的理由相同，註解寫 Hosted VM「never do, because Web PubSub Service Owner may send to any group and would cross the Team boundary」[原始碼，`realtime_push.py:3-4`]。
- **等的人不在了，就不需要通知** [推論]：初稿把「VM 被回收就不送」當成缺點。重新看，這是對的結果：卡片的授權只由等它的那個回合讀取並使用 [原始碼，`native_hitl_runtime.py:681-683`]。等的回合已經不在，主人批准了也沒有回合會繼續；這時送通知反而叫主人去批准一張沒用的卡。事件的來源和「這張卡還有人在等」是同一件事。
- **新路由**：Hosted 用自己的 Agent token 呼叫 API 一條新路由（名稱實作時定），和 `/pending`、`/observations` 一樣是 Agent 可呼叫的 HITL 路由 [原始碼，`native_hitl_api.py:196, 199`，`owner=False`]。通知列是另一列，不在 HITL 控制寫入共用的 guard row 上 [原始碼，`native_hitl_runtime.py:495-497` 說明控制寫入共用 guard row；通知列不走那條路是本文的設計]，所以不會和同一張卡的決定寫入互相搶 `BEHAVIOR_CONFLICT`。

#### API 怎麼當入口：沿用 ADR-0018 的入口模式，但不是同一條路徑

ADR-0018 的入口是 Azure Monitor secure webhook：API 核對 token 與告警綁定、算固定 RID、CAS 保存意圖後回 202，再照排程時鐘的路徑在該 Agent 的 Hosted **開一段新對話**跑唯讀調查 [紀錄，`docs/adr/0018-alert-ingress-push.md:18, 25-29, 59, 88-90`]。本功能借用它的入口模式，不借它的業務路徑：

| | ADR-0018 告警入口 | 本文的背景卡逾時事件 |
|---|---|---|
| 呼叫者 | Azure Monitor（AZNS 服務主體的 secure webhook token）[紀錄，`0018:36-45`] | 等卡的 Hosted（這位 Agent 自己的 token） |
| 怎麼決定 Team | 主人建立的告警綁定，token 決定不了 Team [紀錄，`0018:45, 50-56`] | 卡片本身；API 核對呼叫者的 Agent 等於卡片的 `agent_id` |
| 去重 key | `material_digest` 算出的告警 RID [紀錄，`0018:72-80`] | 由卡片 ID 決定的通知列 key（第 5 節），不含時間 |
| 保存 | CAS 寫意圖，同 RID 讀回原意圖 [紀錄，`0018:88`] | CAS 建立通知列，同一張卡讀回原列 |
| 回應 | 保存後回 202，重送也回 202 [紀錄，`0018:89-90`] | 同樣：保存後回 202，重送回 202 並帶通知列的狀態 |
| 喚醒誰 | 該 Agent 的 Hosted，開新對話、新回合、會叫模型 [紀錄，`0018:18, 29-30`] | 該 Agent 的 Teams relay，只送一則訊息，不開 FA 回合、不叫模型 |
| 漏送怎麼補 | 排程時鐘新增一段掃描，補送已保存未送出的意圖 [紀錄，`0018:107`；ADR-0006 `#api-alert-ingress`] | 等卡的 Hosted 重送同一個事件（下一小節）；不用時鐘 |

兩條入口不合併：告警是外部事件，要開一個調查回合；本事件是內部事實，下游只是通知主人去處理一張已經存在的卡。告警回合等同排程回合，也會出背景卡 [紀錄，`0018:113-116`]；那些卡一樣由本功能通知，這是兩者唯一的交會點。

#### 為什麼喚醒 Teams relay，不是喚醒同一個 FA Agent

- 等卡的回合佔著這位 Agent 的佇列，最長 600 秒（「現況」第 4、5 點）。再對同一個 Agent 開一個回合去送通知，新回合會排在等卡的回合後面；等它輪到，卡片已經過期或已處理。Teams 來的新訊息在這種時候直接回 `busy`（2026-12-25 起改成再送一次那張卡，見[補充](#held-card)）[紀錄，`docs/teams-chat-design.md:152`]。
- 開 FA 回合要叫模型，送一則固定格式的通知不需要模型。
- Teams relay 是另一個 Foundry hosted agent，每個 FA Agent 一個，有自己的 image 與身分 [紀錄，`docs/teams-chat-design.md:146-147, 188`]，不在 FA Agent 的佇列裡。所以「事件喚醒一個 Agent」在本文是喚醒 **relay agent**。
- 本文沒有找到能在不佔佇列的情況下喚醒同一個 FA Agent 的官方或現有機制。ADR-0018 的告警回合、排程回合、Teams 回合都排進同一個佇列 [紀錄，`AGENTS.md:34`；`0018:108`]。

#### 漏送怎麼補：等卡的 Hosted 重送同一個事件，不用時鐘

- API 回 202 之後、喚醒 relay 之前重啟，或 relay 沒回結果，通知列停在 `sending`。
- Hosted 每次送事件都讀回通知列的狀態。只要還不是 `sent` 或 `gave_up`、卡片還在等，Hosted 每 60 秒再送一次同一個事件 [推論，間隔是建議值]。API 收到時，若上次認領已超過 120 秒沒結果，就重新認領再喚醒一次，最多合計 3 次（第 5 節）。
- 這樣補送的推動者仍是那張卡的等待者，不是定時掃描；卡片一結束，Hosted 就不再送，補送也自然停止 [推論]。
- 每張卡最多多出約 10 次輕量 API 呼叫（600 秒內每 60 秒一次）[推論]。
- 剩下的漏洞：API 在整段窗口都不可用時，不會有通知。這時卡片照常過期，和今天相同。本文不為這種情況加時鐘補送。

#### 考慮過的其他事件來源

| 來源 | 為什麼第一版不選 |
|---|---|
| API 在建卡時排一個程序內的一次性延遲（60 秒後觸發） | API 重啟就丟，沒有人會再排；要補就得回頭掃描，等於把已否決的時鐘請回來 |
| API 建卡時把延遲訊息放進佇列服務（例如 Storage Queue 的延遲可見） | 要新的雲端資源或角色指派（雲端與 IAM 寫入，每個環境要 Neal 批准），而且 API 仍要一個常駐的消費者；Hosted 已經在等，沒有必要 [推論，未讀對應官方頁] |
| Azure Monitor 告警（例如 App Insights log 告警看「卡片等太久」的 log，經 action group secure webhook 打回 API） | 每個環境要新的告警規則、action group、Entra app role 與 AZNS owner 設定 [紀錄，`0018:36-48`]；token 證明不了 Team，還要另一種綁定；secure webhook 重試失敗後全部 action group 15 分鐘不再呼叫 [紀錄，`0018:94`]；log 告警從寫 log 到評估觸發的延遲，本文沒讀官方數字 [未讀]，在 600 秒窗口裡可能吃掉一大段 |
| API 排程時鐘每分鐘掃描開著的卡 | **Neal 2026-12-03 已否決** |

#### 和界線 9 的關係

- 界線 9 寫 API 負責「入口與去重」「跨 VM 轉送」，排程時鐘與 ADR-0018 告警入口各自另列 [紀錄，`AGENTS.md:41`]。
- 本功能落在「入口與去重」：Hosted 是呼叫者，API 核對、CAS 去重、回 202；喚醒 relay 是 API 對另一個 Foundry agent 的呼叫，性質接近「跨 VM 轉送」。回合執行與模型呼叫仍只在 Hosted；relay 不跑模型。
- 第 3 節的「結果可送」事件是同一種形狀：Hosted 在回合結束時回報回合 RID，API 核對、CAS 去重、回 202，再喚醒同一個 relay。結果文字由 API 從已保存的回條讀出，不由 Hosted 帶來。
- 本功能**不依賴**排程時鐘（`FA_NATIVE_ROUTINE_CLOCK`）。主路徑不需要它，補送也不需要它。
- 本功能**不經過** ADR-0018 的告警入口，也不需要那個入口先實作。
- 定案後在界線 9 加一項，寫法見「對既有界線的影響」。

#### 秘密與對話位址放哪

- **送訊身分留在 relay**：relay 的 bot 身分就是 relay agent 的 instance identity，由平台管理 [紀錄，`docs/teams-chat-design.md:54-55`]。API 拿不到它的 token，所以一定是 relay 呼叫 `continue_conversation`。E2 探針示範了這個形狀：`invocations` 帶進對話位址，探針用 `host.adapter.continue_conversation(...)` 送出 [原始碼，`scripts/teams-activity-probe/main.py:125-130, 187-195`]。現行 relay 有掛 `invocations` 協定但沒有 handler，回 501 [原始碼，`src/fa-teams-relay/README.md:12-13`；程式在 `src/fa-teams-relay/main.py` 的 `InvocationAgentServerHost`]；實作時加一個只收 API 身分的 handler。
- **對話位址存在 API 的 Table**，在這個 Agent 的 Team partition，key 是 relay 身分＋Agent＋主人 oid，和 `TeamsPending` 同一種範圍 [原始碼，`native_teams_relay.py:224-226`]。relay 在主人的個人聊天每則訊息都附上它（不是秘密：`serviceUrl`、對話 id、bot id、租用戶），API 只在核過主人之後才寫。relay 仍然不存東西。
- **API 怎麼從 `agent_id` 找到要呼叫的 relay**：現況設定 `FA_TEAMS_RELAY_AGENTS` 只有 `relay_oid → agent_id` 單向對應，沒有存 relay 的 Foundry agent 名稱或 `invocations` URL，而且一個 Agent 可以對應多個 relay [原始碼，`native_teams_relay.py:51-53, 201-214`]。dev 現況就是多對一：舊 Responses 版與新 Activity 版都指到同一個 `fa-context-a` [原始碼，`deploy/dev/dev.json:121`]。事件只帶得出 `agent_id`，`TeamsReach` 也只存對話位址、不存 `invocations` URL，所以不能只靠現有對照反查。要另設主動通知用的對照：`agent_id → (relay_oid, invocations_url)`，**只登錄 Activity 版 relay**，避免打到舊 Responses 版。一個 Agent 若沒有登錄，就標 `gave_up`（`no_reference`），不送。
- **API 呼叫 relay 要什麼權限**：E2 的觸發是從 Teams 以外直接打探針的 `invocations`，那次的呼叫者身分本文沒有讀到紀錄。API 的 managed identity 能不能、需要什麼 Foundry 角色才能呼叫 relay agent 的 endpoint，[未實測]。若要新增角色指派，是 IAM 寫入，每個環境都要 Neal 批准；而且依既有不變條件，任何身分都不得在 relay agent 或它所在的範圍拿到 `UserIdentityImpersonation/action` [紀錄，`docs/teams-chat-design.md:194-196`]。
- relay 收到 `invocations` 時，建議從 `get_request_context().user_id` 讀呼叫者，不等於設定裡的 API 身分就拒絕。E1 證明的是 **activity 協定**（含直接呼叫 activity endpoint）裡，這個值是呼叫者自己的、不能偽造 [紀錄，`docs/teams-activity-relay-plan.md:255-256`]。E2 走 `invocations` 時只記了 `user_ctx` 的雜湊，呼叫者身分沒有讀回 [原始碼，`scripts/teams-activity-probe/main.py:192`；紀錄，見上]。呼叫者是 managed identity（應用程式身分）時 `user_id` 會是什麼，沒有紀錄，因此「不能偽造、可拿來核對 API 身分」在 `invocations` 上是 [推論]，待驗（N8）。relay 只收結構化欄位（卡片 ID、代碼、工具名、目標、參數、剩餘分鐘數），自己組固定格式的文字，不收呼叫者給的整段訊息。第 3 節的結果訊息是唯一的例外：文字由 API 組好（和今天 `/decisions` 回給 relay 的 `RelayReply.text` 同一種東西），relay 原樣送出 [原始碼，`src/fa-teams-relay/main.py:161-168`]；仍只收核對過的 API 身分。

### 2. 管道：這一版只用 Teams 個人聊天（已決定）

Neal 2026-12-03 決定這一版只用 Teams，不做 Email。做法：經既有的 Activity 版 relay，在主人和助理的**個人聊天**主動送一則訊息。只對已經發布 Activity 版 relay、而且主人在個人聊天傳過至少一則訊息的 Agent 生效。

**Teams 這條路已經具備的條件**：

- 管道已經在：relay 是 FA 自己的 image，每個 Agent 一個，身分在 API 白名單裡 [紀錄，`docs/teams-chat-design.md:146-147, 188`]。E2 已在 dev 個人聊天送達一次 [紀錄，`docs/teams-activity-relay-plan.md:265`]。
- 官方前提都滿足得了：
  - 收件人要已經裝了這個 app；relay 本來就要主人在 Teams 裡跟它聊過 [文件，send-proactive-messages「For a user to receive proactive messages, install the app for the user ...」]。
  - 要有 `serviceUrl`，而且官方要求用收到的 activity 帶來的值、不要寫死 [文件，同頁 Create the conversation]。這就是要存對話位址的原因（第 1 節）。
  - Agents SDK 的主動送訊要「a conversation object that it previously captured during a reactive turn」，正式環境要存在持久儲存，記憶體只適合開發 [文件，proactive-overview「Continue」「Storing conversations」]。relay 不存東西，所以存在 API。
- Teams 個人聊天的一則 bot 訊息就是一般聊天通知，手機也收得到 [推論，未實測手機]。標準頻道不計訊息費 [紀錄，`docs/teams-chat-design.md:207`]。
- 量很小：官方每個 bot 每段對話的送訊上限是每秒 7 次、每小時 1800 次，429 要用指數退避加隨機抖動重試，412、502、504 也要重試 [文件，rate-limit]。

**限制，照實寫**：

- 主動送訊不能用串流：官方寫串流「not supported in proactive messaging scenarios」[文件，streaming-ux]。
- 主人封鎖或移除 app 時，Teams 回 403，`subCode` 為 `MessageWritesBlocked`；app 沒裝在個人範圍時，`subCode` 為 `ForbiddenOperationException` [文件，send-proactive-messages]。實作要比對 `subCode`，不是只看 403。這兩種都不該重試。
- 只有個人聊天有 E2 證據；Copilot 視窗沒確認看到 [紀錄，`docs/teams-activity-relay-plan.md:265`]。這一版只送個人聊天。
- **dev 現在只有一個 Agent 接了 Activity relay**：`fa-teams-relay-a-activity` 接 fa-context-a [紀錄，`src/fa-teams-relay/README.md:3-4`；`docs/teams-activity-relay-plan.md:82`]。ADR-0019 V6 已在 12-03 於沒有 Teams relay 的 `fa-context-b` 跑過（驗證過期，沒有驗證通知）。本功能的 dev 驗證要另跑一次排程回合，而且必須在同時有排程與 Activity relay 的助理上跑（見 N3）。
- 官方 .NET 說明寫：有指定 `autoSignInHandlers` 時，`ContinueConversationAsync` 會檢查列出的 OAuth 連線；其中有一個還沒登入，才會預設丟 `UserNotSignedIn`。沒列這項時，不會因這條規則丟 [文件，proactive-overview；子任務轉述，.NET 分頁]。這不是「沒列才丟」。TypeScript 分頁沒有完整讀完。E2 的 Python 探針沒有遇到；relay 走同一條路時要再確認 [未實測]。

**stage：和這個功能一起開 Teams relay（已決定）**

- 現況（12-03；stage 已在 2026-12-05 第 68 版開 Teams relay，見 [stage 紀錄](#stage-1205)）：stage 沒開 Teams relay，`fa-stage-a` 的 bot 已在 12-02 刪除，stage 加 Teams 與 relay 原本在待 Neal [紀錄，`src/fa-teams-relay/README.md:3-4`；`docs/teams-activity-relay-plan.md:31`；`docs/status/CURRENT-STATE.md:41`]。stage 的 `stage.json` 沒有 `FA_TEAMS_RELAY_ENABLED` [紀錄，`docs/progress.md:1292`]。
- Neal 2026-12-03 決定：stage 開 Teams relay 和本功能一起做，12-03 stage B 那種情況才收得到通知。
- 要做的事（每一項實作時另批）：替 stage 的 Agent 發布 Activity 版 relay（租戶寫入）；stage 的 API 開 relay 旗標並登錄白名單與第 1 節的主動通知對照；relay 的 API 呼叫權限（N1，若需角色指派是 IAM 寫入）。
- 部署：走 release PR 改 `deploy/stage/release.json`，附 dev 測試報告，由 Neal 決定是否合併；stage 部署每次都要 Neal 核准 [紀錄，`AGENTS.md:53`；[ADR-0008](0008-environment-tiers-staging-cicd.md#2-部署規則)]。本文的「已決定」是排程上的決定，不是 stage 部署的批准。

**其他管道的現況**（這一版都不做）：

| 管道 | 現況 | 這一版不做的原因 |
|---|---|---|
| Email（Graph `sendMail`） | repo 裡**沒有任何寄信路徑**：`src/`、`deploy/`、`infra/` 搜不到 sendMail、SMTP、`Mail.Send` [原始碼，2026-12-03 搜尋] | Neal 2026-12-03 決定不做。初稿列的成本仍成立：要新的 Entra 應用程式權限 `Mail.Send` 與管理員同意、一個寄件信箱、主人的信箱地址；`sendMail` 成功只回 202，不代表送達 [文件，user-sendmail] |
| Teams 活動摘要（Graph `sendActivityNotification`） | 沒有 | 收件人一樣要裝 Teams app；要 Graph 權限，官方建議應用程式權限用 RSC [文件，teams-send-activityfeednotifications]。比 relay 多一套 Graph 權限 |
| 工作台 Web PubSub | 已經在 | 只到得了開著的工作台 [原始碼，`realtime_push.py:1-7`]；不改 |

Adaptive Card 是「在 Teams 怎麼批准」的問題，移到第 3 節。

### 3. 背景卡在 Teams 和工作台都看得見、都能批准（已決定）

Neal 2026-12-03 決定背景卡要能在 Teams 直接批准，和工作台同步。初稿「通知只導回工作台、不帶代碼」的建議作廢。下面是做法的建議與現況限制；限制是實作要先解決的事，不改變決定。

先分清兩種卡：

| | 互動卡（Teams 來的真人回合） | 背景卡（排程、告警、轉交回合） |
|---|---|---|
| 期限 | 86400 秒，等主人（#751）[原始碼，`native_hitl_wire.py:120-134`；紀錄，`docs/teams-chat-design.md:151`] | 600 秒（已決定維持） |
| 主人在不在 | 剛在 Teams 傳過訊息 | 通常不在，由第 1 節的通知叫回來 |
| Teams 怎麼看到 | 回合的回覆裡帶代碼 [原始碼，`native_teams_relay.py:736-749`] | 主動通知裡帶代碼與完整內容（本節） |
| Teams 能不能批准 | 工具與委派批准卡可以（方案 B，Neal 2026-10-11）[紀錄，`docs/teams-chat-design.md:170-176, 190`] | **可以（Neal 2026-12-03）**，限已經在 Teams 完整顯示過的工具批准卡 |

#### 看得見：通知裡要有完整的指令或變更內容

- ADR-0019 已決定每個會改東西的指令都要出卡，「卡片上看得到完整的 az 指令，或 ARM MCP 的完整變更內容」[紀錄，`docs/adr/0019-owner-approved-remediation.md:48`]。
- 現況的 Teams 文字只顯示工具名前 60 字 [原始碼，`native_teams_relay.py:238-240`]，看不到參數。在 Teams 批准一次 VM 重啟，主人看到的比工作台少。
- 卡片本身有完整內容：`NativeHitlAction` 有 `tool`、`target`（最長 2048 字）與 `arguments` [原始碼，`native_hitl_wire.py:227-232`]。
- **建議**：背景卡的通知列出工具名、`target` 與完整 `arguments`（JSON 原樣，不摘要），加上剩餘分鐘數與工作台網址，再附「允許 代碼」「拒絕 代碼」。
- **放不下就不給代碼，而且由 API 事先算好 `shown`。** Teams 訊息合計以 UTF-16 計不超過 24,000 bytes 是 relay 既有的保守上限 [紀錄，`docs/teams-chat-design.md:164`]。呼叫 relay 之前，API 依固定模板（工具名、`target`、完整 `arguments`、剩餘分鐘數、工作台網址、代碼句）算出每一張卡和整則訊息的 UTF-16 大小，並套用「最多 5 張附代碼」的上限。放不下或超過第 5 張的卡不把代碼交給 relay，這則訊息裡只寫「內容太長，請到工作台批准」或「還有 K 張，請到工作台看」（K 是張數），並在 `CardNotice` 記 `shown = false`。relay 只組 API 交給它的欄位，不自己裁代碼、也不決定 `shown`。relay 回報送出成功後，API 把 `state` 標成 `sent`，並寫入事先算好的 `shown`。這樣 `/decisions` 只對 `sent` 且 `shown = true` 的背景卡放行，不會出現「relay 裁掉代碼、API 卻以為完整顯示」的缺口。ADR-0019 的要求在 Teams 也成立。
- **後果**：工具參數會留在 Teams 的聊天紀錄裡，存放位置從 FA 的 Table 多了 Teams [推論]。工作台今天已經顯示同樣的內容給同一位主人。若某類工具的參數不該離開 FA，實作時要另列為「只能在工作台批准」。

#### 怎麼在 Teams 批准：文字代碼，加上背景卡通知的按鈕

| 做法 | 現況 | 建議 |
|---|---|---|
| 文字「允許／拒絕 代碼」（方案 B） | API 端 `POST /teams-relay/v1/decisions` 已在，固定文字不進模型 [紀錄，`docs/teams-chat-design.md:170-176`]。舊的 Responses 版 relay 在 2026-10-11 於 dev 實跑兩輪都 PASS：允許、重送同一代碼、拒絕，App Insights 只有一次 `tools/call` [紀錄，`docs/progress.md:1291`]。Activity 版（TA1）的 decisions 路由沒改，單元測試在 `tests/shared_context/test_native_teams_relay.py`（例如 `:743, 783, 882, 893, 914, 924`）與 `test_native_teams_relay_decide.py:26` [原始碼；本文**沒有執行**這些測試]。但 TA1 計畫的 Lane 4「觸發一個需要批准的工具，回覆『允許 代碼』」**沒有打勾** [紀錄，`docs/teams-activity-relay-plan.md:131`]，progress 的 TA1 段只記了 Lane 8、效能、Lane 7 與 9 blocked，沒有 Lane 4 結果 [紀錄，`docs/progress.md#ta1-stage-b-1203`，`:27-31`]。所以 Activity 版的文字批准在 dev **沒有實跑紀錄** | **第一版用這個**。前提是 Activity 版先跑過 Lane 4（待驗 N10） |
| Adaptive Card 按鈕 | 2026-10-11 舊 Responses relay 在 dev 被平台擋下：只回 activity 的 hosted agent 一直沒進 Running [紀錄，`docs/teams-chat-design.md:177`]。E1（12-02）加宣告 `invocations` 後能進 Running。Copilot 視窗裡，探針送卡後有兩則 message activity 進 handler，推論是按鈕被按（`Action.Submit` 送來的是一般 message activity，資料在 `value`），但 `value` 內容沒有留存證據；個人聊天沒測 [紀錄，`docs/teams-activity-relay-plan.md:253, 263`]。**2026-12-04 起 Activity relay 對背景卡通知出按鈕**（下方「按鈕」）：通知文字照舊，之後每張卡另一則 Adaptive Card（1.4），只有 `Action.Submit`，沒有 invoke handler，預期不需改 manifest 或 bot。這是第一次在 Teams 實測按鈕的 `value`；個人聊天的 `value`、以及對主動送出的訊息做 `update_activity`，都還沒驗 [原始碼，`src/fa-teams-relay/main.py`；dev 未驗] | 和文字代碼並存，文字是備援。按鈕送出的決定走同一個 `/decisions`、同一個 `NativeHitlDecision` |

**按鈕（2026-12-04，CODE/offline，dev 未驗）。**

- **長相**：通知文字（工具、目標、完整參數、「回『允許 代碼』」）照舊，API 算大小的模板不變。文字之後每張卡一則訊息：「k. 工具：…（約剩 m 分鐘）」「也可以回覆『允許 代碼』或『拒絕 代碼』。」與「允許」「拒絕」兩個按鈕，資料 `{"fa_choice": "allow_once"|"deny", "code": "6 位數"}`。工具名照文字一樣轉寫控制字元，放在不渲染 Markdown 的 `TextRun`。每張卡自己一則訊息，因為更新被按的卡會換掉整則訊息，放在一起會把文字和別張卡一起換掉。按鈕卡片是額外的：送不出、太大（以 UTF-16 計超過 24,000 bytes）、遇到 `blocked` 或 15 秒內沒送完（整次仍在 60 秒內），通知仍算 `sent`，主人照樣打字。
- **合成一張卡（2026-12-24，Neal 同意；CODE/offline，dev 未看）**：背景卡通知改成每張卡一則 Adaptive Card，工具、目標、逐項參數、完整 JSON（可展開）、按鈕與打字指令都在同一張，按下後內容留著。放不下或 Teams 沒收下時，退回上面的「文字加按鈕卡」。API 算大小的模板與 `shown` 不變：它量的是退回時的文字，所以附了代碼的卡一定有一種完整的送法。按鈕資料多帶顯示用的內容，決定仍只看選擇與代碼。規則見 [relay README](../../src/fa-teams-relay/README.md)。同日再加上目的、原因與資源名稱，見[補充：動作只有一種顯示方式](#readable-steps)。2026-12-25 起卡片和改送的文字都不再寫打字指令，見[補充：提問和批准各只出一張卡](#one-card)。
- **安全模型**：按鈕和打字走同一條授權。relay 只用按鈕資料裡的選擇與代碼做決定（`fa_shown` 只用來重畫卡片），組出和打字完全相同的 `/decisions` body；主人身分只取平台的 `x-agent-user-id`，不讀資料裡的使用者、工具、pending id 或其他欄位，格式不對就當沒按、不呼叫 API。API 那邊不變：relay 白名單身分、主人核對、背景卡只認這個 relay 送出且顯示代碼的通知（`CardNotice` `sent`、`shown`）、ETag／CAS 寫一次、一次性授權、過期照拒。代碼是 pending id 的 6 位摘要，不是秘密，和打字的代碼一樣。文字與按鈕資料同時有時，文字完全符合指令就照文字，否則用按鈕資料。
- **卡片狀態**：`RelayReply.card` 是 `allowed`／`denied`（這個選擇已存，含同一選擇再按、工作台「依規則允許」對允許）、`handled`（相反選擇已存或規則已放行；相反選擇後來改回存下的那一個，見下方「決定會黏住」）、`expired`；其他回覆不帶。relay 只改個人聊天裡被按的卡：先改成「處理中…」加打字的那一行、拿掉按鈕（最多 5 秒）；任何一次輪詢帶 `card` 就立刻改成「✅ 已允許」「⛔ 已拒絕」「已處理過」「已過期」，確認過的 `card` 不會被之後的舊 API 回覆或 4xx 收回。沒有 `card` 就把按鈕還回去（舊 API 也是這樣）；`refused` 時卡片維持「處理中」與打字那一行。更新每次最多 8 秒、再試一次，失敗只記 log，不影響回覆與 ack。打字不更新卡片。（2026-12-25 起「打字的那一行」改成「如果一直沒有更新，請到工作台查看。」。）
- **Action.Execute（2026-12-04 第二版，CODE/offline，dev 未驗）**：dev 實測主人按「允許」約 7 次仍覺得「沒反應」。relay log：第一次按下後 0.7 秒 Teams 收下「處理中」更新，API `/decisions` 5.4 秒才終態；0.2 秒內進來 3 次按下，之後 +4 秒、+16 秒又各有；11 次 `update_activity` 有 4 次 Teams 429（沒照 `Retry-After`）；最後寫的勝出，所以較晚的「已處理過」能蓋掉較早的「已允許」。決定本身沒問題。「沒反應」的原因 log 證明不了（推測是 Teams 用戶端對被編輯的 Submit 卡片顯示延遲），所以改成給主人立即、原生的回應：
  - 新卡片的按鈕預設是 `Action.Execute`（verb `fa_decide`，資料不變）。按下是 `adaptiveCard/action` invoke，relay 走和打字相同的 `answer()` 與 `/decisions` body，最多等 4 秒：已決定就在 invoke 回應直接回決定後的卡片，否則回「處理中」卡片，之後一個有上限（300 秒）、可取消、被追蹤的 task 送回覆、ack、更新卡片。invoke 一律 200 加卡片，handler 例外也一樣。`FA_TEAMS_RELAY_BUTTON_MODE=submit` 退回 `Action.Submit`；兩種按下都一直收，已送出的舊卡片照樣能按。
  - **決定會黏住**：relay 在記憶體記每則被按卡片顯示過的決定（2048 則、6 小時）；已允許／已拒絕／已過期之後，「已處理過」或再按都不會蓋掉。API 也配合：相反選擇已存且讀得到存下的決定時，`card` 回存下的真實狀態（`allowed`／`denied`，從 store 讀，不從請求讀，且在主人檢查之後），而不是 `handled`；沒有存下的決定（規則已放行）仍回 `handled`。回覆文字仍是「這個項目已處理過。」；2026-12-25 起說出當時的決定，見[補充](#held-card)。
  - **更新更穩**：決定後的卡片遇 429／503 照 `Retry-After` 等（每次最多 15 秒、合計 45 秒、不抖動）；同一則卡片一次一個更新，排隊中最新的勝出，決定後的卡片永遠勝過「處理中」；同一使用者同一卡片同一選擇在處理中重複按，共用一次 `/decisions`（不跨使用者，授權仍由 API 逐次查）。`FA_RELAY_CARD_UPDATE_FAILED` 多記 `status`、`retry_after`、`attempt`。
  - **沒驗**：Teams 用戶端怎麼顯示 invoke 回應卡片、invoke 是否帶 `replyToId`、`continue_conversation` 裡的 `update_activity`、真實 `Retry-After` 值。manifest 或 bot 設定是否要為 `Action.Execute` 調整也沒驗；不行就設 `submit`。
- **退回**：按鈕跟著既有的通知旗標出現；`FA_TEAMS_RELAY_BUTTON_MODE=submit` 退回 `Action.Submit`，再不行就換回前一版 relay image。API 的 `card` 欄位舊 relay 會忽略。

#### `/decisions` 現在找不到背景卡，也沒有守住範圍

- **怎麼找卡**：`_decide` 只認「這位 Agent 的卡，而且屬於這段 Teams 聊天的對話，或屬於 `TeamsPending` 記著的回合」[原始碼，`native_teams_relay.py:626-636`]。這段聊天沒有對話、也沒有記著的回合時，直接回「找不到這段對話的待批准項目」[原始碼，同檔 `:482-484`]。
- **不看 `wait`**：`_decide` 不檢查卡片是 `background` 還是 `interactive`；唯一另外擋掉的是排程提案卡 [原始碼，同檔 `:642-644`]。
- **告警回合找不到**：每個告警開新對話 [紀錄，`docs/adr/0018-alert-ingress-push.md:59-63`]，通常不是 Teams 聊天的對話，也不在 `TeamsPending`。不改範圍的話，主人在 Teams 打通知裡的代碼會得到「這個代碼沒有對應的待批准項目」。
- **排程回合可能已經寫得進去**：排程回合接回主人當初批准它的那段對話 [原始碼，`native_routines.py:700-711`]。若那段對話就是 Teams 個人聊天，之後排程出的背景卡，在同一段聊天打代碼，程式會找到並寫入決定。這條路徑沒有端到端實測；「Teams 回合能不能提案排程」也只是沒找到阻擋，不是已證實 [推論，未實測]。今天主人拿不到那張卡的代碼（工作台不顯示代碼，代碼只出現在 Teams 回覆裡 [原始碼，`native_teams_relay.py:736-749`]），所以實際上很難觸發。
- **建議的範圍規則**（實作時改 `_decide`，並依 `wait` 一律套用，不要只改找卡、卻讓 `TeamsPending` 把背景卡繞過去）：
  - 互動卡：照現狀，屬於這段對話或 `TeamsPending` 記著的回合。
  - 背景卡：**只認這個 relay 已經對這位主人送出完整內容的卡**，也就是第 5 節的通知列 `state = sent` 且 `shown = true`，而且通知列記的 relay 等於這次呼叫的 relay。不在這個範圍的背景卡回「這一步需要你批准，請到工作台處理」。這同時解決兩件事：告警回合的卡找得到；排程接在 Teams 對話上、但沒經通知顯示完整內容的背景卡，不能在 Teams 盲批。
  - 背景卡只在一對一聊天找得到（relay 只在一對一聊天的請求帶 `X-FA-Relay-Ack: 1`）；群組聊天與 Copilot 視窗一律回「請到工作台處理」（2026-12-04 實作第五片時補上）。
  - 「沒有對話也沒有記著的回合」的提早拒絕，要讓「已通知且完整顯示的卡」也能通過。
  - 排程提案卡不會是背景卡（背景回合本來就不會出，「現況」第 7 點）。互動回合的排程提案卡 2026-12-15 起可在 Teams 批准，見下面「不在本次決定範圍的卡」。
- **今天批准之後就會寫 `TeamsPending`，第一版必須關掉這條路。** `/decisions` 寫入決定後，`decision()` 一律呼叫 `_settle`；回合還沒結束且這則請求帶 `X-FA-Relay-Ack: 1`（Activity 版個人聊天都會帶）時，就會把這個 RID 記進 `TeamsPending` [原始碼，`native_teams_relay.py:497, 547-553, 1047`；`src/fa-teams-relay/README.md:30`]。所以不是「可以選要不要記」，而是現況已經會記。後果是：背景回合的結果會等到主人下一則 Teams 訊息才附上 [紀錄，`docs/teams-chat-design.md:160-162`]。Neal 21:00 決定結果要回到 Teams，但本文的主路徑是主動送出（下面「在 Teams 批准之後回什麼」），不是等主人下一則訊息；兩條都開會送兩次。另外，`recorded` 還會讓同一回合後來出的其他卡用代碼對得上 [原始碼，`native_teams_relay.py:635`]；`_earlier` 會把後面在等的卡印成只有 60 字工具名的代碼 [原始碼，同檔 `:618`]，和「只給完整顯示過的卡代碼」相反。第一版對背景卡不寫 `TeamsPending`，`_decide` 的範圍規則依 `wait` 一律套用。結果改走下面的 `ResultNotice`。待驗見 N12。

#### 和工作台同步：同一張卡、同一個寫入，先寫入的勝出

- 兩邊寫的是同一張卡、同一個 `NativeHitlDecision`、同一條 CAS 路徑（「現況」第 8 點）。沒有 Teams 專用的第二份狀態。
- **先寫入的是權威**：卡片狀態從 `pending` 變成 `allow` 或 `deny` 只會成功一次；晚到的那一邊得到 409 `NATIVE_HITL_STATE_CONFLICT`，或在 CAS 上輸掉得到 412 `BEHAVIOR_CONFLICT` [原始碼，`native_hitl.py:925-929`；`native_teams_relay.py:660-669`]。
- **Teams 這邊怎麼安全失敗**：`/decisions` 寫入失敗後讀回卡片，依已存的結果回固定文字。同一個選擇已存，回原本的成功結果（工作台的「依規則允許」也算允許）；相反選擇回「這個項目已處理過。」（2026-12-25 起說出當時的決定，見[補充](#held-card)）；已過期或回合中斷回「這個項目已過期。」（2026-12-26 起回合中斷另說已經關閉，見[補充](#card-update)）；規則已放行而開始執行回「這個項目已處理過。」[原始碼，`native_teams_relay.py:673-690`；紀錄，`docs/teams-chat-design.md:173`]。輸掉 CAS 而卡片仍在等時，回「這次沒有送成，請再傳一次同樣的指令。」[紀錄，同檔 `:174`；原始碼，`native_teams_relay.py:667-669`]。
- **工作台這邊**：工作台的決定寫入走同一個 store，晚到時同樣拿到已處理或已過期，讀回卡片的終態 [原始碼，`native_hitl.py:908-929`]。
- **工具只執行一次**：允許只建立一筆 create-only 的一次性授權；Hosted 讀到後才走 `/authorize`，同一張卡過了授權點再來就回 `NATIVE_HITL_ALREADY_AUTHORIZED` [原始碼，`native_hitl.py:916, 944-950, 1008`]。不論決定從哪一邊來，都不重放工具。
- **通知去重和批准去重分開**：通知可能因為結果未知多送一則（第 5 節），但同一張卡的批准仍只有一次。多收一則通知、打兩次同一個代碼，第二次只讀回已存結果。

#### 在 Teams 批准之後回什麼：結果也回到 Teams（Neal 2026-12-03 21:00 已決定）

Neal 決定背景卡在 Teams 批准後，回合結果也要回到 Teams，不只回「已允許，結果在工作台。」。下面是做法。

**現況，照實寫**：

- `/decisions` 寫入決定後回原回合的狀態。relay 每 3 秒重送同一個 body，最多等 280 秒；回合在這段時間內結束，這則「允許 代碼」的最終回覆就是回合的完整結果 [原始碼，`src/fa-teams-relay/main.py:44-46, 90-113, 138-141`；`native_teams_relay.py:493-499, 697-699`]。110 秒是舊 Responses 版的上限 [紀錄，`docs/teams-chat-design.md:142, 175`]，本功能接的是 Activity 版，不要再用 110。開文件 PR 時一併清理設計文件裡仍寫 110 秒輪詢的句子。
- 280 秒到了回合還在跑，relay 送出 API 最後一次回的 `running` 文字 [原始碼，`src/fa-teams-relay/main.py:110-112`]。現況這時會寫 `TeamsPending`，結果等主人下一則訊息才附上（上一小節）。
- 這則最終回覆本身沒有長度上限：`_reply` 回完整結果，`_compose` 只裁「先前的回覆」，不裁這則自己的回覆 [原始碼，`native_teams_relay.py:698-699, 770-771, 788-789`]。24,000 bytes 的上限今天只管附上的舊回覆 [紀錄，`docs/teams-chat-design.md:164`]。
- 拒絕時回合還在跑，回「已拒絕，這一步沒有執行。」；回合若在 280 秒內已結束，現況回的是回合結果 [原始碼，`native_teams_relay.py:115, 494-496`]。（2026-12-26 起，主人自己回合的卡改成等回合的回覆，見[補充](#deny-result)；背景卡照本節。）

**一句話**：結果回到主人和助理的個人聊天，主路徑是 relay 主動送訊，和第 1 節的通知同一條 `invocations` 到 `continue_conversation` 的路。只有一個例外：Teams 那則「允許 代碼」的 relay 請求還在 280 秒內、回合已經結束，結果就當那則請求的最終回覆，不再主動送一則。不用 `TeamsPending` 等主人下一則訊息。

##### 什麼時候送、送到哪

| 情況 | 結果去哪 | 誰送 |
|---|---|---|
| 在 Teams 允許，回合在那則請求的 280 秒內結束 | 同一段個人聊天，當這則「允許 代碼」的最終回覆 | 現況的 `/decisions` 輪詢；不另送 |
| 在 Teams 允許，280 秒到了回合還在跑 | relay 先回「已允許，這一輪還在跑；完成後結果會送到這段聊天，也可以先到工作台看。」，回合結束後再送一則結果 | relay 主動送訊 |
| 這張卡已經對 Teams 送過通知（`CardNotice` 為 `sent`），主人在工作台允許 | 同一段個人聊天，送一則結果 | relay 主動送訊 |
| 主人全程在工作台批准，這張卡從沒對 Teams 送過通知 | 只在工作台。主人沒在 Teams 看過這件事，不主動送一則主人沒預期的結果 | 不送 |
| 沒有 `TeamsReach`，或這個 Agent 沒有登錄主動通知用的 relay（第 1 節） | 只在工作台 | 不送 |
| 拒絕（任一邊） | 只在工作台。Teams 拒絕時，那則請求只回「已拒絕，這一步沒有執行。」 | 不送 |

- 不論從哪一邊批准，工作台都看得到結果，這是現況，不改。
- 結果是**每個回合一則**，不是每張卡一則。同一個回合的多張背景卡，只要有一張符合上表的「送」，回合結束時就送一次。
- 拒絕不啟動結果通道：結果通道只在「有一張卡被允許、而且回合有結果要交付」時啟動。對背景卡，`/decisions` 的拒絕一律只回「已拒絕，這一步沒有執行。」，即使回合已在 280 秒內結束也不附結果，和「拒絕不送結果」一致。這改了現況拒絕時的行為（上面最後一點）。
- 回合結束但沒有完成（`unknown`）時，送的是現況 `/decisions` 會回的同一句固定文字「這一輪沒有完成，請到工作台查看。」[原始碼，`native_teams_relay.py:107, 697, 706`]，不是空白。兩條路送出的**這個回合的結果段落**相同（「如果這則請求還在等，本則結果會是什麼」）。280 秒內的 inline 回覆仍會經過 `_settle`；個人聊天且 `catch_up` 為真時，可能把 `TeamsPending` 裡其他互動回合的舊回覆接在後面 [原始碼，`native_teams_relay.py:559-600`]。主動送訊那條路不接舊回覆。去重比對的是這個回合的結果段落，不是整則訊息。
- 允許之後回合又出了一張背景卡時，`/decisions` 現況會用 `_approval_text` 印出新卡的代碼，只有 60 字工具名 [原始碼，`native_teams_relay.py:700-704, 736-749`]。對背景回合改成回「這一輪又有一步需要你批准，內容和代碼會另外送到這裡；也可以到工作台處理。」，新卡由第 1 節在 60 秒後通知，代碼只出現在完整顯示過內容的通知裡。

##### 誰觸發：沿用回合終態的既有接點，Hosted 只報識別

- **既有接點**：回合到達終態時，Hosted 的 `on_terminal` 依序做結果轉送、用量回報，再呼叫 `executor.notify_terminal` [原始碼，`native_sdk.py:1472-1487, 1514`]。`notify_terminal` 呼叫 `NativeHitlRuntime.finish_turn`，它向 API 寫這個回合的 `/end`，再關掉沒處理完的卡 [原始碼，`native_sdk.py:1366-1378`；`native_hitl_runtime.py:1014-1053`]。這些都在官方 task `fa-native-terminal-notification-v1` 裡跑：`on_terminal` 丟出任何例外，task 就重跑，最多 10 次，間隔從 1 秒起每次乘 3、上限 3600 秒；每一步以 RID 冪等，重跑只會重做已做過的步驟 [原始碼，`native_turns.py:491-493, 517-535, 1713-1717`；`native_sdk.py:1475-1476`]。
- **建議**：不要把事件寫進 `finish_turn` 本體。`finish_turn` 除了 `notify_terminal`，還會被 `NativeHitlRuntime.close()` 呼叫：`close()` 掛在回合 `_run` 的 `AsyncExitStack` 上，在回條還沒標成 `completed` 或 `unknown` 之前就會執行，而且會吞掉所有 `Problem` [原始碼，`native_hitl_runtime.py:1009-1011`；`native_sdk.py:1030`]。左遺回合收尾也會呼叫它。若在 `finish_turn` 裡送事件，那時回條往往還是 `started`，API 依自己讀回條確認終態會拒收，正常收尾還會多打一次無效請求。正確接點是：`notify_terminal` **已經呼叫完** `finish_turn` 與各 `provider.on_terminal` 之後，而且回條已入終態，才送「結果可送」事件 [原始碼，`native_sdk.py:1366-1380`]。若這是背景回合而且出過工具批准卡，Hosted 向 API 一條新路由（名稱實作時定）送出。路由用 Agent token，和 `/end` 一樣是 Agent 可呼叫的 HITL 路由 [原始碼，`native_hitl_api.py:201`，`owner=False`]。body 只有回合識別（`agent_id`、`conversation_id`、`request_id`，即 `NativeHitlTurn`），不帶結果文字、對話位址或收件人。
- **API 不信 Hosted 的說法**：API 核對呼叫者的 Agent 等於回合的 `agent_id`，自己讀回條確認回合已到終態，結果文字也自己讀：用和 `/decisions` 相同的讀法，讀完整結果並核對長度與 sha256 [原始碼，`native_teams_relay.py:709-724`]。
- **為什麼不直接用 `/end`**：`/end` 的 ID 每個回合固定，重送只讀回第一次的結果 [原始碼，`native_hitl_runtime.py:1014-1018`；`native_hitl.py:39`]，沒辦法回「Teams 那邊還在等，稍後再來」；而且 `/end` 是 HITL 的控制寫入，讓它的成敗受 Teams 狀態影響不值得。新路由讓 `/end` 保持原樣。
- **錯誤怎麼處理**：404（新 Hosted 打到舊 API）與其他 4xx 只記 log、不丟（2026-12-04 實作：412、429 和 5xx 一樣稍後再報，因為每次送出都先搶 `ResultNotice` 的 ETag claim，同一次 claim 的租約內重報不會重送；relay 結果不明時，租約過後下一次回報會再送，最多 3 次，見界線 7）；5xx 或逾時往外丟，讓終態通知 task 重跑。API 回 `inline` 或 `sending`（下一小節）時也要讓 Hosted 稍後重送同一個事件，直到 API 回 `sent`、`gave_up` 或「不必送」。這段等待**不要**複用 `on_terminal` 丟一般例外的寫法：那個路徑會記 `FA_NATIVE_USAGE_PENDING` 並重跑整個 `fa-native-terminal-notification-v1`（含用量回報與 `finish_turn`）[原始碼，`native_turns.py:1713-1717`]。`inline` 在 280 秒內完成的回合裡很常見（事件常比 relay 的 3 秒輪詢早到），不該變成用量告警。實作時用專屬例外與 log 代碼，只重送「結果可送」這一步，而且不要放在 `finish_turn` 的 `except Problem` 裡（那裡只對 5xx 或 `BEHAVIOR_CONFLICT` 重新丟出，`inline`／`sending` 會被吞掉）[原始碼，`native_hitl_runtime.py:1050-1053`]。
- **best effort 的意思**：回合的回條在事件送出之前已經是 `completed`，事件失敗不會改它。最壞情況是重跑 10 次仍未確認，回條被記上 `notification_error = NATIVE_POST_TURN_UNKNOWN` [原始碼，`native_turns.py:533-535, 542-552`]；這和今天 `/end` 一直 5xx 的後果相同，回合結果仍在工作台。`inline` 最多持續到那則請求的 280 秒加 30 秒，task 的重送間隔累計到第 6 次約 364 秒，所以正常情況下 6 次以內就收斂 [推論]。
- **回合交給接續（continuation）時**：`notify_terminal` 看到 handoff 就只關卡、不呼叫 `finish_turn` [原始碼，`native_sdk.py:1369-1375`]，所以原回合不送「結果可送」事件。接續回合結束時要怎麼對回原回合的 `ResultNotice`，本文沒有讀 `native_continuations.py` [未讀]，實作時確認（N18）。
- **Hosted 不碰 Teams**：送訊身分與對話位址都不進 VM，理由和第 1 節相同 [原始碼，`realtime_push.py:3-4`]。
- **界線 9**：落在「入口與去重」與「跨 VM 轉送」，和第 1 節的逾時事件同一種形狀；不是排程時鐘，也不經 ADR-0018 的 Azure Monitor 入口。

##### 不重複：一個回合一列 `ResultNotice`，和 `CardNotice` 分開

資料形狀見第 5 節。這裡講兩條路怎麼分工：

- **Teams 允許時（`/decisions`）**：寫入允許（或之後的輪詢讀回同一個允許）時，create-only 建立 `ResultNotice`，`state = inline`，`until` 設為現在加 280 秒，`by` 記這則 Teams 訊息的 `tr-` key。relay 的 280 秒從它收到訊息時開始算，早於 API 第一次看到這則請求 [原始碼，`src/fa-teams-relay/main.py:95`]，所以若這則請求一直輪詢到上限，過了 `until`，relay 一定已經不再輪詢。列已經在：`inline` 而 `by` 是別則訊息（同一回合的另一張卡又在 Teams 允許），用 ETag CAS 把 `until` 延到這則的 280 秒、`by` 換成這則；`sending`、`sent`、`gave_up` 都不動。
- **這則請求提前結束、還沒附上結果時，立刻解除 `inline`。** relay 把 `done`、`needs_approval`、`busy`、`refused`、`failed` 都當成最終狀態，會結束輪詢且不再打 `/acks` [原始碼，`src/fa-teams-relay/main.py:47, 98-100`]。典型情況是：在 Teams 允許卡 A 之後，回合又出了卡 B，`/decisions` 回 `needs_approval`，那則請求立刻結束。若 `ResultNotice` 仍停在 `inline`、`until` 還是 A 的 280 秒，主人接著在工作台允許 B、回合很快結束，Hosted 的事件會一直拿到 `inline`，結果平白多等最多約 310 秒。因此：`/decisions` 對 `by` 這則訊息回出「非 `done`、也沒附本回合結果」的最終狀態時，若列仍是 `inline` 且 `by` 等於這則請求，立刻用 ETag CAS 把 `until` 縮到過去（或改成 `pending`），讓稍後的「結果可送」事件可以直接進入 `sending` 並主動送出。
- **輪詢讀到回合已結束**：列是 `inline`，回上一小節的結果文字，並把回合 RID 放進 `confirm`。relay 在 `send_activity` 成功後照常打 `/acks` [原始碼，`src/fa-teams-relay/main.py:176-181`]；API 的 `ack` 今天只清 `TeamsPending`、忽略其他 ID [原始碼，`native_teams_relay.py:514-529`]，改成也把這個 RID 的 `ResultNotice` 從 `inline` CAS 成 `sent`（`via = reply`）。relay 不用改。列已經是 `sending` 或 `sent`，這則只回「已允許。結果另外送到這段聊天。」，不再附結果。
- **`confirm` 要另外帶上**：`_settle` 今天只把 `TeamsPending` 記著的 RID 放進 `confirm` [原始碼，`native_teams_relay.py:565, 597`]。背景卡不寫 `TeamsPending`，所以實作時要另外把這個 RID 放進去。
- **280 秒到了回合還在跑**：relay 送出最後一次的 `running` 文字。背景卡的這句改成「已允許，這一輪還在跑；完成後結果會送到這段聊天，也可以先到工作台看。」，前提是這個 Agent 有登錄主動通知的 relay 而且有 `TeamsReach`；不然回「已允許，這一輪還在跑，完成後結果在工作台。」。這和 `_settle` 只在真的記下來時才承諾「附在下一則」是同一個原則 [原始碼，`native_teams_relay.py:556-558`]。
- **「結果可送」事件到了**：
  1. 讀 `ResultNotice`。沒有這一列時，看這個回合的工具批准卡：有一張的 `CardNotice` 是 `sent`、而且卡片存的決定是允許（`allow_once` 或 `allow_rule`），才 create-only 建立 `state = sending`、`attempts = 1`，回 202 `sending`，喚醒 relay。都不符合就回 202「不必送」，什麼都不寫。create-only 失敗就當成「已有」。
  2. `inline` 而現在早於 `until` 加 30 秒：回 202 `inline`，不送。30 秒留給 relay 送出最終回覆和打 `/acks`（ack 只試一次、5 秒 [原始碼，`src/fa-teams-relay/main.py:36-37`]）。
  3. `inline` 而已過 `until` 加 30 秒：relay 沒送到、沒 ack，或回合在 relay 最後一次輪詢之後才結束。用 ETag CAS 改成 `sending`、`attempts = 1`，喚醒 relay。
  4. `sending`：和第 5 節的 `CardNotice` 同一套租約，120 秒內不動；超過 120 秒且 `attempts` 小於 3 就加一再喚醒；到 3 次標 `gave_up`（`failed`）。
  5. `sent` 或 `gave_up`：回 202 和這個狀態，什麼都不做。
- **主動送出的結果**：沒有 `TeamsReach` 標 `gave_up`（`no_reference`）；relay 回 403 且 `subCode` 為 `MessageWritesBlocked` 或 `ForbiddenOperationException` 標 `gave_up`（`blocked`），不重試 [文件，send-proactive-messages]；relay 回報 `continue_conversation` 成功後才 CAS 標 `sent`（`via = proactive`），和第 5 節第 7 步相同。目標是主人現在收通知的地方（2026-12-28 改，見 [ADR-0006 的 Slack 補充](0006-team-trust-boundary-grokbot-mode.md#slack-entry)）：原本要和 `ResultNotice` 記的 `relay_oid` 相同才送，所以卡片送出後主人在 Teams 和 Slack 之間切換，結果就只留在工作台。代價：在 Teams 按了允許、回合還在跑時才切換的話，結果會到新的地方，不是按下的那段聊天。
- **還會重複的一種情況**：relay 已把最終回覆送進 Teams，但 `/acks` 沒送到。`ResultNotice` 停在 `inline`，過了 `until` 加 30 秒後主動送訊會再送一次。這是刻意的取捨，和 `TeamsPending` 相同：「寧可罕見地重複，也不遺失」[紀錄，`docs/teams-chat-design.md:166`]。送出結果不明後重試也一樣。主人在這中間切換通知去處時，第二則會到新的地方。重複的只是一則結果文字，不重放任何工具。

##### 長度：API 事先算，太長就送開頭和工作台連結

- 上限沿用 relay 既有的保守值：整則訊息以 UTF-16 計不超過 24,000 bytes [原始碼，`native_teams_relay.py:89-91, 757-758`；紀錄，`docs/teams-chat-design.md:164`]。
- API 在交給 relay 之前，依固定格式組好整則文字並計算大小。開頭一行說明是哪個回合：「先前批准的背景工作已完成（「原訊息前 30 字」）：」，沿用補上先前回覆時取前 30 字的寫法 [原始碼，`native_teams_relay.py:623-624`]；接著是結果。放得下就送完整結果，`shape = full`。
- 放不下就送開頭，`shape = summary`：從結果開頭取不超過 4,000 bytes（UTF-16，約 2,000 個中文字），切在最後一個段落空行；同一段太長就切在最後一個換行，再不行切在最後一個「。」；不從一行或一句的中間切。後面接固定一句「（以上是開頭；完整內容在工作台：〈工作台連結〉）」。4,000 bytes 是建議值，理由是手機上讀得完；實作時可調 [推論]。
- 這和 `_compose` 今天對舊回覆的裁法不同：那裡依 bytes 直接切，再接「……（太長，完整內容在工作台）」[原始碼，`native_teams_relay.py:96, 776-780`]，可能切在句子中間。
- 「摘要」不叫模型：API 不做模型呼叫（界線 9），relay 也不跑模型。開頭加連結是 API 用固定規則做得到的最短可讀版本。
- 280 秒內的最終回覆和主動送訊用**同一個組字函式**，所以兩條路對同一個回合送的字一樣。互動回合的回覆照現況，不套這條規則（本文不改互動卡）。
- **工作台連結從哪來**：API 目前讀不到工作台網址。`FA_CONSOLE_URL` 只出現在 azd 部署腳本 [原始碼，`deploy/azd/fa_azd.py:915`]。第 3 節的批准卡通知也要這個網址，實作時給 API 加一個設定。

##### 考慮過的其他做法

| 做法 | 為什麼不選 |
|---|---|
| 用 `TeamsPending`，等主人下一則訊息再附上結果 | 主人不說話就永遠收不到，和「結果回到 Teams」的用意不符；而且背景卡寫 `TeamsPending` 會讓後面的卡用代碼對得上（上一小節）。第一版對背景卡不寫 |
| 不管 280 秒，結果一律主動送 | 回合在 280 秒內結束時，那則「允許 代碼」的最終回覆本來就會帶結果，再主動送一則就是重複；若把那則改成只回「已允許」，主人要多看一則訊息 |
| Hosted 自己送進 Teams | 送訊身分與對話位址不進 VM（第 1 節） |
| 喚醒同一個 FA Agent 開回合送結果 | 要叫模型、要排佇列，和第 1 節不喚醒同一個 Agent 的理由相同 |

#### 不在本次決定範圍的卡

- **排程提案卡**：背景回合不會出（「現況」第 7 點）。互動回合的提案卡原本只能在工作台，因為允許時要先寫排程定義；Neal 2026-12-15 決定開放：Teams 的允許和工作台 `/decisions` 一樣，經同一個 `RoutineProposalDecisions` 把定義和決定放在同一次寫入，回覆用白話列出排程與內容（本 ADR 第 3 節「看得見」；2026-12-24 起個人聊天改在卡片上，見[補充](#readable-steps)）[紀錄，`docs/teams-chat-design.md` 批准一段]。
- **Connect 卡**：背景回合沒有真人原話時不會出 [原始碼，`native_toolbox.py:736-738`]。
- **提問卡（`ask_user`）**：告警與排程回合從 #1440 起不再乾等提問卡過期。`FA_NATIVE_HITL_CARD_NOTICE=1` 而且 Hosted 的 `FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS` 大於 0（程式預設 0，dev 設 300）時，問題送到主人的 Teams 個人聊天，最多等這麼多秒（見[補充：告警與排程回合的提問送到 Teams](#unattended-question)）；旗標關、或秒數是 0（沒設也是 0）時，`NativeHitlRuntime.user_input` 直接拒絕。兩種情況沒有回答時，模型都讀到「使用者無法回應」後用手上資料收尾，告警回合的回覆照[告警結果通知](#alert-result-notice)送到 Teams（`FA_ALERT_RESULT_NOTICE=1` 時）。#1440 之前會建成 600 秒的 background 提問卡：只列在工作台的 Team 待辦、不送到 Teams，告警時沒人在看工作台，回合就乾等到過期。互動回合與其他 Agent 送來的回合不變，提問仍只在工作台回答（2026-12-11 起互動提問也顯示在 Teams 回覆、可打字回答，2026-12-25 起還有選項按鈕，見[補充](#unattended-question)）；`/decisions` 本來也不收提問回答 [紀錄，`docs/teams-chat-design.md:172`]。

### 4. 期限：維持 600 秒（已決定）

Neal 2026-12-03 決定 600 秒不變。`FA_NATIVE_HITL_TTL_SECONDS` 不改，dev、stage、azd 預設維持現值（「現況」第 6 點）。

初稿列過的延長代價仍是這個決定的背景，記在這裡供以後重新討論：

- **Hosted 等待**：卡片開著的期間，回合一直在輪詢，佔著這位 Agent 的佇列（「現況」第 4、5 點）。600 秒改成 3600 秒，最壞情況是助理一小時不能回話。
- **排程與告警的忙碌**：間隔排程最短 15 分鐘 [紀錄，`docs/progress.md:104`]，期限超過間隔時下一輪撞上同一個排程的忙碌判斷 [紀錄，`docs/adr/0018-alert-ingress-push.md:107`]；ADR-0018「每個綁定同時最多一個未完成的 Fired 回合」[紀錄，同檔 `:102-103`]，卡等越久，被標成「未開回合：綁定忙碌」的告警越多。
- **費用**：等卡時不叫模型，成本主要是 VM 醒著：stage 閒置 3600 秒才回收，dev 900 秒 [原始碼，`deploy/stage/stage.json:19`；`deploy/dev/dev.json:20`]，等卡中的回合不算閒置 [推論]。

**和 60 秒的關係（已決定）**：通知在卡片等滿 60 秒後才送，主人收到時約剩 540 秒，再扣掉送達的時間 [推論]。選 60 秒的理由見第 1 節。

另一條路已經在用：讓這一步不需要卡。12-03 x-daily-digest 改加自動允許規則 [紀錄，`docs/progress.md:33`]。排程回合只依 Team 規則放行，「自動放行」規則明確涵蓋才放行 [原始碼，`native_hitl_runtime.py:620-632`]。對可預期的唯讀步驟，加規則比通知有效；對 ADR-0019 的寫入，Neal 已決定每次出卡，不適用。

### 5. 怎麼避免重複通知：每張卡一筆通知列，每個回合一筆結果列，CAS 認領，成功才標已送（已決定）

Neal 2026-12-03 21:00 決定照初稿的預設（「已決定」第 5 項）：每張卡最多成功通知一次；送出結果未知時最多再試 2 次，合計 3 次；同一分鐘、同一 Agent 的多張卡合成一則；不同 Agent 不合併；卡片過期或已處理後不另外通知。觸發方式改成事件後，條件不變，只是推動者從時鐘的 tick 換成 Hosted 的事件。結果送出的去重（`ResultNotice`）是第 3 節的設計，同樣照「最多成功一次、結果未知最多合計 3 次」。

**資料形狀**（設計用，不是程式）：

```text
CardNotice                        # API Table，卡片所屬 Team 的 partition，一張卡一列
  key        hn-<sha256(pending_id)[:40]>   # 和卡片 ID 一對一，不含時間，不會因重送而換
  pending_id 卡片 ID
  agent_id   卡片所屬 Agent
  relay_oid  送出這則通知的 relay；/decisions 用它判斷背景卡是否「已在這個 relay 完整顯示」
  shown      這則通知是否附了這張卡的代碼（完整內容放得下才是 true）
  state      sending | sent | gave_up
  attempts   已送出的次數，上限 3
  lease_at   這次認領的時間；超過 120 秒沒結果就算放棄這次認領
  sent_at    relay 回報送出成功的時間（只在 sent）
  reason     gave_up 的原因：no_reference | blocked | expired | failed

TeamsReach                        # API Table，Team partition，每個 relay＋Agent＋主人一列
  key        tz-<sha256(relay_oid | agent_id | 主人 oid)[:40]>
  reference  最近一次個人聊天的對話位址（serviceUrl、conversation id、bot id、租用戶）
  at         更新時間；只用 ETag CAS 改，不刪

ResultNotice                      # API Table，Team partition，一個背景回合一列（第 3 節）
  key        hr-<sha256(request_id)[:40]>   # 和回合 RID 一對一，不含時間；前綴和 CardNotice 不同
  request_id 回合 RID
  agent_id   回合所屬 Agent
  relay_oid  送結果的 relay：Teams 允許時是處理 /decisions 的 relay，工作台允許時取 CardNotice 的 relay_oid；
             主動送出後改記實際送出的那個
  state      inline | sending | sent | gave_up
  until      inline 時：Teams 那則「允許 代碼」的 relay 最晚等到的時間（API 第一次看到它＋280 秒）
  by         inline 時：那則 Teams 訊息的 tr- key；換成別則訊息時才延長 until
  attempts   主動送出的次數，上限 3
  lease_at   sending 的認領時間；超過 120 秒沒結果就算放棄這次認領
  via        sent 時：reply（280 秒內的最終回覆，relay ack 後標）| proactive（主動送訊成功後標）
  shape      full | summary（API 事先算好）
  sent_at    標 sent 的時間
  reason     gave_up 的原因：no_reference | blocked | failed
```

第 3 節的範圍規則看的是 `CardNotice` 的 `state = sent` 而且 `shown = true`。

**兩種列分開，不互相覆蓋**：`CardNotice` 以卡片 ID 為 key，記「批准卡通知」；`ResultNotice` 以回合 RID 為 key，記「回合結果」。兩者 key 前綴不同、各自只由自己的流程寫。結果流程只**讀** `CardNotice`（判斷工作台允許時要不要送 Teams、送給哪個 relay），從不改它；通知流程從不讀寫 `ResultNotice`。一張卡的通知 `sent` 之後，回合結果不論送成或放棄，都不會把通知改回別的狀態，反之亦然。

**收到一個事件時的流程**：

1. 讀卡片：呼叫者的 Agent 等於卡片的 `agent_id`、`wait` 是 `background`、狀態 `pending`、還沒過期。身分或種類不符回錯誤，不寫任何東西；但 Hosted 端仍不當成工具失敗（見第 1 節「best effort」）。**還未滿 60 秒**（以 API 保存的建立時間計，不信 Hosted 的時鐘）不回錯誤，回 202 並帶「還不到時間」，讓 Hosted 稍後再送。
2. 先看已有的 `CardNotice`（必須在「距到期不到 60 秒就放棄」之前，以免覆蓋已送出的列）：
   - `sent` 或 `gave_up`：回 202 和這個狀態，什麼都不做，Hosted 收到後不再送。**每張卡最多成功通知一次，不送第二次提醒。** 即使此時距到期已不到 60 秒，也不把 `sent` 改成 `gave_up`，主人仍可用已收到的代碼批准。
   - `sending` 而且 `lease_at` 未滿 120 秒：回 202，什麼都不做。
   - `sending` 而且 `lease_at` 超過 120 秒：若距到期已不到 60 秒，用 ETag CAS 標 `gave_up`（`expired`），回 202；否則 `attempts` 小於 3 就加一、更新 `lease_at`，再喚醒一次，到 3 次就標 `gave_up`（`failed`）。
3. 還沒有 `CardNotice`：若距到期不到 60 秒，回 202 並 create-only 寫入 `gave_up`（`expired`），讓 Hosted 停止重送 [推論：主人來不及]。否則 create-only 寫入 `sending`、`attempts=1`，回 202，然後喚醒 relay。寫入失敗（別的 API 副本先建了）就當成上一步的「已有」。這是界線 5 的「單一編輯者」：誰建成那一列，誰送 [紀錄，`AGENTS.md:37`]。
4. **合併**：喚醒 relay 時，API 讀「開著的卡」列（只在這個事件發生時讀一次，不是定時掃描）。這列本身沒有 `agent_id` 也沒有 `wait` [原始碼，`native_hitl.py:122-135`]，所以要先掃該 Team 尚未到期的範圍，再逐張讀回卡片，只留同一 `agent_id`、`wait = background`、狀態 `pending`、**已等滿 60 秒**、距到期不少於 60 秒、還沒有 `CardNotice`、建立時間和觸發這次事件的卡相差 60 秒以內的卡。符合的卡一起 create-only 建立通知列，與觸發卡合成一則訊息。最多 5 張附代碼（`shown = true`）；其餘在同一則寫「還有 K 張，請到工作台看」，同樣建立 `CardNotice`，但 `shown = false`，送出成功後標 `sent`，不能在 Teams 批准。那些卡之後由自己的 Hosted 送來的事件，會在第 2 步讀到已有的列。不同 Agent 的卡不合併，各自由自己的 relay 送到該助理的個人聊天 [紀錄，`docs/teams-chat-design.md:188`；`docs/teams-activity-relay-plan.md:299`]。目標 relay 用第 1 節的 `agent_id → (relay_oid, invocations_url)` 對照，找不到就走下一步的 `no_reference`。
5. 找不到 `TeamsReach`：標 `gave_up`（`no_reference`），只記 log，不送。
6. relay 回 Teams 的 403，且 `subCode` 為 `MessageWritesBlocked` 或 `ForbiddenOperationException`：標 `gave_up`（`blocked`），不重試 [文件，send-proactive-messages]。429、412、502、504 的短退避在 relay 單次請求內處理（幾秒內）；只有逾時或結果未知，才交給 120 秒租約，由 Hosted 下一次事件再試。
7. relay 回「已送出」：CAS 標 `sent`，並寫入呼叫前就算好的 `shown`。**只在 relay 確認 `continue_conversation` 成功之後才標**，和 `TeamsPending` 的 ack 一樣：relay 先 `send_activity` 成功，才打 `/acks`，API 才清紀錄 [原始碼，`src/fa-teams-relay/README.md:34-36`；紀錄，`docs/teams-chat-design.md:165`]。relay 不回報、也不改 `shown`。
8. 喚醒 relay 前再重讀一次卡片：若已被處理或過期，不送，把既有 `CardNotice` 標成 `gave_up`（`expired`）。重試中的 `sending` 列也走這一步。

**為什麼這樣對齊既有慣例**：

- **界線 5**：通知列是新的一列，不改卡片、批准、digest 或「開著的卡」列；卡片仍是唯一的權威 [紀錄，`AGENTS.md:37`；原始碼，`native_hitl.py:123`]。
- **界線 7**：「送出成功」只證明 relay 交給了 Teams，不證明主人看到 [紀錄，`AGENTS.md:39`]。結果未知時，在同一張卡的範圍內最多再送 2 次，而不是永遠不重送。這是刻意的取捨，和 `TeamsPending` 相同：「寧可罕見地重複，也不遺失」[紀錄，`docs/teams-chat-design.md:166`]。重複的只是一則提醒，不會重複任何操作；批准仍只寫入一次（第 3 節）。
- **可重送**：事件以卡片 ID 為 key，Hosted 送幾次、API 在哪一步重啟，都從「卡片現在的狀態」與「通知列的狀態」重新推導，收斂到同樣的結果 [推論]。
- **上限**：每張卡最多 3 次送出。同一 Agent 的個人聊天，因為同一 Agent 一次只有一個回合在等卡（「現況」第 5 點），通知量受回合數限制；同一回合的平行工具呼叫才會同時出多張卡，由合併那一步處理。真正的硬上限是官方每段對話每小時 1800 次 [文件，rate-limit]。
- 卡片過期或被處理後，這一版**不送**「已過期」或「已處理」的後續訊息（2026-12-26 起改原本那張卡，仍不另送訊息，見[補充](#card-update)）。回合結果另照第 3 節的 `ResultNotice` 處理：每個回合最多成功送一次，主動送出最多合計 3 次。
- **界線 5、7 也套在 `ResultNotice` 上**：它是新的一列，不改回條、卡片或批准；`sent` 只證明 relay 把訊息交給了 Teams（`via = reply` 時是 relay 在 `send_activity` 成功後 ack），不證明主人看到。

<a id="alert-result-notice"></a>
## 補充：告警回合結果通知（Neal 2026-12-05 決定；程式預設關，stage 第 69 版起已開，還沒實測）

**背景**：2026-12-05 在 stage 觀察到一個告警回合結束，回條 `delivered=false`，Teams 沒有任何訊息。第 3 節的結果只在「有一張背景卡在 Teams 看過、而且被允許」時送；沒出卡的告警回合（大多數告警回合都是唯讀查詢）永遠到不了 Teams，主人沒開工作台就看不到 [ADR-0018 第 5 節](0018-alert-ingress-push.md)。

**決定**：每個告警回合（[ADR-0018](0018-alert-ingress-push.md)，回合來源是排程、`routine.alert` 有值）結束時，API 經這個 Agent 登錄的主動通知 relay，在主人的 Teams 個人聊天送**一則**短結果，不論回合有沒有出卡。這是第 3 節表格「主人全程在工作台批准，這張卡從沒對 Teams 送過通知 → 不送」的例外，只適用告警回合：告警本身就是要主人知道的事。

- **旗標**：`FA_ALERT_RESULT_NOTICE=1`，只有 API 讀，預設關；只收空值、`0`、`1`，其他值 API 起不來。另要 `FA_ALERT_INGRESS=1`、Team data Table，以及這個 Agent 在 `FA_TEAMS_NOTIFY_RELAYS` 有登錄；沒登錄的 Agent 不建列、不送。不需要 `FA_NATIVE_HITL_*`；但 `FA_NATIVE_HITL_CARD_NOTICE=1` 時必須同時 `FA_NATIVE_HITL_RESULT_NOTICE=1`，否則 API 起不來：結果通知關著時，Teams 允許卡片會把結果直接當那則回覆送出、不建列，告警這一側讀不到列就會再送一次。關的時候行為和沒有這段補充時完全相同。實作的 PR（#1424）不改 `deploy/*`；stage 由第 69 版開，見 [stage 紀錄](#stage-1205)。
- **誰觸發：ADR-0018 的告警時鐘，不是 Hosted**。Hosted 的「結果可送」事件只在回合出過批准卡時才送（`native_hitl_runtime.py` 的 `NativeResultReport._raised_card`），沒出卡的告警回合沒有事件可接；要接就得改 Hosted image。API 本來就會看到告警回合結束：綁定的 `in_flight` 有值時，排程時鐘每個 tick 呼叫 `NativeAlertService.dispatch` 讀這個 RID 的回條，到 `completed`、`unknown`、`busy_refused` 才釋放綁定。結果通知就接在這裡：釋放綁定前先處理結果通知，還欠一次送出時不釋放，下一個 tick 再處理。所以 Hosted image 與 relay image 都不用改。這不是第 1 節否決的「用時鐘掃描開著的卡」：時鐘本來就在追這個告警回合，這裡沒有新的掃描。
- **不重複：沿用第 5 節的 `ResultNotice` 列**，key 是告警回合的 RID（告警 RID 本身就是根回合，`hr-`＋sha256(RID) 前 40 碼），Team data Table 的同一個 partition。列的形狀不變，沒有新表。告警這一側以 `(agent_id, 登錄的 relay_oid)` create-only 建 `sending`，之後照第 3 節的 `claim`：`sending` 租約 120 秒、最多 3 次後 `gave_up`（`failed`）；`inline`（Teams 允許卡片、結果要當那則的最終回覆）在 `until`＋30 秒內不動；`sent`、`gave_up` 原樣。卡片結果與告警結果因此共用一列，**一個回合最多送成功一則**：哪一側先建成或 CAS 成功，就由哪一側送，另一側讀到已有的列就不送。兩個 API 副本、API 重啟、Hosted 重送事件、ADR-0009 換版切點後的重讀、同一告警 webhook 重送，都落在同一列。2026-12-08 起，按建議卡開的追問回合結果也由告警時鐘用同一個協定送（key 是追問回合的根 RID，標題「…追問結果：」），和那個回合的卡片結果共用一列（[ADR-0023 補充](0023-alert-incident-lifecycle.md#followup-result)）。
- **續跑的回合**：Hosted 恢復執行中的回合時，根回合標 `unknown`，結果改由續跑（`continuation_request_id`）負責。這時根回合的 `unknown` 還不算結束：續跑意圖 `owns_outcome` 時不建列、綁定保留，每個 tick 沿續跑鏈（最多 `MAX_AUTOMATIC_CONTINUATIONS`，2 層）讀到最後一個續跑結束，才用它的結果在根回合那一列送（`result_root`）。續跑還在準備或執行時，綁定和回合執行中一樣保持忙碌；續跑意圖被擋（`blocked`）或不存在，就照 `unknown` 送「沒有完成」。
- **什麼時候釋放綁定**：列是 `sent` 或 `gave_up`（或這個 Agent 沒登錄 relay）才釋放。正常情況是同一個 tick 送完就釋放；relay 結果不明時，綁定最多多忙約 3 次租約（6 分鐘多），這段時間到的 Fired 照 ADR-0018 第 4 節存成 `binding_busy`。讀寫這一列時 Table 出錯，`dispatch` 照 ADR-0018 的做法往外丟，綁定保留、時鐘退避後再試。
- **送出**：和第 3 節同一段程式（`ResultEvents._send`）、同一個 `NotifyRelayClient`、relay 的 `invocations` body `{"kind": "result", "reference", "text"}`。relay 不用改。送到哪裡同第 3 節「主動送出的結果」。那裡沒有主人的 `TeamsReach`：標 `gave_up`（`no_reference`），只記 log，不取 token、不呼叫、不重試，回合不受影響。relay 回 `blocked`（Teams 403 `MessageWritesBlocked` 或 `ForbiddenOperationException`）：標 `gave_up`（`blocked`）。其他結果留給租約。
- **文字**（API 組，`native_result_notice.alert_text`），規則名稱與嚴重度取自 API 存的告警意圖（`AlertIntent.trigger_data.essentials` 的 `alertRule`、`severity`，入口已裁到 200 與 32 字），條件取 `monitor_condition`：

  ```text
  告警「<規則名稱>」（<嚴重度>，觸發）處理結果：
  <結果>

  工作台：<FA_WORKBENCH_URL>
  ```

  - 規則名稱空白寫「未命名規則」；嚴重度空白就省略；`Resolved` 寫「已解除」（第一版 Resolved 不開回合，所以實際都是「觸發」）。
  - 回合完成：結果不超過 4,000 UTF-16 bytes（`OPENING_BYTES`，手機讀得完）就整段放；超過就用第 3 節「長度」的同一個切法（段落空行、換行、「。」）取開頭，後接「（以上是開頭，完整內容在工作台）」；找不到切點只寫「（結果太長，完整內容在工作台）」。整則遠低於 relay 的 24,000 bytes。
  - 太長的結果若有一行以「建議下一步」開頭（前面可有 `#`、`*`、`-`、`3.`、「三、」這類標記與空白；句中提到不算），從最後這樣的一行到結尾當作建議段，放在通知最後，切在整行、不超過 1,200 bytes（`SUGGESTIONS_BYTES`）。前面照同一個切法取開頭，後接「（部分內容省略，完整內容在工作台）」再接建議段，整段仍不超過 4,000 bytes；開頭找不到切點就寫「（結果太長，完整內容在工作台）」再接建議段。沒有這樣的一行、標題下沒有任何一項放得進 1,200 bytes（只剩一個標題），就照上一點送，`shape` 都是 `summary`。**這段只在 agent 真的寫出這個標題時才有**：它來自主人在告警綁定指示裡的要求（見 ADR-0018 給模型的固定指示）；寫成「【建議下一步】」「下一步建議」或表情符號開頭的標題，會照舊只送開頭。
  - 回合沒完成（`unknown`，含 ADR-0009 的換版切點）：「這次處理沒有完成，請到工作台查看。」；`busy_refused`：「助理當時正忙，這次告警沒有處理。」。
  - 沒設 `FA_WORKBENCH_URL` 就不放「工作台：」那一行。
  - 結果文字、規則名稱與告警內容都不進 log，也不存進列。log 只有 `FA_ALERT_RESULT_NOTICE_*`（`WOKE`、`RELAY`、`GAVE_UP`、`UNSETTLED`、`LEASE_SPENT`、`SCOPE`）與狀態。
- **不送的情況**：互動回合、轉交回合都不經這條路；排程（非告警）回合走[自己的一條](#routine-result-notice)。旗標關、Agent 沒登錄 relay，都不建列。告警在送進 Hosted 前就被拒（ADR-0018 記成 `refused`，例如主人的授權已撤、綁定已改、Hosted 拒收觸發資料）沒有回合結果，Teams 也不會收到通知，只留在綁定的未處理清單。
- **界線 9**：API 只是在既有的告警入口與時鐘上多做一步「核對、去重後喚醒 relay」，Hosted 不送事件、不碰 Teams；不叫模型。
- **待驗（dev，要另外批准）**：開旗標後觸發一次真告警，看主人的個人聊天收到一則、`ResultNotice` 為 `sent`、綁定釋放；同一回合再出卡並在 Teams 允許時仍只有一則；沒聊過天的 Agent 只記 `no_reference`。

<a id="routine-result-notice"></a>
## 補充：排程結束就送結果，助理說沒有新消息時不送（Neal 2026-12-22 同意送；2026-12-26 同意沒有新消息時不送）

- **狀態**：送結果在 dev 2026-12-23 走通一次（[紀錄](../progress.md#routine-teams-dev-1223)），之後隨第 76 版上 stage。沒有新消息時不送，API 和工作台的部分已隨第 82 版上 stage；Hosted 寫 [ADR-0029](0029-work-until-done.md) 的 `outcome` 後才生效，這部分已隨[第 83 版](../progress.md#release-83-1227)上 stage，stage 上還沒驗。
- **決定**：排程回合結束後，不論有沒有出過批准卡，API 都在主人的個人聊天送一則結果。只有助理自己回報「做完了，而且沒有新消息」時不送。日報這類成果、沒做完、需要主人決定的，都照送。
- **為什麼改**：12-22 的決定是沒事也送，嫌多就停用那個排程。但通知多了，真的有事反而會漏看（Neal 12-26 同意改）。
- **怎麼知道沒有新消息**：助理在結果欄位填 `outcome.nothing_new`，不另做一套。平台只看回合正常完成、`outcome.status` 是 `done`、`nothing_new` 是真（`NativeReceipt.nothing_new`），不讀回覆文字，也不用關鍵字或次數猜（[ADR-0028](0028-sre-as-application.md)）。有續跑時看最後一個續跑的回條。
- **拿不準就送**：舊版 Hosted 沒有這個欄位、助理沒填、`not_done`、`unreported`、中途停了、太忙沒執行，都照送。助理填錯時，主人會少收一則，結果仍在工作台。
- **要主人決定的照送**：批准卡和提問卡各走自己的通知，不看這個欄位。這一輪或它的續跑出過 `detached` 批准卡時，結果也照送，因為那張卡的通知只試一次，失敗時主人要靠這則結果才知道；讀不到有沒有卡時也照送。主人在 Teams 允許過這一輪的卡（這一輪已有 `ResultNotice`）時，他在等結果，也照送。
- **沒送的那一輪**：不建 `ResultNotice`，當場從 `pending` 拿掉，log 記 `FA_ROUTINE_RESULT_NOTICE_UNSENT rid=… reason=nothing_new`。工作台在那段對話顯示這次執行和回覆，下面多一行「助理回報這次沒有新消息。」；沒開頁面時跑完的，最近 20 個回合內的也會補上（[工作台 README](../../src/fa-shared-context-poc/web_test_console/README.md#routine-earlier-runs)）。
- **做法**：和告警同一段（`ResultEvents._root_ended`）。[API 時鐘](0006-team-trust-boundary-grokbot-mode.md#api-routine-clock)讀到最終回條後記下這一輪，等同一次巡查的其他助理、告警和執行回合都做完，最後才送。一次巡查最多花 30 秒開始傳送（一次傳送最久 65 秒，比巡查本身的 45 秒還長，所以排在最後），沒輪到的留到下一分鐘。送完、放棄或不用送，才把這一輪從 `pending` 拿掉；還沒送完就留到下一分鐘。送結果這段，Hosted 與 relay 不用改。
- **條件**：沿用 API 的 `FA_NATIVE_HITL_RESULT_NOTICE=1`，加上 Agent 有登錄 relay，不加新旗標。沒登錄就不建列、不送。原有的排程也會開始送。
- **不重複**：和第 3 節的卡片結果共用同一筆 `ResultNotice`，key 是根回合 RID，先搶到的送。續跑的回合等最後一個續跑結束，只送它的結果。續跑一直沒開始，或每次讀取都失敗，連續滿 3 小時（`HANDOFF_LIMIT`）就送一則「這一輪沒有完成」並結束這一輪；結果列也讀不到時不送，只記 log。3 小時只算沒有任何回合在跑的時間，回合或續跑只是慢，不會被提早結束；時鐘超過 5 分鐘沒檢查這一輪，就重新算。選 3 小時，是因為 Hosted 自己重試交接最久約 1.9 小時。relay 結果不明時照既有規則最多送 3 次，所以主人可能看到不只一則。
- **文字**（`native_result_notice.routine_text`）：「排程「<指令前 30 字>」（<排程時區的 MM-DD HH:MM>）的結果：」接結果，最後另起一段「不需要這份排程時，請傳「停用排程」。」；長度照第 3 節，先留出最後這段的位置，結果被截短時也看得到。沒完成寫「這一輪沒有完成，請到工作台查看。」，太忙寫「助理當時正忙，這一輪沒有執行。」，兩句後面都附工作台連結，再接同樣的最後一段。出過批准卡、由 Hosted 回報的排程回合用同樣的文字。log 只有 `FA_ROUTINE_RESULT_NOTICE_*`，不記指令與結果文字。
- **接受的代價**：relay 慢時，下一次巡查會晚一兩分鐘。3 小時記在 API 記憶體，API 重啟就重新算。續跑已經收下或開始（`accepted`／`started`）、卻永遠停在那裡時，這一輪會一直等，間隔排程後面的時段都不會跑；加這個功能以前，根回合一讀到 `unknown` 就結束這一輪，後面的時段照跑。間隔排程還欠結果時算未結束，會跳過下一個時段。送出後 30 分鐘內主人打的字會接在那個排程的對話。跑到一半被停用的那一輪不送，結果在工作台。API 換版時新舊版本會同時巡查；還沒有這個功能的舊版若先結束這一輪，Teams 就收不到，結果仍在工作台。

## 補充：Teams 自己回合的批准也出按鈕（Neal 2026-12-05 決定；2026-12-08 Neal 改為程式預設開；stage 第 71 版 `2026.12.05-71` 已開 `FA_TEAMS_RELAY_APPROVAL_BUTTONS`，#1429）

**背景**：第 3 節的「允許」「拒絕」按鈕只出現在背景卡的通知裡。主人在 Teams 個人聊天自己開的回合等批准（互動卡）時，Teams 只收到一行文字「這一步需要你批准…。允許請回覆「允許 代碼」…」，要自己打字。

**決定**：這種回覆在個人聊天另外附上同樣的按鈕卡，按下去和打字走同一條路。

- **旗標**：`FA_TEAMS_RELAY_APPROVAL_BUTTONS`，只有 API 讀，預設開（2026-12-08 Neal 決定改為預設開；之前預設關）；設 `0` 才關，沒設、空或 `1` 是開；只收空值、`0`、`1`，其他值 API 起不來。不需要 `FA_NATIVE_HITL_CARD_NOTICE`：relay 收按鈕（`Action.Execute` 的 invoke 與 `Action.Submit` 的訊息）一直都裝著，不看通知旗標；API 的 `/decisions` 決定互動卡也不看。關的時候 `approvals` 不會出現，回覆照打字的指令；個人聊天的指令下照樣列出要執行的內容（2026-12-14）。
- **API**：這則訊息自己回合的 `needs_approval` 回覆（`/turns`，以及 `/decisions` 決定後回合又等新卡時）多帶 `approvals: [{code, summary}]`，和 `text` 裡的每一行一一對應（2026-12-24 起另外帶 `step`、內容改在卡片上，見[補充：動作只有一種顯示方式](#readable-steps)）。`text` 在個人聊天（relay 帶 ack）且不超過 3 張時改成只指向按鈕卡（2026-12-08 起，見下一項）；其他情況不變，群組照樣只看文字。背景卡（第 3 節，代碼只在通知裡）、提問與 Connect 卡不帶。附上的先前訊息（「先前的訊息還在等你處理」）也不帶：那段每則訊息都會再附一次，帶了就每次多一張卡。2026-12-25 起，因為前一個回合在等主人而沒送出的訊息，回覆帶那個回合的，見[補充](#held-card)。
- **relay**：只在個人聊天理會 `approvals`。文字先送、ack 完，再對前 3 張各送一則卡片（「這一步需要你批准（…）（代碼 …）。」＋兩個按鈕），用第 3 節同一個 `card()`、同一個按鈕模式、同一份資料 `{fa_choice, code}`。卡片寫出步驟與代碼。2026-12-08 起（Neal）文字不再重複打字指令，只寫「這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。」；超過 3 張時文字照舊列出每張的打字指令，超過的那些只在文字裡。打字「允許 代碼」照樣有效。沒送出的卡片（送失敗，或 15 秒內沒送完），relay 接著補一則文字，列出那幾張的打字指令（「按鈕卡可能沒送到：批准…請回覆「允許 代碼」，不批准請回覆「拒絕 代碼」。」）；這則也送不出去才只記 log，主人改到工作台處理。部署順序是 relay 先換、API 再上：新 API 配舊 relay 時，卡片送失敗就沒有任何打字指令。群組與頻道沒有按鈕，文字不變。按下後的處理中、已允許／已拒絕、再按回答已存狀態、Retry-After、單一飛行都沿用第 3 節。按下後回合又等新卡時，被按的卡先寫成已允許／已拒絕，新卡才送，排在它下面，也不會因 follow-up 的時間用完而讓被按的卡停在處理中。2026-12-25 起帶 `step` 的卡前面不再先送文字，卡片和補送的文字也不寫代碼；順序也反過來，新卡先送、被按的卡後寫，所以時間用完時被按的卡可能停在處理中（那張卡寫著到哪裡看），見[補充](#one-card)。
- **個人聊天列出要執行的內容（2026-12-14，Neal「需要把要執行的命令和相關訊息也列出來，使用者才能判斷是否要核准」）**：個人聊天的互動卡回覆，文字在每張卡的代碼下面列出工具、目標與參數，參數是卡片 digest 綁定的 canonical JSON，跳脫方式和第 3 節通知相同（`visible`），所以看不見的格式字元不能改變主人讀到的內容。有按鈕時寫成「（代碼 …）」加這三行，不加打字指令；超過 3 張時接在每行打字指令前。一則回覆裡所有卡的內容合計不超過 16,000 個 UTF-16 bytes，加上其他文字仍在 relay 單則訊息的 24,000 bytes 內；放不下的卡改寫「完整的工具、目標與參數請到工作台查看。」。群組與頻道不是主人一個人看，文字維持原樣；附上的先前訊息也維持原樣（那張卡自己的回覆已列過）。內容只在 `text`，不加進 `approvals`，relay 不用改。（2026-12-24 起只有舊 relay 還這樣，放不下的卡改成只省參數；新 relay 的卡片自己畫內容。）
- **不重複決定**：打字和按鈕送的 body 一樣，API 分不出來，所以改成看「是哪一則 Teams 訊息決定的」。旗標開、而且是個人聊天時，互動卡已存決定的 `request_id` 不是這則訊息的 `td-` 值（用決定當時記下的規則版本重算），就回「這個項目已處理過。」（2026-12-25 起說出當時的決定，見[補充](#held-card)）並帶已存的 `card`，即使選擇相同。先到的那則（按鈕或打字）拿到回合接下來的回覆，而且只有它；後到的只看到已處理過，被按的卡片顯示已存的決定、不會翻。工作台先決定的卡，在 Teams 也是已處理過；回合的結果照原本的 `TeamsPending` 附在下一則訊息（2026-12-25 起，第一則在 Teams 選了同樣選擇的訊息，和在 Teams 決定的一樣接下去，見[補充](#held-card)）。旗標關時、以及群組與頻道（沒有按鈕）維持原本「同一個選擇回同一個成功」。背景卡不受影響，仍照第 3 節「不重複」。
- **結果送一次**：互動卡的決定回覆就是回合接下來的狀態（結果、還在跑、或又一張卡的文字與 `approvals`）。`Action.Submit` 按下是一則一般訊息，回覆和打字一樣送一次；`Action.Execute` 由 follow-up 用主動送訊送同一段回覆一次，不經 `ResultNotice`（那是背景卡的）。
- **重複的卡片**：同一則訊息只在最終回覆送一次卡片。前一個回合在等主人時，沒送出的每一則訊息各再送一份（2026-12-25 起，見[補充](#held-card)）。同一張卡在決定進行中又被按（連按，或 `Action.Execute` 和它的 `Action.Submit` 備援），共用同一次決定，新卡只由第一下送一次。剩下的風險是 Teams 重送同一個 activity 或 relay 在送出中重啟，這時文字本來就會重送，卡片跟著多一張；決定只算一次，多的卡按下去只會看到已處理過（2026-12-25 起說出當時的決定，見[補充](#held-card)）。沒有為此另存狀態。
- **待驗（dev，要另外批准）**：API 與 relay 都要新版；開旗標後在個人聊天讓回合等批准，看到文字與按鈕卡，按「允許」看到回合結果一次；先打字再按、先按再打字各一次，後到的只看到「這個項目已處理過。」（2026-12-25 起說出當時的決定，見[補充](#held-card)）。

<a id="readable-steps"></a>
## 補充：動作只有一種顯示方式，卡片先寫目的和原因（Neal 2026-12-24 決定；CODE/offline，dev 未看）

**背景**：背景卡已經把參數攤平成一行一項（第 3 節「合成一張卡」），同樣的參數在別處仍是一整行 JSON：對話中的批准回覆、卡片放不下時的文字、告警結案的「處置」（還裁到 160 字）。卡片也只說要執行什麼，沒說為什麼。

**決定（Neal 原話）**：「所有的json訊息，都應該套用一樣的顯示方式」；「每一次的action，需要在卡片上也說明這個action的目的是什麼，以及為什麼需要這個action。」；「要站在使用者的角度，提供使用者他會關心的資訊，以好讀、易懂的方式提供，並最大化的降低溝通的成本。」

- **只有 relay 畫參數。** API 送結構化的動作（工具、目標、參數，加上可省略的資源名稱與助理的說明），relay 用同一套程式畫成一行一項，完整 JSON 收在「顯示原始 JSON」。背景卡、對話中的批准卡、它們改送的文字、告警結案卡（[ADR-0023](0023-alert-incident-lifecycle.md#結案通知)）都用它。助理自己寫在回覆裡的 JSON 不改寫。
- **先說目的和原因。** 助理在同一次呼叫裡寫，放在實際參數上面；沒寫就照實說沒有。2026-12-25 起不再有「目的和原因是助理寫的，系統沒有查證；實際會執行的是…」那一行（Neal）。契約見[行為規格](../FA-AGENT-BEHAVIOR-SPEC.md#approval-explanation)。
- **「目標」寫主人認得的對象。** API 從參數認得出資源時寫「vm-fa-demo2（rg-fa-demo-dev）」；目標只是重複工具名時不寫；命令與桌面操作的目標是平台填的沙箱資料夾，Neal 2026-12-24 反映看不懂，對批准也沒有判斷價值，所以 Teams 一律寫「助理的電腦」（工作台仍列出路徑）。完整資源 ID 仍在參數裡。
- **不裁字。** 卡片放不下改成文字，文字也放不下時只省參數：批准卡仍寫目的、原因、工具與目標，並寫明到工作台看完整內容。
- **對話中的批准卡**：個人聊天的 relay 多帶標頭 `X-FA-Relay-Steps: 1`，API 看到才把動作放進 `approvals` 的 `step`，文字只請主人按下面的卡片（2026-12-25 起連這句也不送，見[補充](#one-card)）。這種卡每張都送，不受 3 張限制。
- **助理提議新排程的卡**也用同一張卡：標題「助理想建立這個排程，等你批准」，接目的、原因、排程、內容。不列工具、目標和參數，因為主人要決定的是什麼時候做什麼；真正的參數在「顯示原始 JSON」。
- **多行的值一行一行顯示。** 助理的命令常是多行指令，擠成一行主人很難判斷。現在名稱自己一行，值的每一行前面加「│ 」，所以值裡寫的「目標：…」不會被當成卡片的欄位。
- **按下之後的卡**留著目的、原因和動作。
- **兩邊可以分開上線或回退。** 標頭讓舊 relay 拿到和以前一樣的文字（多了目的與原因）。通知與結案的新欄位，舊 relay 會回 422、什麼都不送，API 在同一次認領裡改送沒有新欄位的寫法，所以不會漏送，也不會送兩次。這是 API 與 relay 之間；API 與 Hosted 的順序和退版限制見[行為規格](../FA-AGENT-BEHAVIOR-SPEC.md#approval-explanation)。
- **沒有改的**：授權方式、代碼、24,000 bytes 上限與 `shown` 的意思、群組與頻道的文字（只有助理寫的連結語法不再變成連結）。工作台的批准卡只多了目的與原因，參數的顯示沒有改。

<a id="alert-suggestion-card"></a>
## 補充：告警結果的「建議下一步」做成按鈕卡（Neal 2026-12-05 決定；程式預設關；stage 第 71 版 `2026.12.05-71` 已開 `FA_ALERT_SUGGESTION_CARD`，#1431）

（2026-12-11 起由 [ADR-0028](0028-sre-as-application.md) 第 2 步「一起刪掉」取代，未合併：建議卡與按卡後的追問回合已刪，舊卡按下由 API 回固定一句、不開回合。本節是歷史紀錄。）

**背景**：告警綁定的指示（綁定 003）要回覆最後寫「建議下一步」，接 1～3 項、每項以「【可直接做・唯讀】」或「【需主人批准】」開頭，或寫「建議下一步：目前不需要動作」。[告警回合結果通知](#alert-result-notice)把這段原樣送到 Teams，主人要照著打字，而且打的字進的是個人聊天自己的對話，不是那次告警的對話。

**決定**：告警結果通知送出之後，另送一張卡：每項一個按鈕，加一個「其他」輸入框與送出鈕。按下去，就在**那次告警的對話**送一個主人的新回合。

- **旗標**：`FA_ALERT_SUGGESTION_CARD=1`，只有 API 讀，預設關；只收空值、`0`、`1`，其他值 API 起不來；必須同時 `FA_ALERT_RESULT_NOTICE=1`，否則 API 起不來。關的時候送給 relay 的結果通知逐字不變，也不裝按下的路由。relay 沒有自己的旗標。
- **哪些回覆有卡**：最後一個「建議下一步」標題（標記規則同上一段補充），標題同一行與底下每個非空行都是一項（可帶 markdown 標記或編號，接標籤，再接一行說明），1～3 項、每項說明不超過 300 字。寫「目前不需要動作」、有一行不是這樣的項目、超過 3 項、有一項太長，都**沒有卡**，只有原本的文字通知。只在回合完成時看；沒完成、忙碌不出卡。Teams 允許背景卡後當成那則回覆送出的結果（第 3 節）不出卡。
- **送出**：文字通知照舊送出、`ResultNotice` 標 `sent` 之後，API 再呼叫同一個 relay 一次（`kind: suggestions`，帶 `ResultNotice` 的 `hr-` key 與各項的標籤和文字）。只送一次、不重試，送不出只記 log；文字通知已經送到。舊 relay 不認得這個形狀、回 422，所以**部署順序不影響文字通知**，只是沒有卡。
- **卡片**：開頭一行，每項一行全文，每項一個按鈕（標題最長 40 字，按鈕資料帶那項的全文），一個「其他」輸入框與「送出我的指示」。按鈕模式照第 3 節的 `FA_TEAMS_RELAY_BUTTON_MODE`。按下後 API 回「這次按下拿到這張卡」，卡片改成「✅ 已送出，助理的回覆會出現在這段聊天。」、拿掉按鈕；回「已經用過」，改成「這張卡已經用過（每張只能選一次）。」。其他結果卡片原樣保留，可以再按。
- **送進哪段對話**：API 用按下帶的 `hr-` key 讀 `ResultNotice` 列，列必須屬於這個 Agent、是這個 relay 送的、而且已經送出（`sent`）；對話從那一列的 RID（告警的根回合）讀回條取得。按鈕資料與 relay 送的 body 都**不帶對話**，帶了就 422。
- **誰能按**：和 `/turns`、`/decisions` 同一套：relay 白名單身分，平台給的使用者 oid 必須等於這個 Agent 的 Team 主人；別人按回「這個助理只回應它的主人。」，什麼都不送、不寫。卡只送到個人聊天；relay 收到從群組或頻道按下的，照非個人聊天的規則只回文字，不呼叫 API。
- **卡片大小**：relay 量卡片大小改成照原字（UTF-16）計算，不再把每個中文字算成 `\uXXXX` 跳脫；這也套用到批准按鈕卡，只會讓以前因太大而不送的卡改成送出，打字的「允許／拒絕 代碼」不變。
- **不是預先授權**：送出的是主人的普通回合，文字是「我選擇建議：【需主人批准】…」或「我不採用上面的建議，我的指示：…」。標了「需主人批准」的動作照樣出批准卡（Teams 自己回合的批准，見上一段補充）；這張卡不允許任何工具呼叫，也不改規則。
- **只能用一次**：回合的 RID 由這則通知決定（每次按下都是同一個 RID）。第一個要送出的按下先 create-only 寫一列 `SuggestionUse`（`hs-` key，記那次按下的 `tr-` 值，之後不改）；其他按下讀到不是自己，回「這張卡已經用過（每張只能選一次）；要再交代，請到工作台的這段告警對話。」，不送。同一次按下的後續輪詢讀到是自己，沿用同一個 RID，所以寫列之後、送出之前 API 當掉，下一次輪詢照樣送出同一個回合；Hosted 的 RID 去重是第二道。對話裡還有回合在跑時和訊息一樣先等，等的時候不寫列。relay 在送出中又被按（任何按鈕）共用第一次，回覆與圖片只送一次，送出後再按直接回已送出的卡。
- **回覆怎麼回來**：和一則 Teams 訊息相同：relay 每 3 秒輪詢、最多 280 秒，送出回覆、ack 補上的先前回覆、圖片（每張帶這個回合的 `request_id`，`/images` 按它讀，同 [ADR-0021 補充](0021-teams-reply-images.md)）、`approvals` 按鈕卡；超過 280 秒還在跑，結果照 `TeamsPending` 附在主人下一則訊息。回合 RID 以 `tr-` 開頭，Hosted 把它當成 Teams 訊息的回合，例如不出 Connect 卡（`native_toolbox._relay_turn`）。2026-12-08 起，告警的 watch 跟著這個回合時（`is_followup`），回覆只說結果會另外傳，不帶結果與圖片、也不記 `TeamsPending`，結果由告警時鐘另送（[ADR-0023 補充](0023-alert-incident-lifecycle.md#followup-result)）。
<a id="alert-follow"></a>
- **之後打的字接在告警對話（Neal 2026-12-06）**：stage 上按了建議卡，回覆又列出「建議下一步 1./2.」，主人打「2」，卻進了個人聊天自己的對話，模型看不到那些選項。所以告警結果通知送出（`FA_ALERT_RESULT_NOTICE=1`）、建議卡按下送出回合、[提問卡](#unattended-question)送出或回答成功之後，API 在同一個 partition 寫一列 `TeamsChatFollow`（key `tf-`＋sha256(這段聊天目前的 `TeamsChat` key) 前 40 碼，`{schema, key, agent_id, conversation_id, until}`，ETag CAS），指向那次回合的對話，**30 分鐘**內有效。只有真正送出回合、或真正寫入回答的那一次會寫；同一次按下的後續輪詢、同一個答案再按一次都不寫，所以不會在 reset 之後或較新的告警之後把聊天指回舊對話。那次回合不在 Responses lane（Teams 訊息只走這條）就不寫。這段時間主人在**個人聊天**打的字（relay 帶 `X-FA-Relay-Ack: 1` 的那種；群組、頻道不變）送進那段告警對話，而不是個人聊天自己的對話；每則真正送出的訊息再延 30 分鐘；Teams 訊息的 RID、排隊、補上先前回覆與圖片照舊。批准代碼也在那段對話找卡，所以告警對話裡出的「允許 代碼」可以直接打。`/foundry_new_preview` 讓 `TeamsChat` key 換代，指標就跟著失效；30 分鐘沒打字也回到個人聊天自己的對話。對話只從那次告警自己的回條或問題取得，不從 body 拿。同一則訊息的後續輪詢先讀回條，所以一直留在第一次送進的對話，不會送到兩段對話。三個寫入的流程都關時，API 不讀這一列，行為和以前一樣。舊版 API 不認得這一列，退版只是打的字回到個人聊天自己的對話。代價：30 分鐘內主人打別的事也會進告警對話，要換話題就打 `/foundry_new_preview`。**2026-12-11 起（Neal：所有訊息都要能在 Teams 處理；已實作，未部署）**：API 自己送到個人聊天的每一則訊息，只要 relay 確認 `sent`，都把指標指向那則訊息講的對話（Responses lane 才寫，最新的一則為準）：結案通知（指向告警回合的對話）、告警結果、背景結果。原因是 dev 12-11 19:26 結案通知送出 2 分鐘後主人打字，告警結果寫的 30 分鐘指標已過期、結案通知又沒寫，訊息進了個人聊天自己的舊對話。聊天只會移到一段回合已經結束的對話；告警事實訊息因此不移：它送出時告警回合還在跑，指向那裡會讓主人打的字一直排隊，約 280 秒後顯示未確認、永遠沒有送出。告警回合結束後，它的結果送出時才移過去。
- **剩下的風險**：(1) 第一次按下寫列後，若 relay 在送出前就停了（不再輪詢），這張卡就被占住，之後只會看到「已經用過」，要到工作台接著做。(2) 送出時 Hosted 回 `busy_refused` 或 4xx 拒收，這張卡同樣算用過；忙碌時回覆直接說「Agent 正在忙，這次沒有處理；這張卡已經用過…」，卡片改成已經用過。「其他」打的字若一定會被拒收（例如轉成送出格式後太長），API 在寫列前就回 422，卡片還能再用。(3) 告警對話若不是 Responses lane（Teams 回合只走 Responses lane），API 在寫列前就回「找不到這張卡對應的告警結果，請到工作台處理。」，卡片不算用過，主人到工作台接著做。
- **stage 要做的事（每一項另外批准）**：1. 合併後，用合併後的 commit 建新的 relay image，替 `fa-teams-relay-stage-a` 建新版本（租戶寫入；目前是 v2 `images-53b24a0`，也還沒有 #1429 的批准按鈕）。2. 走 release PR：`deploy/stage/stage.json` 的 API 設定加 `FA_ALERT_SUGGESTION_CARD=1`（`FA_ALERT_RESULT_NOTICE=1` 第 69 版已開），附 dev 測試報告，由 Neal 決定是否合併。relay 先換、API 旗標後開，主人才看得到卡；反過來只是暫時沒有卡。Hosted image 不用改。
- **待驗（dev，要另外批准）**：API 與 relay 都換新版、開旗標後觸發一次真告警：文字通知之後有一張卡；按一個「可直接做・唯讀」項目，告警對話多一個主人回合、回覆回到個人聊天；再按一次看到「已經用過」；另一次告警用「其他」打字；按「需主人批准」項目時回合出批准卡、按允許才執行；非主人按下被拒（若找得到第二個帳號）。
- **兩步修復（2026-12-07，[ADR-0023](0023-alert-incident-lifecycle.md#兩步先查因再批准)）**：Hosted 換上新合約後，告警回合不再自己寫入，修法放在這張卡的唯一一項【需主人批准】。按下時 API 這一側的 relay 另外通知告警的 watch（`composition.alert_followup` 的 `followup_started`／`followup_ended`；觀察期關時什麼都不做，失敗只記 log，回覆不變）；relay 的 body、`src/fa-teams-relay` 與 HITL wire 都沒改。同一個 Team partition 多兩種 `ResultNotice` 列，形狀不變：告警事實訊息（RID `facts-…`，告警回合還在跑時送一次）與單獨的結案通知（RID `close-…`，到期、拒絕、追問失敗、新告警重開時送一次），claim／lease／最多 3 次都沿用第 3 節；它們沒有建議卡，也不是任何回合的結果，`report` 讀不到它們；拿它們的 key 按建議卡，API 看 RID 開頭（`facts-`／`close-`）直接回「找不到這張卡對應的告警結果，請到工作台處理。」，不寫列、不送回合。2026-12-08 起，卡片第一次按下時（還沒寫 `SuggestionUse`）先問 `suggestion_closed`：提案已逾時、已結案或被較新的告警取代，就回 `state: failed` 與原因（例如「這個建議已逾時（台北時間 12-07 23:49 結案），沒有送出；要再修，需要新的告警或提案。」），不帶 `card`、不讀 Hosted、不寫列、不送回合，卡片保留按鈕（見 [ADR-0023 補充](0023-alert-incident-lifecycle.md#late-press)）。relay 不用改；`Action.Execute` 按下時 relay 先回的「助理正在處理這則訊息。」仍會出現。

<a id="unattended-question"></a>
## 補充：告警與排程回合的提問送到 Teams（Neal 2026-12-06 決定；程式預設關，未部署）

**背景**：#1440（PR #1441）讓告警與排程回合的 `ask_user` 立即回 409 `NATIVE_HITL_UNATTENDED`，不再乾等 600 秒。Neal 要的是：問題送到主人的 Teams，主人在卡片上回答，回合拿到答案接著做；等不到才照 #1441 收尾。

**決定**：

- **旗標**：沿用 `FA_NATIVE_HITL_CARD_NOTICE=1`（API 與 Hosted 各讀自己的一份），不加新開關。Hosted 另讀 `FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS`（0～3600；0 就照 #1441 立即拒絕；其他值當 0、記一行 log，回合不失敗）。**程式預設 0**：stage 的 Hosted 已開 `FA_NATIVE_HITL_CARD_NOTICE=1`，還沒換上會送問題卡的 relay image 時，沒有人看得到這張卡，回合不能白等。dev 在 `deploy/dev/dev.json` 有開 `FA_NATIVE_HITL_CARD_NOTICE` 的 Hosted 設定裡設 300。這個值已在 `behavior_agent_versions._ENVIRONMENT_FLAGS`，Agent sync 與 `deploy/stage/ci_deploy.py` 只收 `0`～`3600` 的一般寫法（不收前導 0、空白或單位），其他值在建 image 前就停下。
- **Hosted**：告警或排程回合（`receipt.routine` 有值）的問題照原本存成 `background` 提問（同一套 request ID 與 digest），從第一次讀回算 `answer_by = min(observed_at + 秒數, 問題期限)`，之後不變，**立刻**回報 API（`POST /native-hitl/v1/question-notices`，body `{question_id, answer_by}`，Agent token），不等 60 秒，因為沒有人在看工作台。回報遇到 412、429、5xx、逾時或連線錯誤，每 30 秒再送；收到 `sent` 就不再送。收到 `gave_up`（沒有 relay、沒有主人地址、Teams 封鎖）、404（API 沒有這條路由）或其他 4xx，表示沒有人能回答，立刻丟 `NATIVE_HITL_UNATTENDED`。例外是問題在上次讀取之後已經不等了（409 `NATIVE_HITL_STATE_CONFLICT`、409 `NATIVE_HITL_TURN_CLOSED`、410 `NATIVE_HITL_EXPIRED`：主人剛回答、回合關了或過期）：只停止回報、不丟錯，由下一次讀取決定，有答案就交給 SDK，關了或過期照原本丟錯，所以剛存下的答案不會被丟掉。讀回時 API 的時間（`observed_at`）到了 `answer_by` 還沒有答案，也丟 `NATIVE_HITL_UNATTENDED`；用 API 的時鐘判斷，和 Teams 按下時的「已過期」同一個時鐘，API 收下的答案不會被 Hosted 漏掉。讀取一直失敗時，到 `answer_by` 照原本的讀取期限規則丟 `NATIVE_HITL_EXPIRED`。所以回合（以及告警綁定唯一的 in-flight）最多多佔用設定的秒數。有答案就和互動回答一樣原樣交給 SDK。
- **API**：`native_question_notice.py`，路由只在旗標開時裝。核對問題存在、是呼叫的 Agent 自己的、`wait` 是 `background`、還沒回答、沒過期、回合沒關；`answer_by` 截到問題期限，而且必須在未來（否則 422 `QUESTION_NOTICE_INVALID`）。每個問題一列 `QuestionNotice`（Team data Table、`CardNotice` 同一個 partition，key `qn-`＋sha256(問題 ID) 前 40 碼，不在 HITL 控制寫入的 guard row 上），create-only 建立，之後只用 ETag CAS 改；狀態 `sending`／`sent`／`gave_up`，租約 120 秒、最多 3 次，和 `CardNotice` 相同；`answer_by` 用第一次回報的值，之後的回報不會移動它。Agent 沒登錄 relay 或主人沒有 `TeamsReach`，回報當下就標 `gave_up`（`no_reference`），Hosted 立刻收尾；問題沒有選項又不允許自填（卡上沒有東西可按，relay 會拒收），也當下標 `gave_up`（`failed`）。背景喚醒前先取 relay token，拿到 token 後用當下時間再核一次租約與 `answer_by`，已經到期就不送卡。回 202 `{state}` 後在背景喚醒 relay，body `{"kind": "question", "reference", "notice": "<qn- key>", "question", "choices", "allow_freeform", "minutes_left"}`；`sent` 標已送、`blocked` 標 `gave_up`、其他留給租約。一個問題一張卡，不合併。
- **relay**：一張 Adaptive Card：「助理在告警處理中有問題要問你（約 N 分鐘內回答；沒回答時助理會先用手上的資料完成）：」、問題（照第 3 節「看得見」跳脫）、每個選項一個按鈕；允許自填時多一個輸入框與「送出我的回答」。按鈕模式、只收個人聊天、同一張卡連按共用一次，都和[建議下一步卡](#alert-suggestion-card)相同。卡片已顯示「已送出你的回答」後，同一張卡再按（別的按鈕或 `Action.Submit` 的備援送出）得到「已處理過」，卡上仍顯示已送出（2026-12-25 起選了別的，會說出當時的回答，見[補充](#held-card)）。
- **按下**（`POST /teams-relay/v1/answers`，body `RelayAnswer`：`activity_id`、`chat_id`、`user_oid`、`notice`、`pick`（`1`～`10` 或 `other`）、只有 `other` 才帶的 `text`、可選 `reference`；只在旗標開時裝）：relay 身分照其他路由，`user_oid` 要等於主人；列要是這個 Agent、這個 relay 送的、而且 `sent`，否則回「找不到這張卡對應的問題，請到工作台查看。」。選項按鈕只帶編號，API 依編號對回存的選項（`qn-` key 只對應一個不會變的問題）；按鈕不帶選項文字，最大的問題（2,000 字加 10 個 200 字選項）在 `Action.Execute` 也放得進 relay 的 24,000 bytes。編號超出選項、或 `other` 在不允許自填時、或去頭尾空白後是空的，回 422。API 的時間到了 `answer_by` 回「這個項目已過期。」、不寫答案，所以 Hosted 收尾後再按不會被悄悄吞掉。答案以主人身分（`read`、`submit`，不是 `approve`）經原本的 `/answers` 寫入路徑存成 `NativeHitlAnswer`；request ID 由問題 ID、選項與文字決定，同一個按下再送一次回同樣的成功；已經有別的答案或回合已關，回「這個項目已處理過。」（2026-12-25 起說出當時的回答，見[補充](#held-card)）。成功回「已送出你的回答，助理會接著做。」與 `card: "answered"`。不經模型，不批准任何東西，也不改規則。
- **結果**：不另外送；告警回合的結果照[告警結果通知](#alert-result-notice)送（旗標開時）。排程回合的結果照[排程結果通知](#routine-result-notice)送。回答成功後，主人在個人聊天打的字 30 分鐘內接在那個回合的對話（見[建議卡的補充](#alert-follow)）。
- **直接打字回答（dev 2026-12-07）**：Neal 看到提問卡（1. 1 小時／2. 24 小時），沒有按鈕，而是直接打「2」。這則訊息進了個人聊天自己的舊對話，模型回了一份不相干的舊清單，卡片也沒拿到答案。所以 relay 回報卡已送出（`sent`）後，API 在同一個 partition 寫一列 `TeamsChatQuestion`：key 是 `tg-`＋sha256(目前的 `TeamsChat` key) 前 40 碼，內容 `{schema, key, agent_id, notice（qn- key）, until（answer_by 的秒數）}`，用 ETag CAS 寫入，最後送出的卡為準。卡還在等回答時，主人在**個人聊天**（帶 `X-FA-Relay-Ack: 1`；群組、頻道不變）打的字會依下面規則處理：
  - 去頭尾空白後是選項編號（`1`～選項數），或和某個選項文字完全相同，就當成選那個選項。2026-12-25 起選項文字優先，編號只在畫面有顯示時才算（[補充](#one-card)）。
  - 問題允許自填時，其他非空的文字當成自填回答。
  - `/` 開頭的指令一律不當回答。其他對不上的文字也照原本流程送給模型。

  寫入沿用按鈕的檢查與寫法：同一個 relay 送的卡、`answer_by` 之前、還沒有答案、回合沒關，以主人身分寫 `NativeHitlAnswer`。寫入成功後聊天會接到那個回合的對話。回覆是「✅ 已送出你的回答：「…」。」，最多引用 40 字，不帶卡片，也不送給模型。答案的 request ID 除了問題、選項與文字，還加上這則訊息自己的 RID。這樣同一則訊息怎麼重新輪詢，都拿到同一個答案。之後另外打的「2」（例如回答模型下一份清單），或按過鈕之後才打的字，會讀到「已處理過」，照原本流程送出，不會被吞掉。結果是已處理過、已過期或找不到卡時，都照原本流程送出。一則訊息只在還沒照原本流程送出前才可能當回答：它的某次輪詢已經走原本流程（成了這段聊天最新的一則，`tq-` 列記著它的 RID）之後，後續輪詢不再讀卡，所以排隊等著的訊息不會答到之後才送來的卡。指標或卡片讀取遇到暫時的 5xx 時回錯誤，relay 再輪詢同一則訊息，不把可能是回答的訊息送給模型；只有指標格式不對時記一行 log，訊息照常送出。指標在 `answer_by` 後多留 300 秒（relay 對一則訊息最多等 280 秒），讓已回答的訊息重新輪詢時仍拿到同一個回覆。`/foundry_new_preview` 會讓 key 換代，指標也跟著失效。
- **卡片送出時就接到告警對話（dev 2026-12-07）**：同一刻 API 也寫 `TeamsChatFollow`（[建議卡的補充](#alert-follow)），指向問問題的那個回合的對話，到 `answer_by` 之後 30 分鐘為止。條件和告警結果通知一樣：只在 Responses lane 才寫，而且不保留指向其他對話的舊指標，最新的告警為準。所以卡片過期、或主人打的字不是回答時，訊息會進那段告警對話，不會回到個人聊天的舊對話。排程回合的提問卡也一樣寫，打的字接在那個排程回合的對話。問問題的回合還在等卡時（包括 `answer_by` 之後、回合還沒收尾的那幾秒），這類不是回答的訊息照排隊規則不送出，回覆說明這則還沒送出，並把問題和選項再顯示一次（2026-12-25 起的說法和卡片見[補充](#held-card)；2026-12-12 到那之前是一段寫出何時問、何時過期的文字），不用批准卡的「允許 代碼」說法；個人聊天裡顯示的同時，打字回答的窗口重新開 30 分鐘（2026-12-11），所以這句提示永遠可以照做。這則回覆補上先前回覆時略過同一個回合，問題不會出現兩次。dev 2026-12-12（r5134）實測了批准卡當時的那一句：互動卡開著時在 Teams 再傳一則，回覆寫出建立與過期時間、其他工作排在後面與「允許／拒絕 代碼」，照著打「拒絕 代碼」有效（[ADR-0028 Teams 實測](0028-sre-as-application.md#teams-dev-1212)）。兩列寫入失敗都只記 log，不改變送卡結果。舊版 API 不認得 `tg-` 列，退版後打的字照 2026-12-06 的規則處理。
- **所有提問都在 Teams 看得到、打字回答（Neal 2026-12-11，已實作，未部署）**：dev 12-11 主人自己的回合呼叫 `ask_user`，Teams 只回「助理有問題要問你，請到工作台回答」，問題內容沒到 Teams，打字也答不了（只有背景問題有 `tg-` 指標與 `sent` 的 `QuestionNotice`）。現在規則只有一條：Teams 回覆顯示一個回合在等提問時，回覆裡就是問題本身與編號選項，最後一行說怎麼答。個人聊天（帶 `X-FA-Relay-Ack: 1`）而且 `FA_NATIVE_HITL_CARD_NOTICE=1` 時，互動提問在這則回覆裡建立自己的 `QuestionNotice`（由這個 relay 建成 `sent`，`answer_by` 是問題的期限），並寫 `tg-` 指向它（`until` 最多是現在加 30 分鐘，和聊天接續對話的時間一樣；問題本身等一天，幾小時後打的字是新訊息，不會被當成回答），所以照上面的「直接打字回答」規則打字就是回答；背景提問的列仍只由 Hosted 的回報建立，這裡只在它已由同一個 relay 送出時指向它。群組、頻道，或旗標關時，回覆照樣顯示問題，最後一行改成「請到工作台回答」。打字回答互動提問後，這則訊息的回覆先是「✅ 已送出你的回答：「…」。」，接著是問問題的那個回合的回覆（還在跑時是執行中的文字，問了下一題時是下一題），和互動卡在 Teams 允許後一樣；背景提問的回答回覆不變（「已送出你的回答」），結果照原本的路送。每則打字回答的訊息第一次對上問題時寫一列 `tw-`＋sha256(訊息 RID) 前 40 碼（`{schema, key, agent_id, question_id}`，只建一次），之後的輪詢只認這一題，所以 relay 重送同一則訊息不會去答後來的新問題。補上先前回覆（`TeamsPending`）時，問題只顯示前 200 字，回答請到工作台。主人沒看到的問題仍不收（只有這個 relay 顯示過、建成 `sent` 的列才收）。舊版 API 不認得 `tw-`，也不會替互動提問建列。
- **自己回合的提問也有選項按鈕（2026-12-25；dev 測過，已隨第 77 版上 stage）**：12-11 只做了打字回答，Neal 12-25 在 dev 的 Teams 收到的提問就只有文字、沒有按鈕。總協調當天 12:15 決定補上，Neal 12:22 同意開寫明會加按鈕的修正 PR。
  - 個人聊天裡打字就能回答的互動提問，有選項時回覆多帶 `question`（`notice` 是 `qn-` key，加上 `choices`）。文字不變，整題、選項和怎麼打字回答都在裡面；relay 在它後面送一張只有選項按鈕的小卡（「按一下就會送出你的回答：」），沒有輸入框。沒有選項、群組與頻道，以及超過 relay 等待上限後才提問、跟著下一則訊息補上的，都沒有這張卡。
  - 按下走上面「按下」的同一條 `/answers`，檢查和寫法都一樣。差別是沒有別的路會把主人自己回合的結果送到 Teams，所以這次按下接著拿到那個回合的回覆，和打字回答一樣：「✅ 已送出你的回答：「…」。」加上結果、還在跑的文字、下一題或批准卡。卡片不等回合做完，先改成「✅ 已送出你的回答。」。只有答到的那一次按下拿得到結果，再按一次同一個選項是已處理過，所以結果不會送兩次（2026-12-25 起說出當時的回答；工作台先回答的，第一次按下也拿得到，見[補充](#held-card)）。
  - API 和 relay 誰先換版都能用：舊 relay 不認得 `question`，只送文字；舊 API 不帶它，就沒有這張卡。
  - 同日再改成問題和按鈕都在一張卡上（[補充](#one-card)）。上面的「文字加按鈕卡」只剩 API 或 relay 還是舊版、卡片放不下或 Teams 沒收下時。
- **剩下的風險**：(1) Teams 按下在 `answer_by` 前一刻寫入、而 Hosted 剛好在同一刻讀到 `observed_at` 已過，答案會存著但回合不用；窗口是一次寫入的時間（毫秒級）。(2) Hosted 收尾後到回合結束前，工作台仍列著這個問題，在那裡回答不會被用；回合結束（`/end`）後就不再列。(3) 打字回答已寫入、但 relay 沒收到回覆而重送同一則訊息時，Hosted 在這幾秒內已經問了下一題（`tg-` 換成新卡）：2026-12-11 起由 `tw-` 綁定處理，重送只認第一次對上的那一題，兩次輪詢同時綁定時後寫的改答先寫的那題，不會答到新卡。(4) 一則訊息若第一次輪詢就因前一則還沒拿到回條而排隊（還沒寫 `tq-`），排隊的幾秒內剛好送來一張卡，它下一次輪詢仍可能被當成這張卡的回答；窗口是前一則送出前的幾秒。
- **stage 要做的事（每一項另外批准）**：1. 合併後，先用合併後的 commit 建新的 relay image，替 stage 的 relay 建新版本（租戶寫入）。2. 再走 release PR：`deploy/stage/stage.json` 的 Hosted 設定加 `FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS`（例如 `"300"`），附 dev 測試報告，由 Neal 決定是否合併。順序不能反過來：秒數先開、relay 還是舊版，回合會等一張送不到的卡，等滿秒數才收尾。
- **待驗（dev，要另外批准）**：API、Hosted、relay 都換新版、開旗標後，讓告警回合問一題：個人聊天收到卡、按一個選項後回合用這個答案完成；另一次不回答，300 秒後回合照 #1441 收尾、再按看到「已過期」；沒聊過天的 Agent 立即收尾、記 `no_reference`。

<a id="plain-texts"></a>
## 補充：Teams 固定文字改成白話（Neal 2026-12-24；已隨第 77 版上 stage）

寫法照 [CONVENTIONS §9](../CONVENTIONS.md#9-給使用者看的文字)；這裡只記 Teams 固定文字照它改了什麼。

- **換掉的句子**：本文、[ADR-0023](0023-alert-incident-lifecycle.md) 與 [ADR-0028](0028-sre-as-application.md) 引用的「這一輪還在跑……」「這一輪沒有完成……」「這次處理沒有完成……」「先前批准的背景工作已完成……」「你允許的那一步，執行回合的回報：」「已允許。平台會另開一輪……」「這個代碼沒有對應的待批准項目……」「找不到這段對話的待批准項目……」「這個項目已處理過。」「這個項目已過期。」「助理當時正忙，這一輪沒有執行。」「助理當時正忙，這次告警沒有處理。」和提問卡的開頭，都改成白話；除了下一點，送出的時機、對象和次數不變。沒人回答、回合就結束的提問卡，再按改回過期那一句：原本回「已處理過」，看起來像答到了。現行文字以 `native_teams_relay.py` 的 `TEXT`、`native_result_notice.py` 與 `fa-teams-relay/main.py` 為準。
- **按下後的說明寫在卡片上**：按「允許」「拒絕」或回答提問後，如果回覆只說這張卡後來怎麼了（例如「已拒絕，這一步沒有執行。」），就寫在按下的那張卡上，不再另外傳一則；Teams 沒收下卡片更新，或卡片記的不是這段說明（例如另一次按下的決定）時，才傳文字。「處理中」可能晚到而蓋掉說明，所以 15 秒後把同一張卡再寫一次。和「停用排程」的卡片同一種做法。打字的指令沒有卡片可寫，照舊回文字。API 以 `RelayReply.card_only` 告訴 relay；舊 relay 不認得，照舊傳文字，所以誰先換版都能用。
- **提問卡寫明在問哪件事**：API 在問題前加「告警「規則名稱」：」、「排程「指令前 30 字」：」或「你允許的那一步：」，取自問問題的那個回合；和取 token 同時讀，最多等 10 秒，讀不到或加了超過 2,000 字就只送問題。名稱放在原有的 `question` 欄位，所以 API 和 relay 誰先換版都能用。問題裡的換行照樣換行（最多 20 行，其餘接在最後一行），其他控制字元仍照第 3 節「看得見」跳脫。
- **排程或告警沒做完、太忙沒做時，說怎麼補**：同一個時段或同一則告警不會再開回合，所以寫明不會自動補，要補就請主人寫出要做什麼。沒完成的回合也不留 checkpoint，助理不記得它，只回「再查一次」它不會知道要查什麼。

<a id="one-card"></a>
## 補充：提問和批准各只出一張卡（2026-12-25，依 Neal 的兩張截圖，做法由總協調定；CODE/offline，dev 未看）

**背景**：Neal 12-25 的兩張 Teams 截圖裡，同一件事說了兩次。提問是一則文字加一張按鈕卡；批准是一行提示加一張批准卡；按下選項後，「已送出你的回答」在卡片和訊息各出現一次，而且看不出選了什麼。

**決定**：卡片自己把話說完，訊息只說卡片沒說的。

- **一個新標頭**：relay 在個人聊天多帶 `X-FA-Relay-One-Card: 1`，和 `X-FA-Relay-Ack`、`X-FA-Relay-Steps` 一起。三個都有，API 才照下面的方式回。沒有新旗標、新狀態或新路由。
- **`text` 可以是空的**：回合在等有選項的提問，或每張批准卡都帶 `step` 時，回覆的 `text` 是空字串，relay 就不送文字訊息，只送卡片。先前的回覆和工作環境通知不在卡片上，照樣放在 `text`、先送。`text` 是空的、卡片的格式又不對時，relay 送「助理在等你處理，但這裡顯示不出來，請到工作台處理。」，不會什麼都沒出現。
- **多的欄位**：`question` 多帶 `question`（問題原文）、`allow_freeform` 和 `text`（同一題寫成文字）；回覆多帶 `card_text`，是按下的那張卡要寫的話。只給帶了標頭的 relay，因為舊 relay 遇到 `question` 裡不認得的欄位會整張不送。
- **按下選項後**：卡片先寫「正在送出你的回答：「…」…」，再改成「✅ 已送出你的回答：「…」。」，問題留在下面；訊息只剩回合接下來的回覆。只寫 API 說送出了哪個答案：後來才按別的選項時，卡片寫的是當時的回答（[下一節](#held-card)），不會說成選了它。Teams 沒收下卡片更新時，這一句才寫進訊息。
- **主人要處理的先送**：Teams 忙線時，更新按下的那張卡可能要等幾十秒。所以拿到回覆、後面還有東西要送時，只等這次更新 8 秒；下一題、下一張批准卡都在這張卡的確認寫入之前送。以前是等卡片寫完才送，那時問題和怎麼批准已經先寫在文字裡；現在只在卡片上，等久了主人不知道在等他。回合還在跑時先寫的那一次沒有這個上限，和以前一樣：那時 Teams 忙線，下一次輪詢要等它，後面的東西也跟著晚。
- **選項編號**：選項超過 6 個，或有任何一個寬度超過 32（全形算 2）時，按鈕可能看不到或看不全，這時才在卡片、文字和按鈕上編號，打編號也只在這時算選了那一項；選項的完整文字永遠優先於編號。例如「要保留幾天？」［7 天］［30 天］沒有編號，打「2」就是 2，不是「30 天」。API 和 relay 各有一份同樣的規則，用測試確認兩份一致。
- **問題怎麼顯示**：成對的 `**` 畫成粗體、行內程式碼用等寬字，記號不顯示；連結、清單等其他 Markdown 照原文顯示，連結在卡片上不能按。
- **不再叫人打代碼**：個人聊天的批准卡和它們改送的文字都不寫代碼與打字指令，打字「允許 代碼」照樣收。沒有 `step` 的小卡仍寫代碼，因為要和它前面的文字對得起來；群組與頻道、「先前的訊息還在等你處理」沒有卡片，文字不變。
- **卡片送不出去時**：放不進 24,000 bytes 或 Teams 15 秒內沒收下，提問改送 `question.text` 加只有按鈕的卡，批准改送步驟的文字加小按鈕卡，和以前一樣。這段文字不限時：只有它說助理在等什麼。
- **只有卡片的回覆怎麼收尾**：「助理正在處理這則訊息。」那個串流，由第一則 Teams 收下的訊息關掉，不管是文字還是卡片；只有卡片時 `text` 送空字串，和 Microsoft 的 Teams SDK（[`microsoft-teams-apps` 2.3.1](https://pypi.org/project/microsoft-teams-apps/2.3.1/) 的 `http_stream.py`）一樣。[官方文件](https://learn.microsoft.com/en-us/microsoftteams/platform/bots/streaming-ux)把 `text` 列為收尾訊息的必要欄位，沒寫能不能是空的（兩者都是 2026-12-25 查閱）。Teams 拒收時，同一張卡改用一般訊息送。
- **部署順序**：API 和 relay 誰先換、誰單獨退版都可以。舊 relay 不帶標頭，API 照舊回文字加按鈕卡；舊 API 不認得標頭，relay 照舊先送文字、再送按鈕卡。已經在聊天裡的舊卡照樣能按。換 relay 之前送出、短選項帶著編號的提問，換版後打「2」不再算選第二項，按按鈕或打選項文字照樣可以。
- **待驗（dev）**：目前只有離線測試，還沒在 Teams 看過。要看：(1) 只有卡片的回覆有沒有關掉「助理正在處理這則訊息。」；Teams 拒收的話，卡片會另外出現、那一行還留著，log 有 `FA_RELAY_STREAM_CLOSED`。(2) 手機和桌面的通知有沒有寫出問題。(3) 6 個按鈕、寬度 32 的按鈕文字在手機上是不是都看得到，編號規則靠這個。(4) 按下後卡片和訊息各說了什麼。

<a id="held-card"></a>
## 補充：前一步還在等主人時，新訊息的回覆再送一次那張卡（2026-12-25，依 Neal 的手機截圖，做法由總協調定；dev 用網頁版看過一部分，已隨第 80 版上 stage）

**背景**：Neal 在 stage 有一步還在等他批准時傳了「在嗎」，收到一長段文字：從幾點開始等、幾點過期，然後要他打「允許 163271」或「拒絕 163271」。看不出那一步要做什麼，也違反兩個既有的決定：不讓人輸入代碼、每次批准都說明目的和原因。[上一節](#one-card)只改了回合自己的回覆，漏了這一則。那一步是同一個回合的第三張批准卡。前兩張都在工作台允許；第一張接著也在 Teams 按了一次，Teams 只回「這張卡已經處理過了。」，之後沒有訊息跟著那個回合，所以第二、三張都沒有送到 Teams。

**決定**：這則訊息照舊不送出；回覆是兩句話，加上在等的那個回合自己會顯示的東西。

- **說什麼**：「這則還沒送出，請先處理下面的事，再傳一次。在那之前，助理的其他工作（包括告警）都會等著。」下面緊接著那張批准卡（目的、原因、內容和按鈕）或提問卡（問題和選項）；要補上的先前回覆、待送的退版通知都排在這兩句話前面。
- **做法**：`_held` 和回合自己的回覆用同一段程式（`_asks`），所以帶同樣的 `approvals`、`step`、`question`，`state` 也從 `busy` 改成 `needs_approval`；`busy` 只剩 Hosted 拒收的那一種。log 裡只有 `FA_TEAMS_RELAY_HELD agent_id` 那一行看得出這則是沒送出的。
- **沒有卡片時才用文字**：群組、頻道和舊 relay 照它們平常的樣子。Connect 卡、讀不到的卡，以及這個 relay 沒有完整顯示過的背景卡（第 3 節），請主人到工作台；顯示過的背景卡和背景提問，個人聊天會再送一次。
- **不等主人的卡不算**：告警與排程回合送出批准卡後會自己做完（[ADR-0028](0028-sre-as-application.md) 第 2 步），這時不請主人先處理，新訊息照排隊規則等那一回合結束。以前也會說「還在等你處理」。
- **新訊息屬於另一段對話時（2026-12-26 補，做法由總協調定；[dev 結果和沒走到的按法](../progress.md#release-80-1226)，已隨第 80 版上 stage）**：例如等待期間開了新對話，或那個回合是從工作台開的。這則會送出，排在那個回合後面（一台 VM 一次只跑一個回合）。以前只說「助理還在做」；現在個人聊天在收下這則時就說「這則收到了。助理在等你處理另一個對話的事（在下面），那件事做完才會輪到這則。」，下面是那個回合的批准卡或提問卡，內容和沒送出的那種一樣，只有提問這樣附上不會開打字回答。relay 照樣輪詢，所以這則的回覆會自己送到，不用再傳。
  - **做法**：這則的回條還是 `accepted` 時，API 從主人的待處理清單找同一台 VM 上還沒結束的回合（`turn_ahead`，和告警的事實訊息共用），把它在等的事放進 `running` 回覆的 `ahead`。relay 帶 `X-FA-Relay-Ahead: 1` 才放，因為舊 relay 不會顯示它。relay 只在一般訊息、還沒確定收下之前帶，所以最多送一次。附的是提問時，只能按選項或到工作台回答，這樣附上不會開打字回答：主人連著傳幾則時，後面的可能是看到提問之前打的，當成回答就會給錯答案，那則訊息也不會送出。
  - **代碼和結果**：附的是批准卡時，主人自己的回合（包括從工作台開的）同時記進 `TeamsPending`，卡上的按鈕和代碼在這段聊天才有效，那個回合的回覆也會送到這裡。告警與排程回合只有在卡片通知關著時才記；開著時，代碼照第 3 節，結果照舊另外送。附的是提問時不記，在 Teams 回答後才跟著那個回合。
  - **280 秒還沒輪到**：說「這則還沒開始做，助理還在等你處理另一個對話的事；上面沒有那張卡的話，請到工作台處理。這則做完後，回覆會附在你下一則訊息的回覆前面。」這時再傳一則，屬於同一段對話的不會送出，回覆照沒送出的那種，帶同一張卡。
- **按哪一份都算**：每傳一則就多一份同樣的卡，先按的那份決定，打字「允許 代碼」「拒絕 代碼」照收。個人聊天裡，之後在別份再按，或再打一次，都照實說當時的決定（群組與頻道再打一次同樣的，照舊回那個回合的狀態或結果），例如「你之前已經拒絕這一步了，這次的「允許」沒有生效。還需要的話，請在這裡寫出要做什麼。」；提問寫出當時的回答。這些話寫在按下的那張卡上；`Action.Submit` 的按鈕照舊也送一則訊息。以前只說「這張卡已經處理過了。」；現在只有規則已放行、沒有存下決定的還這樣說。
- **選了同樣的選擇，有三個例外**：主人自己的回合、工作台先決定的，見下面；告警與排程的提問，當時也是在 Teams 按按鈕回答的，每一份都照原本說「已送出你的回答」；助理轉交回合的批准卡，照第 3 節，再按「允許」回的是那一輪的狀態或結果，再按「拒絕」仍說「已拒絕，這一步沒有執行。」。
- **告警與排程的批准卡**：結果另外送到聊天，所以只有決定的那則訊息說「結果會送到這段聊天」；同一張卡再按「允許」只說「你之前已經允許這一步了。」。
- **工作台先決定的卡**：在主人自己的回合，第一則在 Teams 選了同樣選擇的訊息（按鈕或打字）接手那個回合，和在 Teams 決定的一樣：接著拿到下一張卡或結果，拒絕也一樣（2026-12-26 起，見[補充](#deny-result)）。條件是 Teams 還沒拿到那個回合的回覆：回合還沒結束（工作台開的也算），或結束了但還記在 `TeamsPending`。再按一次、或回覆已經送到的，只說當時的決定；選了不同的，只說哪個決定有效。提問按同一個選項也一樣；打字的不算，照新訊息送出。告警與排程的批准卡和提問沒有接手，只說當時的決定或回答。接手的是哪一則，記在這段聊天、這張卡自己的一列（`tv-`，只建立一次）；它之後的輪詢只看這一列，所以某一次讀不到 `TeamsPending` 也不會中途停下。
- **先前對話的舊卡**：`/foundry_new_preview` 之後，舊對話的卡還留在畫面上。個人聊天裡再按，那一步已經決定或過期的，說後來怎麼了；還在等的，範圍和以前一樣：那個回合還記在 `TeamsPending` 時（從 Teams 開的回合通常都是），按下照樣決定；沒記著的仍回「找不到對應的批准卡…」、請到工作台。
- **部署順序**：只有 API 改。relay 不用換，新舊都能用；退版只退 API。另一段對話的卡片例外，要 API 和 relay 都更新，才會在收下這則時就附上。只更新 API 時，這則只有 280 秒那句照實說，同一段對話再傳一則才會看到那張卡；只更新 relay 時和以前一樣。哪邊先上、單獨退哪邊都可以。
- **還沒處理**：(1) 沒送出的那則要主人自己再傳，不會自動補送。(2) 新訊息屬於另一段對話時，只附上收下這則時已經在等的卡。之後才出的，背景卡有自己的通知；主人自己回合的，要等跟著那個回合的 Teams 訊息，或主人的下一則訊息。(3) 「先前的訊息還在等你處理」那一段仍寫打字指令；新訊息被擋下時已經看不到它，只剩沒被擋下、自己先有回覆的少數情況。(4) 已經有一則 Teams 訊息在跟著回合，又按了工作台先決定的另一張卡，例如工作台允許前一張、Teams 允許下一張，回合還在跑時再按前一張：兩則都會拿到下一張卡或結果，同樣的內容出現兩次；下一張卡已經隨沒送出的那則出現過時也一樣。動作不會重複執行。(5) 告警或排程回合的提問再送一次時，不寫原本那張卡上的時限。(6) 個人聊天裡，主人自己的回合在工作台決定或回答後，之後的批准卡或結果不會自己送到 Teams。主人再傳訊息時才補上：批准卡照上面再送一次，結果照 `TeamsPending` 原本的規則附上（工作台開的回合，如果沒有在 Teams 決定、回答或接手過，批准卡也沒有隨另一段對話的訊息附上過，就不會記在那裡，結果只在工作台）；也可以在 Teams 按那張卡的同一個選擇，和在 Teams 決定的一樣接下去。所以「背景」那一段的回合，在 Teams 按第一張的「允許」會帶出第二張；第二張又在工作台允許時，第三張仍要這樣才會出現。(7) 同一段對話的提問隨沒送出的那則再出現後，打字照樣算回答，所以緊接著又傳的一則，可能在主人看到提問之前就被當成回答。另一段對話的提問如果先前已在這段聊天直接顯示過、還在可以打字的時間內，打字也照舊算回答。
- **dev（12-26）**：再傳一則時的兩句話和同一張卡、從工作台開的回合等批准時的說明和那張卡，都看過，見[第 80 版紀錄](../progress.md#release-80-1226)。**還沒看**：按新的那份拒絕後，再按舊的那份「允許」，卡片說出當時的決定。先在工作台允許、再到 Teams 按同一張卡的「允許」，下一張卡會送到，也看過了，見[第 81 版紀錄](../progress.md#release-81-1226)。

<a id="card-update"></a>
## 補充：通知送出的批准卡，在別處決定或過期後改成結果（2026-12-26，做法由總協調定；排程的卡 dev 用網頁版看過，已隨第 80 版上 stage）

**背景**：批准卡在 Teams 和工作台都能決定（「已決定」第 3 項要求兩邊同步），但在工作台決定後，Teams 上那張卡還是原本的樣子、按鈕也還在，看起來像還在等主人。按下去才會說當時的決定。

**決定**：告警、排程、背景工作的批准卡（第 5 節 `CardNotice` 送出的），決定或失效後在原本那一則改成結果、拿掉按鈕，不另送訊息。

- **什麼時候改**：在工作台或打字決定；Hosted 依規則放行而直接執行；Hosted 關掉逾時或中斷的卡；告警這邊關掉的卡（事件結束、被新告警取代，或同一回合的另一張已執行）。都在寫入之後由 `NativeHitlService` 通知，不是定時掃描，所以不牴觸第 1 節的否決。告警與排程的卡沒有回合在等，逾時沒有事件可接：執行器的每分鐘檢查本來就會讀這些卡（[ADR-0028](0028-sre-as-application.md) 第 2 步），順便通知，沒有新的掃描；執行器關著時，這種卡逾時後不會改。
- **顯示什麼**：和當初在 Teams 按下那個選擇一樣：「✅ 已允許…」或「⛔ 已拒絕…」；過期的寫「這張卡已經過期，沒有生效…」；由規則放行的寫「這張卡已經處理過了。」。下面保留目的、原因和內容。在 Teams 按下的卡，relay 已經改過，這裡會再寫一次決定後的樣子。
- **按下舊卡的說法跟著改兩處**：還沒過期就關掉的卡（例如回合或告警先結束），以前也說「已經過期」，現在說「這張卡已經關閉，這一步沒有執行…」；由規則放行、已經執行的卡，過期後按下以前會說「沒有生效」，現在說「這張卡已經處理過了。」。
- **怎麼找到那張卡**：relay 每段對話各跑一份，閒置就清空，記不住卡片。所以 relay 送完通知時，在回答裡依卡片順序附上 Teams 的訊息 ID（`messages`）；API 另存一列（`hm-`＋sha256(卡片 ID) 前 40 碼），不加在 `CardNotice` 裡，因為退版後的舊 API 會拒收多了欄位的列。之後 API 用通知原本的連線、身分和對話位址叫 relay（`card_update`），沒有新的權限。
  - **主人之後改了通知去處（Teams、Slack 互換）也一樣**（2026-12-28）：改的是當初送出的那一張。送出的地方讀 `CardNotice`、`QuestionNotice` 已有的 `relay_oid`，不加欄位，所以修正前送出的卡也適用，退版也不受影響。以前用的是現在的去處：拿著 Teams 的訊息 ID 去改 Slack（或反過來），那張卡的按鈕就一直留著，按下去仍只會說當時的決定。離線測過，還沒在 dev 用真的 Teams、Slack 看。
- **叫 relay 失敗時**：決定已經存好，不受影響：通知只是把卡片排進另一條執行緒，不擋、也不會讓決定失敗。同一張卡最多試 3 次，每次隔 10 秒；都失敗就不再試，卡片維持原樣，按下去仍會照實說當時的決定。讀卡片或對話位址失敗時不重試。
- **部署順序**：API 和 relay 都更新後才有效果，而且只管之後送出的卡。哪邊先上、單獨退哪邊都可以：舊 relay 不附訊息 ID，API 就不存也不叫；舊 API 不看多出的 `messages`；relay 退版後收到 `card_update` 回 422，算一次失敗。
- **還沒處理**：(1) 主人自己回合的批准卡和提問卡（跟著聊天回覆送出的），在別處決定或回答後不會改；通知送出的提問卡見下一點。(2) 主人自己的回合在工作台決定後，下一張批准卡或結果不會自己送到 Teams（[上一節](#held-card)「還沒處理」(6)）。(3) 排隊只在記憶體裡：API 在更新完成前被強制結束，那張卡可能維持原樣；執行器開著時，卡片到期時會再補一次。(4) relay 送出通知但回答遺失、或通知重送過時，先送到的那張不會改；「已送出」沒存成而重送、中間又剛好換了去處時，兩張都不會改。
- **通知送出的提問卡也一樣（2026-12-27 dev 測過，已隨第 84 版上 stage）**：範圍是告警與排程回合的提問，和[告警的結案卡](0029-work-until-done.md)。
  - 在工作台或打字回答後，Teams 那張改成「✅ 已送出你的回答：「…」。」，下面保留問題，拿掉按鈕。不寫「助理會接著做」，因為工作台在回合不等之後仍會收下回答（[剩下的風險](#unattended-question)(2)）；在 Teams 按下的告警或排程提問，那半句會先出現、再改掉。
  - 結案卡沒人回答、事情就有新進展或結束時，改成「這件事有新的進展，這張卡不用回答了。」。
  - 做法沿用上面：relay 收下提問卡也附 `messages`；訊息 ID 和卡上的問題（前面寫了是哪件事）存同一種 `hm-` 列；叫 relay 時另用 `question_update`，因為提問卡沒有步驟可顯示。失敗、部署順序和退版都同上，只有一點不同：API 在更新完成前被強制結束時，結案卡選「同意結案」或不用回答時，會在這件事結束時補上；選「繼續查」，以及告警與排程的提問，不會。
  - **不處理**：(1) 告警與排程的提問等到時限過了，或回合提早結束，都沒人回答時，卡片維持原樣。卡上本來就寫了幾分鐘內回答、沒回答會怎樣，按下會說已經過期；要改得另外在回合結束時查一次提問。(2) 主人在回合等回答時傳訊息，聊天會再顯示一次同一題（[這一節](#held-card)）；那一張不會改，按下仍會說已經回答過。
- **dev（12-26）**：排程的卡在工作台允許、拒絕、放到過期，Teams 那張都改成結果、沒有按鈕，見[第 80 版紀錄](../progress.md#release-80-1226)。**還沒看**：告警和背景工作的卡。

<a id="deny-result"></a>
## 補充：拒絕之後，也等那個回合的回覆（2026-12-26，依 Neal 的手機截圖，做法由總協調定；dev 用網頁版看過主要情況，已隨第 81 版上 stage）

**背景**：Neal 在 stage 的 Teams 拒絕了一步，助理幾秒後就做完並寫好回覆，但那段回覆隔了 11 個半小時，等他傳下一則訊息才出現，標題還寫「先前的回覆（剛完成）」。原因是拒絕時只要回合還在跑，API 就立刻回「已拒絕，這一步沒有執行。」結案。

**決定**：

- **主人自己回合的批准卡，拒絕和允許一樣接下去**：按下的卡馬上改成「⛔ 已拒絕」；relay 繼續等，回合做完就送出它的回覆。助理接著要批准或提問時，那張卡也會馬上送到，以前同樣要等下一則訊息。群組、頻道和舊 relay 也一樣會等。
- **等滿 280 秒還沒做完**：說「已拒絕，這一步沒有執行。」，再接允許時的同一句：個人聊天（relay 會 ack 時）說回覆會附在下一則訊息的回覆前面，其他情況說結果會在工作台。打字拒絕沒有卡片可寫，所以這句要說出已拒絕。
- **標題改成「先前的回覆：」**：會附在下一則的回覆，本來就可能是很久以前做完的。只拿掉時間的說法，不用「幾分鐘內才算剛完成」這種門檻。超過 24 小時的照舊不附。
- **背景卡不變**：告警、排程、轉交回合的卡，拒絕時照第 3 節只說「已拒絕，這一步沒有執行。」，不送結果。這是卡片通知開著（`FA_NATIVE_HITL_CARD_NOTICE=1`，dev 與 stage 都開）時的規則；關著時，`background` 卡本來就和自己回合的卡走同一段程式，所以也跟著改；`detached` 卡（告警與排程）不論開關都只回這一句。
- **和允許相同的限制**：同一個回合的兩張卡幾乎同時按下時，回合的回覆可能送兩次。
- **部署順序**：只有 API 改，relay 新舊都能用。退版只退 API。
- **dev（12-26）**：按「拒絕」後卡片改成「⛔ 已拒絕」，助理的回覆和接著的提問卡都自己送到，見[第 81 版紀錄](../progress.md#release-81-1226)。**還沒看**：等滿 280 秒、群組、舊 relay，只有離線測試。

## 不做（這一版）

- 不用排程時鐘掃描開著的卡（Neal 已否決），也不用時鐘補送通知（第 1 節）。
- 不對同一個 FA Agent 開回合去送通知（第 1 節）。
- 不接 Azure Monitor 告警規則來產生這個事件（第 1 節的比較表）。
- 不通知互動卡：真人回合的卡等 86400 秒，Teams 來的回合本來就在回覆裡帶代碼 [原始碼，`native_teams_relay.py:736-749`]。互動卡在 Teams 只顯示工具名前 60 字的現況，本文不改；要不要比照 ADR-0019 補完整內容，另案。
- 不通知、不在 Teams 處理 Connect 卡；提問卡只有告警與排程回合的會送到 Teams（[補充](#unattended-question)），其他回合的提問從 2026-12-11 起顯示在 Teams 的回覆裡、在個人聊天可以打字回答，2026-12-25 起也可以按選項按鈕（見同一節）。
- 不用 `TeamsPending` 替背景回合「等主人下一則訊息再附結果」；結果只走第 3 節的兩條路，主動送訊成功或 relay ack 之後才標已送。
- 不把結果主動送給從沒在 Teams 看過這件事的主人：主人全程在工作台批准、這張卡沒對 Teams 送過通知時，結果只在工作台（第 3 節）。告警回合與排程回合例外，見[補充：告警回合結果通知](#alert-result-notice)與[補充：排程結束就送結果](#routine-result-notice)。
- 背景卡拒絕之後不送結果（第 3 節）；主人自己回合的卡見[補充](#deny-result)。
- 不叫模型做結果摘要；太長時送開頭與工作台連結（第 3 節）。
- 不改互動回合的結果回覆與長度（第 3 節）。
- 不做 Email、Teams 活動摘要（第 2 節）。
- 按鈕只做背景卡通知的「允許」「拒絕」（預設 `Action.Execute`，可切回 `Action.Submit`），不取代文字代碼，互動回合的批准也仍是文字（第 3 節）。（2026-12-05 起互動回合的批准也有按鈕，2026-12-25 起個人聊天不再寫代碼，見[補充](#one-card)。）
- 不改 600 秒（第 4 節）。

## 對既有界線的影響（另開文件 PR；本文不改這些檔案）

- **AGENTS.md 界線 9**：API 的職責多一項，建議文字：「背景回合待批准卡的逾時與結果事件入口：等卡或剛結束回合的 Hosted 只回報卡片 ID 或回合 RID，API 核對、去重後喚醒該 Agent 的 Teams relay，在主人的個人聊天送批准通知或回合結果（不用排程時鐘；2026-12-03 已決定、尚未實作；[ADR-0020](docs/adr/0020-pending-card-notify.md)）」。寫法比照同一句裡告警入口的「已決定、尚未實作」，實作後再註明程式預設關。排程時鐘與告警入口目前連到 [ADR-0006](0006-team-trust-boundary-grokbot-mode.md) 的補充段；本項建議直接連到本文，不必再於 ADR-0006 加一段。AGENTS.md 的修改另開 PR，不在本 PR。
- **Teams relay 的信任邊（`docs/teams-chat-design.md:190`）擴大**：Neal 2026-10-11 接受的範圍是「僅限互動回合批准卡的 allow_once／deny，只經 `POST /teams-relay/v1/decisions`」。Neal 2026-12-03 決定把背景工具批准卡也納入。新範圍建議寫成：互動回合批准卡照舊；背景回合的工具批准卡，限本文通知已在這個 relay 完整顯示過的卡；仍只有 allow_once／deny，仍只經 `/decisions`；排程提案卡、規則變更、提問回答與 Connect 決定仍只能在工作台。同檔 `:172` 的找卡規則、`:176` 的範圍說明一併改。
- **`docs/teams-chat-design.md` 的主動送訊**：「刪掉了 ……主動送訊」那句 [紀錄，`docs/teams-chat-design.md:114`] 與規則 1 裡較舊的「不碰 Teams API」說法 [同檔 `:146`] 要補一句例外：relay 只在 API 身分呼叫 `invocations` 時主動送一則訊息，內容是固定格式的批准卡通知，或 API 組好的背景回合結果。開文件 PR 時一併核對同檔第 139-145 行（TA1 已改成 `send_activity`）是否還留著舊說法。
- **`docs/teams-chat-design.md` 的批准段**：`:175` 的「既有的 110 秒上限」改成 Activity 版的 280 秒；`:157` 的「N2 沒有主動送訊，所以結果不會自己出現在 Teams」補一句：背景卡在 Teams 批准、或通知過 Teams 的背景卡被允許時，結果改由本文第 3 節送出，不寫 `TeamsPending`。
- **ADR-0018 第 5 節「結果誰看得到」**：現在寫「只寫在該告警的對話。FA 目前沒有主動通知（缺口 7）……」[紀錄，`docs/adr/0018-alert-ingress-push.md:120`]。Neal 2026-12-03 21:00 的決定讓這句不再成立。建議改成：「結果寫在該告警的對話，工作台看得到。告警回合出的背景批准卡由 [ADR-0020](0020-pending-card-notify.md) 通知到主人的 Teams 個人聊天；主人在 Teams 允許，或這張卡已通知過 Teams 而主人在工作台允許時，回合結果也送到同一段個人聊天（太長時送開頭與工作台連結）。主人全程只在工作台處理、卡片沒通知過 Teams 時，結果只在工作台。」同節「出卡後 600 秒過期……沒有人在看工作台，卡片就過期」那一點，也改成連到本文。
- **界線 4**：不改文字。Teams 面沒有 `Behavior.Approve` 委派 token，背景卡的批准和互動卡一樣，靠 relay 身分加 API 核對過等於主人的平台 oid [紀錄，`docs/teams-chat-design.md:190`]；擴大的是適用的卡，不是驗證方式。Hosted 回報事件只講自己 Team 的卡或回合，API 核對呼叫者的 Agent 等於卡片或回合的 Agent。
- 界線 5、6、7 不改文字（第 5 節）。

## 待驗清單（實作時才做；每一項都要另外批准）

| # | 要確認什麼 | 怎麼驗 |
|---|---|---|
| N1 | API 的 managed identity 能呼叫 relay agent 的 `invocations`；需要哪個角色 | dev 讀現有角色指派；不夠時申請一次 IAM 寫入，再呼叫一次 |
| N2 | 經 FA 路徑重現 E2：relay 存下的對話位址，閒置超過 300 秒後由 API 喚醒仍送得到 | dev 個人聊天傳一則，等 6 分鐘，由 API 喚醒一次 |
| N3 | 排程回合出背景卡，60 秒後 Teams 收到含完整內容與代碼的通知；在 **Teams** 回「允許 代碼」後回合繼續；另一次在**工作台**允許後回合繼續 | 前置一：N10 通過。前置二：dev 目前只有 `fa-context-a` 接了 Activity relay，但它的排程是關的；開了排程的是 `fa-context-b`，卻沒有 relay [原始碼，`deploy/dev/dev.json:35-42, 50-56, 121`]。要嘛在 `fa-context-a` 開 dev 排程，要嘛替 `fa-context-b` 發布 Activity relay（租戶寫入，另批）。通過後才能另跑一次排程回合，要求一個需要批准的工具。ADR-0019 V6 已在 12-03 於 `fa-context-b` 跑過，不能再搭那一次 |
| N4 | 兩個 API 副本、API 在回 202 後重啟、Hosted 重送事件時，一張卡只收到一則 | 單元測試模擬兩個寫入者與重送；dev 在喚醒 relay 前重啟 API revision，看 Hosted 下一次事件補送 |
| N5 | relay 不在時最多試 3 次後放棄，卡片照常到期 | 停掉 relay 版本或讓它回 5xx |
| N6 | 沒有對話位址、或主人封鎖 app 時不送、不重試 | 新 Agent 沒聊過天；主人封鎖 app 後出一張卡 |
| N7 | `ContinueConversation` 在 relay 的 Python SDK 下，沒列 `autoSignInHandlers` 時不會因 .NET 那條規則丟 `UserNotSignedIn` | N2 的 log；對照官方 .NET 說明 |
| N8 | API 的 managed identity 呼叫 relay `invocations` 時，`get_request_context().user_id` 是穩定且可核對的值；另一個沒被允許的身分會被拒 | 用 API 的 managed identity 與另一個身分分別呼叫，讀回 `user_id` 與是否送出 |
| N9 | Teams 與工作台搶同一張卡：先寫入的生效，另一邊回「已處理過」（2026-12-25 起，選了不同的說出當時的決定，選了同樣的見[補充](#held-card)）或「已過期」，工具只跑一次 | 單元測試；dev 先在工作台允許、再在 Teams 打同一代碼的「拒絕」與「允許」各一次，App Insights 只有一次工具呼叫 |
| N10 | Activity 版 relay 的文字批准（TA1 計畫 Lane 4）在 dev 實跑通過 | 照 `docs/teams-activity-relay-plan.md:131` 的步驟 |
| N11 | 事件入口只收該卡的 Agent；別的 Agent、別的 Team、互動卡、已過期的事件被拒且不寫通知列；未滿 60 秒回 202 且不寫列。Hosted 碰到 4xx、5xx 或舊 API 的 404 時，卡片照常等到期，工具仍可被批准 | 單元測試；dev 用另一位 Agent 的 token 送一次；用尚未接新路由的 API 或故意回 4xx／5xx，確認等待未中斷 |
| N12 | 背景卡的範圍規則：沒經通知完整顯示的背景卡（例如內容太長、或排程接在 Teams 對話上）在 Teams 打代碼回「請到工作台處理」；排程提案卡仍被擋。批准背景卡之後不寫 `TeamsPending`：下一則 Teams 訊息不附回合結果，也不附別張卡的代碼 | 單元測試；N3 時另出一張參數超過上限的卡；批准後再傳一則 Teams 訊息，確認沒有附上結果或代碼 |
| N13 | 在 Teams 允許，回合在 280 秒內結束：結果是那則「允許 代碼」的最終回覆；relay ack 後 `ResultNotice` 為 `sent`（`via = reply`）；之後 Hosted 的「結果可送」事件不再送第二則 | 單元測試模擬事件早於、晚於最後一次輪詢兩種順序；dev 用 N3 的排程回合，讓批准後的步驟很快結束，看 Teams 只有一則結果 |
| N14 | 在 Teams 允許，回合超過 280 秒才結束：relay 先回「已允許，這一輪還在跑；完成後結果會送到這段聊天……」，回合結束後主動送一則結果（`via = proactive`）；`/decisions` 的輪詢不再附結果。另驗：允許後回合又出下一張卡、`/decisions` 回 `needs_approval` 時，立刻解除 `inline`，下一張在工作台允許後結果能盡快主動送出，不必再等滿 280 秒 | 單元測試兩種情況；dev 讓批准後的步驟跑超過 5 分鐘（例如 `sleep`），看 Teams 收到一則結果 |
| N15 | 工作台允許：卡片通知過 Teams（`CardNotice` 為 `sent`）時結果送到 Teams；卡片從沒通知過 Teams（主人在 60 秒內就在工作台處理）時結果只在工作台；沒有 `TeamsReach` 時只在工作台 | 單元測試三種情況；dev 各跑一次前兩種 |
| N16 | 結果太長：組好的整則超過 24,000 UTF-16 bytes 時送開頭（不超過 4,000 bytes，切在段落、換行或「。」）與工作台連結；280 秒內的最終回覆與主動送訊對同一回合送的**結果段落**相同（整則訊息可能因 `_settle` 附上其他互動回合的舊回覆而不同） | 單元測試用超長結果、單一超長段落、沒有換行的長句；比對兩條路的結果段落 |
| N17 | 背景卡拒絕不送結果：Teams 拒絕只回「已拒絕，這一步沒有執行。」，即使回合已在 280 秒內結束；工作台拒絕不建 `ResultNotice` | 單元測試 |
| N18 | 「結果可送」事件的錯誤與重送：404 與其他 4xx 只記 log，412、429 和 5xx 一樣重跑；5xx、`inline`、`sending` 讓終態通知 task 重跑，重跑不重做非冪等的步驟，收斂在 `sent` 或 `gave_up`；回合回條維持 `completed`。兩個 API 副本同時收到事件時只送一則；`/acks` 遺失時最多多送一則；回合交給接續時，結果仍只送一次 | 先讀 `native_continuations.py` 確認接續回合的 RID 怎麼對回原回合；單元測試模擬 task 重跑與兩個寫入者；dev 在喚醒 relay 前重啟 API revision 一次 |
| N19 | `CardNotice` 與 `ResultNotice` 互不覆蓋：通知 `sent` 之後結果 `gave_up`，或結果 `sent` 之後同一張卡的通知事件再到，兩列各自維持原狀態 | 單元測試 |

**dev 驗證結果（2026-12-04，台北時間 17:33）**

- N1 通過：不用 IAM 變更。API managed identity 在 dev 專案已有 Foundry User 與 Contributor，呼叫 relay 的 `invocations` 回 200。
- N8 通過：relay 設了 `FA_TEAMS_RELAY_NOTIFY_CALLER`（API 身分）時，API 的呼叫被收下；用另一個身分（owner 帳號）呼叫回 403 `caller`，沒有送出。
- 背景卡通知實跑一次（`fa-context-a` 的排程回合，需批准的工具）：API 記 `FA_CARD_NOTICE_RELAY status=200 state=sent`、`FA_CARD_NOTICE_WOKE cards=1 shown=1`，relay 記 `FA_RELAY_NOTIFY kind=card_notice state=sent attempts=1`，訊息送進主人的個人聊天。這張卡刻意不批准，讓它到期。
- 還沒驗：N2（閒置 6 分鐘後喚醒）、N3 的 Teams／工作台批准、N13～N15 的結果通知；其餘 dev 項目（N4～N7、N9～N12、N18 等）也都還沒驗。

<a id="stage-1205"></a>
**stage 部署與實測紀錄（2026-12-05，台北時間）**

- 第 68 版（#1422，約 09:47～10:03）在 stage 開卡片通知、結果通知與 Teams relay。
- 第 69 版（#1425，13:14:47 合併，`53b24a0f`）：deploy-staging run 47482826070 在 13:14:50～13:28:51 成功（14 分 01 秒）；stage API revision 以 `53b24a0` 命名（r156），Healthy 100%；Hosted 是 `fa-stage-a` v119；public-sync run 47484036071 成功（第二道閘門通過），公開 tag `v2026.12.05-69`。這一版的設定只動 stage API：開 `FA_ALERT_RESULT_NOTICE=1`、`FA_TEAMS_RELAY_IMAGES=1`，`FA_WORKBENCH_URL` 指向 stage 工作台；Hosted 與工作台的設定沒變。Teams relay 換成帶圖片的 v2，見 [ADR-0021 的紀錄](0021-teams-reply-images.md#deploy-1205)。
- **告警回合結果通知還沒實測。** stage 旗標已開，但還沒看到一次真的告警回合結果送到 Teams。10:06 那個告警回合跑在第 68 版（旗標還沒開），Teams 沒有訊息，這正是[補充](#alert-result-notice)要補的缺口。14:38:44～14:45:56 把 stage 探針規則啟用一次再停用，沒有觸發：這條 metric 告警從 10:06:41 一直停在 Fired，有狀態的告警要先恢復才會再通知，而它的條件（Replicas>0）不會恢復。要驗得有新的告警事件（新規則，或會恢復的條件）。
- **Teams 1:1 裡，真人自己回合的批准是打字，不是按鈕。這是設計，不是退步，不要當 bug 回報。** 互動卡在 Teams 回覆裡帶「允許 <6 位代碼>」「拒絕 <6 位代碼>」，主人打字回覆；按鈕只出現在經本文通知路徑送出的背景卡（`native_teams_relay.py` 的 `_approval_text`：互動卡給代碼句，背景卡只回 `approval_again` 那句，代碼與按鈕在通知裡；見「不做」裡按鈕那一條）。14:39～14:40 Neal 在 stage 的 Teams 回「允許 453122」，決定被收下（relay `POST /decisions` 200），回合繼續並在 14:40:48 結束。

stage 的對應驗證走 release PR 的 dev 測試報告，stage 部署本身每次由 Neal 核准（第 2 節）。費用：都在 dev，模型費只有 N3、N9、N10、N13～N15 的幾個回合，relay 每次送訊開一個小 session [推論，`docs/teams-chat-design.md:206`]。

## 參考

官方（2026-12-03 初稿時讀取，本修訂沒有重讀；表內「子任務轉述」者由子任務讀原頁並回報原文）：

| 內容 | 標示 | URL |
|---|---|---|
| 主動送訊要 `serviceUrl`、不要寫死；收件人要裝 app；403 `MessageWritesBlocked`、`ForbiddenOperationException`；只存一次 `conversationId`（頁面 2026-11-27） | 子任務轉述 | https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/conversations/send-proactive-messages |
| 每段對話送訊上限、429 指數退避，412／502／504 也要重試 | 子任務轉述 | https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/rate-limit |
| 串流不支援主動送訊；每個串流 10 分鐘上限 | 子任務轉述 | https://learn.microsoft.com/en-us/microsoftteams/platform/bots/streaming-ux |
| Agents SDK 主動送訊要先前回合存下的對話物件、正式環境要持久儲存；`UserNotSignedIn` 預設行為（頁面取回時被截斷，引用都在完整讀到的部分） | 子任務轉述 | https://learn.microsoft.com/en-us/microsoft-365/agents-sdk/proactive-overview |
| `sendMail` 權限 `Mail.Send`、成功回 202 不代表送達 | 子任務轉述 | https://learn.microsoft.com/en-us/graph/api/user-sendmail |
| 活動摘要要裝 app、應用程式權限建議 RSC、手機 allow list（頁面只完整讀到前段） | 子任務轉述 | https://learn.microsoft.com/en-us/graph/teams-send-activityfeednotifications |
| Teams bot 15 秒沒回會重送：重讀時網址轉到 Agent Scopes 頁，沒有找到這句；本文沒有用到這項事實 | 未能重讀 | https://learn.microsoft.com/en-us/microsoftteams/platform/bots/bot-concepts |

repo 內：

- [ADR-0018](0018-alert-ingress-push.md)：告警入口；入口模式（核對、RID、CAS、202）；第 5 節「結果誰看得到」。
- [ADR-0019](0019-owner-approved-remediation.md)：寫入每次出卡、卡片看得到完整內容；V6。
- [ADR-0006 補充：排程時鐘](0006-team-trust-boundary-grokbot-mode.md#api-routine-clock)、[補充：告警入口](0006-team-trust-boundary-grokbot-mode.md#api-alert-ingress)。
- [ADR-0008 部署規則](0008-environment-tiers-staging-cicd.md#2-部署規則)。
- [Teams 對話設計](../teams-chat-design.md)：方案 B、`TeamsPending`、冪等、信任邊、不變條件。
- [Teams Activity relay 計畫](../teams-activity-relay-plan.md)：TA1、Lane 4、E1、E2、TA2。
- [progress 12-03](../progress.md#ta1-stage-b-1203)、[progress 10-11 文字批准](../progress.md#teams-relay-observed-1011)。

## 核對基準

- `origin/main` `ad174152`（#1391），worktree `docs/adr-0020-hitl-card-notify`。程式路徑除另註外，相對於 `src/fa-shared-context-poc/`。
- 初稿讀過：`AGENTS.md`；`docs/status/CURRENT-STATE.md`；`docs/CONVENTIONS.md`（第 7、8 節）；`docs/adr/0018-alert-ingress-push.md`；`docs/adr/0019-owner-approved-remediation.md`；`docs/teams-chat-design.md`；`docs/teams-activity-relay-plan.md`；`docs/progress.md`（`ta1-stage-b-1203`、`stage-v62-1201`～`stage-v64-1202`、`sre-gap-1201`、`teams-relay-observed-1011`）；`shared_context/native_hitl_runtime.py`、`native_hitl_wire.py`、`native_hitl_api.py`、`native_hitl_attention.py`、`native_hitl.py`（第 110～137、234～240、497 行附近）、`realtime_push.py`（開頭）、`native_teams_relay.py`（開頭、`_decide`、`_approval_text`）；`src/fa-teams-relay/README.md`；`scripts/teams-activity-probe/main.py`；`deploy/dev/dev.json`、`deploy/stage/stage.json`、`deploy/azd/profile.defaults.json` 的 TTL 與閒置設定；`web_test_console/README.md:1246`。
- 本修訂（2026-12-03 20:19 +08 之後）另讀或重讀：`AGENTS.md` 界線 2、5、7、9 與批准段；ADR-0018 全文；ADR-0006 `#api-routine-clock`、`#api-alert-ingress`（第 318～341 行）；`native_hitl_runtime.py` 第 50～65、475～520、655～745 行；`native_hitl_api.py` 第 185～210 行；`native_hitl.py` 第 472～500、900～960 行；`native_hitl_wire.py` 的 `NativeHitlAction`、`NativeHitlPendingCreate`；`native_teams_relay.py` 第 1～60、98～110、219～245、470～530、626～750 行；`docs/teams-chat-design.md` 第 150～200 行；`docs/teams-activity-relay-plan.md` 第 31、47、58、82、131、162、226、253～265、299～300 行；`docs/progress.md` 第 10～17、1272～1275 行。
- 本修訂（2026-12-03 21:00 +08）的基準：分支 `docs/adr-0020-hitl-card-notify` 的 `7c748e7a`，是本 ADR 先前 commit `77a13f4c` 與 `origin/main` `95788f90`（#1393）的 merge commit。本修訂另讀或重讀：`AGENTS.md` 界線 9（第 41 行）；ADR-0018 第 5 節（第 111～120 行）；`docs/teams-chat-design.md` 第 108～118、136～200 行；`native_teams_relay.py` 第 1～20、83～133、185～242、469～800 行（`decision`、`ack`、`_settle`、`_earlier`、`_decide`、`_settled`、`_reply`、`_result`、`_approval_text`、`_size`、`_compose`、`RelayReply`、`TEXT`）；`src/fa-teams-relay/main.py` 第 27～200 行（`WAIT_SECONDS`、`relay`、`acknowledge`、`answer`、`on_message`）；`native_sdk.py` 第 1366～1383、1472～1524 行（`notify_terminal`、`terminal`、`completed`、`on_terminal` 接線）；`native_hitl_runtime.py` 第 1014～1084 行（`_end`、`finish_turn`、`interrupt_handed_off`）；`native_turns.py` 第 491～535、542～552、1687～1717 行（終態通知 task 與重試）；`native_hitl_api.py` 第 25～45、192～205 行；`native_team_memory.py`、`native_private_memory.py` 開頭；`scripts/teams-activity-probe/main.py` 第 125～131、185～196 行；`deploy/azd/fa_azd.py` 中 `FA_CONSOLE_URL` 的出現處。官方頁沒有重讀。
- 沒有執行任何測試，沒有呼叫 Azure，沒有碰 8765。
- 本基準已含 #1393：ADR-0019 第 238 行已把 TTL 預設寫成 `native_hitl_wire.py:24,134`；V6 已在 12-03 dev 通過（同檔 `:432`，`docs/progress.md:17`）。

## Neal 要決定的事：已全部決定

上一版列的三項（去重預設、通知等幾秒、背景卡在 Teams 批准後結果要不要回到 Teams），Neal 已在 2026-12-03 21:00 決定，見「已決定（Neal 2026-12-03）」。目前沒有其他需要 Neal 決定的問題。實作、待驗清單的每一項與每次 stage 部署仍要另外批准。
