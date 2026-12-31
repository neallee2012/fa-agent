"""Native HITL application contracts; no Copilot or Hosted SDK, waiter or executor."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import logging
import os
from typing import Annotated, Literal

from pydantic import Field, JsonValue, field_validator, model_validator

from .behavior_native_turn_wire import MAX_HITL_REVIEW_PAGE, NativeTurnAddress, StateStoreCursor, material_digest
from .behavior_delegation_wire import DELEGATION_PREPARE_BYTES
from .behavior_wire import Command, Digest, Identifier, WireModel
from .connector_registry import ConnectorId
from .tool_catalog import _TOOLBOX_NAME

MAX_RULES = 20
RULE_REASON_CHARS = 200
RuleReason = Annotated[str, Field(min_length=1, max_length=RULE_REASON_CHARS)]
PURPOSE_CHARS, REASON_CHARS = 200, 600
# Neal 2026-12-24: every card says what its action is for and why now. The model writes both in the call itself; FA takes
# them off before anything else sees the arguments (``m2_copilot._own_arguments``).
EXPLANATION_FIELDS = {
    "fa_purpose": {"type": "string", "maxLength": PURPOSE_CHARS, "description": (
        "For the owner's approval card, never sent to the tool; plain words in the owner's language. What this call "
        "achieves and its effect, with the resource's name and any time as in the arguments. One sentence.")},
    "fa_reason": {"type": "string", "maxLength": REASON_CHARS, "description": (
        "Also for that card. Why it is needed now, from what you found in this turn, with times or values. Look up the "
        "current state before you call; if that failed, say what is still unknown. One to three sentences.")},
}
EXPLANATION_MISSING = "NATIVE_HITL_EXPLANATION_MISSING"
# What a turn is asked when it ends with such a call never made again (NativeHitlRuntime.owed): dev 2026-12-28, the owner
# waited for a card that never came.
EXPLANATION_OWED = (
    "FA: this turn is ending. A call of {tools} went back to you for its explanation and was not made again with the same "
    "arguments, so that call did not run and the owner has no approval card for it. If it is still needed, make it now "
    "with those arguments, fa_purpose and fa_reason, before anything else asked here. If it is not, or you already did it "
    "another way, leave it; correct what you wrote if it says the owner has it to approve. The owner already gets what "
    "you wrote, so do not repeat it. This is not a message from the owner.")
NATIVE_HITL_PREFIX = "/native-hitl/v1"
ENABLED_ENV = "FA_NATIVE_HITL_ENABLED"
TTL_ENV = "FA_NATIVE_HITL_TTL_SECONDS"
INTERACTIVE_TTL_ENV = "FA_NATIVE_HITL_INTERACTIVE_TTL_SECONDS"
# ADR-0028 step 2: a detached card's lifetime, and the window an owner's allow on it lasts.
DETACHED_MINUTES_ENV = "FA_NATIVE_HITL_DETACHED_MINUTES"
# The margin also holds a full rule_reasons map (20 reasons of 200 characters in UTF-8).
NATIVE_HITL_BODY_BYTES = DELEGATION_PREPARE_BYTES + 40 * 1024
NATIVE_HITL_HTTP_BYTES = 512 * 1024
NATIVE_HITL_ERRORS = frozenset({
    "NATIVE_HITL_SCOPE_DENIED", "NATIVE_HITL_OWNER_ONLY", "NATIVE_HITL_AGENT_ONLY",
    "NATIVE_HITL_NOT_FOUND", "NATIVE_HITL_RECORD_INVALID", "NATIVE_HITL_COMMAND_CONFLICT",
    "NATIVE_HITL_RULES_CHANGED", "NATIVE_HITL_RULE_LIMIT", "NATIVE_HITL_RULE_MISSING",
    "NATIVE_HITL_CALL_EXISTS", "NATIVE_HITL_EXPIRED", "NATIVE_HITL_ACTION_CHANGED",
    "NATIVE_HITL_STATE_CONFLICT", "NATIVE_HITL_INVALID_REQUEST",
    "NATIVE_HITL_TURN_CLOSED", "NATIVE_HITL_REVIEW_DENIED", "NATIVE_HITL_PERMISSION_REQUIRED",
    "NATIVE_HITL_TAKEOVER", "NATIVE_HITL_ALREADY_AUTHORIZED",
    "NATIVE_HITL_MATERIAL_UNAVAILABLE", "NATIVE_HITL_QUESTION_CHANGED", "NATIVE_HITL_ANSWER_INVALID",
    "NATIVE_HITL_HUMAN_DENIED", "NATIVE_HITL_INTERRUPTED", "NATIVE_HITL_EFFECT_UNKNOWN",
    "NATIVE_HITL_CARD_TOO_LARGE",
})
NATIVE_HITL_FAILURE_GUIDANCE = {
    "NATIVE_HITL_HUMAN_DENIED": (
        "真人已拒絕這一次呼叫，工具沒有執行，也沒有任何效果。這個回合不要再提出同一個操作；"
        "使用者之後用新訊息再要求時可以重新呼叫，會重新經過批准。"),
    # The pinned SDK opens every refused call with "The user rejected this tool call", so this one says it is not that.
    "NATIVE_HITL_APPROVAL_REQUESTED": "這不是主人拒絕，也不是人類否決：這個動作要主人批准，已經送出批准卡（顯示完整參數），由主人在卡片上決定；這次呼叫沒有執行。本回合不要再試這個動作，直接寫完回覆後結束；主人按允許後，平台會開新回合執行這一個呼叫。",
    # ADR-0028 step 2b: an executor turn runs the one action its card allowed before anything else that needs approval.
    "NATIVE_HITL_CARRY_ONLY": (
        "這一輪要先執行主人在批准卡上允許的那一個動作（同一個工具、目標與參數）；這個呼叫不是那個動作，沒有出卡，也沒有執行。"
        "先照卡上的參數呼叫那個動作，之後才能提出其他要批准的動作。再照卡呼叫一次是安全的：卡只能用一次，已經用過（包括效果未確認）時只會回 `NATIVE_HITL_ALREADY_AUTHORIZED`、不會重做，這不算重送未知效果，之後就能提出；如果那個動作沒有照卡上的參數執行，在回覆裡寫「已批准、未執行」並說明原因。"),
    # Once per turn and action (NativeHitlRuntime._allowed): the owner's card would not say, or would say wrongly, what
    # the action is for and why.
    EXPLANATION_MISSING: (
        "這不是主人拒絕：這個動作要主人批准，但這次呼叫給主人看的說明還不能用，所以還沒有出卡，工具也沒有執行。"
        "這一輪還沒查過這個目標現在的狀態，就先查；查完如果不用做了，就不必再呼叫。"
        "還需要的話，用同樣的參數再呼叫一次，並寫好兩欄："
        f"fa_purpose 寫這個動作要達成什麼，目標的名稱和時間照參數寫（{PURPOSE_CHARS} 字以內）；"
        f"fa_reason 寫為什麼現在需要，依據是這一輪查到的狀況，查不到的就寫是哪一點（{REASON_CHARS} 字以內）。這不算重送。"
        # Dev 2026-12-25: without this, a card's reason told the owner about the call that was sent back.
        "主人沒有看到這次呼叫；說明只寫這個動作本身，和它為什麼需要。"),
    # ADR-0028 step 2: refused before the card exists, so the owner never sees it.
    "NATIVE_HITL_CARD_TOO_LARGE": "這個動作的參數太大，批准卡放不進主人的 Teams 通知，沒有出卡，也沒有執行；不是人類否決。不要用同樣的參數再試；改用參數較小的做法，或在回覆裡說明讓主人處理。",
    "NATIVE_HITL_INTERRUPTED": "系統中斷了原批准等待；不是人類否決。",
    "NATIVE_HITL_EXPIRED": "原批准等待期限已到；不是人類否決。",
    "NATIVE_HITL_EFFECT_UNKNOWN": "原操作效果未確認；不是人類否決，也不能推定尚未執行。",
    "NATIVE_HITL_TURN_CLOSED": "原回合已結束或停止，不能恢復批准等待；不是人類否決。",
    "NATIVE_HITL_REVIEW_DENIED": "獨立審查未允許這個原操作；不是人類否決。",
    "NATIVE_HITL_TAKEOVER": "這一步須由真人在 VM viewer 接手；不可代填登入、密碼、2FA、CAPTCHA 或付款確認。",
    "NATIVE_HITL_PERMISSION_REQUIRED": "原操作沒有可用的批准；不能當成人類已否決或效果已完成。",
    "NATIVE_HITL_ALREADY_AUTHORIZED": "原呼叫已有放行或停止紀錄；這不是新的執行許可，也不是人類否決。",
    "NATIVE_HITL_AUTHORITY_UNAVAILABLE": "原批准狀態無法核清；不是人類否決。",
    "NATIVE_HITL_RECORD_INVALID": "原批准資料未通過完整性核對；不是人類否決。",
    "NATIVE_HITL_ACTION_CHANGED": "原操作的內容或呼叫範圍不同，已停止；不是人類否決。",
    "NATIVE_HITL_SCOPE_DENIED": "原操作的身分或 Team 範圍不符，已停止；不是人類否決。",
    "NATIVE_HITL_NOT_STARTED": (
        "批准步驟沒有完成（例如批准紀錄寫入時與其他寫入衝突），這次呼叫在執行前就停止，工具沒有執行，也沒有任何效果；"
        "不是人類否決，也不是權限拒絕。若仍需要，可以用新的呼叫再做一次（會重新經過批准）；使用者要求重試時照做。"),
    "NATIVE_HITL_RULES_CHANGED": (
        "審查用的 Team 規則剛被修改，重新審查幾次後仍對不上，這次呼叫在執行前就停止，工具沒有執行，也沒有任何效果；"
        "不是人類否決。若仍需要，可以用新的呼叫再做一次（會依目前規則重新審查）；使用者要求重試時照做。"),
    "NATIVE_HITL_ROUTINE_HUMAN_ONLY": (
        "排程只能由真人在對話裡請求後提出；這次是排程觸發或其他助理的回合，沒有出卡，也沒有建立排程。"
        "不要在這個回合再呼叫 propose_routine；需要時請在回覆裡說明，等使用者自己提出。"),
    # ADR-0019 section 8 (Neal 2026-12-02): keys, connection strings and passwords never enter the conversation.
    "NATIVE_HITL_SECRET_REFUSED": (
        "這個呼叫會取出金鑰、連線字串或密碼這類秘密（例如 listKeys、regenerateKey，或 template 用到 list 開頭的函式），"
        "FA 規定秘密不能進對話，所以沒有出卡，也沒有執行。讀資源請改用 get_resource 或 execute_query；"
        "真的需要秘密時，請使用者自己到 Azure 入口網站取得，不要換別的方式再取。"),
}


def native_hitl_failure_feedback(code: str | None) -> str:
    if not isinstance(code, str) or code not in NATIVE_HITL_FAILURE_GUIDANCE:
        code = "NATIVE_HITL_AUTHORITY_UNAVAILABLE"
    if code in {"NATIVE_HITL_NOT_STARTED", "NATIVE_HITL_RULES_CHANGED", "NATIVE_HITL_ROUTINE_HUMAN_ONLY",
                "NATIVE_HITL_SECRET_REFUSED", "NATIVE_HITL_CARRY_ONLY", "NATIVE_HITL_HUMAN_DENIED",
                EXPLANATION_MISSING}:
        # Nothing ran, so a new call is not a resend of an unknown effect.
        return f"[{code}] {NATIVE_HITL_FAILURE_GUIDANCE[code]}"
    if code == "NATIVE_HITL_AUTHORITY_UNAVAILABLE":
        return (
            f"[{code}] 這一次呼叫的批准狀態暫時無法確認；不是人類否決。"
            "請核對這一次呼叫的原紀錄，不要重送它或宣稱效果已完成。"
            "使用者之後的新請求可以依當時權限重新嘗試；若涉及原操作的未知效果，"
            "仍須保留 UNKNOWN 並先核對，不能把同一操作當成新請求重做。")
    return f"[{code}] {NATIVE_HITL_FAILURE_GUIDANCE[code]} 請查原紀錄；不要重送或宣稱效果已完成。"


Revision = Annotated[int, Field(ge=0, le=2**31 - 1)]
CallId = Annotated[str, Field(min_length=1, max_length=256)]
RuleText = Annotated[str, Field(min_length=1, max_length=512)]
ETag = Annotated[str, Field(min_length=1, max_length=1024)]
HitlStatus = Literal["pending", "allow", "deny", "expired", "interrupted", "effect_unknown"]
# B1 PA-11: bounded so one ask_user question and its answer stay one inline row.
QuestionText = Annotated[str, Field(min_length=1, max_length=2000)]
ChoiceText = Annotated[str, Field(min_length=1, max_length=200)]
MAX_CHOICES = 10
# Neal 2026-10-10, as Grok Bot: a wait raised in a person's own turn waits for that person; a scheduled or
# Agent-sent turn keeps the short expiry. Older records have no field; background is left out of dumps so their
# stored bytes and digests stay exactly as written.
WaitKind = Literal["interactive", "background"]
# ADR-0028 step 2: an approval card may outlive its turn. ADR-0029: so does the question the API itself asks the owner
# about unattended work (``NativeHitlService.ask_owner``). A Connect card still ends with its turn.
ApprovalWaitKind = Literal["interactive", "background", "detached"]
# Whether a card's wait ends with its original turn: a detached card outlives it (ADR-0028 step 2).
ENDS_WITH_TURN = {"interactive": True, "background": True, "detached": False}


def _wait_field():
    return Field(default="background", exclude_if=lambda value: value == "background")


def _wait_window(not_utc, no_window):
    """The ``created_at``/``expires_at`` rule of a saved wait, with that wait's own refusal texts."""

    @model_validator(mode="after")
    def window(self):
        for value in (self.created_at, self.expires_at):
            if value.tzinfo is None or value.utcoffset() != timedelta(0):
                raise ValueError(not_utc)
        if self.expires_at <= self.created_at:
            raise ValueError(no_window)
        return self
    return window


def hitl_settings(environ=None):
    """(enabled, background, interactive, detached wait seconds); the interactive bound is cleanup, shown only as an open
    card's expiry where it holds an alert (``FACTS_QUEUED``)."""
    environ = os.environ if environ is None else environ
    enabled = environ.get(ENABLED_ENV, "")
    if enabled in {"", "0"}:
        return False, 600, 86400, 86400
    if enabled != "1":
        raise ValueError("FA_NATIVE_HITL_ENABLED must be absent, 0 or 1")

    def number(name, default, most=2**31 - 1):
        value = environ.get(name, default)
        if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= most:
            raise ValueError(name + " must be a positive integer")
        return int(value)
    return (True, number(TTL_ENV, "600"), number(INTERACTIVE_TTL_ENV, "86400"),
            60 * number(DETACHED_MINUTES_ENV, "1440", 100_000))  # the Teams relay shows at most 100,000 minutes left


# ADR-0020: the Hosted turn waiting on a background approval card reports it after 60 s; the API's own route is in
# native_card_notice. One switch for both sides, default off.
CARD_NOTICE_ENV = "FA_NATIVE_HITL_CARD_NOTICE"
CARD_NOTICE_PATH = "/card-notices"
# ADR-0028 step 2 (Hosted only, default off): an alert or scheduled turn leaves a detached card and does not wait.
DETACHED_ENV = "FA_NATIVE_HITL_DETACHED"
# ADR-0020 補充 (Neal 2026-12-06): with card notices on, an alert or scheduled turn's ask_user question goes to the
# owner's Teams for this many seconds (Hosted only, 0..3600). Unset is 0, refusing at once as #1440 did: a relay image
# without question cards would leave the turn waiting for a card no one sees. The API's route is in
# native_question_notice.
UNATTENDED_ASK_ENV = "FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS"
UNATTENDED_ASK_MAX = 3600
QUESTION_NOTICE_PATH = "/question-notices"


def card_notice_enabled(environ=None):
    return _switch(CARD_NOTICE_ENV, environ)


def unattended_ask_seconds(environ=None):
    """``FA_NATIVE_HITL_UNATTENDED_ASK_SECONDS`` as seconds. An optional feature never fails a turn, so a value that
    is not 0..3600 asks no one (0), logged."""
    raw = (os.environ if environ is None else environ).get(UNATTENDED_ASK_ENV, "0")
    if raw.isascii() and raw.isdecimal() and int(raw) <= UNATTENDED_ASK_MAX:
        return int(raw)
    logging.getLogger(__name__).warning("NATIVE_HITL_UNATTENDED_ASK_INVALID")
    return 0


# ADR-0020 section 3: a background turn's result also reaches the owner's Teams chat (native_result_notice,
# native_result_event).
RESULT_NOTICE_ENV = "FA_NATIVE_HITL_RESULT_NOTICE"
RESULT_NOTICE_PATH = "/result-notices"


def result_notice_enabled(environ=None):
    return _switch(RESULT_NOTICE_ENV, environ)


def _switch(name, environ):
    value = (os.environ if environ is None else environ).get(name, "")
    if value not in {"", "0", "1"}:
        raise ValueError(name + " must be absent, 0 or 1")
    return value == "1"


def _switch_default_on(name, environ):
    # Neal 2026-12-08: ``FA_TEAMS_RELAY_APPROVAL_BUTTONS`` is on unless set to ``0`` (``1`` or absent is on).
    value = (os.environ if environ is None else environ).get(name, "")
    if value not in {"", "0", "1"}:
        raise ValueError(name + " must be absent, 0 or 1")
    return value != "0"


def hitl_key(kind, tenant, team, *parts):
    # Keep H1 control_key bytes exactly, without importing the API's Table SDK into Hosted.
    raw = json.dumps(["fa-operation-control-v1", "native-hitl-" + kind, tenant, team, *parts],
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def pending_id(tenant, team, call):
    return hitl_key("pending", tenant, team, material_digest(call))


def question_id(tenant, team, call):
    # Its own key namespace: an ask_user wait never shares a row with a real tool call's approval.
    return hitl_key("question", tenant, team, material_digest(call))


class NativeHitlTurn(WireModel):
    agent_id: Identifier
    conversation_id: Identifier
    request_id: Identifier


class NativeHitlControlReceipt(WireModel):
    result: dict
    control_request_id: Identifier
    control_request_digest: Digest


class NativeHitlRuleInput(WireModel):
    text: RuleText
    behavior: Literal["allow_automatically", "ask_first"]

    @field_validator("text")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("a rule needs its confirmed natural-language scope")
        return value


class NativeHitlRule(NativeHitlRuleInput):
    rule_id: Identifier


class NativeHitlRules(WireModel):
    schema_version: Literal["fa-native-hitl-rules-v1"] = "fa-native-hitl-rules-v1"
    team_id: Identifier
    revision: Revision
    etag: ETag | None
    rules: Annotated[tuple[NativeHitlRule, ...], Field(max_length=MAX_RULES)] = ()


class _RulesVersion(WireModel):
    expected_rules_revision: Revision
    expected_rules_etag: ETag | None

    @model_validator(mode="after")
    def exact_version(self):
        if (self.expected_rules_revision == 0) != (self.expected_rules_etag is None):
            raise ValueError("only the initial absent rule set has no ETag")
        if self.expected_rules_etag is not None and (
                not self.expected_rules_etag.strip() or self.expected_rules_etag == "*"
                or any(char in self.expected_rules_etag for char in "\r\n")):
            raise ValueError("use the original exact rules ETag")
        return self


class NativeHitlRuleChange(Command, _RulesVersion):
    kind: Literal["rules_change"] = "rules_change"
    operation: Literal["add", "update", "delete"]
    rule_id: Identifier | None = None
    rule: NativeHitlRuleInput | None = None

    @model_validator(mode="after")
    def exact_change(self):
        if (self.operation == "add") != (self.rule_id is None):
            raise ValueError("only add allocates a new stable rule ID")
        if (self.operation == "delete") != (self.rule is None):
            raise ValueError("add/update needs the complete confirmed rule; delete keeps no replacement")
        return self


class NativeHitlCall(WireModel):
    agent_id: Identifier
    conversation_id: Identifier
    request_id: Identifier
    sdk_session_id: CallId
    tool_call_id: CallId


class NativeHitlAction(WireModel):
    call: NativeHitlCall
    category: Literal["shell", "mcp", "desktop", "automation_write", "delegation", "agent_call", "routine"]
    tool: CallId
    target: Annotated[str, Field(min_length=1, max_length=2048)]
    arguments: dict[str, JsonValue]

    @property
    def sha256(self) -> str:
        return material_digest(self)

    @property
    def detached_sha256(self) -> str:
        """The action without its call: what a detached approval binds, so a later turn's call can carry it out."""
        return material_digest({"category": self.category, "tool": self.tool, "target": self.target,
                                "arguments": self.arguments})


def native_hitl_effect_material(receipt, action):
    return {"kind": "native-hitl-action-v1", "submit_digest": receipt.submit_digest,
            "capture_digest": receipt.capture_digest, "action": action.model_dump(mode="json")}


class NativeHitlReview(WireModel):
    """H2's independent review result, never a human identity or an execution grant.

    ``source="toolbox"`` is not a review: a Foundry toolbox tool's own ``require_approval`` (``always`` asks for
    every call, ``never`` allows) decides, as the official hosted-agent contract requires; no Team rule applies.
    """

    rules_revision: Revision
    matched_rule_ids: Annotated[tuple[Identifier, ...], Field(max_length=MAX_RULES)] = ()
    source: Literal["rules", "default", "unavailable", "uncertain", "toolbox"]
    outcome: Literal["allow", "ask", "deny"]
    reason: Literal[
        "reviewed", "ask_rule", "review_unavailable", "review_invalid", "review_uncertain",
        "human_request_unavailable", "human_takeover", "toolbox_always", "toolbox_never",
    ] | None = Field(default=None, exclude_if=lambda value: value is None)
    takeover_required: bool = Field(default=False, exclude_if=lambda value: not value)
    reviewed_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    # The model's one-line reason per rule, for the owner to read; never an input to outcome (Neal 2026-11-05 D2).
    # A rule applies exactly when its ID is in matched_rule_ids, so no second verdict is stored.
    rule_reasons: dict[Identifier, RuleReason] = Field(
        default_factory=dict, max_length=MAX_RULES, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def exact_source(self):
        if len(set(self.matched_rule_ids)) != len(self.matched_rule_ids):
            raise ValueError("matched rule IDs must be unique")
        if self.rule_reasons and (self.source in {"unavailable", "toolbox"}
                                  or not set(self.matched_rule_ids) <= self.rule_reasons.keys()):
            raise ValueError("rule reasons come from a model review and explain every matched rule")
        if (self.source == "rules") != bool(self.matched_rule_ids):
            raise ValueError("retain matched rules or the explicit default/fallback source")
        if self.source in {"unavailable", "uncertain"} and self.outcome != "ask":
            raise ValueError("an unavailable or uncertain review must ask")
        if self.takeover_required and self.outcome != "deny":
            raise ValueError("human takeover cannot be replaced with an approval")
        toolbox = {"toolbox_always": "ask", "toolbox_never": "allow"}
        if (self.source == "toolbox") != (self.reason in toolbox) or (
                self.source == "toolbox" and (self.outcome != toolbox[self.reason] or self.takeover_required)):
            raise ValueError("a toolbox setting only asks for always or allows for never")
        return self


class NativeHitlExplanation(WireModel):
    """What the owner's card says about a call, in the assistant's words. ``NativeHitlRuntime`` checks the target and
    time in ``purpose`` against the call's arguments, puts its own words where the assistant's are no use, and starts
    ``reason`` with a sentence when an alert or scheduled turn has not read the target. The review never sees either."""

    purpose: Annotated[str, Field(pattern=r"\S", max_length=PURPOSE_CHARS)]
    reason: Annotated[str, Field(pattern=r"\S", max_length=REASON_CHARS)]


class NativeHitlPendingCreate(Command):
    kind: Literal["pending_create"] = "pending_create"
    action: NativeHitlAction
    action_digest: Digest
    review: NativeHitlReview
    wait: ApprovalWaitKind = _wait_field()
    # Beside the action, not in it: the owner's decision covers it (``pending_digest``), the action's digest does not.
    explanation: NativeHitlExplanation | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def exact_action(self):
        if self.action_digest != self.action.sha256:
            raise ValueError("the digest must cover the complete original action and call")
        if self.review.outcome != "ask":
            raise ValueError("only an ask result creates a pending human approval")
        return self


class NativeHitlDecision(Command, _RulesVersion):
    kind: Literal["decision"] = "decision"
    pending_id: Digest
    pending_digest: Digest
    choice: Literal["allow_once", "allow_rule", "deny"]
    rule: NativeHitlRuleInput | None = None

    @model_validator(mode="after")
    def confirmed_rule(self):
        if (self.choice == "allow_rule") != (self.rule is not None):
            raise ValueError("only allow_rule includes the exact human-confirmed rule text")
        if self.rule is not None and self.rule.behavior != "allow_automatically":
            raise ValueError("allow_rule can only add the confirmed automatic-allow rule")
        return self


class NativeHitlClose(Command):
    kind: Literal["close"] = "close"
    pending_id: Digest
    pending_digest: Digest
    status: Literal["expired", "interrupted", "effect_unknown"]


class NativeHitlPending(WireModel):
    kind: Literal["native_hitl_pending"] = "native_hitl_pending"
    tenant_id: Identifier
    team_id: Identifier
    pending_id: Digest
    agent_oid: Identifier
    command: NativeHitlPendingCreate
    created_at: datetime
    expires_at: datetime

    window = _wait_window("pending timestamps must be explicit UTC", "the pending call needs a positive wait window")

    @property
    def sha256(self) -> str:
        return material_digest(self)


class NativeHitlApprovalReference(WireModel):
    pending_id: Digest
    pending_digest: Digest
    call: NativeHitlCall


class NativeAttentionItem(WireModel):
    """One read-only projection; question text/history cannot be parsed as approval."""

    schema_version: Literal["fa-native-attention-v1"] = "fa-native-attention-v1"
    type: Literal["approval_required"] = "approval_required"
    item_id: Digest
    approval: NativeHitlApprovalReference
    created_at: datetime
    expires_at: datetime
    purpose: Literal["attention-only-not-approval"] = "attention-only-not-approval"

    @model_validator(mode="after")
    def stable_reference(self):
        if self.item_id != self.approval.pending_id:
            raise ValueError("an approval item retains the original pending ID")
        return self


class NativeHitlOnceGrant(WireModel):
    """The recorded choice only. H2 must check the live original call and consume once."""

    kind: Literal["native_hitl_once_grant"] = "native_hitl_once_grant"
    tenant_id: Identifier
    team_id: Identifier
    grant_id: Digest
    approval: NativeHitlApprovalReference
    action_digest: Digest
    decision_id: Digest
    rules_revision: Revision
    expires_at: datetime
    uses: Literal[1] = 1
    purpose: Literal["recorded-choice-not-execution-permission"] = "recorded-choice-not-execution-permission"


class NativeHitlAuthorize(Command):
    kind: Literal["authorize"] = "authorize"
    action: NativeHitlAction
    action_digest: Digest
    review: NativeHitlReview
    expected_rules_etag: ETag | None
    effect_token: Identifier
    approval: NativeHitlApprovalReference | None = None
    detached: NativeHitlApprovalReference | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def exact_action(self):
        if self.action_digest != self.action.sha256:
            raise ValueError("authorization must name the complete original action")
        if self.detached is not None and self.approval is not None:
            raise ValueError("a call is carried by its own live approval or by one detached approval, not both")
        if self.approval is not None and self.approval.call != self.action.call:
            raise ValueError("human approval must name this exact original call")
        return self


class NativeHitlAuthorization(WireModel):
    authorization_id: Digest
    call: NativeHitlCall
    action_digest: Digest
    review: NativeHitlReview
    effect_token: Identifier
    approval: NativeHitlApprovalReference | None
    grant_id: Digest | None
    expires_at: datetime
    detached: NativeHitlApprovalReference | None = Field(default=None, exclude_if=lambda value: value is None)
    purpose: Literal["original-live-claim-only"] = "original-live-claim-only"


class NativeHitlEnd(Command):
    kind: Literal["end"] = "end"
    turn: NativeHitlTurn


class NativeHitlPendingQuery(WireModel):
    turn: NativeHitlTurn
    after: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=20)] = 20


class NativeHitlPendingPage(WireModel):
    schema_version: Literal["fa-native-hitl-pending-page-v1"] = "fa-native-hitl-pending-page-v1"
    turn: NativeHitlTurn
    references: tuple[NativeHitlApprovalReference, ...]
    attention: tuple[NativeAttentionItem, ...]
    next_after: Annotated[int, Field(ge=0)] | None
    closed: bool
    purpose: Literal["read-only-turn-projection"] = "read-only-turn-projection"


class NativeHitlEffectState(WireModel):
    action: NativeHitlAction
    reviews: tuple[NativeHitlReview, ...] = ()
    pending: NativeHitlApprovalReference | None = None
    authorization: NativeHitlAuthorization | None = None
    phase: Literal["reviewing", "waiting", "ready", "dispatched", "stopped"] = "reviewing"


class NativeHitlReviewEntry(WireModel):
    tool_call_id: CallId
    action: NativeHitlAction | None
    action_digest: Digest | None
    reviews: tuple[NativeHitlReview, ...] = ()
    status: Literal["recorded", "not_recorded"]
    time_status: Literal["recorded", "unknown"]

    @model_validator(mode="after")
    def original_material(self):
        if self.action is None:
            if self.action_digest is not None or self.reviews:
                raise ValueError("unrecorded action cannot claim a digest or review")
        elif self.action.sha256 != self.action_digest or self.action.call.tool_call_id != self.tool_call_id:
            raise ValueError("review history must retain the complete original action")
        if self.status != ("recorded" if self.reviews else "not_recorded"):
            raise ValueError("missing reviews must remain explicitly unrecorded")
        timed = bool(self.reviews) and all(review.reviewed_at is not None for review in self.reviews)
        if self.time_status != ("recorded" if timed else "unknown"):
            raise ValueError("missing review times must remain unknown")
        return self


class NativeHitlReviewHistory(NativeHitlTurn):
    schema_version: Literal["fa-native-hitl-review-history-v1"] = "fa-native-hitl-review-history-v1"
    entries: Annotated[tuple[NativeHitlReviewEntry, ...], Field(max_length=MAX_HITL_REVIEW_PAGE)]
    next_after: StateStoreCursor | None
    purpose: Literal["readback-only-not-execution-permission"] = "readback-only-not-execution-permission"

    @model_validator(mode="after")
    def original_turn(self):
        if len({entry.tool_call_id for entry in self.entries}) != len(self.entries):
            raise ValueError("a review page cannot repeat an original tool call")
        for entry in self.entries:
            if entry.action is not None:
                call = entry.action.call
                if (call.agent_id, call.conversation_id, call.request_id) != (
                        self.agent_id, self.conversation_id, self.request_id):
                    raise ValueError("review history belongs to one original Agent and turn")
        return self


class NativeHitlReadback(WireModel):
    schema_version: Literal["fa-native-hitl-readback-v1"] = "fa-native-hitl-readback-v1"
    pending: NativeHitlPending
    approval: NativeHitlApprovalReference
    status: HitlStatus
    decision: NativeHitlDecision | None
    grant: NativeHitlOnceGrant | None
    attention: NativeAttentionItem | None
    observed_at: datetime
    expired: bool
    current_rules_revision: Revision
    authorization: NativeHitlAuthorization | None = Field(default=None, exclude_if=lambda value: value is None)
    turn_closed: bool = Field(default=False, exclude_if=lambda value: not value)
    purpose: Literal["readback-only-not-execution-permission"] = "readback-only-not-execution-permission"

    @property
    def wait_ended(self):
        """The card's wait ended with its turn: it can no longer be decided. A detached card's never does."""
        return self.turn_closed and ENDS_WITH_TURN[self.pending.command.wait]


class NativeHitlQuestion(WireModel):
    """B1 PA-11: one SDK ask_user request in the original live call. A question, never an action or approval.

    ``call.tool_call_id`` is the waiting runtime's own local ID (fresh per runtime and per question), not an SDK
    tool call, so a restarted turn can never reopen an old wait or reuse its answer.
    """

    call: NativeHitlCall
    question: QuestionText
    choices: Annotated[tuple[ChoiceText, ...], Field(max_length=MAX_CHOICES)] = ()
    allow_freeform: bool = True

    @property
    def sha256(self) -> str:
        return material_digest(self)


class NativeHitlQuestionCreate(Command):
    kind: Literal["question_create"] = "question_create"
    question: NativeHitlQuestion
    question_digest: Digest
    wait: ApprovalWaitKind = _wait_field()

    @model_validator(mode="after")
    def exact_question(self):
        if self.question_digest != self.question.sha256:
            raise ValueError("the digest must cover the complete original question and call")
        return self


class NativeHitlQuestionPending(WireModel):
    kind: Literal["native_hitl_question"] = "native_hitl_question"
    tenant_id: Identifier
    team_id: Identifier
    question_id: Digest
    agent_oid: Identifier
    command: NativeHitlQuestionCreate
    created_at: datetime
    expires_at: datetime

    window = _wait_window("question timestamps must be explicit UTC", "the question needs a positive wait window")

    @property
    def sha256(self) -> str:
        return material_digest(self)


class NativeHitlQuestionReference(WireModel):
    question_id: Digest
    question_digest: Digest
    call: NativeHitlCall


class NativeHitlAnswer(Command):
    """The Team owner's typed reply to one original question; never an approval, grant or rule."""

    kind: Literal["answer"] = "answer"
    question_id: Digest
    question_digest: Digest
    answer: QuestionText
    was_freeform: bool


class NativeQuestionRequiredItem(WireModel):
    """B1 PA-11: an open ask_user question. Read-only attention: answering it approves nothing."""

    schema_version: Literal["fa-native-attention-v1"] = "fa-native-attention-v1"
    type: Literal["question_required"] = "question_required"
    item_id: Digest
    question: NativeHitlQuestionReference
    text: QuestionText
    choices: Annotated[tuple[ChoiceText, ...], Field(max_length=MAX_CHOICES)]
    allow_freeform: bool
    created_at: datetime
    expires_at: datetime
    purpose: Literal["attention-only-not-approval"] = "attention-only-not-approval"
    wait: ApprovalWaitKind = _wait_field()

    @model_validator(mode="after")
    def stable_reference(self):
        if self.item_id != self.question.question_id:
            raise ValueError("a question item retains the original question ID")
        return self


class NativeHitlQuestionReadback(WireModel):
    schema_version: Literal["fa-native-hitl-question-readback-v1"] = "fa-native-hitl-question-readback-v1"
    question: NativeHitlQuestionPending
    reference: NativeHitlQuestionReference
    status: Literal["pending", "answered"]
    answer: NativeHitlAnswer | None
    attention: NativeQuestionRequiredItem | None
    observed_at: datetime
    expired: bool
    turn_closed: bool
    purpose: Literal["readback-only-not-execution-permission"] = "readback-only-not-execution-permission"


class NativeHitlQuestionPage(WireModel):
    schema_version: Literal["fa-native-hitl-question-page-v1"] = "fa-native-hitl-question-page-v1"
    turn: NativeHitlTurn
    references: tuple[NativeHitlQuestionReference, ...]
    attention: tuple[NativeQuestionRequiredItem, ...]
    next_after: Annotated[int, Field(ge=0)] | None
    closed: bool
    purpose: Literal["read-only-turn-projection"] = "read-only-turn-projection"


def consent_id(tenant, team, call):
    return hitl_key("consent", tenant, team, material_digest(call))


MAX_CONSENT_URLS = 4
# A real consent link is ~2,300 characters (P0a); the bound keeps four links and the record within one inline row.
ConsentUrl = Annotated[str, Field(min_length=9, max_length=4096, pattern=r"^https://\S+$")]


class ConnectorConsent(WireModel):
    """C3: one toolbox connection this Agent lacks, in one original turn. Neither an approval nor a tool result.

    ``consent`` is the toolbox's JSON-RPC -32006 with its own links; ``reconnect`` is a connection the provider
    revoked, which has no link. The owner fixes it outside FA, then resumes the original step once: a ``tools/list``
    lists the toolbox again, a ``tools/call`` sends the same call (``call.tool_call_id``) with the same arguments.
    The links are private to the owner's card: never in model context, progress, logs or attention projections.
    """

    call: NativeHitlCall
    need: Literal["consent", "reconnect"]
    # A registered Team connector; None for another toolbox source (a Team MCP server with OAuth).
    connector_id: ConnectorId | None
    toolbox_name: Annotated[str, Field(pattern=_TOOLBOX_NAME.pattern)]
    server_label: Annotated[str, Field(pattern=_TOOLBOX_NAME.pattern)]
    step: Literal["tools/list", "tools/call"]
    original_call_digest: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    consent_urls: Annotated[tuple[ConsentUrl, ...], Field(max_length=MAX_CONSENT_URLS)] = ()
    attempt: Literal[1] = 1

    @model_validator(mode="after")
    def one_step(self):
        if (self.step == "tools/call") != (self.original_call_digest is not None):
            raise ValueError("only a tool call keeps its original call digest")
        if self.need == "reconnect" and self.consent_urls:
            raise ValueError("a revoked connection has no consent link")
        return self

    @property
    def sha256(self) -> str:
        return material_digest(self)


class ConnectorConsentCreate(Command):
    kind: Literal["consent_create"] = "consent_create"
    consent: ConnectorConsent
    consent_digest: Digest
    wait: WaitKind = _wait_field()

    @model_validator(mode="after")
    def exact_consent(self):
        if self.consent_digest != self.consent.sha256:
            raise ValueError("the digest must cover the complete original consent and call")
        return self


class ConnectorConsentPending(WireModel):
    kind: Literal["native_hitl_consent"] = "native_hitl_consent"
    tenant_id: Identifier
    team_id: Identifier
    consent_id: Digest
    agent_oid: Identifier
    command: ConnectorConsentCreate
    created_at: datetime
    expires_at: datetime

    window = _wait_window("consent timestamps must be explicit UTC", "the consent needs a positive wait window")

    @property
    def sha256(self) -> str:
        return material_digest(self)


class ConnectorConsentReference(WireModel):
    consent_id: Digest
    consent_digest: Digest
    call: NativeHitlCall


class ConnectorConsentDecision(Command):
    """The Team owner's one click: ``resume`` (「我連好了，繼續」) or ``decline`` (「先不用」). Never an approval."""

    kind: Literal["consent_decision"] = "consent_decision"
    consent_id: Digest
    consent_digest: Digest
    choice: Literal["resume", "decline"]


class NativeConnectRequiredItem(WireModel):
    """An open Connect card for the attention lists; without the links, which only the private readback carries."""

    schema_version: Literal["fa-native-attention-v1"] = "fa-native-attention-v1"
    type: Literal["connect_required"] = "connect_required"
    item_id: Digest
    consent: ConnectorConsentReference
    need: Literal["consent", "reconnect"]
    connector_id: ConnectorId | None
    server_label: Annotated[str, Field(pattern=_TOOLBOX_NAME.pattern)]
    step: Literal["tools/list", "tools/call"]
    created_at: datetime
    expires_at: datetime
    purpose: Literal["attention-only-not-approval"] = "attention-only-not-approval"
    wait: WaitKind = _wait_field()

    @model_validator(mode="after")
    def stable_reference(self):
        if self.item_id != self.consent.consent_id:
            raise ValueError("a Connect item retains the original consent ID")
        return self


class ConnectorConsentReadback(WireModel):
    schema_version: Literal["fa-native-hitl-consent-readback-v1"] = "fa-native-hitl-consent-readback-v1"
    consent: ConnectorConsentPending
    reference: ConnectorConsentReference
    status: Literal["pending", "resume", "decline"]
    decision: ConnectorConsentDecision | None
    attention: NativeConnectRequiredItem | None
    observed_at: datetime
    expired: bool
    turn_closed: bool
    purpose: Literal["readback-only-not-execution-permission"] = "readback-only-not-execution-permission"


class ConnectorConsentPage(WireModel):
    schema_version: Literal["fa-native-hitl-consent-page-v1"] = "fa-native-hitl-consent-page-v1"
    turn: NativeHitlTurn
    references: tuple[ConnectorConsentReference, ...]
    attention: tuple[NativeConnectRequiredItem, ...]
    next_after: Annotated[int, Field(ge=0)] | None
    closed: bool
    purpose: Literal["read-only-turn-projection"] = "read-only-turn-projection"


NativeAttention = Annotated[NativeAttentionItem | NativeQuestionRequiredItem | NativeConnectRequiredItem,
                            Field(discriminator="type")]

AttentionCursor = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[A-Za-z0-9_-]+$")]


class NativeHitlAttentionOrigin(WireModel):
    state: Literal["verified", "unavailable"] = "unavailable"
    root: NativeTurnAddress | None = None
    sender: NativeTurnAddress | None = None

    @model_validator(mode="after")
    def known_origin(self):
        if (self.state == "verified") != (self.root is not None):
            raise ValueError("a verified origin needs its original root address")
        if self.state == "unavailable" and self.sender is not None:
            raise ValueError("an unverified origin cannot name a sender")
        return self


class NativeHitlTeamAttentionEntry(WireModel):
    item: NativeAttention
    origin: NativeHitlAttentionOrigin


class NativeHitlTeamAttentionPage(WireModel):
    schema_version: Literal["fa-native-hitl-team-attention-v1"] = "fa-native-hitl-team-attention-v1"
    team_id: Identifier
    items: Annotated[tuple[NativeHitlTeamAttentionEntry, ...], Field(max_length=20)]
    next_cursor: AttentionCursor | None
    observed_at: datetime


NativeHitlCommand = Annotated[
    NativeHitlRuleChange | NativeHitlPendingCreate | NativeHitlDecision | NativeHitlClose
    | NativeHitlAuthorize | NativeHitlEnd | NativeHitlQuestionCreate | NativeHitlAnswer
    | ConnectorConsentCreate | ConnectorConsentDecision,
    Field(discriminator="kind"),
]
