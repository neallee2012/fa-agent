# 每個 Team 一台 Azure MCP（做法 A）

狀態：**提案（草稿，待 Neal 決定）**｜提出日期：2026-12-01 +08｜第 2 版（2026-12-09 補第 8 節「冷啟動」）。本文只是設計，不授權部署、建立或修改任何雲端資源、Entra 物件或權限。

標示說明：

- [原始碼]：讀過的本 repo 程式，基準見文末。
- [文件]：Microsoft Learn 明寫，URL 見「依據」。
- [dev 實測]：2026-12-01 在 dev 的實測，摘要見文末「核對基準」。
- 兩個標示用「／」或「＋」連在一起時，前一個是依據，後一個是限制或補充。例如 [文件／未驗證] 表示文件有寫，但細節沒有驗證。

名詞：

- **做法 A**：每個 Team 一台 Azure MCP，本 ADR 的提案。
- **做法 B**：一台 MCP 加 project 共用身分，也就是 dev 現在的做法。
- **做法 C**：在 VM 裝 az，把憑證交給 shell。不採用，理由見「不做」。
- **P1**：2026-12-01 在 dev 用做法 B 做的互動查詢驗證。**P2**：同一天的排程無人值守驗證。兩者的摘要都在「核對基準」。
- [推論]：依前述推得，尚未實測。
- [未驗證]：查不到官方文件，也沒有實測。

## 背景

FA 要對齊 Azure SRE Agent 的維運能力，第一步是讓助理能唯讀查 Azure。2026-12-01 在 dev 用「做法 B」驗證通過 [dev 實測]：

- 一台共用的官方 Azure MCP Server 跑在 ACA `ca-fa-azmcp-dev`，啟動參數 `--read-only --namespace monitor/resourcehealth/group/subscription`，之後加了 `aks`。
- Foundry project connection `azmcp-dev-pmi` 用 ProjectManagedIdentity。
- 經 Team MCP 接給 dev Team，整個 server 設 `require_approval: never`。加了 `aks` 之後，server 的 `tools/list` 是 28 個工具（toolbox v9）；PR #1357 之後是 toolbox v10。
- 真模型回合答對資源清單，KQL 查詢也正確。寫入工具不在工具清單裡，請助理重啟時，它也沒有改用別的方法。7 筆呼叫都有批准稽核紀錄。PR #1357 放寬工具名稱上限後，49 字元的長名稱工具也能呼叫。
- 排程回合在沒有真人時照常執行：每日排程在原對話跑完，4 次 Azure MCP 呼叫都由 `toolbox_never` 放行，沒有出批准卡。

做法 B 的問題是隔離：

- project managed identity 是整個 project 共用的 [文件]。
- 多 Team 時，`ProjectManagedIdentity` 這類不帶金鑰的 connection 會列給每個 Team 選（`team_mcp.py:41-42`、`:540-546`）[原始碼]。
- 結果是任何 Team 的助理都能用同一台 MCP、同一組 Azure 讀取權限，違反 AGENTS 第 4 條「資料不跨 Team」。

ADR-0006 A3 對「能用 Entra 驗證的 connector」的規定是「第一版不做，之後要直連時，每一項都要 Neal 批准」。本 ADR 就是那一項的申請內容，A3 的修訂草稿見最後一節。

## 決策（提案）

每個要用 Azure 查詢的 Team 各有一套獨立資源。Team 之間不共用 MCP server、Azure 身分或 Entra app。

### 1. 每個 Team 的資源

| 資源 | 內容 | 隔離靠什麼 |
|---|---|---|
| ACA `ca-fa-azmcp-<team短碼>` | 官方 Azure MCP Server，image 用 digest 固定，`--read-only`＋namespace 篩選，`minReplicas 1`（理由見第 8 節）。可以共用同一個 Container Apps 環境 | 每 Team 一個 app，各自的 revision 與參數 |
| UAMI `id-fa-azmcp-<team短碼>` | 掛在該 ACA 上，MCP server 用它呼叫 Azure | 這個身分只屬於這個 Team |
| Azure RBAC | UAMI 只在 **Team 主人指定的 RG** 上有 Reader、Monitoring Reader、Log Analytics Reader。AKS 另外加 `MC_…` 節點 RG 的 Reader | 權限範圍只有該 Team 的 RG；直接指派給 UAMI，不經群組 |
| Entra app registration（每 Team 一個） | identifier URI 當 audience；一個 app role，`allowedMemberTypes` 含 `Application` | 只有被指派 app role 的 agent identity 拿得到帶 `roles` 的 token |
| app role 指派 | 指派給**該 Team 每一位助理**的 agent identity（Graph `appRoleAssignedTo`），不指派給 blueprint 或 project MI | 別 Team 的助理沒有這個 role |
| project connection | `RemoteTool`、auth type `agentic-identity`、`audience` 是該 Team app 的 identifier URI | 由呼叫的那位助理自己的身分取 token |
| Team MCP server | 主人在工作台選這個 connection 加進 Team toolbox `fa-team-{team}`，設定 `allowed_tools` 與 `require_approval` | 現有 Team MCP 流程，不改程式 |

為什麼每個 Team 要有自己的 Entra app：

- 多 Team 時，`agenticidentity` 被當成「安全」類型，每個 Team 都看得到、也選得到別 Team 的 connection（`team_mcp.py:41-42`、`:540-558`）[原始碼]。
- 所以 Team B 的主人可以把 Team A 的 connection 加進自己的 toolbox。
- 擋住這件事要同時成立三個條件：
  1. 每 Team 一個 audience；
  2. token 是呼叫那位助理自己的；
  3. MCP server 真的檢查 `roles`。
- 任何一項不成立，隔離就破了。條件 2 和 3 都還沒在 dev 驗證，見「待驗」第 1、2 項。
- 改工作台，只列出自己 Team 的 Entra connection，是可選的加強，不是前提。

### 2. `--read-only`、namespace 與 `require_approval: never`

工具設成 `never`，代表助理呼叫時不出批准卡，排程回合也能無人值守執行。這只在下列前提**同時**成立時可以接受：

1. **server 以 `--read-only` 啟動。** 官方說明是設了就「不允許寫入操作」[文件]。官方沒有寫它是靠過濾工具清單做到的 [未驗證]。dev 的觀察是：開了這個參數後，`tools/list` 少了 `monitor webtests createorupdate`、`monitor ingestion upload` 這兩個寫入工具，剩下的 26 個工具都標 `readOnlyHint=true` [dev 實測]。
2. **namespace 只開需要的類別。** 第一版開 `monitor`、`resourcehealth`、`group`、`subscription`、`aks`。
3. **工具一個一個列出，不用 namespace 模式。**
   - 官方只列了 mode 的名稱（`namespace` 是預設，另有 `consolidated`、`all`、`single`），各 mode 的確切行為沒有寫 [文件／未驗證]。
   - 一種說法是（出自 Azure SRE Agent 對照筆記，沒有進 repo，未核對原頁）：namespace 模式下，一個工具代表整個 namespace。那樣 FA 的 `allowed_tools` 就無法逐一篩選，`never` 是否安全只剩 `--read-only` 一層 [推論]。
   - P1 的 `tools/list` 列出 26 個個別工具 [dev 實測]，但 P1 紀錄的參數裡沒有 mode，實際跑哪個 mode 沒有記錄 [未驗證]。
   - 所以部署時明確指定會列出個別工具的 mode，並列入下方讀回項目。
4. **`allowed_tools` 只放讀取工具。** 每個 server 1～32 個（`team_mcp_wire.py:104`），每 Team 最多 8 個 server（`team_mcp_wire.py:26`），工具名稱上限 64 字元（`team_mcp_wire.py:31`）[原始碼]。超過 32 個工具就拆成兩個 server。

**部署時要讀回的項目。** 少一項就不能設 `never`：

- ACA 目前 revision 的 args 含 `--read-only`，namespace 與 mode 都與預期相同。
- image digest 與記錄的相同。
- `tools/list` 的每個工具都在已知的讀取清單裡，而且標 `readOnlyHint=true`。
- toolbox 預設版本裡，這個 server 的 `require_approval` 與 `allowed_tools` 與申請時相同。

換 image 版本時要重讀一次，因為新版本可能新增工具。

**排程回合。** 程式寫的是：MCP 工具的 toolbox 設定在 Auto Review 之前就決定，`never` 直接放行，不看有沒有真人在場（`native_hitl_runtime.py:595-603`）[原始碼]。2026-12-01 已在 dev 實測確認：排程回合的 4 次呼叫都由 `toolbox_never` 放行，沒有出卡 [dev 實測]。這次測的是做法 B。`never` 放不放行由 FA 的 toolbox 設定決定，與 connection 用哪種身分無關，所以換成做法 A 後結論不變 [推論]。

### 3. Onboarding 要多的步驟

**建 Team 時，每 Team 一次。** 由部署線執行，每一步都是雲端資源、Entra 或 IAM 寫入，要 Neal 批准：

1. 建 UAMI、ACA，並設定 RG 範圍的 RBAC。
2. 建 Entra app registration 與 app role。
3. 建 `agentic-identity` connection。
4. 讀回第 2 節列的項目。
5. Team 主人在工作台把 server 加進 Team MCP。

**每加一位助理。** 現在的 onboarding 只做兩件 ARM 寫入：

- 只指派兩個 Azure 角色：`ROLES = (FOUNDRY_USER, OPENAI_USER)`（`behavior_agent_setup.py:35-37`）[原始碼]。
- stage API 的委派用 ABAC 條件限死，只能新增這兩個角色、只能給 ServicePrincipal、不能刪除（`infra/shared-context/stage-onboarding-delegation.bicep` 的 `condition`）[原始碼]。

app role 指派走 Microsoft Graph，不是 ARM 角色指派，所以不在這條 ABAC 委派的範圍內。要自動做，API 的身分需要 Graph 權限 `AppRoleAssignment.ReadWrite.All`（加上 `Application.Read.All`）[文件]。這是整個租戶層級的權限，能替任何 service principal 指派任何 app role [推論]。因此兩個選項要 Neal 選：

| 選項 | 做法 | 取捨 |
|---|---|---|
| a. 手動（建議第一版用） | 新助理建好後，由部署線用 Graph 指派 app role 並讀回，每次經 Neal 同意 | 不增加 API 的權限；新助理要等這一步才查得到 Azure。符合 A3「每一項都要 Neal 批准」 |
| b. 自動 | API 取得 `AppRoleAssignment.ReadWrite.All`，「＋」建助理時順便指派 | 體驗順，但這個權限沒辦法像 ABAC 那樣限定 role 或 app，等於把租戶層級的授權能力交給 API |

不採 blueprint 繼承：

- 官方的「可繼承權限」只適用 multi-instance blueprint，而且 blueprint 下所有 agent identity 都會拿到。這一點來自依據第 4 項，尚未逐字核對 [推論]。
- Foundry 每建一個 agent 就配一個 blueprint。這一點同樣未逐字核對 [推論]。
- 所以繼承既省不了每位助理一次的步驟，也無法依 Team 劃分。

助理的 oid 已經登錄在門禁 C 的 registry（ADR-0006 PR3）[原始碼]，可以直接拿來指派。

### 4. 撤權與 token 快取

| 撤什麼 | 多久生效 | 依據 |
|---|---|---|
| 從 Team toolbox 拿掉這個 server（工作台改 Team MCP） | 新回合幾十秒內：grants 快取 `GRANTS_SECONDS = 30`（`team_mcp.py:53`） | [原始碼] |
| ACA 停掉或關 ingress | 立即，請求連不上 | [推論] |
| 拿掉 UAMI 的 RBAC（直接指派） | ARM 快取，最多約 10 分鐘 | 10 分鐘 [文件]；直接指派不受 token 快取影響 [推論]，官方只說經群組指派會受影響 |
| 拿掉 agent identity 的 app role | app role 寫在 token 的 `roles` 裡，舊 token 到期前仍有效。官方說 managed identity 的 token 由後端快取「約 24 小時」，角色變更可能要數小時才生效，且無法強制提前更新。agent identity 有沒有同樣的快取 | managed identity 部分 [文件]；agent identity [未驗證] |

結論：

- 緊急撤權用前三種，不要靠拿掉 app role。
- 反方向也一樣：新指派的 app role 可能要等一段時間才生效。ADR-0006 第 287 行記錄過 stage 補角色後「時好時壞」。所以新助理第一次查 Azure 失敗時，先看指派時間，不要急著重做。

### 5. 何時從做法 B 換到 A

下列任一件事發生前，要先換成 A：

1. dev 或 stage 的 `FA_TEAM_MCP_SINGLE_TEAM` 要改成 `0`（目前兩邊都是 `1`，見 `deploy/dev/dev.json:113`、`deploy/stage/stage.json:118`）。
2. dev project 要加入第二個 Team。
3. stage 要接 Azure MCP。

在那之前，dev 的 `azmcp-dev-pmi` 可以留著給後續 dev 驗證用。

### 6. stage private 模式的可達性（待驗）

官方文件 [文件]：

- toolbox 沒有自己的網路資源，助理經 project private endpoint 存取它。
- MCP 工具在網路隔離的 project 下可用，流量經你的 VNet subnet，能連到該 subnet 連得到的資源。
- 經 VNet 呼叫 Foundry 以外的工具端點之前，project 層級要有 capability host。

FA 的 `private` 模式已經建了 project capability host，WebIQ MCP 在 private 環境也呼叫成功（ADR-0010 第 138、146 行）[原始碼／既有實測]。

**沒有驗證的：**

- 只開內部 ingress 的 ACA 能不能被 toolbox 連到 [未驗證]。
- 該 ACA 環境的 private DNS 要怎麼設 [未驗證]。
- Hosted 的 token 端點是平台的 IP 端點；agent identity 換 token 需要的 Entra 端點在 BYO VNet 下是否通。官方要求防火牆放行 AzureActiveDirectory service tag [文件]，但沒有實測。

stage 接 Azure MCP 前，要在 private 的 dev 環境或探針驗過這幾項。

### 7. 費用

ACA consumption [文件]：

- 縮到 0 個 replica 時不收資源費。
- 每個訂用帳戶每月有免費額度：180,000 vCPU 秒、360,000 GiB 秒、200 萬次請求。
- 只有從環境外進來的請求才計次數。

第 1 版的想法是 `minReplicas 0`，只在查詢時才付費 [文件＋推論]。第 8 節的實測顯示冷啟動會讓整個回合拿不到工具，所以改成 `minReplicas 1`，費用估算見第 8 節。

另外的成本：

- Container Apps 環境若掛 private endpoint，會收 Dedicated plan 的管理費，不論用哪種 plan [文件]。
- Log Analytics 的查詢費依各 workspace 計。
- 這些都不在 FA 用量帳本裡，跟模型用量分開。建議把它當作外部成本，記在費用文件 [推論]。

實際單價：官方價格頁抓到的是空白佔位字串 [未驗證]；第 8 節改用 Azure retail prices API 的數字。

### 8. 冷啟動：toolbox 後面的 MCP 保留一台（2026-12-09 補充）

本節的 [stage log] 表示只讀 stage 的 log，沒有在 stage 操作。原始時間線放在工作階段筆記，沒有進 repo。

**發生什麼。** 2026-12-09 13:42（台北）dev 的 ca04 告警回合，助理整個回合都用不到 azmcp：沒讀 Activity Log 和 Log Analytics，也沒提出修復 [dev 實測]。

**工具清單由誰、在什麼時候取得。**

- 取清單的是 FA 的 Hosted 程式，不是 SDK。固定版 Copilot SDK 的 HTTP MCP 設定只收固定 header，所以 `native_toolbox.py` 自己對 Foundry toolbox 送 `initialize`、`tools/list`。前一句的依據是 FA 程式裡的註記（"as of SDK 1.0.13"），不是 SDK 原始碼 [原始碼]。
- 時機：每個回合在模型開始前 bind 一次。同一個程序已列過的 toolbox 版本沿用清單，不再列 [原始碼]。
- toolbox 再轉給它的每個來源，來源端看到的 client 是 `ToolServer 1.0.0.0`。同一個 toolbox 版本的來源會在同一次列表裡先後被叫醒：12-03 22:48 的一次列表，在約 41 秒內叫醒了 4 台 min 0 的 ACA [dev 實測]。
- FA 的上限：每次交換 60 秒（`_LIST_SECONDS`），整個列表 90 秒，工具呼叫 120 秒（`_CALL_SECONDS`）[原始碼]。
- 同一回合不會再列。列不出時，整個 toolbox 版本這回合只回「無法使用」（Neal 2026-10-10），並記 60 秒退避。只有「清單缺工具」與 Connect 卡會再列一次 [原始碼]。模型說「本回合 azmcp 無法列出工具」，就是照這個描述回答。

**根因：冷路徑比 FA 的上限長。** 12-09 的時間線（UTC）[dev 實測]：

| 時間 | 事件 |
|---|---|
| 05:42:48.9 | 回合開始 bind toolbox |
| 05:42:49.8 | `ca-fa-azmcp-dev` 從 0 擴到 1 |
| 05:43:14.7 | app 開始 listen |
| 05:43:49.5 | FA 記 `tools/list ... reason=deadline`（60.5 秒），模型在沒有 toolbox 的情況下開始 |
| 05:44:40.4 | 第一批請求才進 app（listen 之後 86 秒）：一個以 499 結束（client 已離開），另一個 initialize 成功 |
| 05:44:46.7 | 列表完成。FA 這時沒有在列，所以這是 toolbox 自己重送的 [推論]；這個回合已經不會再列 |

從擴容到列完約 117 秒，FA 只等 60 秒。

**呼叫也會碰到。** 程序裡已經有清單時，冷啟動落在工具呼叫上 [dev 實測]：

- 12-08 06:49，FA 的兩筆 `tools/call` 在 120 秒時 deadline（06:51:17）。
- 06:51:20.2，也就是 FA 已經回報失敗之後，azmcp 開始執行兩筆 `tools/call`，各跑約 10 秒完成。這兩筆應該就是原本那兩筆，由 toolbox 重送 [推論]；模型新送的呼叫是 06:51:23.7 才到。
- 也就是說，FA 回報「結果不明」之後，呼叫仍可能真的執行。唯讀工具沒有影響。寫入工具（例如 aksmcp-write）正是 AGENTS 第 7 條「不換 ID 重送」要防的情況，FA 不重送是對的。

**多常發生。**

- `ca-fa-azmcp-dev` 9 天內從 0 擴容 76 次。到第一個請求進 app：p50 23 秒、p90 39 秒，7 次 ≥ 45 秒，最長 204 秒 [dev 實測]。
- 慢的原因有兩種：
  - 拉 image 或排程慢：擴容到 listen 最長 199 秒 [dev 實測]。
  - listen 之後請求遲遲不進來：只有 2 次（69 秒、86 秒），正好是兩次出事的時候。這段卡在 ACA ingress 還是 toolbox 的上游逾時與重送，log 看不出來 [未驗證]。
- FA 端：dev 冷列表花 25～55 秒很常見，14 天內兩次 deadline（12-03 fa-context-b、12-09 fa-context-a）[dev 實測]。
- stage：
  - stage project 的 connection `azmcp-stage-pmi` 指向的是 **dev 的 `ca-fa-azmcp-dev`**（2026-12-09 讀回 project connections）。stage 自己沒有 azmcp。
  - fa-stage-a 12-03 00:08 的 deadline，以及 12-04 00:08、07:20 兩次 52～54 秒的 bind，時間都緊接在 dev azmcp 從 0 擴容之後（12-03 00:07:17、12-04 00:07:17、12-04 07:19:58）[stage log＋dev 實測]。所以 stage 也在等 dev 那台冷啟動 [推論]。
  - 另外 3 次 51～55 秒的 bind（12-05 05:41、12-06 00:08、12-08 00:31）緊接在 `ca-fa-aksmcp-read-stage` 或 `-write-stage` 從 0 擴容之後 [stage log]。aksmcp 沒有請求層級的 log，azmcp 的延遲數字不能直接套用到它。
- 所以第 1 節的每 Team 一台，在 `minReplicas 0` 下一定會碰到同樣的問題：一個 Team 的 toolbox 後面來源越多，越容易有一台是冷的，而一台冷就拖住整個 toolbox 版本 [推論]。

**三種做法比較。**

| 做法 | 擋得住什麼 | 代價 |
|---|---|---|
| A. toolbox 後面的每個 MCP 都設 `minReplicas 1` | 列表與呼叫兩條路「從 0 擴容」的冷啟動都沒了；換 revision、平台重排 replica 時仍可能冷 [推論]；不改程式 | 費用見下方，Team 越多越貴 |
| B. 延長 FA 上限，或在接點重試 `tools/list` | 只擋列表。12-09 要等約 120 秒，204 秒那次仍不夠；來源冷的時候，互動回合也要等那麼久才開始。重試要第二次剛好趕上才有用；呼叫路徑的寫入工具不能重送 | 要改程式，仍會漏 |
| C. 回合開始前先暖機 | 現有的打字預熱看到程序裡已有清單就回 `kept`，不會碰到來源；告警、排程回合也沒有打字。要真的暖機就得每回合重列，每回合多一次 toolbox 往返；而且告警一進來就會 bind，暖機最多只能提早幾秒 | 要改程式，幾乎提早不了 |

官方 ACA 冷啟動頁給的也是這兩條路：一是 client 端容忍延遲並重試，二是在使用前先叫醒 app（依據第 19 列，是搜尋摘錄，可信度視同 [推論]）。FA 的寫入工具不能重試，回合也不適合等兩分鐘，所以選讓它不冷。

**建議。**

1. 通用原則，不分資源類型：**接在 Team toolbox 後面、服務助理回合的 MCP，一律 `minReplicas 1`。** 第 1 節的表格已經改成這樣。
2. stage：`ca-fa-aksmcp-read-stage`、`ca-fa-aksmcp-write-stage` 從 0 改成 1。`ca-fa-feed-stage` 本來就是 1。
3. dev：`ca-fa-azmcp-dev` 留在 1，因為 stage 的 `azmcp-stage-pmi` 也用它。`ca-fa-aksmcp-read-dev`、`ca-fa-aksmcp-write-dev` 也改成 1（Neal 2026-12-09 批准）。`ca-fa-feed-dev` 還是 0，要不要改依 dev 預算決定。
4. FA 程式不改。
5. 後續（本節不處理）：stage 用 dev 的 azmcp，等於 stage 依賴 dev 資源，dev 的變更會影響 stage。照第 5 節，stage 接 Azure MCP 前要換成做法 A 的獨立資源。

**現況（2026-12-09 讀回；之後以實際讀回為準）。** 第 2 點（stage）經 Neal 批准；第 3 點的 dev azmcp 由主 session 改；兩者都在 12-09 完成。

| app | `minReplicas` | 讀回 |
|---|---|---|
| `ca-fa-aksmcp-read-stage` | 0 → 1 | revision `--0000001` ready、100% 流量、Running |
| `ca-fa-aksmcp-write-stage` | 0 → 1 | revision `--0000001` ready、100% 流量、Running |
| `ca-fa-azmcp-dev` | 0 → 1 | revision `--0000004`、Running |
| `ca-fa-aksmcp-read-dev` | 0 → 1 | revision `--0000002` ready、100% 流量、replicas 1、Healthy |
| `ca-fa-aksmcp-write-dev` | 0 → 1 | revision `--0000002` ready、100% 流量、replicas 1、Healthy |
| `ca-fa-feed-dev` | 0，沒有改 | Running |

- 這幾台 ACA 都不是 repo 的部署程式建立的，所以 FA 部署不會把設定改回去。
- 反過來說，設定也只存在雲端，不在 repo 裡；重建這些 app 時要記得照本節設成 1。

**費用。** 單價取自 Azure retail prices API（westus3，Consumption，2026-12-09 讀取），一個月以 2,628,000 秒計 [文件]：

- vCPU：active 每秒 USD 0.000024，idle 每秒 0.000003。記憶體：active 與 idle 都是每 GiB 秒 0.000003。
- 停在最少台數、沒有處理請求、CPU 低於 0.01 vCPU、網路低於每秒 1,000 bytes 的 replica 按 idle 計（第 20 列，搜尋摘錄）。這些 MCP 閒著時（含健康探測的流量）是否真的符合，沒有量 [未驗證]，所以下表同時列 active 上限。

| app 規格 | 全月 idle（USD） | 全月 active（上限，USD） |
|---|---|---|
| 0.25 vCPU／0.5 GiB（azmcp） | 約 5.9 | 約 19.7 |
| 0.5 vCPU／1 GiB（aksmcp read 或 write，各一台） | 約 11.8 | 約 39.4 |

- 一個 Team 若有 azmcp、aksmcp read、aksmcp write 三台：每月約 USD 30（idle）到 99（上限）。stage 的兩台 aksmcp：約 24 到 79。
- 每個訂閱每月的免費額度（180,000 vCPU 秒、360,000 GiB 秒）由整個訂閱共用，上面沒有扣掉。
- 12 月剩下約 22 天：已改的五台（stage 兩台 aksmcp、dev azmcp、dev 兩台 aksmcp）約 USD 38（idle）到 128（上限）；`ca-fa-feed-dev` 沒改。這裡只算這幾台的增量；訂閱其他資源到月底的花費不在內，停損要另外看整個訂閱的累計（12-09 已 541.60）。

**沒有驗證的。**

- listen 之後 69、86 秒沒有請求進來，是 ACA ingress 還是 toolbox 造成的 [未驗證]。設成 1 之後，從 0 擴容這條路不再發生，所以不影響建議；換 revision 或重排時是否還會出現 [推論]。
- toolbox 對每個來源的逾時多久、重送幾次，沒查到官方說明 [未驗證]。

**修好後在 dev 怎麼驗。**

- 驗哪個回合：讓 ca04 的告警再觸發一次，觸發前 azmcp 已閒置超過 cooldown（300 秒）。也可以用下一個會用到 azmcp 的排程回合。
- 通過標準：
  1. 該時段的 `ContainerAppSystemLogs` 沒有 `ca-fa-azmcp-dev ... from 0 to 1`。
  2. 這個回合的 `FA_TIMING native_bind_toolbox` 只花幾秒，沒有 `NATIVE_TOOLBOX_FAILED`。
  3. azmcp 的 console log 有這個回合的 `tools/call`。
  4. 回覆引用了 Activity Log 或 Log Analytics 的查詢結果，並提出修復。
- 對照組（可選，要 Neal 同意）：把 dev azmcp 暫時改回 0，等它縮到 0，再分別直接打 ACA、經 toolbox 各列一次，量冷路徑，查清上面 86 秒卡在哪一層。這是 dev 雲端寫入，所以先問。注意 stage 的 `azmcp-stage-pmi` 也用這台：測試期間 stage 會回到冷啟動，要挑沒有 stage 告警或排程的時段，或改用另一台測試用的 app。
- stage 改成 1 之後：每天 00:07 UTC（台北 08:07）前後那個回合的 `native_bind_toolbox`，應該從 52～55 秒降到幾秒。

## 不做

- **做法 C**（在 VM 裝 az，把憑證交給 shell）。違反 ADR-0006「秘密不進 VM」。
- **OBO 代表使用者呼叫 Azure。** 部署範本只有 managed identity 的出站做法 [文件]，第一版不做。
- **寫入工具與修復動作。** 第一版只有唯讀。寫入要另立 ADR，並走預先核准範本。
- **自建 Azure broker 或 connector。** 沿用官方 Azure MCP Server 與現有 Team MCP，FA 程式不用改。

## 待驗（上線前要在 dev 用實測證明）

1. **toolbox＋Hosted 用 `agentic-identity` 時，token 是呼叫那位助理自己的。**
   - 官方在 prompt agent 與一般 MCP 頁面寫了「Agent Service 用 agent identity 取 token 給 MCP server」。
   - 官方也寫了 Hosted 的 sandbox 只能經 token service 或 tool server 取 token，「平台只發給該 session 對應的 agent」[文件]。
   - 但沒有一頁明寫「Hosted 經 toolbox 呼叫 `agentic-identity` 的 MCP 時，用的是呼叫那位 Hosted agent 的身分」[未驗證]。
   - 驗法：在 MCP server 端記下收到 token 的 `oid`，對照兩位不同助理。
2. **Azure MCP Server 會拒絕沒有 app role 的 token。**
   - 官方範本建了 app role 並指派給 project MI，但沒寫 server 本身會檢查 `roles` [未驗證]。
   - 驗法：拿一個沒有 role 的身分取同一 audience 的 token，打 server，應該被拒。
   - 如果 server 不檢查，要在前面加一層檢查，例如官方安全頁建議的 APIM 驗 token [文件]，或改用 Entra app 的「需要指派」設定 [未驗證]。
3. **跨 Team 被拒。** Team B 的助理經 Team A 的 connection 呼叫，應該被拒；同一個 Team 的另一位助理則成功。
4. **換助理版本後 oid 不變。**
   - 官方寫 Hosted agent 有專屬身分，在部署時自動建立 [文件]，但沒寫換版本後保持不變 [未驗證]。
   - FA 的門禁 C 已經依 oid 對應 Team，實務上有在依賴它 [推論]。
   - 驗法：部署新版本，比對前後的 oid。
5. **排程回合無人值守時，`never` 工具會放行。** 已在 2026-12-01 用做法 B 驗過（見第 2 節），換成做法 A 後不必重驗 [推論]。
6. **private 模式的可達性。** 見第 6 節。

## 依據（Microsoft Learn，2026-12-01 讀取）

| # | 主張 | 結果 | 來源 |
|---|---|---|---|
| 1 | 可以把自訂 app 的 app role 指派給 agent identity，效果是 application permission；role 的 `allowedMemberTypes` 要含 `Application`；用 Graph `POST /servicePrincipals/{resourceId}/appRoleAssignedTo` | **已核實**（作者親讀） | https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/assign-agent-identities-to-applications |
| 2 | Graph 指派 app role 的最小權限是 `AppRoleAssignment.ReadWrite.All` 加 `Application.Read.All` | **已核實**（親讀） | https://learn.microsoft.com/en-us/graph/api/serviceprincipal-post-approleassignedto?view=graph-rest-1.0 |
| 3 | 自訂 API 應該比對 token 的 `oid` 是 agent identity，不是 blueprint，並檢查 `roles` | 子任務讀取，未親讀 | https://learn.microsoft.com/en-us/entra/agent-id/call-api-custom |
| 4 | 可繼承權限只適用 multi-instance blueprint，會給 blueprint 下所有 agent identity | 子任務讀取，未親讀；instance mode 是 preview | https://learn.microsoft.com/en-us/entra/agent-id/concept-inheritable-permissions |
| 5 | `agentic-identity` connection 的用途是「把驗證範圍限定在單一 agent」，適合多個 agent 對同一 MCP 需要不同權限；呼叫時 Agent Service 用 agent identity 取 token 給 MCP server；`--audience` 決定 token 對象 | **已核實**（親讀） | https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/mcp-authentication |
| 6 | 取 token 流程：先取 agent identity token，再換成以 audience 為對象的 token；下游自己檢查該身分的權限。Hosted sandbox 裡沒有 blueprint 憑證，只能經 token service 或 tool server 取 token，平台只發給該 session 對應的 agent。MCP 支援 agent identity 的 application-only 存取 | **已核實**（親讀）。toolbox＋Hosted 這個組合沒有明寫，見待驗第 1 項 | https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/agent-identity |
| 7 | 每個 Hosted agent 有專屬身分，在部署時自動建立；沒寫換版本後是否不變 | 子任務讀取；穩定性 [未驗證] | https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents |
| 8 | toolbox 只核 project 層級的存取權，管的是能不能用整個 toolbox，不是個別工具；找不到每個 agent 的 ACL | 子任務讀取 | https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/tool-authentication 、https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/toolbox |
| 9 | toolbox 端點不替你擋 `require_approval`，要由 runtime 自己擋 | 已抽查（記錄在沒有進 repo 的對照筆記，可信度視同 [推論]） | https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/use-toolbox-hosted-agent |
| 10 | managed identity 的 token 由後端依資源快取約 24 小時；群組或 app role 變更要等 token 更新，可能數小時，無法強制更新 | 子任務讀取；ADR-0006 第 287 行也引用同一頁 | https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/managed-identity-best-practice-recommendations#limitation-of-using-managed-identities-for-authorization |
| 11 | Azure RBAC 變更因 ARM 快取，最多約 10 分鐘才生效 | 子任務讀取 | https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting |
| 12 | agent identity 的 token 壽命或快取 | **未驗證**（找不到專頁） | — |
| 13 | toolbox 沒有自己的網路資源；MCP 在網路隔離下經 VNet subnet 連線；要有 project capability host | 子任務讀取；ADR-0010 已引用 | https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/toolbox-network-isolation 、https://learn.microsoft.com/en-us/azure/foundry/how-to/configure-private-link |
| 14 | 只開內部 ingress 的 ACA 可以當 private MCP 目標 | **未驗證** | — |
| 15 | ACA 縮到 0 個 replica 不收資源費；每月免費額度；環境掛 private endpoint 會收管理費 | 子任務讀取；單價 [未驗證] | https://learn.microsoft.com/en-us/azure/container-apps/billing 、https://azure.microsoft.com/pricing/details/container-apps/ |
| 16 | Azure MCP Server 的 `--read-only`、`--namespace` 與 mode（`namespace`、`consolidated`、`all`、`single`） | 子任務讀取；靠什麼機制做到唯讀 [未驗證] | https://learn.microsoft.com/en-us/azure/developer/azure-mcp-server/tools/ |
| 17 | 遠端部署範本：app role `Mcp.Tools.ReadWrite.All` 指派給 project MI，connection 用 Project Managed Identity，出站用 ACA 的 managed identity，沒有 OBO；沒寫 server 會檢查 role | 子任務讀取；另在沒有進 repo 的對照筆記抽查過 | https://learn.microsoft.com/en-us/azure/developer/azure-mcp-server/how-to/deploy-remote-mcp-server-microsoft-foundry |
| 18 | 安全建議：每個 token 都驗 issuer、audience、到期時間；依呼叫者檢查，避免 confused deputy；可以放在 APIM 後面驗 token | 子任務讀取 | https://learn.microsoft.com/en-us/azure/developer/azure-mcp-server/security |
| 19 | 從 0 擴容的下一個請求會觸發冷啟動（拉 image、配資源、啟動程式）；建議 client 端容忍延遲並重試，或在使用前先叫醒 app | 搜尋摘錄，2026-12-09 讀取，未逐字讀全頁 | https://learn.microsoft.com/en-us/azure/container-apps/cold-start |
| 20 | 停在最少台數、沒有處理請求、CPU 低於 0.01 vCPU、網路低於每秒 1,000 bytes 的 replica 按 idle 費率計 | 搜尋摘錄，2026-12-09 讀取 | https://learn.microsoft.com/en-us/azure/container-apps/billing |
| 21 | westus3 Consumption 單價：vCPU active 0.000024／秒、idle 0.000003／秒；記憶體 active 與 idle 都是 0.000003／GiB 秒 | **已核實**（2026-12-09 直接讀 API 回應） | https://prices.azure.com/api/retail/prices （篩選 `serviceName eq 'Azure Container Apps'`、`armRegionName eq 'westus3'`） |

「結果」欄的寫法：

- 「已核實」：作者逐字讀過原頁。
- 「子任務讀取」：由輔助工具摘要，作者沒有逐字重讀。可信度視同 [推論]，引用前要再讀原頁。

設計依賴的第 1、5、6 項都已核實。各頁都沒有標適用版本，一律以讀取日期 2026-12-01 為準。

## ADR-0006 A3 的修訂草稿（不直接改 ADR-0006）

採用本 ADR 後，由總協調併入 ADR-0006，並同步 CURRENT-STATE。AGENTS 第 4 條不用改，原因見下方第 256 行的說明。

**A3 表格「能用 Entra 驗證的 connector」那一列，「做法」欄改成：**

> 第一版不做；之後要直連時，每一項都要 Neal 批准。已批准的：Azure 唯讀查詢，見 [ADR-0017](0017-team-azure-mcp-per-team.md)。做法是每個 Team 一台 Azure MCP（`--read-only`），connection 用 `agentic-identity`，Entra app role 只指派給該 Team 的 agent identity，Azure 權限只在該 Team 的 UAMI、該 Team 的 RG 上。每個新 Team、每位新助理的 app role 指派，都照 ADR-0017 第 3 節處理。

**A3 表格下方加一條：**

> - **Entra connector 的 Team 隔離不靠 toolbox**：toolbox 只核 project 層級的存取（[tool-authentication](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/tool-authentication)），所以隔離要同時具備三件事：每 Team 一個 audience、token 是呼叫那位助理自己的、下游 server 檢查 `roles`。`ProjectManagedIdentity` connection 是整個 project 共用的身分，只能用在單 Team 的 project（目前 dev 的 `azmcp-dev-pmi`）。

**「新 IAM／RBAC」段第 245 行，改成：**

> - **之後若要做，逐項送 Neal**：Entra connector 直連（對 Agent 身分的 RBAC 或 app role；Azure 唯讀查詢見 ADR-0017），以及每個團隊嚴格的 token 上限（APIM）。

**第 256 行（AGENTS 第 4 條的改寫摘要）**：不用改。界線本身沒有變，ADR-0017 只是在界線內補一項已批准的 connector。

## Neal 要決定的事

1. 是否採用做法 A 當作多 Team 與 stage 的 Azure 查詢形狀。
2. 新助理的 app role 指派：手動（建議）或讓 API 取得 `AppRoleAssignment.ReadWrite.All`（第 3 節）。
3. 是否批准在 dev 跑「待驗」第 1～4 項。這要建第二套 Team 資源或測試身分，屬於雲端、Entra、IAM 寫入。
4. 第 5 節列的換手時機是否同意。
5. 第 8 節：是否同意在 dev 做冷路徑對照組。stage 與 dev 的兩台 aksmcp 改成 `minReplicas 1` 已在 2026-12-09 批准並完成。

## 參考

- [ADR-0006](0006-team-trust-boundary-grokbot-mode.md) A3、第 287 行
- [ADR-0010](0010-azd-private-network-option.md)
- [ADR-0014](0014-team-toolbox-skills.md)
- 「依據」表列的 Microsoft Learn 頁面

## 核對基準

- 程式：worktree `adr-azmcp-per-team-047f19`，HEAD `88e1b921`（含 PR #1357）。
- 讀過的檔案：
  - `src/fa-shared-context-poc/shared_context/team_mcp.py`
  - `team_mcp_wire.py`
  - `native_hitl_runtime.py`
  - `behavior_agent_setup.py`
  - `infra/shared-context/stage-onboarding-delegation.bicep`
  - `deploy/dev/dev.json`
- dev 實測摘要（2026-12-01，dev `rg-faexample`，做法 B；原始筆記沒有進 repo）：
  - 官方 Azure MCP Server 跑在 ACA，參數 `--read-only`，開 4 類 namespace，`tools/list` 有 26 個讀取工具。之後加 `aks`，增為 28 個，toolbox v9。
  - 3 個真模型回合都通過四條標準，批准稽核有 7 筆 `team-azmcp-*`，放行原因都是 `toolbox_never`。
  - #1357 部署後，toolbox v10 接受 49 字元的工具名稱，模型也能呼叫。
  - 每日排程無人值守：在原對話執行，4 次呼叫都由 `toolbox_never` 放行，沒有出卡，回答的筆數與直接查詢一致。
- 官方文件：2026-12-01 讀取。
- 第 8 節（2026-12-09）：
  - 程式基準 `cb18d7b3`，讀 `src/fa-shared-context-poc/shared_context/native_toolbox.py` 與 README 的 toolbox-list-backoff、typing-prewarm 兩段。
  - dev `log-fa-dev`、stage `log-fa-stage` 的 AppTraces、ContainerAppSystemLogs、ContainerAppConsoleLogs，只讀。
  - ACA 設定讀回（改設定前）：`ca-fa-azmcp-dev` 0.25 vCPU／0.5 GiB、cooldown 300、`--mode all --read-only`；`ca-fa-aksmcp-*-dev`、`ca-fa-aksmcp-*-stage` 0.5 vCPU／1 GiB、min 0；`ca-fa-feed-dev` min 0、`ca-fa-feed-stage` min 1。改設定後的值見第 8 節「現況」。
  - `FA_NATIVE_TOOL_SOURCE_UNAVAILABLE` 依設計不匯出到 App Insights（README toolbox-list-backoff 段），所以本節用 `NATIVE_TOOLBOX_FAILED` 與 `FA_TIMING` 判讀。
