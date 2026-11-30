# 串流裡的限流拒絕：Kimi-K2.6 回合「沒有回覆、沒有用量」的原因與處理

狀態：**建議 1、3、5、6 已實作並合併（#1334、#1335、#1340），第 3 階段 dev 驗證未完成；建議 2 未做（非部署授權）**｜提出日期：2026-11-28 +08｜第 2 版（補調容量後的實測）｜起因是 ADR-0015 在 dev 啟用 Kimi-K2.6 後，`kimi-k26-20261128` 的回合 HTTP 200、串流完整，卻沒有回覆也沒有用量，被記成 `NATIVE_TURN_UNKNOWN`。原本的假設是「Kimi-K2.6 不支援 Responses」，要在「依模型改走 Chat Completions」與「啟用時拒絕」之間選。**實測推翻了這個假設**：Kimi-K2.6 的 Responses 正常，問題是部署容量太小，Foundry 在 HTTP 200 的串流裡回限流錯誤，FA 沒認出來。本文不授權部署或雲端寫入。

標示沿用 ADR-0015：[原始碼]、[文件]、[實測]、[推論]、[決定]。[實測] 都是 2026-11-28 的結果：探測用操作者的 az 使用者身分與極短的請求，不是 Hosted 的身分，也不是 FA 的真實請求；Azure Monitor 與 ARM 是唯讀查詢。

## 量到的原因

### 1. 部署容量只有每分鐘 1 次請求、1,000 token

兩個 Kimi 部署 `kimi-k26-20261128`、`poc-kimi-k26-20260922` 都是 `GlobalStandard`、`sku.capacity: 1`，ARM 的 `rateLimits` 是每 60 秒 1 次請求、1,000 token；對照的 `gpt-6.1-sol` 是 capacity 500，每分鐘 500 次、500,000 token [實測，`az cognitiveservices account deployment show`]。官方文件寫「每單位部署容量提供 1,000 TPM 與 1 RPM」（Grok 4.7 段落）[文件]，和 ARM 讀到的一致。訂閱在 westus3 的 Kimi-K2.6 配額上限 100（千 TPM），目前只用了 2 [實測，`az cognitiveservices usage list`]。

**調高容量後證實。** Neal 同意後，`kimi-k26-20261128` 調到 capacity 50（ARM 讀回每分鐘 50 次請求、50,000 token）。之後在 fa-context-b 用 `wire_api: responses` 跑一輪純文字的真對話：回條 `status: completed`、沒有 `failure_code`，用量輸入 13,862、輸出 426 token，請求 1 次、量到 1 次（RID `text-24a4de7e2a5bf548a334c77681f80ef3`）[實測，2026-11-28，由總協調工作階段執行]。`poc-kimi-k26-20260922` 仍是 capacity 1。會呼叫工具的回合還沒驗證。

FA 的**一次模型請求**就遠大於 1,000 token：兩個失敗回合各只送出一次請求，本體 65,039 與 60,496 bytes，SDK 回報的 context 是 15,143 與 14,353 token，其中工具定義約 1 萬 token [實測，journal 回條的 `assembly.inference`、`sdk_context`]。那兩次的提示要求不用工具；會用工具的回合要送好幾次請求，每次都帶約 1 萬 token 的工具定義 [原始碼推論]。

### 2. Foundry 用 HTTP 200 的串流回限流錯誤

對 `kimi-k26-20261128` 的 Responses 串流探測 [實測]：

| 請求 | HTTP | 串流事件 | 結果 |
|---|---|---|---|
| 一句話、無工具 | 200 | created → in_progress → reasoning item → message → `response.completed` | 回覆 `OK`，`usage` 是標準形狀 |
| 帶 function tool、`instructions`、`include: reasoning.encrypted_content` | 200 | 同上 | `usage` `{"input_tokens":66,"output_tokens":37,...}` |
| 要求呼叫工具 | 200 | reasoning item → `function_call` item → `response.completed` | 工具呼叫與 `usage` 都正常 |
| 兩步工具往返，`store: false`：第二次送回原 user 訊息、reasoning item（含 `encrypted_content`）、`function_call` 與 `function_call_output` | 200 | 兩次都是 reasoning item → `function_call`／message → `response.completed` | 拿到最後的文字回覆；兩次的 `usage` 都是標準形狀。這是模仿 SDK 的工具迴圈，不是 SDK 實際送的請求 |
| 約 1,500 token 的輸入（等滿 75 秒才送） | 200 | created → in_progress → `error` → `response.failed` | `error.type: too_many_requests`、`code: no_capacity`，「Your request exceeds the maximum usage size allowed」，`usage: null` |
| 前一批請求後約一兩分鐘內連送三個小請求 | 200 | 同上 | 同上，`x-ratelimit-remaining-requests: 0` |

所以 Kimi-K2.6 的 Responses 支援串流、reasoning、工具與用量。被限流時（請求超過每分鐘的 token 上限，或每分鐘的請求次數用完），拒絕放在 HTTP 200 的串流裡，是 `error` 和 `response.failed`，不是 HTTP 429。請求次數的確切算法沒有確認：第一輪的一個 Responses 與一個 Chat Completions 在同一分鐘都成功了。

Azure Monitor 的 `ModelRequests`（依 `ModelDeploymentName`、`OperationName`、`StatusCode`）顯示 FA 的兩個回合也是這樣 [實測]：01:52 與 02:20 UTC 各一筆 `create_response` `StatusCode=429`，另各有兩筆內部的 `POST /v1/chat/completions` 429。這是依部署、筆數與時間對上的，指標沒有 request ID 可以逐筆比對。同兩分鐘的 `InputTokens`、`OutputTokens` 都沒有值；有值的只有 02:28 與 02:32 的探測。依此推斷**這兩個回合沒有被計費** [推論]，FA 帳本「請求 1 次、量到 0 次、金額未知」沒有漏記實際花費。任務說明裡「模型已計費、帳本沒記」這一點不成立。帳單資料約晚一天，可以明天依 Kimi 的計量再核一次。

官方也說明：非 OpenAI 模型以 ARM 的 `capabilities.agentsV2` 代表執行時支援 Responses；真的不支援的模型回 `400 Model not supported` [文件，見參考]。Kimi-K2.6 有 `agentsV2`。`model_reference.json` 兩筆 Kimi 的 `note` 從「ARM 沒有 `responses`」推出「沒有 reasoning effort」，這個推論的前提錯了；ADR-0015 第 166 行只寫了「沒有驗證」，現在可以補上實測結果。

### 3. FA 沿途怎麼處理

本節的行號都是修正前的基準 `07e2eea9`。

回合的路徑是：SDK → `_ModelGateway`（`m2_copilot.py:346`）→ `DirectResponses`（`behavior_model_direct.py:176`）→ 專案的 `/openai/v1/responses`（`native_sdk.py:984-987`、`:1415`）[原始碼]。

- **重試與「確定拒絕」只看 HTTP 狀態。** 狀態 200 就直接 `break`、把串流交給 SDK（`behavior_model_direct.py:264-265`）。429 的有限重試（`:279-285`）與 `refused_before_output`（`:295`）都在非 200 的分支裡，這次都沒跑 [原始碼]。
- **用量只從 `response.completed`／`response.incomplete` 取。** `responses_usage`（`:116-150`）跳過 `response.failed`；觀察器即使看了 `response.failed`（`native_inference.py:262-265`），`usage: null` 也不記（`:232-233`）。這次請求因此被記成量不到，不是 0，符合原設計 [原始碼]。
- **錯誤碼沒有留下。** 串流中的 `error.type`／`code` 沒有寫進 log，也沒進回條。回條只看得到 HTTP 200、`stream_complete: true`、`usage_reason: not_reported` [原始碼＋實測]。
- **SDK 失敗變成 `NATIVE_TURN_UNKNOWN`。** SDK 回合的任何失敗都由 `run_copilot` 包成 `RuntimeError`（`m2_copilot.py:2415`）。它不是 `Problem`，`native_failure_code`（`native_sdk.py:340-347`）因此回 `NATIVE_TURN_UNKNOWN`；`refused_before_output` 又是 False，也不會改成 `NATIVE_MODEL_REFUSED` [原始碼]。SDK 1.0.34／runtime 1.0.112 是以 session error 結束（`_settle_turn` 的 `SessionErrorData` 分支，`:811-812`）還是別的例外，沒有讀 SDK 原始碼，也沒有看 Hosted log 的 `FA_NATIVE_TURN_UNKNOWN ... exception_type=` [推論]。不論是哪一種，結果都一樣。

同樣的請求若是 HTTP 429，FA 會先依 `retry-after` 重試，最後回 `NATIVE_MODEL_REFUSED`，工作台顯示「模型服務在回覆前就拒絕了這次請求，沒有執行任何動作」（`web_test_console/native.py:61`）。這次只因為拒絕放在 200 的串流裡，就變成「結果未知、要保留 RID」。

## 原本兩個選項

| | a：依模型改走 Chat Completions | b：啟用時或 capture 時拒絕 |
|---|---|---|
| 對 Kimi 有沒有用 | 沒有。Chat Completions 也受同一組每分鐘 1 次、1,000 token 限制，Azure Monitor 上那兩筆內部 `chat/completions` 也是 429 [實測] | 沒有。Kimi-K2.6 支援 Responses，拒絕會擋掉一個能用的模型 |
| 代價 | `model_provider` 現在跟著 Agent 範本，決定 checkpoint codec 與續接（`native_checkpoint.py:159`、`:336`；`native_resident.py:68`），也進 `_capture_fits` 的比對（`native_turns.py:1752`）。改成依模型，同一個對話換模型時 provider 會跟著變，要動 checkpoint 契約 [原始碼] | 要有「支援 Responses」的事實來源；project 層清單只有 `chat_completion`，要另讀 ARM 或手填參考檔 |

兩個都不採用 [決定]。第 3 個問題（「支援 Responses」的事實從哪來）因此暫時不需要回答。

日後真的遇到不支援的模型，官方文件寫的是 `400 Model not supported` [文件]。若它以 HTTP 400 回來，FA 現有路徑會當成確定拒絕（`DEFINITE_REFUSALS` 含 400），回 `NATIVE_MODEL_REFUSED` [原始碼]。但這個端點已經證明會把 429 放進 HTTP 200 的串流，400 也可能這樣回；建議 1 只認 `too_many_requests`，那種情況仍會是未知 [推論，沒有實測]。到那時若要在啟用時就擋，事實來源用 ARM 的 `agentsV2`（官方指定的代表欄位），不用手填。讀 ARM 要 ADR-0015 刻意避開的 ARM 讀取角色，要 Neal 同意。

## 建議

### 1. Hosted：串流在任何輸出前就回限流，比照 HTTP 429 處理 [決定]

只改 `DirectResponses.send` 的一個接點。它就是 gateway 的 `boundary.sender`（`m2_copilot.py:489-493`），gateway 之後原樣轉送位元組（`_FailureAwareStream`、`boundary.response`），所以把讀過的開頭接回去，下游看不出差別 [原始碼]。`DirectCompletions` 繼承同一個 `send`，所以這一步只在 `wire_api == "responses"` 時做。狀態 200 時，先讀串流開頭，直到看到 `response.created`／`response.in_progress` 以外的第一個事件：

- **第一個事件是 `error`，或 `response.failed`，而且 `error.type == "too_many_requests"`。** 這等同 HTTP 429：關掉這個串流，走現有的 429 分支。`retry-after-ms`／`retry-after` 改從 `error.headers` 讀（實測就放在那裡），沿用 `throttle_wait` 的上限與次數（`MAX_THROTTLE_RETRIES`、`MAX_THROTTLE_WAIT_SECONDS`）。重試用完後照非 200 分支設 `refused_before_output`，丟 `ASSISTANT_MODEL_OUTCOME_UNKNOWN`，帶 `provider_status=429` 與 `provider_error_code`（例如 `no_capacity`）。`native_failure_code` 會把它轉成 `NATIVE_MODEL_REFUSED`，工作台沿用現有訊息，不用新錯誤碼。
- **其他事件。** 把已讀的開頭原樣接回去再交給 SDK，行為和今天一樣。
- **其他在輸出前出現的 `response.failed`**（例如 `server_error`）。維持未知，因為無法證明供應商沒有處理請求；但照 `FA_MODEL_DIRECT_HTTP_FAILURE` 的格式記一行 `in_stream=true`，只寫固定識別字（`error.type`、`code`）與請求形狀，不寫訊息內容。

理由：這是同一件事換了一種回法。官方對 429 的建議就是依 `retry-after` 重試（`behavior_model_direct.py:45-47` 已引用），`no_capacity` 的串流也明確帶了 `usage: null` 與重試時間，Azure Monitor 也記成 429。只讀到第一個非生命週期事件為止，不延後回覆文字本身；但整個回應要等到那個事件才交給 SDK，見「要注意的地方」。

不做：不解析錯誤訊息的自由文字；不另外判斷「請求本身超過每分鐘上限、重試也沒用」。這種情況會多等最多兩次 `retry-after`（實測是 1 到 18 秒），然後得到同樣明確的拒絕。

涵蓋不到的：回合**中途**被限流（同一回合已有模型輸出交給 SDK，`delivered > 0`）。這一次請求同樣會依 `retry-after` 重試，但重試用完後，`native_failure_code` 依規則仍回 `NATIVE_TURN_UNKNOWN`，因為前面的輸出可能已經讓助理做了事。這是現有 HTTP 429 的同一個規則，不另外改。

### 2. 模型 tab：顯示部署容量，太小就提醒 [決定]

project 層的 `deployments.list()` 本來就回 `sku.capacity`（兩個 Kimi 部署都是 `{"name":"GlobalStandard","capacity":1}`）[實測]，不用新增角色或讀 ARM。`TeamMcpFoundryClient` 列部署時目前只留 `sku.name`（`team_mcp.py:164`），多留 `capacity` 就好。

- `GET /team-models/v1/deployments` 每筆多回 `sku_capacity`。tab 顯示「容量 N（約每分鐘 N×1,000 token、N 次請求）」，並註明實際上限以 Foundry 為準。這個換算只在 Grok 的文件段落有明寫，ARM 上實測過 Kimi-K2.6 與 gpt-6.1-sol 兩個模型 [文件＋實測]。
- capacity 低於 50 時，啟用前的確認畫面加一句提醒：「這個部署每分鐘的量可能不夠 FA 的回合用，回合可能被模型服務拒絕」。實測一次請求約 1.5 萬 token，會用工具的回合要送好幾次，50（約每分鐘 5 萬 token）大約只夠一個有幾次工具呼叫的回合 [決定，可改；換算是推論]。
- **只提醒，不擋。** 容量隨時可以在入口網站改，FA 不會知道；啟用時擋下也保證不了之後。真的不夠時，建議 1 會讓回合得到明確的拒絕。

這一項併進 ADR-0015 第 2 階段的工作台 tab 一起做，不單獨開 PR。

### 3. 修正錯的文字 [決定]

- ADR-0015「要注意的地方」的「reasoning 與 provider」一條：在「沒有驗證」後面補上「非 OpenAI 模型以 ARM 的 `agentsV2` 代表支援 Responses；Kimi-K2.6 實測支援（ADR-0016）」。
- `model_reference.json` Kimi `GlobalStandard` 那筆的 `note`：拿掉「ARM 沒有 responses，所以不支援 reasoning effort」的推論（`DataZoneStandard` 那筆的 note 本來就沒有這句）。`supports_reasoning_effort: false` 本身不改：Kimi 有輸出 reasoning item，但 `reasoning.effort` 參數有沒有作用沒有驗證。只改說明文字，不動事實；已啟用的事實本來就不可改（ADR-0015）。

### 4. dev 的 Kimi 部署容量（雲端設定，要 Neal 同意）

建議 1 只讓失敗變得明確，不會讓 Kimi 回合成功。要在 dev 真的跑通 Kimi，要把部署容量調高。`GlobalStandard` 依 token 計費，調高容量本身不增加固定費用 [推論，依計費方式]。**已做：** Neal 同意後，`kimi-k26-20261128` 已調到 50，純文字回合已成功（見「量到的原因」第 1 節）。`poc-kimi-k26-20260922` 仍是 1，要不要調或刪由 Neal 決定。

### 5. 工具回合：拿掉 Foundry 不收的 input item id [決定]

2026-11-29 在 dev 的 8797 工作台對 `kimi-k26-20261128` 送一個工具回合。Kimi 呼叫了 `run_command`，指令在 VM 跑完；把工具結果送回模型的第二次請求被拒兩次，`HTTP 400 invalid_value`，`param` 是 `input[2].id` [實測，畫面的進度紀錄]。

- 直接呼叫 Foundry 重現：`function_call` 項目的 `id` 只要有字母、數字、`_`、`-` 以外的字元就回同一個錯誤，例如 Kimi 的 `call_id` `call_functions.run_command:0_agents`。原樣帶回 Foundry 給的 `fc_…`、或拿掉 `id`，都回 200 [實測]。
- 修正前，FA 的直連原樣轉送 SDK 組好的 body（`behavior_model_direct.py`、`native_inference.py`、`m2_copilot.py` 沒有改寫 input [原始碼]），所以是 runtime 把 `call_id` 放進了 `id` [推論，沒有看到 runtime 實際送出的 body；CLI 1.0.112 不開源]。OpenAI 模型的 `call_id` 只有字母數字，所以不會出事 [推論]。
- 處理：Responses 直連送出前，拿掉字元不合格的 input item `id`，其餘原樣送。`store` 一律是 `false`，Foundry 不用 `id` 去找存過的項目，拿掉不影響內容 [推論；實測拿掉 `id` 回 200]。依「整合錯誤修在接點」，不改 SDK、不另包 agent loop。

### 6. 模型最後沒有文字：不存成完成的空回覆 [決定]

部署建議 5 後在 dev 重跑同一個工具回合。兩次工具呼叫都跑完，不再 400；回合狀態是 `completed`，但存下的回覆是空字串（0 bytes），第三次模型呼叫開始後約 2 秒就結束 [實測，工作台狀態]。

- 用 runtime 1.0.112 本機重播：第二次回應若只有推理、沒有訊息，回合照樣完成，`final_message` 是空字串；若是串流中的 `response.failed` 或 `error`，回合會失敗，不會變成空回覆 [實測，腳本化串流]。真 Kimi 加兩輪工具、簡化提示時有文字 [實測]。
- 所以 dev 那次最可能是 Kimi 最後只回了推理 [推論；`log-fa-dev` 與 App Insights 的查詢被 private link 擋下，沒看到那次回應]。
- 處理（Neal 2026-11-29 選「改成明確失敗」）：Hosted 存結果前，若整回合的回覆文字是空的（含交接文字在內都沒有），就不存成 `completed`，改記 `unknown／NATIVE_REPLY_EMPTY`。工具可能已經跑過，所以不是可重送的拒絕，也不保存這回合的 SDK 狀態，跟其他回合中途失敗一樣。工作台顯示「模型這次沒有給出文字回覆。過程中可能已經用了工具，助理不會記得這次的結果；請先確認，再決定要不要再問一次。」。這條對所有模型生效，不只 Kimi。
- 代價：這回合的工具結果不會留在對話裡，使用者再問時助理不記得，可能把同一個動作再做一次。所以畫面請使用者先確認結果，再決定要不要再問。
- 不採用：把推理內容當回覆（私有推理不能外露）、由 FA 自己再叫一次模型（等於另包 agent loop）、存成 `completed` 並放一段 FA 固定說明（會保留工具結果，但 Neal 選了明確失敗）。

## 分階段

| 階段 | 內容 | 需要的批准 |
|---|---|---|
| 1 | 建議 1（`behavior_model_direct.py`）＋測試，建議 3 的文字修正 | 一般開發 PR |
| 2 | 建議 2，併入 ADR-0015 第 2 階段的 tab | 一般開發 PR |
| 3 | dev 驗證：純文字回合在調容量後已成功（2026-11-28，見「量到的原因」第 1 節）。還要做：部署第 1 階段後，對仍是 capacity 1 的部署送一個回合，預期 `NATIVE_MODEL_REFUSED`、log 有 `in_stream=true` 與 `no_capacity`；對 `kimi-k26-20261128` 送一個會呼叫工具的回合，預期有回覆、帳本有單價與用量。工具回合是「不採用選項 a」的最後驗證：它若失敗而且不是限流，要回頭重看選項 a。2026-11-29 的工具回合失敗在 input id，不是限流也不是 Responses 本身，見建議 5；部署建議 5 後重跑，工具都跑完但回覆是空的，見建議 6；部署建議 6 後要再跑一次 | dev 部署有常設同意；容量調整要 Neal 同意；每個計費回合前先核對停損（2026-11-28 訂閱當月約 USD 1,442，停損 1,500；11-29 起 1,600） |

<a id="phase-3-dev-1129"></a>
**第 3 階段 dev 結果（2026-11-29，總協調工作階段執行並轉述）：**

- **工具回合：部分通過。** 建議 5、6 部署到 dev 後，對 `kimi-k26-20261128` 跑一個會呼叫工具的回合：完成並有文字回覆，呼叫 2 次工具，約 153 秒。Azure Monitor 記到 10 次請求、輸入 53,986 token、輸出 6,911 token。FA 帳本的單價沒有核對，所以「帳本有單價與用量」還沒過。
- **capacity 1 的拒絕：還沒跑到。** 對 `poc-kimi-k26-20260922`（預期 `NATIVE_MODEL_REFUSED`）試了三次，都在送進模型前被接單檢查擋下（`CAPABILITY_MODEL_UNSUPPORTED` 兩次，舊對話的 `PROFILE_SELECTION_SOURCES_CHANGED` 一次）。原因是 dev 的兩位助理都選了需要能看圖的能力，而這個部署的事實不支援圖片。要跑到，得先在一位助理的新對話拿掉那項能力，或改用能看圖的 capacity 1 部署。所以還沒有 `in_stream=true`／`no_capacity` 的 log。

## 驗收

- 單元測試，用假的 transport 回 HTTP 200 的串流：
  - created、in_progress、`error`（`too_many_requests`，`error.headers.retry-after-ms`）、`response.failed`：依 `retry-after-ms` 重試；重試用完後 `refused_before_output` 為 True，`native_failure_code` 回 `NATIVE_MODEL_REFUSED`，`requests` 等於實際送出次數，`measured` 為空。
  - 第一次限流、第二次正常 `response.completed`：回合成功，用量只算第二次。
  - 正常串流：SDK 收到的位元組和沒有先讀開頭時完全相同（含 created、in_progress）。
  - `DirectCompletions` 不先讀開頭，行為不變。
  - 輸出前的 `response.failed`（`server_error`）：維持未知，`refused_before_output` 為 False，log 有 `in_stream=true` 與固定識別字，沒有訊息內容。
  - 已有 `response.output_item.added` 之後才出現的 `response.failed`：不重試，維持未知。
- 第 3 階段的 dev 證據：回條的 `failure_code`、Hosted log 的那一行、Azure Monitor 的 `ModelRequests` 429，以及調容量後的回覆與帳本。

## 要注意的地方

- **其他非 OpenAI 模型可能也這樣回限流。** 這次只量了 Kimi-K2.6。建議 1 依事件判斷，不依模型，所以其他模型若也在 200 串流裡回 `too_many_requests` 一樣適用 [推論]。
- **先讀開頭的代價。** 以前 HTTP 200 一到就把回應交給 SDK；現在每個 Responses 請求都要等到 `response.created`／`in_progress` 之後的第一個事件才交出去。gateway 呼叫 sender 時沒有自己的逾時（只有回合的 `timeout_seconds` 與 httpx 每次讀取 60 秒），所以不會因此失敗 [原始碼]。但 `model_first_byte` 改成量到那個事件的時間，`delivered` 也晚一點才加 1。
- **`retry-after-ms` 可能是 0。** 一次實測的串流錯誤帶 `retry-after: 1`、`retry-after-ms: 0`。`throttle_wait` 依官方建議先讀 `retry-after-ms`，所以會立刻重試；最壞是兩次重試都被拒，回合較快得到 `NATIVE_MODEL_REFUSED`。不另外處理。
- **Chat Completions 的直連（`DirectCompletions`）沒有量。** Kimi 的內部 `chat/completions` 在 Azure Monitor 上是 429，但 FA 走 Chat Completions 時外部看到的是 HTTP 429 還是串流內錯誤，沒有實測；本文不改那條路。
- **SDK 的 context 上限。** 回條裡 SDK 的 `token_limit` 是 128,000，FA 的事實是 262,144。SDK 對未知模型用自己的預設，可能比 FA 早壓縮對話；和本文的失敗無關，另行確認 [實測＋推論]。

## 參考

- 非 OpenAI 模型以 `capabilities.agentsV2` 代表支援 Responses：https://learn.microsoft.com/en-us/samples/azure-samples/ai-model-start/ai-model-start/
- Foundry 模型的 Responses API、`400 Model not supported`：https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/generate-responses
- 配額、每單位容量 1,000 TPM／1 RPM、429 依 Retry-After 重試：https://learn.microsoft.com/en-us/azure/foundry/foundry-models/quotas-limits
- 列出部署（project data plane）：https://learn.microsoft.com/en-us/azure/foundry/reference/rest/deployments-list

## 核對基準

- 程式：`origin/main` `07e2eea9`，worktree `loving-driscoll-f97e15`；SDK `github-copilot-sdk==1.0.34`（`requirements-hosted.txt:8`），回條記的 runtime 是 1.0.112。
- 回條：本機 journal `C:\t\fa-verify\kimi-8797\00000000-…\journal.sqlite3`（唯讀），RID `text-4e5ac465…`、`text-c2ed7adb…`。
- Foundry：帳戶 `cog-fasample-memory-demo`、project `faexample`。2026-11-28 約 10:27–10:35 +08 用操作者身分直接呼叫 `kimi-k26-20261128` 的 Responses 9 次（4 次被限流）、Chat Completions 1 次。被限流前查詢時 Azure Monitor 記到輸入合計 112 token、輸出 184 token，指標可能還沒到齊；之後的工具往返另回報輸入 169、輸出 204 token；唯讀讀了部署、配額、project 部署清單與 Azure Monitor 指標。沒有改任何雲端設定。
