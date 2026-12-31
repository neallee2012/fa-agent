# 把 FA 接上 Slack

接好之後，你可以在 Slack 私訊助理、收告警和排程結果、按批准，也可以在頻道 @FA。規則和界線見 [ADR-0006 補充](adr/0006-team-trust-boundary-grokbot-mode.md#slack-entry)。

> 狀態（2026-12-28）：dev 已用真的 Slack 接通，結果見[進度紀錄](progress.md#dev-slack-1228)；stage 還沒有。API 要有公開網址才收得到 Slack 的訊息，見[先決條件](#先決條件api-要有公開網址)。

整套 FA 共用一個 Slack app，在 Slack 裡就是一位叫「FA」的聯絡人。之後新增助理不用再碰 Slack 的設定。一套 FA 目前只服務一位主人，所以能連結的也只有這位主人的 Slack 帳號。

主人只要在工作台和 Slack 各按幾下，整套 FA 做一次。不用打開 Azure，也不用打指令。

| 步驟 | 在哪裡做 | 為什麼要人做 |
|---|---|---|
| 1. 產生一個 token，貼到工作台 | Slack 的 app 頁和工作台 | Slack 只在它自己的頁面，發給登入的人 |
| 2. 按「允許」，把 FA 裝進 workspace | Slack | 這是 workspace 同意讓 FA 進來，程式不能代按 |
| 3. 確認是你的帳號 | 工作台 | 確認後那個帳號就能替你批准，只有你能說那是不是你 |

其他的事都由 FA 做：建立 app、填網址和權限、取得密鑰、加密保存。

## 1. 產生 token，貼到工作台

1. 打開工作台 → 任何一位助理的 ⚙ →「Slack」。
2. 按「打開 Slack 的 app 頁」，會到「Your Apps」清單頁。不用建立 app，也不要點進任何一個 app：往下找「Your App Configuration Tokens」，按「Generate Token」，選你的 workspace。
   app 裡面的「App-Level Tokens」（`xapp-` 開頭）是另一種，貼了不能用。
   Slack 會順便在 workspace 裡加一個叫「Slack Tooling Tokens Vendor」的 app，這是 Slack 自己的，用來發這種 token。
3. 複製「Access Token」（`xoxe.xoxp-` 開頭，不是 Refresh Token），貼到工作台，按「建立 FA 的 app」。

**這個 token 的權限很大**：12 小時內，拿到它的人可以新增、修改和刪除你在那個 workspace 的所有 Slack app。所以：

- 只貼在工作台的欄位，不要貼到聊天、issue 或 repo。
- FA 只用它建立一個 app。它不會存下來，也不會出現在紀錄或錯誤訊息裡。
- 用完後 FA 會立刻請 Slack 撤銷。app 建好時，畫面會寫撤銷有沒有成功。Slack 的文件沒有寫這種 token 能不能提早撤銷；沒有成功時，它最晚在產生後 12 小時失效。

## 2. 把 FA 裝到你的 Slack

按「安裝到 Slack」，在 Slack 看過權限後按「允許」，會回到工作台。安裝要在 10 分鐘內完成；過期了就回「Slack」分頁，照畫面按「繼續安裝」；已經裝好、只差確認帳號時，按「連結 Slack 帳號」。

workspace 規定要管理員核准時，核准後再按一次「繼續安裝」。

六個權限各自的用途：`app_mentions:read` 收頻道裡 @FA 的那一則（讀不到其他訊息），`chat:write` 傳訊息，`im:history` 收你的私訊，並認出你在哪位助理的訊息底下回覆，`im:write` 連結後先傳第一則訊息給你，`reactions:write` 在你的訊息上加 👀 表示收到，`users:read` 在確認帳號時顯示名稱並取得時區。

## 3. 確認你的帳號

工作台顯示「要連結 @帳號（顯示名稱） 嗎？」，這是剛才在 Slack 按「允許」的帳號。顯示名稱誰都可以改成和你一樣，請看 `@` 後面的帳號。確認是你的帳號再按「是我的帳號，連結」。**不是你的帳號就按「取消」**：連結之後，那個帳號傳的訊息和按的批准都算你本人。

之後要換成另一個帳號，在同一頁按「換一個帳號」，用 Slack 登入一次就好，不用再貼 token。

安裝和連結只能從你自己登入的工作台開始，10 分鐘內有效，用一次就失效。別人傳給你的連結不能把他的 Slack 帳號或 app 接到你的 FA，別人拿到你的連結也不能完成。

## 4. 出錯或要換密鑰時

都在工作台的「Slack」分頁處理。

| 你看到的 | 怎麼做 |
|---|---|
| 「Slack 沒有用這個 token 建立 app」 | 多半是貼成 Refresh Token 或 token 過期。到 Slack 重新產生一個再貼。 |
| 「還不確定這次有沒有生效」，而且剛才在建立 app | 到 Slack 的 app 頁看有沒有多一個 FA。有就刪掉，再產生新的 token 重做。 |
| 「FA 的 Slack app 不能用了，請重新接上」 | app 被移除、Token 被撤銷，或 FA 換了加密金鑰。照畫面重做步驟 1 到 3，再到 Slack 刪掉舊的 FA。 |
| 私訊 FA 沒有反應 | 到 Slack 的 app 頁打開 FA →「App Manifest」，看上方有沒有要你驗證網址（verify）。有就按一下。 |
| 密鑰外洩，或要換 workspace | 密鑰外洩時先按「解除連結」，就沒有人能用它冒充你。再按「換一個新的 app」，照步驟 1 到 3 做。只是換 workspace 時不用先解除，裝好新的之前舊的照常使用。裝好後到 Slack 刪掉舊的 FA，舊密鑰就沒有用了。 |

換了 app 之後要重新確認一次帳號，當時還沒回的訊息也不會再回，請重新傳一次。每位助理的通知要送到哪裡，會照原本的選擇。

## 5. 部署的人要準備什麼

主人不用參與，也不用打開 Azure 入口網站。FA 用一把加密金鑰保護 Slack 的密鑰，**金鑰由部署程式產生**：API 還沒有 `fa-slack-key` 這個密鑰時，更新 API 的那一步隨機產生一把，和設定一起放進去；已經有就不動。值只經過管線交給 `az`，不會印出來，也不會留在檔案或紀錄裡。金鑰由部署程式放，不由 API 自己放：API 沒有權限改自己的密鑰和設定，這是刻意的，否則 API 被入侵時，對方就能改掉整個部署。

- **用 azd 安裝或升級**：不用做任何事，跑平常的 `azd up` 或 `azd deploy`。
- **dev、stage**（`deploy/dev/dev.json`、`deploy/stage/stage.json`）：在 `api_secret_environment` 加上 `"FA_SLACK_KEY": "fa-slack-key"`，並確認有 `FA_WORKBENCH_URL`，再走平常的部署。

`FA_WORKBENCH_URL` 是工作台的網址：在 Slack 按「允許」後會回到那裡，沒有它 API 不會啟動。azd 會自動填。工作台只開在自己電腦上時，寫 `http://127.0.0.1:<port>`，並且要在同一台電腦上做步驟 1 到 3。

API 至少要有一個常駐副本（`minReplicas` 是 1，azd 的預設就是），否則沒人用時 API 會睡著，收到的訊息要等下一個請求才會處理。

加密金鑰遺失或換掉時，已存的 Slack 密鑰就解不開，Slack 會停止收送，直到主人在工作台重做步驟 1 到 3。工作台會直接顯示要重新接上。

### 先決條件：API 要有公開網址

| 部署方式 | Slack | Teams |
|---|---|---|
| `FA_NETWORK_MODE=public` | 可以 | 可以 |
| `FA_NETWORK_MODE=private` | 可以。這個模式關的是 Foundry 的公開入口，FA API 仍有公開網址 | 可以，見 [azd 的說明](../deploy/azd/README.md#teams) |
| 自行關掉 API 的公開網址 | 不行，Slack 送不進來 | 入口在 Foundry，不需要 API 公開；但 FA 還不支援 API 全內網，也沒測過 |

Slack 從網際網路把訊息送到 API 的 `/slack/v1/…`，每個請求都要有正確的 Slack 簽章才會處理。`private` 這一列是依部署範本和官方文件判斷，還沒有在 `private` 環境接過真的 Slack。

## 6. 有好幾位助理時

- 每則私訊開頭都寫著是哪位助理，例如【總管】。
- 在 Slack 直接打字，會找你選的那一位。要換人，在工作台打開另一位的 ⚙ →「Slack」→「讓 Slack 找這位助理」。
- 沒被選到的助理，告警、排程結果和批准卡照樣會送來。按鈕直接按就好；要接著問它，**在它那一則訊息底下回覆**，不要另外打一則。
- 連結 Slack 時已經在 Teams 收通知的助理，告警、排程結果和批准卡仍送 Teams；其他的送 Slack，之後接上 Teams 也不會自己換。要換，在它的同一頁按「通知改送到 Slack」或「通知改送到 Teams」；要先在 Teams 跟它說過話，才能改送 Teams。每位助理分開選。

## 7. 在頻道 @FA（選用）

1. 先把 FA 加進頻道：第一次在頻道裡 @FA 時，Slack 會問要不要邀請它。
2. 在頻道或討論串寫「@FA 要做的事」，會由你選的那位助理處理；同一個討論串之後都由它接，換了選擇也一樣。要接著問也要再 @ 一次，因為 FA 只收得到 @ 它的訊息。
3. 助理的回覆會直接貼在那個討論串，**頻道裡的人都看得到**。會用到信件、行事曆或其他私人內容的事，請改用私訊問。
4. 需要你批准或回答的，會送到你和助理的私訊；處理完的結果仍貼在頻道。
5. 你在那一串私訊裡接著問，回答只出現在私訊。但它和頻道討論串是**同一段對話**，之後在頻道 @FA，它可能會提到私訊裡說過的事。私人的事請在那一串外面另外問。

只有你能這樣做。同事 @FA 時，只有他自己會看到「這個助理在頻道裡只聽主人的」。助理也看不到討論串裡先前的訊息，需要的內容請寫在 @ 的那一則。

## 第一次接上時要驗的事

這些只能用真的 Slack 確認，前面幾項不通就先停下來。dev 2026-12-28 測到哪裡，見[進度紀錄](progress.md#dev-slack-1228)。

1. 貼上 token 後 app 建得起來，網址檢查會自動通過；如果 Slack 仍要人按一次驗證，把它加進步驟 2。同時看 app 設定裡的網址是不是 API 的公開網域；不是的話要改程式再重做。
2. 畫面寫的是「已經撤銷」還是「沒有確認撤銷」。真的撤銷時，同一個 token 不能再用。
3. 按「允許」後回到工作台，網址列沒有留下代碼，確認的是按「允許」的那個帳號。「換一個帳號」時，app 沒有列 `openid` 仍能用 Slack 登入。
4. 確認畫面的帳號正確；按「取消」後沒有連結；同一個回傳網址再開一次會被拒絕。
5. 還沒連結的帳號私訊 FA，只收到打開工作台的按鈕。
6. 私訊一句話，看到 👀 和【助理名字】開頭的回答；再問一句，接得上。請它回一個後面緊接中文句號的網址，點開的網址沒有多吃到標點。
7. 送一則測試告警到 Slack：問一句、按批准、看到結案；助理提問時按選項和打字都有效；「停用排程」的按鈕有效。
8. 沒被選到的助理送來告警：按鈕送到它；在那則底下回覆，由它接，不是由選到的那位接。卡片按過、內容更新之後再回覆一次，仍然接得對。
9. 在工作台換一位助理，直接打的字改由新的那位回答。
10. 在頻道 @FA：結果貼在討論串，沒有另外通知到人；批准卡只出現在私訊；同事 @FA 只有他自己看到說明。
11. 有 Teams 的助理，切換通知去處後只在一邊收到；Teams 原本的聊天和批准不受影響。
12. 重新啟動 API，還沒回的訊息會接著回，沒有重複執行。
13. 解除連結後，那個帳號不能再找助理，也收不到告警。
14. API 的紀錄裡沒有登入代碼、token 或密碼。
15. 「換一個新的 app」裝好前舊的照常使用，裝好後新的接得上；在 Slack 移除 app 後，工作台顯示要重新接上。

## 停用

- 只停一個帳號：同一頁按「解除連結」。
- 不再使用：解除連結後，到 Slack 的 app 頁刪掉 FA。
- 整個關掉（部署的人，會改雲端設定，要先取得批准）：先從 API 拿掉 `FA_SLACK_KEY`，再從部署設定拿掉。順序不能反過來，因為 API 上有部署設定不認得的環境變數時，部署會停下來。

  ```powershell
  az containerapp update --subscription <訂閱> -g <resource_group> -n <api_app> --remove-env-vars FA_SLACK_KEY --revision-suffix <服務中的 commit 前 7 碼>-r<編號>-1
  ```

  後綴要照這個格式寫，之後的部署才認得出正在服務的是哪個 commit。已存的連結會留著，但沒有任何 Slack 路由。用 azd 安裝的 FA 沒有這個開關，下一次 `azd deploy` 會再加回來；沒有接上 Slack 時，這些路由也不會處理任何訊息。要送 Slack 的告警、結果和批准卡會改回 Teams；還沒在 Teams 說過話的助理就只在工作台看得到。
- 退回沒有這個功能的 API 版本時，也用這條指令，再加 `--image <舊版 image 的 digest>`，後綴改用舊版的 commit。`FA_WORKBENCH_URL` 如果是 `http://127.0.0.1:<port>`，要一起拿掉。舊版只收 https 網址，留著 API 會起不來。

## 官方依據（2026-12-27 和 28 讀取）

- [App manifest](https://docs.slack.dev/reference/app-manifest)、[設定用 token 和 manifest API](https://docs.slack.dev/app-manifests/configuring-apps-with-app-manifests)、[建立 app](https://docs.slack.dev/reference/methods/apps.manifest.create)、[安裝和取得 bot token](https://docs.slack.dev/authentication/installing-with-oauth)、[`oauth.v2.access`](https://docs.slack.dev/reference/methods/oauth.v2.access)、[撤銷 token](https://docs.slack.dev/reference/methods/auth.revoke)、[Events API](https://docs.slack.dev/apis/events-api/)、[網址檢查](https://docs.slack.dev/reference/events/url_verification)、[`message.im`](https://docs.slack.dev/reference/events/message.im)、[`app_mention`](https://docs.slack.dev/reference/events/app_mention)
- [Sign in with Slack](https://docs.slack.dev/authentication/sign-in-with-slack)、[換取登入結果](https://docs.slack.dev/reference/methods/openid.connect.token)、[開私訊](https://docs.slack.dev/reference/methods/conversations.open)、[訊息附帶的 metadata](https://docs.slack.dev/messaging/message-metadata)、[讀一串討論](https://docs.slack.dev/reference/methods/conversations.replies)
- [只有本人看得到的訊息，不保證送達](https://docs.slack.dev/reference/methods/chat.postEphemeral)
- [核對 Slack 簽章](https://docs.slack.dev/authentication/verifying-requests-from-slack)、[按鈕互動](https://docs.slack.dev/interactivity/handling-user-interaction)
- [Container Apps 的秘密](https://learn.microsoft.com/azure/container-apps/manage-secrets)、[更新 app 用的 PATCH](https://learn.microsoft.com/rest/api/resource-manager/containerapps/container-apps/update)、[對外入口](https://learn.microsoft.com/azure/container-apps/ingress-overview)和[網路](https://learn.microsoft.com/azure/container-apps/networking)
