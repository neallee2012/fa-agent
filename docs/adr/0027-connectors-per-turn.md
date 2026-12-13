# ADR-0027：Team connector 每個回合重新取，不再以對話第一回合為上限

狀態：**已決定**（Neal 2026-12-08「我想取消這個限制，畢竟工具都是 pre-approve 了，應該要可以隨時取用」）｜日期：2026-12-08 +08

## 背景

原本的規則寫在 `team_connector_narrowing.py`：對話第一回合記下 Team 當時啟用、Agent 沒關掉的 connector，之後每回合只保留其中 Team 仍啟用的。對話不會多出 connector，Hosted 的 `_capture_fits` 也拒絕超出原集合的回合。per-Agent 關閉只影響新對話。

dev 2026-12-08 實測的代價：Team 加入 ARM connector 後，Teams 1:1 的舊對話仍回「目前沒有可用的 Azure VM 啟動工具」，要打 `/foundry_new_preview` 開新對話才拿得到。告警綁定也一樣：綁定的批准對話早於 connector，告警回合就少了 GitHub、ARM、Teams 工具（[ADR-0023](0023-alert-incident-lifecycle.md) 的實測紀錄）。

connector 是 Team 主人在「Agent Team 設定」→ Connectors 預先批准的；寫入仍每次出批准卡（[ADR-0019](0019-owner-approved-remediation.md)）。上限擋住的不是未經批准的權限，只是讓已批准的工具晚一段對話才到。

## 決策

1. 每個回合的 `ConnectorCapture` 都是當下 Team 啟用、且這個 Agent 沒關掉的 connector，版本用當下的。`resolve_connectors` 不再讀對話的第一次 capture。
2. Hosted `_capture_fits` 不再比對 connector；採用新模型時，對話的 capture 直接換成這一回合的，不再保留舊 connector 當上限。
3. per-Agent 開關從該 Agent 每段對話的下一回合起生效。`GET`／`POST /work-policy/v1/agent-connectors` 的 `applies_to` 從 `new-conversations-only` 改成 `next-turns`，工作台照新值檢查，文字也改成「從每段對話的下一則訊息起生效」。同一 request ID 的重送照存下的 revision 與清單重建回應，改版前存的結果也回新值。
4. 不變的：
   - 同一個 request ID 的接續仍要原本的 connector 都在（`behavior_native_capture.py` 的 `NATIVE_CONTINUATION_CAPTURE_REVOKED`）。per-Agent 關閉現在也算進去：正在等接續的回合，若它用的 connector 被這位助理關掉，接續會被拒，和 Team 停用一樣。
   - 手動選的 capability、skill、角色與範本仍照原本規則，排程與告警回合仍用批准對話的這些設定。
   - 寫入照 Team 主人對該 connector 的設定出批准卡（設成不詢問的就不出卡，排程與告警回合也會拿到這類 connector），跨 Team 照舊隔離。
5. 常駐 SDK：connector 變了，capability session 跟著變，`_resident_digest` 不同，kept SDK 會重啟，再從同一份 live files 接續，工具清單用新的（`m2_copilot.py` 的 `RESIDENT_SDK_RESTARTED reason=settings_changed`）。

## 影響

- 使用者：Team 加入或重新啟用 connector 後，進行中的對話下一則訊息就能用，不必開新對話。
- 排程與告警：每次執行都拿 Team 當下的 connector；Team 停用照舊在下一回合生效。
- 部署：API 的 `applies_to` 值改了，工作台（bridge 與 `index.html`）要和 API 同一版；兩邊版本不同時（舊工作台配新 API，或新的本機工作台連還沒 release 的 API），connector 開關頁都會顯示 `AGENT_CONNECTORS_RESPONSE_INVALID`。
- Hosted：舊 Hosted 遇到多出 connector 的回合回 409 `NATIVE_CAPTURE_CHANGED`（`not_dispatched`）。正常 release 時 API 依 `older_image` 把 Agent 換到 selected 版本再重送（[ADR-0009](0009-version-model-g-actual-version-idle-upgrade.md) §3），使用者看不到。Hosted 不能單獨退回這一版之前：退了以後，已經拿到新 connector 的對話每回合都會 409。
