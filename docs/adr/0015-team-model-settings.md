# Team 模型設定：不經 release 就能啟用或停用 Foundry 上的模型

狀態：**第 1 階段（API）已實作並合併（#1331、#1332），dev 已用 API 身分列出部署（2026-11-29 回 200、7 個部署），stage 未驗；第 2 階段（工作台「模型」分頁與 bridge 轉送）已實作，離線測試通過，替身工作台走過同步、填事實啟用、停用與再啟用（2026-11-30），stage 未驗；第 3 階段 2026-12-01 在 dev 改用 `gpt-6.1-sol-p3` 過關（單筆用量紀錄沒讀到，停用後仍有單價是依原始碼；`gpt-6.2-sol` 卡在 Azure 專案端點），見[第 3 階段 dev 結果](#phase-3-dev-1130)；第 4 階段：分頁隨 stage 第 62 版上線（2026-12-01，[紀錄](../progress.md#stage-v62-1201)），stage 未實測**｜提出日期：2026-11-27 +08｜第 6 版｜Neal 2026-11-27 問「每個模型的新增、刪除都要經過 deployment，有沒有更簡便的方式」，提議在 Agent Teams 加一個像 toolbox 同步那樣的模型設定 tab；同日決定模型事實由 Team 主人填寫與批准，見「Neal 的決定」。本文不授權部署或雲端寫入；已實作的部分見 [Shared Context README](../../src/fa-shared-context-poc/README.md#team-models)。

標示：[原始碼] 是讀過的本 repo 程式（基準見文末）；[SDK] 是讀過的固定版本 SDK 原始碼；[文件] 是官方文件明寫；[實測] 是實際呼叫或操作的結果：2026-11-27 用操作者的 az 使用者身分對 Foundry 帳戶 `cog-fasample-memory-demo` 的呼叫，以及第 3 階段在 dev 的工作台操作、API、Retail Prices API 與 Azure 指標讀回；[推論] 是依前述推得、尚未實測；[決定] 是本文自己做、可以再改的取捨。

## 背景

### 現在加一個模型要做什麼

1. **兩個檔案。** `model-catalog.json` 列部署，`model-facts.json` 以**部署名稱**為 key 記模型事實：context、prompt、輸出上限，輸入、輸出單價，reasoning、推理摘要、看圖，最多 8 個（gpt-4.1-mini 只記了 6 個）[原始碼]。上次加 gpt-6-luna 和 gpt-6.1-sol（`84fd29f7`）兩檔共改 74 行。
2. **打包進 image。** 兩檔由 `Dockerfile.behavior-api:12` 複製進 API image，`:20` 在 build 時還斷言 gpt-5.4-mini、gpt-4.1-mini 存在 [原始碼]。
3. **一次 release。** 開發 PR、dev、stage release PR，由 Neal 合併才生效。

API 的每個 `WorkPolicyControl` 只在第一次用到時從環境變數指的檔案載入一次，之後不再重讀（`behavior_work_policy.py:605-612`），所有 Team 看到同一份 [原始碼]。

### Foundry 上的實際狀況

dev 與 stage 的 project 在同一個 Foundry 帳戶下。`project.deployments.list()` 在兩個 project 都回同樣 8 筆 [實測]：

| 部署 | 模型（版本） | FA 選單有沒有 |
|---|---|---|
| gpt-4.1-mini、gpt-5.4-mini、gpt-6-luna、gpt-6.1-sol | 同名 | 有 |
| gpt-6.2-sol-1 | gpt-6.2-sol（2026-11-17） | **沒有** |
| poc-kimi-k26-20260922 | Kimi-K2.6（2026-04-20） | **沒有** |
| Decision-1 | Microsoft-Decision-1，`capabilities` 是 `{"chat_completion": "false"}` | 不該有 |
| text-embedding-3-small | 向量模型 | 不該有 |

每筆只有 `name`、`modelPublisher`、`modelName`、`modelVersion`、`sku`、`capabilities`，`capabilities` 是字串對字串的 dict [SDK＋實測]。ARM 的 `az cognitiveservices model list` 也只多出 `responses: "true"` 之類的旗標 [實測]。兩者都沒有上限、reasoning、看圖或單價，所以模型事實一定要由 FA 提供。

### 沒有事實的模型會怎樣

`InstructionModel` 的 8 個事實欄位預設都是 `None`（`behavior_instruction_models.py:15-25`）[原始碼]。若直接把清單上的部署開放出去：

- 開了 skill 目錄預算的助理，回合回 `503 SKILL_CATALOG_CAPACITY_UNKNOWN`（`behavior_skill_catalog.py:41`）。
- 回合結束入帳取不到單價，用量記成未計價（`behavior_instruction_cost.py:211-220`）；送出前的報價回 `503 INSTRUCTION_PRICE_UNAVAILABLE`（`:276-280`）。
- reasoning 模型不會被要求走 Responses（`behavior_instruction_models.py:35-39`）。

## 設計選項

| | A：維持檔案＋release | B：事實放部署 tag | **C：Team 模型設定 tab（建議）** |
|---|---|---|---|
| 加模型 | 改兩檔、PR、release | 在 Foundry 部署時寫 tag | 同步後填事實、按啟用 |
| 停用 | 改檔、release | 刪 tag | 按停用 |
| 生效 | 下一次 release | API 重讀後 | 下一次讀選單 |
| 雲端權限 | 不用新增 | API 要讀 ARM，要新角色 | 現有角色 [推論，見「身分」] |
| 誰批准 | Neal 合併 release | 有 Foundry 寫入權的人 | Team 主人 |
| 其他風險 | 無 | `infra/azd/main.bicep` 依 catalog 宣告部署、沒有 tags，重新部署可能清掉 [推論] | 各 Team 的單價可能不一致 |

B 的寫入路徑可行：`PATCH Deployments - Update` 只帶 `tags`，部署的模型、SKU、狀態都沒變，讀回也正確 [實測，`poc-kimi-k26-20260922`，測完已移除]。但 project 層的 `deployments.get()` 不回 tags [實測]，FA 得改讀 ARM。批准落在「有 Foundry 寫入權的人」，不是 FA 裡的 Team 主人，和 ADR-0014「入口網站掛 skill 不算批准」同理不採用。

## 建議：C，Team 模型設定

### 主人看到的流程

1. **同步。** Agent Teams 的設定加一個「模型」tab，放在 Team Skills 旁。按同步時 API 列出 project 的部署，只留 `capabilities["chat_completion"] == "true"` 的，每筆標出下面「狀態」表的狀態。Foundry 已經沒有、但 Team 有紀錄的部署，標「Foundry 已沒有這個部署」。
2. **填事實並啟用。** 只有不在內建清單、第一次啟用的部署要填事實。表單帶入建議值，來自 image 的 catalog 加 facts：catalog 記了每個部署的 `model.name`／`model.version`，所以同一模型與版本的新部署（例如另一個名字的 gpt-6.1-sol）會自動帶入。內建清單沒有的模型，改從 `shared_context/model_reference.json` 依（模型、版本、SKU）帶入官方目錄的值，回應附 `suggested_sources` 與 `suggested_note`。FA 執行時讀不到官方目錄：ARM 的模型清單只有少數舊 OpenAI 模型附 token 上限，沒有看圖欄位；Retail Prices API 有單價，但 meter 名稱是自由文字，價格又依 SKU 不同 [實測，2026-11-28]。所以這份參考檔由人從 Foundry 模型目錄與 Retail Prices API 抄入並附來源；官方值和 FA 的容量算法衝突時（例如輸出上限等於整個 context），在 `note` 寫明 FA 採的值。主人確認或修改後按「啟用」，這一步就是批准。**事實一經啟用就不能改**，見「事實不可改」。
3. **停用與再啟用。** 按「停用」，部署從選單消失，紀錄保留；再按「啟用」就用原本的事實回來，不用重填。內建的模型也可以停用，但 `FA_INSTRUCTION_DEFAULT_MODEL` 指的預設模型不行。
4. **之後。** 操作完 tab 觸發 bridge 重抓模型清單（`freeform.py:241-252` 的 `refresh_models`），選單立刻更新 [原始碼]。

### 事實不可改

一個部署名稱的事實一旦生效，FA 就不再改它 [決定]。內建模型的事實是 image 的，只會由 release 改；主人填的事實存下後固定。主人要換上限、單價或能力，就在 Foundry 另建一個部署名稱，用新名字填新事實。

理由。已停用的部署仍有對話、排程與同儕回覆在用（見「API 怎麼解析模型清單」），它們的 capture 記著舊事實。同名部署的事實一變，會出下列問題 [原始碼]：
- **上限不檢查。** 部署名稱沒變時，`_switch_fits` 直接返回，不做上下文檢查（`native_turns.py:1784`）。調低上限後，長對話會在模型呼叫時才失敗。
- **沒開換模型開關的 Agent 卡住。** `_capture_fits`（`native_turns.py:1755-1773`）比對整個 capture，包括單價。沒開 `FA_NATIVE_MODEL_SWITCH` 的 Agent，已有完成回合的對話會一直回 `409 NATIVE_CAPTURE_CHANGED`（`:1531`）。
- **能力旗標被拿掉，每回合都失敗。** 例如拿掉 `supports_image_input`，有看圖授權的對話每回合回 `422 CAPABILITY_MODEL_UNSUPPORTED`（`behavior_native_capture.py:47-48`）。
要在 API 端完整擋下這些，得比對每個欄位的升降、判斷 Team 裡哪些 Agent 是 assistant、讀每個 Agent 選定的 Hosted 定義，還有 ADR-0009 的「選定版本不等於正在跑的版本」。規則越寫越多，仍然擋不完。換一個部署名稱，舊對話照用舊事實，新對話選新名字，這些問題都不會發生。

例外只有 release。release 改 image 的事實，內建模型照樣會遇到上面的問題，這是今天就有的行為（README 因此刻意不改 gpt-4.1-mini 的 facts）。release 把內建模型拿掉後，主人可以替同名部署填自己的事實，這也算 release 造成的變更，同類處理，不另外防 [決定]。

代價。主人接受下列幾點 [決定]：
- 填錯事實或更新單價，只能在 Foundry 另建部署。這要有 Foundry 寫入權與 quota；Team 主人不一定有，可能要請有權限的人建 [推論]。目前 image 的單價本來也要等 release 才改。
- 舊名稱上的錯誤事實不會消失。排程與同儕回覆沿用原對話的 `capture.model.id`（`native_agent_api.py:495`），錯的單價會在這些路徑一直入帳，直到對話換模型或 Foundry 刪掉部署。錯的單價只影響 FA 帳本與 FA 的預算上限，不影響 Azure 的實際花費。
- 主人一旦替某個名稱填了事實，之後 release 把同名部署加進內建清單、或修正 image 的事實，都到不了這個 Team。
- 一個名稱在這個 Team 只會有一組事實。Foundry 刪掉部署、再用同名建別的模型，舊事實不適用，只能停用。

所以表單在啟用前加一個確認畫面，顯示每百萬 token 的美元單價，並標出和建議值不同的欄位。打錯字只有這一道防線。

### 狀態

每個部署的狀態只由「有沒有列」、列的 `enabled` 與 `facts` 決定 [決定]。事實的來源是「列有 `facts` 就用列的，否則用 image」。

| Table 裡 | image 內建清單（`FA_INSTRUCTION_MODELS` 過濾後） | 狀態 | 用的事實 |
|---|---|---|---|
| 沒有列 | 有 | 已啟用（內建） | image |
| 沒有列 | 沒有 | 可啟用或需要填事實（只是畫面標籤，看有沒有建議值；啟用一律帶事實） | 無，不在選單 |
| 有列，`facts: null` | 有 | 依 `enabled` 已啟用或已停用 | image |
| 有列，`facts: null` | 沒有 | 不能用（release 拿掉了它）；可帶事實啟用。`select()` 取不到，舊對話入帳記成未計價，和今天 release 拿掉模型相同 | 無 |
| 有列，有 `facts` | 不管 | 依 `enabled` 已啟用或已停用 | 列的 `facts` |

內建模型只能啟用或停用，主人寫入它的列時 `facts` 是 `null`。不在內建清單的部署，第一次啟用時一定帶事實。之後 release 把同名部署加進內建清單時，列的 `facts` 優先，FA 不改已生效的事實。

列以 Team Skills 的同一個設定 Team 為 key（`m3_artifacts.py:41` 的 `approval.team`）。目前它等於 Agent 的 `policy.template.team_id`；之後一個 API 服務多個 Team 時，改成依 Agent 的 Team [原始碼＋決定]。

`FA_INSTRUCTION_DEFAULT_MODEL` 指的部署一律當成已啟用，`public()` 忽略它的停用列。release 換了預設、新預設剛好被這個 Team 停用過時，它也照樣出現在選單。

### 資料

沿用 Team Skill 的 Table 儲存與 ETag 契約（`m3_artifacts.py`：partition `m3-<tenant>-<team>`，`_match` 無 If-Match 回 428、不符回 412，`_save` 加 revision）[原始碼]。每個部署一列，row key `model:<部署名稱>`，不設 Team 預設模型列。

列的內容：

- `facts`：主人第一次啟用時填的事實，記部署當下的 `model_name`／`model_version`、事實、sha256、主人 OID、時間。寫入後不刪、不改（AGENTS 第 5 條），也是「誰在什麼時候批准了哪一組事實」的紀錄。仍在內建清單的模型，這一欄永遠是 `null`。
- `enabled`：`true` 或 `false`。
- `decisions`：最近 32 次啟用或停用的 `decision_id`、動作、內容的 sha256，只供重送比對。

`facts` 只有一份、`decisions` 有上限，一列遠低於 `storage.py:13-19` 的 48 KiB（超過回 `413 STATE_TOO_LARGE`）[原始碼＋決定]。

寫入的順序照 `m3_artifacts.py:347-360` 的 `decide`：主人與 Team 檢查之後，**重送比對排在其他檢查前面**。先用 `decisions` 比對 `decision_id`：同一個 id 同樣內容回目前的列（m3 的重送也是回目前的列，`:359`），內容不同回 `409 TEAM_MODEL_DECISION_CONFLICT`（對應 m3 的 `M3_DECISION_CONFLICT`）。比對通過才做其他檢查與 `_match`。列還不存在時用 `create`，客戶端不用帶 If-Match；`create` 回 `409 ALREADY_EXISTS`（`storage.py:76-79`）時重讀這一列再做一次重送比對，比對到就回目前的列，所以同一個請求雙擊或重送不會拿到 409；比對不到就原樣回 `409 ALREADY_EXISTS`。列存在時每次寫入都要帶 If-Match。重送保證只涵蓋最近 32 次；更早的 id 重送會落到 `_match`，回 428 或 412，不會寫錯資料。`decisions` 和 m3 一樣核原 `decision_id`，符合 AGENTS 第 7 條 [原始碼＋決定]。

寫入的種類只有三種，條件都在寫入當下判斷：
- **帶事實啟用。** 只在列沒有 `facts`、而且部署不在內建清單時可以；其他情況回 422。API 在伺服器端重新列一次部署，部署不在清單或不能對話回 `422 TEAM_MODEL_NOT_DEPLOYED`，列部署失敗回 `503 TEAM_MODELS_LIST_FAILED`；`model_name`／`model_version` 從清單取，不從 request body 取。再檢查事實（見下）。之後這一列的 `facts` 固定。
- **啟用不帶事實。** 只對已有 `facts` 的列或內建模型；別的部署回 422。不列部署、不檢查事實。
- **停用。** 只對已有 `facts` 的列或內建模型；從沒啟用過的名稱回 422，不建空列。不列部署，所以 Foundry 刪了部署或列部署失敗時仍然可以停用。

事實的檢查：
- 必填輸入與輸出單價、`supports_reasoning_effort`、`max_output_tokens`，再加 `max_prompt_tokens` 或 `context_window_tokens` 二擇一。報價要兩個單價與 `max_output_tokens`（`behavior_instruction_cost.py:277-279`），skill 目錄預算要可算出輸入上限（`behavior_skill_catalog.py:33-45`）[原始碼]。其餘選填。
- 單價必須大於 0。報價用它算預留金額，填 0 會讓 FA 的預算上限擋不住任何花費 [原始碼]。
- 呼叫一次 `catalog_input_limit(capacity_snapshot())`。上限互相矛盾（`behavior_instruction_models.py:27-33`，驗證在 `behavior_model_capacity.py:23-30`），或算出的輸入預算太小（`behavior_skill_catalog.py:42-44`），路由都轉成 `422 TEAM_MODEL_FACTS_INVALID`，不要等到回合時才回 503 或 413 [原始碼]。

一個部署一份事實，不做「依模型共用」。兩個部署指向同一模型時，第二個靠建議值帶入，照樣檢查。

### API 怎麼解析模型清單

只換一個接點：`behavior_work_policy.py:605-612` 的 `models`。7 個 `select()` 呼叫點都不用改 [原始碼]。

- **`select()` 用全部模型，包括已停用的。** 直接呼叫的有 capture、報價、入帳與 legacy 送出（`behavior_assistant_server.py:77`）。排程（`native_routines.py:769`）與助理間回覆（`native_agent_api.py:495`、`native_agent_relay.py:146`、`:188`）送出原對話的 `capture.model.id`，最後經 capture（`behavior_native_capture.py:250`）進到 `select()` [原始碼]。停用因此不會讓排程、同儕回覆或跑到一半的回合失敗，入帳也一定取得到單價。
- **只有 `public()`（`GET /work-policy/v1/models`，`behavior_work_policy_api.py:480`）扣掉已停用的。** 工作台送出前會檢查模型在這份清單裡（`web_test_console/native.py:967`），所以真人在工作台不能再選已停用的模型，正在用它的真人對話要換模型才能送出 [原始碼]。直接呼叫 API 繞過工作台的只有 Team 主人自己，這在 Team 信任邊界內（ADR-0006）。工作台比對的是 bridge 快取的清單，沒有重抓清單的另一個工作台分頁仍可能送出已停用的模型，也在同一個信任邊界內 [原始碼推論]。
- **預設模型。** 照舊用 `FA_INSTRUCTION_DEFAULT_MODEL`，並一律當成已啟用（見「狀態」）。已停用的模型仍在完整清單裡，所以 `behavior_instruction_models.py:59-60`「預設必須在清單裡」的檢查不會因停用而觸發，那一段不用改 [原始碼]。
- **何時讀 Table。** 內建清單照舊快取。Team 的列在每次用到 `models` 時用 `list_prefix`（`storage.py:52-71`）讀 `model:` 前綴，一路讀到「後面沒有了」為止，不快取，同一 Team 的其他 Agent 因此不用重啟就看到變更 [決定]。我估一個回合讀 3 到 4 次，這是依呼叫點推算，沒有量測 [推論]；入帳對每個用量群組各呼叫一次 `control.models`（`behavior_instruction_cost.py:98`、`:213`），實作時在函式開頭取一次。`behavior_assistant_server.py:77` 在 `async def send` 裡，改成讀 Table 後要放進 threadpool，不能卡住 event loop。control 目前拿不到 m3 的 repository（它在 `ArtifactService` 裡，只在 assistant 組態下存在，`behavior_assistant_server.py:126-128`），第 1 階段要把它傳進 control；沒有 repository 的組態視同零列 [原始碼]。
- **Table 讀不到。** 讀到零列，就只用內建清單。讀到列，就套用。其他任何讀取錯誤一律回 `503 TEAM_MODELS_UNAVAILABLE`，不退回內建清單。原因是入帳只在 `INSTRUCTION_MODEL_UNAVAILABLE` 時記成未計價，其他錯誤會往上拋、之後重試（`behavior_instruction_cost.py:99-105`、`:213-220`）[原始碼]；退回內建清單會把 Team 啟用的模型記成永久未計價，也會讓已停用的內建模型重新出現。這個新錯誤碼要加進 `behavior_work_policy_api.py:15` 的 `_SAFE_WORK_ERRORS`、`behavior_native_turn_wire.py:111` 的 `NATIVE_TURN_ERRORS`，以及工作台的兩張訊息表，`web_test_console/native.py` 與 `index.html` 的 `friendlyError`（`:1134-1392`；現有的 `INSTRUCTION_MODEL_UNAVAILABLE` 兩張表都有，`native.py:122`、`index.html:1170`）。輸入框上方的文字取自 `index.html`，只加 `native.py` 的話真人仍只看到通用句 [原始碼]。

`InstructionModel` 的欄位不變，所以凍結在回合裡的 `NativeTurnCapture.model`（`behavior_native_turn_wire.py:187`）形狀不變，Hosted 不用改，也不碰 ADR-0009 的版本相容問題 [原始碼]。

### 路由

新增 `/team-models/v1`，只有 Team 主人能呼叫，主人檢查與 Team 限制照 `team_skills_api.py:52-60` 的 `_owner_principal` 與 `m3_artifacts.py:39-46` 的 `authorize` [原始碼]：

| 路由 | 用途 |
|---|---|
| `GET /deployments` | 即時列出 project 部署，附這個 Team 的狀態與建議值 |
| `POST /deployments/{name}/decisions` | 啟用（第一次的非內建部署帶事實，其他不帶）或停用；帶 `decision_id`，第一次以外要帶 If-Match |

列部署用 API 的 managed identity 與 `team_mcp.py:292-300` 的 project client 設定；`TeamMcpFoundryClient` 目前沒有列部署的方法，要加一個 [原始碼]。工作台的 bridge 照 `web_test_console/team_skills.py` 加一支轉送，並照它的 `TEAM_SKILL_ERRORS`（`:28-63`）新增 `TEAM_MODEL_ERRORS` 與中文訊息，至少涵蓋本文的新錯誤碼、`ALREADY_EXISTS` 與 ETag 的 428、412。

### 身分

dev 與 stage 的 API 身分（`id-facontext-api`、`id-facontext-api-stage`）在各自的 project 上有「Foundry User」，它的 data actions 含 `Microsoft.CognitiveServices/*` [實測，讀角色指派與角色定義]。所以 API 應該能呼叫 `deployments.list()` [推論]。第 1 階段在 dev 用 API 的身分實際呼叫一次；回 403 就要 Neal 同意角色變更。

### 第一版不做

- **在 tab 裡建立或刪除 Foundry 部署。** 牽涉 quota、費用與雲端寫入，仍在入口網站做。tab 只決定 FA 用不用。
- **Team 自訂預設模型。** 跨列的「預設必須已啟用」規則擋不住兩個分頁同時操作，預設也是 skill 目錄預算的量測基準（`behavior_agent_onboarding.py:464`、`behavior_profile_selection.py:229`）。原始需求也沒有要求。
- **依助理分別啟用。** 啟用是 Team 層，對話照樣在選單裡選。
- **自動查單價。** Azure 零售價格 API 的計量名稱對不到部署，主人手填。
- **改 catalog、Bicep 或 azd。** 全新安裝仍依 catalog 建部署。

## 要注意的地方

- **停用正在用的模型。** 真人對話在工作台只能選 `public()` 裡的模型（`web_test_console/native.py:967-968`），所以正在用它的真人對話要換模型才能送出。Agent 沒開 `FA_NATIVE_MODEL_SWITCH` 時，已有完成回合的對話不能換模型（`native_turns.py:1770-1773`），那些對話只能開新對話 [原始碼]。dev、stage 與 azd 預設 profile 的每個 assistant 都開了 [原始碼]。排程與同儕回覆則會繼續用它、繼續花錢；要停，就改排程。tab 停用前提示這三種後果，不另判斷開關。
- **部署底下的模型變了。** Foundry 自動升版、刪掉再用同名重建別的模型，或 release 把同名部署加進 catalog 後 Bicep 依 catalog 重寫部署（`infra/azd/main.bicep:165-180`），都會讓部署的 `model_name` 或 `model_version` 和列裡記的不同。tab 同步時比對這兩個欄位（有 `facts` 的列和 `facts` 裡記的比，內建模型和 image catalog 的 `model.name`／`model.version` 比），不同就標「這個名稱底下的模型已變；事實不能改，要用新事實請另建部署」，不自動停用 [決定]。
- **Foundry 刪了部署。** 選單只讀 Table 與 image，不知道部署被刪，所以照常顯示。選了之後回合在模型呼叫時失敗 [推論]。tab 同步時標出來，由主人停用。
- **單價不一致。** 每個 Team 自己填，FA 帳本的金額與 FA 自己的預算上限都以主人填的單價為準。dev 停損看的是整個 subscription 在 Azure 上的實際花費，這部分不受影響 [依 `docs/fa-cloud-budget-status.md` 2026-11-26 的停損紀錄]。
- **reasoning 與 provider。** 主人勾 `supports_reasoning_effort` 的模型必須走 Responses（`behavior_instruction_models.py:35-39`）。非 OpenAI 模型以 ARM 的 `agentsV2` 代表支援 Responses [文件]；Kimi-K2.6 的純文字回合實測可用；工具回合實測會被 Foundry 以 input id 不合格拒絕，修正與重驗見 ADR-0016 建議 5。其他模型勾錯會讓每個回合失敗 [推論]。表單要說明這個欄位的後果。
- **列部署失敗。** `GET /deployments` 仍回 200，帶 `foundry_error` 與 Team 的列和 ETag，`in_foundry` 為 `null`；tab 顯示錯誤，但主人仍能停用與再啟用。已啟用的模型照常可用，因為選單與回合都不呼叫 Foundry 的部署清單 [第 1 階段實作]。
- **一列讀不懂，整個 Team 停。** 任一 `model:` 列驗證失敗（資料損壞，或之後的版本寫了舊 image 不認得的欄位），這個 Team 的選單、capture、報價與入帳都回 `503 TEAM_MODELS_UNAVAILABLE`，`GET /deployments` 也讀不到。這是「讀不到不退回」的代價；產品內沒有修復路徑，要人工修 Table。改列的格式時，新舊 image 要先能讀新格式再寫入 [決定]。
- **看不到部署的建立狀態。** project 層的清單沒有 provisioning 狀態 [SDK＋實測]，image 的 catalog 則只收 `provisioning: "Succeeded"`（`behavior_instruction_models.py:53`）。tab 可能列出還在建立或建立失敗的部署，啟用後回合會在模型呼叫時失敗 [推論]。第一版在 tab 說明這一點，不另讀 ARM。

## 分階段

| 階段 | 內容 | 需要的批准 |
|---|---|---|
| 1 | API：Table 列、兩條路由、`models` 依 Team 解析（`select()` 含已停用、`public()` 不含）、預設與讀取失敗的規則、事實不可改＋測試。部署 dev 後用 API 身分呼叫一次 `GET /deployments` | 一般開發 PR；dev 部署有常設同意；回 403 時的角色變更要 Neal 同意 |
| 2 | 工作台「模型」tab、bridge 轉送、操作後重抓選單＋測試，用 verify-workbench 的替身層級走過同步、啟用、停用 | 一般開發 PR |
| 3 | dev 端到端：啟用 `gpt-6.2-sol-1`（填 gpt-6.2-sol 的官方事實）→ 新對話選它跑一個回合 → 帳本有單價 → 停用 → 選單消失、剛才的用量仍有單價（`gpt-6.2-sol-1` 被 Azure 專案端點擋下，實際改用 `gpt-6.1-sol-p3`，見下）| dev 部署有常設同意；計費回合先核對停損 |
| 4 | stage release PR | 照 release 流程由 Neal 決定 |

<a id="phase-3-dev-1130"></a>
### 第 3 階段 dev 結果（2026-12-01 改用 `gpt-6.1-sol-p3` 過關）

dev API `ca-fa-behavior-poc--10ffd4a-r4930-1`、真 Hosted、真模型，工作台是 main `5cc32401` 的私人 bridge（新 journal，不是 8765）。證據在本機 `C:/t/fa-verify/20261130-p3-8798/evidence/`（`notes.txt`、截圖、帳本讀回、`15-gpt62-endpoint-probe.txt`），不進 repo。

#### 2026-12-01：`gpt-6.1-sol-p3`（過關）

Neal 同意另建部署，並把停損從 USD1600 調到 USD1650（當時訂閱本月 ActualCost 讀到 USD1604.09）。新部署是 gpt-6.1-sol 2026-09-29、Global Standard、容量 50。內建的 `gpt-6.1-sol` 不能代替它，因為內建模型的單價來自內建設定，驗不到 Team 事實進帳本。

- **先探專案端點**：帶 reasoning effort（low、xhigh）加摘要 `detailed`、不帶 `reasoning`、帶一張圖，四種都回 200 且有文字 [實測]。
- **啟用**：分頁列成「可啟用（有建議值）」，帶入內建 `gpt-6.1-sol` 的事實：輸入／輸出每百萬 token USD2／USD10、輸出 128,000、context 1,050,000、prompt 272,000，三個能力都勾。單價和 Retail Prices API 的 `6.1-sol ShortCo Inp Std Gl 1M Tokens`（2.0）、`6.1-sol ShortCo Opt Std Gl 1M Tokens`（10.0）一致 [實測]。prompt 272,000 是 FA 的取值，官方表的最大輸入是 922,000 [文件]。確認後聊天選單出現它 [實測]。
- **回合**：新對話選它，回合 3 秒完成並有回覆；回合明細的單價是每百萬 token 輸入 2,000,000、輸出 10,000,000 micro-USD [實測]。
- **帳本有單價**：`GET /work-policy/v1/accounting` 的 `model_metered_microusd` 從 15,833,134 增加到 15,862,106，多了 28,972；帳本 ETag 的時間從 2026-11-30 06:02Z 變成回合結束的 2026-12-01 00:43Z [實測]。Azure 指標同一分鐘記到這個部署 14,296 個輸入、38 個輸出 token，14,296×2＋38×10＝28,972 [實測]。金額完全吻合，所以這段期間帳本只記了這個回合的金額 [推論]。
- **停用**：列變成「已停用」，聊天選單和 `GET /work-policy/v1/models` 都不再列出它；帳本總額與 ETag 沒變 [實測]。
- **沒驗到**：單筆 `AgentTurnUsageRecord`。dev storage 關閉公開網路存取，這台機器讀不到 Table。單價在寫入那筆紀錄時就存進去（`behavior_instruction_cost.py` 的 `record_agent_turn_usage`），停用只改 Team 列，所以停用後舊用量仍有單價 [原始碼]。

#### 2026-11-30：`gpt-6.2-sol-1`（未過，卡在 Azure 專案端點）

- **啟用與停用都走過**：分頁列出 dev 的 7 個部署；用鍵盤填事實後啟用，聊天選單出現它；停用時確認框列出三項後果，停用後選單沒有它 [實測]。事實是單價 USD2／USD10（Retail Prices API `6.2-sol ShCo Inp Std Gl 1M Tokens` 2.0、`6.2-sol ShCo Opt Std Gl 1M Tokens` 10.0 [實測]）、context 1,050,000 與輸出 128,000（[Foundry Models sold by Azure 的 GPT-6.2 表](https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure) [文件]）、prompt 272,000（FA 的取值，官方是 922,000），三個能力都勾。
- **回合被拒**：回合記成 `unknown／NATIVE_MODEL_REFUSED`，步驟是 `Model provider refused: status=400 code=unsupported_parameter param=reasoning.effort`，沒有用量 [實測]。
- **兩個端點不一致** [實測，操作者 az 身分直接呼叫；2026-12-01 01:01Z 那一輪存在 `15-gpt62-endpoint-probe.txt`]：
  - 帳戶端點 `/openai/v1/responses`：`gpt-6.2-sol-1` 與另建的 `gpt-6.2-sol-2`（同型號版本，Global Standard，容量 100，2026-11-30 建）帶不帶 `reasoning` 都正常回答。
  - 專案端點 `/api/projects/faexample/openai/v1/responses`（Hosted 走這條）：兩個部署帶 `reasoning` 都回 400 `unsupported_parameter`；不帶則回 `completed`，但沒有文字、用量全是 0。`gpt-6.2-sol-1` 的回應標頭是 `x-ms-served-model: gpt-6.2-sol-2026-11-17`，串流沒有任何文字事件。2026-11-30 20:38 與 2026-12-01 08:48（台灣時間）重測，結果相同。
  - `gpt-6.1-sol`、`gpt-6-luna` 在專案端點帶 `reasoning` 都正常。
  - 2026-12-01 20:00（+08）重測 `gpt-6.2-sol-1`：專案端點帶 `reasoning.effort: low` 仍回 400 `unsupported_parameter`（request id `e9f943eb595fbec9b5afb09c7ab89f1e`），帳戶端點同一請求回 200 [實測]。
- **和官方文件不符**：[Azure OpenAI reasoning models](https://learn.microsoft.com/azure/foundry/openai/how-to/reasoning)（2026-11-20 更新）的「API and feature support」表，gpt-6.2-sol 2026-11-17 的 Reasoning effort 與 Responses API 都打勾，參數形狀 `"reasoning": {"effort": ...}` 和 FA 送的一樣 [文件]。[generate-responses](https://learn.microsoft.com/azure/foundry/foundry-models/how-to/generate-responses) 只說明專案端點怎麼連，沒寫它支援的參數比較少 [文件]。
- **主因**：專案端點這一側缺 gpt-6.2-sol 的推理設定 [推論，Microsoft 未證實]。公開的 [Microsoft Q&A 6082523](https://learn.microsoft.com/answers/questions/6082523/gpt-6-2-sol-foundry-project-responses-endpoint-ref)（2026-11-25，讀取時沒有 Microsoft 回覆）回報專案端點拒收 reasoning 參數、帳戶端點正常，並提到 gpt-6-luna 10 月同樣的問題是服務更新修好的；它沒有提到空回覆。
- **為什麼不繞路**：不帶 `reasoning` 也只拿到空回覆，所以不勾推理的部署一樣跑不了回合 [推論]。改走帳戶端點要動 IAM，還要改三處只認專案端點的檢查（`behavior_model_direct_probe.py:29`、`native_sdk.py:1419`、`behavior_server_config.py:420`），只為等服務更新不值得 [決定]。
- **現況**：`gpt-6.2-sol-1` 的 Team 列已停用，事實不能改；`gpt-6.2-sol-2` 沒有在 FA 啟用。專案端點修好後，按「啟用」就能用原本的事實回來。
- **教訓**：啟用前先用 FA 實際送的形狀直接呼叫專案端點，確認有文字。

## 驗收

- 單元測試：
  - 沒有任何列的 Team，`models` 的結果與現在相同。
  - 啟用缺必填欄位（包括 `max_output_tokens`）、單價為 0、上限矛盾、輸入預算太小都回 422；非主人回 403；ETag 不符回 412。
  - 內建的 gpt-4.1-mini 停用後再啟用成功，事實仍是 image 的（它沒有 `context_window_tokens`，也不需要）。
  - 已有 `facts` 的列，啟用時帶事實回 422；內建模型帶事實回 422；沒有 `facts` 的非內建部署不帶事實啟用回 422。
  - 停用再啟用 20 次，`facts` 與 sha256 不變，列的大小不再增加。
  - 第一次啟用不帶 If-Match 成功；兩個請求帶不同 `decision_id` 同時第一次啟用同一個部署，一個拿到 409 `ALREADY_EXISTS`；帶同一個 `decision_id` 時兩個都拿到同樣的結果。
  - 成功後用同一個 `decision_id` 重送拿回目前的列，不是 412；同一個 id 不同內容回 409；部署在 Foundry 被刪後重送，仍拿回目前的列。
  - 部署在 Foundry 被刪後、或列部署回錯誤時，停用與再啟用仍然成功；從沒啟用過的名稱停用回 422。
  - 帶事實啟用時部署不在清單回 `422 TEAM_MODEL_NOT_DEPLOYED`，列部署失敗回 `503 TEAM_MODELS_LIST_FAILED`；`model_name`／`model_version` 取自伺服器的清單，request body 帶的不採用。
  - 同步只留 `chat_completion == "true"` 的部署，Decision-1 與 embedding 不出現。
  - 非內建部署啟用後，入帳與報價用列的事實。
  - release 拿掉一個有 `{facts: null}` 列的內建模型後，它不在選單，主人可以帶事實啟用；release 加入同名部署後，有 `facts` 的列仍然優先。
  - 超過 32 次以前的 `decision_id` 重送回 428 或 412，不寫入。
  - `TEAM_MODELS_UNAVAILABLE` 在工作台頁面上顯示對應的中文，不是通用句（頁面層級驗證，用 verify-workbench 的替身層級）。
  - 停用後 `public()` 沒有它，`select()` 仍取得到，入帳與報價的單價正確。
  - 停用預設模型被拒；預設模型就算有停用列，`public()` 也照樣列出。
  - Table 讀取失敗時回 `503 TEAM_MODELS_UNAVAILABLE`，入帳不寫入未計價；`list_prefix` 有第二頁時第二頁的列也被讀到。
  - 同一 Team 的第二個 Agent 不用重啟就看到啟用與停用。
  - 啟用的事實通過 `InstructionModel` 驗證，capture 的形狀不變。
- dev 端到端：見第 3 階段。證據是工作台畫面、`GET /work-policy/v1/models` 的回應、帳本的單價欄位。

## Neal 的決定（2026-11-27）

1. **方向採 C**：在 Agent Teams 加模型設定 tab，同步 Foundry 部署，主人決定啟用或停用，不經 release。
2. **模型事實由 Team 主人填寫與批准。** 接受各 Team 單價可能不一致。

## 參考

- 列出部署（project data plane）：https://learn.microsoft.com/en-us/azure/foundry/reference/rest/deployments-list
- 部署的 PATCH（tags、sku）：https://learn.microsoft.com/en-us/rest/api/aiservices/accountmanagement/deployments/update?view=rest-aiservices-accountmanagement-2024-10-01

## 核對基準

- 程式：`origin/main` `3278992e`，worktree `fa-model-tab`；第 3 階段 dev 結果是 `origin/main` `5cc32401`。
- SDK：`azure-ai-projects==2.3.0`（`DeploymentsOperations.list`、`ModelDeployment`）。
- Foundry：2026-11-27 用操作者的 az 使用者身分唯讀列出 dev、stage project 的部署與區域模型清單、讀 API 身分的角色指派；在 `poc-kimi-k26-20260922` 寫入一個測試 tag 後移除（tags 由 `null` 變成 `{}`）。沒有用 API 的 managed identity 測過。
