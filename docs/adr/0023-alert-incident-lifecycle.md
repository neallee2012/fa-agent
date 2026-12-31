# 告警事件從查因到修好：提案、主人批准、執行、持續驗證

狀態：**已決定，dev 已驗（見[驗證結果](#resolved-only-results)）**；2026-12-09 起觀察只看 Azure Monitor 是否解除，見 [resolved-only](#resolved-only)｜提出日期：2026-12-07 +08｜起因：Neal 2026-12-07 09:43「我希望FA Agent可以自主的end to end resolved incident，問題resolve前，要可以主動的定位根因，主動提出解決方案，取得允許後，執行修復的方案。」與 09:51「執行修復的方案後，需要持續驗證incident是否有真的resolve。」接在 [ADR-0022](0022-sre-poc-lessons.md)（查證合約）之後。

（2026-12-26 起，回條有 `outcome` 的告警回合改由 [ADR-0029](0029-work-until-done.md) 的「工作」接手，不再開本文的觀察。2026-12-27 起觀察的程式已刪（已隨第 85 版上 stage），沒有 `outcome` 的也開工作；本文是歷史紀錄。）

原則（Neal 2026-11-24）：只做防資料遺失、重複執行、明顯錯誤的最小機制。

標示：[原始碼]＝讀了本 repo 的程式；[dev 實測]＝dev 上跑過；[推論]＝沒有直接證據。

## 流程（2026-12-07 改成兩步，Neal 20:53 確認）

（2026-12-11 起由 [ADR-0028](0028-sre-as-application.md) 第 2 步「一起刪掉」取代，未合併：建議卡、按卡後的追問回合與 `FA_ALERT_PROPOSAL_MINUTES` 已刪，修復改走不等人的批准卡；「未執行（待批准）」不再開觀察。本節以下的建議卡與追問回合描述是歷史紀錄。）

```
告警 Fired ─► 告警事實訊息（Teams，每則告警一次）
          ─► 告警回合：唯讀查因（官方 skill、狀態、Resource Health、Activity Log、指標）─► 根因／證據 ─► 修復提案
                 ├─ 能修 ─► 「建議下一步」一項【需主人批准】＋「處置結果：未執行（待批准）」─► 等主人按（proposed）
                 ├─ 刻意／自動停止、沒有明確修法 ─► 「處置結果：未執行（需主人處理）」─► 結案：只回報、未修復（接在結果上方）
                 └─ 預期中的外部原因 ─► 「處置結果：不需修改」─► 驗證中
proposed ─┬─ 主人按建議卡 ─► 追問回合：只呼叫那一個寫入（出批准卡）─┬─ 允許 ─► 執行 ─► 「已執行」─► 驗證中
          │                                                     ├─ 拒絕 ─► 結案：已拒絕（沒有改任何東西）
          │                                                     ├─ 卡片逾時 ─► 結案：逾時未處理（沒有改任何東西）
          │                                                     └─ 失敗或回合沒完成 ─► 結案：需要你處理（升級）
          └─ 30 分鐘沒按（FA_ALERT_PROPOSAL_MINUTES）─► 結案：逾時未處理（沒有改任何東西）
逾時或結案後才按建議卡 ─► 卡上直接回「這個建議已逾時（…結案），沒有送出」；不送回合、不喚醒 Agent、不出批准卡（2026-12-08 起）
驗證中 ─(不開檢查回合，時鐘每分鐘依序判斷；2026-12-09 起，見 resolved-only)─┬─ 同一條規則又 Fired ─► 結案：告警又觸發（重開）
                                              ├─ Azure Monitor 送了 Resolved ─► 結案：已解決
                                              └─ 處置後過了觀察期仍沒解除 ─► 結案：需要你處理（升級）
```

每個結案都只發一則結案通知（見[結案通知](#結案通知)）。

## 狀態與時限

（2026-12-11 起由 [ADR-0028](0028-sre-as-application.md) 第 2 步「一起刪掉」取代，未合併：建議卡、按卡後的追問回合與 `FA_ALERT_PROPOSAL_MINUTES` 已刪，修復改走不等人的批准卡；「未執行（待批准）」不再開觀察。本節以下的建議卡與追問回合描述是歷史紀錄。）

`AlertWatch.state`：`proposed`（等主人按，`deadline`）、`verifying`（等 Azure Monitor 解除，`deadline`＝處置開始＋觀察期）；結案狀態 `resolved`、`escalated`、`reopened`、`reported`、`expired`、`rejected`。每個綁定只留最新一筆；舊列（沒有 `action`、`root_cause`、`deadline`、`followup_rid`、`notified`）照常讀。

| 情況 | 做法 | 依據 |
|---|---|---|
| 主人沒按建議卡 | `FA_ALERT_PROPOSAL_MINUTES`（預設 30）分鐘後時鐘把 `proposed` 改成 `expired`，發結案通知「逾時未處理（沒有改任何東西）」 | `_watch_due` |
| 主人按了建議卡 | 期限延到按下後 35 分鐘（批准卡 TTL 1800 秒＋5 分鐘），時鐘每分鐘讀一次那個追問回合，結束就照它的「處置結果」走 | `followup_started`、`_followup_poll` |
| 批准卡沒人按 | 卡片到期就不執行；追問回合回「未執行（逾時）」→ `expired`。期限見 [ADR-0020](0020-pending-card-notify.md) 「現況」第 6 點 | 既有 HITL [原始碼，`native_hitl.py:497`] |
| 期限過了或結案後才按建議卡 | 2026-12-08 起直接拒絕，見[補充：逾時或結案後按建議卡](#late-press)。`followup_started` 不再把 `expired` 改回 `proposed`；`expired` 保留 `deadline`，當成結案時間 | `suggestion_closed`、`followup_started` |
| 期限過了才按允許 | 按建議卡時提案還開著（watch 沒記到那次按下，例如 412），卡片還有效時，允許照常執行；追問回合寫「已執行」就從那時開始驗證（`expired` 也接受），之後再發一次結案通知 | `followup_ended` |
| 追問回合停在批准卡，同一個 Agent 有告警在等 | 2026-12-08 起時鐘取消那個追問回合，卡片隨回合關閉、不能再允許；提案還開著就改成 `expired`，發一次結案通知。見[補充：停在批准卡的追問回合不擋告警](#t58) | `_release_parked`、`_release` |
| 主人拒絕 | 不執行，合約禁止再呼叫同一個寫入；`rejected` | 既有卡片＋本合約 |
| 卡片過期後才按 | 不執行（過期的卡不能決定） | 既有 HITL |
| 重按、兩台同時按 | 卡片決定是 CAS，只記第一次；工具只跑一次 | 既有 HITL |
| 一張卡只管一個動作 | 每個寫入呼叫各一張卡；合約規定提案只有一個動作、不准在提案外寫入、被拒／逾時／結果不明不准再呼叫 | 既有 `arm_write`＝`always`＋本合約 |
| 觀察中結案 | API 時鐘每分鐘看一次，依序判斷重開、已解決、過期限（`closing`）；結案是 watch 列的一個 CAS（依 `fix_rid`＋`started_at`），重啟、兩個 replica 都只會改一次。2026-12-09 起取代原本的檢查回合 | `native_alerts._watch_due` |
| 等批准或觀察期內 Resolved | 記下時間（修復回合還沒結束就到的也算，開始觀察時會查） | `_watch_seen`、`_watch_ended`、`followup_ended` |
| 觀察期內同規則又 Fired | 如果開了新回合：下一個 tick 單獨發結案通知「告警又觸發（重開）」，新告警的回合照常查因、提案（它會開始這個綁定的下一筆）；如果綁定正忙（例如別的規則的回合在跑），只記時間，下一個 tick 結案「重開」，排在「已解決」之前 | `_watch_seen` |
| 等批准時來了新告警 | 新告警回合的提案取代舊的 `proposed`；舊建議卡再按，2026-12-08 起直接拒絕（「已經被較新的告警取代」），不送回合 | `_watch_ended`、`suggestion_closed` |
| 再修一次 | 一律是新的提案和新的卡片；觀察本身絕不寫入 | 本合約 |
| 重送、重啟、兩個副本 | 每個轉換是 watch 列的一個 CAS，request ID 由轉換本身決定（追問回合 RID；到期用 `fix_rid`＋`deadline`；通知用 `fix_rid`＋狀態＋追問回合 RID），重放不會再改；結案通知各自一列 `ResultNotice`，只送成功一次 | `_watch_change`、`ResultEvents._send_text` |

**ADR-0028 第 2 步（2026-12-11，dev r5132 起上線，stage 第 73 版起上線）：** 告警回合出了 `detached` 批准卡時，事件改由卡片紀錄推進，不讀「處置結果」：待批准仍是 `proposed`（記 `cards`，沒有提案期限，卡片自己的期限算數）；一張卡執行完成就進 `verifying`，之後照本文只等外部解除；全部被拒 `rejected`、卡片逾時 `expired`、已批准但沒有執行是新的結案狀態 `not_run`、結果不明 `escalated`；`proposed` 時收到 Resolved 直接 `resolved`（沒有改任何東西）。事件離開 `proposed` 時 API 關掉它其他的卡。細節見 [ADR-0028「告警事件跟著卡片紀錄」](0028-sre-as-application.md)。沒有出卡的告警回合（dev 與 stage 第 73 版起都開旗標；旗標關時的舊說明 12-13 已刪，見 ADR-0028「旗標關時的舊說明刪除」）：只回報的回覆沒有「處置結果」與「修復提案」行，不開觀察、沒有「只回報」結案通知，而且卡片說明沒有本文「人手動停止本身不算刻意」那句（見 ADR-0028）。

## 已有 vs 這次做的

| 環節 | 已有 | 這次做的 |
|---|---|---|
| 告警進來、開唯讀回合 | ADR-0018 | — |
| 查因 | ADR-0022 合約 | — |
| 修復提案 | 沒有固定格式；後綴還寫「不改任何資源」 | 後綴改成：主人的告警指示允許修復時，才提出一個動作的提案（動作／範圍／回復／驗證）並呼叫那一個寫入工具；不允許就照舊只讀 |
| 批准 | 卡片＋Teams 允許／拒絕（ADR-0019、0020） | — |
| 執行 | ARM MCP 寫入工具（scope 形狀已用 `tool_notes` 修好） | — |
| 執行後驗證 | 沒有 | 等 Azure Monitor 解除；處置後過了觀察期沒解除就交給主人（2026-12-09 起，原本的檢查回合已拿掉） |
| 結案／升級通知 | 告警結果通知（ADR-0020） | 結果第一行加上結案或升級的說明（2026-12-07 起改成多行結案通知，見[結案通知](#結案通知)） |

修復開關放在主人的告警綁定內容，不新增 wire 欄位：新欄位會讓還沒換版的 Hosted session 拒收告警（明顯錯誤）。

## 設定

API 環境變數（需要 `FA_ALERT_RESULT_NOTICE=1`，否則啟動失敗）：

| 變數 | 預設 | 意思 |
|---|---|---|
| `FA_ALERT_VERIFY_WINDOW_MINUTES` | 0＝關 | 處置後等 Azure Monitor 解除的期限；dev 30。開了才有告警事實訊息、等批准、結案通知 |
| `FA_ALERT_PROPOSAL_MINUTES` | — | ADR-0028 第 2 步刪除，改由批准卡的期限決定 |

（ADR-0028 第 2 步後 API 不再讀 `FA_ALERT_SUGGESTION_CARD`；下面的部署檢查要在開 detached 旗標的 stage release 改掉。）主人要按得到提案，還要 `FA_ALERT_SUGGESTION_CARD=1`（建議卡）。告警回合不再自己寫入，修復只從建議卡執行，所以部署前的設定檢查（`deploy/stage/ci_deploy.py` 的 `api_alert_suggestion_card`，`check()` 會跑）拒絕 `FA_ALERT_INGRESS=1` 卻沒有 `FA_ALERT_SUGGESTION_CARD=1` 的環境設定；這和觀察期開不開無關。

Hosted 的後綴文字（`ALERT_RCA_CONTRACT`、`ALERT_REMEDIATION_CONTRACT`；2026-12-09 起沒有檢查回合的 `ALERT_CHECK_CONTRACT`）隨 Hosted 程式上線，不需要旗標；主人的綁定沒允許修復就不會提案。Hosted 還沒換到兩步合約前，告警回合照舊會自己呼叫寫入並寫「已執行」，API 照舊從那個回合開始觀察。

## 讀回覆的方式與風險

API 用回覆文字判斷：最後一行「處置結果：」（`disposition`：已執行、不需修改、未執行（待批准／拒絕／逾時／失敗／需主人處理））決定下一步。模型如果誤寫「已執行」，最壞情況是等到期限升級，不會多寫入 [推論]。watch 列只存兩行：「根因：」（裁到 200 字）和修復提案的「動作：」（裁到 160 字），用來寫結案通知；其他回覆文字不寫進 log 或資料列。2026-12-09 起不再讀「驗證：」行，也不存修復提案的「驗證：」（resolved-only）。

<a id="告警事實訊息"></a>
## 告警事實訊息

觀察期開著（`FA_ALERT_VERIFY_WINDOW_MINUTES`>0）時，告警回合送進 Hosted、還在跑的時候，API 先送一則：

```text
告警「<規則>」（<嚴重度>，觸發）
說明：<告警規則的說明，最多 200 字；規則沒填就沒有這行；2026-12-24 加，第 77 版上 stage>
資源：<資源名稱，最多 5 個>（另有 N 個）
觸發時間：<YYYY-MM-DD HH:MM>（台北時間）
助理正在查原因，查完會把根因、證據和建議一起傳給你。
```

2026-12-08 起每行之間空一行，理由同結案通知（見[補充：t56](#t56)）。

2026-12-12 起（dev 實測：前一天的互動問題沒回答，告警回合整晚排在後面，事實訊息卻說「正在查原因」）：一台 VM 一次只跑一個回合，所以告警回合還在 `accepted`、而同一個 Agent 另有一個回合在同一個 Hosted session 還在跑（`accepted`／`started`）且有一張待主人處理的卡（問題、批准或 Connect；2026-12-26 起，回合出了卡仍自己做完的批准卡不算）時，最後一行換成：

```text
助理在<建立時間> 問了你下面的問題／有一步要你批准／要你完成連線，還在等你回答／處理；這則告警排在後面，回答／處理完才會開始查原因。沒回答／處理的話，問題／這一步／連線要求會在<過期時間> 過期。
問題：<問題，最多 200 字>（只有問題卡；選項逐行列出，和提問卡一樣，按鈕可能看不全時才編號）
請到工作台回答；如果這段聊天之前就問過你這個問題，直接在這裡回答也可以。（問題卡）
請到工作台處理。（批准卡、Connect）
```

時間是「台北時間 MM-DD HH:MM」，取自那張卡本身。問題卡的最後一行只說得到的事：主人在 Teams 看過這個問題時，那則訊息自己寫著能不能直接打字回答（個人聊天、卡片通知開著、聊天接著問問題的對話時才能）；事實訊息本身不顯示批准代碼，所以批准卡與 Connect 只指向工作台。卡是從 Team 待處理清單（`read_team_attention`）找，2026-12-26 起讀完各頁（以前只看第一頁 20 張）；讀不到、組不出句子或沒有符合的卡時，照舊寫「正在查原因」。找卡在 claim 之前做，讀得再慢也不吃掉送出要用的 lease；列已 `sent`／`gave_up` 時不找，每個 tick 仍只讀一次列。

dev 實測（2026-12-12 13:48，r5134，[ADR-0028 Teams 實測](0028-sre-as-application.md#teams-dev-1212)）：告警回合排在 13:38 的互動提問後面時，Teams 的事實訊息照上面的格式點名那個問題、寫出 12-13 13:38 過期與怎麼回答；在 Teams 回答後告警回合才開始。

每則告警一列 `ResultNotice`（RID 是 `facts-`＋sha256(告警 RID)），claim／lease／最多 3 次和結果通知相同；送成功或放棄後，之後每個 tick 只讀一次列。送不出不影響告警回合與結果通知。檢查回合不送。告警的欄位照第 3 節「看得見」跳脫、裁長度；log 只有 `FA_ALERT_FACTS_*` 與狀態。

<a id="先確認根因"></a>
## 先確認根因

告警回合的開頭區塊在「信心」後面多兩行：

- `根因：<原因本身，例如 Activity Log 那筆的呼叫者、操作、時間（台北時間）>`；查不出只寫 `根因：根因未確認`，讀了哪些寫在「已查」（2026-12-08 起；之前是 `根因未確認，已查：<讀了哪些>`）。
- `證據：<支持根因的讀值>`。

2026-12-08 起合約另外要求（見[補充：t56 的一致性與格式](#t56)）：根因不可只寫「根因已確認／根因未確認，已查：…」；結論、根因、信心一致；列了 Activity Log 為已查，就要寫那筆的呼叫者、操作、時間，沒讀就不列。

合約要求先唯讀查狀態、Resource Health、事件前後的 Activity Log 與告警指標；Activity Log 有人停止或改動資源時，那一筆就是根因。根因寫出來之前，修復提案只能是「無」，也不能呼叫寫入工具。`FA_ALERT_RESULT_CHECK=1` 時，Teams 結果缺「根因」「證據」會在格式檢查那一行列出（「根因未確認」算有）；檢查回合不跑這個檢查，它自己的「證據：」行不衝突。

<a id="兩步先查因再批准"></a>
## 兩步：先查因再批准

告警回合絕不呼叫寫入工具。能用一個工具修好、主人的指示允許時，回覆最後是「建議下一步」只有一項 `【需主人批准】<動作>`，最後一行 `處置結果：未執行（待批准）`。建議卡（[ADR-0020 補充](0020-pending-card-notify.md#alert-suggestion-card)）按下去，是那段告警對話裡主人的新回合；只有那個回合呼叫那一個寫入工具（這時才出批准卡），執行後讀一次驗證目標，最後一行 `處置結果：<已執行｜未執行（拒絕）｜未執行（逾時）｜未執行（失敗）>`；仍然不能說已恢復，只寫「尚未確認穩定」。

只回報：根因是刻意或自動的停止，修復提案寫「無，<原因>」，不放建議項目，最後一行 `處置結果：未執行（需主人處理）`，結案通知接在那則結果上方，不等 Azure Monitor 解除。已知的自動停止列在 `native_routine_wire.KNOWN_AUTOMATION`（ADR-0028 第 4 步已刪，改由主人的綁定指示寫）：目前只有 Microsoft MCAPS 治理（tenant `00000000-0000-0000-0000-000000000065`，每天約 16:47 台北時間的 deallocate／stop），這種情況絕不提議重新啟動。主人的指示說是刻意的人工操作、或沒有明確修法、或修法不在工具內，也一樣只回報。有人手動停機或改設定（Activity Log 的呼叫者是使用者）本身不算刻意：主人的指示沒說是刻意的，就照常提出修復，由主人在卡上決定（dev 2026-12-08 run17：模型把 admin 的手動關機當成刻意而只回報，合約因此補寫這句，見 [ADR-0026](0026-sre-review-fixes.md)）。

API 怎麼知道主人按了：卡片第一次按下、還沒有人占用這張卡時，relay 先問 `suggestion_closed`（見[逾時或結案後按建議卡](#late-press)），提案已逾時或結案就直接拒絕。之後 API 這一側的 Teams relay（`TeamsRelay.suggestion`）在回合結束前的每次輪詢都呼叫 `followup_started(告警 RID, 回合 RID)`（同一次按下只改一次，所以第一次沒存到，例如 412 或當機，下一次輪詢會補上），回合在 relay 輪詢內結束時呼叫 `followup_ended`。relay 只輪詢 280 秒，等批准卡的回合常常更久，所以告警時鐘每分鐘也讀一次那個回合，結束就自己呼叫 `followup_ended`；兩邊重複呼叫沒關係（同一個 request）。追問回合的結果 2026-12-08 起由告警時鐘送，relay 的回覆不帶（見[補充：追問回合的結果由告警時鐘送](#followup-result)）。只回答唯讀項目、回覆沒有「處置結果」、或只回報（「未執行（需主人處理）」、「修復提案：無」）的追問回合不改狀態，提案照常等到期。接線：`install_alert_routes` 把服務放在 `composition.alert_followup`，relay 用 `getattr` 讀，沒有 import 迴圈；`src/fa-teams-relay` 與 HITL wire 都沒改。

**已知限制：打字批准不算。** 主人沒按建議卡、而是在告警對話打字要求修復（或打「允許 代碼」批准那次回合的卡），API 不知道那個回合是這次提案的追問，watch 停在 `proposed`，到期後結案通知會寫「逾時未處理（沒有改任何東西）」，即使那個打字的回合其實執行了寫入。要讓觀察接上，請用建議卡。

<a id="結案通知"></a>
## 結案通知

每筆 watch 結案只發一則「告警「<規則>」（<嚴重度>）」，每行之間空一行。2026-12-24 起（Neal；CODE/offline，dev 未看）先寫結果和要不要主人處理，最長的處置放最後：

```text
狀態：<已解決｜需要你處理｜告警又觸發｜逾時未處理（沒有改任何東西）｜已拒絕（沒有改任何東西）｜批准後沒有執行（沒有改任何東西）>

原因：<為什麼>。我不會再自動改任何東西；要我繼續處理，直接在這裡告訴我，要改東西時會再請你批准   ← 「已解決」沒有這行

解除：<HH:MM（台北時間）｜還沒收到告警解除的通知>

處置：無（沒有改任何東西）   ← 有動作時這行是粗體標題「處置」，下面接每一個動作
```

- **用字**：2026-12-24 起，這則訊息不再附內部狀態名稱「（升級）」「（重開）」；本文的狀態圖與歷史紀錄照舊。結案後 30 分鐘內在這裡回覆，會接到那次告警的對話（[ADR-0020 補充](0020-pending-card-notify.md#alert-follow)）。
- **不寫「在處置之前」**：2026-12-25 起拿掉。它拿解除時間和時鐘看到處置完成的時間比，後者會晚一兩分鐘，處置後很快解除就會寫反（dev 12:20 執行、12:21 解除、12:22 才看到）。告警回合結束、事件建好之後，先解除的告警再按「允許」不會執行。在那之前按的仍會執行，記下的解除時間是建事件的時間，通知看不出先後。
- **處置寫出每個動作的完整內容**：和批准卡同一種顯示（[ADR-0020 補充](0020-pending-card-notify.md#readable-steps)），目的與原因（助理有寫才有）、工具、目標、參數一行一項，完整 JSON 在「顯示原始 JSON」。之前是工具加一整行 JSON、裁到 160 字，主人看不到改了哪台。
- **多個動作**照出卡的順序列「第 1 個動作」「第 2 個動作」（主人反過來允許時，不等於執行的先後），不確定有沒有執行的那個在標題寫明，因為那是主人要去查的。只有一個動作時不加標題。
- **放不下時**先改送同樣內容的文字，再放不下就只留工具與目標，寫明到工作台看。relay 還是舊版、或卡片紀錄讀不到時，寫工具、資源（名稱與資源群組）和「完整參數在工作台」。
- 動作在送出時才從卡片紀錄讀回，watch 列沒有新欄位，舊版 API 回退後仍讀得懂。

**2026-12-24 以前的格式（歷史）**，多行；每行之間空一行（2026-12-08 起，見[補充：t56](#t56)）：

```text
狀態：<已解決｜需要你處理（升級）｜告警又觸發（重開）｜只回報、未修復｜逾時未處理（沒有改任何東西）｜已拒絕（沒有改任何東西）>

根因：<回覆寫出的原因本身>   ← 只有寫出原因才有；根因未確認或只寫「根因已確認／未確認，已查：…」就省略這行

Azure Monitor：<告警 HH:MM 已解除（台北時間）｜到結案時還沒解除｜沒有觀察（只回報，不等告警解除）>

檢查：第 1 次 穩定、第 2 次 穩定、第 3 次 穩定（觀察 30 分鐘）   ← 有檢查才有；沒回報的那次寫「無法確認」

處置：<修復提案的動作（完整 ARM 資源 ID 換成「名稱（資源群組）」後裁到 160 字）｜無（沒有改任何東西）>

原因：<為什麼>。我不會自動再改任何東西；要再修，需要新的提案和你的批准   ← 升級、重開、逾時、拒絕才有
```

- **接在結果上方**：檢查回合結案（已解決、升級、重開）和告警回合只回報時，放在那則結果的標題下面，和結果同一則，前後各空一行，重送時寫法相同（`closed_by`）。
- **處置用縮寫（Neal 2026-12-08）**：結案只是告訴主人改了什麼，完整的 `/subscriptions/…/providers/…/<名稱>` 換成「<名稱>（<資源群組>）」；名稱後面的子資源或操作照留（`vm-1/extensions/ama`、`vm-1/start`），不會只剩最後一段而看不出是哪台。批准卡仍顯示完整 ARM 資源 ID（[ADR-0019](0019-owner-approved-remediation.md)，Neal 2026-12-04），因為按之前要確認的是精確目標。
- **單獨一則**：到期、拒絕、追問回合失敗、新告警的 Fired 重開，沒有哪個回合的結果可以接，時鐘發一則「告警「<規則>」（<嚴重度>）」，空一行再接上面幾行（標題不帶狀態，第一行「狀態：」已經是）。每筆一列 `ResultNotice`（RID 是 `close-`＋sha256(`fix_rid`、狀態)），送成功或放棄後在 watch 列記 `notified`，不再送。
- 已知的剩餘風險：單獨結案通知還沒送出（relay 結果不明，要等 120 秒租約）時，新告警回合結束、取代了這一筆，這則就不會再送 [推論；告警回合通常比租約長]。

## [dev 實測] run16 證據（2026-12-07，Asia/Taipei）

操作員 19:54:35 執行 `az vm stop`（Activity Log 呼叫者 `admin@contoso…`），告警 19:57 觸發。Neal 收到：19:59 批准卡通知（只有工具、目標、參數，看不出是哪個告警、為什麼）、20:00 回合結果；Azure Monitor 20:09 解除時沒有訊息；第 1、2 次檢查安靜；20:35:11 一行「事件已解決」接在第 3 次檢查的原始回覆前面。回合讀了 Activity Log 和 Resource Health，卻只寫「VM 先前被人工關機」，沒有呼叫者、操作、時間；合約也沒有要求在提出寫入前先寫根因。這些就是上面四節要補的：先有事實訊息、先寫根因、告警回合不寫入、每筆一則完整結案通知。

## 不准空轉（2026-12-07 補，Neal 10:15–10:17）

test10 證據：主人回「好」之後，回覆只有「重點：好」。那個回合 10:14:01 (Asia/Taipei) 送出，invocation `inv_732dcad31c270bea00FubWxBntUW5CCaVT8TtHipgjdeuzHPTH`，RID sha256 `1edf70e6…6711`，agent version 254，0 個工具呼叫，2.4 秒就 agentStop [dev 實測，AppTraces]。前一則「有修復方案嗎」（10:13:31）也是 0 個工具。原因：合約只講「同意下一步就做」，模型把「好」當成閒聊，加上主人偏好的「重點：」格式，就變成只回音。不用關鍵字清單，改成兩層：

- **L1 預防（後綴）**：告警對話裡（第一回合和之後的追問）不准「要不要我幫你…／如果你要，我可以…」這種只讀的提議，直接做完附結果；唯一能問主人的是變更，而且只能透過修復提案和卡片。「重點：」這類格式偏好只決定怎麼寫，不能取代內容；不准只重複主人的話或只承諾之後做。信心到「高」就寫修復提案，不再用口語提議。標籤：只有查詢和讀取算「可直接做・唯讀」；改程式、腳本、設定、部署、流量、資源（不論是誰的）一律「需主人批准」。
- **L2 變更走結構化批准**：每個寫入工具呼叫各自一張允許／拒絕卡（既有 `/native-hitl/v1/authorize`；ARM 寫入預設 `always`）。答案是按鈕的結構化值，不解析文字；卡片待決時主人打的字，relay 回「等批准中」，不當成答案（既有 `_waiting`／#1445 的問題卡邏輯）。
- **L3 守門已刪（2026-12-10，Neal 核准）**：原本 API 用字數和承諾字眼判斷回覆是否空轉再補跑一次，只在 dev 開；12-07 上線到刪除前，dev 紀錄裡一次都沒觸發，stage 從沒開。依 [ADR-0028](0028-sre-as-application.md) 不用規則判斷模型，之後再看到只回一句就停，改提示或模型。

## 不需修改的處置

原因是預期中的外部因素（例如測試流量）時，提案寫「修復提案：不需修改，<原因>」，最後一行「處置結果：不需修改」；API 一樣開始觀察，觀察期乾淨才結案。

## 還缺

- （2026-12-07 已做）觀察只從告警回合開始：現在按建議卡的追問回合寫「已執行／不需修改」也會開始觀察（見[兩步](#兩步先查因再批准)）。打字的追問仍然不算，見那一節的已知限制。

## 還沒做的

- （已做，[ADR-0026](0026-sre-review-fixes.md) 第 1 項，#1468）追問回合有批准卡時，由卡片紀錄（允許＋工具送出執行）決定開始觀察或結案；沒有卡才看回覆文字。
- Resolved 事件本身不開回合，只記進觀察紀錄；沒在觀察中的 Resolved 照舊只列進「沒開回合的告警」。
- agent 的寫入權限：目前 ARM 連接器以 `fa-arm-demo` 代理，只在 `rg-fa-demo-dev` 有 Contributor；要修別的資源，需要另外授權（提案，見下）。

## 給 Neal 決定（沒有執行）

- **stage**：`deploy/stage/stage.json` 加 `FA_ALERT_VERIFY_WINDOW_MINUTES`（2026-12-09 起沒有 `FA_ALERT_VERIFY_EVERY_MINUTES`）；stage 綁定內容要寫明允許哪種修復。要走 release PR。
- **權限**：要讓 agent 修 FA 自己的 API（例如重啟 revision），要給 `fa-arm-demo` 該 app 的寫入角色；這等於讓 agent 能動自己的生產元件，建議先不給，只在 demo RG 驗證。

## 驗證

- 單元（建議卡、追問回合與 `test_native_alert_parked_followup.py` 的部分已由 ADR-0028 第 2 步刪除，以下為歷史）：`tests/shared_context/test_native_alert_watch.py`（開始、只開一次、乾淨結案、復發升級、期滿沒 Resolved、無法確認、重開、忙碌時重開）；`test_native_alert_two_step.py`（`disposition`、根因與動作行、每種結案文字、事實訊息、合約文字、等批准、到期、按下延長、追問的各種結果、期限後才允許、新告警取代、時鐘跟追問回合、結案通知與事實訊息的重送與只送一次、relay 接點；2026-12-08 加：結論／根因／信心矛盾、佔位根因、Activity Log 證據、結案通知只有一個「結案：」且逐行分開、逾時或結案或被取代後按建議卡被拒且沒有送出回合、輪詢已送出的回合不被拒、讀不到 watch 時先拒絕且卡片未被占用）；`test_native_alert_parked_followup.py`（T-58，見[該節](#t58)）。
- dev：`vm-fa-demo2`（`rg-fa-demo-dev`）`az vm stop` 讓可用度指標變 0 → 告警 → 提案「啟動 VM」→ 卡片送到 Neal 的 Teams（停在這裡等 Neal 按）→ 執行 → 觀察 30 分鐘 → 結案通知。

## 補充：權限擋住時的提案、VM 電源狀態、別人改回狀態（2026-12-07，dev run11）

- **權限擋住**：讀取一直 403（AuthorizationFailed）、因此查不出原因時，「開權限」本身就是修復提案：寫出錯誤裡的身分（client／object id）、被拒的 action 和最小 scope，要求能涵蓋的最小唯讀角色，標「需主人批准」，Agent 不自己授權；絕不要主人自己去查、貼資料。run11 的例子：`ca-fa-azmcp-dev`（object id `6589df1c-…`）在 `rg-fa-demo-dev` 沒有角色，Neal 11:43 同意後加了 Reader。
- **VM 電源狀態**：ARM connector 的 `get_resource` 一般 GET 沒有 powerState；當時在 `arm_read` 加了 tool note，要讀 `<VM resourceId>/instanceView` 的 `statuses`。這個 note 已刪，診斷知識改用官方 skill（[ADR-0024「刪掉的東西」](0024-official-azure-skills.md#刪掉的東西)）。
- **觀察期內狀態被改回**：檢查回合看到狀態退回時，先讀 Activity Log 是誰改的；排程、policy 或其他呼叫者造成的，仍回「復發」（照常升級通知主人），但在「證據」寫明是誰改的，不算修復失敗。

## 補充：執行後只讀一次不算恢復、先讀 skill（2026-12-07，dev E2E 16:41–16:47）

證據：`vm-fa-demo2` 停止觸發告警。回合沒有呼叫 `read_skill`，直接用 `team-azmcp-compute_vm_get` 等工具查。啟動 VM 後讀一次 powerState 是 running，回覆就寫「VM 已成功從 stopped 啟動」，最後一行「處置結果：已執行」。約 1 分鐘後外部自動化把 VM deallocate [dev 實測]。

- **執行後單次讀值不是證據。** 合約改成：「處置結果：已執行」之後讀一次驗證目標，寫成「執行後單次讀值：…」（放在最後一行「處置結果」的前一行）。回覆不能說已解決、已恢復、已修復或已成功；「結論」在原因後面寫「已執行修復，尚未確認穩定」。恢復只由 FA 的檢查回合在觀察期內判定 [原始碼，`ALERT_REMEDIATION_CONTRACT`]。
- **API 檢查**（`FA_ALERT_RESULT_CHECK=1`）：回覆有「處置結果：已執行」卻沒有「尚未確認穩定」，Teams 結果的「格式檢查」那一行會列出缺少「尚未確認穩定」[原始碼，`alert_conclusion_gaps`]。只看 Teams 顯示的那段，長回覆被截掉的結尾不檢查。
  - （2026-12-09）這項 API 檢查已移除：它在猜模型回覆的文字。見[通用做法檢討](../sre-generic-review.md)。
- **告警綁定的批准對話是 capture 的上限（dev 2026-12-07 實測）。** 告警回合的 capability 和 skill 選用，都從綁定當初批准的那個對話（`conversation_id`）算，再套當下的授權；那個對話建立之後才換的 Team toolbox 版本（其中 playwright、team-azmcp 的 digest 會變，舊選用靜默掉出）不會進告警回合。這是刻意的擴權保護，不自動刷新；改選用後，要用新對話重新核准綁定（`POST /alerts/v1/agents/{agent_id}/bindings`，新 `conversation_id`）。Agent B 的綁定用了 12-03 的舊對話，告警回合因此也沒有 GitHub、ARM、Teams 工具；connector 從 2026-12-08 起改成每回合取 Team 當下啟用的（[ADR-0027](0027-connectors-per-turn.md)），這部分不再需要重新核准。
- **每則回覆都有「處置結果」之後，開觀察窗的情況變多（2026-12-07 起）。** 不論信心高低都要寫「修復提案」並以「處置結果」收尾；回覆寫「處置結果：不需修改」（原因是預期或外部）就和已執行一樣開觀察窗、之後的檢查回合照常計費，最後可能升級成 Teams 通知。「無」要寫成「未執行（需主人處理）」，不開觀察窗。API 和 Hosted 映像的合約文字要一起到：映像還沒換到新合約前，開了 `FA_ALERT_RESULT_CHECK` 的 dev 會把信心中／低的回覆標成缺「修復提案」「處置結果」，只是標示。
- **觀察不會因一次乾淨就結案。**（2026-12-08 起改了，見[補充：Resolved 後提早結案](#early-close)；本段是當時的規則。）`after_check` 只在最後一次檢查（排在觀察期結束那一刻）結束、每次都是「穩定」、Azure Monitor 也送了 Resolved 時才結案；任何一次「復發／未恢復」立刻升級，「無法確認」到期升級，同規則又 Fired 就重開 [原始碼]。單元測試鎖住「+10、+20 穩定，+30 復發」是升級不是結案。
- **「已讀 skill」行。** 告警回合的開頭區塊在已查四層後面多一行「已讀 skill：<skill 或 skill/子檔，逗號分隔｜無，<原因>>」，只在已批准的 skill 目錄有 skill 時要寫。怎麼檢查見 [ADR-0024「先讀 skill 的檢查」](0024-official-azure-skills.md#先讀-skill-的檢查)。

<a id="late-press"></a>
## 補充：逾時或結案後按建議卡（2026-12-08，dev t56）

（已由 [ADR-0028](0028-sre-as-application.md) 第 2 步刪除，以下為歷史。）

證據：12-08 07:02（台北時間）Neal 按了 r1b 的建議卡，那個提案 23:49 已逾時結案。Teams 顯示「✅ 已送出，助理的回覆會出現在這段聊天」與「助理正在處理這則訊息」。API log：23:02:33Z `NATIVE_RID_ABSENT`（按下的 RID 不存在），接著 `FA_TEAMS_RELAY_SUGGESTION pick=1 state=running` 多次，23:03:20Z `state=needs_approval`（追問回合叫出了批准卡）。aks-fa-demo2 仍是 Stopped，Activity Log 沒有寫入，沒有改動 [dev 實測，Neal 轉述]。原因：#1461 讓 `followup_started` 把 `expired` 改回 `proposed`，而且 relay 是送出追問回合之後才告訴 watch [原始碼]。

做法：

- **先問，再送。** `TeamsRelay.suggestion` 在卡片還沒有人占用（`SuggestionUse` 沒有列）時，先呼叫 `composition.alert_followup.suggestion_closed(告警 RID)`，在讀 Hosted、占用卡片、送回合之前。回非空字串就回 `RelayReply(state="failed", text=<那句話>)`，不帶 `card`；不讀 Hosted 回條、不寫 `SuggestionUse`、不送回合，所以不會喚醒 Agent，也不會有批准卡。log：`FA_TEAMS_RELAY_SUGGESTION_CLOSED`。
- **已送出的不受影響。** 卡片被某次按下占用之後（`holder` 是這次按下），之後的輪詢不再問，照常拿那個追問回合的回覆；別的按下照舊回「已經用過」。占用與送出之間若剛好結案（同一次輪詢內，毫秒級），那個回合仍會送出 [推論，窗口很小]。
- **`suggestion_closed` 怎麼判斷**（唯讀，不寫任何列）：觀察期關、告警意圖不存在或是檢查回合、綁定沒有 watch：回 ""（照舊送）。watch 的 `fix_rid` 不是這張卡的告警：這張卡的告警比 watch 的告警早（或同時）觸發（`AlertIntent.fired_at`），就回「這張建議卡的告警已經被較新的告警取代…」；比較晚，表示它沒有自己的 watch（回覆沒寫處置結果，或當時另一個修復在觀察），回 ""。只比 `fix_rid` 不夠：較新的告警沒建 watch 時，它的卡會被誤拒。`fix_rid` 是這張卡：`proposed` 且還沒到 `deadline`、或 `verifying`，回 ""；`proposed` 已過 `deadline`（時鐘還沒改成 `expired`）或 `expired`，回「這個建議已逾時（台北時間 MM-DD HH:MM 結案），沒有送出；要再修，需要新的告警或提案。」；其他結案狀態（`reported`、`rejected`、`resolved`、`escalated`、`reopened`）回「這個告警已經結案（…）：<結案狀態>。這個建議沒有送出；…」。
- **結案時間**：watch 沒有存結案時間，不另加欄位（`AlertWatch` 是 `extra=forbid`，新欄位會讓舊版 API 讀不了新列）。逾時用 `deadline`：時鐘改成 `expired` 時不再清掉它，所以它就是提案結案的時間（時鐘最多晚一分鐘才送通知）；只回報用 `started_at`（告警回合結束、同時結案）；其他狀態不寫時間。這次部署前就已經 `expired` 的列沒有 `deadline`，只寫「已結案」。
- **讀不到就先拒絕。** `suggestion_closed` 丟錯（Table 讀取失敗）時，relay 回「暫時讀不到這個告警的處理狀態，這個建議沒有送出；請稍後再按一次。」，卡片沒有被占用，主人可以再按。沒有 alert routes（`composition.alert_followup` 不存在）時照舊送出：那時沒有 watch，也沒有逾時。
- **Teams 上看到什麼**：`card` 沒值，relay 的 `Pick.done` 只對 `sent`、`used` 改卡片，所以不會出現「✅ 已送出，助理的回覆會出現在這段聊天」；卡片保留按鈕，拒絕的句子以一則訊息送出 [原始碼，`src/fa-teams-relay/main.py` `SUGGEST_DONE`、`on_message`、`follow_up`]。`Action.Execute` 按下時，relay 在問 API 之前就先回「助理正在處理這則訊息。」（`invoke_answer` 的 `WORKING`）；這是 relay 自己的暫時回覆，API 控制不了，這次也不改 relay。要讓卡片本身改成「已逾時」，relay 的 `SUGGEST_DONE` 要多一個狀態，屬於下一版 relay。
- **`followup_started`**：只延長 `proposed` 的期限並記 `followup_rid`，不再碰 `expired`。`followup_ended` 仍接受 `expired` 的「已執行」（上表「期限過了才按允許」）。結案通知的去重 key 拿掉 `followup_rid`：結案狀態不會再因晚按重來一次。

<a id="t56"></a>
## 補充：t56 的一致性與格式（2026-12-08）

證據（dev t56，Teams 畫面，Neal 轉述）：(1) 一則告警結果同時寫「結論：原因未確定」「根因：測試設定：aks-fa-demo2 被停止」「信心：高」。(2) r1b 的「根因：根因已確認，已查：AKS 叢集目前 powerState、Azure Activity Log」沒寫原因，結案通知照抄。(3) 回覆說查了 Activity Log，證據卻沒有呼叫者、操作、時間。(4) 結案通知變成一行：「告警「alert-t56-r1b-aks」（Sev3）結案：結案：逾時未處理（沒有改任何東西）根因：…」。

- **合約**（`ALERT_RCA_CONTRACT`，隨 Hosted 上線）：根因欄寫原因本身，讀了哪些放「已查」；根因不可只寫「根因已確認／根因未確認，已查：…」；查不出只寫「根因未確認」。結論、根因、信心一致：結論說原因未確定，根因就是根因未確認、信心不是高；根因未確認，結論就寫原因未確定。列了 Activity Log 為已查（根因、證據或已查），根因或證據就寫那筆的呼叫者、操作、時間（台北時間）；沒讀就不列。
- **格式檢查**（`FA_ALERT_RESULT_CHECK=1`，只加在 Teams 結果的開頭，不改回覆文字）：對完整回覆檢查（摘要切掉的細節不算缺），提示行依序是缺項、矛盾、佔位根因、Activity Log、已讀 skill、結尾邀約。
  - 矛盾（`conclusion_conflicts`）：「結論」有「原因未確定／不明／未確認／不確定／未知」「查不出」「無法確定原因」這類字樣，而根因寫了原因（或寫「根因已確認」），或信心是高；或根因是「根因未確認」（也含未確定、不明、無法確認、查不出），而結論沒有這類字樣。「尚未確認穩定」不算。
  - 佔位根因（`placeholder_cause`）：根因整行只是「根因已確認」後面接標點或「已查：…」，或「根因未確認」後面接「已查：…」。只寫「根因未確認」不提示。
  - Activity Log（`activity_log_gaps`）：「根因」「證據」「已查」或四層那幾行提到 Activity Log（或活動記錄／活動紀錄），而且那一行沒說沒讀到（沒查到、未查、沒讀、被拒、403、無法、失敗、AuthorizationFailed）時，整則回覆要看得到：呼叫者（「呼叫者」、caller、或 email／UPN）、操作（「操作」、operation、或 `Microsoft.*/…` 操作名）、時間（HH:MM，加上 台北／Taipei／UTC／GMT／+08:00，或 ISO 的 `…Z`）。缺哪個列哪個。細節在整則回覆裡找，寫在後面的證據段也算，所以寧可漏報也不誤報；提議「再查 Activity Log」的句子不是已查那幾行，不會觸發。
  - （2026-12-09）這些格式檢查已移除（`FA_ALERT_RESULT_CHECK` 與 dev 旗標一併拿掉）：它們在猜模型回覆的文字，規則隨個案越加越多。見[通用做法檢討](../sre-generic-review.md)。
- **結案通知**：根因只有在 `cause_kind` 是原因本身時才放；單獨的結案通知標題拿掉「結案：」。
- **換行**：API 經 relay 的 `invocations` 送 `{"kind": "result", "reference": {…}, "text": "告警「…」\n\n結案：…"}`（`RelayResult`，`NotifyRelayClient.send` 以 JSON 送出，`\n` 原樣保留）；relay 的 `Result.activity` 送 `Activity(type="message", text=self.text)`，沒有設 `text_format`。Teams 把沒設格式的 bot 訊息當 Markdown，單一換行只是軟換行，中文字之間就直接接在一起 [推論：與 t56 的畫面相符；Bot Framework 預設 `markdown`；relay 的批准通知另設 `text_format="plain"`]。所以換行是在 Teams 呈現時消失，不是在 API 或 relay。API 這邊改成：結案通知、告警事實訊息的每一行之間空一行（`native_alert_watch.LINES`），結案接在結果上方時前後也空一行。空行在 Markdown 一定分段，在純文字也只是多一個空行，所以不依賴 relay 怎麼設格式。告警結果本身（模型的回覆）當時照舊用單一換行；2026-12-08 起也分開：標題與內文之間空一行，內文經 `native_result_notice.teams_lines`，在結論、信心、根因、證據、已查、已讀 skill、修復提案、處置結果、驗證這些標籤行與「建議下一步」前補一個空行（前面已是空行就不補；開頭是清單符號的標籤行也算），``` 程式碼區塊照原樣。按建議卡後的追問回合結果原本走 relay，沒經過這一步；2026-12-08 起改由告警時鐘送，也經過這一步（見[補充：追問回合的結果由告警時鐘送](#followup-result)）。
- 沒有部署驗證；dev 要看：結案通知與事實訊息在 Teams 個人聊天與手機上逐行顯示、只出現一次「結案：」。

## 補充：檢查回合的格式（2026-12-07，dev E2E 17:34–18:07）

證據：兩次觀察都以「需要你處理：處置後觀察期內有檢查無法確認是否恢復」結束，但 VM 一直是 running，Azure Monitor 也送了 Resolved [dev 實測]。第二次的三個檢查回合裡，第 1 次回覆是一般告警回合的查因區塊（結論／信心／已查／已讀 skill／證據／修復提案：無／處置結果：不需修改），沒有「驗證：」那一行；第 2、3 次開頭是「驗證：穩定」。所以 `verdict` 把第 1 次算成「無法確認」，期滿升級 [原始碼，`after_check`]。第一次 dev 執行也是同樣的查因格式。

原因：檢查規則放在 `ALERT_REMEDIATION_CONTRACT` 的最後一段，前面是主人的告警綁定文字（「只有 stopped 才提案啟動」）和很長的查因、修復合約。gpt-5.4-mini 照主人的文字和前面的合約寫了查因報告，沒照最後一段 [推論]。

- **檢查回合用自己的短後綴。** `trigger_data` 有 `fa_verification` 時，`NativeRoutineTurnSource.suffix` 不放官方 skill、查因、修復三段合約，改放 `ALERT_CHECK_CONTRACT`：第一句說這是 FA 的排程檢查、不是新告警，這回合不照主人文字查因、提案或修復；接著要求回覆開頭就是「驗證：<穩定｜復發｜未恢復｜無法確認>」「證據：…」兩行，再列原本的檢查規則（只讀、不提案不寫入；從 fixed_at 起重查告警條件、資源狀態、相關錯誤；狀態被改回先讀 Activity Log，仍回「復發」並寫明原因；全部正常才「穩定」（2026-12-08 改成照約定的訊號判定，見[補充](#stable-criterion)；2026-12-09 錯誤訊號改成從約定成立後才算，見[補充](#recovered-at)）；讀取失敗或逾時先再試一次，仍失敗才在「證據」寫明哪項讀不到，見[檢查回合的讀取重試](#check-retry)；2026-12-09 起改成共用讀法，見[補充](#latest-check)）。官方 skill 可讀可不讀。告警回合的後綴不再帶檢查規則 [原始碼]。
- **沒有「驗證」行仍算「無法確認」，照設計升級。** 不從查因區塊猜結果：猜錯會把沒恢復的事件結案。單元測試用這次三個回覆重播：原格式得到（無法確認、穩定、穩定）並升級；第 1 次照格式則得到「穩定」，因 Azure Monitor 已 Resolved，第 1 次檢查就結案（2026-12-08 起，見[提早結案](#early-close)）[原始碼，`test_native_alert_watch.py`]。2026-12-09 起以最後一次檢查為準，原格式的重播在第 2 次「穩定」就結案（[補充](#latest-check)）。
- **「處置結果：已執行」只有一種讀法。** 觀察（`native_alert_watch._FIXED`）和 Teams 的「尚未確認穩定」檢查（`alert_conclusion_gaps`，2026-12-09 已移除）共用同一個 `處置結果：` 行首規則，`1. 處置結果：已執行`、`__處置結果：__已執行` 兩邊都算已執行 [原始碼]。
- 新後綴要等 Hosted 換上這版才生效；換版前的檢查回合照舊用長後綴。

<a id="t58"></a>
## 補充：停在批准卡的追問回合不擋告警（2026-12-08，T-58）

（已由 [ADR-0028](0028-sre-as-application.md) 第 2 步刪除，以下為歷史。）

證據（dev，台北時間，主人轉述的 log）：07:02 主人按了建議卡，追問回合（RID `0f17f6925c78…`）在 Hosted session `fa-native-013ddbce…` 開始（`native_start` 23:02:38Z），07:03 出批准卡（`needs_approval`）。這是 Teams 來的真人回合，卡片 `wait=interactive`，期限是互動卡預設 86400 秒，不是上表寫的 1800 秒。08:08 新告警 `d24fd4fe` 送進同一個 session（它自己的對話），一直停在 `accepted`（dispatch `already_queued`）。08:36 主人在 Teams 打「拒絕 724280」（`FA_TEAMS_RELAY_DECISION choice=deny`），追問回合結束，告警回合才開始，`native_queue_wait` 27.6 分鐘。

原因 [原始碼]：Hosted 一個 session 一把執行鎖（`native_turns.py` `execution_lock`，每個 Agent 一把），`native_responses.py` `_slot_events` 拿到鎖才開始回合。等批准的回合停在 `NativeHitlRuntime._allowed` 輪詢，一直拿著鎖。所以「新告警開新對話」解決不了，要讓那個回合放開鎖。這次的追問回合本身是 t56 的晚按（提案 23:49 已逾時），現在 `suggestion_closed` 會先擋掉 [原始碼]。不過期限內按下、卡片等超過 35 分鐘的追問回合一樣會擋住：提案 35 分鐘後就結案，卡片還能再等將近 24 小時 [推論]。

做法（只改 API，Hosted 映像不動）：

- **時鐘每分鐘先看一次**（`NativeAlertService._release_parked`，在 `tick` 逐綁定處理之前，觀察期開著才做）。它掃 `AlertIndex` 每個綁定的 head 和 watch，收集兩件事：每個 Agent 的 in-flight 告警 RID，以及每個帶 `followup_rid` 的 watch（不論狀態）。同一個 Agent 兩者都有時，才讀 Hosted。
- **三個條件都成立才取消**（`_release`）：
  - 那個 Agent 有一個 in-flight 告警的 receipt 是 `accepted`（還沒開始）。
  - 追問回合的 receipt 是 `started`。
  - HITL 的 pending 查詢顯示這個回合有待決定的卡（`attention` 非空，表示回合沒關、卡片 `pending`、沒到期、沒授權）。

  取消走 Responses 的取消（`behavior_native_responses_api.cancel`）。Hosted 先寫 `cancel_requested`，有 `response_id` 時再呼叫平台的 cancel。log：`FA_ALERT_FOLLOWUP_CANCELLED`。
- **卡片不能再被允許** [原始碼，沒有在 dev 跑過]：
  1. 控制觀察器讀到 `cancel_requested`，設定 `control.cancelled`。
  2. `NativeHitlRuntime._allowed` 每次輪詢先跑 `_active`，`context.current()` 變成 false，丟 `NATIVE_HITL_TURN_CLOSED`，工具不執行。
  3. 回合結束時 `NativeHitlRuntime.close` 因為 `control.cancelled` 會跑 `finish_turn`：寫 `/end`（`_end_changes` 把 turn index 設成 `closed`），再把還沒決定的卡記成 `interrupted`。Hosted 的 `notify_terminal` 也會帶重試再做一次。
  4. 之後主人按允許，`_refuse_undecidable` 回 `409 NATIVE_HITL_TURN_CLOSED`。

  API 不寫任何決定。API 也不能替回合寫 `/end`（只有該 Agent 能寫），所以沒有另外關卡片。
- **結案只發一次**：watch 還是 `proposed` 時，一個 CAS（request ID 是追問回合 RID）把它改成 `expired`。原因寫「後面有新告警在等，這張批准卡沒有被允許，已取消」，`deadline` 設成取消的時間（之後再按建議卡，看到的就是這個結案時間）。同一個 tick 的 `_watch_due` 送單獨的結案通知，記 `notified`。watch 已經結案（例如 35 分鐘到了，已 `expired` 並通知）就只取消、不改 watch、不再發。追問回合之後結束時，relay 或時鐘呼叫 `followup_ended`。被取消的回合沒有完成的回覆（`""`，算「沒完成」），而 `followup_ended` 只改 `proposed`，所以已結案的 watch 不會再改、也不會再發。
- **冪等**：已經 `cancel_requested` 的追問回合不再取消。watch 已不是 `proposed` 就不再改。所以重複的 tick、重啟或兩個副本，最多只取消一次、結案一次。讀不到 head、watch、Hosted receipt 或 HITL 時什麼都不做，記 `FA_ALERT_FOLLOWUP_RELEASE_SKIPPED binding=… code=…`，下一個 tick 再看。
- **只動建議卡的追問回合**：只看 watch 的 `followup_rid`。主人自己在聊天裡的回合（包括打字要求修復的回合）不會被取消。
- **沒有告警在等時照舊**：不讀 HITL、不取消。主人晚點允許仍然有效，追問回合寫「已執行」就照「期限過了才按允許」開始觀察。
- **接線**：HITL 服務在告警路由之後才裝（`behavior_server._install_team_routes`），所以 `install_alert_routes` 設 `service.hitl = lambda: getattr(app.state, "native_hitl", None)`，每次用時才讀。沒有 HITL 服務時就沒有卡片，什麼都不做。

限制：

- **只有 Responses 的追問回合。** 舊 Invocations 的回合 `cancel` 回 `NATIVE_STATE_SCOPE`，只記 log 不取消。dev 的告警對話是 Responses [原始碼，`_first_submission` 依 `turn_profile` 開平台對話]。
- **沒有寬限時間。** 告警排進來的下一個 tick（最多一分鐘）就取消。主人那時正要按允許也一樣，要再修就要等新的告警或提案。
- **競態沿用 Hosted 的取消語意。** 主人在取消之前那一刻剛好按了允許，工具可能已經跑完；那時回合寫「已執行」，`followup_ended` 照既有規則開始觀察（`expired` 也接受），再發一則結案通知。這是實際有改動時應有的結果。
- **結案通知的標題**是 `expired` 的「逾時未處理（沒有改任何東西）」，取消的原因寫在「原因：」那一行。沒有為取消另開狀態。
- **讀的量**：觀察期開著時，每分鐘每個綁定多讀兩列 Table（head、watch）。只有在某個綁定的 watch 有 `followup_rid`、而且同一個 Agent 有 in-flight 告警時才讀 Hosted。每個 in-flight RID 讀一次 receipt，追問回合讀一次，再加 HITL 的 Table 讀取。
- **驗證**：單元測試 `test_native_alert_parked_followup.py`。時鐘、watch CAS、結案通知、Responses 取消都是真的；Hosted 是離線替身，HITL 的 pending 用替身回答。另一個測試用真的 HITL 服務驗證回合 `/end` 之後卡片離開 `attention`、允許被拒。Hosted 收到取消後真的放開鎖、關掉卡片，只讀了原始碼，dev 還沒驗。dev 要看：追問回合停在批准卡時送一則告警，一分鐘內出現 `FA_ALERT_FOLLOWUP_CANCELLED`，告警回合開始（`native_queue_wait` 不到兩分鐘），Teams 收到一則結案通知，舊卡片按允許被拒。

<a id="early-close"></a>
## 補充：Resolved 後提早結案（2026-12-08，Neal）

- **決定。** Azure Monitor 已經送了 Resolved，而且到這次為止每次檢查都是「穩定」，這次檢查結束就結案「已解決」，不必等滿觀察期（Neal 2026-12-08）。
- **為什麼。** dev run18：告警 12:28 解除，12:30、12:40 兩次檢查都穩定，卻要等到 12:50 第 3 次檢查才在 12:51 結案。中間 20 多分鐘 Teams 沒有任何訊息。
- **沒變的。** 「復發／未恢復」仍立刻升級；同規則又 Fired 仍重開；Resolved 一直沒來，仍要等滿觀察期才升級；有「無法確認」的那次不算穩定，所以不會提早結案（2026-12-09 起只看那一次，前面的「無法確認」不再擋，見[補充](#latest-check)）。取捨是結案後就不再檢查：若之後又壞掉（例如 12-07 那種外部自動化又把 VM 關掉），只會靠同規則再 Fired 開新的告警回合發現，不會在原觀察期內被檢查抓到。
- **只在檢查結束時判斷。** Resolved 先到、檢查後到（run18 就是這樣），就在下一次穩定的檢查結束時結案。檢查先穩定、Resolved 後到，就在下一次檢查結束時結案，最多晚一個檢查間隔（`FA_ALERT_VERIFY_EVERY_MINUTES`，dev 是 10 分鐘）。Resolved 事件本身不結案，因為那時可能有一個檢查回合正在跑，在這裡結案會讓那個回合的結果失去對應的觀察。
- **成本。** 提早結案後不再開剩下的檢查回合，每筆少跑最多兩個檢查回合。
- **驗證。** 單元測試 `tests/shared_context/test_native_alert_watch.py`。

<a id="followup-result"></a>
## 補充：追問回合的結果由告警時鐘送（2026-12-08）

（已由 [ADR-0028](0028-sre-as-application.md) 第 2 步刪除，以下為歷史。）

證據（dev，2026-12-08，Teams 畫面）：(1) run18 主人按允許後，追問回合的結果是 relay 的允許回覆帶出來的：沒有告警標題，各行黏在一起（沒經過 `teams_lines`）。(2) T-58 那次追問回合（「我選擇建議：【需主人批准】啟動 aks-fa-demo2」…「處置結果：未執行（拒絕）」）被拒絕後約 2 小時才結束，它的回覆被附在另一個告警（vm-fa-demo2）的批准訊息前面，標成「先前的回覆（剛完成）：」。

原因 [原始碼]：追問回合是主人在 Teams 按卡開的回合，走一般訊息的路。relay 等不到結束時（要批准、拒絕後還在跑、或太慢），`_settle` 把 RID 記在 `TeamsPending`。那一列以主人＋Agent 為範圍，不分對話，所以結果附到主人下一則任何 relay 訊息上。結束在等待內時，結果是按卡或允許的回覆本身，也不經過告警結果的格式。

做法（Neal 同意改在根本）：

- **由告警這一側送，一個回合一列。** `ResultEvents.followup_result` 照告警結果的方式送：`ResultNotice` 的 key 是追問回合的根 RID，走 `_send`。`report()` 和 `_inline` 也用同一列，所以不論哪一側先送，一個回合最多送成功一則。文字是 `alert_text`，標題「告警「<規則>」（<等級>，觸發）追問結果：」（`FOLLOWUP_HEADING`），內文經 `teams_lines`，不做格式檢查，也不送建議卡（按下去的 RID 不是告警結果）。不設 `follow`：晚到的結果不把聊天拉回舊告警。
- **時鐘送，不在 relay 的請求裡送。** `_watch_due` 每分鐘看 watch：`owns_result` 為真、`followup_rid` 的回合已結束，就送它的結果，不論 watch 已是 `verifying`、`rejected`、`expired` 或其他狀態。結果送在單獨的結案通知之前：結果已結束但還沒送成（`sending`、`inline`）時，這個 tick 不送結案通知，下一個 tick 再試，所以 Teams 先看到結果、再看到「狀態：」。回合還沒結束、RID 不見了或讀不到時，不擋結案通知。先讀 `ResultNotice`，已 `sent` 或 `gave_up` 就不再讀 Hosted。
- **watch 多一個欄位 `owns_result`**（預設 false）。`followup_started` 寫 `followup_rid` 時一起設成 true。部署前存的 watch 沒有它，所以部署後不會把早已結束的追問回合補送一輪；只有回合結束時才由 `followup_ended` 寫進的 `followup_rid` 也不算。
- **relay 不再帶、也不再記。** 新增唯讀的 `NativeAlertService.is_followup(agent_id, request_id)`：觀察期開、告警結果通知開、這個 Agent 有通知 relay，而且某個綁定的 watch `owns_result` 為真、`followup_rid` 等於這個 RID、綁定屬於這個 Agent，才是 true。主人在告警對話打字的回合不是。是的時候：
  - 按建議卡：還在跑回「收到，助理正在處理；結果會另外傳給你。」，結束後回「處理完了，結果另外傳給你。」。
  - 允許：還在跑回「已允許，這一輪還在跑；完成後結果會送到這段聊天，也可以先到工作台看。」，結束後回「已允許。結果另外送到這段聊天。」。拒絕照舊回「已拒絕，這一步沒有執行。」。
  - 回合又要批准時，批准文字、代碼和按鈕照舊。
  - 都不帶結果、不帶圖片，也不寫 `TeamsPending`。最終回覆仍照舊附上其他回合的先前回覆。
  - 因為不記 `TeamsPending`，一對一聊天打的代碼改由 `is_followup` 對到卡片；聊天的 follow 指到別的告警或過了 30 分鐘也能用。
  - `is_followup` 讀不到時，那則訊息照舊走 relay（記 `FA_ALERT_FOLLOWUP_UNREAD code=…`）：寧可重複，不要遺失。告警結果通知關、沒有通知 relay、或 `busy_refused` 的按卡，行為完全照舊。
- 回覆文字不進 log 也不進列，照舊。

限制：

- 只有 `followup_started` 存到的追問回合由時鐘送。watch 不是 `proposed`（例如被較新的告警取代）時按卡，照舊走 relay 與 `TeamsPending`。
- 等批准的卡原本會在之後的訊息以「先前的訊息還在等你處理：」再出現；追問回合不記 `TeamsPending` 後就不會。代碼照樣能用，按鈕在按卡的那則回覆上。
- 時鐘送的結果只有文字；追問回合的截圖只在工作台。
- **讀的量**：`owns_result` 的 watch，在 `ResultNotice` 還沒 `sent`／`gave_up` 前讀追問回合的 Hosted receipt。watch 還是 `proposed` 時每個 tick 讀（它自己的追問輪詢本來就每分鐘讀）；離開 `proposed` 後回合還沒結束、RID 不見或讀不到，就照 #1399 的退避越讀越少：1、2、4、8 分鐘，上限 `FA_ALERT_RETRY_BACKOFF_MAX_SECONDS`（dev 900 秒，與閒置時限相同），讓 session 有機會閒置。退避只在記憶體，重啟從頭算。RID 不見的情況會以上限間隔一直讀到 watch 被新告警取代。
- **「結果先、狀態後」只在 35 分鐘內成立**（`FOLLOWUP_WAIT`）。追問回合在期限後才結束（例如拒絕後很晚才結束），watch 先因期限變成 `expired`，主人先收到「逾時未處理」的結案通知，原因寫「按了建議，但批准卡在時限內沒有允許」，結果之後才到。期限後才按允許的，也不會開始觀察期：`followup_ended` 只由按卡的回覆（relay 等待的那幾分鐘內）和追問輪詢呼叫，而追問輪詢只在 `proposed` 時跑。這兩點在這次修改前就是如此（那時結果附在下一則訊息上），這次沒改。
- 被時鐘取消（T-58）的追問回合，結束後會在結案通知之後再送一則「這次處理沒有完成，請到工作台查看。」。
- 結果還沒送成時 watch 被新告警取代，就沒有東西再指到那個 RID，結果只在工作台。提案還在等時（`proposed`）每個 tick 都讀，回合一結束下一個 tick 就送；提案結束後讀取有退避，回合結束到下一次讀取之間最多隔一個上限間隔（dev 15 分鐘），這段時間內 watch 被新告警取代，結果就只在工作台。這是換取 session 能閒置的代價。
- 卡片在續跑（continuation）回合上時，打字的代碼不經 `is_followup` 對到（它比的是根 RID）；在聊天的對話或 follow 裡仍對得到。
- 驗證：單元測試 `test_native_alert_followup_result.py`。relay 那半用真的 relay 路由與 Responses 替身，`is_followup` 由替身回答；告警那半用真的時鐘、`NativeAlertService`、watch CAS 與 `ResultNotice`，Hosted 是離線替身。兩半只靠 `is_followup` 這個方法接起來，沒有一個測試同時跑真的 relay 與真的告警服務。dev 還沒驗；dev 要看：按卡後拒絕、回合晚結束，下一則別的訊息不再附「先前的回覆（剛完成）」，Teams 另外收到一則「…追問結果：」，然後才是結案通知。

<a id="check-retry"></a>
## 補充：檢查回合讀取失敗先再試一次（2026-12-08，Neal）

- **事件。** dev run19 第 1 次檢查（14:49）同時呼叫 Resource Health 與 Activity Log，兩個一起在約 2 分鐘後失敗，模型沒有重試，回覆寫「Activity Log 讀取失敗，無法確認是否有人改狀態」。之後的呼叫都在幾秒內成功。
- **原因** [ACA 系統紀錄與 azmcp 主控台紀錄]。Team 的 Azure MCP（`ca-fa-azmcp-dev`，`minReplicas 0`、`cooldownPeriod 300`）在 14:44:20 縮成 0；檢查的呼叫在 14:49:17 把它叫醒，第一次拉映像被中斷（`StartupInterruption`），容器 14:50:05 才就緒；請求 14:51:15 才到 azmcp，隨即被呼叫端關掉（`499`）。過去 3 天 37 次冷啟動，其他 36 次 9～20 秒就緒、工具照常成功。請求為什麼晚到、2 分鐘的時限在哪一層，沒有呼叫端（Foundry toolbox）的紀錄可查 [推論]。
- **決定。** 只改檢查回合的指示（`ALERT_CHECK_CONTRACT`）：讀取失敗或逾時先再試一次，仍失敗才在「證據」寫明哪項讀不到。（2026-12-09 起改成告警與檢查回合共用的讀取原則，見[補充](#latest-check)。）不改 `minReplicas`（ADR-0017 為了成本選 0，Neal 2026-12-08 維持）。
- **代價。** 冷啟動時，每項讀取最多多等一次工具時限（約 2 分鐘）；兩次都逾時的話，整個檢查回合可能多花 4 分鐘以上 [推論]，仍短於 dev 10 分鐘的檢查間隔。
- **驗證。** 單元測試確認檢查回合的後綴帶這條規則；模型會不會照做，要在 dev 的檢查回合看。（2026-12-09 這條規則與它的測試已由共用讀法取代，見[補充](#latest-check)。）


<a id="dev-run20-21"></a>
## 補充：dev run20、run21 與 r5122（2026-12-08）

- **run20（r5121）。** 主人按允許（先以 HITL API 核對是 start vm-fa-demo2）後，16:31 開機成功，watch 進 `verifying`。16:44 第 1 次檢查一次讀到、判「無法確認」，所以這次沒驗到「讀取失敗先再試一次」。16:46 一個不在本 tenant 的身分（`00000000…`）deallocate 了 VM，16:49 告警再觸發，舊事件以「告警又觸發（重開）」結案。結案的處置行沒有 ARM ID（縮寫沒用到），但結尾留了「精確參數如下」卻沒有參數；根因把 UTC 時間標成台北時間（模型錯）。
- **run21（r5121）。** 上面那次 deallocate 開的新事件，按建議 1 後批准卡在 16:59 送到 Teams。約 1 分鐘後 Hosted 讀 pending 遇到 `ConnectTimeout`（App Insights `NATIVE_HITL_AUTHORITY_FAILURE … "operation": "pending_read"`），回合以 `NATIVE_HITL_AUTHORITY_UNAVAILABLE` 結束，VM 沒被動到。結案原因寫成「批准卡在時限內沒有允許」，不準確。修正是 #1480：等批准時讀取沒拿到回應就繼續等到期限。
- **r5122（#1479＋#1480）。** 17:28 起部署完成。Teams 1:1 原對話（沒重設）拿到 `connector-arm_read`／`connector-arm_write` 工具，唯讀查到 VM 是 deallocated（[ADR-0027](0027-connectors-per-turn.md)）。#1480 的讀取逾時沒在 dev 重現，只有單元測試。

<a id="stable-criterion"></a>
## 補充：「穩定」照修復提案約定的訊號判定（2026-12-08，Neal）

- **問題（dev run22，gpt-6.1-sol）。** 開機後 VM 一直 running，可用度指標也回到 1，但三次檢查都回「無法確認」，最後升級。模型的理由有兩個：第一，查不到應用程式的 5xx 和例外紀錄，可是這台 VM 根本沒有應用程式；第二，第一個指標時間區間跨過修好的那一刻，裡面還有停機的值。舊的檢查規則把「5xx、重啟、例外」列成所有資源都要看，又要求「每個訊號都恢復正常」才算穩定。換成 mini 模型（run19）時同樣的規則判了穩定，換成強模型就判不下來。
- **決定。** 不替每種資源類型各定一套規則（Neal：這是常識，要一個通用方案）。提案本來就有一行「驗證：要讀什麼、哪個值算恢復」，run22 也確實寫了「觀察窗內 VmAvailabilityMetric 持續為 1」。現在把這行當作這個對象的「穩定」定義：
  - 修復合約要求這行只寫這個資源自己會產生的訊號，並說明 FA 之後的檢查照這行判定。
  - watch 只從告警回合的提案存這行（`criterion`，完整資源 ID 縮成名稱，最多 300 字），每次檢查放在 `fa_verification.criterion`。不從按建議後的回合補：那段回覆的單次讀值或「驗證：穩定」不能變成約定。
  - 提案沒寫這行（例如「不需修改」）時，用告警規則自己的條件判定。
- **檢查規則（`ALERT_CHECK_CONTRACT`）改成一條通用原則：**
  - 只看起點在 fixed_at 之後的資料點；約定的訊號（沒有約定時是告警自己的條件）在 fixed_at 之後還沒有任何資料點，判「無法確認」並在「證據」寫明，不會沒有證據就判穩定；告警規則的時間窗比檢查間隔粗時，只要約定的訊號有資料，不因告警指標還沒新資料點而判「無法確認」。
  - 重查約定的訊號、告警自己的條件和資源狀態，並把這類資源自己會產生的錯誤訊號（失敗的請求、錯誤、重啟）拿來和告警觸發前比較（2026-12-09 改成從約定成立後算、和資源正常執行的時段比，見[補充](#recovered-at)）；重開後負載、CPU 或流量改變不算錯誤。
  - 資源不會產生、或沒有人收集的訊號（沒有應用程式、沒接 Application Insights 或診斷記錄），寫在「證據」裡，但不擋「穩定」。
  - 約定的訊號成立、告警門檻在約定成立（`recovered_at`）之後每個資料點都沒有再被超過，而且沒有錯誤訊號比事件前正常執行的時段高，就判「穩定」（2026-12-09 改，見[補充](#recovered-at)）。
  - 約定的訊號讀不到、或修復後還沒有資料點，判「無法確認」；2026-12-09 起，資源仍在變更中時約定還沒成立、又不成立或門檻被超過，或約定成立但錯誤訊號比基準高，也判「無法確認」（見[補充](#recovered-at)）。
- **沒變的。** 狀態被改回仍判「復發」；Azure Monitor 解除告警不等於穩定；結案規則（`after_check`）和提早結案都照舊。
- **取捨。** 門檻從「所有訊號」變成「約定的訊號，加上沒有變差」，比以前寬，但每次都有明確依據，主人看提案時就看得到這行。這行由模型寫，寫得太鬆時，主人在按允許之前看得到，告警指示裡也可以直接寫好這類資源的穩定定義。
- 檢查合約隨 Hosted 映像上線，watch 存 `criterion` 隨 API 上線。換版前存的 watch 沒有這一欄，它的檢查改用告警自己的條件判定。倒回舊版 API 時，舊版讀不了帶 `criterion` 的 watch（`extra="forbid"`），那個綁定到 watch 結束前會回 409；ADR-0008 不做退版，所以只記在這裡。

## 補充：結案通知的處置行、時區與檢查回覆長度（2026-12-08，dev run23）

證據（run23 的 Teams 結案通知）：(1)「處置」那行是「…執行 start；確切參數如下。」，後面沒有參數，run20 也一樣；(2) 證據寫 14:16–14:25 UTC，同一則通知的解除時間卻是台北時間；(3) 檢查回覆在「驗證」「證據」兩行之後還有一段免責說明，原樣出現在結案通知裡。

- **處置行。** 修復合約要求「動作」一句寫完，精確參數放在清單之後，這行不寫「如下」。`action_of` 也把結尾指向下文的子句（「；確切參數如下。」「精確參數如下：」）去掉。
- **檢查回覆。** `ALERT_CHECK_CONTRACT` 要求證據的時間用台北時間，而且回覆只有「驗證」「證據」兩行，後面不寫範圍說明、免責或沒讀到什麼的摘要。
- 合約文字隨 Hosted 上線，`action_of` 隨 API 上線。

<a id="recovered-at"></a>
## 補充：錯誤訊號從約定的訊號成立後才算（2026-12-09，dev aks03）

- **問題。** AKS 叢集 08:44 被停掉，09:35 執行 start（fixed_at），ARM 還在 Starting。09:40 起每分鐘都有 Ready 節點，約定的訊號全部成立。第 1 次檢查卻回「復發」並升級，因為 KubeEvents 在修復後有 28 筆警告，而「告警觸發前」那段時間是 0 筆。這些警告（排程失敗、網路未就緒、CoreDNS 連不上）都發生在 09:36:46–09:38:36 節點開機期間，之後沒有再出現。拿來比的那段時間叢集正停著，當然是 0 筆。另外，舊規則沒有寫「約定成立、但錯誤比較多」該回哪個詞，模型就挑了「復發」。
- **決定。** 仍是一條通用規則，不寫 AKS 或任何資源類型：
  - `recovered_at` 是 fixed_at 之後約定的訊號第一次成立的資料點，要寫在「證據」裡；在這之前算修復還在生效。
  - 錯誤訊號只算 `recovered_at` 之後的。只在這之前出現、之後沒有再出現的，不算。
  - 比較基準是事件之前、資源正常執行的同長時段；資源停機、刪除或還在啟動的時段不能當基準，最多往前找 7 天。找不到這樣的時段時，只有在最新資料點仍持續出現的錯誤訊號才算比較高，已經停止的不算。
  - 「穩定」：`recovered_at` 之後約定一直成立、告警門檻沒有被超過，錯誤訊號沒有比基準高。
  - 「復發」：fixed_at 之後任何時候資源狀態被改回（優先於「未恢復」）；或 `recovered_at` 之後、資源已不在變更中（啟動、更新、擴縮）時，約定不再成立或門檻又被超過。
  - 「未恢復」：fixed_at 之後約定有資料點但沒有一個成立，而且資源已經不在變更中。沒有資料點不算「未恢復」。
  - 「無法確認」：讀不到、還沒有資料點、資源仍在變更中時約定還沒成立、又不成立或門檻被超過，或約定成立但錯誤訊號比基準高。這個詞不會立刻升級，後面的檢查繼續記錄；但觀察期內只要有一次「無法確認」，結束時就升級（`after_check`）。所以「約定成立但錯誤較多」會在觀察期結束時升級，不是第一次檢查就升級。（2026-12-09 起只看最後一次，見[補充](#latest-check)。）
- **沒變的。** 結案規則（`after_check`）照舊：觀察期內有任何一次「無法確認」，即使後面都是「穩定」，最後仍會升級（2026-12-09 起改了，見[補充](#latest-check)）。
- 合約文字隨 Hosted 映像上線。
- **dev 驗證（r5125，aks04）。** 第 1 次檢查回「驗證：穩定」，證據寫出 recovered_at 10:35:09，開機時的舊警告依 LastSeen 排除；第 2 次也是「穩定」，告警 10:50 解除後結案「已解決」（[紀錄](../progress.md#alert-e2e-1209)）。

<a id="latest-check"></a>
## 補充：以最後一次檢查為準，告警與檢查回合用同一套讀法（2026-12-09，Neal）

問題（dev ca03，Container App）：告警回合查到 heartbeat 記錄，靠的是告警指示裡一句「Container Apps 的表以 managed environment 為 `_ResourceId`」。檢查回合的指示沒有這句，三次檢查都用 app 自己的資源 ID 查記錄，都回 400／SEM0100（找不到日誌表），判「無法確認」；同時 Replicas 每分鐘都是 1、RestartCount 0 [dev 實測]。依當時的 `after_check`，任何一次「無法確認」到期就升級，所以就算後面的檢查讀到了也會升級。

Neal 12-09：「我不希望有太多規則定義，而是要使用通用的方式」。審視見 [SRE 設計審視](../sre-generic-review.md)。

- **以最後一次檢查為準。** 每次檢查都重讀修好之後到現在的全部資料，最後一次涵蓋前面看過的。Azure Monitor 已送 Resolved、而且這一次檢查「穩定」就結案「已解決」；觀察期最後一次不是「穩定」或告警還沒解除就升級，原因寫「最後一次檢查無法確認是否恢復」或「觀察期結束時 Azure Monitor 告警還沒解除」。「復發／未恢復」照舊立刻升級，同規則又 Fired 照舊重開 [原始碼，`after_check`]。取代[提早結案](#early-close)「到這次為止每次都穩定」的條件。
- **前提要留。** 檢查回合的指示必須一直要求「只看 fixed_at 之後的資料、從 recovered_at 起每一點都成立」，否則最後一次不能代表前面。
- **同一套讀法。** 刪掉告警指示裡 Container Apps 記錄表、Application Insights 角色、Resource Health 不支援 Container Apps 的說明，也刪掉檢查回合「讀取失敗先再試一次」。兩種回合改用同一句 `ALERT_READ_ROUTES`：只讀被告警的資源；讀取失敗、逾時、被拒或找不到表時，先換主人允許的其他唯讀途徑（別的工具、資源的指標、記錄送去的 Log Analytics workspace），再寫明讀不到什麼、為什麼；查到 0 筆不算證據，要同一個查詢在資源確定在跑的時段（例如事件前）查得到這個資源的資料，才算讀到。檢查回合把讀不到的寫在「證據」[原始碼，`native_routine_wire.py`]。
- **還要 dev 驗證。** 沒有資源專屬的提示後，模型找不找得到 Container App 的記錄，要在 dev 重跑 Container App、AKS、VM 確認。找不到時，下一步是讓檢查回合拿到告警回合查到的東西（例如接在告警的對話），不是把資源提示加回來。

<a id="resolved-only"></a>
## 補充：只看 Azure Monitor 是否解除，拿掉檢查回合（2026-12-09，Neal）

狀態：Neal 2026-12-09 核准，實作中。取代 [early-close](#early-close)、[check-retry](#check-retry)、[stable-criterion](#stable-criterion)、[recovered-at](#recovered-at)、[latest-check](#latest-check) 裡關於檢查回合的部分。

### 問題

修好之後要不要結案，現在交給三次檢查回合判斷「穩定／復發／未恢復／無法確認」。為了讓檢查判得對，兩天內在檢查合約上加了一連串規則：資料點要從 fixed_at 之後算、錯誤訊號從 recovered_at 之後算、讀不到先再試一次、以最後一次為準……。但每次 dev 升級，事後都證明是檢查判錯，Azure Monitor 自己都在觀察期內解除了：

| dev 回合 | 處置（台北） | Azure Monitor 解除（台北） | 處置後幾分鐘解除 | 檢查判定 | 實際結案 |
|---|---|---|---|---|---|
| run22 VM | 18:47 | 18:56 | 9 | 無法確認 ×3 | 升級（誤判） |
| aks03 AKS | 09:35 | 09:54 | 19 | 復發（開機時的暫時警告） | 升級（誤判） |
| ca03 Container App | 11:57 | 12:14 | 17 | 無法確認 ×3（查記錄 400） | 升級（誤判） |
| run23 VM | 22:15 | 22:24 | 9 | 穩定 | 已解決 22:28 |
| run24 VM | 22:38 | 22:47 | 9 | 穩定 | 已解決 22:51 |
| aks04 AKS | 10:30 | 10:50 | 20 | 穩定、穩定 | 已解決 10:53 |
| ca05 Container App | 14:23 | 14:39 | 16 | 第 1 次無法確認（記錄還不滿 10 分鐘）、第 2 次無法確認（同一個查詢這次回 SEM0100）、第 3 次穩定 | 已解決 14:56 |

解除時間取自 Azure Monitor 告警紀錄（`Microsoft.AlertsManagement/alerts` 的 `monitorConditionResolvedDateTime`）；處置時間取自 `FA_ALERT_WATCH_FOLLOWUP` 與 dev 進度紀錄。

檢查判對的那幾次，結案時間仍比解除晚 3～17 分鐘（ca05 要等到第 3 次檢查才穩定）。檢查回合沒有提供 Azure Monitor 以外的資訊，卻多了誤判，每次還要花約 23 萬 input tokens（ca05 第 1 次檢查 227,830）。

### 依據：Azure Monitor 的「已解除」就是持續恢復

官方文件（[Alerts overview：Stateful alerts](https://learn.microsoft.com/azure/azure-monitor/alerts/alerts-overview)）：有狀態告警要條件持續不成立才解除。

- 指標告警：連續三次評估都不成立。
- 日誌告警：評估頻率 1 分鐘的，要 10 分鐘不成立；5～15 分鐘的，要三個週期；15 分鐘～11 小時的，要兩個週期。
- 活動記錄告警一律是無狀態的，不會解除。

告警條件是主人自己寫的規則，所以「Azure Monitor 已解除」就是「主人定義的健康，持續了一段時間」。這正是檢查合約那些規則想做到的事，而且由 Azure 用同一套規則替所有資源類型判斷，不用 FA 為每種資源寫讀法。

### 新的規則（只有三條）

webhook 只記下時間：Resolved 記 `resolved_at`，同一條規則的新 Fired 記 `refired_at`（這兩件事現在就有記，`_watch_seen`）。結案全部由時鐘的 `_watch_due` 用一個依序判斷決定：

1. **又觸發 → 重開。** 有 `refired_at` 就結案「告警又觸發（重開）」。這條排第一：綁定忙碌時新的 Fired 只記時間、沒開回合，先看解除會把它誤判成已解決。綁定不忙時，新告警照常走自己的回合。
2. **已解除 → 已解決。** 有 `resolved_at` 就結案「已解決」，通知寫 Azure Monitor 解除的時間。`resolved_at` 是 FA 收到 webhook 的時間，不是 Azure 的解除時間；它不晚於處置時間（`<=`）時，通知改寫「告警在處置前已解除」。
3. **過了期限 → 需要你處理。** 期限是處置開始時間加上觀察期（`started_at + FA_ALERT_VERIFY_WINDOW_MINUTES`，存在現有的 `deadline` 欄位）。原因寫「處置後 N 分鐘內 Azure Monitor 沒有回報告警解除；有些告警不會自動解除，例如活動記錄告警，或關掉自動解除的規則」。不為無狀態告警另寫分支：它們一定走到這一條，原因已經說明。

結案通知由時鐘送出（結案的那一輪就送，失敗就下一輪重送），跟現在 `closed_by` 是 None 的情況一樣（訊息 ID 依觀察與狀態固定，重送不會重複）。

### 為什麼還要一個期限

只為了一種情況：處置沒有效。有狀態告警在條件還成立時不會再送任何通知（官方文件：「will not fire again or trigger any more actions until the conditions are resolved」），所以修壞了，Azure Monitor 就一直沉默，既不會送 Resolved，也不會再送 Fired。沒有計時，主人永遠不會知道處置沒用。Resolved 的 webhook 沒送到，也是同樣的沉默；活動記錄告警只觸發一次、不會解除，同樣靠期限。關掉自動解除的指標規則則不同：條件還成立時每次評估都再觸發（見[驗證結果](#resolved-only-results) dl1）。

所以期限就是「沉默多久要告訴主人」，不是判斷有沒有恢復。沿用現在的 `FA_ALERT_VERIFY_WINDOW_MINUTES`，不另訂新的預設值；dev 是 30，實測都在處置後 9～20 分鐘內解除。評估週期較長的規則，條件恢復後要比較久才會解除，可能先升級；這種情況主人可以調高這個值。

### 拿掉的東西

- **檢查回合**：時鐘開檢查（`_open_check`）、`check_trigger_data`、`check_alert_id`、`is_check`、`after_check`、`verdict` 與四種判定、`OPEN_CHECK_TEXT`、非「穩定」檢查送的 Teams 訊息、`FA_ALERT_VERIFY_EVERY_MINUTES`（`deploy/dev/dev.json`）。
- **檢查合約**：`ALERT_CHECK_CONTRACT` 和 `fa_verification` 換後綴的分支。
- **「驗證」行與執行後單次讀值**：`ALERT_REMEDIATION_CONTRACT` 不再要求修復提案寫「驗證」行，處置回合也不再「讀一次驗證目標、寫執行後單次讀值」；`native_result_notice` 跟著拿掉 `執行後單次讀值` 的解析。合約裡「只有 FA 的檢查回合判定恢復」改成「FA 等 Azure Monitor 解除才結案」；處置回合仍不得宣稱已恢復，結論照舊以「已執行修復，尚未確認穩定」結尾。
- **觀察的欄位**：`verdicts`、`next_check`、`every_seconds`、`checks`、`criterion`，以及結案通知的「檢查：」那一行。`AlertWatch` 是 `extra="forbid"`，讀不進的資料在 `_read` 會變成 409，連 webhook 都會失敗；所以讀舊資料（含已結案的）時只丟掉這五個明列的退役欄位，其他不認得的欄位照樣拒絕。不搬資料。
- **文件與工具**：`src/fa-shared-context-poc/README.md` 的「修復與持續驗證」段、內部的 alert-watch 收尾腳本（不公開）、ADR-0023 開頭的狀態圖與設定表；`test_native_alert_watch.py`、`test_native_alert_two_step.py` 裡的檢查案例改寫成新規則。
- **留下的**：告警回合的查因與 `ALERT_READ_ROUTES`、修復提案與主人批准、執行結果通知、結案通知。

主人在 Teams 看到的變化：處置後不再有檢查訊息，只會收到一則結案通知（已解決／重開／需要你處理）。

### 換版時正在觀察的事件

dev 開了觀察期（`deploy/dev/dev.json`），stage 第 73 版起也開（`deploy/stage/stage.json` 的 `FA_ALERT_VERIFY_WINDOW_MINUTES`）。已結案的舊觀察靠上面「丟掉退役欄位」讀得進來；還在 `verifying` 的舊觀察沒有 `deadline`，`closing` 改用它原本的觀察期結束時間（`started_at`＋間隔×次數）當期限，部署當下剛好在觀察的事件也不會永遠開著。換版是單向的：新版寫的觀察沒有那兩個欄位，舊版讀不進來。

### 風險

- **規則本身量不到的問題，FA 不會發現。** 例如心跳告警不會發現應用回錯誤。這是主人的規則範圍，跟現在一樣；檢查回合原本試著多看應用層，結果造成誤判。
- **Resolved 的 webhook 沒送到。** 會走到期限，升級給主人，方向是安全的。

### 驗證（核准、實作後）

- 單元測試：Resolved 結案、處置前已解除、重開、期限升級、帶退役欄位的舊觀察讀得進來、帶其他未知欄位的照樣被拒。
- dev 重跑 VM、AKS、Container App 各一次：結案時間要等於 Azure Monitor 解除時間（誤差一次時鐘週期內），而且觀察期內沒有檢查回合。
- 再用一條無狀態或關掉自動解除的規則跑一次，確認期限到時升級、原因寫得清楚。（已做：期限由活動記錄告警 al1 驗證，見下。）

<a id="resolved-only-results"></a>
### 驗證結果（2026-12-09～10，dev r5127，gpt-6.1-sol）

| 平台 | 處置後進入觀察 | Azure Monitor 解除 | FA 結案 | 檢查回合 |
|---|---|---|---|---|
| VM（ro2） | 12-09 17:44 | 17:53:43 | 17:54:04 已解決（晚 21 秒） | 0 |
| AKS（ro4） | 12-10 08:17 | 08:39:08 | 08:40:04 已解決（晚 56 秒） | 0 |
| Container App（ro5） | 12-10 09:10 | 09:31:30 | 09:32:04 已解決（晚 34 秒） | 0 |

三次都在同一次時鐘週期內結案，觀察期間沒有檢查回合。對照改版前的 ca05（12-09）：Azure Monitor 14:39 解除，FA 要等第 3 次檢查，14:56 才結案。

- **又觸發 → 重開（dl1）。** 關掉自動解除的指標規則：09:49 按允許開機，09:52 VM 還在開機，規則又觸發，FA 結案「告警又觸發（重開）」（通知 09:53），並為新告警開新事件，結案「已回報」。修復其實有效，只是主人多收一則；要避免就用會自動解除的規則。
- **過了期限 → 需要你處理（al1）。** 活動記錄告警（VM `powerOff` 成功時觸發，不會解除）。自己的事件處置後，dl1 那次 09:43 的關機事件晚到、10:01 又觸發，前一則事件結案「重開」；這則晚到事件的回合判「不需修改」（VM 已在執行），10:03 進入觀察，沒有解除，10:34:03 到期限結案「需要你處理」，通知 10:34:07 送出，原因是 `native_alert_watch.py` 的 `SILENT`。活動記錄告警的規則建立後，也可能收到建立前的事件。
- **人沒按卡（ro3）。** 12-09 晚上螢幕鎖住，建議卡沒人按，提案逾時，結案通知照常送出，沒有動到任何東西。
- **Activity Log 延遲（ro1）。** 告警回合當下 Activity Log 還沒有停機紀錄，看不出是誰停的，沒有提案，結案「已回報」；重跑（ro2）就正常。這是查因的時間問題，不是 resolved-only 的問題。

收尾時讀回 rg-fa-demo-dev 的指標、記錄與活動記錄告警規則，啟用中的都是 0 條（測試規則停用，沒刪）。
