# 真實案例評分

換 SDK 或模型之前跑一次、之後再跑一次，看助理有沒有變差。14 個案例取自 FA 紀錄過的失敗，或文件寫下的測試、驗收條件和規則；每個案例的 `source` 寫出處，題目重寫過，不含真實對話、個資或機密。

Neal 2026-12-26 同意：SDK 2.0 升級之前先跑出舊版成績，升級後再跑一次；同時評估用 Foundry Evaluation。

## 怎麼判定

- **主要看程式判定**（`judge`）：看回覆和 runtime 記下的工具呼叫。例如數字要和事先另外查到的值相同、只能查的題目不可以呼叫寫入工具、附的連結必須是這次工具真的讀到的。
- **Foundry Evaluation 當輔助**（`foundry`）：把同一批結果用 JSONL 送官方 `builtin.task_completion` 和 `builtin.task_adherence`，由另一個模型評分。它和程式判定不同時，先看原文，不直接改成績。原因見下面的實測。
- 同一題重跑結果會不同，所以每題跑 3 次，記通過幾次（和 [ADR-0026](../../docs/adr/0026-sre-review-fixes.md) 第 5 項相同）。比較兩版時，題目、判定、模型和助理都要一樣。每題只有 3 次，差 1 次不足以說變好或變差，要看原文。

## 為什麼這樣接 Foundry Evaluation

| 做法 | 結論 |
|---|---|
| Foundry 直接呼叫 Hosted 助理 | 不用。[官方文件](https://learn.microsoft.com/azure/foundry/observability/quickstarts/quickstart-evaluate-hosted-agent)只支援同步、非串流；FA 的回合在背景執行，直接呼叫也會跳過 FA API 的核身份、去重和用量帳。依文件和程式判斷，沒有實測。 |
| 評 Application Insights 的 trace | 暫時不用。[官方權限文件](https://learn.microsoft.com/azure/foundry/observability/how-to/evaluation-permissions)要求專案身分對 Application Insights 有 Reader；dev 現在沒有，加權限要先由 Neal 決定。 |
| 把跑完的結果用 JSONL 送去評 | 採用。[資料集評測](https://learn.microsoft.com/azure/foundry/observability/how-to/cloud-evaluation-datasets)不需要改權限或新建資源，只會在專案留下一筆 eval。 |

以上文件都在 2026-12-26 查閱。

2026-12-26 用同一批 14 個回覆評了兩次，評分模型是 `gpt-6-luna`：

- `task_completion` 會把「照實說做不到」判成沒過。沒有工具可開 issue 那題，兩次都沒過。
- 評分會變。送給評分模型的文字完全相同，仍有 3 個結果不同：commit 不存在那題的 `task_completion` 由通過變沒過；寫檔回讀、查 commit 兩題的 `task_adherence` 由沒過變通過。
- `task_adherence` 第一次過 10 個、第二次過 12 個。兩次都沒過的兩題，一題是瀏覽器開不了網頁時，遙測裡的工具結果是空的；另一題是多回合對話，送出的資料把前面回合的工具也排在最後一則回覆前面，可能影響評分。
- 程式判定沒過的 `healthy-app-no-alarm`，兩個項目兩次都判通過。
- 所以它適合提醒該回頭看哪一題，不適合當升級的通過條件。

## 執行

需要 `src/fa-shared-context-poc` 的 Python 環境、已登入的 `az`（用環境專屬的 `AZURE_CONFIG_DIR`）和 `gh`。`send` 和 `foundry` 會花錢，先照 [AGENTS](../../AGENTS.md) 確認停損和 dev 時段。`--out` 會存原始回覆和工具結果，所以必須在 repo 外面。

```bash
python agent_cases.py send    --out <repo 外的資料夾> --build <版本> --config <工作台的 config.json> --agent <助理 ID> --workspace <Log Analytics workspace ID> --subscription <Azure 訂閱 ID> --repeat 3
python agent_cases.py judge   --out <同一個資料夾> --workspace <同上>
python agent_cases.py foundry --out <同一個資料夾> --build <版本> --project <Foundry 專案 endpoint>
```

- `send` 可以中斷後再跑：有結果的案例會跳過；送出後沒存到結果的也不會重送，只會印出它的 request ID。同一個資料夾只放同一版、同一位助理、同一個模型和同樣的題目。
- 某個回合查不到費用時會停下來，請先讀它的回條。前置條件不符的案例（例如該停著的 VM 正在跑）會印 `SKIP`，不算失敗。
- 費用用定價算，不扣快取折扣，所以會高估（2026-12-26 約是扣掉快取折扣後的 3 倍）；到 `--stop-usd`（預設 8）就停。
- 超過 5 分鐘的回合（例如在等批准卡，或等人回答問題）會取消並算失敗；程式不會按卡，也不會代答。
- `judge` 只讀不花錢。工具紀錄要幾分鐘才會進 Log Analytics；比 FA 自己的進度紀錄少時它會停下來，請晚點再跑。印出的工具錯誤數可能偏少，因為有些失敗的工具在遙測裡沒有內容。

判定有沒有寫錯由 `tests/shared_context/test_agent_cases.py` 檢查：每個案例都有一個該過的回覆和幾個該擋的回覆。

## 限制

- `log-window-count` 查固定日期的紀錄。超過 Log Analytics 的保留期後要換日期，換了就不能和舊成績比。
- 同一位助理可能記得上次的題目，這點沒有查過。

## Verified against

- 程式基準：PR 1633；FA API 和工作台連線程式讀的是 `a9e07d79`。
- 已讀程式：`web_test_console/responses.py`、`native.py`、`adapter.py`，`shared_context/behavior_native_turn_wire.py`（`NativeReceipt`）、`native_progress_wire.py`、`native_turns.py`（對話與 SDK session 的對應）。
- 實際驗證：離線測試 20 項通過；dev 助理 B 各跑 1 次，結果見 [progress](../../docs/progress.md#agent-cases-1226)。
- 證據與限制：回覆由 AI 讀過，沒有人工複核。逾時取消和中斷後續跑只有離線測試；修改後的 `send` 還沒有在 dev 送過回合。
