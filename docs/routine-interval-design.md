# 固定間隔排程（每 15 分鐘、每小時巡檢）設計稿

狀態：**Neal 已決定（2026-12-01），已實作（CODE/offline，未部署）**。2026-12-01（台灣時間）。
用途：補 FA 對照 Azure SRE Agent 的缺口 5（見[參考](#參考)），讓助理能「每小時看一次錯誤率」這類定期巡檢。
決定見[第 5 節](#5-接原對話還是每次開新對話要-neal-決定)與[第 12 節](#12-要-neal-決定或點頭的事)；實作與證據見 [Shared Context README](../src/fa-shared-context-poc/README.md#native-routine-interval)。
以下第 1～11 節是決定前寫的設計，行號以當時的基準為準；乙'（每次開新對話）沒有實作。

標記：【程式】＝讀程式確認；【實測】＝本機或 dev 跑過（各處註明是哪一個）；【推論】＝從程式推得、沒跑過；【未驗】＝沒有證據。

## 先講結論

- **建議做法**：不加新的排程種類，而是在現有每日排程 `NativeDailySchedule` 加一個**可選欄位 `every_minutes`**（預設不寫出）。
  意思是「每天從 `local_time` 起，每隔 N 分鐘一次」，例如 `09:00` ＋ `60` ＝每天每個整點。只收固定幾個值，最短 15 分鐘。
  - 為什麼不加新種類：排程的 wire 模型放在 Hosted 也會載入的 `native_routine_wire.py`，被 v2 wire 凍結測試釘住；
    新的 union 成員、新模型、把 `local_time` 改成可選都會被擋，只有「預設不寫出的可選欄位」可以加。本機探測過，但只測了兩個模型本身（第 2 節）。
  - RID 公式、保存契約、時鐘、批准卡流程、Hosted 收到的 occurrence 形狀都不變；既有每日排程的資料與 digest 應該一個位元組都不變【推論】。
- **「只補最近一次、不補跑」延伸兩條**（只對有 `every_minutes` 的排程）：前一次還沒結束就跳過這一格；晚了半個間隔才輪到的格子也跳過。
- **要 Neal 決定的事（本文不替他決定）**：間隔排程每次執行要**接原對話**（12-01 每日排程的做法），還是**每次開新對話**。
  兩案取捨見[第 5 節](#5-接原對話還是每次開新對話要-neal-決定)。另有最短間隔、要不要另加旗標、dev 驗證範圍要他點頭（[第 12 節](#12-要-neal-決定或點頭的事)）。
- **改動規模**：API／wire 約 4 個 Python 檔＋快照 fixture 重產、工作台 3 個檔、文件 4 份、約 10 個測試檔加案例。
  選「每次開新對話」要多把 #1355 拿掉的開新對話分支加回來（只給間隔排程用）。實作前要 rebase 到最新 `origin/main`，見[第 8 節](#8-和-1355-重疊的地方)。

## 1. 現在「只支援每天」寫死在哪裡

基準：HEAD `88e1b921`（已含 #1355 `7f7e5b31`）。`origin/main` `8e7ad1a2` 多 7 個 commit，只動到工作台 `bridge.py` 與 `native.py` 的 `view()`
（`git diff --stat` 核過），沒動下列排程程式，行號仍適用。路徑都相對於 `src/fa-shared-context-poc/`。

| 位置 | 寫死的內容 |
|---|---|
| `shared_context/native_routine_wire.py:106-118` | `NativeDailySchedule`：`kind="daily"`、IANA `time_zone`、`local_time`（HH:MM） |
| `shared_context/native_routine_wire.py:145` | `NativeRoutineChange.schedule` 只能是 `NativeDailySchedule \| NativeOnceSchedule` |
| `shared_context/native_routine_wire.py:154-157` | `kind=routine` 時 schedule 必須是每日 |
| `shared_context/native_routine_wire.py:326-352` | `NativeRoutineProposal`（`propose_routine` 的參數）只有 `local_time`／`time_zone`／`content`，`schedule` 固定組成每日 |
| `shared_context/native_routine_wire.py:355-364` | `NativeRoutineProposalResult.schedule: NativeDailySchedule`、`purpose` 字面值含 `daily` |
| `shared_context/native_routine_wire.py:385-396` | `next_daily_run`：只會算每日的下一次（給工具回報用） |
| `shared_context/behavior_routine_wire.py:66-76` | `latest_occurrence`：用 `local_time` 算「今天或昨天的 HH:MM」 |
| `shared_context/behavior_routine_wire.py:79-93` | `_occurrence`：核對送來的時刻是不是 HH:MM（89 行）、是不是最近一次；否則 `ROUTINE_OCCURRENCE_INVALID`／`_STALE` |
| `shared_context/behavior_routine_wire.py:21,31` | `notification_policy` 只有 `"original-conversation"`（和間隔無關，不改） |
| `shared_context/behavior_routine_wire.py:13-22` | `DailyRoutineDefinition`：舊 work-policy 的每日定義（`behavior_work_policy.py:68`），不是原生排程路徑，不改 |
| `shared_context/native_routines.py:434-446` | `_due_time`：單次直接回時刻，其他一律 `latest_occurrence` |
| `shared_context/native_routines.py:448-485` | `due`：列出已登記未結束的（`head.pending`）＋最近一個未登記的格子；條件是 `>= approved_at` 且 `> last_scheduled_for` |
| `shared_context/native_routines.py:303-340` | `delete`：說明與錯誤訊息寫「daily」（實際只核 `kind == "routine"` 且已停用） |
| `shared_context/native_routines.py:762-778` | `_new_intent`：`_occurrence(definition.schedule, …)` 核對時刻；#1355 起命令 CID＝routine CID＝批准對話 |
| `shared_context/native_routine_wire.py:44-51` | RID 公式：tenant／Team／Agent／routine ID／排定 UTC。**和排程種類無關，直接沿用** |
| `shared_context/native_routine_clock.py:21-25` | 時鐘每 60 秒一個 tick（每分鐘第 2 秒），每次最多 45 秒；和排程種類無關 |
| `shared_context/native_routine_proposal_tool.py:14-21,46` | 工具說明「every day at a set time」「runs every day in this conversation」；回報用 `next_daily_run` |
| `shared_context/native_routine_proposals.py:1`、`native_hitl_api.py:197`、`native_teams_relay.py:479` | 註解寫「daily definition」 |
| `web_test_console/native_hitl.py:41-44` | `action_display` 只保存卡片參數的 `local_time`／`time_zone`／`content` |
| `web_test_console/routine_settings.py:90` | 註解「Only this login's own daily routines」 |
| `web_test_console/native.py:38-44` | `RECEIVED_PAGES=10`、`ROUTINE_THREADS=30`；註解以「每天一次」估算 |
| `web_test_console/index.html:532` | 排程分頁說明「助理提出每日時間」「這位助理的每日排程」 |
| `web_test_console/index.html:3717` | 排程清單標題 `每天 HH:MM（時區）` |
| `web_test_console/index.html:5476-5484` | 批准卡理由「批准後每天到點…」（#1383 改成依間隔）、`routineDraft`、`routineText`「每天 …」 |

**Hosted 端驗證 occurrence 的地方（找齊）**：`NativeRoutineOrigin`（`native_routine_wire.py:54-83`，`check_command` 只核對話、RID、內容 hash）、
`RoutineOccurrence`（`behavior_routine_wire.py:25-38`，只要求 UTC 時刻）、`behavior_native_turn_wire.py` 的 `routine_receive`（952-962）、
接續（975-987）、回條（1141-1144、1237-1238）、歷史（1272-1283）、`native_received.py:25-42`（`routine_runs`）。
這些都不看 HH:MM 或排程種類，只看 routine ID、批准版本、時區字串、UTC 時刻與 definition digest。【程式】
`native_routine_client.py`、`native_routine_auth.py` 不解碼 schedule；`native_routine_api.py:62` 只用 `NativeRoutineChange` 解碼 API 請求。【程式】

**v2 wire 凍結（關鍵限制）**：`tests/shared_context/test_native_profile_snapshot.py` 把每個 Hosted 會載入的 `native_*` 模組的模型都釘在
`fixtures/native_v2_wire_8a8608dd.json`；`native_routine_wire.py` 不在 `API_ONLY_MODULES`（82 行），所以 `NativeDailySchedule`、`NativeRoutineChange`、
`NativeRoutineProposal`、`NativeRoutineProposalResult`、`NativeRoutineView`／`List` 等 21 個排程模型都在 baseline 裡。
規則（測試檔開頭說明、`v2_drift`）：stage 第 31 版起 v2 wire 只能長「預設不寫出的可選欄位」；新模型、新 union 成員、新 Literal 值、欄位改型別或改成非必填都會失敗。【程式】

## 2. 資料形狀（建議：每日排程加可選 `every_minutes`）

```python
EveryMinutes = Literal[15, 20, 30, 60, 120, 180, 240, 360, 480, 720]   # 都整除 1440

class NativeDailySchedule(WireModel):        # 既有欄位不動
    kind: Literal["daily"] = "daily"
    time_zone: ...
    local_time: ...                          # 每天的第一格（格子的起點）
    every_minutes: EveryMinutes | None = Field(default=None, exclude_if=lambda value: value is None)

class NativeRoutineProposal(WireModel):      # propose_routine 的參數；既有欄位不動
    local_time: ...
    time_zone: ...
    content: ...
    every_minutes: EveryMinutes | None = Field(default=None, exclude_if=lambda value: value is None)
```

- **格子**：每天本地時間 `{(local_time + k × every_minutes) mod 24 小時 | k = 0, 1, …}`，每個本地日都是同一組 HH:MM。
  例：`09:00`＋`60` ＝每個整點；`09:10`＋`15` ＝每小時的 :10、:25、:40、:55；`08:00`＋`240` ＝ 00、04、08、12、16、20 點。
  只靠 definition 與現在時間就算得出來，所以 RID 固定，`_occurrence` 能拒絕不在格子上或過期的時刻。
- **夏令時間**：每一格照每日排程既有的規則換成 UTC（`_instants`／`_unique_instant`）；不存在或重複的那一格記 `ROUTINE_LOCAL_TIME_MISSING`／`_AMBIGUOUS` 並跳過，
  其他格照常。台灣沒有夏令時間；有的時區一年各跳過或略過一格。
- **第一次**：沿用 `scheduled < approved_at` 不跑，批准後的下一格才是第一次。
- **其他規則**：`every_minutes` 只用在 `kind=routine`；`kind=reminder` 帶它就拒絕（`NativeRoutineChange.bounded_content` 加一個檢查，validator 不改 JSON schema）。
  `NativeRoutineProposalResult.schedule` 型別就是 `NativeDailySchedule`，自動帶上這個欄位；`purpose` 字面值不改。
- **舊資料**：沒有 `every_minutes` 的 dump 完全不變，`definition.sha256` 與已存意圖裡的 `definition_sha256` 照舊相符【推論：欄位預設不寫出，所以 dump 應該只有原本三個欄位；沒有實際 dump 比對】。

**本機實測**（2026-12-01，作者本機的 venv，SDK 1.0.34；用測試檔自己的 `_widened` 與 `v2_drift`，不改 repo；腳本沒有進 repo）：

| 改法 | `v2_drift()` 結果 |
|---|---|
| 不改 | `[]` |
| `NativeDailySchedule`、`NativeRoutineProposal` 各加上面的可選 `every_minutes` | `[]`（通過） |
| 再把 `NativeRoutineProposal.local_time` 改成可選 | 3 項失敗：`widened into a union`、`written required in H0, emitted now`、`no longer required` |

新 union 成員（例如另加 `kind: "interval"`）會失敗，測試檔已有對應案例（`test_a_new_variant_in_a_v2_field_union_fails`）。
限制：實測只換了這兩個模型本身，沒有重建引用它們的模型（`NativeRoutineChange` 等）；實作時要跑完整的 `test_native_profile_snapshot.py`，
並照該檔說明重產 `native_profile_snapshot.json`（通過 v2 規則的改動不需要新 profile）。【推論：巢狀引用也只是多一個預設省略的欄位】

**為什麼不用 cron 子集**：需求只有「每 N 分鐘／每小時」；cron 要寫解析器、處理夏令時間、把 cron 翻成主人看得懂的批准卡文字，
模型寫錯的機會也比填一個數字高；而且 cron 字串一樣得塞進凍結的模型。真的需要「只在上班時間」或「每週一」時再談，不在這次範圍。

**為什麼不另外開一個工具**：工具的參數與結果模型也在 Hosted 的 `native_*` 模組，新增模型一樣會被凍結測試擋；同一個 `propose_routine` 加可選參數就夠。

## 3. 最小間隔

建議**最短 15 分鐘**，允許值固定成上面的清單（不收任意整數），批准卡和設定頁才寫得清楚。理由：

- 時鐘每 60 秒一個 tick、每次最多 45 秒（`native_routine_clock.py:21-25`）；接單回應遺失或在等前一個回合時，同一 RID 每分鐘重送。間隔太短，重送和下一格會疊在一起。
- 每次執行都會叫醒 VM、讀批准對話、呼叫模型。15 分鐘＝一天 96 次模型回合，每小時＝24 次。費用與 TPM 見第 5 節。
- stage A 的每日排程以前一次跑 11～13 分鐘。這個數字來自工作階段筆記，沒有進 repo，只能憑作者摘要。巡檢應該短很多，但 15 分鐘以下幾乎一定會遇到「前一次還沒跑完」。

工具說明請模型在使用者沒說頻率時用 60 分鐘；15 分鐘留給明確要求。

## 4. 「只補最近一次、不補跑」怎麼延伸

現行規則（每日）：`due()` 只算最近一個到期格子，早於批准或不晚於 `head.last_scheduled_for` 就不列；已登記的（`head.pending`）每分鐘用同一 RID 重送，
直到 `completed`／`unknown`／`busy_refused`（`_settle`）。【程式】

有 `every_minutes` 的排程多兩條，都放在 `due()`；每日排程（沒有 `every_minutes`）行為不變：

1. **前一次還沒結束就跳過這一格**：`head.pending` 不是空的（這個排程還有一次停在 `accepted`／`started`，包括等批准卡、等真人回合結束），就不登記新的格子。
   理由：現行程式不擋堆積——`_reserve` 照樣把新意圖加進 `pending`，`due()` 會把每筆 pending 都重送。15 分鐘排程遇到一次卡在批准卡上一小時，
   就會堆出 4 筆等著跑的回合；接原對話時它們還會在同一段對話排隊。【程式＋推論】
2. **晚了半個間隔就跳過**：`now - scheduled_for > every_minutes / 2` 就不登記，等下一格。
   例：10:15 那格因為前一次跑到 10:29 才結束，10:29 不補跑 10:15，直接等 10:30。API 重啟幾小時後也一樣只跑下一個新格子。
   這和每日排程不同（每日在重啟後會補跑最近一次，可能晚好幾小時）；巡檢晚半個間隔就沒有意義，跳過比較貼近「不補跑」。

被跳過的格子不寫任何紀錄，只在時鐘記一行（例如 `FA_NATIVE_ROUTINE_CLOCK_SKIPPED agent=… routine=… reason=pending|late`，用既有 `_note`，一個狀態只記一次）。
`_occurrence` 的間隔分支只核「在格子上、不在未來、是最近一格」；兩條跳過規則只在 `due()` 判斷（只有 API 自己的時鐘會呼叫 `trigger`，見 `_clock`）。

> shortcut：跳過規則不寫進 `_reserve` 的 CAS。兩個重疊的時鐘只可能登記同一格（同一 RID），不會多出第二筆；若日後開放別的 producer 呼叫 `trigger`，再把「pending 非空」搬進 `_reserve`。

**卡住的那一次會讓巡檢停下來**：規則 1 之下，一次停在 `accepted`／`started` 不結束，之後每一格都被跳過，巡檢就停了，只有時鐘一行 log。
主人看得到的地方：批准對話的既有提醒會列「排程（MM-DD HH:MM）執行中或等你處理」（`routine_turns`，見 README `native-routine-fresh-conversation` 的提醒段；接原對話時就在那段對話裡）。
本文不另加上限或自動放棄（那會變成新的「放棄未知結果」規則，和 `unknown` 為最終狀態的契約衝突）。
每一種卡住的狀態最後是否都會走到 `completed`／`unknown`／`busy_refused`（例如批准卡逾期、Invocations 佇列滿）**沒有逐一驗證**【未驗】；dev 驗證第 5 步會測一次。

## 5. 接原對話還是每次開新對話（要 Neal 決定）

**Neal 2026-12-01 決定：甲'（接原對話）。** 間隔排程和每日排程一樣在批准它的對話執行；`_new_intent` 與 `trigger` 的 `continuing` 不改，乙' 不做。

12-01 Neal 決定每日排程「甲，全部套用」：每次執行接回批准它的那段對話（#1355）。間隔排程頻率高很多，這個決定要不要延伸過來，**由 Neal 決定**。
兩案都由「有沒有 `every_minutes`」決定（不加每個排程自己的欄位）；每日排程照 12-01 不變。

### 甲'、接原對話（和每日一樣）

- 程式：`_new_intent` 不用改，直接走現在的路徑。
- 好處：主人在原對話追問「剛剛那次看到什麼」，助理知道；巡檢結果都在同一段，看得到趨勢。
- **context 成長**：每日排程 10-15 到 10-22 七天從 189K 長到 306K tokens（README `native-routine-fresh-conversation`），平均每次約 17K【推論：自己相除】。
  巡檢一次加多少沒量過【未驗】：假設一次加 5K，每小時一次＝一天 120K；加 17K 就是一天 400K。
  也就是**一到兩天內**就會到 runtime 的壓縮門檻（宣告上限 272K 的 65%，約 177K），比每日排程（約一週）快很多。【推論】
  10-22 的根因是 runtime 估的 token 數偏低（估約 177K、實際 306K），沒觸發壓縮就撞 `gpt-6.1-sol` 500K TPM（dev／stage 共用），停在 `unknown`；
  第 53 版的 65% 壓縮門檻在雲端沒讀回，**沒被證明已解決**（README `native-routine-same-conversation`）。
- **TPM**：一個回合裡每次模型呼叫都送整段 context。對話長到 250K、一次巡檢呼叫模型 3～5 次，就是每次 0.75M～1.25M input tokens，
  集中在幾分鐘內，和其他助理共用 500K TPM，很容易被限流。【推論】
- **主人被擋**：排程正在跑時，主人在同一段對話送新訊息會 `busy_refused`（`NATIVE_TURN_BUSY`，`native_turns.py:1321-1324`）。
  15 分鐘排程、一次跑 3～5 分鐘，這段對話有兩到三成時間不能講話。【程式＋推論】
- 「一切正常」的結果每次都寫進這段對話，一天 24～96 則，主人的聊天會被淹沒。
- 可選緩解（都要另外決定）：調低 `FA_NATIVE_COMPACTION_PERCENT`（影響所有對話）；或接原對話的間隔排程限定最短 60 分鐘。

### 乙'、每次開新對話（間隔排程用 10-23～12-01 的做法）

- 程式：把 #1355 從 `_new_intent` 拿掉的開新對話分支加回來，只給有 `every_minutes` 的排程（Responses 用 `open_conversation`，Invocations 用 `native-<uuid>`；
  命令 CID 留空、`routine.conversation_id`＝新 CID）；`trigger` 的 `continuing` 對新意圖改看排程；`FA_NATIVE_ROUTINE_CONVERSATION_UNUSED` 那行 log 一起回來。
  參考 `933cb7ca`（#957）的實作與測試。其餘接點都還在：Hosted 收命令 CID 為空的排程（`native_routine_wire.py:79-83`）、
  `submit_native_turn` 對空命令 CID 用 `routine.conversation_id`（`behavior_native_responses_api.py:211-215`）、`_reserve` 的請求 digest 排除 `routine.conversation_id`（`native_routines.py:381-387`）。保存契約不用動。【程式】
- 好處：每次從乾淨的 context 開始，不會逐次變大，沒有 10-22 那種風險；主人在原對話隨時能講話。
- **代價**：
  - 在原對話追問時，助理**不知道**巡檢結果（和 12-01 前的每日排程一樣）；要追問得打開那一次的對話。
  - 每次都是一個新平台對話，**不會刪**：15 分鐘＝一天 96 個、每小時＝24 個。
  - 工作台「排程」分組只顯示最近 `ROUTINE_THREADS=30` 次（15 分鐘排程＝最近 7.5 小時）；列表最多讀 `RECEIVED_PAGES=10` 頁 × 50 筆＝500 筆回條
    （15 分鐘排程約 5 天），更舊的只能用 RID 打開（`web_test_console/native.py:38-44`）。【程式】
  - 每次執行的基本 input（system prompt＋工具清單）沒量過【未驗】，乘上次數就是每天的固定成本。
  - 需要處理的那次（批准卡、`unknown`）在批准對話以 `routine_turns` 提醒並連過去（既有路徑）。

### 兩案都一樣的部分

RID 公式、跳過規則、批准卡流程、授權（排程回合不是真人回合、`propose_routine` 在排程回合仍拒絕）、停用／刪除、換版行為都相同。
兩案都不改每日排程。另有第三案「每個排程一段專屬對話」（`routine-same-conversation-proposal.md` 的丙），要在 definition 或 head 加欄位、改保存契約，本文不展開。

## 6. 批准卡與畫面文字

依第 5 節的選擇，「在這個對話執行」或「每次開新對話執行」二擇一。

| 位置 | 每日（不變） | 間隔（新） |
|---|---|---|
| 批准卡摘要 `routineText` | 每天 09:00（Asia/Taipei）在這個對話執行：「…」 | 全天每 60 分鐘，從 09:00 起算（Asia/Taipei；接下來 10:00、11:00、12:00）在這個對話執行／每次開新對話執行：「…」 |
| 批准卡理由（間隔多一句） | — | 一天最多執行 N 次，每次都會用模型額度；前一次還沒結束或晚了半個間隔，這一次就跳過、不補跑。 |
| 甲' 才保留 | 執行中這段對話要等它跑完才能送新訊息 | 同左 |
| 排程設定清單標題 | 每天 09:00（Asia/Taipei）· 啟用中 | 全天每 60 分鐘，從 09:00 起算（Asia/Taipei）· 啟用中 |
| 排程分頁說明（`index.html:532`） | 「助理提出每日時間」 | 改成「助理提出每天的時間或固定間隔」 |
| `propose_routine` 說明 | every day at a set time | 加：for recurring checks also set every_minutes (15–720); local_time is then the first run of each day; use 60 if the user does not say how often |

「接下來三次」由工作台用 `local_time`＋`every_minutes`＋時區算（純顯示）；工具回報的 `next_run_at` 由 `next_daily_run` 改成也會算間隔。

**工作台一定要同版**：舊工作台的 `routineDraft`（`index.html:5480`）只讀 `local_time`／`time_zone`／`content`，
bridge 的 `action_display` 也只存這三個。間隔卡在舊工作台上會顯示成「**每天 09:00**」，主人按下允許，API 卻寫入每小時的排程——**批准的內容和看到的不同**。【程式＋推論】
所以工作台要和 Hosted 同時或先換版；dev 的 8765 是另外跑的（`C:/t/fa-8765`），dev 驗證前要先確認它也是新版（第 11 節）。

## 7. 相容與換版

- **API、Hosted、工作台一起換版**（stage release 本來就一起）：
  - 舊 API 讀到新卡片參數：`NativeRoutineProposal` 是 `extra="forbid"`，主人按允許回 422 `NATIVE_ROUTINE_INVALID`、不寫排程。安全但功能不能用。
  - 舊工作台：上一節的「顯示成每天」問題；設定頁用 `NativeRoutineList` 解碼，遇到不認得的 `every_minutes` 會整個清單讀不到（`ROUTINE_SETTINGS_RESPONSE_INVALID`）。【推論】
- **退版前要先停用並刪除間隔排程**：舊 API 的 `due()` 解碼到帶 `every_minutes` 的 definition 會失敗，那位助理**所有**排程（含每日）都不會跑
  （時鐘記 `FA_NATIVE_ROUTINE_CLOCK_AGENT`，其他助理照常）。【推論】刪除會把它移出索引（`native_routines.py:303-340`，只核 `kind == "routine"` 且已停用），
  舊 API 的時鐘就不會再讀到；版本與意圖紀錄保留。還在途的那次要等它結束再退版，否則舊 API 讀它的 definition 版本（`check`、提醒）仍會失敗。【推論】release notes 要寫。
- **Hosted 舊版**：occurrence 形狀和每日相同，舊 Hosted 收得下、讀得懂已存的意圖與回條。卡片參數在 HITL 裡是一般 dict，不受影響。【程式】
- **旗標**：沿用 `FA_NATIVE_ROUTINES_ENABLED`／`FA_NATIVE_ROUTINE_CLOCK`／`FA_NATIVE_ROUTINE_PROPOSALS`，不加新旗標；stage 已全開，release 合併後間隔排程就能被提出（仍要主人逐張批准）。
- **閒置升級（ADR-0009）**：換版只在助理閒置時做。15 分鐘巡檢讓閒置時段變短，但每次回合結束都會檢查是否該換（`native_upgrade_reconciler.py:4`），
  排程觸發遇到版本已換也會用 `idle_only` 換環境（`native_routines.py:748-760`）。預期不會卡住升級。【推論】

## 8. 和 #1355 重疊的地方

#1355（`7f7e5b31`，12-01 合併）改了同一批函式。實作前先 `git fetch` 並 rebase 到最新 `origin/main`，以那時的程式為準，不照本文行號硬改：

- `native_routines.py`：`_check_run_conversation`（91-95）、`trigger` 的 `continuing`（691-701）、`_new_intent`（762-778）、`_reserve` 的 digest 註解（381-387）。乙' 會直接改 `_new_intent` 與 `continuing`。
- `native_routine_wire.py`：`check_command`（78-83）、`routine_origin_for`（275-287）。
- `behavior_native_responses_api.py:211-215`：#1355 只改註解；乙' 會再用到這條空命令 CID 的路徑。
- `native_routine_proposal_tool.py:14-21`（工具說明）、`index.html:5476-5484`（批准卡理由與 `routineText`）：#1355 剛改過文字，本設計會再改同幾行。
- `.claude/skills/verify-workbench/scripts/standin_serve.py`：#1355 讓 standin 的排程回合接在批准對話；本設計的 standin 路徑要能提出並顯示間隔卡，乙' 還要改回每次新對話。
- 測試：#1355 改過 `test_native_routine_api.py`、`test_native_routine_trigger_order.py`、`test_native_routine_proposals.py`、`test_native_reader_cache.py`、`test_native_responses_api.py`、
  `test_web_test_console_routines.py`、`test_web_test_console_workbench.cjs`，本設計會在其中幾個加案例。
- 同時開著的 #1353（排程回合依 Team 規則自動放行，`claude/routine-hitl-auto-approve-8157cb`）改 HITL 審查，不碰同一個函式，但它決定巡檢回合呼叫工具要不要人按；
  2026-12-01 dev 已驗過一次：每日排程在原對話執行，4 次唯讀 Azure MCP 呼叫都由 `toolbox_never` 放行，沒有出卡【實測】。這只證明設成 `never` 的工具不用人按；需要批准的工具仍會出卡。

## 9. 要改的檔案

| 檔案 | 改什麼 |
|---|---|
| `shared_context/native_routine_wire.py` | `NativeDailySchedule`、`NativeRoutineProposal` 加可選 `every_minutes`；`proposal.schedule` 帶上它；`NativeRoutineChange.bounded_content` 讓 reminder 拒絕它；`next_daily_run` 也算間隔 |
| `shared_context/behavior_routine_wire.py` | `latest_occurrence`／`_occurrence` 改成以「這一天的格子集合」計算（沒有 `every_minutes` 時集合只有 `local_time`，行為不變）；89 行的 HH:MM 比對改成「在格子集合裡」 |
| `shared_context/native_routines.py` | `due()` 對有 `every_minutes` 的排程加兩條跳過規則；`delete` 的說明與錯誤訊息；**乙' 才有**：`_new_intent`／`trigger` 的開新對話分支 |
| `shared_context/native_routine_clock.py` | 記跳過的 log（用既有 `_note`）；或由 `due()` 另行回報，實作時擇一 |
| `shared_context/native_routine_proposal_tool.py` | 說明文字、`next_run_at` |
| `shared_context/native_routine_proposals.py`、`native_hitl_api.py`、`native_teams_relay.py` | 只改註解的「daily」 |
| `tests/shared_context/fixtures/native_profile_snapshot.json` | 照 `test_native_profile_snapshot.py` 說明重產；v2 baseline（`native_v2_wire_8a8608dd.json`）不動 |
| `web_test_console/native_hitl.py` | `action_display` 多保存 `every_minutes` |
| `web_test_console/index.html` | `routineDraft`、`routineText`、批准卡理由、設定清單標題、排程分頁說明；停用／刪除確認框沿用 `routineText` |
| `web_test_console/routine_settings.py`、`native.py` | 註解；乙' 時把 `RECEIVED_PAGES` 的估算註解改成間隔排程的量 |
| `.claude/skills/verify-workbench/scripts/standin_serve.py` | standin 能提出間隔卡（乙' 另改回每次新對話） |
| 文件 | 行為規格新增一節（`docs/FA-AGENT-BEHAVIOR-SPEC.md`）、Shared Context README 排程段、工作台 README、`docs/status/CURRENT-STATE.md` |

**不用改**：Hosted 端 turn wire（`behavior_native_turn_wire.py`、`native_received.py`）、RID 公式、`_settle`、保存 key、v2 baseline、部署設定與 CI 旗標檢查（`test_stage_ci_routines.py`）。

## 10. 測試清單

離線（實作 PR 必跑，先寫 RED）：

- `tests/shared_context/test_native_profile_snapshot.py`：`v2_drift() == []`；重產 profile snapshot 後全檔通過。
- `tests/shared_context/test_native_routine_wire.py`：`every_minutes` 收允許值、拒 10／25／1440；reminder 拒；沒有 `every_minutes` 的每日 definition dump 與 `sha256` 不變（拿現有 fixture 比）；proposal 帶或不帶都能解碼。
- `tests/shared_context/test_routine_producer.py`（或 wire 測試）：格子計算（含跨午夜、`local_time` 不在整點）、不在格子上 `ROUTINE_OCCURRENCE_INVALID`、未來 `_FUTURE`、非最近一格 `_STALE`、
  夏令時間時區（如 `America/New_York`）只跳過不存在／重複的那一格。
- `tests/shared_context/test_native_routine_api.py`：`due()` 列最近一格；`pending` 非空時跳過；晚半個間隔跳過；批准前的格子不跑；重啟後只跑下一格；**每日排程的行為逐項不變**。
- `tests/shared_context/test_native_routine_trigger_order.py`、`test_native_routine_turns.py`：同一格重送同一 RID；兩個時鐘重疊只出一個回合；（乙'）每次一個新 CID、重試讀回同一 CID（可從 `933cb7ca` 的測試改回來）。
- `tests/shared_context/test_native_routine_proposals.py`、`test_native_routine_proposal_sdk.py`：允許間隔卡寫出帶 `every_minutes` 的 definition；工具 schema 與 `next_run_at`；舊每日卡不變。
- `tests/shared_context/test_native_routine_clock.py`：跳過的 log 一個狀態只記一次。
- `tests/shared_context/test_web_test_console_routines.py`、`test_web_test_console_workbench.cjs`：批准卡文字含間隔與接下來三次、設定清單顯示間隔並可停用／刪除。
- 反向：拿掉跳過規則，`pending` 測試要 RED；`routineText` 不顯示間隔，卡片文字測試要 RED；把 `local_time` 改可選，`v2_drift` 測試要 RED。
- `verify-workbench` standin：真人路徑走一次「提出間隔排程 → 批准 → 設定頁看到 → 停用 → 刪除」（工作台路徑改了就要附，CONVENTIONS 第 4 節）。

## 11. dev 驗證步驟（要先批准才跑）

前提：排程回合無人值守呼叫 `never` 工具，已在 2026-12-01 於 dev 驗過。那次在 `fa-context-b` 建的每日排程已在同日 16:28 停用（沒有刪除；當天停用後重新讀取，設定頁仍列出它，狀態為「已停用」）。驗證前先確認它不會再觸發，或另開一段新的對話。

1. 讀設定：`deploy/dev/dev.json` 的 API 三個排程旗標是 `"1"`、`fa-context-b` 的 Hosted 是 `"1"`、`fa-context-a` 是 `"0"`（讀檔，未讀回雲端）。
   用 B 就不用改雲端設定；要用 A 得改旗標，屬雲端設定變更，要另批。
2. 部署前查訂閱本月花費離停損線（1650）夠遠；部署照 dev 流程（`--config deploy/dev`）。
3. 確認 dev 8765 工作台（`C:/t/fa-8765`）也是新版；它停著或是舊版時先問總協調，不自己重開（第 6 節的「顯示成每天」問題）。
4. 在 B 開一段**新對話**，請助理「每 15 分鐘看一次 …」，主人在批准卡上確認文字是「全天每 15 分鐘，從 HH:MM 起算」再按允許；設定頁出現且標題正確。
5. 跑 **8 格（2 小時）就停**：每次記第一次模型呼叫的 input tokens、有沒有壓縮、回合時間、時鐘 log（`FA_NATIVE_ROUTINE_CLOCK_DISPATCH`／`_SKIPPED`）。
   期間故意製造一次「前一次還沒結束」（例如巡檢內容需要批准卡、先不按），確認下一格被跳過、沒有堆積；按掉或逾期後，下一格恢復。
6. 甲'：期間在同一段對話送一則訊息，記是否 `busy_refused`；乙'：確認每次一個新對話、工作台「排程」分組列得出來。
7. 結束：設定頁停用並刪除這個排程，確認時鐘不再送。
8. 報告分開寫：離線、standin、dev 各自證明什麼；dev 兩小時的結果不代表 stage 長期的 context 成長。

## 12. 要 Neal 決定或點頭的事

**Neal 2026-12-01 已決定**：1 選甲'（接原對話）；2 最短 15 分鐘，允許值照第 2 節清單，使用者沒說時用 60；3 不另加旗標。第 4 項（dev 驗證範圍）還沒跑，要另外批准。

1. **間隔排程接原對話（甲'）還是每次開新對話（乙'）**（第 5 節；本文不建議其中一案）。
2. 最短間隔與允許值（建議最短 15、沒說時用 60）。
3. 要不要另加「允許間隔排程」的旗標（本文沒有加；stage 旗標已全開，合併上 stage 後就能被提出，仍要主人逐張批准）。
4. dev 驗證的範圍（第 11 節：B、15 分鐘、8 格、跑完刪除）。

## Verified against

- 程式基準：HEAD `88e1b921`（含 #1355 `7f7e5b31`）；`origin/main` `8e7ad1a2` 的差異只在 `web_test_console/bridge.py`、`native.py` 的 `view()`。
- 已讀程式：`shared_context/native_routine_wire.py`（全檔）、`behavior_routine_wire.py`（全檔）、`native_routines.py`（`_same_occurrence`、`_check_run_conversation`、`publish`、`delete`、`_reserve`、`_settle`、`_due_time`、`due`、`_project_reminder`、`trigger` 到 `_finished`）、
  `native_routine_clock.py`（全檔）、`native_routine_proposal_tool.py`、`native_routine_proposals.py`、`native_sdk.py:1140-1155`、`native_hitl_runtime.py` 的 routine 分支、
  `behavior_native_turn_wire.py` 的 routine 相關行與 `canonical_bytes`、`native_turns.py:660-680,1245-1330`、`native_upgrade_reconciler.py` 開頭說明、
  `native_routine_client.py`／`native_routine_auth.py`／`native_routine_api.py`（grep schedule）、`web_test_console/native_hitl.py`、`native.py:30-44,825-870`、`routine_settings.py:60-100`、`index.html` 的 routine 相關行、
  `tests/shared_context/test_native_profile_snapshot.py`（開頭說明、`API_ONLY_MODULES`、`v2_drift`、`_drift`）、`fixtures/native_v2_wire_8a8608dd.json` 的模型清單、`deploy/dev/dev.json` 排程旗標、#1355 的 diff。
- 實際驗證：第 2 節的 `v2_drift` 探測（作者本機的腳本，沒有進 repo；SDK 1.0.34，不改 repo）。沒有跑任何產品測試或雲端操作。
- 限制：巡檢每次的 token 用量、每次新對話的基本 input、舊 API／舊工作台遇到 `every_minutes` 的實際錯誤碼、卡住的 pending 是否都會結束，都沒跑過，文中已標【推論】／【未驗】。

## 參考

- 缺口 5：Azure SRE Agent 對照表的「固定間隔排程」一列。這份對照表是工作階段筆記，沒有進 repo。
- 每日排程接原對話的提案：同樣是沒有進 repo 的工作階段筆記；結論已寫進下一行的 README。
- [Shared Context README：12-01 接原對話](../src/fa-shared-context-poc/README.md#native-routine-same-conversation)、[10-23 每次開新對話](../src/fa-shared-context-poc/README.md#native-routine-fresh-conversation)。
- [ADR-0006 API 排程時鐘](adr/0006-team-trust-boundary-grokbot-mode.md#api-routine-clock)、[ADR-0009](adr/0009-version-model-g-actual-version-idle-upgrade.md)。
