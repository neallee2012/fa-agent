"""Why an ended turn has no answer, in one clause for its owner: Teams and the workbench say the same."""
from __future__ import annotations

import re

from .behavior_native_turn_wire import NATIVE_MODEL_OUTPUT_LIMIT, NATIVE_STATE_FULL

# ``behavior_assistant_progress.provider_refusal`` writes this public step: status, standard code and parameter path only.
_REFUSED = re.compile(r"Model provider refused: status=(4\d\d)(?: code=([\w.\-\[\]]{1,96}))?(?: param=([\w.\-\[\]]{1,96}))?",
                      re.ASCII)
_KNOWN = {
    "NATIVE_TURN_CANCELLED": "你停止了這一輪",
    "NATIVE_TURN_NOT_STARTED": "這一輪沒有開始執行",
    "NATIVE_TURN_TIMEOUT": "這一輪超過時間上限",
    "NATIVE_REPLY_EMPTY": "模型沒有給出文字回覆",
    NATIVE_MODEL_OUTPUT_LIMIT: "寫回覆時停不下來，被系統停掉",
    NATIVE_STATE_FULL: "這段對話存的內容太多，放不下這次的結果",
    "MODEL_CALL_LIMIT_REACHED": "這一輪呼叫模型的次數到了上限",
    "ASSISTANT_MODEL_BUDGET": "這一輪的模型額度用完了",
}


def provider_refusal_text(summary):
    """What a public step says of a provider's refusal, or None when it is no refusal."""
    match = _REFUSED.fullmatch(summary or "")
    if match is None:
        return None
    status, code, param = match.groups()
    if param and code in ("unsupported_parameter", "unsupported_value"):
        return f"不支援 {param}" + (" 的這個值" if code == "unsupported_value" else "")
    detail = "／".join(filter(None, (code, param)))
    return "目前限流" if status == "429" else f"HTTP {status}" + (f"，{detail}" if detail else "")


def failure_reason(receipt, events=()):
    """``receipt`` ended as ``unknown``: its cause from its own code, else from the last error of its public steps
    (``events``); without one, says so and where to look. No code (CONVENTIONS section 9): the workbench's details show it."""
    if receipt.status != "unknown":
        return None
    code, last = receipt.failure_code, next((event.summary for event in reversed(events) if event.kind == "error"), None)
    if code in _KNOWN:
        return _KNOWN[code]
    refused = provider_refusal_text(last)
    if refused is not None or code == "NATIVE_MODEL_REFUSED":
        detail = "：".join(filter(None, (receipt.capture.model.id, refused)))
        return f"模型服務拒絕了這次請求（{detail}）"
    return _KNOWN.get(last, "系統沒有記到主因（細節在工作台那則訊息的「詳細」）")
