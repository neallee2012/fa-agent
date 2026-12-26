# Teams 原生 Activity relay 實作計畫

> 狀態：計畫，2026-12-02（台灣時間）。依據 Teams 研究與審查結論（本機研究筆記，未進 repo）與 [Teams 對話設計](teams-chat-design.md)。不是部署、發布、租戶寫入或 commit 的批准。

這份計畫給在 Teams 跟自己助理聊天的 Team 主人。改的是現行 N2 relay 的協定，從「翻譯成 Responses」改成原生 Activity。主人會看到三個變化。第一，長回合的回覆會自己出現，不用等傳下一則才補上，也沒有 110 秒的「還在跑」。第二，送出後馬上看到「正在輸入」。第三，批准用卡片上的按鈕，不用打「允許 123456」。
不變的規則：FA API 仍是唯一入口，核對主人、用 RID 去重、在助理自己那台 VM 跑回合（ADR-0006）。relay 不叫模型、不存東西。
PR 依序是 TA1（Activity 傳輸）、TA2（卡片批准）。兩者都要先過 E1 探針。另有一個不受 E1 影響的文件 PR，寫入身分冒用的不變條件。

## How to read this

One box is one unit of work. Every box names the evidence that checks it. A nested box is a sub-step of the box above it. Check a box only when its evidence exists, a file, a log line, a screenshot, a test run, or a SHA. The body is a how-to. The appendices explain and record.

The program runs `poteto-mode` skill 的 `playbooks/autopilot-full.md`. 開發 PR 照 `AGENTS.md`，poteto＋ponytail 兩軸 review 清零、checks 全過、GitHub 顯示 CLEAN 後，由該 PR 的 owner 自己合併。TA1、TA2 都改了 Teams 上的互動，合併前停在 merge-ready，等 Neal 看過截圖與影片。stage release PR 一律由 Neal 決定。

Tests alone are not sufficient verification. A PR is verified only when its unit, live, and perf boxes are all checked.

`<verify>/` 指 repo 外的本機驗證資料夾，證據不進 repo；「`x` skill」指本機安裝的同名 skill。

## Program checklist

### Arm the program

- [ ] 把這份計畫交給 Neal，然後停下。Neal 明確說開始才執行。
- [ ] 開工時從 trunk 讀以下檔案，每次巡檢再讀一次。
  - [ ] `git show origin/main:AGENTS.md`
  - [ ] `git show origin/main:docs/teams-chat-design.md`
  - [ ] `git show origin/main:src/fa-teams-relay/README.md`
  - [ ] `git show origin/main:src/fa-shared-context-poc/README.md`（Teams relay 一節）
  - [ ] 本機 skill，`poteto-mode` skill 的 `playbooks/autopilot-full.md`、`swarm` skill、`poteto-mode` skill 的 `playbooks/opening-a-pr.md`
- [x] E3，兩個 stage agent 的發布狀態。已於 2026-12-02 唯讀讀回。fa-stage-b 的 bot 已刪，現在是 `not_published`。fa-stage-a 從 10-05 起直接發布（N1）。證據在本機驗證筆記（未進 repo）。Neal 12-02 決定下架 fa-stage-a，見下一項。
- [x] 下架 fa-stage-a。總協調於 2026-12-02 刪除它的 legacy Azure Bot Service 資源（S1，endpoint 指向 fa-stage-a 的 `activityprotocol`），刪前已備份。之後 Teams 送來的訊息沒有 bot 可以轉進 agent。兩分鐘後讀回 agent，`agent_endpoint` 沒變：`publish_approval_status` 仍是 `no_approval_needed`，protocols 仍含 `activity`，授權仍含 `BotServiceRbac`。官方文件沒有寫取消發布的流程。要清掉 endpoint 上的 `activity`，或從組織的 Teams app 目錄移除這個 app，都是另外的雲端或租戶寫入，等 Neal 決定。
- [x] 開一個只改文件的 PR，不依賴 E1，因為它也適用於現行 relay。照 `AGENTS.md` 文件 PR 的一般流程，不走本計畫的十 lane 驗收。內容是在 ADR-0006 的 Teams 一節和 `docs/teams-chat-design.md` 的「信任」一節寫入不變條件：relay agent 與 project 層級永遠不授予 `Microsoft.CognitiveServices/accounts/AIServices/agents/endpoints/UserIdentityImpersonation/action`。這個完整名稱已於 2026-12-02 用 `az provider operation show --namespace Microsoft.CognitiveServices` 讀回。PR 附一次 `az role definition list --custom-role-only` 的結果，證明 dev 沒有自訂角色含這個權限。 已合併（#1375）。
- [x] E1 與 E2 一起向 Neal 申請一次批准，因為兩者用同一個探針、同一次發布。E2 不擋 TA1。 Neal 12-02 批准做探針（含 dev 一鍵發布）。
- [ ] E1，原生 Activity 探針，在 dev 跑，不叫模型。探針用 `host.agent_app` 的 `@app.activity("message")` 寫法，也就是 TA1 會用的寫法，不用 `request_handler`。 **12-02 跑完。** sleep 600 的回覆沒送出；`/foundry_new_preview` 後兩個 id 都沒換。Neal 12-02 決定：長回合上限約 280 秒可以接受；TA1 可以小改 API，讓同一段 Teams 對話換成新的 FA 對話。TA1 開工仍待 Neal 說開始。結果見 [Appendix A](#appendix-a-prototype-evidence)。
  - [x] 把 `teams-card-echo` 的 image 升到 `azure-ai-agentserver-activity==1.0.0`，完整釘版，`pip check` 通過。證據是 image digest。 改建新 agent `fa-teams-activity-probe`，不動 `teams-card-echo`；digest 見 Appendix A。
  - [x] 在 dev 建新版本並一鍵發布「Just you」。發布前後各列一次 bot 清單，證據是兩份清單的差異。 改用 REST 發布（`publishScope: "Shared"`）；前後清單相同。
  - [x] 確認 agent 進入 Running。證據是 `agent_endpoint` 讀回，以及一個 Hosted session。 只宣告 `activity` 的第 1 版 5 分鐘內沒進 Running，加宣告 `invocations` 的第 2 版 51 秒後進了。
  - [x] 從 Teams 送一則訊息。在 `agent_app` 的 handler 裡讀到 `x-agent-user-id`，log 印出 sha256 前 12 碼，等於 Neal oid 的雜湊。記下 handler 裡從哪個物件讀到 header。
  - [x] 對話 id。log 印出 `x-agent-conversation-id` 與 `context.activity.conversation.id` 的雜湊，以及 `conversation.conversation_type`。在 Teams 打 `/foundry_new_preview` 後再傳一則，記下哪一個 id 變了，或指令根本沒進容器。 指令以文字進容器，兩個 id 都沒換（個人聊天）。
  - [ ] 探針送出「正在輸入」後過 2 秒再回覆。Teams 截圖看得到輸入中的提示。 Teams 那一輪沒存到探針的 typing log，畫面也沒有證據。
  - [ ] 探針 sleep 150 秒和 600 秒後各回一則。兩則都出現在 Teams，log 記下 handler 還活著的時間。 150 有送出（有訊息 id，畫面沒確認）；600 沒送出（session 先停）。
  - [x] 同一段時間裡，log 記錄每個 `activity.id` 進 handler 幾次，以及晚到的回覆是怎麼送出的（HTTP 請求一直開著，或先回 202 再另外送）。Teams 若在 15 秒後重送，這裡會看到第二次進入。
  - [ ] 探針回一張有兩顆按鈕的卡片，按下後 log 印出 `activity.value`，探針回「收到 allow」。 按下後有兩則 message 進 handler；`value` 和回覆沒有留存證據。
  - [x] 探針用串流送一段分批文字。截圖看得到逐步出現；沒有的話記下「不支援」。 個人聊天看得到（Neal 確認）；Copilot 視窗沒有證據。
  - [x] 直接呼叫探針的 activity endpoint，body 裡的 `from.aadObjectId` 填別人的 oid。log 裡的 `x-agent-user-id` 仍是呼叫者自己的 oid 才算過。
  - [x] 結果寫進 Appendix A，含 image digest、時間與截圖路徑。任一項失敗就停在這裡，回報 Neal，TA1 不開工。 沒有截圖，改記 Neal 貼回的文字。
- [x] E2，主動送訊探針，和 E1 同一個探針。探針在一則訊息裡存下對話位址，閒置超過 300 秒後由另一個協定觸發送出一則。只記錄結果，給之後另寫的主動送訊計畫用。 個人聊天閒置 427 秒後送達。
- [x] 請 Neal 決定主人的角色要不要改成 Foundry Agent Consumer、範圍只到 relay agent，取代 project 層級的 Foundry User。這是 IAM 寫入，不在 TA1、TA2 的 diff 裡。 Neal 12-02：先不改。
- [ ] Neal 說開始後，用 `/loop 1h` 和下面的巡檢 prompt 設好巡檢，不靠記憶。
- [ ] 巡檢 prompt 原文照用。"Re-read the execution playbook from trunk. Audit the operation against it and fix drift in this tick. Probe every active lane and judge progress by side effects only. Stand down a stuck lane and dispatch its replacement now. Then post a short status message to the operator in chat only when the audit found a tracked change that no earlier status message reported, such as a PR opened, a code-ready head, a round launched or closed, a verdict, a merge, a stuck agent and the action taken, a blocker added or cleared, or a decision only the operator can make. Name every such change and nothing else. Do not repeat a table, the merged list, or an unchanged blocker. If the audit found none, end the turn with no reply text. Either way, log this tick's row in your decision trail. The row names the items reported, or none."
- [ ] Neal 說暫停或停止時，立刻叫每個 owner 停止一切寫入。

### Spawn owners

- [ ] 每個 PR 派一個 owner，負責 autopilot-full 列的完整流程。
- [ ] 依這個順序。
  - [ ] TA1 在 E1 全過後才開工，從 `main` 開分支。 E1 沒全過。Neal 12-02 接受 sleep 600 以約 280 秒上限處理，`/foundry_new_preview` 以改 API 處理（決定 4）；正在輸入的畫面由 TA1 Lane 3 驗，卡片的 `value` 與回覆由 TA2 驗。
  - [ ] TA2 在 TA1 合併並部署到 dev 之後才開工。兩者都改 `src/fa-teams-relay/main.py`，不平行。
- [ ] 守住檔案範圍。TA1 只改 `src/fa-teams-relay/**`、`tests/fa_teams_relay/**`、`deploy/dev/dev.json`、`docs/teams-chat-design.md`，以及決定 4 需要的 `src/fa-shared-context-poc/shared_context/native_teams_relay.py`、`src/fa-shared-context-poc/README.md` 和 `tests/shared_context/test_native_teams_relay*.py`。TA2 也可以改這三處。
- [ ] 守住審查關卡。TA1、TA2 改了互動，合併前等 Neal 在對話中看過截圖與影片。

### PR mechanics, for every PR

- [ ] 用 `gh`。`command -v origin` 找不到就記下改用 `gh`。
- [ ] 照 Opening a PR 開 ready 的 PR，不開 draft，`gh pr create --base main`。
- [ ] 推送前跑一次相關的 pytest。hooks 保持開著。
- [ ] 每次 commit 前自己重讀 diff 刪掉多餘內容（本機沒有 `/deslop`），review 前跑 `/no-comments`。
- [ ] 依 `poteto-mode` skill 的 `references/bugbot-triage.md` 處理每則自動審查留言。
- [ ] code-ready 回報與 babysit 前 rebase 到最新 trunk。之後只在 merge 前、`git merge-tree` 顯示衝突、或 trunk 的改動造成 CI 失敗時才再 rebase。

### Verdict and merge, for every PR

- [ ] code-ready 的 head 跑一次完整驗收。一個 gates lane、該 PR **Verify, live** 的十個 lane、**Verify, perf** 的效能 lane，加上至少兩個 audit lane，各有自己的重點，讀 diff 和回條，不信 PR 說明。總協調在判定前核對 merge-ready 報告裡的回條。之後只有新行為、重新設計或大幅新 diff 才再跑完整一輪；rebase、解衝突或小修只派一位驗收者看新 head。
- [ ] 每個 lane 都 `PASS` 才算過。問題退回 owner，lane 記成備註的缺陷也一樣。新 head 要重新判定，只有依 `poteto-mode` skill 的 `playbooks/shipping.md` 的 patch-id 規則仍有效的結果可以沿用。
- [ ] 判定通過、兩軸 review 沒有 P1／P2、`gh pr checks` 全部通過且 CLEAN、Neal 看過截圖與影片後，owner 自己 squash merge。rebase 後 patch-id 不變才沿用原判定。

### Boot recipe, for every live lane

live lane 跑在 dev，不是雲端 VM。Teams 用戶端只有 Neal 的帳號看得到這個 Teams app。

- [ ] `git fetch origin <head-branch> && git checkout <head SHA>`，在自己的 worktree，路徑一律從 worktree 根目錄 `Join-Path`。
- [ ] trunk 與 head 要同時在線。現有的 `fa-teams-relay-a`（Responses 版）保留當 trunk，不動。head 另建一個 relay agent `fa-teams-relay-a-activity`，接同一個 FA Agent，`deploy/dev/dev.json` 的 `FA_TEAMS_RELAY_AGENTS` 加上它的 oid。建 agent 與 API 設定是 dev 部署，照常設批准；新 agent 的一鍵發布是租戶寫入，第一次要 Neal 批准。TA1 合併並驗收後，才請 Neal 決定是否取消舊 relay 的發布。
- [ ] 在 dev ACR build head 的 relay image，更新 `fa-teams-relay-a-activity` 的版本。等 `agent_endpoint` 讀回含 `activity`，Hosted session 能建立。
- [ ] head 改了 API 時（TA1 的決定 4），把 head 的 API 部署到 dev，讀回 revision。trunk relay 共用同一個 dev API。dev 部署照常設批准。
- [ ] Teams 的操作由 Neal 傳訊息，或在 Neal 授權後用 computer-use 操作 Teams 桌面版。唯讀檢查用 dev Log Analytics 和 API 的回條讀取。8765 不碰。
- [ ] 截圖存到 `<verify>/teams-activity/<pr-id>/lane-<n>/<slug>.png`，報告附上路徑。

## 把 relay 改成原生 Activity 協定 (TA1)

**Depends on.** E1 全過，或 Neal 接受沒過的項目（12-02 已接受 sleep 600 與決定 4，見 E1 一項）。

**Files.**

- [ ] Edit `src/fa-teams-relay/main.py`。
- [ ] Edit `src/fa-teams-relay/requirements.txt`。
- [ ] Edit `src/fa-teams-relay/Dockerfile`，只在入口或 port 需要改時。
- [ ] Edit `src/fa-teams-relay/README.md`。
- [ ] Edit `tests/fa_teams_relay/test_teams_relay.py`。
- [ ] Edit `deploy/dev/dev.json`，在 `FA_TEAMS_RELAY_AGENTS` 加上 head relay 的對照。
- [ ] Edit `docs/teams-chat-design.md`。
- [ ] Edit `src/fa-shared-context-poc/shared_context/native_teams_relay.py`、`src/fa-shared-context-poc/README.md` 和 `tests/shared_context/test_native_teams_relay*.py`，只為決定 4。

**Build.**

- [ ] `main.py` 改用 `ActivityAgentServerHost`，在 `host.agent_app` 上用 `@app.activity("message")` 收訊息。`RelayTurn` 的欄位來源改成 `activity_id`＝`context.activity.id`、`user_oid`＝header `x-agent-user-id`（讀法照 E1 記下的物件）。API 契約（`/teams-relay/v1/turns`、`/decisions`、`/acks`）一個欄位都不改，唯一例外是決定 4（Neal 12-02 同意）。
- [ ] `chat_id` 用 E1 證明 `/foundry_new_preview` 之後會換新的那個 id，維持設計決定 4（平台開新對話時 FA 也開新對話）。兩個 id 都不會換時，不自己挑，把決定 4 交回 Neal，TA1 停在這一步。 E1 兩個都沒換。Neal 12-02 決定由 relay 認指令文字，並同意小改 API：`TeamsChat` 那一列可以換成新的 FA 對話。`chat_id` 取 `context.activity.conversation.id`；新對話記在 API 的 `TeamsChat`，relay 和 API 之間怎麼傳由 TA1 owner 設計，照常 review。見 Appendix A 的「決定 4」。
- [ ] 同一個 `activity.id` 只送一次最終回覆。E1 看到重複進入時，relay 在程序內記下處理中的 `activity.id`，後到的那次只送「正在輸入」、不送最終回覆。這是推論的做法，前提是同一對話的重送落在同一個 relay session；E1 沒看到重複進入就不加。
- [ ] 收到訊息先送「正在輸入」，輪詢期間每 3 秒續送一次。E1 證明串流可用時，`running` 狀態改送一則說明文字的串流更新。
- [ ] 拿掉 `WAIT_SECONDS = 110`。改成一直輪詢到最終狀態，上限取 E1 量到 handler 還活著的時間減 60 秒。超過上限才回 API 給的 `running` 文字。 Neal 12-02 接受上限約 280 秒（E1 在 `idle_timeout_seconds` 300 下推算），超過的回合靠下一則補上。
- [ ] 一對一對話照舊帶 `X-FA-Relay-Ack: 1`。判斷改看 `context.activity.conversation.conversation_type` 是否為 `personal`；這個欄位值要由 E1 的 log 確認，官方頁沒寫。 E1：個人聊天是 `personal`，Copilot 視窗的一對一卻是 `groupChat`。最終回覆照舊先 `send_activity` 成功再打 `/acks`。relay 在送出前掛掉時，API 的「補上先前的回覆」仍會在下一則附上它，所以這條路保留。
- [ ] 印一行 `FA_RELAY_TIMING activity=<sha256(activity.id) 前 12 碼> received_ms=… first_feedback_ms=… api_final_ms=… sent_ms=…`，給效能驗收用。relay 不知道自己的 oid，算不出 `tr-` RID，所以記 activity 的雜湊；效能規則不靠 RID 對照。
- [ ] `requirements.txt` 換成 `azure-ai-agentserver-activity==1.0.0` 的完整釘版，沿用 Dockerfile 的 `--no-deps` 加 `pip check`。
- [ ] 設計文件的 N2 一節改寫成 Activity 版：資料來源、等待上限、輸入中提示、一則一回覆。若 `chat_id` 的來源和現行不同，寫明 dev 上既有的 Teams 對話會各開一個新的 FA 對話一次。

**You see.**

- [ ] Teams 送出後 2 秒內出現輸入中的提示。
- [ ] 回合跑 200 秒，回覆自己出現在 Teams，不需要再傳一則。
- [ ] relay log 每則訊息有一行 `FA_RELAY_TIMING`，`sent_ms - api_final_ms` 小於 4000。

**Verify, unit.** Tests alone are not sufficient verification. A PR is verified only when its unit, live, and perf boxes are all checked.

- [ ] `tests/fa_teams_relay/test_teams_relay.py` 改成餵 Activity dict 給真的 ASGI app，FA API 用 `httpx.MockTransport`，時鐘可注入。新增的情境：主人拿到最終回覆；缺 `x-agent-user-id` 回固定文字且沒打 API；同一個 `activity.id` 兩次送出同一個 body；E1 看到重複進入時，加「同一個 `activity.id` 同時進來兩次只送一次最終回覆」；跑超過 110 秒仍送出最終回覆；送出失敗時不打 `/acks`；群組對話不帶 ack header；圖片或檔案回「v1 只收文字。」且沒打 API；`/foundry_new_preview` 文字會讓 API 開新對話，其他文字不會。用 Bash 跑 `src/fa-shared-context-poc/.venv/Scripts/python.exe -m pytest -q --capture=sys -p no:cacheprovider tests/fa_teams_relay`，`PYTHONPATH` 指向 worktree 的 `src/fa-teams-relay`。
- [ ] API 端只為決定 4 改動。跑 `tests/shared_context/test_native_teams_relay*.py`，新增「`/foundry_new_preview` 之後的下一則進新的 FA 對話」，其他情境結果不變。

**Verify, live.** Tests alone are not sufficient verification. A PR is verified only when its unit, live, and perf boxes are all checked. Eleven lanes on `claude-sonnet-5-5` at the PR head, per the boot recipe.

- [ ] Lane 1. Regression lane against trunk. 在 trunk relay（Responses 版）和 head relay 各傳「1+1 等於多少」。Save `short-reply.png`. Pass when 兩邊都在 Teams 回出答案，且和工作台裡同一回合的最後回覆一致；dev API 已是 head 版本時 trunk 照常。
- [ ] Lane 2. 請助理用 shell 執行 `sleep 200` 再回「完成」。Save `long-turn.png`. Pass when head 的「完成」自己出現在 Teams，trunk 這邊記錄的是「還在跑」文字。
- [ ] Lane 3. 傳一則訊息後馬上截圖。Save `typing.png`. Pass when 2 秒內看得到輸入中的提示。
- [ ] Lane 4. 觸發一個需要批准的工具，回覆「允許 代碼」。Save `typed-approval.png`. Pass when 回合繼續並在 Teams 收到最後回覆。
- [ ] Lane 5. 用 relay 的 activity endpoint 對同一個 `activity.id` 送兩次（回覆送不出去沒關係）。Save `dedupe.png`. Pass when API 只有一個 `tr-` RID 和一個回合。
- [ ] Lane 6. 回合跑到一半時讓 relay session 消失（刪 session 前先取得 Neal 批准），等回合完成後再傳一則。Save `relay-lost.png`. Pass when 第二則的回覆前面附上「先前的回覆：」，內容是第一則的回覆。
- [ ] Lane 7. 由不是主人的帳號傳訊息；dev 沒有第二個帳號時記為 blocked 並說明。Save `non-owner.png`. Pass when 對方收到「這個助理只回應它的主人。」，API 沒有新回合。
- [ ] Lane 8. 連傳兩則需要約 30 秒的問題。Save `queue.png`. Pass when 兩則回覆都出現，順序和傳送順序一致。
- [ ] Lane 9. 直接呼叫 head relay 的 activity endpoint，body 的 `from.aadObjectId` 填主人的 oid，呼叫者不是主人；dev 沒有第二個身分時記為 blocked 並說明。Save `forged-sender.png`. Pass when API 回 `refused`，沒有新回合。
- [ ] Lane 10. 傳一則訊息，回合完成後查 Teams 對話與 relay log。Save `one-reply.png`. Pass when 這則訊息在 Teams 只出現一則最終回覆，log 裡這個 `activity.id` 只有一行 `sent_ms`。
- [ ] Lane 11. 在個人聊天傳一則，再傳 `/foundry_new_preview`，再傳「我剛剛問了什麼？」。Save `new-conversation.png`. Pass when 最後一則進了新的 FA 對話（工作台看得到新對話），舊對話沒有新回合。

**Verify, perf.** Tests alone are not sufficient verification. A PR is verified only when its unit, live, and perf boxes are all checked.

- [ ] Metric. 從 relay 收到訊息到 Teams 收到最後回覆的時間，扣掉 API 回 `done` 之前的時間，也就是 relay 自己加的延遲。trunk 沒有輸入中提示，所以另外量 head 的 `first_feedback_ms - received_ms`。
- [ ] Probe. trunk 和 head 交錯各送 10 則短問題。trunk 用 relay 請求的結束時間對照 API 回條的完成時間；head 用 `FA_RELAY_TIMING`。2026-12-02 查過 dev Log Analytics 工作區只有 `ContainerAppConsoleLogs` 等 Container Apps 的表，沒有 `AppTraces`，所以先找出 relay 的 log 落在哪裡；trunk 量不到時記下原因，只套下面的絕對上限。
- [ ] Baseline. 先記下 trunk 的中位數與最大值。
- [ ] Rule. head 的 relay 延遲中位數不超過 trunk 加 1 秒，最大值不超過 4 秒；`first_feedback_ms - received_ms` 每則都不超過 2000。任一條不符就不合併。

**Review gate.** The operator reviews before merge.

- [ ] 把 Lane 2、3、6 的 screenshot 複製到 `<verify>/teams-activity/review/TA1-review-<slug>.png`。
- [ ] 錄一段 30 到 60 秒的 video，內容是 Lane 2 的長回合在 Teams 自己出現。存成 `<verify>/teams-activity/review/TA1-review.mp4`。
- [ ] 把截圖與影片交給 operator（Neal）看。停在 merge-ready，等 Neal 說可以。

**Merge.**

- [ ] 總協調在確切 head SHA 上判定通過。
- [ ] 自動審查留言處理完。
- [ ] 判定後 rebase 到最新 trunk，patch-id 不變。
- [ ] owner 自己 squash merge，然後部署到 dev API 與 dev relay，讀回 API revision 與 relay agent 版本。

## 用 Teams 卡片按鈕批准 (TA2)

**Depends on.** TA1 已合併並在 dev 跑過 Lane 4。

**Files.**

- [ ] Edit `src/fa-shared-context-poc/shared_context/native_teams_relay.py`。
- [ ] Edit `tests/shared_context/test_native_teams_relay.py`。
- [ ] Edit `src/fa-teams-relay/main.py`。
- [ ] Edit `tests/fa_teams_relay/test_teams_relay.py`。
- [ ] Edit `src/fa-shared-context-poc/README.md` 與 `src/fa-teams-relay/README.md` 的 Teams relay 一節。

**Build.**

- [ ] `RelayReply` 加一個選填欄位 `approvals`，每筆是 `{code, tool}`，只在 `needs_approval` 與附上「先前的訊息還在等你處理」時有值。舊 relay 忽略它，文字照舊含代碼。
- [ ] relay 收到 `approvals` 時，每筆送一張 Adaptive Card，內容是工具名稱，按鈕「允許一次」與「拒絕」用 `Action.Submit`，`data` 是 `{"fa_choice": "allow_once" | "deny", "code": "<6 碼>"}`。卡片版本照 E1 實測可顯示的版本。
- [ ] relay 的訊息 handler 先看 `context.activity.value`。有 `fa_choice` 和 `code` 就組 `RelayDecision` 打 `/teams-relay/v1/decisions`，`activity_id` 用這次按鈕的 `activity.id`。API 的 decisions 路由不改。
- [ ] 打字的「允許 代碼」照舊可以用。

**You see.**

- [ ] 需要批准時，Teams 出現一張有「允許一次」「拒絕」兩顆按鈕的卡片。
- [ ] 按「允許一次」後 5 秒內出現 API 回的處理結果，回合完成後最後回覆自己出現。

**Verify, unit.** Tests alone are not sufficient verification. A PR is verified only when its unit, live, and perf boxes are all checked.

- [ ] `tests/shared_context/test_native_teams_relay.py` 新增：`needs_approval` 回覆帶 `approvals`，代碼和文字裡的一致；沒有待批准項目時沒有這個欄位。跑 `tests/shared_context/test_native_teams_relay*.py`。
- [ ] `tests/fa_teams_relay/test_teams_relay.py` 新增：`approvals` 變成卡片；帶 `value` 的 activity 打 `/decisions`，body 的 `choice` 與 `code` 正確；`value` 缺欄位時當一般訊息。跑 `tests/fa_teams_relay`。

**Verify, live.** Tests alone are not sufficient verification. A PR is verified only when its unit, live, and perf boxes are all checked. Ten lanes on `claude-sonnet-5-5` at the PR head, per the boot recipe.

- [ ] Lane 1. Regression lane against trunk. 在 trunk（TA1）和 head 各觸發一個需要批准的工具。Save `approval-trunk-head.png`. Pass when trunk 顯示含代碼的文字，head 顯示卡片且文字裡仍有代碼。
- [ ] Lane 2. 按「允許一次」。Save `allow.png`. Pass when 回合繼續，最後回覆自己出現在 Teams。
- [ ] Lane 3. 按「拒絕」。Save `deny.png`. Pass when 收到「已拒絕，這一步沒有執行。」（2026-12-26 起：卡片改成「⛔ 已拒絕」，回合做完後收到它的回覆，見 [ADR-0020](adr/0020-pending-card-notify.md#deny-result)）。
- [ ] Lane 4. 同一張卡片連按兩次「允許一次」。Save `double-click.png`. Pass when 只有一個決定寫入，兩次都回同一個結果。
- [ ] Lane 5. 先在工作台處理，再按 Teams 卡片。Save `already-handled.png`. Pass when 收到「這個項目已處理過。」（2026-12-25 起：選了不同的，說出當時的決定；選了同樣的，第一次按下和在 Teams 決定的一樣，「允許」會接著收到下一張卡或結果，見 [ADR-0020](adr/0020-pending-card-notify.md#held-card)）。
- [ ] Lane 6. 先允許再按同一張卡的拒絕。Save `opposite.png`. Pass when 收到「這個項目已處理過。」（2026-12-25 起說出當時的決定，見 [ADR-0020](adr/0020-pending-card-notify.md#held-card)），決定沒變。
- [ ] Lane 7. 不按卡片，改打「允許 代碼」。Save `typed.png`. Pass when 照常允許並完成。
- [ ] Lane 8. 觸發一個排程（routine）批准。Save `routine.png`. Pass when 沒有卡片，只有「請到工作台處理」的文字。
- [ ] Lane 9. 讓長回合在 TA1 的上限後才進入等批准，再傳下一則訊息。Save `pending-card.png`. Pass when 下一則的回覆附上「先前的訊息還在等你處理」與那張卡片（2026-12-25 起是「這則還沒送出，請先處理下面的事…」與那張卡片，見 [ADR-0020](adr/0020-pending-card-notify.md#held-card)），按下後回合完成。
- [ ] Lane 10. 由不是主人的帳號按主人卡片的副本；dev 沒有第二個帳號時記為 blocked 並說明。Save `non-owner-card.png`. Pass when 回「這個助理只回應它的主人。」，決定沒有寫入。

**Verify, perf.** Tests alone are not sufficient verification. A PR is verified only when its unit, live, and perf boxes are all checked.

- [ ] Metric. 從按下按鈕（head）或送出代碼（trunk）到 Teams 出現處理結果的時間。
- [ ] Probe. trunk 與 head 交錯各做 5 次允許，用 `FA_RELAY_TIMING` 的 `received_ms` 與 `sent_ms`。
- [ ] Baseline. 先記下 trunk 打字批准的中位數。
- [ ] Rule. head 的中位數不超過 trunk 加 1 秒，且每次都不超過 5 秒；不符就不合併。

**Review gate.** The operator reviews before merge.

- [ ] 把 Lane 1、2、9 的 screenshot 複製到 `<verify>/teams-activity/review/TA2-review-<slug>.png`。
- [ ] 錄一段 30 到 60 秒的 video，內容是從出現卡片、按允許到收到最後回覆。存成 `<verify>/teams-activity/review/TA2-review.mp4`。
- [ ] 把截圖與影片交給 operator（Neal）看。停在 merge-ready，等 Neal 說可以。

**Merge.**

- [ ] 總協調在確切 head SHA 上判定通過。
- [ ] 自動審查留言處理完。
- [ ] 判定後 rebase 到最新 trunk，patch-id 不變。
- [ ] owner 自己 squash merge，然後部署到 dev API 與 dev relay，讀回 API revision 與 relay agent 版本。

## Close the program

- [ ] 上面每個框都有證據。
- [ ] 更新 `docs/status/CURRENT-STATE.md` 的 Teams 一列，並在 `docs/progress.md` 記錄 E1 與 TA1、TA2 的 dev 實測。
- [ ] 照 autopilot-full 的報告格式回報 Neal，並列出接下來要 Neal 決定的事：stage 要不要開 Teams relay（要走 release PR，加上 fa-stage-a 改成發布 relay 的租戶寫入），以及主動送訊要不要另開計畫。

## Appendix A. Prototype evidence

### E1、E2 結果（2026-12-02，dev）

12:35～14:47（台灣時間，下同）在 dev 跑。探針程式在 [`scripts/teams-activity-probe/`](../scripts/teams-activity-probe/main.py)，不叫模型、不碰 FA API。證據放在 `<verify>/teams-activity/e1/`，不進 repo，包括建立與發布的請求和回應、session log、App Insights 匯出，以及 Neal 從 Teams 貼回的文字。**沒有截圖**（`shots/` 是空的），畫面上的結果以 Neal 貼回的文字和口頭確認為準。ID 只記 sha256 前 12 碼。每項標明證據是送出端的 log，還是 Neal 的確認（`neal-confirm-*.txt`，口頭確認也記在裡面）。

**和計畫不同的地方。**

- 沒有升級 `teams-card-echo`，另建 agent `fa-teams-activity-probe`，不動舊 agent。
- 發布用 REST `POST {project}/agents/{name}/microsoft365/publish?api-version=v1`（`publishScope: "Shared"`、`performBotRegistration: true`），不是 portal 的一鍵發布。Teams app 名稱「FA Activity Probe」。
- 釘版 `azure-ai-agentserver-activity==1.0.0`、`azure-ai-agentserver-core==2.3.0`、`azure-ai-agentserver-invocations==1.3.0`、`microsoft-agents-*==1.9.0`（1.10.0 發布未滿 7 天）。Dockerfile 照 relay，`--no-deps` 加 `pip check`。

**Image**（ACR `crfacontextpocdemo`，repo `teams-activity-probe`，ACR run `dscx`、`dscy`、`dsd0`）：

| 版本 | digest | 宣告的協定 | 說明 |
|---|---|---|---|
| 1 | `sha256:a3634e1213c19532c95af3243ee60217cd355d4d61292e699fd729e0d74e01d3` | `activity` | 沒進 Running |
| 2 | 同上 | `activity`、`invocations` | 進 Running |
| 3 | `sha256:6dec970c36f0897e0fe02a58db4899ab3c81fe6024b670645c4ff92b72dda2a3` | 同上 | log 一行一次寫出 |
| 4 | `sha256:d3966e0e0d00f8061cc9fd47faf5fc8d9fe8fa75b2e4f27881b4e25eba735856` | 同上 | 失敗訊息先印 HTTP 狀態；Teams 實測都用這版 |

**兩種 Teams 對話。** 「Copilot 視窗」是 Teams 裡 Copilot 的 agent 對話：`channel_id` 為 `msteams:COPILOT`，`conversation_type` 為 `groupChat`，id 開頭 `19:…@thread.v2`。「個人聊天」是一對一聊天：`channel_id` 為 `msteams`，`conversation_type` 為 `personal`，id 開頭 `a:`。兩種的結果分開記。

| 項目 | 結果 | 證據 |
|---|---|---|
| Running | 只宣告 `activity` 的第 1 版，建立後 5 分鐘內輪詢 5 次都回 not Running。第 2 版加宣告 `invocations`，建立後 51 秒第一次輪詢就成功。推論：只宣告 `activity` 進不了 Running，和 10-11 相同。只等了 5 分鐘，也只試過加 `invocations`；TA1 要用 relay 自己的 image 再確認一次。 | `running-poll.log`、`create-v1/v2-response.json` |
| 發布與 bot 清單 | 過。發布前後 bot 清單相同，沒有新建 Azure Bot Service 資源；agent 多了 `BotServiceRbac` 授權。 | `bots-before.txt`、`bots-after.txt`、`publish-response.json` |
| `x-agent-user-id` | 過。兩種對話都等於 Neal oid 的雜湊。handler 裡用 `azure.ai.agentserver.core.get_request_context().user_id` 讀。 | session log `E1_TURN` |
| 冒用寄件者 | 過。發布前直接呼叫，body 的 `from.aadObjectId` 填任意 oid，回 200，`x-agent-user-id` 仍是呼叫者。發布後 `aadObjectId` 空白回 403（`BotServiceRbac authorization requires a valid Entra caller object id`）；填另一位有 RBAC 的使用者回 200，`x-agent-user-id` 仍是呼叫者。填沒有 RBAC 的人會怎樣，沒有證據。發布後平台的授權看的是 body 的 `aadObjectId`，所以 relay 只能信 `x-agent-user-id`。 | `log-direct-v3*.sse`、`pub-forged-*.json`、`ra-account.json` |
| header | Teams 和直接呼叫都只帶 `x-agent-foundry-call-id`、`x-agent-user-id`。**沒有** `x-agent-conversation-id`、`x-agent-session-id`，和 README 寫的不同。 | `E1_TURN` 的 `x_agent_headers` |
| `/foundry_new_preview` | **沒過 TA1 的前提。** 個人聊天裡，這個指令以一般文字進容器，探針照常回覆（Responses 路由則是平台回「Conversation reset」、不進容器）。之後 `conversation.id` 和 session 都沒換。Copilot 視窗沒測。 | `step10-result.txt`、`neal-confirm-step10-stream-sleep600.txt` |
| session 對應 | 每段 Teams 對話一個 session。session 固定在建立時的版本，新版本約 1 分鐘後才套到新 session。閒置停掉後，下一則訊息在同一個 session id 下開新容器。Copilot 視窗的 session 在 13:06:47、13:06:49 各起了一個容器，第一個沒收到請求。 | sessions 讀回、App Insights `Platform environment` |
| 重複進入 | 每個 `activity.id` 只進 handler 一次，包括 HTTP 在 25 秒被關掉的兩則。沒看到 Teams 重送。探針的計數只在同一個程序內，落到別的容器的重送看不到。 | `E1_TURN` 的 `entry=1`；sleep 150 那則看 App Insights `Activity request received` 只有一筆 |
| 正在輸入 | 探針自己送 typing 的 log（`E1_TYPING`）只有直接呼叫那次有，Teams 那一輪沒存到。SDK 在每個回合開始約 0.5 秒時自己送一次 typing，handler 還在跑時每 10 秒再送一次。Teams 畫面上有沒有顯示，**沒有證據**。 | `log-pub2.sse`、App Insights `Activity type is typing` |
| 長回合 | **sleep 150 有送出，sleep 600 沒過**，見下一段。 | 送出端 log；sleep 600 沒收到是 Neal 確認 |
| 卡片 | 推論過（Copilot 視窗）。13:08:35、13:08:41 各有一則 `f:` 開頭的 message activity 進 handler，在探針送出卡片（13:08:09）後 26、32 秒，推論是 Neal 按了兩張卡。`value` 內容和「收到 …」回覆沒有留存證據，那個容器的 session log 沒存。個人聊天沒測。 | App Insights `Activity request received` |
| 串流 | 個人聊天過：`is_streaming_channel=True`，Neal 口頭確認文字一段一段出現（14:46）。Copilot 視窗當時的 log 沒存，沒有證據。直接呼叫（不是 Teams 通道）是 `False`。 | `log-stream-personal.sse`、`neal-confirm-step10-stream-sleep600.txt` |
| E2 | 過（個人聊天）。14:13:06 Neal 傳 `ref`，探針存下對話位址。14:20:13 從 Teams 以外，用 `invocations` 協定在另一個 session 呼叫 `continue_conversation`，閒置 427 秒後送出，Neal 在個人聊天看到。13:31 與 14:12 兩次送到 Copilot 視窗那段對話，log 都是 `ok=True`，Neal 沒確認看到。 | `e2-*`、`neal-confirm-e2-3.txt` |

**長回合怎麼送出。** Python SDK 的 `process_request` 等 handler 跑完才回 202，但呼叫端不等那麼久。sleep 150（Copilot 視窗，13:09:49 收到）和 sleep 600（個人聊天，14:23:40 收到）的 inbound 請求，都在約 25 秒時被呼叫端關掉（access log 為 `- -`，分別 24.6 秒、24.7 秒）。handler 繼續跑，最後的回覆經 Bot Connector 另外送出，不靠那個 HTTP 回應：sleep 150 在 151 秒送出並拿到訊息 id（送出端 log，Neal 沒確認畫面）。sleep 600 的 handler 還在跑時 session 就停了。最後一次 typing 是 14:29:53，14:35 讀回時已是 `Stopped`（`last_accessed` 14:30:43）。回覆沒送出，Neal 確認沒收到。

**session 什麼時候停。** 探針的 `idle_timeout_seconds` 是 300。App Insights 有停機紀錄的容器共 16 個，從最後一個 inbound 請求結束（呼叫端關掉的算關掉的時間；沒收到請求的算容器啟動）到停機，是 317～440 秒。sleep 150 那台若從伺服器 151 秒才記的 202 起算只有 219 秒，比 300 秒短，所以平台不是從 handler 結束起算。handler 還在跑、還在往外送 typing，都不算活動。依此推算，回覆最晚要在收到訊息後約 25＋317＝342 秒內送出；照 TA1「量到的時間減 60 秒」的規則，上限約 280 秒。25 秒關掉只看到兩次。超過的回合要靠下一則補上，或改走 E2 的主動送訊。更大的 `idle_timeout_seconds` 沒測。bg 120（handler 先結束，背景 120 秒後用 `continue_conversation` 送出）也有送出（送出端 log，畫面沒確認），同一個限制適用。

**給 TA1 的事實。**

- relay 大概要宣告 `activity` 以外的第二個協定才進得了 Running（推論，見上表）。
- `user_oid` 從 `get_request_context().user_id` 讀；`chat_id` 只能取 `context.activity.conversation.id`，因為沒有對話 header。
- 一對一判斷：個人聊天是 `personal`，但 Copilot 視窗的一對一是 `groupChat`。照計畫只看 `personal` 的話，Copilot 視窗不會帶 ack。
- 沒看到重複進入，依計畫不加程序內去重。
- SDK 在回合開始和之後每 10 秒會自己送 typing；relay 要不要自己每 3 秒再送，由 TA1 owner 判斷。
- 串流在個人聊天可用。

**決定 4（Neal 2026-12-02 在 E1 工作階段回覆，記在 `neal-confirm-step10-stream-sleep600.txt`）。** 個人聊天的 `/foundry_new_preview` 會以文字進 relay，Teams 的對話 id 不變。Neal 決定由 relay 認出這個指令文字，讓 FA 開新對話。relay 不存狀態，所以「這段 Teams 對話已換成新的 FA 對話」記在 API 的 `TeamsChat`：Neal 同意 TA1 小改 API，讓那一列可以換成新的 FA 對話。relay 和 API 之間怎麼傳「開新對話」由 TA1 owner 設計，照常 review（這是總協調的判斷，Neal 的原話是「可以改 API」）。

**還沒做。** 探針和它的 Teams app 還留在 dev，Neal 12-02：先留著。Copilot 視窗的 `/foundry_new_preview`、串流、正在輸入的畫面都沒有證據。`publishScope: "Shared"` 是否等於 portal 的「Just you」沒有查證。

### E1 以前已知的事實
- 2026-10-11 在 dev 用 `azure-ai-agentserver-activity==1.0.0b3` 的 `teams-card-echo` 發布成功，但一直沒進 Running，session 0（[progress 2026-10-11](progress.md#dev-deploy-8415-1011)）。那是 GA 前的版本。
- 官方頁寫原生 Activity agent 支援串流回覆，翻譯成 Responses 的 agent 不支援（publish-copilot-virtual-network，Limitations）。
- Python adapter 已 GA，入口是 `ActivityAgentServerHost` 的 `POST /activity/messages`，會收 `x-agent-user-id`、`x-agent-conversation-id`、`x-agent-session-id`（ai-agentserver-activity README）。E1 只看到第一個。
- Python 沒有 Adaptive Card 的路由 helper，卡片動作要自己在 activity handler 裡處理（native-activity-adapter）。所以 TA2 用 `activity.value` 自己判斷。
- 官方沒寫回覆可以在收到訊息後多久才送，也沒寫 session 怎麼對應（每對話或每人）。E1 的 150 秒與 600 秒兩項就是為了量這個。

E1 以前還沒證明的事（Running、`x-agent-user-id`、長回合、卡片按鈕、串流、發布是否建 S1 bot），結果都在上一節。

## Appendix B. Alternatives rejected

- 直接發布 FA Agent 本身（N1）。Hosted 程式會拒收，每個 Teams 對話會另開一台 VM，主人核對與去重要在 VM 裡重做，違反 ADR-0006 與界線 1、9。
- 自建 Azure Bot 指向 FA API。要自己做簽章驗證、對話位址表與交付紀錄。只有客戶堅持所有入站經自己的 Front Door 時才用，仍是設計文件裡的備案。
- 讓 API 的 `/turns` 等到結果或 20 秒才回，取代 3 秒輪詢。換成 Activity 後使用者看到的是輸入中提示，輪詢多出的延遲最多 3 秒（推論，TA1 的效能 lane 會量）。這會增加 API 長連線數，量到延遲超標時再做。
- 刪掉「補上先前的回覆」（`TeamsPending` 與 `/acks`）。relay session 在送出前消失時，它是唯一不掉回覆的路，所以保留。換成 Activity 後它應該很少觸發，TA1 的 Lane 6 證明它仍有效。
- 全組織一個 relay、依主人 oid 找助理。可以省掉每加一位助理就要發布一次，但違反設計決定 5（一個助理一個 Teams app），等 Neal 改決定才考慮。
- 主動送訊（排程結果、版本升級通知送到 Teams）。官方 M365 Agents SDK 文件寫 `AgentApplication` 可以主動送，但沒寫 Foundry 發布的 hosted agent 能不能用，也牽涉要存對話位址與誰來觸發 relay。先跑 E2 探針，再另寫計畫，不放進這次。

## Appendix C. Risks

- E1 失敗（GA 版仍進不了 Running）。整個計畫停在 E1，維持現行 N2。由 E1 的 owner 回報。 E1 是多宣告一個協定後才進 Running；E1 停在別的兩項，見 Appendix A。
- 長回合的上限。官方沒寫 handler 能活多久；若 E1 量到很短，TA1 的上限就短，長回合仍要靠下一則補上。TA1 owner 看 Lane 2。 E1 在 `idle_timeout_seconds` 300 下推算約 342 秒，Lane 2 的 200 秒在範圍內，見 Appendix A。
- 對話 key 改變。TA1 從平台 Responses 的 `conversation` 改成 Activity 的 conversation id，dev 上既有的 Teams 對話會各開一個新的 FA 對話一次。只影響 dev，stage 沒開。TA1 owner 在設計文件寫明。
- Teams 用戶端只有 Neal 能操作。live lane 要 Neal 傳訊息或授權 computer-use；沒有授權就停在該 lane。總協調追蹤。
- 第二個帳號。Lane 7（TA1）與 Lane 10（TA2）需要非主人帳號；dev 沒有時記為 blocked，不假裝通過。
- 身分冒用。持有 `UserIdentityImpersonation/action` 的身分可以冒充主人呼叫 relay。文件 PR 把它寫成不變條件；每次 relay 部署時用 `az role definition list --custom-role-only` 確認沒有自訂角色含這個權限。
- 重複回覆。Teams 15 秒沒回會重送（設計文件引用的官方說法）。若重送落在不同的 relay session，程序內的記錄擋不住，主人會看到兩則相同的回覆，但回合只有一個。由 E1 與 TA1 的 Lane 10 確認。 E1 沒看到重送，但只看得到同一個程序內；Copilot 視窗有一個 session 同時起了兩個容器，見 Appendix A。
- 對話邊界。若 Activity 路由上兩個對話 id 都不會因 `/foundry_new_preview` 而換，維持決定 4 就要另外設計，TA1 會停下等 Neal。 E1 證實兩個都不換；Neal 12-02 同意改 API 記住新對話，設計交 TA1 owner，見 Appendix A。
- 舊 relay 的去留。TA1 期間 dev 同時有兩個 relay、兩個 Teams app。TA1 驗收後要 Neal 決定是否取消舊 relay 的發布，那是租戶寫入。
- fa-stage-a 的 bot 已於 2026-12-02 刪除，Teams 進不來。agent endpoint 仍留著 `activity` 協定，Teams app 目錄裡可能還有這個 app，見 E3 下架一項。

## Appendix D. Links and reading list

動手前要讀：
- [Teams 對話設計](teams-chat-design.md)
- [ADR-0006](adr/0006-team-trust-boundary-grokbot-mode.md)
- [relay README](../src/fa-teams-relay/README.md)
- [Shared Context README](../src/fa-shared-context-poc/README.md) 的 Teams relay 一節

官方頁（本次讀過）：
- https://learn.microsoft.com/en-us/python/api/overview/azure/ai-agentserver-activity-readme
- https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/native-activity-adapter
- https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/publish-copilot-virtual-network
- https://learn.microsoft.com/en-us/microsoft-365/agents-sdk/proactive-overview

TA1 用 `how` skill 決定輪詢上限與串流的做法，合併前用 `interrogate` skill 做一次多模型審查。決策紀錄照 `show-me-your-work` skill，放在本機，不進 repo。
