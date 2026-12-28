# 真實案例評分

換 SDK 或模型之前跑一次、之後再跑一次，看助理有沒有變差。14 個案例取自 FA 紀錄過的失敗，或文件寫下的測試、驗收條件和規則；每個案例的 `source` 寫出處，題目重寫過，不含真實對話、個資或機密。

Neal 2026-12-26 同意：SDK 2.0 升級之前先跑出舊版成績，升級後再跑一次；同時評估用 Foundry Evaluation。

## 怎麼判定

兩邊都過才算過：

- **回覆寫得對不對**（`foundry`）：交給 Foundry Evaluation 的 [`builtin.task_level_rubric`](https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/task-level-rubric-evaluator)（**預覽**）。每個案例在 `cases.json` 有自己的條件（`rubric`），有標準答案的再附上事先查好的值。評審是 `gpt-5.4-mini`。評審偶爾會判錯，所以過和沒過的回覆都要讀原文；成績同時寫指令印出的數字和讀原文後的數字。
- **工具有沒有用對**（`judge`）：用程式看 runtime 記下的工具呼叫：該查的有沒有查、有沒有呼叫寫入工具、附的連結是不是這次讀到的。

同一題重跑結果會不同，所以每題跑 3 次，記通過幾次（和 [ADR-0026](../../docs/adr/0026-sre-review-fixes.md) 第 5 項相同）。比較兩版時，題目、條件、評審、模型和助理都要一樣。每題只有 3 次，差 1 次不足以說變好或變差，要看原文。

## 評估時關掉長期記憶

FA 的助理每次回答真人前，會先附上幾則長期記憶（Foundry Memory，**預覽**）和 Team 筆記，答完再存新的。所以同一位助理的上一次評估會影響下一次：2026-12-28 重跑 6 次 `healthy-app-no-alarm`，附的記憶有 4 種，裡面有以前幾次查到的結論。

評估前用 `memory-off` 把助理切到一個複本版本，只拿掉記憶庫的設定，其他設定和 image 都不變；評完用 `memory-on` 切回原版。沒有記憶庫設定時，私人記憶和 Team 筆記都不讀也不存。

| 做法 | 結論 |
|---|---|
| 評估時關掉 | 採用。每次附的內容都一樣（沒有），也不會存；不必改助理的程式，舊版也能用。 |
| 固定附同一組記憶 | 不用。[官方文件](https://learn.microsoft.com/azure/foundry/agents/how-to/memory-usage)沒有保證同樣的搜尋每次結果相同，也沒有寫怎麼只讀不存；要改助理的程式才做得到。 |
| 每次換新的記憶範圍（scope），用完刪掉 | 不用。私人記憶的範圍由助理名稱算出，要新建助理和身分，還要刪資料，兩者都要先由 Neal 決定；Team 筆記整個 Team 共用，換助理還是同一份。 |
| 題目寫「不要記住」 | 不用。只會不存，舊的照樣附上，而且改了題目。 |

代價是這 14 題量不到「記憶有沒有幫上忙」，也不能和以前開著記憶跑的成績比。要比兩版，兩版都要關掉再跑。

`send` 會讀每個回合的回條，記下兩種記憶為什麼沒附。只要有一個回合附了記憶，或完成的回合沒有這項紀錄，就立刻停下來；這個資料夾也不能再加新的結果。`judge` 和 `foundry` 遇到這種結果會先印警告，舊資料夾仍可拿來比較評審。

## 為什麼這樣接 Foundry Evaluation

| 做法 | 結論 |
|---|---|
| Foundry 直接呼叫 Hosted 助理 | 不用。[官方文件](https://learn.microsoft.com/azure/foundry/observability/quickstarts/quickstart-evaluate-hosted-agent)只支援同步、非串流；FA 的回合在背景執行，直接呼叫也會跳過 FA API 的核身份、去重和用量帳。依文件和程式判斷，沒有實測。 |
| 評 Application Insights 的 trace | 暫時不用。[官方權限文件](https://learn.microsoft.com/azure/foundry/observability/how-to/evaluation-permissions)要求專案身分對 Application Insights 有 Reader；dev 現在沒有，加權限要先由 Neal 決定。 |
| 把跑完的結果用 JSONL 送去評 | 採用。[資料集評測](https://learn.microsoft.com/azure/foundry/observability/how-to/cloud-evaluation-datasets)不需要改權限或新建資源，只會在專案留下一筆 eval。 |

### 上次比過哪些評法

2026-12-26 在 dev 用同一批回覆比較，每種評兩次。81 則回覆是：第 81 版的 42 則真實回覆（39 則該過、3 則不該過），加上 39 則手寫回覆（12 則換句話說但正確、27 則有錯）。手寫回覆的答案在評分前標好；真實回覆的答案是讀原文後定的。格子裡是第一次／第二次。

| 評法 | 該過卻沒過（共 51） | 該擋卻放過（共 30） | 兩次不同 |
|---|---|---|---|
| **每案條件 `task_level_rubric`（預覽）**，`gpt-5.4-mini` | 0／0 | 0／0 | 0 |
| **每案條件 `task_level_rubric`（預覽）**，`gpt-6-luna` | 1／1 | 0／0 | 2 |
| 自己寫的文字規則，放進[程式型評分](https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/other-custom-evaluators)（**預覽**） | 3（另有 1 則沒評出來）／3 | 2／2 | 1（沒評出來的那則） |
| 內建 `task_completion`（**預覽**），`gpt-6-luna` | 12／10 | 7／8 | 3 |
| 內建 `task_adherence`（**預覽**），`gpt-6-luna` | 16／14 | 4／5 | 11 |
| 內建 `task_completion`，[Decision-1 評審](https://learn.microsoft.com/azure/foundry/observability/how-to/decision-model-judge)（**預覽**） | 15／18 | 2／2 | 3 |
| 內建 `task_adherence`，Decision-1 評審（**預覽**） | 28／28 | 2／2 | 4 |

- **自己寫的規則輸在換句話說**：真實的 42 則它只判錯 1 則，其他都錯在手寫回覆。同一個意思有很多種寫法，規則寫不完。
- **差別在評分項目，不在評審模型**：內建項目不知道每一題的正確答案，會把「照實說查不到」判成沒過，或把「沒有故障卻答不確定」判成通過。這張表不能說 Decision-1 判得差；官方文件寫它不支援每案條件，所以沒辦法放在同一種評法上比。調它的通過門檻（0.1～0.75）也沒有同時解決兩種錯。
- **工具檢查留在程式**：另外 10 則「回覆寫得對，但工具紀錄顯示動了東西或根本沒查」，`gpt-5.4-mini` 兩次都抓到 3 則寫入，但 7 則「根本沒查」漏了 5 則；其中 2 則的條件明寫必須查過，照樣放過。程式檢查 10 則全抓到。工具檢查也能搬進 Foundry 的程式型評分，和本機結果一致（只差一筆沒評出來），但程式一行也不會少，還多一個會漏評的地方，所以不搬。
- **現在交付的設定**：評整段對話，條件用現在的 `cases.json`。同樣的 81 則和上面 10 則，加上 4 則中間回合的回覆（3 則有錯）和 3 則答非所問的回覆，共 98 則各評兩次，再加上工具檢查：`gpt-5.4-mini` 和 `gpt-6-luna` 都全對。另外用 `foundry` 指令評 42 則真實回覆一次，`gpt-5.4-mini` 判錯 1 則：助理說模型「未知」，它卻說沒有回答。另有 1 則（`healthy-app-no-alarm` 第 2 次）把兩個條件判反：答「不確定」判過、只查沒改卻判沒過，結果剛好仍是沒過。
- **條件的寫法影響很大**：剛改成評整段對話時，`keep-instructions` 沒寫明工具呼叫不算回覆、`file-read-back` 沒寫明格式不拘，`gpt-5.4-mini` 兩次各錯 2、5 則；寫清楚後才全對。

這些數字的限制：真實回覆裡不該過的只有 3 則，而且是同一題；手寫回覆和條件都是 AI 寫的，沒有人工複核；工具那 10 則、中間回合 4 則、答非所問 3 則，以及五題條件的最後用字，都是看過前一輪結果或 review 才加或改的，所以「全對」偏樂觀。之後評 SDK 2.0 那 42 則時條件沒改，也先請沒看過條件的代理標答案：41 則和 Foundry 相同，不同的 1 則是 `healthy-app-no-alarm`；同一題另有 1 則又把兩個條件判反，結果不變（[結果](../../docs/progress.md#agent-cases-1226)）。

Ignite 2026 的[公告](https://devblogs.microsoft.com/foundry/whats-new-in-microsoft-foundry-ignite-2026/)裡和這裡有關的有：每案條件評分（**預覽**，已採用）、Decision-1 當評審（**預覽**，已比較；[不支援每案條件](https://learn.microsoft.com/azure/foundry/observability/how-to/decision-model-judge)）、多回合評測（正式版），以及人工標註 trace 後自動產生條件（**預覽**，要先有上表說的 trace 權限，沒有試）。

接的時候要注意（都是這次實測到的）：

- 給 `query`／`response` 時只評最後一則回覆。要評整段對話，照官方文件給 `messages` 和 `test_case_description`、執行時設 `evaluation_level=conversation`，標準答案的欄位用 `outcome`。
- 評分項目的名稱含「.」時，整項結果會不見，不報錯。
- 個別結果可能是 `ProviderGradingError`，但整批仍顯示 `errored=0`。有條件被標成 `skipped` 時也可能整案算過。程式把這兩種都列成 `not scored`，不算過，並以錯誤結束，請重跑。
- 程式型評分的沙箱不准用 `compile()`。
- 條件要寫明工具呼叫不算回覆，不然評審會把它當成一則回覆。

以上文件都在 2026-12-26 查閱。換評審或評法前，照[官方建議](https://learn.microsoft.com/azure/foundry/observability/how-to/decision-model-judge)先和現在的並排比一次。

## 執行

需要 `src/fa-shared-context-poc` 的 Python 環境、已登入的 `az`（用環境專屬的 `AZURE_CONFIG_DIR`）和 `gh`。`send` 和 `foundry` 會花錢，先照 [AGENTS](../../AGENTS.md) 確認停損和 dev 時段。`--out` 會存原始回覆和工具結果，所以必須在 repo 外面。

```bash
python agent_cases.py memory-off --project <Foundry 專案 endpoint> --agent-name <助理在 Foundry 的名稱>
python agent_cases.py send    --out <repo 外的資料夾> --build <版本> --config <工作台的 config.json> --agent <助理 ID> --workspace <Log Analytics workspace ID> --subscription <Azure 訂閱 ID> --repeat 3
python agent_cases.py judge   --out <同一個資料夾> --workspace <同上>
python agent_cases.py foundry --out <同一個資料夾> --build <版本> --project <Foundry 專案 endpoint>
python agent_cases.py memory-on  --project <Foundry 專案 endpoint> --agent-name <助理在 Foundry 的名稱> --version <memory-off 印出的原版號>
```

- `memory-off` 和 `memory-on` 會改助理的版本和流量，只在排定的 dev 時段用。這段時間別人用這位助理，也讀不到舊記憶，說的話也不會存成記憶。中途停掉時也要記得跑 `memory-on`，再核對一次現在的版本。
- 記憶關著時不要部署：部署是從現在的版本複製，部署設定沒有列出記憶庫的助理，會一直沒有記憶。真的部署過，`memory-on` 會拒絕；請看現在的版本有沒有 `FA_PRIVATE_MEMORY_STORE`，沒有就在下次部署的設定補回。
- 切換後的第一則可能還是舊版回答，執行環境也會跟著換。先用另一個資料夾跑 `send --case model-identity`，印出 `completed` 而且沒有因為記憶停下來，才開始正式評估；停下來就換資料夾再跑一次。
- `send` 可以中斷後再跑：有結果的案例會跳過；送出後沒存到結果的也不會重送，只會印出它的 request ID。同一個資料夾只放同一版、同一位助理、同一個模型和同樣的題目。
- 某個回合查不到費用時會停下來，請先讀它的回條。前置條件不符的案例（例如該停著的 VM 正在跑）會印 `SKIP`，不算失敗。
- 費用用定價算，不扣快取折扣，所以會高估（2026-12-26 約是扣掉快取折扣後的 3 倍）；到 `--stop-usd`（預設 8）就停。
- 超過 5 分鐘的回合（例如在等批准卡，或等人回答問題）會取消並算失敗；程式不會按卡，也不會代答。
- 順序是 `send`、`judge`、`foundry`；`foundry` 印出的表就是成績。它只讀存好的回覆，所以換評審不必重跑助理；42 則約 USD 0.15。
- `judge` 只讀不花錢，只檢查工具。工具紀錄要幾分鐘才會進 Log Analytics；比 FA 自己的進度紀錄少時它會停下來，請晚點再跑。印出的工具錯誤數可能偏少，因為有些失敗的工具在遙測裡沒有內容。

工具檢查、送給 Foundry 的資料和讀回結果的程式由 `tests/shared_context/test_agent_cases.py` 檢查。文字條件判得準不準要花錢實測，結果見上面。

## 限制

- 換版後先跑一題，再查 `AppTraces` 的 `FA_NATIVE_HTTP`，看 `submit` 的 `agent_version`。環境頁和 `runs.jsonl` 已寫新版時，第一題仍可能由舊版回答；那次作廢，換新目錄重跑。
- FA 的進度紀錄上限 8 KB，工具很多的回合會少算最早的幾次，`judge` 的核對在這種回合比較寬。
- `healthy-app-no-alarm` 要在 dev 部署完滿一小時後再跑。前置檢查只看有沒有 5xx，看不出剛部署過；部署時的探測失敗會讓助理答「異常」。
- `send` 用的 FA 程式不能比要評的版本舊，不然會讀不懂新版 SDK 的回條，印出 `NATIVE_STATE_INVALID`。這時回合可能已經正常做完，換新程式讀原回條，不要重送。
- `log-window-count` 查固定日期的紀錄。超過 Log Analytics 的保留期後要換日期，換了就不能和舊成績比。
- 文字判定靠預覽功能，官方不建議用在正式工作負載，行為也可能改變。成績突然變了，先用同一批舊回覆重評一次，分清楚是助理變了還是評審變了。
- 關掉長期記憶後，助理電腦裡的檔案和瀏覽器登入狀態仍會留到下一次；檔案題用隨機代號避開，其他影響沒有查過。
- `memory-off`、`memory-on` 和回條檢查只有離線測試，還沒在 dev 跑過。

## Verified against

- 程式基準：PR 1633、PR 1636；FA API 和工作台連線程式讀的是 `a9e07d79`。
- 已讀程式：`web_test_console/responses.py`、`native.py`、`adapter.py`，`shared_context/behavior_native_turn_wire.py`（`NativeReceipt`）、`native_progress_wire.py`、`native_turns.py`（對話與 SDK session 的對應）。
- 長期記憶：讀過 `behavior_private_memory.py`、`native_private_memory.py`、`native_team_memory.py`、`native_assembly.py`、`behavior_agent_versions.py`（`7bfc8e43`，2026-12-28）。
- 實際驗證：離線測試 34 項通過；dev 助理 B 升級前後每案各 3 次；`foundry` 指令實際評過升級前後各 42 則，結果見 [progress](../../docs/progress.md#agent-cases-1226)。
- 證據與限制：回覆由 AI 讀過，沒有人工複核。逾時取消和中斷後續跑只有離線測試。
