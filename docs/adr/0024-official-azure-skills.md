# ADR-0024：Azure 診斷知識改用官方 skill，經 Team toolbox 匯入，FA 只留治理

狀態：**已決定（設計方向，非部署授權）**｜2026-12-07｜Neal 12:15 要求不再為每個 Azure 操作寫特化，12:38 選 B（來源是 Team 的 Foundry toolbox）。本文不授權部署、雲端寫入或 stage release。

標示：[原始碼] 是本 repo 程式；[dev 實測] 是 2026-12-07 在 dev 的操作與讀回；[推論] 尚未實測。

## 背景

run11 的告警回合讀不到 VM 的 powerState。PR #1454 的修法是在 ARM `get_resource` 加 tool note，叫模型讀 `/instanceView`。這種「一個資源型別一句提示」的做法會一直長下去，Neal 要停掉，改用 Microsoft 官方的 Azure skill。

官方 repo 是 `microsoft/azure-skills`（MIT）。skill 是 Agent Skills 格式：`SKILL.md` 加上按需讀的 `references/`、`troubleshooting/` 子檔，另有 `scripts/*.sh|ps1`。skill 內文用 `mcp_azure_mcp_<namespace>` 稱呼 Azure MCP 工具，也寫了很多 `az` 指令。

## 決定

### 來源是 Team toolbox 上的 Foundry Skill

- 從 `microsoft/azure-skills` @ `75b5f57cb2aa5334e2fa704bedc746c3fb93d71b` 取 `azure-diagnostics`（42 個檔，約 170 KB）與 `azure-resource-lookup`（2 個檔，約 10.6 KB），拿掉 `scripts/**`，用 `azd ai skill create` 上傳成 dev Foundry 專案的 skill，各為 skill 版本 `1` [dev 實測]。
- 兩個 skill 以 `skill_reference` 釘 `version: "1"` 掛到 Team toolbox `fa-team-team-one`，第 15 版設為預設 [dev 實測]。
- FA 不把 skill 檔放進 repo，執行時也不連 GitHub。先前把檔案放進 repo 的做法已放棄。
- 匯入走 ADR-0014 的路徑，擴充成可收多檔 skill，見 [ADR-0014「多檔 skill 包」](0014-team-toolbox-skills.md#多檔-skill-包)。

### FA 保留的治理

- **主人批准一次，綁定版本與內容。** 主人在工作台匯入成草稿，API 依名稱與 skill 版本重新從 Foundry 下載，逐檔重算 sha256，和主人看到的 pack digest 不同就拒絕。存進 FA 自己的 M3 artifact 後，主人用既有的批准流程批准。批准綁 `metadata_sha256`，其中含 skill 名稱、skill 版本與 pack digest [原始碼]。助理不能批准，也沒有自動批准。
- **檔案變了就是另一份草稿。** 任何一個檔案改了，或 skill 出新版本，pack digest 就不同，產生另一份待審草稿。舊批准不會套到新內容。
- **Hosted 按需讀，讀時驗 digest。** 助理用既有的 `read_skill` 讀 `SKILL.md`，用 `read_skill_resource` 依相對路徑讀子檔，例如 `troubleshooting/compute/references/cannot-connect-to-vm.md`。每次讀都核對該檔 sha256。system prompt 只有既有的 skill 目錄那一行，不塞內文。
- **寫入照舊只走批准卡。** 修復提案的「需主人批准／可直接做・唯讀」標籤、ARM `arm_write` 每次出卡、告警內容是不可信資料，這些都不變。
- **skill 內文是參考資料。** 它是外部內容，不能蓋過 FA 的告警合約。

### 告警回合多一句通用指示

（ADR-0028 第 4 步已刪這段，改成通用的「先讀符合的 skill」一句。）`native_routine_wire.py` 的 `ALERT_OFFICIAL_SKILLS` 放在告警後綴、`ALERT_RCA_CONTRACT` 之前，只有一句通用規則 [原始碼]：

- 已批准的 skill 目錄裡有官方 Azure skill 時，Azure 診斷先讀它，照它決定要讀什麼。沒有就不提。
- skill 裡的 `mcp_azure_mcp_<namespace>` 就是 FA 的 `team-azmcp-<namespace>_*` 工具。
- skill 裡的 `az` 指令與腳本只說明要讀什麼，不執行。
- skill 不蓋過合約，變更仍只能是修復提案加批准卡。

裡面不點名任何操作或資源型別。

### 先讀 skill 的檢查

dev E2E（2026-12-07 16:41–16:47）裡，`azure-diagnostics`、`azure-resource-lookup` 都已選用，告警回合還是沒呼叫 `read_skill`，直接用 Azure 工具查 [dev 實測]。所以：

- 合約改成：目錄有官方 Azure skill 時，回合的**第一批工具呼叫**就是讀 skill。先用 `read_skill` 讀符合資源型別或症狀的那份，再用 `read_skill_resource` 讀它指向該資源型別的子檔，之後才用 Azure 工具。
- 開頭區塊多一行「已讀 skill：<skill 或 skill/子檔，逗號分隔｜無，<原因>>」。
- API 在 Teams 結果通知的「格式檢查」裡核對（`FA_ALERT_RESULT_CHECK=1`）[原始碼，`native_result_notice`]：
  - 這個回合有選用 skill（回條 `capture.template.skills` 不是空的），卻沒有這一行，或只寫「無」沒寫原因，就列出缺少「已讀 skill」。
  - 這一行寫了某個 skill，但回條的 `assembly.skills` 沒有那份 skill 的讀取紀錄（`state` 不是 `read`），就另起一行點名。
  - （2026-12-09）這項核對已移除，連同下面限制提到的 `_skill_titles` ID 換標題：它在猜模型回覆的文字。見[通用做法檢討](../sre-generic-review.md)。

限制：

- 回條用 skill 的 artifact ID，回覆寫的是目錄標題（`azure-diagnostics`）。API 用該 Agent 已批准的目錄把 ID 換成標題再比（`native_result_event._skill_titles`），ID 和標題都算讀過；有讀過的 skill 查不到標題時，讀取紀錄當未知，不標（2026-12-07：先前直接比 ID，每次都誤報）。
- 只核對 skill 名稱。`read_skill_resource` 讀了哪些子檔沒有記錄，子檔路徑不核對。
- 不核對讀取順序。回條只記有沒有讀，不記先後，所以「第一批呼叫」只靠合約，API 檢查不到。
- 回條沒有 `assembly`（舊映像）、`assembly` 狀態是 `unknown`、`assembly` 被裁到沒有任何 skill 紀錄（`partial`）、或是接續回合（前面回合的讀取不在這張回條上）時，不核對有沒有讀，只檢查有沒有這一行。
- 寫「無，<原因>」一律接受。API 不判斷目錄裡哪份 skill 才符合，所以模型沒讀卻寫「無，目錄沒有符合的 skill」時，要主人看 Teams 結果自己判斷。
- 檢查只產生提示，不擋送出，也不重跑回合。

## 刪掉的東西

- PR #1454 加的 ARM `get_resource` tool note（VM `instanceView`）。ARM 寫入工具 `execute_resource_action`、`create_or_update_resource` 的參數形狀 note 保留，它們修的是 ARM MCP 的 URL 組錯，不是診斷知識。
- `ALERT_RCA_CONTRACT` 裡 Container Apps 的記錄過濾與 Resource Health 涵蓋範圍這次**不刪**。官方 skill 沒有對應的內容，等 dev 驗證告警回合真的照 skill 讀到再另案處理。

## 不採用

- `scripts/**`、hooks、telemetry 腳本。Hosted 沒有 Azure 憑證跑 `az`，告警回合也不該執行腳本。匯入時遇到 `scripts/` 或可執行檔就整份拒絕，不悄悄略過。
- 官方 `.mcp.json`（stdio、全工具）。FA 已有遠端 Azure MCP（`--read-only`、namespace 篩選），保持不變。

## 換上游新版本

1. 在上游新 commit 的 clone 拿掉 `scripts/**`，用 `azd ai skill create` 上傳成同名 skill 的新版本。這是 dev 雲端寫入，要 Neal 同意。
2. 建 Team toolbox 新版本，`skill_reference` 釘新的 skill 版本，設為預設。也是雲端寫入。
3. 主人在工作台「從 Team toolbox 帶入」匯入新版本。它是一份新草稿，digest 不同。
4. 主人批准新草稿，再用既有的「批准並取代」停用舊的。在主人批准前，助理繼續讀舊的那份。

同一個 skill 版本的多檔草稿刪除或駁回後，不能再匯入一次。草稿識別由 toolbox、skill 名稱、版本、pack digest 與用途推導，主人沒有欄位可改。刪除後重送回 `M3_SKILL_DELETED`，駁回後重送拿回同一份已駁回的草稿 [原始碼]。要重來，只能照上面第 1、2 步在 Foundry 上傳新的 skill 版本並釘進 toolbox 預設版本。這是雲端寫入，要 Neal 同意。

## 風險

- **Hosted 映像要一起更新。** 官方 `SKILL.md` 超過 8 KiB，`/skill-catalog` 裡它的 `byte_length` 超過舊映像的 8192 上限。助理若還跑舊映像，bind 時解析 skill 目錄就失敗，整個派出的回合失敗，不只是這兩個 skill 讀不到 [原始碼]。回合結束後該助理會換到新映像，和先前幾次提高目錄上限時一樣 [推論]。所以 API 與 Hosted 同一批部署，而且要等助理的 session 已經跑新映像，才替它選用 pack。
- **延遲與 token。** 告警回合會多 1 到 3 次 `read_skill`／`read_skill_resource`。
- **工具名稱要靠模型對照。** skill 寫 `mcp_azure_mcp_*`，FA 是 `team-azmcp-*`，只靠一句話對照，要在 dev 實測模型對不對得上。
- **skill 是專案層級。** Foundry 專案裡有權限的人都能上傳新版本。FA 只收 Team toolbox 預設版本上掛的參照，而且要主人批准那份 digest，所以專案裡多出的版本不會自己生效。
- **Foundry Skills 還是預覽。** SDK 經 `Foundry-Features: Skills=V1Preview` 呼叫，介面可能變。
- **審核清單變長。** 每個子檔在 M3 是一個 artifact，`azure-diagnostics` 佔 41 筆。審核清單一頁 24 筆，附檔只推進游標，主人要多按幾次「載入更多」。
- **官方缺口。** skill 會建議 AppLens；dev 的 Team toolbox 第 15 版已開 `applens_resource_diagnose`（唯讀）[dev 實測]，stage 還沒有。

## dev 驗證計畫

先讀回助理 session 正在跑的映像，確認是新映像後才替它選用兩個 pack。再讓 VM 保持停止，改規則條件觸發新告警。預期：助理先呼叫 `read_skill` 讀 `azure-diagnostics`，再用 `team-azmcp-compute_vm_get` 讀到 PowerState，沒有任何 VM 專屬 tool note，提出啟動 VM 的修復提案並出批准卡，停在卡片等 Neal。
