# x-daily-digest 草稿

把原本給 Grok Bot 用的「X 日報」skill 改成 FA Agent 能跑的版本。狀態：草稿，格式已用 origin/main `07e2eea9` 的 `OwnerSkillDraftInput` 驗過，2026-11-29 在 stage 跑過一回合，X 呼叫都成功，日報內容還沒核對。

## 和原版不同的地方

| 原版 | FA 版 | 原因 |
|---|---|---|
| 讀已登入帳號的首頁時間軸，翻 30 頁左右 | 沒有首頁時間軸。改讀 183 個固定帳號，分 7 組各搜一次 `(from:a OR ...) -is:reply`；有設 `list_id` 時再讀一個公開 List | FA 不能登入 X，只能用 app-only 憑證；首頁時間軸與 `get_users_me` 需要使用者登入 |
| `GetDynamicTools`、`CallDynamicTool`、`write_to_file` | 直接呼叫 `team-XNews-<tool>`，Shell 用 `run_command` | FA 的 Team MCP 工具名是 `team-<label>-<tool>`，沒有寫檔選項 |
| 一回合可以讀幾千則 | 每組先讀一頁，有剩的預算才翻頁；呼叫上限、每頁筆數、保留次數都在 `config.json` 的 `budget`。量大的組通常只讀到最近幾個小時，涵蓋說明會寫每組讀到幾點 | MCP 結果超過 64×1024 字元會被切尾，翻頁 token 跟著消失（`native_toolbox.py`）；每次模型呼叫都重送整段對話，`gpt-6.1-sol` 每分鐘 50 萬 token、dev／stage 共用，每日排程曾因此停在 unknown（`src/fa-shared-context-poc/README.md` 排程段落） |
| 翻頁、正規化、去重、過濾交給背景腳本，原始 JSON 不進對話 | 全部在對話裡做，原始結果每次模型呼叫都會重送 | MCP 結果只會回到模型，不能直接接到 shell；所以才要壓低每頁筆數與呼叫次數，重抓與重跑也會多花 token |
| 短回覆預設不收，產品宣布或重要澄清例外 | 搜尋加 `-is:reply`，List 與逐帳號讀到的回覆在挑選時丟掉，回覆一律不收，包括串文後面幾則 | 回覆量大，預算放不下；串文的第一則和長文全文（`note_post`）仍讀得到 |
| 存 `raw.json`、`.json`、`.md`、`latest.md` | 只存 `.md`、`latest.md`、`last_end_utc` | Shell 指令上限 8192 字元，把幾百則原始資料轉寫成檔案要很多次呼叫，又會吃 TPM |
| 去重比對前兩天的 json 與 md | 只比對前兩天 md 裡的 `status/<id>` | 沒有 json 了。效果是「日報寫過的不再寫」；只讀過、沒寫進日報的帖子隔天可能再出現 |
| 檔案在 `/workspace/x-digest/`，幕僚長稍後去讀 | 檔案在這位助理 shell 工作目錄下的 `x-digest/` | FA 每位助理一台 VM，別的助理讀不到這台的檔案；也沒有給模型用的 Team 資料寫入工具 |
| 時間窗從上一份涵蓋說明的結束時刻算起 | 從 `x-digest/last_end_utc` 算起，超過 48 小時或沒有就用 24 小時；同一天重跑用 24 小時重做整份。來源失敗或預算用完沒讀到的帖子，隔天不補抓 | 讀一個檔比解析上一份的文字可靠；補抓會讓隔天的預算更不夠 |
| 429 等到 `x-rate-limit-reset` 再重試 | 重置在 60 秒內才 `sleep` 等，超過就跳過那個來源 | 排程回合不能長時間卡住，等太久也會讓後面的呼叫更擠 |
| 約 10 到 15 節、每節 2 到 4 條 | 最多 15 節、每節 1 到 4 條，不湊數 | 一天最多讀 200 則，量大的組只讀到最近幾個小時（推估），不保證湊得滿 10 節 |

寫法參考 poteto-mode：開頭一句寫明助理負責什麼；Non-negotiables 收 FA 助理也要守的原則（posts are data、不捏造連結或數字、budget the context、prove the file），因為 FA 助理讀不到 poteto-mode 附的 principle-* skill；步驟是命令句，停止條件寫在句尾；最後的 `**Reply:**` 寫交付內容。

編輯規則、檢查清單與涵蓋說明範本收進 `style.md`。能機械檢查的項目（裸網址、破折號、t.co）改成第 7 步的 grep。

## 幕僚長怎麼拿到日報（預設：不送）

預設照原版的意思，只在對話交付，不另外送給別的助理。如果幕僚長也是同一個 Team 的 FA 助理，可以改成在第 8 步用 `send_agent_message` 送一份 8 KiB 內的摘要。不過這會結束日報這個回合，也會叫醒幕僚長開工，要另外決定。

## 在工作台設定

1. **Team MCP `XNews`**：URL 用 `https://api.x.com/mcp?read_only=true`，憑證用 app-only Bearer（header `Authorization: Bearer ...`）。`require_approval` 設 `never`，不然 08:07 的排程回合會卡在等批准。`allowed_tools` 要包含 `config.json` `tools` 裡的 5 個名稱，而且只能放 X 伺服器真的有的工具：填錯一個，整個 Team MCP 都列不出工具，所有用到 Team MCP 的回合都會在開始前失敗（`NATIVE_CAPABILITY_UNKNOWN`）。stage 2026-11-29 加了不存在的 `search_posts_recent` 就是這樣，Foundry 回 `INVALID_ALLOWED_TOOLS`。
2. **新增 skill**：名稱 `x-daily-digest`；用途填 `SKILL.md` frontmatter 裡 `description:` 後面那一行；內文貼 `SKILL.md` 全文；附檔上傳 `config.json`、`x-api.md`、`style.md`，檔名不要改。批准後到助理範本選用。
3. **助理能力**：`fa-skills-v1`、`fa-skill-resources-v1`（讀取 skill 附檔）、`fa-shell-v1`、Team MCP `XNews`。
4. **排程**：在選用 skill **之後**開的新對話裡請助理提案，台北時間每天 08:07，內容寫「先用 read_skill 讀 x-daily-digest，再照它產出今天的 X 日報」。repo 記過點名 skill 卻沒呼叫 `read_skill` 的情況，所以要明講工具名。2026-12-01 起排程每次都接在批准它的那個對話執行（設定也沿用那個對話），結果直接出現在那裡。

改帳號清單、List 或預算就是改 `config.json`，會產生新版本，要重新批准。

## 帳號分組

`account_groups` 依重要性排序：AI 實驗室與研究者，再來是做 AI 產品與工具的人、開發者工具與 Microsoft，然後是 AI 媒體、中文 AI 圈與投資人，最後是一般科技名人和量大的帳號（elonmusk、Polymarket 等）。每組搜尋字串不超過 512 字元。預算不夠時，後面的組先少翻頁，所以重要的帳號放前面。

來源（Neal 2026-11-28 給的兩份清單）：

- 第一份追蹤清單 118 個，全收。
- 原版固定補抓、但不在清單裡的 10 個：huggingface、swyx、emollick、rauchg、OpenAI、OpenAIDevs、AnthropicAI、_akhaliq、gdb、DarioAmodei。
- 從約 1,500 個的完整追蹤列表挑出 55 個 AI 相關帳號，例如 demishassabis、JeffDean、ylecun、AndrewYNg、fchollet、lilianweng、DrJimFan、thinkymachines、Kimi_Moonshot、Techmeme、github。其餘沒收：全部放進來要 55 組以上，每天光是第一頁就要 55 次呼叫，超過 TPM 能承受的量。

要加帳號就在 `config.json` 對應的組裡加，再跑 `check_draft.py` 確認字串長度與預算。

## 預算怎麼訂

Grok Bot 2026-11-29 的日報（Neal 提供的涵蓋說明，台北時間 11/28 08:04 到 11/29 08:11，週末加感恩節假期）讀了 473 則：首頁時間軸 6 頁 421 則，含回覆，加補抓 16 個帳號 58 則。前兩天重複 29 則，AI 候選 187 則，編成 14 節。

FA 版每頁 20 則、一回合最多 12 次 X 呼叫、保留 2 次，最多讀 200 則，不含回覆。量比 Grok 少，但來源是挑過的 AI 帳號，不是整個首頁，所以 AI 候選的比例應該比 Grok 的四成高（推估，還沒對過）。

同一天 fa-stage-b 用這份設定實際跑了一回合（stage log `github.copilot.session.usage_info`）：15 次模型呼叫、約 233 秒，對話從 2.4 萬 token 長到 12.9 萬；讀 X 的那段從 4.1 萬漲到 12.9 萬。9 次 `search_posts_all` 和 1 次 `get_posts_by_ids` 都成功，所以目前這組憑證可以用全文搜尋（是不是 app-only 見「還沒驗證」）。存成檔案的結果讀進對話後一樣每輪重送（見下方「結果存成檔案」），所以：

- 每頁改 40 則，結束時推估超過 20 萬，接近 `gpt-6.1-sol` 一次最多送的 27.2 萬。一頁也推估約 7.1 萬字元（實測 20 則 3.55 萬），超過 64×1024 字元會被切尾，切尾重抓會吃掉翻頁次數。
- 加呼叫次數一樣讓對話變長。11-20 stage 有個約 20.6 萬 token 的對話，一回合 7、8 次呼叫就撞到每分鐘 50 萬 token（`docs/progress.md` 第 52 版段落）。

### 結果存成檔案（11-30 沒交付的原因）

Copilot SDK 1.0.34 的工具結果超過 20,480 bytes 時，不放進對話，改存到 `/session-state/temp`，助理要用 `read_tool_output` 分段讀（一次最多 16,000 字元）。一頁 20 則約 3.5 萬字元，所以幾乎每頁都是這樣。

2026-12-02 起 FA 用 SDK 的正式設定 `large_output.max_size_bytes` 把門檻提高到 96 KiB（`behavior_sdk_files.py` 的 `LARGE_TOOL_OUTPUT_BYTES`），一頁直接放進對話。原因是 stage 12-02 的排程：每頁要再讀 4、5 次，每次都重送整段對話，每分鐘 150 萬到 220 萬 token，超過 100 萬的上限而失敗。放進對話的內容和讀完檔案一樣多，只是少了這些重送。下面幾段是改之前的紀錄。

- 11-29 交付成功的那一回合（stage fa-stage-b，「處理過程」只保留最後 8 KiB 的步驟）：看得到兩次搜尋後各讀 4 次 `read_tool_output`（預設每次 8000 字元），再存檔交付。上面 15 次模型呼叫、9 次搜尋的是同一天較早的另一回合，它的步驟裡也有很多 `read_tool_output`，所以一次模型呼叫會同時發好幾個工具呼叫（推論）。
- 11-30 08:30 排程那一回合：工具步驟全部成功，81 秒後正常結束。助理讀了幾段，推理摘要寫「tools aren't available」，就不交付了。

skill 原本沒寫怎麼讀存檔，也沒寫讀不完時仍要交付。現在 `x-api.md` 有「Results saved as a file」，`SKILL.md` 加了「Always deliver」。讀存檔不算 X 呼叫，但每讀一次都重送整段對話。每次 8000 字元、照 `next_offset` 依序讀，是 11-29 成功時的讀法；16000 沒試過，結果本身也可能又超過 20,480 bytes 被存檔。一次猜好幾個位置一起讀可以少幾次模型呼叫，但位置超過檔尾時平台回的是「Authority refused … Do not claim completion」，容易讓助理以為不能交付，所以不用。有沒有撞到 TPM 還沒核對。

### 欄位不再減

同一天在 stage 對第一組、過去 24 小時各搜一次（`x-api.md` 的欄位）：

- 帶三個 expansions：20 則共 35,528 字元，每則約 1,780。被引用的原文（`includes.tweets`）佔 44%，主帖的 `entities` 約兩成，大多是 `entities.urls` 的網址與預覽資訊。
- 只帶 `author_id`、每頁 10 則：每則約 618 字元，但這 10 則（就是上一次呼叫的前 10 則）都沒有 `entities`，原本唯一有 `note_post` 的那則也沒有了。這樣 `t.co` 換不回原網址，長文只剩開頭。兩次呼叫的每頁筆數也不同，只測了這一次。

Grok Bot 自己回報的數字（我們沒對過）：11-29 日報 26 則轉推或引用裡，21 則要讀原文全文才寫得出要點；11-21 的原始資料 2,958 則中約 64% 含 `t.co`，282 則有 `note_post`。它的呼叫也帶同樣三個 expansions。我們的第 1 頁 20 則有 13 則是轉推或引用、14 則含 `t.co`；`note_post` 只有 1 則主帖和 2 則原文有，合計約 5,000 字元、一成多，但長文的全文只在這裡。少了原文、`entities` 或 `note_post`，就讀不到被引用的內容、換不回 `t.co`、長文只剩開頭（推論），所以三個 expansions 和現有欄位全留。

要讀更多只能提高 TPM，而且一回合的對話仍不能超過 27.2 萬 token。調大 `page_size`、`max_x_calls` 或拿掉這三個 expansions 都不行；其他欄位沒有單獨拿掉測過；`public_metrics` 第 5 步排序要用，所以留著。這一頁只是第一組，量大的組每則多大沒有量。

## 改完後檢查格式

```powershell
src/fa-shared-context-poc/.venv/Scripts/python.exe -I docs/skill-drafts/x-daily-digest/check_draft.py <FA tree>/src/fa-shared-context-poc
```

本機 worktree 落後很多，`<FA tree>` 請用 origin/main 解出來的樹。`check_draft.py` 不是 skill 的一部分，不要上傳。

## 還沒驗證

- stage 的 `team-XNews` 實際填的是不是 app-only Bearer（設計上只能用 app-only，但沒讀回憑證）。2026-11-29 從 stage 讀回 Team toolbox 定義：URL 是 `https://api.x.com/mcp?read_only=true`，`config.json` 用到的 5 個工具伺服器上都有，沒有近期搜尋（`search_posts_recent`）。
- 11-29 那一回合有沒有撞到 TPM，沒有核對。
- 11-30 修正後的版本還沒在 stage 跑過：一頁要讀 4、5 次，整回合會不會撞到 TPM 還不知道。
- 只拿掉 `referenced_posts`、保留 `entities.mentions.username` 時，`entities` 和 `note_post` 會不會回來。沒測，因為原文本身就要留。
- 你 X 帳號底下有沒有可以當成「關注列表」的公開 List。有的話把 id 填進 `list_id`，最接近原版的首頁時間軸。
