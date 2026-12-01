# 維運知識庫：做法比較（給 Neal）

狀態：**研究草稿，等 Neal 決定方向**。2026-12-01（台灣時間）寫，程式基準 `main` `88e1b921`（含 #1357）。只讀程式和官方文件，沒有部署，沒有建立或修改雲端資源，也沒有改權限。本文不授權任何部署、IAM 或費用。

這份文件回答的問題：要讓助理「上傳 runbook 或文件後可以檢索」，以及「事件處理完自動留下總結」，FA 該用哪種做法。這是 [Azure SRE Agent 缺口清單](#參考) 的缺口 8（知識庫與事件記憶），排在第 5 步。它和排程、通知、告警的程式不重疊。

證據標記：

- **[程式]**：讀了本 repo 的程式，行號是我自己核對的。
- **[文件]**：官方 Microsoft Learn，2026-12-01 讀取。
- **[已抽查]**：除了第一輪子任務之外，又另外讀了一次原頁核對。
- **[推論]**：沒有直接證據的判斷。
- **[未驗證]**：官方文件沒寫，或是沒查到。

路徑簡寫：`SC/` 指 `src/fa-shared-context-poc/shared_context/`。

## 結論

1. **先用 (a) Team Skills 放 runbook，現在就能用**。不用新的雲端資源，也不用改程式。批准時綁定 sha256，最符合界線 6。限制是每份正文最多 8 KB，而且助理靠名稱挑 skill 來讀，不會做全文檢索。常用的 10～30 份 runbook 夠用。
2. **真的需要「上傳一批文件來檢索」時，建議用 (c2)：把 Foundry IQ 知識庫的 MCP 端點掛成 Team MCP**。FA 的 Team MCP 原本就接受 MCP server 和 `RemoteTool` 類型的 connection，所以 FA 程式應該幾乎不用改 [推論]，走的路和已在 dev 驗證的 Azure MCP 一樣。代價有三個：
   - 要新建 Azure AI Search。Dedicated 方案按時計費，是固定月費。另有 Serverless 方案，按用量計費，2026-09-13 起開始收費。不過官方沒寫 Serverless 支不支援 inbound private endpoint [文件，`search-sku-tier`，2026-11-24 版]。
   - 這個端點還是 preview。
   - 用 project managed identity 時，Team 之間只靠 FA 選哪個 toolbox 來分開，權限本身不擋。要做到權限層隔離，可以改走 (c3)：搜尋經 API 轉送、由 API 依 Agent 所屬 Team 選 index（ADR-0011 §4(b) 的做法），程式改動是 M。
3. **(b) Foundry vector store／file_search 不建議當 Team 知識庫**。官方頁寫同一 project 的使用者共用所有 vector store，沒有逐身分的隔離 [文件，讀到的是頁面摘要，未逐字核對]。FA 的 Team toolbox 也只把 `type: mcp` 的項目交給助理，要改程式才接得上。FA 的 private 模式是 Basic（不自備資源），官方的 file_search 在網路隔離時要自備資源的 standard setup，所以 private 大概用不了 [推論]。
4. **事件自動總結建議「主人確認」，不要自動寫入記憶**。理由有三：
   - 總結的材料主要是工具輸出（Azure 查詢結果）。
   - 界線 6 和 TN-1 都不讓工具輸出自動變成 Team 的記憶。
   - 現在排程回合本來就不讀也不寫私人記憶，也不能呼叫 `save_skill_draft`。這兩件事程式都只限真人回合。

   不用改程式就做得到的形狀是：排程結果回到原本批准的對話。#1355 已合併，2026-12-01 在 dev 跑通一次，還沒上 stage。主人看完後在同一段對話說「把這次的總結寫成 runbook 草稿」，這是真人回合，助理就能用 `save_skill_draft` 起草，主人批准後才生效。這一回合的私人記憶也會照常自動抽取。
5. 要 Neal 決定四件事，見[最後一節](#要-neal-決定的事)：知識庫是每個 Team 一份還是全組織共用（每個 Team 一份時，還要選應用層還是權限層隔離）、能不能接受 Search 的費用（Dedicated 是固定月費，Serverless 按用量計費）、事件總結要不要真人確認，以及 c2 的 dev 探針。

## FA 現況（程式核對）

| 能力 | 現況 | 證據 |
|---|---|---|
| 私人記憶 | 每個 Agent 一個 scope，名稱只由 Agent 名算出（`scope_for`）。每回合最多召回 5 筆，每筆最多 600 字，合計最多 2000 字。召回時標上官方的三種類別：profile、episode、procedure。寫入時把真人原話（最多 8000 字）和最後回覆（最多 4000 字）送給 Foundry 自動抽取 | [程式] `SC/behavior_private_memory.py:67-71,77,139,447-449` |
| 私人記憶只用在真人回合 | 「Agent messages and scheduled inputs never recall or update」：排程或 Agent 來訊的回合不讀也不寫 | [程式] `SC/native_private_memory.py:6,137,150` |
| Team 記憶（Team note） | 只寫真人原話中、被 C5 選為候選的逐字片段。工具輸出、網頁、Agent 來訊都不能變成 note。每回合最多召回 3 則。只增不刪，更正就是真人新的說法 | [程式] `SC/native_team_memory.py:1-35,58,60`；ADR-0006:56-57 |
| Team Skills | 正文是 UTF-8，最多 8192 bytes。附檔最多 4 個。一次能選幾個由 `FA_SKILL_SELECTION_MAX` 決定，程式預設 4、硬上限 32，stage 和 dev 設 32。只有 Team 主人能批准，批准時綁定 sha256，Hosted 用 `read_skill` 讀批准版 | [程式] `SC/behavior_skill_draft.py:39`、`SC/m3_models.py:158-160`、`SC/m3_skills.py:25,28`；ADR-0014:49-56 |
| 助理起草 skill | 有 `save_skill_draft` 工具，助理可以寫草稿，由主人批准。**只限真人回合**：不是真人發起的回合呼叫它，會回 `NATIVE_SKILL_DRAFT_DISABLED` | [程式] `SC/behavior_capabilities.py:165`、`SC/native_skill_draft.py:84-85,108` |
| 對話附檔 | 每檔最多 10 MiB，只屬於附上它的那一則指令或對話，寫進該 Agent 的 Hosted session home | [程式] `SC/behavior_user_uploads.py:1-5,16` |
| Team toolbox 給助理哪些工具 | `team_grants` 只把 Team toolbox 預設版本裡 `type == "mcp"` 的項目變成工具。其他種類（例如 `file_search`、`azure_ai_search`）會保留在 toolbox，但不給助理 | [程式] `SC/team_mcp.py:379-387,661-683` |
| Team MCP 上限 | 每個 Team 最多 8 個 server，每個 server 的 `allowed_tools` 是 1～32 個 | [程式] `SC/team_mcp_wire.py:26,104` |
| 檢索型知識庫 | 沒有。`src` 裡沒有 `file_search`、`vector_store`、`azure_ai_search` | [程式] grep 無命中 |

和今天觀察到的現象對照：助理在新對話引用舊對話的結論，原因是私人記憶每回合會自動抽取 episode 並召回。這是設計上的行為，不是知識庫。

## 官方有哪些檢索能力

| 能力 | 官方說法 | 出處 |
|---|---|---|
| file_search 可以放進 toolbox、給 Hosted agent 用 | toolbox 表格的 File search 列兩欄都是「✅ Yes」。file-search 頁有「Hosted agents」段，第一句是「This sample creates the file-search toolbox」 | [文件][已抽查] `tools/toolbox`（Feature support）、`tools/file-search` |
| vector store 沒有身分隔離 | 「user isolation isn't supported. All users in the same project share access」 | [文件] `tools/file-search`（Dynamic vector store selection）。抽查時這段是抓取摘要，不是逐字看到，算半抽查 |
| vector store 上限 | 每檔最多 512 MB，每個 store 最多 10,000 檔 | [文件] `tools/file-search`（Vector stores） |
| file_search 在 private 網路 | 支援，走 private endpoint。網路隔離要 standard setup（自備 Storage、Cosmos、Search）和 project capability host。啟用 VNet 後，既有 vector store 要重建 | [文件] `how-to/configure-private-link`（Agent tools with network isolation）、`tools/toolbox-network-isolation` |
| AI Search 工具（`azure_ai_search`）可以放進 toolbox | toolbox 表格的「Foundry IQ」列兩欄都是 Yes。工具參數有 `project_connection_id`、`index_name` | [文件][已抽查] `tools/toolbox`、`tools/ai-search` |
| AI Search 工具用誰的身分 | 免金鑰時「use the system-assigned managed identity of the Foundry account」。要給它 Search Index Data Contributor 和 Search Service Contributor。同頁的疑難排解寫的是 project 的 managed identity，前後不一致。**沒有提到 agent identity** | [文件][已抽查] `tools/ai-search`（Prerequisites） |
| AI Search 金鑰驗證和 private 網路 | 「Key-based authentication isn't supported with private virtual networking.」 | [文件][已抽查] `tools/ai-search` |
| Foundry IQ 知識庫的 MCP 端點 | 端點是 `{search}/knowledgebases/{kb}/mcp?api-version=2026-11-01-preview`，只提供一個工具 `knowledge_base_retrieve`。connection 是 `RemoteTool`，`authType: ProjectManagedIdentity`。給 project MI 的角色是 Search Index Data Reader，寫入才需要 Contributor。**標 preview** | [文件][已抽查] `how-to/foundry-iq-connect` |
| Foundry IQ 是什麼 | 知識庫引用一或多個知識來源（Blob、SharePoint、OneLake、網路、既有 index），負責查詢規劃、平行檢索、重新排序，回答附引用。部分功能 GA、部分 preview | [文件] `concepts/what-is-foundry-iq` |
| Search 的 index 層權限 | 可以只把 Search Index Data Reader 或 Contributor 指派在某一個 index。「Currently, the Azure portal doesn't support role assignments at the index level」，要用 CLI、PowerShell 或 REST。indexer 不受這個限制，可以寫任何 index | [文件][已抽查] `search/search-security-rbac`（Grant access to a single index） |
| Search 在 private 網路 | 支援，走 private endpoint，要用 managed identity 而不是金鑰。indexer 要穿 private endpoint 時，要設 `executionEnvironment: "Private"`，自動產生的知識來源 indexer 不支援這個設定 | [文件] `how-to/configure-private-link` |
| Memory Store | preview。三種類別：user profile、chat summary、procedural。可以自動抽取，也可以逐筆 CRUD。每個 store 最多 100 個 scope，每個 scope 最多 10,000 筆。「VNet integration isn't supported」。費用只算底層的 chat 和 embedding 模型 | [文件] `concepts/what-is-memory`（子任務讀取，沒有抽查） |
| SharePoint 工具 | preview。只能用使用者身分（OBO），不在 toolbox 表格裡 | [文件] `tools/sharepoint`。不適合排程或無人值守 |

### 價格

- AI Search 和 Agent Service 的官方價格頁，2026-12-01 讀到的是「$-」佔位，沒有數字。
- file_search 的價格（每 GB 每天 0.11 美元、第一個 GB 免費；每 1,000 次呼叫 2.50 美元）只來自搜尋結果摘要，**未驗證**。
- repo 內 ADR-0011:541 記過「AI Search Basic 約 USD 74／月（AVM 預設 3 replica 時約 USD 221）」，那是 2026-10 的估算，不是這次讀到的牌價。
- 下表的金額都要等價格頁可讀後再核對。

## 四個做法比較

| | (a) 只用 Team Skills 放 runbook | (b) Foundry vector store＋file_search | (c) Azure AI Search（c1：toolbox 的 `azure_ai_search` 工具；c2：Foundry IQ 知識庫 MCP 掛成 Team MCP；c3：搜尋經 API 轉送） | (d) 沿用 Memory Store 做事件總結 |
|---|---|---|---|---|
| 解決什麼 | runbook 和 SOP（少量、要批准） | 大量文件全文檢索 | 大量文件檢索，有語意排序和引用 | 事件結束後留下總結、之後召回 |
| Team 隔離 | **權限層強制**：skill 存在 FA 的 Blob，經 API 讀取，API 依 agent 所屬 Team 核對 | **只有應用層**：官方頁寫同 project 共用所有 vector store。FA 只能靠 Team toolbox 釘住 `vector_store_ids` 來分開，風險和 #306 同一類 | 用 project 或 account MI 時**只有應用層**：一個 MI 讀得到所有 index。改用每個 Team 一個身分，再把 index 層角色只給該身分，就能做到**權限層**，但官方沒寫 `agentic-identity` 能接 Search 或知識庫 MCP [未驗證] | 私人記憶：每個 Agent 一個 scope，權限上整個 project 都讀得到（#306 例外，Neal 已接受）。private 模式改用 Cosmos、經 API，權限層強制（ADR-0011 §4） |
| 符合 ADR-0006「API 薄轉送、不刪除」嗎 | **符合**。已發布內容由 API 在主人批准後寫入，agent 只能讀。刪 skill 只是標記（ADR-0006 2026-11-22 補充） | **不符合**。上傳和刪除走 project 資料面，不經 API。官方說刪掉底層檔案會從所有 vector store 消失。要符合，就得新增「主人上傳 → API 只建立、不刪除」的路由，而且 API 要拿到能刪除的資料面權限 | **上傳可以符合，讀取不經 API**。上傳：原檔由 API 只建立一次、寫進 Blob（名稱用 sha256），indexer 再建 index；刪除要靠不給刪除權限，再加上 index 不跟著來源刪除（設定細節 [未驗證]）。讀取：c1、c2 都是 toolbox 用 project MI 直接查 Search，不經 API 薄轉送，屬於 ADR-0006 A3「能用 Entra 驗證的 connector」，每一項都要 Neal 批准（ADR-0006:193）。要讓讀取也經 API，就是 (c3)：API 用自己的身分查 Search，依 Agent 所屬 Team 選 index，比照 ADR-0011 §4(b) | **符合**。Team note 只建立、不更新或刪除。私人記憶由 Foundry 自動抽取 |
| 新雲端資源 | 無 | basic setup：無（由微軟代管儲存）。standard 或 private：自備 Storage、Cosmos、Search | AI Search 服務一個、Blob container、知識庫或 index、project connection，private 時再加 private endpoint | 無 |
| 新 IAM | 無 | basic：沿用 agent identity 的 Foundry User [推論]。上傳路由要 API 身分有資料面寫入權 [推論] | c2 照官方：project MI 拿 Search Index Data Reader；知識庫用到模型時，Search 的 MI 還要拿 Foundry 上的 Cognitive Services User。c1 照官方：account MI 拿 Index Data Contributor 加 Service Contributor（權限偏大）。逐 Team 隔離時，onboarding 要多指派 index 層角色，現在的 ABAC 委派只允許兩個角色，要改委派條件 | 無 |
| private 模式 | 可用（Blob 經 API） | 官方支援走 private endpoint，但網路隔離要自備資源的 standard setup。FA 的 private 模式建的 project capability host 是 Basic、不帶自備資源（ADR-0010:136），所以大概用不了 [推論] | 官方支援 private endpoint，要用 MI 不能用金鑰。FA 的 private 模式已經建 project capability host，MCP 走 VNet subnet 的前提成立（ADR-0010:52,136）。Search 的 private endpoint 和 DNS 能不能從 `snet-agents` 連到 [未驗證]。自動產生的知識來源 indexer 不支援 private 執行，要自己建 indexer | Memory Store 在 private 不能用。改用 ADR-0011 的 Cosmos 後端，只有 `user_profile` 和 `chat_summary` 兩類（ADR-0011:106） |
| 費用 | 0 | 儲存按 GB 每天計，加每次呼叫費（金額 [未驗證]） | Search 的 Dedicated 方案是固定月費（Basic 約 USD 74／月起，ADR-0011 的舊估算，[未驗證]）；Serverless 按用量計費，但 private endpoint 支援不明 [文件]，加語意排序和知識庫用的模型 token；private endpoint 約 USD 7～8／月 | 只有抽取用的模型 token |
| FA 程式改動 | 0。要不要另做「批次匯入 Markdown 成 skill」看需要 | **M～L**：`team_grants` 要接受非 MCP 的 toolbox 項目，還要批准設定、上傳路由、批准綁定 hash 的紀錄。toolbox 的 MCP 端點是否把 file_search 當一般工具交給 FA 的橋接 [未驗證] | **c2 約 0 [推論]**：沿用 Team MCP，只要部署線先建好 Entra 型的 connection，和 Azure MCP 做法 B 一樣。`server_url` 可以帶 `?api-version=…` 這種一般查詢參數（`SC/team_mcp_wire.py:90-92`）。**c1 是 M**：同 (b)，要讓 `team_grants` 認得非 MCP 項目。**c3 是 M**：API 新增搜尋轉送路由和 Hosted 端工具。三者都另外需要「主人上傳 → API → Blob」的路徑（M） | **M**：排程或告警回合結束時產生總結、寫入記憶，要新的寫入路徑，還要修訂 ADR-0006 和 TN-1 |
| 內容生效要不要批准（界線 6） | 要。主人批准指定版本和 sha256 | 檔案一上傳就能被檢索。沒有 FA 紀錄時，證明不了是主人批准了哪個版本（比照 ADR-0014 決定 2：入口網站操作不算批准） | 同左。要靠「只有經 API 上傳、記下 sha256 的檔案才建 index」來補 | 記憶是資料，不是指令。自動寫入時，總結裡的工具輸出也會被當成歷史資料召回 |
| 主要風險 | 8 KB 上限；檢索靠模型挑名稱；PDF 要先轉成文字 | 跨 Team 讀取只能靠 FA 自律；刪除會波及所有 store | preview；Dedicated 有固定月費，Serverless 的 private 支援不明；身分只有 MI 時 Team 隔離和 Azure MCP 做法 B 一樣弱 | 把被提示注入污染的工具輸出存進長期記憶 |

### (a) 只用 Team Skills 放 runbook

- **做法**：主人把 runbook 寫成 Team Skill（或用 ADR-0014 從 toolbox 匯入），批准後選給「SRE 助理」。缺口清單第 14 項的 AKS skill 已經這樣做，在 dev 用 3 個真模型回合驗過（見缺口清單）。
- **好處**：
  - 今天就能用。
  - 批准綁定的就是助理真正讀到的那份內容（ADR-0014:56）。
  - Team 隔離由 API 強制。
- **限制**：
  - 正文最多 8 KB，附檔最多 4 個，一次最多選 32 個。
  - 助理靠名稱和用途說明挑 skill 讀，不做全文檢索。runbook 很多、或要從長篇 PDF 找一句話時就不夠用。
- **判斷**：當第一步，不必等其他做法。

### (b) Foundry vector store＋file_search

- **做法**：把 runbook 上傳到 vector store，掛進 Team toolbox 的 `file_search`。
- **問題**：
  - 官方 file-search 頁在「動態選擇 vector store」一段寫，同一 project 的使用者共用所有 vector store（抽查時讀到的是頁面摘要，不是逐字原文）。FA 每個 agent identity 都有 project 範圍的 Foundry User（ADR-0006:50），所以任何 Agent 在權限上都讀得到別的 Team 的 vector store。
  - FA 的 Team toolbox 只把 MCP 項目交給助理（`SC/team_mcp.py:379-387`），要改程式。
  - 上傳和刪除不經 API，不符合「不刪除」。
- **什麼時候值得**：全組織共用、內容不敏感的文件（例如公開的 Azure 文件精選）。這時可以比照 WebIQ，放進組織 toolbox `fa-org-tools`（ADR-0006:198 已接受組織共用不需要 Team ACL）。不建議當 Team 知識庫。

### (c) Azure AI Search（建議中期用 c2）

- **c2 的做法**：
  1. 部署線建 Search 服務和一個知識庫，來源是一個 Blob container。
  2. 在 project 建一個 `RemoteTool`／`ProjectManagedIdentity` connection 指向知識庫 MCP 端點。
  3. Team 主人在工作台的 Team MCP 選這個 connection，加一個 server，`allowed_tools` 只放 `knowledge_base_retrieve`，`require_approval: never`（唯讀）。
- **為什麼 FA 幾乎不用改**：
  - Team MCP 已經接受不帶金鑰的 `ProjectManagedIdentity` connection（缺口清單「為什麼不用新寫 connector」，`SC/team_mcp.py:41-43,539-545`；connection 類型 `remotetool` 已在允許清單，正好是知識庫 MCP 用的 `RemoteTool`）。
  - 工具名稱長度沒問題（#1357 後上限 64 字元）。
- **Team 隔離**：
  - project MI 只有一個。多個 Team 時，這種 connection 會列給每個 Team 選（`SC/team_mcp.py:544`），和 Azure MCP 做法 B 一樣只適合單 Team 或組織共用。
  - 要做到權限層的逐 Team 隔離，有三條路：
    - **c3（有前例，建議）**：Hosted 不直連 Search，改由 API 轉送搜尋。API 依呼叫者的 agent 身分查出 Team，只查該 Team 的 index。只有 API 的身分拿 Search Index Data Reader。這和 ADR-0011 §4(b) 處理 private 記憶的方式相同，Neal 已接受過這個形狀。代價是 M 的程式，以及每次搜尋多一段 Hosted→API。
    - 每個 Team 一個知識庫、一個 index，connection 改用 `agentic-identity`，把 index 層的 Search Index Data Reader 只給該 Team 的 agent identity。官方沒寫知識庫 MCP 能不能接 agent identity [未驗證]。onboarding 也要多指派這個角色，要改 ABAC 委派條件。
    - 每個 Team 一個 Search 服務或一個 project（貴）。
- **上傳路徑**：
  - 為了符合界線 3、5、6，原檔要經 API 建立一次（名稱用 sha256），寫進該 Team 的 Blob 前綴。
  - 主人在工作台批准後才放進知識庫來源。這段是新程式，大小 M，可以參考對話附檔（ADR-0013）的上傳和 hash 做法。
  - 第一階段也可以先由部署線手動放檔，只驗證檢索品質。
- **c1（toolbox 的 `azure_ai_search` 工具）**：要改 `team_grants`，官方給的角色也偏大（要 Contributor）。不如 c2。

### (d) 沿用 Memory Store 做事件總結

- **今天已經有的**：真人回合結束後，Foundry 會自動抽取 episode（`chat_summary`）。所以真人和助理一起處理過的事件，之後會被召回。今天看到的「新對話引用舊結論」就是這個。
- **今天沒有的**：
  - 排程、告警或 Agent 轉交的回合不讀也不寫記憶（`SC/native_private_memory.py:6`）。無人值守處理的事件不會留下記憶。
  - Team note 只收真人原話。助理寫的總結進不去。
- **要補的話，有兩種形狀**（見下一節）。
- **容量**：Memory Store 每個 store 最多 100 個 scope（子任務讀取，沒有抽查）。FA 每個 Agent 一個私人 scope，每個 Team 一個 Team scope，共用同一個 store。Agent 和 Team 加起來超過 100 會撞到上限，這和知識庫無關，但值得另外記一筆 [推論]。

## 事件自動總結：自動寫入還是真人確認

| | 自動寫入 | 真人確認（建議） |
|---|---|---|
| 做法 | 排程或告警回合結束時，助理產生總結，直接 `create` 一筆 `chat_summary` 到私人 scope 或 Team scope | **不用改程式就能做**：排程結果回到原本批准的對話。#1355 已合併，dev 跑通一次，還沒上 stage。主人看完，在同一段對話說「把這次的總結寫成 runbook 草稿」。這是真人回合，助理可以用 `save_skill_draft` 起草，主人在工作台批准後成為 Team Skill；這一回合的私人記憶也會照常自動抽取 episode。**之後可以做**：讓排程或告警回合自己起草（見「新程式」） |
| 界線 6 | **衝突**。總結的材料主要是工具輸出（Azure 查詢結果、log），屬於外部資料。TN-1 和 ADR-0006:56 規定 Agent 來訊、工具輸出、網頁內容不能成為 note。自動寫入等於讓工具輸出長期留在記憶裡，被提示注入污染的內容也會跟著留下 | **符合**。內容要生效，必須由有權的人批准指定版本。草稿不會自動生效 |
| ADR 改動 | 要修訂 ADR-0006（Team note 來源）和 TN-1，或者另開「事件記憶」的新型別 | 今天的形狀不用改。讓無人值守回合也能起草時，要說明為什麼這不違反 `save_skill_draft`「只來自真人原始請求」的設計（草稿本身不生效） |
| 新程式 | M：排程或告警回合的完成 hook、總結 prompt、只建立一次的寫入，private 模式還要走 Cosmos 路由 | 今天的形狀：0。讓排程或告警回合自己起草：S～M。`save_skill_draft` 現在遇到不是真人發起的回合，會回 `NATIVE_SKILL_DRAFT_DISABLED`（`SC/native_skill_draft.py:84-85`），要放寬這個檢查；草稿的來源欄位、HITL 會不會出卡也要一起看 [未驗證] |
| 會不會漏 | 不會漏，但會累積噪音。官方 Memory Store 不提供自動過期以外的清理（FA 也不刪除） | 主人沒回來看就不會有總結。排程結果仍留在原對話，事後可以補 |
| 和 SRE Agent 的差別 | 接近 SRE Agent 的 session insight（thread 靜止 30 分鐘後自動產生） | 比 SRE Agent 嚴格；換來的是界線 6 不用改 |

我的建議：第一版用真人確認，而且先用今天就能做的形狀。告警入口（缺口 4）和通知（缺口 7）上線後，主人比較容易及時看到結果，到時再評估兩件事：讓無人值守回合自己起草 skill 草稿；或把「唯讀查詢結果的總結」寫進**私人** scope（只影響該 Agent，不擴散到 Team），這需要修訂 ADR-0006。

## 建議路線

1. **現在**：用 (a)。把常用 runbook 寫成 Team Skill。事件總結由主人在排程結果的原對話裡要助理用 `save_skill_draft` 起草，主人再批准。不用新資源，也不用改程式。
2. **需要大量文件檢索時**：先在 dev 做 c2 探針，用部署線手動放幾份 runbook，驗證以下幾件事：
   - Team MCP 接知識庫 MCP 端點能不能用。
   - 中文檢索品質。
   - 延遲。
   - private 模式能不能連到。

   通過後再寫 ADR，定案上傳路徑和 Team 隔離方式。
3. **不做**：(b) 不做 Team 知識庫；(d) 的自動寫入第一版不做。

## 要 Neal 決定的事

1. **知識庫是每個 Team 一份，還是全組織共用？**
   - 全組織共用時，用 project MI 就可以，可以比照 WebIQ 放組織 toolbox，Team 隔離不是問題。
   - 每個 Team 一份時，要再選隔離方式：
     - 接受「只有應用層隔離」（c2，和 #306 同一類風險，程式約 0）；或
     - 做到權限層（c3，搜尋經 API 轉送，程式 M，有 ADR-0011 的前例）。
2. **能不能接受 AI Search 的費用？** Dedicated 是固定月費：Basic 約 USD 74／月起，另加 private endpoint，金額還要對價格頁。Serverless 按用量計費，但官方沒寫它支不支援 inbound private endpoint，FA 的 private 模式能不能用要再驗。不能接受的話，知識庫就停在 (a)。
3. **事件總結要不要真人確認？** 建議要（見上一節）。如果要自動寫入，要同意修訂 ADR-0006 和 TN-1 的「工具輸出不能成為記憶」。
4. **c2 的 dev 探針**：要建 Search 服務、Blob container、知識庫、project connection，並把角色給 project MI。這些都是新雲端資源和 IAM，超出 dev 的常設同意，要另外批准。費用估計：Search Basic 按時計，跑一天幾美元 [推論]；也可以先試 Free 層，但 Free 層不支援 private。

## Verified against

- 程式基準：`origin/main` `88e1b921`（含 #1355、#1357）。行號都以這個 commit 為準。
- 已讀程式：見「FA 現況」表裡每一列的出處。
- 實際驗證：未執行。只讀了程式和官方文件，沒有跑測試，沒有任何雲端操作。
- 證據與限制：見下一節。

## 沒驗證到的項目

- 知識庫 MCP 端點能不能掛進 toolbox，讓 Hosted agent 透過 toolbox 呼叫。官方範例只有 prompt agent。
- 知識庫 MCP 或 `azure_ai_search` 能不能用 `agentic-identity`（agent 自己的身分）呼叫。
- toolbox 的 MCP 端點會不會把 `file_search`、`azure_ai_search` 列進 `tools/list`，交給 FA 的橋接。toolbox 頁只寫了 File Search 的結果在 `result.content[].resource._meta`。
- file_search 在 FA private 模式（Basic project capability host，ADR-0010:136）能不能用。官方寫網路隔離要 standard setup，我推論不能，沒有實測。
- Search 的 private endpoint 能不能從 FA private 模式的 `snet-agents` 連到。
- AI Search、file_search、Agent Service 的實際價格（價格頁是佔位符）。
- Memory Store「每個 store 100 個 scope」的上限，只由子任務讀到，沒有抽查。
- 如果放寬 `save_skill_draft` 讓排程回合也能用，HITL 會不會出卡、會不會在 600 秒後過期。今天排程回合直接被拒，不會走到 HITL。
- 中文文件的檢索品質（Search 的語意排序、知識庫的查詢規劃）。
- 本機沒有 `microsoft-foundry` skill，沒有讀它的子文件（同缺口清單）。

## 參考

官方（2026-12-01 讀取，基底 `https://learn.microsoft.com/en-us/azure/`）：

- `foundry/agents/how-to/tools/toolbox`
- `foundry/agents/how-to/tools/file-search`
- `foundry/agents/concepts/vector-stores`
- `foundry/agents/how-to/tools/ai-search`
- `foundry/agents/concepts/what-is-foundry-iq`
- `foundry/agents/how-to/foundry-iq-connect`
- `foundry/agents/how-to/tools/toolbox-network-isolation`
- `foundry/how-to/configure-private-link`
- `foundry/agents/concepts/what-is-memory`
- `foundry/agents/how-to/tools/sharepoint`
- `search/search-security-rbac`
- `search/search-sku-tier`
- 價格頁（讀到佔位符）：https://azure.microsoft.com/en-us/pricing/details/search/ 、https://azure.microsoft.com/en-us/pricing/details/foundry-agent-service/

repo 內：

- [AGENTS.md](../AGENTS.md) 界線 3、5、6
- [ADR-0006](adr/0006-team-trust-boundary-grokbot-mode.md) 第 1 節已知例外、第 3 節、A3
- [ADR-0010](adr/0010-azd-private-network-option.md)
- [ADR-0011](adr/0011-private-mode-cosmos-memory.md) §1、§4、費用、Neal 的決定
- [ADR-0013](adr/0013-chat-file-attachments-10mb.md)
- [ADR-0014](adr/0014-team-toolbox-skills.md)
- 缺口清單：總協調工作階段共用筆記中的 `fa-vs-azure-sre-agent-gaps.md`，不在 repo 內
