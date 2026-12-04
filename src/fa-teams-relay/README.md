# Teams relay（N2，2026-10-10；2026-12-02 TA1 改成原生 Activity）

**狀態：** dev 上有兩個 relay。`fa-teams-relay-a` 是舊的 Responses 版（2026-10-10 起）；`fa-teams-relay-a-activity` 是這個版本（TA1，
接同一個 FA Agent）。預備環境（stage）沒開。實測紀錄見 [progress](../../docs/progress.md#teams-relay-observed-1011) 與
[TA1 計畫](../../docs/teams-activity-relay-plan.md#把-relay-改成原生-activity-協定-ta1)。

在 Teams 裡和 FA Agent 對話的轉送 agent。設計見 [teams-chat-design.md](../../docs/teams-chat-design.md#n2-設計)。
每個 FA Agent 發布一個 relay（Foundry 發布到 Teams）。它不叫模型、不存東西；回覆經 Activity SDK 送回同一段 Teams 對話。

**每則訊息。**
1. `ActivityAgentServerHost`（`azure-ai-agentserver-activity` 1.0.0，釘版和 E1 探針相同）在 `host.agent_app` 上用
   `@app.activity("message")` 收 Teams 的 message activity。同一個 host 也掛 invocations 協定，沒設 `FA_TEAMS_RELAY_NOTIFY_CALLER` 時沒有 handler（`/invocations` 回 501；見下面「主動送訊」）：
   dev 上只宣告 `activity` 的 agent 一直進不了 Running（E1），所以 agent 定義要同時宣告 `activity` 與 `invocations`。
2. 先送一則「正在輸入」，之後由 SDK 的輸入中提示每 3 秒續送，直到回覆送出。個人聊天（且 SDK 的
   `streaming_response.is_streaming_channel` 為真；直接呼叫的 `expectReplies` 為假）改送串流的 informative 更新「助理正在處理這則訊息。」，
   最終回覆帶 `streamInfo`（`streamType: final`、`streamId`）關掉同一個串流。SDK 一看到帶 `streamInfo` 的 activity 就停掉每 3 秒的
   輸入中提示，所以個人聊天等待時看到的是這行狀態。Teams 拒收這個 final（串流已被關掉：逾時或主人按停止）時，記
   `FA_RELAY_STREAM_CLOSED`，同一段文字改用一般訊息再送一次。串流 activity 由 relay 自己送，不用 SDK 的 `StreamingResponse`：
   它在串流被關掉時吞掉錯誤，最終回覆沒送到也不會拋例外，relay 就會誤 ack。
3. 平台沒帶 `x-agent-user-id`（SDK 的 `get_request_context().user_id`）就回「這個助理只回應它的主人。」，不呼叫 FA API。
   只收文字：沒有文字、或附件不是 Teams 自動附上的 `text/html` 副本（圖片、檔案等），回「v1 只收文字。」，不呼叫 FA API。
4. 組 `RelayTurn`：`activity_id`＝`activity.id`、`chat_id`＝`activity.conversation.id`、`user_oid`＝`x-agent-user-id`、`text`＝訊息文字
   （SDK 先移除對 bot 的 @mention）。
   - 去頭尾空白後全文是 `/foundry_new_preview`：改打 `POST {BEHAVIOR_API_URL}/teams-relay/v1/resets`（`RelayReset`：`activity_id`、
     `chat_id`、`user_oid`），不進模型；這段 Teams 對話的下一則訊息開新的 FA 對話（決定 4，Neal 2026-12-02）。舊 API 沒有這條路由，回 404，
     relay 就回「暫時無法確認…」。
   - 去頭尾空白後全文符合 `(允許|拒絕)\s+([0-9]{6})`：改組 `RelayDecision`（`choice`＝`allow_once`／`deny`、`code`）打
     `POST {BEHAVIOR_API_URL}/teams-relay/v1/decisions`，不進模型；其他（含「允許他吧」）照常當一般訊息。
5. 用 relay 自己的 managed identity 取 `BEHAVIOR_API_AUDIENCE` 的 token，`POST {BEHAVIOR_API_URL}/teams-relay/v1/turns`。
   同一則訊息每次送一樣的 body。個人聊天（`conversation.conversation_type` 為 `personal`）的每個請求都帶 header `X-FA-Relay-Ack: 1`，
   告訴 API 這個 relay 會 ack（舊 API 會忽略它）。群組、頻道，以及 Copilot 視窗的一對一（線上是 `groupChat`，E1）都不帶，API 就不記錄、
   不附加先前的回覆。
   `FA_TEAMS_RELAY_SEND_REFERENCE=1` 時（ADR-0020 第二片），個人聊天的 `/turns` 與 `/decisions` body 另帶 `reference`：
   `{"serviceUrl", "bot": {"id"}, "conversation": {"id", "tenantId", "conversationType": "personal"}}`，就是 SDK conversation
   reference 裡主動送訊需要的那幾個值，從 activity 直接讀。`/resets`、`/acks` 不帶。缺值或超過 API 的長度上限時不帶，記一行
   `FA_RELAY_NO_REFERENCE`，訊息照送。這是 body 欄位，舊 API 會回 422，所以 API 部署了 ADR-0020 第二片之後才可以開。API 要退回第二片之前，也要先關這個旗標。
6. 約每 3 秒再送一次，直到 `state` 是 `done`、`needs_approval`、`busy`、`refused`、`failed`，把 API 的 `text` 用 `send_activity`
   送進這段 Teams 對話。API 回 4xx 就回「暫時無法確認助理有沒有收到；請先到工作台查看，再決定要不要重傳。」不再送；5xx 或連線錯誤照常再試。
   最終回覆帶 `confirm` 時，**送出成功後**打 `POST {BEHAVIOR_API_URL}/teams-relay/v1/acks`（`chat_id`、`user_oid`、
   `request_ids`＝`confirm`，最多等 5 秒）；送出失敗就不 ack，那些回覆留著給下一則。
7. 等待上限 280 秒。E1 量到 relay session 在呼叫端關掉請求（約 25 秒）後約 317 秒停，回覆最晚要在收到訊息後約 342 秒內送出；
   Neal 2026-12-02 接受約 280 秒。超過時曾收到 2xx `running` 就回 API 最後一次給的 `running` 文字（新版 API：「這一輪還在跑；完成後，
   回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。」），一次 2xx 都沒有就回「暫時無法確認…」，不自動重送。回合本身照常跑完。
8. 每則訊息印一行 `FA_RELAY_TIMING activity=<sha256(activity.id) 前 12 碼> received_ms=… first_feedback_ms=… api_final_ms=… sent_ms=…
   attachments=…`（epoch 毫秒；送不出的欄位是 `-`），給效能驗收用。同一行也寫進 logging：App Insights 只收 logging、不收 stdout，
   查 `traces | where cloud_RoleName == "<relay agent 名稱>" and message startswith "FA_RELAY_TIMING"`（記得加 `--offset`）。relay 不知道自己的 oid，所以記 activity 的雜湊，不記 `tr-` RID。

**主動送訊（ADR-0020 第三片，`/invocations`）。** 沒設 `FA_TEAMS_RELAY_NOTIFY_CALLER` 時不掛 handler，`/invocations` 照舊回 501。
設了以後：
1. 呼叫者的 `get_request_context().user_id`（平台的 `x-agent-user-id`）要和旗標值完全相同，否則回 403、不送，記一行
   `FA_RELAY_NOTIFY_REFUSED caller=<sha256(user_id) 前 12 碼>`。旗標值預定是 API managed identity 的 principal oid；
   **平台對 managed identity 呼叫者放進 `user_id` 的值在 dev 還沒讀過（N8）**，所以 dev 第一次呼叫要比對這行的雜湊，
   確認是 oid 再開。
2. body 只收兩種形狀，多一個欄位、少一個必填欄位、型別不對（數字不收字串）都回 422、不送：
   - `{"kind": "card_notice", "reference", "cards", "more", "workbench_url"?}`：`cards` 最多 5 張，每張
     `{"code"（6 位數字）, "tool", "target", "arguments"（JSON 物件）, "minutes_left"（0～10）}`；`more` 是這則訊息放不下、
     要到工作台看的張數。`cards` 空而 `more` 是 0 也回 422。`workbench_url` 只收 `https://`。
   - `{"kind": "result", "reference", "text"}`：API 組好的回合結果，原樣送出（和回覆一樣的格式）。
   - `reference` 是第二片送給 API 的形狀，一個欄位都不能多：
     `{"serviceUrl", "bot": {"id"}, "conversation": {"id", "tenantId", "conversationType": "personal"}}`。relay 補上
     `channelId: "msteams"`，組成 SDK 的 conversation reference。
3. card_notice 的文字由 relay 用固定模板組（`main.py` 的 `NOTICE_*`），不收呼叫者給的整段文字；API 算大小也用同一個模板。
   段落之間空一行：開頭「助理有 N 步在等你批准。」（N＝張數＋`more`）；每張
   「k. 工具：…／目標：…／參數：<arguments 的 JSON，非 ASCII 原樣>／約剩 m 分鐘。回「允許 代碼」執行這一步一次；回「拒絕 代碼」不執行。」
   （斜線處是換行）；`more` 大於 0 時「另外 K 步放不進這則訊息，請到工作台處理。」；最後「也可以到工作台處理：<網址>」，沒有網址就
   「也可以到工作台處理。」。工具名、目標與參數 JSON 裡的控制字元與格式字元（換行、bidi 覆寫等，Unicode 類別 Cc、Cf）寫成
   `\uXXXX`，模型給的值就假造不出一行、也改不了顯示順序；API 算大小時也要照這樣換。這則訊息用 `textFormat: plain` 送，參數不會被當成 Markdown 改掉；Teams 怎麼顯示 plain 在 dev 還沒看過。
   組好的文字以 UTF-16 計超過 24,000 bytes 回 422、不送。
4. 用 `host.adapter.continue_conversation(<relay app id>, reference 的 continuation activity, …)` 送一則一般訊息（E2 探針的寫法），
   不用串流：官方寫串流不支援主動送訊。送出的錯誤在 callback 裡接住，再從 `continue_conversation` 外丟出：主動送訊也走 SDK 的
   `on_turn_error`，預設會把「Exception caught : …」送進同一段聊天、而且正常返回，沒接住的話送失敗也會被當成送出。
5. Teams 回 429、412、502、504 時在同一次請求內再試，最多 3 次，間隔 0.25、0.5、1 秒各乘 1～2 倍的隨機抖動（合計最多 3.5 秒）。整次送出（含重試）最多 60 秒，超過回 `failed`，所以不會和 API 120 秒租約後的下一次喚醒重疊；API 呼叫 relay 的逾時要大於 60 秒。Teams 已收下訊息、之後 SDK 關連線才出錯時仍回 `sent`，避免 API 重送。
   回 403 而且錯誤 body 的 `code` 或 `subCode`（頂層或 `error` 底下）是 `MessageWritesBlocked` 或 `ForbiddenOperationException`
   時回 `{"state": "blocked"}`，不重試；Teams 實際把它放在哪個欄位 dev 還沒看過（N6）。送出成功回 `{"state": "sent"}`；其他錯誤
   （含其他 403、重試用完、token 或網路錯誤）回 `{"state": "failed"}`，由 API 的 120 秒租約決定要不要再叫一次。
6. 送出的呼叫記一行 `FA_RELAY_NOTIFY kind=… state=… attempts=… status=…`（Teams 的 HTTP 狀態碼，成功或沒有狀態碼時是 `-`）；
   422 記 `FA_RELAY_NOTIFY_INVALID reason=body|too_long`。不記訊息文字、參數、代碼，也不記驗證錯誤的內容（pydantic 的錯誤會引用 body）。

**環境變數。** `BEHAVIOR_API_URL`（FA API 的 HTTPS origin）、`BEHAVIOR_API_AUDIENCE`、`AZURE_CLIENT_ID`（可省略）、
`FA_TEAMS_RELAY_SEND_REFERENCE`（只收沒設、`0`、`1`，其他值起不來；預設關）、`FA_TEAMS_RELAY_NOTIFY_CALLER`（可呼叫
`/invocations` 的唯一身分；沒設或空白就不收，預設關）。
API 端要設 `FA_TEAMS_RELAY_ENABLED=1` 和 `FA_TEAMS_RELAY_AGENTS`（見
[Shared Context README](../fa-shared-context-poc/README.md#teams-relay)）。

**測試。** `tests/fa_teams_relay/test_teams_relay.py`：Starlette `TestClient` 把 Activity JSON 打進真的 ASGI app，FA API 是
`httpx.MockTransport` 假 server，Bot Connector 換成記錄送出內容的假接點（adapter 的 `send_activities`），時鐘與 sleep 可注入。
`tests/fa_teams_relay/test_teams_relay_notify.py`：同一個 ASGI app 的 `/invocations`，走 SDK 真的 `continue_conversation`；
只換掉 adapter 的 client factory（記下 continuation 與 app id）和 `send_activities`（記下送出內容，或丟 Bot Connector 的
`aiohttp.ClientResponseError`），sleep 可注入。
要用 relay 的釘版套件加 pytest 跑（CI 不跑這個資料夾）：

```powershell
py -3.12 -m venv C:\t\fa-teams-activity-venv
C:\t\fa-teams-activity-venv\Scripts\python.exe -m pip install --no-deps -r src\fa-teams-relay\requirements.txt
C:\t\fa-teams-activity-venv\Scripts\python.exe -m pip install pytest
C:\t\fa-teams-activity-venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests\fa_teams_relay
```
