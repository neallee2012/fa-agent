# 告警回合的分層查證與結論區塊：吸收 Azure SRE Agent POC 的經驗

狀態：**已決定，實作中（dev 待驗）**｜提出日期：2026-12-07 +08｜起因是 Neal 2026-12-07 要把 另一個私有 POC repo（用 Azure SRE Agent 做的五個場景）的經驗「納入 FA SRE Agent 的設計跟實作」。程式的部分：告警回合 prompt 一律加上查證合約；結論區塊檢查走 API 旗標 `FA_ALERT_RESULT_CHECK=1`（預設關，dev 開，stage 未開）。

標示：[原始碼]＝讀了本 repo 或 POC repo 的程式與定義檔，基準見文末；[唯讀查詢]＝對 Azure 的唯讀查詢；[推論]＝沒有直接證據的判斷。

## 背景

- **POC 做了什麼。** 五個場景各有一份 Azure SRE Agent 的 custom agent 定義（`scenarios/*/custom-agent.yaml`），加上 Bicep 部署與觸發方式 [原始碼，POC `0000000`]。最成熟的是場景 5 的 `SharedInfraNetworkRCA`：先讀 ARM 現況、再查 Log Analytics（log 晚幾分鐘才進來），逐層查網路、平台、應用、相依，最後輸出固定的 JSON 結論，欄位包含每層的查證結果與信心 [原始碼，`scenarios/5-*/custom-agent.yaml`]。沒合併的分支 `example-branch` 有 Teams 事件入口：只讀、把告警內容當不可信資料、後續追問留在同一串 [原始碼，分支 `00000000`]。
- **POC 踩到的坑。** 場景 4 的定義檔幾乎是場景 3 的複本；YAML 寫 `agent_type: Autonomous`，Bicep 卻設 `mode: Review`，兩邊說法不一；CCoE 文件寫錯角色 GUID 與 Key Vault 角色範圍 [原始碼]。
- **FA 現況。** 告警經 [ADR-0018](0018-alert-ingress-push.md) 推進來，主人的告警綁定內容是指示，告警本身當 `trigger_data` 傳入；回合後綴已標明 trigger_data 是不可信資料、這個回合只讀、不改任何資源 [原始碼，`native_routine_wire.NativeRoutineTurnSource.suffix`]。要改資源走 [ADR-0019](0019-owner-approved-remediation.md) 的主人批准卡。結果與建議卡送到 Teams 走 [ADR-0020](0020-pending-card-notify.md)，追問留在告警對話走 `TeamsChatFollow`。但回合怎麼查、結論怎麼寫，只靠主人自己寫的綁定內容；dev 綁定寫了「原因、證據、建議下一步」，沒有要求逐層查、也沒有要求講信心或承認查不出來。

## 決策

| POC 的做法 | FA 的處理 | 理由 |
|---|---|---|
| 告警內容當不可信資料 | **已有**，不改 | 回合後綴與 ADR-0018 §5 已寫 |
| 告警入口只讀 | **已有**，不改 | 回合後綴寫「不改任何資源」；要改走 ADR-0019 的批准卡，由 Team 規則把關（2026-12-07 補：[ADR-0023](0023-alert-incident-lifecycle.md) 改成主人的告警指示允許修復時才提一個動作的提案，仍經批准卡） |
| 後續追問留在同一串 | **已有**，不改 | `TeamsChatFollow`（#1444／#1445） |
| 分層查證、先 ARM 後 LAW | **改寫後採用** | 改成不綁特定架構的四層：目前狀態（先讀 ARM）、平台、應用、相依／網路；每層都要記下，正常的也要 |
| 固定 JSON 結論 | **改寫後採用** | 看的人是手機上的 Teams 主人，不是程式，所以改成回覆開頭固定的中文區塊「結論／信心／已查」；API 照 Teams 實際顯示的那段檢查，缺了就標示 |
| 假設驗證、三輪後升級 | **改寫後採用** | 收斂成一句：證據不收斂就寫「原因未確定」和缺什麼，不要猜 |
| Autonomous 與 Review 不一致 | **記成教訓** | FA 的權限只看 Team 規則與批准卡，prompt 只描述、不授權；不會出現兩處設定打架 |
| 角色 GUID、範圍寫錯 | **已查，沒問題** | FA infra 的 17 個角色 GUID 都和變數名稱相符 [唯讀查詢，2026-12-07 `az role definition list`]；唯一的泛用 Contributor 限在 project 範圍（`infra/azd/api-project-contributor.bicep`） |
| 定時健康檢查（Mode C） | **不採用** | FA 已有排程回合 |
| 失敗就停的 adapter 重查驗證 | **不採用** | 太重；Neal 的原則是只做防資料遺失、重複送出、明顯錯誤的最小機制 |
| webtest 串接、寫死的資源 ID | **不採用** | FA 告警本來就是推進來；綁定由每位主人各自設定 |

### 查證合約（一律生效）

告警回合的後綴在「只讀、不改任何資源」之後加上 `ALERT_RCA_CONTRACT` [原始碼，`native_routine_wire.py`]：

- 四層都要查並記下：目前狀態（資源狀態、最近部署、Activity Log；先讀 ARM，因為 log 晚幾分鐘才到）、平台（重啟、副本、主機與資源指標）、應用（失敗請求、例外、錯誤 log）、相依或網路。
- ARM 讀取被拒不影響其他層：照樣查日誌與指標，並先換手上另一個主人指示允許的唯讀工具（例如 Team 的 Azure MCP），還是不行才標「沒查到」。Resource Health 不支援的資源類型（Container Apps 就是）改看該資源的指標與它自己的日誌。
- 日誌要用對的欄位篩到被告警的資源：Container Apps 的表（`ContainerAppHTTPLogs`、`ContainerAppConsoleLogs`、`ContainerAppSystemLogs`）的 `_ResourceId` 是 managed environment，不是 app，所以要用 `ContainerAppName`與 `RevisionName` 篩（`*_CL` 表是 `ContainerAppName_s`、`RevisionName_s`），附一句可用的查詢範本；Application Insights 的表按角色分，先列出 `AppRoleName`，只用被告警 app 的角色，沒有就直說，不拿別的角色的資料。（2026-12-09 起合約不再寫各種資源的篩法，改成告警與檢查回合共用的讀取原則，見 [ADR-0023](0023-alert-incident-lifecycle.md#latest-check)。）
- 後續追問：同一段對話裡主人同意或要求做建議的下一步（「go」「OK」「照你的建議」），就在同一回合做唯讀的那幾步並回報結果；沒有工具的，明說卡在哪。同意下一步不等於批准變更：變更照舊經 Team 規則與主人的卡片。不准只回「我會照這個方向處理」。
- （2026-12-07 補，dev 實測）run9：ARM 讀取被拒、Resource Health 不支援 Container Apps，模型又用 app 的 resource ID 篩 `_ResourceId`（log-fa-dev 裡這些表的 `_ResourceId` 是 `cae-facontext-private`，所以 0 筆），結論「原因未確定、信心低」，還把 `agentsv2`（Foundry Hosted）與 relay 的紀錄當成目標 app 的；run8 用 `ContainerAppName` 查到 12 筆 404。run9 的追問「照你見意」（09:30:31）沒有呼叫任何工具，只回「好，我會照這個方向處理。」。後續追問看得到第一回合的後綴，所以規則放在合約裡，不改 Teams 送出的文字（那段牽涉同一個 RID 的內容比對）。
- 其他層還沒查，不要只憑一層的症狀就下結論；每個假設都要驗。
- 證據不收斂，就寫原因未確定和還缺什麼，不要猜。
- 回覆以這個繁體中文區塊開頭，之後才是證據與主人指示要的其他內容：

```
結論：<最可能原因一句；查不出就寫「原因未確定」>
信心：<高｜中｜低>
已查：
- 目前狀態：<正常｜異常｜沒查到>，<一句證據或沒查到的原因>
- 平台：…
- 應用：…
- 相依：…
```

主人綁定內容要的「建議下一步」照舊放在最後，ADR-0020 的建議卡照舊解析。合約只改模型讀到的文字，不改工具、權限或流程；沒有旗標，因為不遵守的代價只是格式不同 [推論]。

### 結論區塊檢查（`FA_ALERT_RESULT_CHECK=1`）

（2026-12-09）本節的檢查已全部移除，`FA_ALERT_RESULT_CHECK` 與 dev 旗標一併拿掉：這些提示在猜模型回覆的文字，規則隨個案越加越多。下面保留當時的設計作為紀錄；通用做法見[通用做法檢討](../sre-generic-review.md)。

- 只有 API 讀，預設關，只收空值、`0`、`1`；必須同時 `FA_ALERT_RESULT_NOTICE=1`，否則 API 起不來。這些啟動檢查和 `FA_ALERT_RESULT_NOTICE` 一樣，只在 `FA_ALERT_INGRESS=1` 時做（在 `install_alert_routes` 裡安裝）；告警入口關著時這個旗標沒有作用。
- 告警回合完成（`done`）時，`alert_text` 先照 ADR-0020 組好 Teams 要顯示的那段（太長時是摘要），再用 `alert_conclusion_gaps` 檢查：有「結論：」且後面有字、「信心：高／中／低」、四層各有一行「層名：正常／異常／沒查到／未查」、一行「修復提案：」（含「無，<原因>」「不需修改，<原因>」）、一行「處置結果：」（2026-12-07 起，合約要求每則回覆都有，且以處置結果收尾）。允許粗體等標記。結尾留「若需要，我可以…」「要不要我…」這類邀約時，另在第一行加「（格式檢查：結果結尾留了…邀約…）」。缺哪幾塊，就在結果第一行加「（格式檢查：這次結果缺少「…」，結論請到工作台核對）」。
- （2026-12-08 補，dev t56）另外三種提示，對完整回覆檢查，各自一行：結論、根因、信心互相矛盾（`conclusion_conflicts`）；根因只寫「根因已確認／根因未確認，已查：…」（`placeholder_cause`）；根因、證據或已查那幾行說讀了 Activity Log，整則回覆卻缺呼叫者、操作或時間（含時區）（`activity_log_gaps`）。判斷規則見 [ADR-0023 補充：t56](0023-alert-incident-lifecycle.md#t56)。
- 只標示，不擋送出、不重跑回合、不另存資料；失敗或忙碌的回合不檢查。關的時候送出的文字逐字不變。標示那一行加在 ADR-0020 的 4,000 bytes 開頭之外（三行標示都出現時約 300 UTF-16 bytes，加上點名的 skill 名稱），離 relay 的 24,000 上限還很遠。
- 只檢查 `alert_text` 主動送出的告警結果通知。告警回合出了批准卡、主人在 Teams 允許後 relay 直接回的那則結果（`result_text`）不檢查，和建議卡一樣。
- 檢查的是 Teams 看到的那段，不是全文：區塊被擠到後面、摘要時被切掉，主人在手機上一樣看不到，所以也算缺（例外：摘要時「修復提案」「處置結果」和結尾邀約對完整回覆檢查，因為合約把它們放在證據之後）。

## 部署

- （2026-12-09）`FA_ALERT_RESULT_CHECK` 已移除，dev 旗標拿掉，下面 stage 的提案撤回。
- dev：`deploy/dev/dev.json` 開 `FA_ALERT_RESULT_NOTICE=1`（dev 原本沒開告警結果通知）與 `FA_ALERT_RESULT_CHECK=1`。查證合約在 Hosted 組進後綴，檢查在 API；Agent 的 Hosted 版本換到帶合約的版本（ADR-0009 閒置時才升級）之前，完成的告警通知都會帶格式檢查那一行，所以要先確認 Hosted 版本已換再驗。stage 的 release PR 也一樣。驗法：用暫時的 metric 告警規則觸發 dev 綁定，回合結束後看 Teams relay 送出的結果通知是否以結論區塊開頭，結束後刪除暫時規則。
- stage：**不在這個 PR**。提案：dev 驗過後走 release PR，在 `deploy/stage/stage.json` 加 `FA_ALERT_RESULT_CHECK=1`（`FA_ALERT_RESULT_NOTICE=1` 第 69 版已開）；查證合約隨程式一起上 stage，不需旗標。由 Neal 決定。
- 另一個提案（不做）：告警回合完全拿掉寫入工具。現在靠回合後綴與批准卡把關，夠用；要拿掉得改 toolbox 組裝，等有實際誤寫再談。
- 不需要 Entra 變更。

## 核對基準

- POC：另一個私有 POC repo main `0000000000000000000000000000000000000000`；分支 `example-branch` `00000000`。
- Azure：2026-12-07 用 `az role definition list` 對照 `infra/` 內 17 個角色 GUID 與名稱。
- 本 repo：基於 main `bd817b67`（#1445）。讀過 `native_routine_wire.py`、`native_result_notice.py`、`native_result_event.py`、ADR-0018～0021、`deploy/dev/dev.json`、`deploy/stage/stage.json`。
- 測試：`tests/shared_context/test_native_alert_result_notice.py`（區塊範本填好後通過檢查、缺項標示、長回覆切掉區塊、未完成不檢查、開關相依、真 API 送出的文字）、`test_native_alert_ingress.py`（後綴帶合約）。
