# CURRENT-STATE — FA 開工摘要

> **非權威快照**；先讀 AGENTS 與本檔，再按需讀來源。[維護規範](../CONVENTIONS.md#8-current-state)：60行／UTF-8 8KiB內。
> 2026-12-12（+08）；核對origin/main `359757fc`（#1518）；stage是第71版（2026.12.05-71）。**第58版起存超過4個skill（或模板超8192 bytes、catalog超4096 bytes）後不能退回第57版前的image**（Neal 11-23同意）；56版起刪除後API不能退回56版前。API只送v3、閘門武裝，GUARD="1"（不能關、不退版）。
> 本文不是操作批准；原資料、回條、unknown與費用上限以來源為準。

## 現在在哪

**優先順序（Neal 10-01 21:33）：**「ADR-0006=ADR-0007=多Agent協同合作 > VM桌面 ~=B1 B2 target state」。native真人批准卡片（SP-20、PA-11、E-08）提到最高層（10-02 16:38）。

**環境（[ADR-0008](../adr/0008-environment-tiers-staging-cicd.md)）：** dev＝`faexample`；stage月USD200獨立[預算](../fa-cloud-budget-status.md)，改`deploy/stage/release.json`或手動才部署，**每次都需Neal核准，release PR流程依AGENTS**。無branch protection，合併靠流程。

**進行中：** 舊job lane已退役，舊client方法與讀舊列模型刻意留。相容閘門（#934）stage與dev都武裝；IDLE、RECONCILER仍"0"，快照URL未設。**[ADR-0009註記](../adr/0009-version-model-g-actual-version-idle-upgrade.md#platform-in-place-resume-2026-10-20)：平台原地接續是主路徑，FA換版（`cut`）是備援。** dev走`ci_deploy`（#919，`deploy/dev/`不匯出公開repo）。

**GitHub Actions：** private、free方案（2000分鐘／月），預算USD10；public-sync逾時60分鐘（#1285）；重型套件不跑PR／push。

**沿用設定（[第23版](../progress.md#stage-v23-1008)）：** 排程開（API時鐘＋對話提案）、打字預熱開、stage閒置逾時3600；HITL A／B／t4、對話中換模型開；Teams connector第1波（Work IQ）開；Teams逾時補送（#827）仍關，需Neal。

**ADR-0006（#267）：** 信任邊界見AGENTS。FR-09（#432）：無全域同時上限；同Agent依序、不同Agent並行。

**Neal 10-03「都同意」（[ADR-0007 §9 ⑤](../adr/0007-foundry-hosted-native-first.md#9-決定狀態)）：** 探針由總協調判讀即算數；改程式只留R1（覆寫／刪除／丟棄未提交改動前先問）；CAP-06「＋」限原Team。

## 近期完成

| 批次 | 結果 |
|---|---|
| [ADR-0019 V1～V6](../progress.md#adr0019-v1-v6-1203) | dev跑完：V1、V2、V6過；V3、V4、V5部分通過（寫入入口取秘密沒真環境驗到；ARM runCommand進不了AKS）。跨RG磁碟沒被擋，Neal 12-04接受風險（[ADR](../adr/0019-owner-approved-remediation.md#known-risk-cross-rg-disk)）。 |
| [TA1](../progress.md#ta1-stage-b-1203) | #1389已合：relay改原生Activity、同聊天第二則排隊；Lane 8、效能過。 |
| 第44～64版 | [63～64](../progress.md#stage-v63-1202)間隔排程、依規則放行、B撞TPM修正；62模型分頁；61～50見[progress](../progress.md#stage-v50-1119)；[44、45](../progress.md#stage-v44-v45-1107)真人回合待Neal。 |

## 下一步

1. **skill上限32實測**：Neal在stage實測選5個以上skill（dev、stage都沒實測過）；dev B有一筆Teams同意卡待連線請求，Neal在工作台處理。
2. **模型用量上限**：gpt-6.1-sol 12-02調到每分鐘100萬（capacity 1000，區域上限，dev／stage共用）；12-03 B沒撞限流，但`run_command`未放行、批准逾時沒產出；stage已加x-digest規則（[紀錄](../progress.md#ta1-stage-b-1203)），12-04 08:45讀回。錯誤文案待Neal。**轉交**：B的`web-lookup` skill建好後重跑轉交測試，通過後skill與R1／R2才在stage生效（現只在dev）。`OLDER_RELEASES`的1.0.13／1.0.83待確認（[51](../progress.md#stage-v51-1119)）；`REASONS_DROPPED problem=ids`觀察中。
3. **0015**：第3階段dev過（gpt-6.1-sol-p3，[結果](../adr/0015-team-model-settings.md#phase-3-dev-1130)；6.2-sol專案端點仍400），分頁上stage未測。**其他**：延遲（[量測](../progress.md#perf-coldopen-1201)）；azd端到端（`v2026.10.21-34`前10分鐘PASS、#936未重跑，[紀錄](../progress.md#azd-e2e-public-1021)）；私有化（[ADR-0010](../adr/0010-azd-private-network-option.md)／[0011](../adr/0011-private-mode-cosmos-memory.md)，stage改private已決（10-26），[演練](../progress.md#stage-private-rehearsal-1026)、[10-28](../progress.md#startup-private-1028)；未收DNS existing、延遲、費用）；4a一半、6b、5c、IDLE延後；Teams relay runbook。

## 待核對但不作繁瑣部署gate

| 項目 | 界線／來源 |
|---|---|
| 待Neal | ADR-0019三項12-04已決（[ADR](../adr/0019-owner-approved-remediation.md#neal-decisions-1203)）；建B的`web-lookup` Team Skill；Table內未完成／UNKNOWN舊job數未核（本機連不到，要放行主機或Neal自查，[紀錄](../progress.md#legacy-job-lane-retire-1117)）；E改Responses選版；Teams Activity：TA1已合，舊relay取消發布待Neal；探針與它的Teams app，Neal 12-02：先留著；stage加Teams與relay、Entra redirect-URI寫入、Teams登入、PG稿`5055d28c`送否。Teams批准只收allow_once／deny，依主人oid。stage A重建session要Neal核准。 |
| 第48～55版未驗證 | 原文移到[紀錄](../progress.md#current-state-trim-1202)；仍未結案。 |
| 第59版未驗證 | 多附檔、圖片／PDF等沒測，stage沒實測（全部見[紀錄](../progress.md#stage-v59-1124)）。 |
| 第56～58版未驗證 | 原文移到[紀錄](../progress.md#current-state-trim-1129)；仍要注意：新增助理未完成時刪它勾的skill會卡住（不可挽回，待修）。 |
| 第61～64版未驗證 | 原文移到[紀錄](../progress.md#current-state-trim-1209)；仍未結案。 |
| WebIQ只留toolbox | dev三步都做完（[步驟](../../deploy/README.md#dev-webiq-env-removal)）；stage沒做。 |
| 排程接原對話 | Neal 12-01（[說明](../../src/fa-shared-context-poc/README.md#native-routine-same-conversation)）；dev 12-01原對話無人值守跑1次、`never`不出卡（[紀錄](../progress.md#sre-gap-1201)）；12-02 A接原對話InputTokens約2.8倍、無429；B撞TPM（見下一步2）。 |
| SRE對照 | [0018](../adr/0018-alert-ingress-push.md)入口dev、stage已開；0017、知識庫待Neal；[0023](../adr/0023-alert-incident-lifecycle.md)resolved-only dev r5127測過（[紀錄](../progress.md#alert-e2e-1210)）；stage先換relay再上API。[0028](../adr/0028-sre-as-application.md)已核准；第2～5步dev實測過（[2](../adr/0028-sre-as-application.md#teams-dev-1212)、[3](../adr/0028-sre-as-application.md#step3-dev-1212)、[4、5](../adr/0028-sre-as-application.md#step45-dev-1212)）；stage待release |
| [ADR-0027](../adr/0027-connectors-per-turn.md) | Neal 12-08 connector每回合取，dev已驗。 |
| 接手必知（未修） | `native_turns.py`回合尾巴：Hosted存檔後才標completed（manual／diag／委派等回合先停SDK，上限約15秒，auto不停）；#916已合，dev沒碰到競態。 |
| 開放項目 | 較早9項見[清單](../progress.md#current-state-trim-1116)；發布記send RTT p50／p95。 |
| stage「＋」IAM | #468：Neal實測「＋」仍待；風險#469見[ADR-0008 §6](../adr/0008-environment-tiers-staging-cicd.md)。 |
| ADR-0007／0006 | [0007](../adr/0007-foundry-hosted-native-first.md) N0～N3已合、live PASS；#306記憶風險例外不變；#284draft。0006 T1～T5已部署；T6a／T6b未部署，私人記憶用量未入帳。 |
| 退役Agent、SP | 退役只有operator CLI（[deploy](../../deploy/README.md#retire-agent)）；SP不升全域acceptance；dev tombstone待批（[清單](../progress.md#current-state-trim-1116)）。 |
| 費用 | 12月dev**停損USD900**（[12-13](../fa-cloud-budget-status.md#dev-stop-loss-900-1213)）；量整個訂用帳戶。 |

## 來源入口

- [費用](../fa-cloud-budget-status.md)、[帳本](../context-evaluation-status.json)、[公開repo紀錄](../public-sync.md#公開紀錄)。
