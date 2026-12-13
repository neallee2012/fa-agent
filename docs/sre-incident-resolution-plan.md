# SRE 事件處理：目前涵蓋範圍

> 狀態：2026-12-09（台北時間）精簡。流程以 [ADR-0023](adr/0023-alert-incident-lifecycle.md) 為準；沒列在下表的事件只回報（[ADR-0026](adr/0026-sre-review-fixes.md) 第 6 項）。

名詞：

- **告警綁定**：主人在 FA 建的一筆設定，寫明「哪個資源群組的告警，交給哪位助理、用哪段對話的工具、照什麼指示處理」。Azure 的 action group 把告警送到這筆綁定的網址（[ADR-0018](adr/0018-alert-ingress-push.md) 第 2 節）。
- **背景卡**：告警或排程回合要寫入時出的批准卡。主人沒按就過期，不執行。期限見 [ADR-0020](adr/0020-pending-card-notify.md) 「現況」第 6 點。

## 目前涵蓋的事件（2026-12-09，[ADR-0026](adr/0026-sre-review-fixes.md) 第 6 項）

FA SRE Agent 現在是「值班助手」：收證據、提出一個可回復的動作、主人批准、持續觀察、誠實結案。不承諾自主解決事件。

| 事件類型 | 能做到哪 | 證據 |
|---|---|---|
| VM 被停止（`vm-fa-demo2`） | 查因、提出「啟動」、主人批准後執行、觀察到結案 | dev r5123～r5125 run23、run24 以「已解決」結案（[progress](progress.md#alert-e2e-1209)） |
| AKS 叢集被停止（`aks-fa-demo2`） | 查因、提出啟動、主人批准後執行、觀察到結案 | dev r5125 aks04 實際 start 後以「已解決」結案（[progress](progress.md#alert-e2e-1209)） |
| 已知自動化的停機（例如 MCAPS 每日 deallocate） | 只回報，不提修復 | 合約 `KNOWN_AUTOMATION`（ADR-0028 第 4 步已刪，改由綁定指示寫）；沒有實跑 |
| 其他（app 5xx、網路被擋、磁碟滿……） | 只回報 | 沒驗過 |

助理在「其他」類型仍可能提出修復卡；那是沒驗過的路，主人應當只回報看待，不要直接允許。


## demo 資源群組的範圍

- 測試資源放在 `rg-fa-demo-dev`：`vm-fa-demo2`、`aks-fa-demo2`（[ADR-0019](adr/0019-owner-approved-remediation.md) 第 3 節）。
- ARM connector 用 `fa-arm-demo` 代理，它只在 `rg-fa-demo-dev` 有 `Contributor`。不要擴大到 FA 自己的 RG，也不要重用這個同意帳號去寫 FA 自己的 RG。
- `ca-fa-azmcp-dev`（唯讀 Azure MCP）在 dev 與 stage 的 FA RG 有 Reader、Monitoring Reader、Log Analytics Reader；2026-12-07 dev run11 後，Neal 同意在 `rg-fa-demo-dev` 加了 Reader（[ADR-0023](adr/0023-alert-incident-lifecycle.md) 的 run11 補充）。
- `rg-fa-demo-dev` 沒有 app 遙測（App Insights、Log Analytics 在 FA 自己的 dev／stage RG）。
- 只動 demo RG 與 FA 的 dev／stage，不碰 FA 範圍以外的正式環境。

## 核對基準

- `origin/main` `4b1937cf`；azmcp 角色與 demo RG 沒有 app 遙測沿用 12-06 的唯讀查詢。
