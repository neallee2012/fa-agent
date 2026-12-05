# Teams 回覆帶圖片：回合交付的截圖以內嵌圖片送到個人聊天

狀態：**已決定方向，已部署到 stage（第 69 版＋relay v2），stage 一次實測通過，其餘待驗**（見[部署與實測紀錄](#deploy-1205)）｜提出日期：2026-12-05 +08｜起因是 Neal 2026-12-05 問「圖片不能也回覆到Teams嗎」。API 旗標 `FA_TEAMS_RELAY_IMAGES` 程式預設關，stage 第 69 版起已開。本文不授權部署、雲端寫入或 Teams 租戶寫入；stage 部署每次仍要 Neal 核准。

標示：[原始碼]＝讀了本 repo 的程式，基準見文末；[文件]＝Microsoft Learn 官方文件，2026-12-05 讀取，連結見「核對基準」；[推論]＝沒有直接證據的判斷；[未實測]＝照字面。標 [推論] 的數字要在 dev 探針（「待驗」）確認後才算數；[文件] 的上限也還沒在本 tenant 的 Teams 實測。

## 背景

- **stage 看到的情形。** 一個回合用 Playwright 截圖，再用 `deliver_image` 交付一張 `image/png`，334,777 bytes。Teams 收到的回覆寫「已附上…截圖」，但沒有圖。工作台看得到這張圖。
- **原因。** relay 只把 `RelayReply.text` 送進 Teams [原始碼，`src/fa-teams-relay/main.py` 的 `relay()`、`on_message`]。`RelayReply` 沒有圖片欄位 [原始碼，`shared_context/native_teams_relay.py`]。設計文件寫的是「v1 只收送文字」[`docs/teams-chat-design.md` 規則 8]。
- **圖片本身。** 只有 PNG，每張最多 512 KiB，一個回覆最多 4 張 [原始碼，`assistant_image_wire.py` 的 `png_bytes`、`MAX_TURN_IMAGES`]。Hosted 依對話存放，API 用 `NativeImagesRead` 列出、用 `NativeImageRead` 讀出一張；Hosted 會核對 RID 屬於那段對話 [原始碼，`native_images.py` 的 `_original`]。回條寫明只給 `the-original-conversation-human` 看 [原始碼，`native_image_wire.py`]。

## 考慮過的做法

| 做法 | Teams 端需要什麼 | 判斷 |
|---|---|---|
| A. 內嵌圖片：附件的 `contentUrl` 放 `data:image/...;base64,...` | 不用新權限、不用新的 Teams API；relay 照舊用 `send_activity` | **採用**，限個人聊天，加大小上限 |
| B. 附件的 `contentUrl` 放可下載的網址 | Teams 用戶端要能直接抓那個網址。FA API 要 Entra token，Teams 用戶端拿不到，所以只能是公開或 SAS 網址 | **不採用**：拿到連結的人（轉傳、連結預覽、紀錄）不經 Team 主人核對就能看圖，違反界線 4「不增加匿名 fallback」 |
| C. 檔案同意卡（file consent），或用 Graph 上傳到使用者的 OneDrive | Teams app manifest 要開 `supportsFiles`，每個檔案使用者要按一次同意；或 API／relay 要新的 Graph 檔案權限 | **這一版不採用**：新權限、新 manifest、每張多一次點擊。若 A 的畫質不夠，再另開 ADR |
| D. Adaptive Card 的 `Image` 放 data URI | 同 A，但整張卡受 Teams 卡片大小限制 | **不採用**：repo 目前對一則 Teams 訊息的保守上限是 28 KB（`REPLY_UTF16_BYTES` 的註解），一張截圖放不進去 |

A 的上限，官方文件寫的是：bot 送內嵌圖片可以用圖片 MIME 型別加 HTTPS 網址或 base64 data URI，不需要 Graph 權限或使用者登入；圖片最大 1024×1024 px、1 MB，格式 PNG、JPEG 或非動畫 GIF；超出範圍時送出 API 可能照收，但 Teams 用戶端不顯示，SDK 也不檢查 [文件，Send and receive inline images]。bot 訊息本身的上限約 100 KB（以 UTF-16 計，建議 80 KB 內），**不含 base64 圖片**；超過時回 413 `MessageSizeTooBig` [文件，Conversations with an Agent／Format agent messages]。所以圖片大小看的是 1 MB 與 1024×1024，不是 100 KB；下面的預算仍取保守值，要 dev 探針確認。

## 決策

### 1. 資料怎麼流

1. API 回 `/teams-relay/v1/turns` 的最終 `done` 回覆時，如果這則訊息自己的回合（`tr-` RID）已完成、而且交付了圖片，回覆多帶 `images`：每張的 `version_id`、`media_type`、`byte_length`，照交付順序。設了 `FA_WORKBENCH_URL` 時也帶 `workbench_url`。這兩個欄位只在 `FA_TEAMS_RELAY_IMAGES=1` 時出現 [原始碼，本次修改]。
2. relay 先照舊送出文字回覆，並照舊 ack `confirm`。文字的時間和內容都不受圖片影響。
3. 之後，relay 在個人聊天裡逐張向 `POST /teams-relay/v1/images` 取圖，用自己的身分，body 是那則訊息的 `activity_id`、`chat_id`、`user_oid` 加 `version_id`。
4. 每張圖單獨一則訊息送出，附件型別 `image/png` 或 `image/jpeg`，`contentUrl` 是 data URI。
5. 只要有一張沒送到（取圖失敗、壓不進預算、Teams 拒收、不是個人聊天），relay 在最後補一行：「這則回覆有 N 張圖片，請到工作台查看。」，有網址時是「這則回覆有 N 張圖片，請到工作台查看：網址」。N 是這則回覆的圖片總數，不是失敗的張數，讓主人知道工作台裡要找幾張。整則回覆只補這一行。

為什麼圖片不直接放在回覆的 JSON 裡：relay 每 3 秒輪詢一次，最多 94 次；最終回覆在重送和 catch-up 時也可能再讀一次。4 張圖的 base64 約 2.8 MB，放進每次最終回覆會讓文字路徑跟著變大、變慢。分開取圖時，文字路徑完全不變 [推論]。

為什麼每張圖單獨一則訊息：activity 的總大小上限沒有可靠數字。一則一張，每個 activity 最多只有一張圖的預算加上很小的外框；一張被拒也不影響其他張 [推論]。

### 2. 權限：只拿得到自己這段聊天、這則訊息的圖

`/teams-relay/v1/images` 和 `/turns` 用同一套檢查：token 必須是 `FA_TEAMS_RELAY_AGENTS` 裡的 app-only relay 身分，`user_oid` 必須等於這個 Agent 的 Team 主人。API 不收 body 裡的 RID 或 CID，而是用呼叫者自己的 relay oid、`chat_id`、`activity_id` 算出 `tr-` RID，和 `/turns` 送出回合時用的是同一個算法。所以：

- 別的 relay 算不出這個 RID；它的 oid 也對到它自己的 Agent。
- 同一個 relay 換一個 `chat_id`，算出來的是另一個 RID，讀不到這則訊息的回合。
- RID 存在但回合還沒完成時回 409；版本不在這個回覆的清單裡時，Hosted 回 `IMAGE_DELIVERY_NO_IMAGE`，relay 收到 404。API 對外只給依狀態碼的通用代碼（例如 403 `BEHAVIOR_ACCESS_DENIED`），原本的代碼只在 log；relay 只看是不是 200。
- 主人原本就能在工作台看這些圖。送進主人自己的個人聊天，沒有讓新的人看到 [推論]。

群組與頻道只送補充那一行，不送圖。官方文件寫群組與頻道也支援送內嵌圖片 [文件，Send and receive inline images]，不送的原因是可見範圍：群組裡有主人以外的人，而回條寫明圖片只給 `the-original-conversation-human` 看 [原始碼，`native_image_wire.py`]，送進群組前要另外決定。

### 3. 大小預算與縮圖（relay 端）

| 常數（`src/fa-teams-relay/main.py`） | 值 | 依據 |
|---|---|---|
| `IMAGE_BASE64_BYTES` | 200,000（每張 data URI 的 base64 長度，約 150 KB 圖檔） | [推論] 保守值，遠低於文件的 1 MB；未實測 |
| `IMAGE_MAX_SIDE` | 1024 px（最長邊，所以兩邊都 ≤ 1024） | [文件] 1024×1024 |
| `MAX_IMAGES` | 4 | [原始碼] 和 `MAX_TURN_IMAGES` 相同 |
| `IMAGE_FETCH_SECONDS` | 每張 10 秒 | [推論] |
| `IMAGES_SECONDS` | 整個圖片階段 45 秒 | [推論] relay 最多等 280 秒，280＋45＝325，仍在 E1 量到的約 342 秒內 |
| `IMAGE_MAX_PIXELS` | 1,600 萬像素 | [推論] 擋解壓縮炸彈：先讀尺寸再解碼，解成 RGBA 最多約 64 MB；1280×12,000 的整頁截圖仍在範圍內 |

PNG 本身已經在預算內、兩邊都不超過 1024 px 時原樣送出。其他情況用 Pillow 轉成 JPEG：先縮到最長邊 1024 px，透明處鋪白底，最長邊依序試 1024、800、640 px，每個尺寸試品質 85、70，第一個放得進預算的就送；都放不進就算這張失敗。stage 那張 334,777 bytes 的 PNG（base64 約 446,000）會走 JPEG 這條路 [推論]。

縮圖放在 relay，不放在 API：預算是 Teams 的限制，放在 Teams 的邊界。API 依界線 9 只做入口與轉送，也不用解碼模型產生的圖片。Pillow 是 relay 唯一新增的套件，固定 `pillow==13.0.0`，它沒有其他相依，`requirements.txt` 的 `--no-deps`＋`pip check` 完整閉包規則不變；cp312 manylinux wheel 已用 `uv pip compile --python-version 3.12 --python-platform x86_64-manylinux_2_28 --only-binary :all:` 確認存在。

### 4. 部署順序與退版

- relay 讀 API 回覆時只取它認得的欄位。舊 relay 遇到新 API 送的 `images`、`workbench_url` 會忽略，Teams 照舊只有文字 [原始碼，`relay()` 只讀 `state`、`text`、`confirm`、`card`、`not_dispatched`]。
- 新 relay 遇到舊 API，或 `FA_TEAMS_RELAY_IMAGES` 沒開的 API，回覆沒有 `images`，relay 不呼叫 `/images`，行為和現在一樣。
- 所以兩邊先部署哪一邊都可以，退版也一樣。開旗標前兩邊都要是新版，主人才看得到圖。
- 旗標關時，API 不裝 `/teams-relay/v1/images`，每個回覆的 JSON 和現在逐字相同。

## 這一版不做

- 先前回覆的 catch-up（附在下一則訊息前面的回覆）、ADR-0020 的背景結果通知（API 主動送出的那一則），都不帶圖。這些文字如果說「已附上截圖」，Teams 上仍然看不到圖，也沒有補充那一行。回合超過 relay 的 280 秒等待時，回覆會走 catch-up，所以也不帶圖。`/decisions` 的回覆原本也不帶圖，已由下面的「補充」改為帶圖。
- 群組與頻道不送圖（第 2 節）。
- 不做檔案同意卡或 OneDrive 上傳（做法 C）。

## 補充（2026-12-05）：核准決定的回覆也帶圖，按 request_id 讀圖

**起因。** Neal 2026-12-05 18:20–18:33 在 stage 重測：agent 要核准才能點擊（核准碼 278947），他核准後，回覆寫「已附上截圖」，但 Teams 沒有圖。根因 [原始碼＋stage log]：`deliver_image` 成功（446,526 B PNG、回條 OK），但那則回覆走 `/decisions`（API log `FA_TEAMS_RELAY_DECISION state=done`）。`/decisions` 的 API 不附 `images`，relay 對 `/decisions` 的回覆也一律忽略圖；而且 `/images` 用「這則 Teams 訊息的 `activity_id`」算 RID，核准那則訊息沒有自己的回合，算出來的 RID 讀不到圖。13:40 那次沒有核准，回覆走 `/turns`，所以有圖。

**決定（Neal 2026-12-05 18:42：「用 request_id 修圖片」）。**

1. API 在 `/decisions` 的最終 `done` 回覆（含背景卡的 `_inline` 結果）也帶 `images`，仍由 `FA_TEAMS_RELAY_IMAGES` 控制；旗標關時回覆逐字不變。這類回覆的每張圖多一個 `request_id`，是被核准的那個回合的 RID。`/turns` 回覆不帶 `request_id`，JSON 和原本逐字相同。
2. `/images` 的 body 多一個選填的 `request_id`。有帶時，API 讀那個回合，不用 `activity_id` 推 RID；沒帶時行為不變。
3. relay 接受 `/decisions` 回覆裡的圖（原本只收 `/turns`），取圖時把圖上的 `request_id` 原樣帶回。typed 命令、`Action.Submit` 按鈕（`on_message`）與 `Action.Execute` 按鈕（`follow_up`）三條路都送圖。
4. 不重送：同一個決定被多個按下共用時（`decide` 的 flight），文字每個按下各回一次（原本如此），圖片只跟第一個按下送一次。一則回覆的圖片只在文字送出後送一次；重試 `/images` 是同一批 `version_id`，Hosted 讀取是冪等的。已知的邊界：主人在沒開按鈕時對同一張卡再打一次「允許 代碼」，是另一則訊息，會依原本的設計再收到一次回合回覆，圖片跟著文字一起來；共用決定的第一個按下若被取消，後來加入的按下只有文字（文字照到，圖在工作台）。Execute 按鈕的圖片在 follow-up 的 300 秒上限之外、用自己的 45 秒上限送。

**讀取範圍變寬（要記下來的取捨）。** 本文第 2 節原本的保證是：API 不收 body 裡的 RID，只用呼叫者自己的 relay oid、`chat_id`、`activity_id` 算出 `tr-` RID，所以別的 relay 或別的 chat 讀不到這則訊息的回合。有了 `request_id`，RID 來自 body，核准那則訊息沒有自己的回合，沒有其他東西可以推出被核准的回合。所以範圍變成：同一位 owner 的這個 Agent 的任何已完成回合，只要知道 `request_id` 就能按 `version_id` 讀它的圖。為什麼可以接受：

- 沒有新增能看到圖的人。呼叫者仍必須是 `FA_TEAMS_RELAY_AGENTS` 裡的 app-only relay 身分，`user_oid` 仍必須等於這個 Agent 的 Team 主人（否則 403 `TEAMS_RELAY_NOT_OWNER`）；relay 對應的 Agent 由 relay oid 決定，不是 body。主人本來就能在工作台看同一批圖 [推論]。
- 讀取仍只在這個 Agent 的記錄裡：Hosted 只有自己的記錄（每個 Agent 一份），API 另外在讀完回合後比對 `agent_id`（不一致回 404 `NATIVE_RID_MISSING`），因為 RID 現在來自 body。
- 回合必須已完成（否則 409），`version_id` 必須在那個回合的清單裡（否則 404）。`request_id` 要符合 `ID_PATTERN`，否則 422，不會到 Hosted。
- 代價：同一個 Agent 的另一個 relay（同一位 owner）如果拿到 `request_id`，也能讀圖。`request_id` 只出現在 relay 收到的回覆裡，不在 Teams 上。這是 relay 本來就被信任代表 owner 的範圍，不是新的信任。若之後要收窄，可改成 API 記下「這則決定 → 這個回合」再驗證，這版不做（多一份要保持一致的狀態）。

告警結果的建議卡（[ADR-0020 補充](0020-pending-card-notify.md)）按下後走 `/suggestions`，那則按下的訊息同樣沒有自己的回合（回合 RID 由通知決定），所以用同一個機制：`/suggestions` 的 `done` 回覆每張圖帶那個回合的 `request_id`，relay 原樣帶回 `/images`；不另加欄位，讀取範圍與上面相同。圖片同樣只跟第一個按下送一次。

部署順序和退版：同本文第 4 節。舊 relay 遇到有 `request_id` 的 `/decisions` 回覆：不認得的欄位照舊只讀 `state`、`text`、`confirm`、`card` 等，圖被忽略。舊 API 不會在 `/decisions` 回覆帶圖，新 relay 不呼叫 `/images`。兩邊先後都可以；開旗標前兩邊都要是新版，核准後的回覆才看得到圖。

## 待驗（dev，各自要另外批准）

1. 個人聊天送一張約 150,000 base64 bytes 的 PNG，桌面版與手機版都看得到。
2. 預算 200,000 能過；再試 300,000、500,000、1,000,000，找出 Teams 或 Bot Connector 開始拒收的大小和錯誤碼，再決定要不要放寬 `IMAGE_BASE64_BYTES`。
3. 在同一個回合裡，串流的 final 之後再送圖片訊息，Teams 會收。
4. 1024 px 的 JPEG 截圖，文字讀得清楚。看不清楚時，考慮做法 C。
5. 群組聊天只出現補充那一行。

<a id="deploy-1205"></a>
## 部署與實測紀錄（2026-12-05，台北時間）

- **API**：第 69 版（#1425，13:14:47 合併，`53b24a0f`）在 stage API 開 `FA_TEAMS_RELAY_IMAGES=1`，`FA_WORKBENCH_URL` 指向 stage 工作台。部署細節見 [ADR-0020 的 stage 紀錄](0020-pending-card-notify.md#stage-1205)。
- **relay**：`fa-teams-relay-stage-a` 從 v1（image `cardfinal-0272aae3`，`sha256:e6584bbf…`）換成 v2（image tag `images-53b24a0`，由 `53b24a0f` 建，digest `sha256:688fd3cd…`，含 Pillow），13:37 建立並生效。定義除了 image 都和 v1 相同，selector 是 `@latest`，instance identity 與 Teams app 不變，不用重新發布。
- **第一次 stage 實測通過（只有一張圖、一個回合）**：Neal 13:40:37 在個人聊天傳訊息，回合 13:42:27 final；relay 13:42:29 記 `FA_RELAY_IMAGES count=1 sent=1 resized=1 failed=0`，Neal 在 Teams 看到那張地圖。14:38 第二次測試的截圖工具逾時，沒有產生圖片，所以沒有新的圖片證據。
- **還沒驗**：多張圖片、群組與頻道略過圖片（待驗第 5 項）、超過預算時的補充那一行、桌面版與手機版的顯示差異（第 1 項）、拒收的大小（第 2 項）與截圖文字清不清楚（第 4 項）。

## 核對基準

- 程式：`origin/main` `8a110429`，branch `feat/teams-images`。
- Microsoft 文件（2026-12-05 讀取）：https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/agents-inline-images 、https://learn.microsoft.com/en-us/microsoftteams/platform/bots/build-conversational-capability 、https://learn.microsoft.com/en-us/microsoftteams/platform/bots/how-to/format-your-bot-messages
