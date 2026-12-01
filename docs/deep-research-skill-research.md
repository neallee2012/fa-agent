# Deep research skill 研究：FA Agent 怎麼做深入研究、交叉查核與來源過濾

狀態：2026-11-28 的研究結論與設計建議（+08）。本文沒有在 FA 上跑過任何一輪研究，所以凡是說「FA 這樣做行得通」的句子都是推論。本文是當時的研究紀錄，skill 的現況見[草稿 README](skill-drafts/fa-deep-research/README.md)。

證據標示如下：

- **[原始碼]**：origin/main `a47eceac` 的程式，行號以這個 commit 為準。
- **[本 session 實讀]**：本 session 自己用 `gh api` 讀到的檔案，或載入的工具 schema。
- **[子 agent 實讀]**：子 agent 回報說打開過的頁面，本 session 沒有重讀。
- **[搜尋摘要]**：只看過搜尋結果摘要，沒讀全文。
- **[推論]**：依上面的證據推得，沒有實測。

## 結論

1. **以 [jinlio/deep-research-skill](https://github.com/jinlio/deep-research-skill/blob/main/core/SKILL.md) 的 core 為基底改寫，再嫁接 [ramit-mitra/deep-research-skill](https://github.com/ramit-mitra/deep-research-skill/blob/main/SKILL.md) 的來源分級表。** 兩者都是 MIT 授權 [本 session 實讀]。選 jinlio 有四個理由：
   - 它明文只用宿主已有的工具，不綁特定 harness。
   - 沒有子 agent 時，它規定改成串行執行，並把降級原因寫進紀錄。
   - core 本文 2,456 bytes，7 份 references 各 1～3 KB，合併後塞得進 FA 的 skill 格式。
   - 它的證據規則最嚴：搜尋摘要不是證據，主張要綁原文片段，高影響主張要有 2 個不同 `independence_group` 的證據 [本 session 實讀]。

   ramit-mitra 的流程不能用，因為它要求每波平行派子 agent 上網，波數也沒有上限。它的六級分級表與「單一來源標 `[single-source]`」規則可以用 [本 session 實讀]。
2. **FA 版要改四件事。**
   - 拿掉 Python gate script，因為 FA 的 skill 資料不能執行 script。
   - 拿掉「正式搜尋前必須等使用者確認規格」，因為排程回合沒有人可問。
   - 把 7 份 references 併成 4 份以內。
   - 加上搜尋次數與讀頁數的硬上限，因為 TPM 是 FA 最容易壞的地方。
3. **交叉查核可以用 FA 現有的委派子 agent 做「引文支不支持主張」的比對，但子 agent 不能自己重搜。** 子 agent 沒有任何工具，只比對主 Agent 交給它的材料 [原始碼 `behavior_delegation_wire.py:35-42`]。一個回合合計最多呼叫 4 次，不是同時 4 個 [原始碼 `behavior_delegation_runtime.py:325-328`]。
4. **來源過濾在查詢層可以強制，平台層要另外設定。**
   - 本 session 載入的 WebIQ `web` 工具有 `includeSites`、`excludeSites`、`scopeName`（具名的網域清單，適合超過約 20 個網域）與 `freshness` 參數，查詢字串也支援 `site:`、`-site:` [本 session 實讀 schema]。
   - FA 的 Hosted 回合用的是 toolbox `fa-org-tools` 上的 WebIQ，catalog 只列工具名稱 [原始碼 `tool_catalog/webiq-toolbox.json`]。那一份的 schema 是否相同，本文沒讀到。
   - 查詢層的參數要靠模型每次帶上。要讓模型想忘也忘不了，有兩條路：一個管理者維護的 WebIQ scope，或 Foundry toolbox 改用 Bing Custom Search [子 agent 實讀 web-search 頁]。兩條都是新的雲端設定，要 Neal 決定。
5. **不建議用 Foundry 的 Deep Research tool。**
   - classic 版已標 deprecated，只在兩個區域提供 [子 agent 實讀]。
   - o3-deep-research 的退役日期兩份官方頁面互相矛盾，一份寫 2026-11-19，一份寫 2026-12-26 [子 agent 實讀退役排程頁；範例頁為搜尋摘要]。
   - 官方寫明 deep research 不能經 toolbox 呼叫 [子 agent 實讀]，而 FA 的 Hosted Agent 走的就是 toolbox。

## FA 現況：skill 要配合的限制

| 項目 | 現況 | 來源 |
|---|---|---|
| skill 本文 | 可見字元的 UTF-8，最多 8192 bytes。中文一字 3 bytes，全中文約 2,700 字 | [原始碼 `behavior_skill_draft.py:39`] |
| 用途說明 | 一行，最多 512 bytes。FA 不解析 frontmatter，`description` 要另外填進這欄 | [原始碼 `m3_models.py:139`；ADR-0014] |
| 名稱 | 最多 64 字元 | [ADR-0014] |
| 附檔 | 最多 4 個，每個最多 8192 字元（程式檢查字串長度，不是 bytes），只收 text/plain、markdown、json。檔名不能有 `/`，所以 `references/` 要攤平 | [原始碼 `native_skill_draft_wire.py:22-41`、`m3_models.py:21`] |
| script | 不能執行。`read_skill_resource` 的說明寫明資料不授權執行 script | [原始碼 `native_capability_tools.py:352-354`] |
| 生效 | Team 主人批准指定版本與 sha256，助理範本選用後只對新對話生效。助理要勾 `fa-skills-v1` | [原始碼 `m3_models.py:250-255`；ADR-0014] |
| 網路工具 | WebIQ `web`、`browse`。Playwright MCP 可抓整頁。shell `run_command` 與桌面工具要另外授權 | [原始碼 `webiq-toolbox.json`、`tool_catalog/playwright.json`、`native_local_capabilities.py:8`] |
| 委派子 agent | 走 SDK `task`，同步、零工具，一回合合計最多 4 次，材料上限 192 KiB。開始前會經過 `before_prepare` hook，可能被 HITL 審查擋下（`NATIVE_HITL_*`） | [原始碼 `behavior_delegation_runtime.py:26-30`、`:325-347`] |
| 模型用量 | gpt-6.1-sol 每分鐘 50 萬 token，dev／stage 共用。每次呼叫都送整份對話。第 52 版有一個約 20.6 萬 token 的長對話，一回合 7、8 次呼叫就撞上限，畫面顯示「結果不確定」。自動壓縮門檻 65% | [`docs/progress.md` 第 52、53 版紀錄] |
| 回合遺失判定 | `started` 回條 600 秒沒有變化就算遺失 | [原始碼 `native_left_receipts.py:57`，子 agent 回報行號] |

這些限制推出兩件事 [推論]。第一，開源 skill 常見的「每波平行派 5 個子 agent 各自上網」在 FA 跑不起來。所有搜尋與讀頁都要由主 Agent 串行做。第二，串行讓 context 一路變大，最容易壞在 TPM。所以要有硬上限，而且讀完一頁就只留要用的片段。

## 候選比較

判準是兩條：單一個有工具的 Agent 串行就能跑完，以及塞得進 FA 的 skill 格式。硬上限不列為淘汰條件，因為那是 FA 版要自己加的。

7 個候選都經 `gh api` 唯讀讀過 SKILL.md，沒有 clone、沒有執行任何 script。jinlio 與 ramit-mitra 由本 session 重讀核對，其餘五個的細節來自子 agent。

| 候選 | License | 大小 | 串行可跑 | 塞得進格式 | 硬上限 | 可借用 |
|---|---|---|---|---|---|---|
| [jinlio](https://github.com/jinlio/deep-research-skill) | MIT | core 2,456 bytes，references 7 份各 1～3 KB | 可以，沒有子 agent 時串行降級 | 合併後可以 | 由研究計畫自訂，沒有固定數字 | 基底：證據規則、反方角色、四個領域的加嚴規則、帳本欄位 |
| [ramit-mitra](https://github.com/ramit-mitra/deep-research-skill) | MIT | 13,385 bytes | 不行，明文說單 agent 線性研究算違規 | 不行，超過 8192 | 沒有，「收斂才停」 | 六級分級表、`[single-source]` 標示、衝突處理 |
| [drvoss](https://github.com/drvoss/everything-copilot-cli/blob/main/skills/workflow/deep-research/SKILL.md) | MIT | 約 12 KB | 要 `web_fetch`、SQL、`task` | 不行 | 未讀到 | `read_scope`（記錄讀了全文、部分還是只看摘要）、外部內容標為不受信任 |
| [199-bio](https://github.com/199-biotechnologies/claude-deep-research-skill) | README 寫 MIT，但沒有 LICENSE 檔 | 4.3 KB 加 Python | 不行，綁 Claude Code `Task`、WebFetch | 不行 | 未讀到 | 只借概念：0～100 的來源評分權重 |
| [K-Dense research-lookup](https://github.com/K-Dense-AI/scientific-agent-skills/blob/main/skills/research-lookup/SKILL.md) | MIT | 17 KB | 綁付費 Parallel 服務 | 不行 | 未讀到 | 撤稿排除、預印本標示 |
| [Weizhena](https://github.com/Weizhena/Deep-Research-skills) | MIT | 4.3 KB | 可以 | 可以 | 未讀到 | 沒有交叉查核也沒有分級，不借 |
| [davidondrej](https://github.com/davidondrej/skills/blob/main/skills/deep-research/SKILL.md) | MIT | 2.9 KB | 只是付費 DeepAPI 的包裝 | 可以 | 沒有 | 不借 |

Microsoft 官方的 [web research agent quickstart](https://learn.microsoft.com/en-us/azure/foundry/agents/quickstarts/create-web-research-agent) 可以拿來對照規則（preview，頁面更新日 2026-10-29）[子 agent 實讀]。它是 prompt agent 加 Microsoft Copilot harness，和 FA 的 Hosted 加 Copilot SDK 是不同路線。它的 skill 有四條規則：
- 用 web search，不靠模型記憶。
- 優先官方網站與 release notes。
- 檢查發布日期，不把舊結果當成最新。
- 重要事實盡量用兩個官方來源確認，只找到一個時要明說。

頁面也建議 TPM 設 100,000，理由是流程有多次模型與工具呼叫。

開源的 deep research 系統都沒有逐條查證主張，包括 gpt-researcher、open_deep_research、STORM、dzhng、jina，以及 Google 的 LangGraph quickstart。它們最多做到補搜、答案品質門檻與網域過濾 [子 agent 實讀 README；部分細節來自第三方 DeepWiki 的搜尋摘要]。把報告拆成原子主張再逐條查證的做法，只出現在評測方法裡，例如 SAFE、FActScore、DeepResearch Bench 的 FACT。這三種方法本文只看過搜尋摘要，所以只借概念，不引數字。

## 建議設計：`fa-deep-research`

草稿在 [skill-drafts/fa-deep-research](skill-drafts/fa-deep-research/README.md)，規則以草稿為準，本節只說明設計理由。草稿已通過 FA `OwnerSkillDraftInput` 的格式檢查，經四輪獨立審查（P1／P2 依序 3＋6、2＋6、1＋4、0＋4），第四輪的 4 個 P2 照審查者的寫法改了，改完沒有再審。

設計上的取捨：

- **單一 Agent 串行，一個回合交報告。** FA 的子 agent 沒有工具，搜尋與讀頁只能由主 Agent 做。不論主人在不在都不停下來問；有歧義時選最可能的解讀，寫成假設繼續做。只有主人的訊息要求先問，才先問。
- **硬上限。** 子問題 3 或 4 個；`web` 最多 7 次（每個子問題 1 次、1 次備用、補搜 2 次）；`browse` 最多 8 頁（主輪 6、補搜 2）；`task` 最多 4 次（1 次比對、1 次反方、其餘重試）；每頁最多 4 則摘錄、每則 500 字。同一輪的搜尋與讀頁放在同一則訊息平行呼叫。上限全用滿是 19 次工具呼叫，平行後模型呼叫約 12～15 次 [推論]。照第 52 版的觀察每分鐘約 7、8 次呼叫，要壓在每分鐘 50 萬 token 以內，每次呼叫的 context 要在 6 萬 token 以下 [推論]。每次研究開新對話。
- **帳本在對話裡。** 沒有工具能存，帳本就是 Agent 自己訊息裡的 JSON 行，只追加不重貼。送驗證前，找不到完整 JSON 行的證據一律當 `insufficient`，防止自動壓縮後拿摘要冒充原文。
- **兩個欄位。** `corroboration` 記幾個獨立來源（`primary`、`multi-group`、`single-source`、`conflict`），`verdict` 記原文支不支持（`supported`、`contradicted`、`insufficient`）。一手來源講它自己的事（例如公司財報講自己的營收）單獨就夠，記 `primary`。第 4～6 級的單一來源進未解問題，不進發現。
- **補搜只認讀過的頁面。** 搜尋摘要不能把 `single-source` 改成 `multi-group`。
- **比對子 agent。** 證據與主張以 JSON 交給子 agent，避免頁面文字偽裝成新的一行材料；證據各列一次，主張只引用證據 ID，8 頁全滿時材料約 50 KB 加主張，離 192 KiB 上限很遠 [推論]。子 agent 依序判斷：同級或更高級的來源牴觸就是 `contradicted`；引出的片段合起來涵蓋每個數字、日期與限定詞才是 `supported`，此時較低級的牴觸片段也列出，主 Agent 把它記成 `conflict`；其餘是 `insufficient`。主 Agent 去掉 JSON 跳脫與多餘空白後逐字核對每一段引文。
- **反方子 agent。** 給子問題、一段草擬結論與帳本，找反例、定義偷換與過度推論。高嚴重度的問題要用帳本證據回答，否則把主張移進未解問題。比對之後不再搜尋。
- **分流表。** 每條主張依 `verdict`、`corroboration`、來源級別與 `kind` 對應到報告的哪一節，表放在 `report-template.md`。
- **工具參數。** FA 把 toolbox `tools/list` 的參數定義原樣交給模型（[原始碼 `native_toolbox.py:605-615`]），工具名稱是「授權 ID-原始名稱」（`native_toolbox.py:901-902`），所以草稿要 Agent 先讀參數清單，只用清單上有的參數。
- **用途說明不點名 `web-lookup`。** 那是 B 的 skill，內容不在 repo，別的 Team 也未必有。

## 怎麼驗收

借用 jinlio `benchmarks/cases` 的五種情境，本 session 只讀了檔名 [本 session 實讀]：一般事實、來源衝突、捏造引用、時效敏感、私人材料。在 dev 每種各跑一題，檢查四件事：

- 報告裡每個重要主張都對得到帳本裡的 URL 與片段，打開 URL 找得到那句話。可以人工抽查，或寫一支本機 script 抓頁比對。
- 衝突題的報告有反證段落，兩方都有引用。
- 捏造引用題（故意給一個不存在的說法）最後被標成 `insufficient` 或刪掉。
- 回合沒有因為 TPM 變成「結果不確定」，也沒有因為 600 秒規則被判遺失。每題都記下呼叫次數、輸入 token 與耗時。

2026-11-28～29 在 dev 用當時的五個草稿版本（v1 到 v5；之後的 v6、v7 見草稿 README）各跑了一般事實（Q1）與來源衝突（Q2）一次 [本 session 實讀]：
- 第 4、5 版兩題都照範本寫，驗證後沒有再搜尋。第 5 版兩題的驗證與 challenge 子任務都成功；第 4 版的 challenge 一題被平台擋下。
- 用 gpt-5.4-mini 時，被驗證判為 insufficient 的內容仍會寫進「發現」和開頭結論，兩次改文字規則都沒擋住。同一版換 gpt-6.1-sol 後兩題都做到，引用抽查相符；代價是每題約 220 秒（mini 約 80 秒）。各一次，不是統計結論。
- 驗證子任務只看得到傳給它的證據行。證據行沒帶來源標題、發布者與條號位置時，「誰說的、哪一條」會被判不足而重送；第 7 版證據行補齊這三項後，Q1 沒再因缺條號重送（只跑一次）。
- 第 5 版 Q1 把 2025-10-17 三讀新聞標錯日期並歸到行政院院會，驗證子任務只核對摘錄字面，抓不到這種錯。
- 每回合約 26–82 秒，沒撞到 TPM 或 600 秒規則。

細節見 [草稿 README](skill-drafts/fa-deep-research/README.md) 的「dev 驗收」。捏造引用、時效、私人材料三種還沒跑。

## 授權

ramit-mitra 與 jinlio 都是 MIT。直接搬用文字時，附檔要保留原作者的版權聲明與 MIT 授權全文。199-bio 沒有 LICENSE 檔，所以只借概念，不搬文字或程式。

## 沒查或未驗證

- 在 FA dev 每個草稿版本只跑過兩題（見「怎麼驗收」）。硬上限的數字只是起始值。
- FA toolbox 上的 WebIQ 有沒有 `includeSites`、`excludeSites`、`scopeName`、`maxLength` 參數沒讀到。本 session 的 WebIQ 和那一份不一定相同。
- `browse` 的說明寫到「passage-only」帳戶最多只回 3000 字。`docs/progress.md` 記過 A 讀完頁面後改用 Playwright，原因沒查。兩件事可能有關 [推論]。
- 600 秒的遺失判定：加上兩個委派子任務後每回合最長約 82 秒（含等人工批准），離上限還遠；更大的題目沒測。
- 委派子 agent 的 HITL 審查結果不穩定：同一類 `task` 有時出卡、有時放行、有時沒出卡就失敗。失敗原因只在 Hosted stderr，沒查到。
- 本機沒有 `microsoft-foundry` skill。Foundry 部分只依子 agent 讀的 learn.microsoft.com 頁面，沒有照該 skill 的流程。
- Copilot SDK 的官方 skills 文件和 SDK repo 文件寫法不一致，兩份都只看過搜尋摘要。FA 本來就不用 SDK 的 skill 目錄（`m2_copilot.py:1920-1921`），所以不影響本設計。
- SAFE、FActScore、FACT、WP:RSP、NewsGuard 都只看過搜尋摘要或部分頁面。
- drvoss、199-bio、K-Dense、Weizhena、davidondrej 的細節由子 agent 讀取，本 session 沒有重核。

## 來源

- FA：`docs/adr/0014-team-toolbox-skills.md`、`docs/status/CURRENT-STATE.md`、`docs/progress.md`，以及上表列出的原始碼，全部以 origin/main `a47eceac` 為準。
- GitHub：上方比較表各 repo 的連結。
- Microsoft（子 agent 實讀）：
  - https://learn.microsoft.com/en-us/azure/foundry/agents/quickstarts/create-web-research-agent
  - https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/web-search
  - https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/deep-research
  - https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/web-search
  - https://learn.microsoft.com/en-us/azure/foundry-classic/agents/how-to/tools-classic/deep-research
  - https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule
