# fa-deep-research 草稿

這是要交給 FA Agent 使用的 deep research Team Skill 草稿。它以 jinlio/deep-research-skill 為基底，嫁接 ramit-mitra/deep-research-skill 的來源分級表，兩者都是 MIT 授權，授權聲明在 `source-tiers.md` 末尾的 Notices，改附檔時不能刪。選擇理由與限制見 [研究報告](../../deep-research-skill-research.md)。

狀態：dev 生效中的是第 8 版（2026-11-29 批准，fa-context-b 新對話選用；還沒實跑，report-template 附檔內容還沒在工作台讀回確認）。第 7 版是最後一個實跑的版本。stage 也是第 8 版：2026-11-30 11:02（+08）在 Team Skills 批准，版本 ID `f7529df2b65ae414c471bf73180a8e87c5596dd2b7c027783c23d0a7faed5704`，批准前讀回本文與 4 個附檔，sha256 都和本目錄一致；fa-stage-b 新對話已選用，原本就開著讀取 skill、讀取附檔、WebIQ 與交辦子任務。stage 還沒實跑。各版各跑了 Q1、Q2 一次，結果見下方「dev 驗收」。第 7 版（gpt-6.1-sol）沒有 P1；Q2 有一個 P2：產業單一來源的預估以「某機構預估」寫法標成 primary，進了發現，Neal 已決定改成標明持有者後放發現，改在第 8 版。其餘是 P3（方法段分流不是逐條、來源表欄位沒照範本、收窄後多一次驗證）。第 5 版用 gpt-5.4-mini 時「發現只放分流到發現的說法」兩題都沒做到；同一版換 gpt-6.1-sol 兩題都做到。每題各一次，不是統計結論。

## 在工作台建立

在 Skills 分頁新增一個 skill，欄位這樣填：

| 欄位 | 內容 |
|---|---|
| 名稱 | `fa-deep-research` |
| 用途 | `SKILL.md` frontmatter 裡 `description:` 後面那一行 |
| 內文 | `SKILL.md` 全文 |
| 附檔 | `source-tiers.md`、`ledger-schema.json`、`verifier-prompt.md`、`report-template.md`，檔名照原樣 |

接著照一般流程批准，再到助理範本選用。只有新對話會生效。

助理範本要勾的能力是 `fa-skills-v1`、`fa-skill-resources-v1`（工作台顯示「讀取 skill 附檔」，沒勾就讀不到 4 個附檔）、WebIQ 與 `fa-delegate-v1`。如果要讀需要 JavaScript 的頁面，再加 Playwright。

## 維護黑名單

`source-tiers.md` 的「Team blocklist」一開始是空的。加網域就是改附檔，會產生新版本，要重新批准。

## 改完後檢查格式

`check_draft.py` 用 FA 自己的 `OwnerSkillDraftInput` 檢查名稱、用途、內文與附檔的上限。請指定要比對的 FA 原始碼樹：

```powershell
src/fa-shared-context-poc/.venv/Scripts/python.exe -I docs/skill-drafts/fa-deep-research/check_draft.py <FA tree>/src/fa-shared-context-poc
```

`check_draft.py` 不是 skill 的一部分，不要上傳。

## dev 驗收（2026-11-28～29，gpt-5.4-mini，每版只跑 Q1、Q2 各一次）

證據留在作者本機，不隨 repo 發布：`q1-pdpa-2023.md`、`q2-datacenter-share.md`（v1）、`q1-v2-*`、`q2-v2-*`、`v3-runs.md`、`v4-runs.md`、`v5-runs.md`、`v5-sol-runs.md`、`v6-sol-runs.md`、`v7-sol-runs.md`，各版檔案 hash 在 `draft-v*-sha256.txt`。

| 版本 | 讀到四個附檔 | 驗證 task | challenge task | 照範本 | 驗證後再搜尋 |
|---|---|---|---|---|---|
| v1 | 不明 | 兩題都沒呼叫 | 兩題都沒呼叫 | 是 | 不適用 |
| v2 | 是 | 兩題成功 | Q1 被拒，Q2 成功 | 是 | Q2 有 |
| v3 | 否 | Q1 不明，Q2 與 challenge 並行送出 | 同左 | 否 | 否 |
| v4 | 是 | 兩題成功 | Q1 成功，Q2 被拒兩次 | 是 | 否 |
| v5 | 是 | 兩題成功 | 兩題成功（都出批准卡） | 是 | 否 |
| v5，gpt-6.1-sol | 是 | 兩題成功，但都先送一次缺來源資訊的驗證再重送 | 兩題成功（沒出卡） | 大致是，方法段分流行與來源表欄位沒照範本 | 否 |
| v6，gpt-6.1-sol | 是 | Q2 一次成功；Q1 因缺條號位置重送一次 | 兩題成功（沒出卡） | 大致是，同上 | 否 |
| v7，gpt-6.1-sol | 是（Q2 只有方法段自述） | 兩題成功；第一次驗證都沒有缺資訊，但都在收窄說法後多驗一次 | 兩題成功（沒出卡） | 大致是，同上 | 否 |

- v3 是 v2 加上九輪靜態審查的約 25 處修改，實跑反而退步：沒讀報告範本，驗證和 challenge 被併在同一則送出。v4 改回以 v2 為底，只加實跑看到的修正，並拿掉 v3 的兩條回合結構規則（「工作訊息必須附工具呼叫」「最後一個 task 之後下一則就是報告」）。哪一條造成退步沒有拆開驗證。
- v4 實跑看到的問題（v5 針對這四項修改）：
  - Q2 把 tier 4 單一來源（Gartner）放進「發現」，分流表規定放「未解問題」。
  - Q1 引用了來源表沒有的 [S6]。
  - Q1 帳本裡有 2025 年個資法三讀修正與組織法初審的原文，但沒寫成說法，報告只說「仍在立法程序中」。
  - Q2 漏掉 451 Research 數字的 low-end case 限定，驗證子任務仍判 supported。
- v5 的結果：
  - 懸空引用沒再出現；Q2 保留了情境範圍（LBNL 9.5–15.3%、arXiv conservative／optimistic）。Gartner 與 451 Research 這次沒出現，那兩項沒直接重測。
  - 最主要的問題：兩題都把被判 insufficient 的內容寫進「發現」和開頭結論，Q2 還寫「可信度：高」。驗證結果目前不影響讀者看到的內容。這是 v2 的原始問題，v4 其實沒測到（v4 Q1 沒有 insufficient 說法，Q2 只有一個 insufficient 推論），所以不能說 v4 修好、v5 退步。
  - Q1 把 2025-10-17 三讀新聞（抽查原頁上版日期 114-10-17）標成 2025-03-27，說成行政院院會時的發言，也沒提 2025 年個資法已三讀修正；驗證子任務只核對摘錄字面，看不到這種錯。
  - 帳本 claim 行缺 kind、corroboration、verdict 欄位，方法段的分流行是事後寫的。
  - Q2 五個說法有三個 insufficient，原因沒查清（可能是 v5 新的情境規則過度觸發，也可能是摘錄太薄）。
- v5 換 gpt-6.1-sol（每題約 220 秒、11–13 個工具）：
  - 發現與開頭結論只用已核實說法；Goldman（tier 4 單一來源）留在未解問題；Q1 分清公布、生效、籌備處成立與正式成立，沒有錯誤歸屬。抽查國發會、籌備處、IEA 2026-04-16 新聞稿都相符。
  - 兩題都先送一次驗證，因摘錄沒附來源標題與發布者，「誰說的」被判不足，補上後重送。skill 只允許錯誤時重試，所以這是偏離；修法是 verifier-prompt 的 evidence 行加 publisher 與 title。
  - Q1 沒讀到 2025-10-17 三讀那頁，但把今日設立狀態列為缺口。
- v6（verifier-prompt 證據行加 title、publisher）換 gpt-6.1-sol：Q2 只驗證一次（7 成立、1 不足），不足的 Deloitte 說法留在未解問題；Q1 仍重送一次，原因換成缺條號位置，v6 的證據行沒有 location 欄。抽查籌備處第 51 條之 1、Deloitte 536 TWh／2% 都相符。
- v7（證據行再加 location）換 gpt-6.1-sol：Q1 第一次驗證 11 項全部成立，沒再因缺條號被保留（v6 Q2 本來就沒重送，前後對照只有 Q1 一次）。兩題都在收窄說法後多驗一次，SKILL 只允許錯誤時重試，判 P3；Q2 的收窄原因只來自助理自述。Q2 把 Gartner、高盛的預估放進發現：說法寫成「某機構預估…」並標成 primary，但 primary 的定義是 tier 1 來源談自己，產業預測不算，所以是偏離分流表（P2，v4 同類）。題目問的正是各來源估計，規則要改哪邊待決定。兩題都沒出卡，每題 172–208 秒。抽查籌備處法規沿革 113-01-01 權責移轉、Gartner 448→980 TWh 都相符。
- 第 8 版（2026-11-29 已在 dev 批准並取代第 7 版，fa-context-b 新對話設定已換；生效版本的 report-template 附檔內容還沒在工作台讀回確認；未實跑）：Neal 決定標明持有者的預估放進發現（2026-11-29）。只改 report-template.md：分流表在「單一來源、tier 4–6 → 未解問題」前加一列「supported 的 opinion、單一來源、tier 4–6 → 發現，寫出持有者並標 single-source」；規則句改成只擋 tier 4–6 的單一來源 fact，並寫明 tier 4–6 來源的預測或估計是發布者的 opinion，不是 primary fact，在發現裡寫成「<持有者> estimates ...」。tier 1–3 來源的估計走法不變。
- 跑 v5 時第一次 Q1 碰到平台換執行環境（v184→v185），回覆沒用 skill、沒呼叫 task，內文帶 `citeturn0web0` 殘留標記；換版本和沒用 skill 的因果是推斷。那次不算 v5 結果，但仍是付費回合。
- 委派的平台行為不穩定：同一類 `task` 有時出批准卡（「系統無法確定這個動作是否在你原本的要求範圍內」），有時直接放行，有時約 0.3–2.5 秒內失敗且沒有卡。從程式推斷，2.5 秒那種是 Auto Review 回 deny（`NATIVE_HITL_REVIEW_DENIED`），0.3 秒那種是呼叫前檢查拒絕；這些拒絕碼只在 Hosted stderr，App Insights 查不到，所以沒有 log 證實。
- 引用抽查：IEA 415 TWh／1.5%（2024）、EI 788 TWh（2025）、Gartner 448→980 TWh、S&P／451 Research 860→1,587 TWh 都對得上原頁。v2 有兩次把讀取日或前一版日期當成發布日，v4 的 `published` 定義已改，抽到的兩筆日期正確。
- 每回合約 26–82 秒，沒撞到 token 上限或 600 秒規則。工作台不顯示每回合 token 數，金額要等隔天的 Cost Management 資料。

## 還沒驗證

- 每版每題只跑一次，版本間的差異可能部分來自模型變異。
- v4、v5 兩次文字規則在 gpt-5.4-mini 上都沒擋住「發現只放分流到發現的說法」；gpt-6.1-sol 做到了，但只各跑一次。讓發現的每句帶 claim id 還沒試。
- v4、v5 的內文改動沒有送靜態審查；v5 的引用只抽查了 Q1 的 S3 一頁。
- `source-tiers.md` 裡的台灣來源（公開資訊觀測站、TFDA）是起草時自己加的，沒有查證；法務部全國法規資料庫在 Q1 實際出現。
- FA toolbox 上的 WebIQ 是否接受 `includeSites`、`excludeSites`、`freshness`。
- 捏造引用、時效、私人材料三種題目（Q3–Q5）還沒跑。
