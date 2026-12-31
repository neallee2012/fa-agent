# Teams relay（N2，2026-10-10；2026-12-02 TA1 改成原生 Activity）

**狀態：** dev 上有兩個 relay。`fa-teams-relay-a` 是舊的 Responses 版（2026-10-10 起）；`fa-teams-relay-a-activity` 是這個版本（TA1，
接同一個 FA Agent）。預備環境（stage）2026-12-05 第 68 版起有 `fa-teams-relay-stage-a`，同日換成帶圖片的 v2（[ADR-0021 紀錄](../../docs/adr/0021-teams-reply-images.md#deploy-1205)）。實測紀錄見 [progress](../../docs/progress.md#teams-relay-observed-1011) 與
[TA1 計畫](../../docs/teams-activity-relay-plan.md#把-relay-改成原生-activity-協定-ta1)。

在 Teams 裡和 FA Agent 對話的轉送 agent。設計見 [teams-chat-design.md](../../docs/teams-chat-design.md#n2-設計)。
每個 FA Agent 發布一個 relay（Foundry 發布到 Teams）。它不叫模型、不存東西；回覆經 Activity SDK 送回同一段 Teams 對話。

**每則訊息。**
1. `ActivityAgentServerHost`（`azure-ai-agentserver-activity` 1.0.0，釘版和 E1 探針相同）在 `host.agent_app` 上用
   `@app.activity("message")` 收 Teams 的 message activity。同一個 host 也掛 invocations 協定，沒設 `FA_TEAMS_RELAY_NOTIFY_CALLER` 時沒有 handler（`/invocations` 回 501；見下面「主動送訊」）：
   dev 上只宣告 `activity` 的 agent 一直進不了 Running（E1），所以 agent 定義要同時宣告 `activity` 與 `invocations`。
2. 先送一則「正在輸入」，之後由 SDK 的輸入中提示每 3 秒續送，直到回覆送出。個人聊天（且 SDK 的
   `streaming_response.is_streaming_channel` 為真；直接呼叫的 `expectReplies` 為假）改送串流的 informative 更新「助理正在處理這則訊息。」，
   最終回覆（或先送出的 `ahead`，見第 6 項）帶 `streamInfo`（`streamType: final`、`streamId`）關掉同一個串流。SDK 一看到帶 `streamInfo` 的 activity 就停掉每 3 秒的
   輸入中提示，所以個人聊天等待時看到的是這行狀態。Teams 拒收這個 final（串流已被關掉：逾時或主人按停止）時，記
   `FA_RELAY_STREAM_CLOSED`，同一則改用一般訊息再送一次。回覆只有卡片時（見下面「一張卡」），由第一張 Teams 收下的卡片帶同樣的
   `streamInfo` 收尾，`text` 是空字串（2026-12-25；離線測試，還沒在 Teams 看過）。串流 activity 由 relay 自己送，不用 SDK 的 `StreamingResponse`：
   它在串流被關掉時吞掉錯誤，最終回覆沒送到也不會拋例外，relay 就會誤 ack。
3. 平台沒帶 `x-agent-user-id`（SDK 的 `get_request_context().user_id`）就回「這個助理只回應它的主人。」，不呼叫 FA API。
   只收文字：沒有文字、或附件不是 Teams 自動附上的 `text/html` 副本（圖片、檔案等），回「這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。」，不呼叫 FA API。
4. 組 `RelayTurn`：`activity_id`＝`activity.id`、`chat_id`＝`activity.conversation.id`、`user_oid`＝`x-agent-user-id`、`text`＝訊息文字
   （SDK 先移除對 bot 的 @mention）。Teams 會把長網址的顯示文字截短（結尾是「…」或「...」），`activity.text` 只有截短版
   （dev 2026-12-24）；relay 從 `text/html` 副本的 `href` 換回完整網址。網址開頭和顯示文字完全相同、後面還有內容，而且兩邊出現次數
   一樣才換；換完超過 API 一則訊息的上限（8,192 bytes）就全部維持原文。副本的 `href` 是否真是完整網址，dev 還沒確認：看
   `FA_RELAY_SHORT_LINKS count=截短數 found=副本裡的截短連結數 left=截短數減掉換回的個數`（不記網址）。換回的長度也算進提問回答的 2,000 字上限。
   桌面版貼網址時，Teams 可能只顯示網頁標題，`activity.text` 就沒有網址（dev 2026-12-25）；relay 從同一份副本在標題後面補上
   `<網址>`。只補 `http(s)` 連結，標題在兩邊出現次數一樣才補，也受同一個 8,192 bytes 上限；找不到位置的，
   標題和網址列在訊息最後的附註（引用別則訊息裡的不列）；放不下就只寫有幾個連結沒收到網址，讓助理照實問，不必猜。看
   `FA_RELAY_TITLE_LINKS found=副本裡用標題顯示的連結數 left=沒能補在標題後面的個數`（不記標題和網址）。
   - 去頭尾空白後全文是 `/foundry_new_preview`：改打 `POST {BEHAVIOR_API_URL}/teams-relay/v1/resets`（`RelayReset`：`activity_id`、
     `chat_id`、`user_oid`），不進模型；這段 Teams 對話的下一則訊息開新的 FA 對話（決定 4，Neal 2026-12-02）。舊 API 沒有這條路由，回 404，
     relay 就回「暫時無法確認…」。
   - 去頭尾空白後全文符合 `(允許|拒絕)\s+([0-9]{6})`：改組 `RelayDecision`（`choice`＝`allow_once`／`deny`、`code`）打
     `POST {BEHAVIOR_API_URL}/teams-relay/v1/decisions`，不進模型；其他（含「允許他吧」）照常當一般訊息。
   - 通知卡片的按鈕（ADR-0020 第 3 節）：按下是一般 message activity，沒有文字、`value` 是按鈕的資料。`value` 是 dict、
     `fa_choice` 是字串 `allow_once`／`deny`、`code` 是剛好 6 位 ASCII 數字的字串時，組出和打字「允許／拒絕 代碼」**完全相同**的
     `RelayDecision` body；`value` 裡的其他欄位（Teams 可能加的、或冒充的 `user_oid`、工具名、pending id）一律不讀。`user_oid`
     仍只取平台的 `x-agent-user-id`。不符合的 `value` 當作沒有：沒有文字就回「這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。」，不呼叫 API。文字和按鈕資料同時有時，
     文字完全符合上面的指令就照文字，否則用按鈕資料。
   - 按鈕按下後（個人聊天、有 `replyToId` 才做）：一收到就呼叫 API，同時把被按的那則卡片訊息改成「處理中…」加「如果一直沒有更新，請到工作台查看。」、
     拿掉按鈕（一次、最多 5 秒；API 先回了已允許、已拒絕或已過期就略過）；任何一次輪詢回覆帶 `card` 就立刻改成「✅ 已允許」「⛔ 已拒絕」「已處理過」「已過期」
     （沒有按鈕），不等 280 秒；最終回覆時卡片已是那個狀態就不再改。輪詢確認過的 `card` 不會被之後沒有 `card` 的回覆（舊 API
     replica）或 4xx 收回。沒有 `card`（重送、錯誤、無法確認、舊 API）就把按鈕還回去；API 回 `refused`（非主人、已退休）時卡片
     維持「處理中」那張，不還按鈕，記 `FA_RELAY_CARD_REFUSED`。每次更新最多 8 秒、失敗再試一次；失敗只記
     `FA_RELAY_CARD_UPDATE_FAILED error=<類別>`，回覆與 ack 照舊。一般回覆照打字的流程送；打字不更新卡片。打字指令附檔案（非
     `text/html`）照舊回「這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。」。
   - 回覆帶 `card_only: true` 時（`text` 只說這張卡後來怎麼了，例如已拒絕、已過期），決定後的卡片改寫 `text`：第一句當標題（已允許前面加 ✅，已拒絕加 ⛔），
     其餘另起一行，動作的內容照樣留著。`Action.Execute` 的按下就不再另外送訊息，
     15 秒後（`LATE_ANSWER_SECONDS`）把同一張卡再寫一次：「處理中」晚到而蓋掉說明時，沒有文字可以看（停用排程的結果卡也一樣）。
     Teams 沒收下卡片更新，或卡片記的不是這段說明（例如另一次按下的決定），才把 `text` 當訊息送出，再試寫一次卡片。
     打字的指令沒有卡片可寫、`submit` 模式要用訊息收掉串流，都照舊送。舊 API 不帶這個欄位，卡片和訊息都和以前一樣。
   - 回覆帶 `card_text` 時（按下提問的選項，而回合還有話要說；2026-12-25）：卡片寫 `card_text`（「✅ 已送出你的回答：「…」。」），訊息只送 `text`，
     兩邊不重複。所以先寫卡片、再送訊息：Teams 8 秒內（`UPDATE_SECONDS`）沒收下，或卡片寫的是別次按下的結果時，訊息才補上這一句，卡片之後再寫一次。
     卡片在輪詢期間已經寫好這一句時不必再等，直接送。舊 API 不帶它，整段都在訊息裡。
   - `Action.Execute` 的按下是 `adaptiveCard/action` invoke（`value.action.verb` 必須是 `fa_decide`，資料在 `value.action.data`，
     驗證和上面一樣）。它走同一個 `answer()`，送出和打字完全相同的 `/decisions` body。invoke 不等 API：同一個人（平台
     user oid）、同一個代碼在同一張卡片上已經有 API 給過的決定（已允許／已拒絕／已過期／已處理過）時，直接回那張決定後的卡片，
     不再呼叫 API；其他情況都送 API，並立刻回「處理中」卡片（沒有按鈕）。沒有 user oid、別人、別的代碼或別張卡片
     的按下一律送 API。之後由每個第一次按下的一個追蹤中的 task（最多 300 秒，錯誤都在 task 裡記 `FA_RELAY_FOLLOW_UP_FAILED`）用 `continue_conversation` 送回覆、ack，
     再把卡片改成決定後的樣子。handler 回傳不代表 Teams 已收到 invoke 的回應：Teams 在回應到達用戶端時才套上那張「處理中」，
     比它早送的卡片更新會被蓋掉（dev 2026-12-04 16:25Z，卡片停在「處理中」）。所以 handler 結束後（含例外或被取消）再等
     2 秒（`INVOKE_SETTLE_SECONDS`，也是追蹤中的 task，不拖慢 invoke 的回應），task 才會改卡片；只有卡片寫入等這 2 秒，回覆文字
     在 API 決定後就送；要寫在卡片上的回覆（`card_only`、`card_text`、停用排程）例外，等寫過卡片才知道還要送什麼。這之前 API 給的決定先記進 relay 記憶，等滿 2 秒時若那次 API 呼叫還沒結束就寫一次（`phase=early`），不必等到 follow-up 結束；
     這段時間內的結果通知也不補寫這張卡片。決定一記進記憶，排隊中的「處理中」或按鈕寫入就不會再送出。
     回覆和下一張卡送完、ack 完之後，task 再寫一次（確認寫入，同樣的卡片、同樣的重試與 `Retry-After` 規則），輪詢期間已經寫過同一個決定也一樣；
     只有後面還有東西要送、剛才已經寫成的那次不再重寫。成功就在記憶裡把那張卡片記成已確認。invoke 一律回 200 加卡片（群組聊天回一段文字、不改卡片）；handler 內任何例外都記
     `FA_RELAY_INVOKE_FAILED`，回「暫時無法確認」。API `refused` 時卡片維持「處理中」那張、不還按鈕；
     什麼都沒決定或決定失敗時，task 把按鈕寫回去。每次 invoke 記一行 `FA_RELAY_INVOKE_TIMING ms=<handler 毫秒>
     outcome=<cached|decided|working|failed|refused|text> first=<True|False>`（不含任何 ID）。task 的每次送出與卡片更新
     都在 callback 裡接住錯誤、出了 `continue_conversation` 再丟出，所以 SDK 的 `on_turn_error` 不會把「Exception caught : …」（含網址）貼進聊天，
     送失敗會記 `FA_RELAY_SEND_FAILED` 且不 ack，卡片更新照樣看得到 429／503 的 `Retry-After`。共用同一次決定的按下
     不會因為第一次按下的 task 逾時取消而丟出 `CancelledError`：卡片停在「處理中」、不還按鈕，打字的按下回「暫時無法確認」。
   - 每個 replica 在記憶體裡記每則被按卡片的狀態（以對話 ID 加訊息 ID 為鍵，最多 2048 則、6 小時，LRU，正在寫的不淘汰）。
     已允許、已拒絕、已過期會黏住，但只對同一使用者、同一代碼的按下有效：之後的「已處理過」或任何按下都不會蓋掉，invoke
     再按也回原本的決定；別的使用者或別的代碼只看到 API 給自己的結果。同一則卡片的更新一次一個，排隊中較新的取代較舊的；
     決定後的卡片優先於「處理中」與還回按鈕，永遠不會被它們蓋掉。同一使用者、同一則卡片、同一代碼與選擇在處理中又按，
     共用同一次 `/decisions`（不同使用者不共用，授權仍由 API 逐次檢查），只有第一次 ack。API 一給出決定就先記進 relay 記憶，再送回覆和 ack，所以這段期間再按也直接回決定、不會再打 API。處理中的重複按下只回一則短訊息「助理正在處理這則訊息。」、不改卡片（卡片由第一次按下的 follow-up 改，避免晚到的「處理中」蓋掉決定後的卡片）。
   - 決定後的卡片更新遇到 Teams 429／503 照 `Retry-After` 等（每次 1 到 15 秒、合計最多 45 秒、最多試 8 次、不加抖動；沒有標頭、0、負數或非數字都等 1 秒；
     預算用完就停，不再立刻重試）；
     「處理中」卡片只試一次。`FA_RELAY_CARD_UPDATE_FAILED` 記 `error status retry_after attempt`，不記代碼或 ID。
     每次卡片寫入的結果記一行 `FA_RELAY_CARD_WRITE state=<allowed|denied|handled|expired|answered|stopped|unstopped|unconfirmed|working|again>
     phase=<early|confirm|result_notice|elsewhere> ok=<True|False>`，結果通知補寫遇到意外例外時多一個 `error=<型別>`（不含 ID、代碼或網址）。
   - API 的背景結果通知（`kind=result`）送出成功（`sent`）後，relay 在背景把同一個對話裡已決定（已允許／已拒絕／已過期）
     但還沒確認寫入的卡片再寫一次決定後的樣子（最新的最多 5 張、每張試一次、失敗只記錄），成功就記成已確認，所以第二則結果通知不會再寫。
     這不改變 `/invocations` 的回答；卡片通知（`card_notice`）不做這件事；只寫 API 對那次按下給的決定，不寫「處理中」或按鈕。
     記憶只在這個 replica，換了 replica 就補不到。
   - 沒驗：Teams 用戶端怎麼顯示 invoke 回應的卡片、invoke 有沒有 `replyToId`、`continue_conversation` 裡的
     `update_activity`、Teams 實際的 `Retry-After` 值。這些都只有離線測試。
5. 用 relay 自己的 managed identity 取 `BEHAVIOR_API_AUDIENCE` 的 token，`POST {BEHAVIOR_API_URL}/teams-relay/v1/turns`。
   同一則訊息每次送一樣的 body。個人聊天（`conversation.conversation_type` 為 `personal`）的每個請求都帶 header `X-FA-Relay-Ack: 1`，
   告訴 API 這個 relay 會 ack，和 `X-FA-Relay-Steps: 1`，告訴 API 這個 relay 會自己畫出要批准的動作，以及 `X-FA-Relay-One-Card: 1`，告訴 API 這個 relay 的卡片自己把話說完（舊 API 會忽略它們）。個人聊天的一般訊息在某次輪詢確定收下它之前，另帶 `X-FA-Relay-Ahead: 1`，見第 6 項。群組、頻道，以及 Copilot 視窗的一對一（線上是 `groupChat`，E1）都不帶，API 就不記錄、
   不附加先前的回覆。訊息進哪段 FA 對話由 API 決定：個人聊天在告警結果或提問卡之後 30 分鐘內打的字（提問卡從送出起算到 `answer_by` 後 30 分鐘），接在那次告警的對話
   （ADR-0020 補充 `alert-follow`）；relay 不用改。
   `/turns` 的請求在 Teams 有給時區時另帶 header `X-FA-Time-Zone`：先取 activity 的 `localTimezone`，沒有就取 `clientInfo` 的
   `timezone`；兩者都沒有就不帶（舊 API 會忽略它，見[共用 README](../fa-shared-context-poc/README.md#owner-time-zone)）。
   `FA_TEAMS_RELAY_SEND_REFERENCE=1` 時（ADR-0020 第二片），個人聊天的 `/turns` 與 `/decisions` body 另帶 `reference`：
   `{"serviceUrl", "bot": {"id"}, "conversation": {"id", "tenantId", "conversationType": "personal"}}`，就是 SDK conversation
   reference 裡主動送訊需要的那幾個值，從 activity 直接讀。`/resets`、`/acks` 不帶。缺值或超過 API 的長度上限時不帶，記一行
   `FA_RELAY_NO_REFERENCE`，訊息照送。這是 body 欄位，舊 API 會回 422，所以 API 部署了 ADR-0020 第二片之後才可以開。API 要退回第二片之前，也要先關這個旗標。
6. 約每 3 秒再送一次，直到 `state` 是 `done`、`needs_approval`、`busy`、`refused`、`failed`，把 API 的 `text` 用 `send_activity`
   送進這段 Teams 對話。API 回 4xx 就回「暫時無法確認助理有沒有收到；請先到工作台查看，再決定要不要重傳。」不再送；5xx 或連線錯誤照常再試。
   `running` 回覆帶 `ahead` 時（這則排在另一段對話的回合後面，而那個回合在等主人；
   [ADR-0020 補充](../../docs/adr/0020-pending-card-notify.md#held-card)），馬上送出它的文字和卡片，再繼續輪詢；
   狀態行到此結束，這則自己的回覆之後另外送一則。送不出去只記 log（文字是 `FA_RELAY_AHEAD_FAILED`），不影響這則的回覆。
   測試在 `tests/fa_teams_relay/test_teams_relay_ahead.py`。
   最終回覆帶 `confirm` 時，**送出成功後**打 `POST {BEHAVIOR_API_URL}/teams-relay/v1/acks`（`chat_id`、`user_oid`、
   `request_ids`＝`confirm`，最多等 5 秒）；送出失敗就不 ack，那些回覆留著給下一則。
7. 等待上限 280 秒。E1 量到 relay session 在呼叫端關掉請求（約 25 秒）後約 317 秒停，回覆最晚要在收到訊息後約 342 秒內送出；
   Neal 2026-12-02 接受約 280 秒。超過時曾收到 2xx `running` 就回 API 最後一次給的 `running` 文字（新版 API：「助理還在做；做完後，
   回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。」；排在等主人的回合後面時是「這則還沒開始做…」），一次 2xx 都沒有就回「暫時無法確認…」，不自動重送。回合本身照常跑完。
8. 每則訊息印一行 `FA_RELAY_TIMING activity=<sha256(activity.id) 前 12 碼> received_ms=… first_feedback_ms=… api_final_ms=… sent_ms=…
   attachments=…`（epoch 毫秒；送不出的欄位是 `-`），給效能驗收用。同一行也寫進 logging：App Insights 只收 logging、不收 stdout，
   查 `traces | where cloud_RoleName == "<relay agent 名稱>" and message startswith "FA_RELAY_TIMING"`（記得加 `--offset`）。relay 不知道自己的 oid，所以記 activity 的雜湊，不記 `tr-` RID。

**回覆裡的圖片（[ADR-0021](../../docs/adr/0021-teams-reply-images.md)）。** relay 沒有自己的旗標：API 開了
`FA_TEAMS_RELAY_IMAGES=1`，`/turns`、`/decisions` 與 `/answers`（只有主人自己回合的提問）的 `done` 回覆才會帶 `images`（依序的 `{"version_id"（32 位小寫 hex）, "media_type": "image/png",
"byte_length"}`）與選填的 `workbench_url`（`https://`）；舊 API 不帶，relay 就只送文字。`/resets` 的回覆帶了不理。`/decisions` 與 `/answers` 的每張圖多帶 `request_id`（被核准或被回答的那個回合），取圖時原樣放進 `/images` 的 body，API 就讀那個回合；typed 命令、兩種按鈕的回覆都送圖，按鈕決定被多個按下共用時，圖只跟第一個按下送一次。
`images` 形狀不對時記 `FA_RELAY_IMAGES_INVALID`（不記內容），當作沒有圖片。文字照原本的流程送出、ack 完之後才處理圖片，
文字送不出就不送圖片；圖片的任何失敗都不影響文字與 ack。只有個人聊天送圖片：前 4 張依序打
`POST {BEHAVIOR_API_URL}/teams-relay/v1/images`（body 是這則訊息的 `activity_id`、`chat_id`、`user_oid` 加 `version_id`（`/decisions` 與 `/answers` 的圖再加 `request_id`），
同一個 token，每張最多 10 秒，整段最多 45 秒），解出的位元組數要等於 `byte_length`。PNG 的 base64 不超過 200,000 bytes、長寬都不超過 1024 px
就原樣送；否則用 Pillow 轉成白底 JPEG，最長邊縮到 1024（再試 800、640），品質 85、70，直到 base64 不超過 200,000 bytes；
寬乘高超過 1,600 萬像素的先從檔頭拒絕，不解碼。每張圖自己一則訊息（`image/png` 或 `image/jpeg` 的 data URI 附件），送一次，因為 Teams
單則 activity 的大小上限沒驗過。有任何一張沒送到（超過 4 張、抓不到、縮不下、Teams 拒收、逾時），或在群組、頻道（不抓圖），
最後補一行「這則回覆有 N 張圖片，請到工作台查看。」（N 是回覆裡的全部張數；有 `workbench_url` 時是「…請到工作台查看：<網址>」）。
每則記一行 `FA_RELAY_IMAGES count=… sent=… resized=… failed=…`（不含 ID 或內容）。需要 Pillow（`requirements.txt`，沒有相依套件）。
stage 2026-12-05 在個人聊天送出一張縮過的圖，主人看得到（[ADR-0021 紀錄](../../docs/adr/0021-teams-reply-images.md#deploy-1205)）；單則多大會被拒、多張、桌面版與手機版的顯示都還沒看過。離線測試在 `tests/fa_teams_relay/test_teams_relay_images.py`。

**一張卡（ADR-0020 補充 [`one-card`](../../docs/adr/0020-pending-card-notify.md#one-card)，2026-12-25；離線測試，還沒在 Teams 看過）。** 提問和批准各只出一張卡，訊息只說卡片沒說的。個人聊天的請求帶
`X-FA-Relay-One-Card: 1`，API 就把卡片會說的從 `text` 拿掉，所以 `text` 可以是空字串；空的就不送文字訊息，只送卡片，有 `confirm` 時照樣 ack。
`text` 有字時（先前的回覆、工作環境通知）先送它，再送卡片。`text` 是空的、卡片的格式又不對時，送「助理在等你處理，但這裡顯示不出來，請到工作台處理。」。
舊 API 不認得這個標頭，`text` 照舊有整段內容，relay 照舊先送文字、再送卡片。測試在 `tests/fa_teams_relay/test_teams_relay_one_card.py`。

**自己回合的批准按鈕（ADR-0020 補充）。** relay 沒有自己的旗標：API 沒設 `FA_TEAMS_RELAY_APPROVAL_BUTTONS=0`（2026-12-08 起預設開）時，
`needs_approval` 回覆才會帶 `approvals`（`[{"code": "六位數字", "summary": "…", "step"?}]`）；舊 API 不帶，relay 就只送文字。只有個人聊天
（會帶 `X-FA-Relay-Ack` 的聊天）理會它，文字（有的話）照原本流程送出、ack 完之後才送卡片，每張卡一則：
- **有 `step`（Neal 2026-12-24）**：認得 `X-FA-Relay-Steps: 1` 的 API 會把要執行的動作放在 `step`（欄位和下面 card_notice 的卡一樣，
  少了 `code` 與 `minutes_left`；助理提議新排程時多一個 `schedule`），文字不再重複內容。每張都送，沒有張數上限：標題「助理想執行這個動作，等你批准」，接目的、原因、工具、目標、參數，
  按鈕是「允許」「拒絕」「顯示原始 JSON」；畫法和按下後留著內容都和下面的卡片通知相同。放不進 24,000 bytes 或 Teams 沒收下的那張，改送同樣內容的文字
  （一行一項；太長就把參數寫成一行 JSON；還是太長就留目的、原因、工具與目標，並寫「參數太長，這裡放不下，請到工作台看完整內容。」；最後一行「請按下面的「允許」或「拒絕」；按鈕沒出現時，請到工作台處理。」），後面跟一張小按鈕卡。
- **`step` 有 `schedule`**（助理提議新排程，白話的時間）：標題「助理想建立這個排程，等你批准」，接目的、原因、「排程：…」「內容：…」（`arguments` 的 `content`），不寫工具、目標、參數，因為主人要決定的是什麼時候做什麼；
  「顯示原始 JSON」照舊放真正的參數。文字也放不下時，內容那一行寫「內容太長，這裡放不下，請到工作台看完整內容。」。
- **沒有 `step`**（舊 API、步驟太大的那張）：前 3 張（`MAX_APPROVAL_CARDS`）各送一則小卡，內容「這一步需要你批准（…）（代碼 …）。」與「允許」「拒絕」，代碼用來對應它前面的文字；
  超過 3 張時，文字會列出每張的打字指令。小卡沒送出的，補一則文字「批准（…）的按鈕卡可能沒送到，請到工作台處理。」。

兩種卡都用同一個 `FA_TEAMS_RELAY_BUTTON_MODE`。群組與頻道只送文字。`approvals` 形狀不對記 `FA_RELAY_APPROVALS_INVALID`，當作沒有。卡片最多等 15 秒；沒送出的改送文字，文字和回覆一樣不限時，它後面的小按鈕卡也最多等 15 秒。
送失敗只記 `FA_RELAY_APPROVAL_CARD_FAILED`（補的文字失敗記 `FA_RELAY_APPROVAL_TYPED_FAILED`），不影響回覆文字與 ack；每則記一行 `FA_RELAY_APPROVAL_CARDS count=… sent=…`。文字送不出就不送卡片。
按下去走既有的按鈕流程（`/decisions`，body 和打字完全相同）；`Action.Execute` 按下後的 follow-up 送出回覆文字時，
回覆若又在等新的批准卡，也照樣跟著送那張卡。新卡接在回覆文字後面送，不等被按的批准卡寫成已允許／已拒絕，因為 Teams 忙線時卡片更新可能要等幾十秒（按下的是提問時先等它最多 8 秒，見上面的 `card_text`）；同一張卡在決定進行中又被按
（連按，或 `Action.Execute` 和它的 `Action.Submit` 備援）共用一次決定，新卡只由第一下送一次。

**停用排程的勾選卡（Neal 2026-12-24；只有離線測試，沒在 Teams 看過）。** 主人在個人聊天傳「停用排程」或「停用所有排程」時，API 的 `done` 回覆多帶
`routines`（`{"ticked": bool, "items": [{"key": "<排程 ID>:<版本 ID>", "title"}]}`，1～20 項）；舊 API 不帶，群組與頻道不理會，形狀不對記
`FA_RELAY_ROUTINES_INVALID`，都只送文字。文字送出後另送一則 Adaptive Card：一個多選 `Input.ChoiceSet`（`fa_routines`，每份排程一個核取方塊，
`ticked` 時預先全勾，必填；標題插入零寬空格，讓長網址能換行、`[文字](網址)` 不會變成連結）、一行淡色小字說明停用後不能直接恢復，
與一個按鈕「停用勾選的排程」（資料只有 `{"fa_stop": "1"}`，verb `fa_stop`，同樣照 `FA_TEAMS_RELAY_BUTTON_MODE`）。
卡片送失敗只記 `FA_RELAY_ROUTINES_CARD_FAILED`；文字已寫明卡片沒出現時到工作台處理，不叫人輸入代碼。
按下只收個人聊天。沒勾任何一項回「請至少勾選一份排程。」、不呼叫 API，卡片不變；格式不對當沒按。合格就開始輪詢
`POST /teams-relay/v1/routines`，同時把卡片換成「正在停用勾選的排程…」；body 是 `activity_id`、`chat_id`、`user_oid`、（個人聊天的）`reference`、`routines`（勾選的 key，照 Teams 送來的順序、去掉重複）。
**一張卡只收一次送出：** 按下 `Action.Execute` 後，Teams 會把卡片上的勾選重設回送出時的樣子（[Microsoft Q&A](https://learn.microsoft.com/en-us/answers/questions/1658517/discrepancies-between-using-action-submit-and-acti)，2026-12-24 查閱）；
`Action.Submit` 送出後也可能清掉輸入、按鈕還能再按（[Microsoft Copilot Studio 團隊的文章](https://microsoft.github.io/mcscatblog/posts/disable-adaptive-cards-after-submission/)，沒有寫是哪個用戶端）。
預先全勾的卡可能因此又變回全勾，再按一次就會連主人剛取消勾選的也停掉。所以處理中又按共用第一次的結果（`Action.Execute` 先回「助理正在處理這則訊息。」），之後再按看到同一段結果，不管這次勾了什麼都不再呼叫 API；
這記在 relay 的記憶體（`Board`，和批准卡相同），重啟後不記得。
**結果直接寫在按下的那張卡上，不另外送訊息（Neal 2026-12-24）：** 卡片換成 API 的結果文字，一行一段，以「：」結尾的標題加粗並和上一段分開，開頭加記號：`card: "stopped"` 是「✅ 」，`unstopped` 或沒有 `card`（排程全部讀不到）是「⚠️ 」。
API 沒有給結果（連不上、4xx、等到上限；relay 內部失敗另記 `FA_RELAY_STOP_FAILED`）時寫「⚠️ 無法確認有沒有停用。傳「停用排程」可以看還有哪些生效中。」。
沒有卡片可以更新，或 Teams 沒收下更新，才把同一段文字當訊息送出，再試寫一次卡片。`Action.Execute` 照樣等 invoke 的回應落定才寫卡，15 秒後再寫一次；`Action.Submit` 的按下不開串流，因為沒有訊息會替它收尾。
結果卡沒有核取方塊，要再停用就再傳一次「停用排程」。API 拒絕（不是主人）時照送文字，卡片停在「正在停用…」那句。

**告警結果的舊建議卡（ADR-0028 第 2 步刪除）。** API 不再送 `kind: suggestions`；relay 也不再認這種 body（回 422）。已經在主人聊天裡的舊建議卡，
按下時照舊輪詢 `POST /teams-relay/v1/suggestions`（按下的格式與個人聊天限制不變），API 一律回固定的 `failed` 文字：這張卡已停用、修復改由批准卡處理；
不帶 `card`，卡片原樣保留，不開任何回合。新 relay 若早於 API 上線，舊 API 送來的建議卡只會讓 relay 記一筆 422、不送卡，告警結果本身照送。

**告警回合的提問卡（Neal 2026-12-06）。** relay 沒有自己的旗標：告警或排程回合呼叫 `ask_user` 時，API 送一則
`{"kind": "question", "reference", "notice"（`qn-`＋40 位小寫十六進位）, "question"（1～2,000 字）, "choices"（0～10 項，每項 1～200 字）,
"allow_freeform", "minutes_left"（1～60，選填）}`；沒有 `minutes_left` 時沒有回合在等，卡上不寫期限和「也可以直接打字」；`choices` 空而 `allow_freeform` 是 false 回 422。relay 送成一則 Adaptive Card（`execute` 模式 1.5，`submit` 模式 1.4，`submit` 模式同樣資料改用 `Action.Submit`）：
標題「助理有問題要問你，請在約 m 分鐘內回答」（粗體）、問題（API 在前面寫明是哪則告警、哪個排程或你允許的那一步；最多 20 行，其餘接在最後一行；每行照 `visible()` 轉寫；成對的 `**` 畫成粗體、行內程式碼用等寬字，記號不顯示，其他 Markdown 照原文）、每個選項一個按鈕
（verb `fa_answer`，送出的是 `{fa_answer: notice, pick: "k"}`，由 API 依編號對回存的選項），`allow_freeform` 時再加輸入框 `fa_answer_text`（必填，最多 2,000 字）與
「送出我的回答」（資料 `{fa_answer: notice, pick: "other"}`）；按鈕前面一行淡色字「沒回答的話，助理會先用手上的資料做完。」。
按鈕可能看不到或看不全時（`numbered`，標準見 [ADR-0020 補充](../../docs/adr/0020-pending-card-notify.md#one-card)），才在卡片上逐項列出「1. …」並讓按鈕帶編號；其他時候選項只在按鈕上。API 有同一條規則，決定打編號算不算回答。
按鈕資料另有 `fa_shown`（問題、選項、`allow_freeform`、分鐘數），只用來在按下後把問題留在卡片上，不送給 API，格式不對就當沒有。
按下只收個人聊天、格式不對就當沒按（回「這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。」、不呼叫 API）、同一張卡在送出中又被按就共用一次，
合格就輪詢 `POST /teams-relay/v1/answers`，body 是 `activity_id`、`chat_id`、`user_oid`、（個人聊天的）`reference`、`notice`、`pick`，以及「送出我的回答」時的 `text`（去頭尾空白）。
告警和排程回合的回覆只有文字，不帶圖片或批准卡；`card` 是 `answered`、`handled` 或 `expired` 時卡片拿掉按鈕，API 都帶 `card_only`，所以寫的是 API 的說明（例如「✅ 已送出你的回答：「…」，助理會接著做。」），
不另外送訊息；舊 API 沒帶時寫「✅ 已送出你的回答。」「已處理過」「已過期」，訊息照送。其他結果把原本的卡（含按鈕）放回去。
`fa_shown` 讓卡片超過 24,000 bytes（UTF-16）時就不帶：問題 2,000 字加 10 個 200 字選項也放得進一張卡，只是按下後的卡片只剩結果。粗體和程式碼很多、還是放不下時，就不分樣式。
主人沒按鈕、直接在個人聊天打選項文字或畫面上的編號（dev 2026-12-07）時，relay 照一般訊息送 `/turns`，不用改。API 會把它寫成這張卡的回答，回「✅ 已送出你的回答：「…」。」（`done`，不帶 `card`），所以卡片本身不會改成已送出。

**主人自己回合的提問按鈕（2026-12-25）。** 個人聊天的 `needs_approval` 回覆帶 `question`（`{"notice"（同上）, "choices"（1～10 項，每項 1～200 字）, "question"?, "allow_freeform"?, "text"?}`）時，
relay 送一張卡，畫法和上面的提問卡相同（`question_card`）：標題「助理有問題要問你」、問題、可以自己回答時一行淡色字「也可以直接打字回答。」、每個選項一個按鈕，沒有輸入框。
卡片放不進 24,000 bytes 或 Teams 15 秒內沒收下時，改送 `text`（同一題寫成文字，不限時），再送一則只有選項按鈕的卡（「按一下就會送出你的回答：」）。舊 API 不帶 `question` 裡的後三個欄位，整題在回覆的 `text`，relay 就只送這張按鈕卡。
按下後卡片先寫「正在送出你的回答：「…」…」（沒有按鈕），也輪詢 `/answers`，但這則回覆會接著帶那個回合的後續：回合還在跑，卡片就先改成「✅ 已送出你的回答：「…」。」；之後的結果、截圖、下一題的按鈕和批准卡，都照 `/turns` 的回覆處理。
`question` 格式不對就不送卡，記 `FA_RELAY_QUESTION_INVALID`；卡片送出記 `FA_RELAY_QUESTION_CARD count=… whole=是不是整題都在卡上`，Teams 沒收下記 `FA_RELAY_QUESTION_CARD_FAILED`。

**主動送訊（ADR-0020 第三片，`/invocations`）。** 沒設 `FA_TEAMS_RELAY_NOTIFY_CALLER` 時不掛 handler，`/invocations` 照舊回 501。
設了以後：
1. 呼叫者的 `get_request_context().user_id`（平台的 `x-agent-user-id`）要和旗標值完全相同，否則回 403、不送，記一行
   `FA_RELAY_NOTIFY_REFUSED caller=<sha256(user_id) 前 12 碼>`。旗標值預定是 API managed identity 的 principal oid；
   **平台對 managed identity 呼叫者放進 `user_id` 的值在 dev 還沒讀過（N8）**，所以 dev 第一次呼叫要比對這行的雜湊，
   確認是 oid 再開。
2. body 只收五種形狀（提問卡見上面），多一個欄位、少一個必填欄位、型別不對（數字不收字串）都回 422、不送。`subject`、`explanation`、`steps` 是 2026-12-24 加的，API 從舊 relay 收到 422 時會改送沒有這些欄位的寫法：
   - `{"kind": "card_notice", "reference", "cards", "more", "workbench_url"?}`：`cards` 最多 5 張，每張
     `{"code"（6 位數字）, "tool", "target", "arguments"（JSON 物件）, "minutes_left"（分鐘數）, "subject"?, "explanation"?}`；`more` 是這則訊息放不下、
     要到工作台看的張數。`cards` 空而 `more` 是 0 也回 422。`workbench_url` 只收 `https://`。
     `subject` 是 API 從參數認出的資源，例如「vm-fa-demo2（rg-fa-demo-dev）」；`explanation` 是助理自己寫的 `{"purpose"（1～200 字）, "reason"（1～600 字）}`，不能全是空白。
   - `{"kind": "result", "reference", "text", "steps"?, "workbench_url"?}`：API 組好的回合結果，沒有 `steps` 時和回覆用一樣的格式送出。`steps` 是告警結案才有的「做過的動作」（至少一個），
     每個是上面那張卡的欄位去掉 `code` 與 `minutes_left`，加上選填的 `uncertain`（不確定有沒有執行）；這種結果送成一張卡，見第 3 點最後。回覆與結果裡，粗體標記內側是標點、外側緊接文字或「¥」這類非 ASCII 符號時
     （`**9:10（台北時間）**整理`），Markdown 不會把 `**` 當粗體；relay 在外側補一個髮絲空格（U+200A）讓它生效。程式碼（圍欄與
     反引號內）、可能是算式的 `**`（兩側都是 ASCII，或整行對不成對），以及列出批准卡的回覆（要照原樣顯示會執行什麼）都不動。
     網址後面緊接中文標點時，relay 用角括號包住網址（`<https://…>，`）：Teams 會把沒包的網址一路連到下一個空格，標點和後面的字都算進連結（dev 2026-12-27 實測，加 U+200A 或 U+200B 也擋不住；官方文件沒有寫自動連結在哪裡結束）。程式碼、已經是 `[文字](網址)` 或 `<…>` 的，和列出批准卡的回覆都不動；網址裡的中文字和其他符號（`/wiki/哈利·波特`）留在連結裡；網址本身含中文標點（`/wiki/紅樓夢（小說）`）時會斷在標點前。
   - `{"kind": "card_update", "reference", "message", "code", "state", "text"?, "tool", "target", "arguments", "subject"?, "explanation"?}`（2026-12-26）：
     card_notice 送出的一張卡在別處決定或過期了，把 Teams 訊息 `message` 換成結果、沒有按鈕；`state` 是 `allowed`、`denied`、`handled` 或 `expired`，`text` 是卡片開頭要寫的話，沒有時用該狀態固定的那一行。
     內容放不下時只留工具名。照決定後的卡片更新重試，整次最多 60 秒；Teams 收下回 `sent`，否則回 `failed`，由 API 再叫。記 `FA_RELAY_CARD_WRITE phase=elsewhere`。
   - `{"kind": "question_update", "reference", "message", "question", "state", "text"}`（2026-12-27）：同上，換的是提問卡；`state` 是 `answered` 或 `expired`，卡片寫 `text`，下面是問題。
   - `reference` 是第二片送給 API 的形狀，一個欄位都不能多：
     `{"serviceUrl", "bot": {"id"}, "conversation": {"id", "tenantId", "conversationType": "personal"}}`。relay 補上
     `channelId: "msteams"`，組成 SDK 的 conversation reference。
3. card_notice 每張卡各送一則 Adaptive Card，重點、內容和按鈕都在同一張（Neal 2026-12-24）：第一行「助理想執行 1 個動作，等你批准（台北時間 MM-DD HH:MM 前有效）」
   （多張時寫「助理想執行 N 個動作，等你批准：第 k 個（台北時間 MM-DD HH:MM 前有效）」，也是訊息的 `summary`）、目的、原因、工具、目標、參數，以及「允許」「拒絕」「顯示原始 JSON」；有工作台網址時多一個「到工作台」按鈕，
   沒有時最後一行寫「也可以到工作台處理。」。所有放工具參數的訊息（這裡、上面自己回合的卡、下面的結案卡）共用 `Shown`、`step_lines`、`argument_rows`，不各寫一份。
   - 目的與原因照助理寫的顯示（換行收成空格）；沒有 `explanation` 時寫「助理沒有寫這個動作的目的和原因。」，按下後的卡（已允許、已拒絕、已處理過、已過期）就不提。
   - 「目標」先寫 `subject`，再寫 `target`；`target` 只是重複工具名（`<server>/<server>-<tool>`）時不寫，兩個都沒有就沒有這一行。完整資源 ID 仍在參數裡。
   - 參數攤平成一行一項，每一項都直接看得到：名稱是完整路徑（`scope.type`、`b[0].name`），因為上層的鍵會改變意思；只有包住全部參數的外層鍵改寫在標題一次（「參數（request）」）。空的清單與物件也列。字串原樣顯示（連續空格也保留），會和其他值混淆的才加引號（`"5"`、`""`）。
     有換行的字串（多行指令）一行一行顯示：名稱自己一行，值的每一行前面加「│ 」（`labelled`），值裡寫的「目標：…」就不會被當成卡片的欄位。
     規則不分工具。`arguments` 的完整 JSON 放在 `Action.ShowCard` 裡，點「顯示原始 JSON」才展開。
   - 按鈕資料多一個 `fa_shown`（工具、目標、參數 JSON，有的話再加 `subject`、目的、原因、`schedule`），只用來在按下後把內容留在卡片上，不參與決定、不送給 API；格式不對就當沒有。內容已經用文字送出的小按鈕卡只帶一個名稱（`subject`）。`Action.Submit` 備援不帶它，那種按下後的卡片只剩狀態。
   - `more` 大於 0 時，最後一張卡多一行「另外 K 步放不進這則訊息，請到工作台處理。」。
   - 卡片 JSON 以 UTF-16 計超過 24,000 bytes（沒有目的與原因時，實測參數約 2,000 個英文字以上、或約 45 項以上；多行的值每行約算一項，每行 60 個英文字約 29 行），或 Teams 沒收下的卡，改送下面的文字加小按鈕卡，內容一樣完整。
     全部的卡都由卡片或文字送到才回 `sent`；整張卡這一段最多用掉 60 秒的三分之二，留時間給文字。部分送到、其餘失敗時回 `failed`，API 之後重試會讓主人多收到一次已送到的卡；同一個代碼只能決定一次。在回 `sent` 之前，已送到的卡按了也不會生效（API 只認 `sent` 的通知），可以到工作台處理。
   - 桌面版與手機版的畫面 dev 還沒看過。

   文字形式由 relay 用固定模板組（`main.py` 的 `NOTICE_*`），不收呼叫者給的整段文字，內容和卡片一樣，也是參數一行一項；超過 24,000 bytes 時才把參數寫成一行 JSON，API 算大小用的就是這個最短的寫法。以下是它的模板。
   段落之間空一行：開頭「助理有 N 步在等你批准。」（N＝張數＋`more`）；每張
   「k. 目的：…／原因：…／工具：…／目標：…／參數：<arguments 的 JSON，非 ASCII 原樣>／台北時間 MM-DD HH:MM 前有效。請按下面的「允許」或「拒絕」；按鈕沒出現時，請到工作台處理。」
   （斜線處是換行；沒有 `explanation` 時前兩行換成「助理沒有寫…」）；`more` 大於 0 時「另外 K 步放不進這則訊息，請到工作台處理。」；最後「也可以到工作台處理：<網址>」，沒有網址就
   「也可以到工作台處理。」。目的、原因、工具名、目標與參數裡的控制字元與格式字元（換行、bidi 覆寫等，Unicode 類別 Cc、Cf）寫成
   `\uXXXX`，模型給的值就假造不出一行、也改不了顯示順序；API 算大小時也要照這樣換。這則訊息用 `textFormat: xml` 送：文字先做 HTML 跳脫，換行寫成 `<br/>`，連續空格保留，所以參數不會被當成 Markdown 或 HTML 改掉
   （原本用 `plain`，dev 2026-12-24 看到 Teams 把換行全部收掉；`xml` 的畫面 dev 還沒看過）。加上標記後超過 24,000 bytes 就改送原本的 `plain` 文字，內容一樣完整。
   組好的（`plain`）文字以 UTF-16 計超過 24,000 bytes 回 422、不送。
   文字之後，文字裡的每張卡另送一則小的按鈕卡（`execute` 模式 1.5，`submit` 模式 1.4）：「k. 工具：…（台北時間 MM-DD HH:MM 前有效）」
   與「允許」「拒絕」兩個按鈕，放得下時再加「顯示原始 JSON」，資料 `{"fa_choice": "allow_once"|"deny", "code": "代碼"}`。`FA_TEAMS_RELAY_BUTTON_MODE`
   決定按鈕種類：`execute`（預設，`Action.Execute`，verb `fa_decide`）或 `submit`（舊的 `Action.Submit`）；其他值啟動失敗。
   Universal Actions 需要卡片 1.5；`execute` 模式每個按鈕帶 `fallback`：同標題、同資料的 `Action.Submit`，不支援的舊用戶端按下去就是一則訊息。
   有按鈕的批准卡和提問卡都帶 `fallbackText`「這張卡在這裡顯示不出來，請到工作台處理。」，畫不出這個版本的用戶端會顯示它。
   兩種按下都收，所以切換前送出的卡片照樣能按。每張卡自己一則訊息，因為更新被按的卡會換掉整則訊息，文字與別張卡才不受影響。工具名一樣經過
   `\uXXXX` 轉寫，而且放在 `TextRun`（不渲染 Markdown）。卡片 JSON 以 UTF-16 計超過 24,000 bytes 的那張不送
   （`FA_RELAY_NOTIFY_BUTTONS_DROPPED`），文字照送，主人照文字寫的到工作台處理。

   帶 `steps` 的結果（告警結案）送成一張卡：`text` 的各段（第一段和最後一段粗體；最後一段是下面動作的標題，例如「處置」），接每個動作的目的、原因、工具、目標、參數，按鈕是「顯示原始 JSON」和「到工作台」。只有一個動作時沒有小標；多個時各有「第 k 個動作」，
   `uncertain` 的寫「第 k 個動作（不確定有沒有執行）」。助理沒寫目的和原因就不提。放不下或 Teams 拒收時改送同樣內容的文字，再放不下就只留工具與目標，並寫「參數太長，這裡放不下，請到工作台看完整內容。」。
   卡片送出去但不知道有沒有到（沒有 Teams 的狀態碼、逾時）時不補文字，回 `failed` 讓 API 的租約決定要不要重送，免得主人收到兩則；批准卡則照樣補文字，因為主人沒看到的卡只會過期。
4. 用 `host.adapter.continue_conversation(<relay app id>, reference 的 continuation activity, …)` 送一則一般訊息（E2 探針的寫法），
   不用串流：官方寫串流不支援主動送訊。文字送出後才送按鈕卡片；按鈕卡片送失敗不影響結果（文字已送就回 `sent`）。送出的錯誤在 callback 裡接住，再從 `continue_conversation` 外丟出：主動送訊也走 SDK 的
   `on_turn_error`，預設會把「Exception caught : …」送進同一段聊天、而且正常返回，沒接住的話送失敗也會被當成送出。
5. Teams 回 429、412、502、504 時在同一次請求內再試，最多 3 次，間隔 0.25、0.5、1 秒各乘 1～2 倍的隨機抖動（合計最多 3.5 秒）。整次送出（含重試與按鈕卡片）最多 60 秒，文字沒送出就回 `failed`；文字送出後，按鈕卡片另有最多 15 秒（不超過 60 秒上限），遇到 `blocked` 就停，到期或失敗仍回 `sent`，所以不會和 API 120 秒租約後的下一次喚醒重疊；API 呼叫 relay 的逾時要大於 60 秒。Teams 已收下訊息、之後 SDK 關連線才出錯時仍回 `sent`，避免 API 重送。
   回 403 而且錯誤 body 的 `code` 或 `subCode`（頂層或 `error` 底下）是 `MessageWritesBlocked` 或 `ForbiddenOperationException`
   時回 `{"state": "blocked"}`，不重試；Teams 實際把它放在哪個欄位 dev 還沒看過（N6）。送出成功回 `{"state": "sent"}`，card_notice 和 question 另附 `messages`（每張卡有按鈕的那則 Teams 訊息 ID，依 `cards` 的順序，沒有就是 null；全都沒有時不附這個欄位）；其他錯誤
   （含其他 403、重試用完、token 或網路錯誤）回 `{"state": "failed"}`，由 API 的 120 秒租約決定要不要再叫一次。
6. 送出的呼叫記一行 `FA_RELAY_NOTIFY kind=… state=… attempts=… status=… buttons=送出/要送`（Teams 的 HTTP 狀態碼，成功或沒有狀態碼時是 `-`；
   `buttons` 是文字形式的按鈕卡片數），最後的 `whole=` 是整張送到的卡數；
   422 記 `FA_RELAY_NOTIFY_INVALID reason=body|too_long`。不記訊息文字、參數、代碼，也不記驗證錯誤的內容（pydantic 的錯誤會引用 body）。

**環境變數。** `BEHAVIOR_API_URL`（FA API 的 HTTPS origin）、`BEHAVIOR_API_AUDIENCE`、`AZURE_CLIENT_ID`（可省略）、
`FA_TEAMS_RELAY_SEND_REFERENCE`（只收沒設、`0`、`1`，其他值起不來；預設關）、`FA_TEAMS_RELAY_NOTIFY_CALLER`（可呼叫
`/invocations` 的唯一身分；沒設或空白就不收，預設關）。
API 端要設 `FA_TEAMS_RELAY_ENABLED=1` 和 `FA_TEAMS_RELAY_AGENTS`（見
[Shared Context README](../fa-shared-context-poc/README.md#teams-relay)）。
用 `azd` 裝的環境設 [`FA_ENABLE_TEAMS=1`](../../deploy/azd/README.md#teams)，部署時會自動建 relay、發布到 Teams 並設好兩端的變數（`public` 和 `private` 的全新環境各跑過一次）。

**Verified against（動作的統一顯示，2026-12-24）。** 程式基準：`origin/main` `2778a9fc` 加本 PR，併入 PR #1588 的 `e1558977` 後重跑。已讀 `main.py` 的 `Step`、`Shown`、`step_lines`、`step_text`、`card`、`result_card`、`Approval.apart`、
`CardNotice`、`Result`、`send_cards` 與 `on_invocation`。離線測試：`test_teams_relay_approval_buttons.py`、`test_teams_relay_notify.py`、`test_teams_relay_card_final.py`，加上 API 端釘住兩份模板的 `tests/shared_context/test_native_card_notice_send.py`。
未驗：Teams 桌面版與手機版的實際畫面、真的 Bot Connector（dev）。

**測試。** `tests/fa_teams_relay/test_teams_relay.py`：Starlette `TestClient` 把 Activity JSON 打進真的 ASGI app，FA API 是
`httpx.MockTransport` 假 server，Bot Connector 換成記錄送出內容的假接點（adapter 的 `send_activities`），時鐘與 sleep 可注入。
`tests/fa_teams_relay/test_teams_relay_notify.py`：同一個 ASGI app 的 `/invocations`，走 SDK 真的 `continue_conversation`；
只換掉 adapter 的 client factory（記下 continuation 與 app id）和 `send_activities`（記下送出內容，或丟 Bot Connector 的
`aiohttp.ClientResponseError`），sleep 可注入。
`tests/fa_teams_relay/test_teams_relay_card_update.py`：同一套，加上換掉 adapter 的 `update_activity`，看決定後的卡片改在哪一則、寫什麼。
要用 relay 的釘版套件加 pytest 跑；PR 改到 relay、這個資料夾或 `.github/workflows/teams-relay-tests.yml` 時，CI 會跑整個資料夾：

```powershell
py -3.12 -m venv C:\t\fa-teams-activity-venv
C:\t\fa-teams-activity-venv\Scripts\python.exe -m pip install --no-deps -r src\fa-teams-relay\requirements.txt
C:\t\fa-teams-activity-venv\Scripts\python.exe -m pip install pytest==9.0.2 pytest-timeout==2.4.0
C:\t\fa-teams-activity-venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests\fa_teams_relay
```
