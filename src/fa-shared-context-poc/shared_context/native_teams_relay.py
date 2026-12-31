"""Teams chat relay route (docs/teams-chat-design.md, N2 T1); installed only with ``FA_TEAMS_RELAY_ENABLED=1``.

An allowlisted relay identity forwards one Teams message and the platform's ``x-agent-user-id``. The API compares that
oid with the Agent's Team owner, then runs the owner's ordinary Responses turn: Hosted's ``rid:<RID>`` create-or-read
is the only dedup, and the one new row is ``TeamsChat`` (platform conversation -> FA CID, created once).

For a relay that sends ``X-FA-Relay-Ack: 1``, a reply it stopped waiting for is recorded in a ``TeamsPending`` row of
its own (the ``TeamsChat`` row never changes shape) and added to the owner's next final reply through that relay, also
in a new conversation; the relay acknowledges what it received and only then is the record cleared
(docs/teams-chat-design.md, 「補上先前的回覆」). A relay without the header gets exactly the replies it always got.
Neal 2026-12-24: one that also sends ``X-FA-Relay-Steps: 1`` shows what an approval card would run itself, so its
replies give each card's fields (``RelayApproval.step``) and ``text`` only points at the cards. Neal 2026-12-25: with
``X-FA-Relay-One-Card: 1`` too, its card says the whole question or approval, so ``text`` is only what no card says and
may be empty.

The relay sends Teams' ``/foundry_new_preview`` to ``/resets``: the chat's next message opens a new FA conversation. A
``TeamsChatReset`` row of its own records it, and each reset gives the chat a new ``TeamsChat`` key.

A ``TeamsChatLatest`` row (``tq-``, per ``TeamsChat`` key) names the chat's newest message sent, so the next one waits
until Hosted has admitted it (docs/teams-chat-design.md rule 7). Neal 2026-12-25: a message behind a turn that waits for
the owner is not sent; its reply shows that turn's approval card or question again. A press of a card already decided,
such as the first copy, says what was decided. A message of another conversation is sent and waits behind that turn: for
a relay that sends ``X-FA-Relay-Ahead: 1`` the running reply has the same card or question (``ahead``).

With ``FA_TEAMS_RELAY_IMAGES=1`` (docs/adr/0021-teams-reply-images.md) a message's own completed reply names the
screenshots its turn delivered, and ``/images`` hands their bytes to the relay that sent that message, in that chat.
An approval decision's final reply names the decided turn's screenshots too, with that turn's ``request_id``, which ``/images`` then reads for the Agent's owner (the ADR's 2026-12-05 addendum: a
wider read than one message's turn).

Unless ``FA_TEAMS_RELAY_APPROVAL_BUTTONS=0`` (ADR-0020 補充; on by default since Neal 2026-12-08) a reply waiting for interactive approval cards also lists
their codes (``approvals``) so a one-to-one chat can show buttons, and only the Teams message that decided a card gets
its turn's reply; any other is told what was decided. Of a card or question the workbench settled first, that message is
the first here to choose the same while Teams has not got the turn's reply (``_takes_over``); a ``tv-`` row, one per
chat and card or question, names it.

ADR-0028 step 2: alert suggestion cards are gone. ``/suggestions`` stays only to answer a press of one still sitting in
an owner's chat with a fixed reply; it starts no turn and reads nothing.

After any message the API sends to the owner's chat on its own about a turn that ended (an alert's result or close-out,
a background result; Neal 2026-12-11: the newest one wins; an alert's facts go out while its turn runs, so they never
move the chat: typed messages would wait there until UNCONFIRMED), or a question card sent or answered, a
``TeamsChatFollow`` row (``tf-``, per ``TeamsChat`` key) points the one-to-one chat's typed messages at the conversation
that message is about for FOLLOW_SECONDS (ADR-0020 補充, Neal 2026-12-06): only the call that sent that
message, that turn or that answer writes it, and only for a Responses lane conversation; each message sent there extends
it, a reset ends it (the key changes), and an approval code shown there works from the chat. A resent message keeps the
conversation it first went to, since its RID is read first. Only read while one of those flows is on.

With ``FA_NATIVE_HITL_CARD_NOTICE=1`` (ADR-0020 補充, Neal 2026-12-06) ``/answers`` takes a press on an unattended turn's
question card (``native_question_notice``): the owner's choice, or what the owner typed, is written as the owner's
answer to that question until the notice's ``answer_by``. It never reaches the model and never approves anything.
Dev 2026-12-07: a message typed in that one-to-one chat instead of a press answers the card too. A
``TeamsChatQuestion`` row (``tg-``, per ``TeamsChat`` key) names the newest card sent there. While that card still
takes an answer, a choice's exact text, its number where the owner sees one (``numbered``), or (only where the question
allows one) any other text, is written as the answer. A command (``/...``) never is, and neither is a message after another answer was saved; those
are sent as usual. A ``TeamsTypedAnswer`` row (``tw-``, per message) binds a message to the question it answered on
its first poll, so its later polls never answer a newer question.

Neal 2026-12-11: any open question on a turn a reply here shows is in that reply, with its choices. In a
one-to-one chat with card notices on, an interactive question shown there also gets its ``QuestionNotice`` row, created
``sent`` by this relay with ``answer_by`` = the question's expiry, and the chat's ``tg-`` row for at most
FOLLOW_SECONDS (not for another conversation's turn), so typing answers it as above; the reply to that answer is then
已送出你的回答 and the asking turn's reply. Its choices are listed too (``question``, 2026-12-25) for the relay's buttons: a press comes to ``/answers`` and
gets that same reply, with 已送出你的回答 as ``card_text`` for a relay that writes it on the pressed card. A background
question's row stays Hosted's report's.

Neal 2026-12-22, 2026-12-24: in a one-to-one chat the whole message 停用排程 lists the Agent's active routines
(``routines``) for the relay's card with a checkbox each; 停用所有排程 is the same card with every box ticked. The API
answers it before anything else reads the message, so it is never a turn or the answer to an open question. A press
comes to ``/routines`` with the ticked ones, each at the version the card listed, and disables them as the workbench
does; a routine not on the card, or changed since, stays on. 停用排程 with a six-digit code still works, for messages
already in a chat that name one; nothing shows a code any more. It cannot create, change, enable or delete a routine.
"""

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from functools import partial
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Request
from pydantic import Field, JsonValue, ValidationError, model_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .behavior_api import _body, _response
from .behavior_assistant_wire import InstructionSubmit
from .behavior_auth import BehaviorPrincipal
from .behavior_foundry import MAX_NATIVE_TURN_HTTP_BYTES
from .behavior_native_responses_api import reconcile
from .behavior_native_turn_api import (
    NativeTurnGateway, _BeforeAdmission, configured_native_turns, continuation_owns_outcome,
)
from .behavior_native_turn_wire import (
    NATIVE_MODEL_OUTPUT_LIMIT, NATIVE_STATE_FULL, OWNER_TIME_ZONE_HEADER, RELAY_PREFIX, SLOT_NOTICE_KINDS, NativeConversationRead,
    NativeEnvironmentNotice, NativeRead, NativeResult, NativeTurnStatusRead, owner_time_zone,
)
from .behavior_team_registry import resolve_agent_scope
from .behavior_wire import WireModel
from .errors import Problem
from .models import ID_PATTERN
from .native_alert_watch import TAIPEI
from .native_hitl_attention import approval_code, find_approval_ids, turn_ahead
from .native_hitl_wire import (
    CARD_NOTICE_ENV, RESULT_NOTICE_ENV, NativeHitlAnswer, NativeHitlDecision, NativeHitlExplanation,
    NativeHitlPendingQuery, NativeHitlTurn, _switch, _switch_default_on, card_notice_enabled, result_notice_enabled,
)
from .native_failure_reason import failure_reason
from .native_image_wire import MAX_TURN_IMAGES, EncodedImage, ImageVersion, NativeImageRead, NativeImagesRead
from .native_progress_wire import NativeProgressRead
from .native_result_notice import (
    ALERT_RESULT_NOTICE_ENV, CAS_ATTEMPTS, QUESTION_PREVIEW_CHARS, ResultNotices, choice_lines, numbered, opening,
    preview, result_root, result_text, teams_lines,
)
from .native_routine_wire import NATIVE_ROUTINE_ERRORS, routine_disable_change
from .native_teams_reach import RelayReference, TeamsReach, notify_relays, reach_key
from .toolbox_card_targets import arm_resource_hint
from .native_responses_wire import NATIVE_RESPONSES_PROFILE

ENABLED_ENV = "FA_TEAMS_RELAY_ENABLED"
# {"<relay agent instance identity oid>": "<FA agent_id>"}; one relay speaks for exactly one Agent. Two relays may speak
# for the same Agent (an old and a new relay side by side); every row and RID key includes the relay oid.
AGENTS_ENV = "FA_TEAMS_RELAY_AGENTS"
PATH = "/teams-relay/v1/turns"
DECISIONS_PATH = "/teams-relay/v1/decisions"
ACKS_PATH = "/teams-relay/v1/acks"
RESETS_PATH = "/teams-relay/v1/resets"
IMAGES_ENV = "FA_TEAMS_RELAY_IMAGES"
IMAGES_PATH = "/teams-relay/v1/images"
APPROVAL_BUTTONS_ENV = "FA_TEAMS_RELAY_APPROVAL_BUTTONS"
# The relay shows buttons for at most this many listed approvals (its ``MAX_APPROVAL_CARDS``); past it, the text keeps
# every typed command pair.
RELAY_BUTTON_CARDS = 3
SUGGESTIONS_PATH = "/teams-relay/v1/suggestions"
ANSWERS_PATH = "/teams-relay/v1/answers"
ROUTINES_PATH = "/teams-relay/v1/routines"
# How many routines one card lists: each names two 64-character IDs, and the card must fit one Teams message.
MAX_CARD_ROUTINES = 20
# How much of its instruction names a routine, in characters: on a checkbox, and in the reply that says what a press
# stopped. That reply shares STOPPED_CHARS among its routines, so any number of them fits one message, or the card.
ROUTINE_CHARS, STOPPED_ROUTINE_CHARS, STOPPED_CHARS = 80, 320, 1_600
# What a question card press names: the question's ``QuestionNotice`` key.
QUESTION_KEY = r"^qn-[0-9a-f]{40}$"
# What the owner may type under 「其他」, in characters; the turn's text must fit InstructionSubmit's transport.
OTHER_CHARS = 2_000
# The relay's promise to acknowledge carried replies. Without it nothing is recorded or added: an older relay never acks,
# so a record would be offered again with every later message.
ACK_HEADER = "x-fa-relay-ack"
# The relay shows an approval card's step itself. An older one refuses the field, so only a relay that says so gets it.
STEPS_HEADER = "x-fa-relay-steps"
# The relay's card says a whole question or approval, and what became of it. An older one sends ``text`` whatever it is
# and refuses the question's new fields, so only a relay that says so gets an empty ``text`` or those fields.
ONE_CARD_HEADER = "x-fa-relay-one-card"
# The relay sends ``RelayReply.ahead`` at once and goes on polling; it says so until a reply confirms its message was
# taken. Without it nothing is offered: an older relay would show none of it.
AHEAD_HEADER = "x-fa-relay-ahead"
# The steps of one reply together, as JSON: with its text the reply stays within ``behavior_api.MAX_RESPONSE_BYTES``.
STEPS_BYTES = 64 * 1024
CHAT_PARTITION = "teams-chat-v1-{tenant}-{team}"
CHAT_SCHEMA = "fa-teams-chat-v1"
CHAT_KEYS = frozenset({"schema", "key", "agent_id", "conversation_id"})
PENDING_SCHEMA = "fa-teams-pending-v1"
PENDING_KEYS = frozenset({"schema", "key", "agent_id", "pending"})
RESET_SCHEMA = "fa-teams-chat-reset-v1"
RESET_KEYS = frozenset({"schema", "key", "agent_id", "resets"})
LATEST_SCHEMA = "fa-teams-chat-latest-v1"
LATEST_KEYS = frozenset({"schema", "key", "agent_id", "rid", "at"})
FOLLOW_SCHEMA = "fa-teams-chat-follow-v1"
FOLLOW_KEYS = frozenset({"schema", "key", "agent_id", "conversation_id", "until"})
# Neal 2026-12-06: after an alert result or a question card answer, what the owner types in
# that one-to-one chat continues the alert turn's conversation for this long, and each such message extends it. A
# press polls many times; a pointer to the same conversation with at most FOLLOW_REFRESH_SECONDS less left stays.
FOLLOW_SECONDS = 30 * 60
FOLLOW_REFRESH_SECONDS = 60
QUESTION_SCHEMA = "fa-teams-chat-question-v1"
QUESTION_KEYS = frozenset({"schema", "key", "agent_id", "notice", "until"})
# How much of a typed answer its reply quotes.
TYPED_QUOTE_CHARS = 40
TYPED_SCHEMA = "fa-teams-typed-answer-v1"
TYPED_KEYS = frozenset({"schema", "key", "agent_id", "question_id"})
TAKEN_SCHEMA = "fa-teams-card-taken-v1"
# A message named newest holds the next one until Hosted's slot names it. While it has no receipt its relay refreshes
# ``at`` on each poll (at most every LATEST_REFRESH_SECONDS); a name older than LATEST_STALE_SECONDS no longer holds
# anyone. Each Hosted call is bounded at 120 s (behavior_foundry), so a live relay normally polls well inside it; one
# poll that runs longer (several calls in a row) can lose its place, and then Hosted may still refuse it as busy.
LATEST_REFRESH_SECONDS = 10
LATEST_STALE_SECONDS = 150
# The newest reset decides the chat's conversation; older ones are kept only so a late resend of one changes nothing.
RESETS_MAX = 8
# Defaults, Neal can change: at most 8 earlier replies wait per owner (the oldest is dropped, it stays in the workbench);
# a reply handed to one message is not handed to another for 300 s (a relay waits at most 280 s, so a message whose
# final reply was lost still gets the same text when it polls again, then acknowledges at once).
PENDING_MAX = 8
LEASE_SECONDS = 300
# A record not carried (or recorded) for a day is dropped from Teams; the reply stays in the workbench.
PENDING_MAX_AGE = 24 * 3600
CAS_ATTEMPTS = 4
TERMINAL = frozenset({"completed", "unknown", "busy_refused"})
_WAIT = object()  # TeamsRelay._claim: an earlier message of the chat goes first
# Conservative bound for one Teams reply with earlier replies added, counted as UTF-16 bytes like Teams does; the lowest
# published Teams message size is 28 KB (incoming webhooks), so this keeps a margin for the platform's envelope.
REPLY_UTF16_BYTES = 24_000
CUT_MIN_UTF16_BYTES = 400
CATCH_UP_HEADING = "先前的回覆："
WAITING_HEADING = "先前的訊息還在等你處理："
CATCH_UP_SEPARATOR = "——"
CATCH_UP_CUT = "……（太長，完整內容在工作台）"

# Cards whose code is shown only in their own notice (ADR-0020 §3, ADR-0028 step 2), never with a turn's reply.
NOTICE_WAITS = frozenset({"background", "detached"})
TEXT = {
    "refused": "這個助理只回應它的主人。",
    "retired": "這個助理已經退役，這則訊息沒有送給它。",
    "running": "助理還在做，做完的結果會在工作台。",
    "running_catch_up": "助理還在做；做完後，回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。",
    "question": "助理有問題要問你：",
    "question_typed": "直接{how}就會送出，也可以到工作台回答。",
    "question_workbench": "請到工作台回答，結果會在工作台。",
    # A question of another conversation (``_ahead``): showing it opens no typed answer.
    "question_press": "按下面的選項就會送出，也可以到工作台回答。",
    "question_own": "想自己寫回答的話，請到工作台。",
    "connect": "助理要用的服務還沒連線。請到工作台完成連線，結果也會在那裡。",
    "busy": "助理還在做前一件事，這則沒有執行。請稍後再傳一次。",
    # Before what the turn ahead waits for, which this reply shows again (Neal 2026-12-25).
    "held": "這則還沒送出，請先處理下面的事，再傳一次。在那之前，助理的其他工作（包括告警）都會等著。",
    # A message that waits behind another conversation's turn: before what that turn waits for, and once the relay stops
    # waiting.
    "queued": "這則收到了。助理在等你處理另一個對話的事（在下面），那件事做完才會輪到這則。",
    "queued_catch_up": ("這則還沒開始做，助理還在等你處理另一個對話的事；上面沒有那張卡的話，請到工作台處理。"
                        "這則做完後，回覆會附在你下一則訊息的回覆前面。"),
    "output_limit": ("助理寫回覆時停不下來，系統把它停掉了，所以沒有回覆。停掉之前做完的動作仍然有效；"
                     "做到哪裡，請到工作台看，再決定要不要重來。"),
    # Its approved card's fate is ``executed`` (``DetachedExecutor._report``); whether it succeeded is not known here.
    "output_limit_ran": ("你批准的動作已經執行過了，不用再批准一次。助理寫回覆時停不下來，系統把它停掉了，所以這裡沒有結果；"
                         "成不成功，請到工作台看。"),
    "state_full": ("這次沒有做完：這段對話存的內容太多，放不下這次的結果。停之前做的動作可能已經生效，請先到工作台看做到哪裡；"
                   "還需要做的，請傳「/foundry_new_preview」開新對話再說一次，新對話不會記得這段內容。"),
    "failed": "助理中途停了，沒有做完。原因：{reason}。請到工作台看做到哪裡，再決定要不要重來。",
    "approval_workbench": "這一步需要你批准，請到工作台處理，批准後結果會在工作台。",
    "background_workbench": "這一步需要你批准，請到工作台處理。",
    "approval_again": "又有一步需要你批准，內容會另外送到這裡；也可以到工作台處理。",
    "approval_buttons": "這一步需要你批准，請按下面卡片的「允許」或「拒絕」；卡片沒出現時，請到工作台處理。",
    "detail_brief": "{label}太長，這裡放不下，請到工作台看完整內容。",
    "detail_workbench": "完整的工具、目標與參數請到工作台查看。",
    "no_card": "找不到對應的批准卡，可能已經處理過或過期了。還在等你批准的，請到工作台看。",
    "same_code": "分不出是哪一張批准卡，請到工作台處理。",
    "duplicate": "代碼重複，請到工作台處理。",
    "handled": "這張卡已經處理過了。",
    # A press or a command on a step already decided, from another card or in the workbench: what was decided;
    # ``_instead``: the other choice now changed nothing.
    "allowed_before": "你之前已經允許這一步了。",
    "allowed_instead": "你之前已經允許這一步了，這次的「拒絕」沒有生效。做到哪裡，請到工作台看。",
    "denied_before": "你之前已經拒絕這一步了。",
    "denied_instead": "你之前已經拒絕這一步了，這次的「允許」沒有生效。還需要的話，請在這裡寫出要做什麼。",
    "answered_before": "你之前已經回答過這個問題了，這次沒有再送出。當時的回答：「{answer}」。",
    "expired": "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。",
    "question_moved_on": "這件事有新的進展，這張卡不用回答了。",
    # Closed before it expired, undecided and not run: its turn or alert ended first, say.
    "closed": "這張卡已經關閉，這一步沒有執行。還需要的話，請在這裡寫出要做什麼。",
    "retry": "這次沒有送成，請再試一次。",
    # A routine card's allow refused before anything was recorded (as the workbench's routine_settings words it).
    "routine_disabled": "這個環境還沒開放從對話建立排程；沒有建立排程，也沒有記錄決定。",
    "routine_refused": "這個排程沒有建立，也沒有記錄決定，請到工作台處理。",
    "routine_none": "這位助理沒有生效中的排程。",
    "routine_pick": "目前有 {count} 份生效中的排程，請在下面的卡片選擇要停用的。卡片沒出現時，請到工作台處理。",
    "routine_pick_all": ("目前有 {count} 份生效中的排程，都已在下面的卡片勾選，按「停用勾選的排程」才會停用。"
                         "卡片沒出現時，請到工作台處理。"),
    "routine_pick_first": ("目前有 {count} 份生效中的排程，下面的卡片先列出並勾選其中 {shown} 份，按「停用勾選的排程」才會停用。"
                           "卡片沒出現時，請到工作台處理。"),
    "routine_more": ("還有 {more} 份沒有列在這張卡上。停用一些之後再傳一次「停用排程」，後面的會補上來；"
                     "也可以到工作台處理。"),
    "routine_unknown": "這個代碼沒有對應的排程。傳「停用排程」可以看生效中的排程。",
    "routine_stopped": "已停用「{routine}」。\n\n之後不會再執行。如果有一輪正在跑，它會跑完，結果請到工作台看。",
    "routine_unstopped": "這次沒有停用。傳「停用排程」可以看目前的排程，或到工作台處理。",
    "routine_unnamed": "（讀不到這份排程）",
    "routines_stopped": "已停用 {count} 份排程：\n\n{routines}\n\n之後不會再執行。如果有一輪正在跑，它會跑完，結果請到工作台看。",
    "routines_changed": ("有 {count} 份沒有停用，因為列出之後改過：\n\n{routines}\n\n"
                         "傳「停用排程」可以看現在的內容，再決定要不要停用。"),
    "routines_unstopped": ("有 {count} 份這次沒有停用：\n\n{routines}\n\n"
                           "傳「停用排程」可以再試一次，或到工作台處理。"),
    "routine_unread": "現在讀不到這位助理的排程，請到工作台處理。",
    "denied": "已拒絕，這一步沒有執行。",
    # The relay cannot know Hosted's outcome: the new turn may still not run the step (approved, not executed).
    "detached_allowed": "已允許，助理會試著做這一步。結果會送到這段聊天；一直沒收到的話，請到工作台看有沒有執行。",
    # The executor runs, but its reply does not come to Teams (no alert result notice): ADR-0028.
    "detached_allowed_workbench": "已允許，助理會試著做這一步。有沒有執行、結果如何，請到工作台看。",
    # ADR-0028 step 2: no executor turn follows this allow (the API's executor is off).
    "detached_allowed_unrun": "已允許，但這一步不會自動執行，所以沒有執行。",
    "result_later": "已允許，助理還在做；做完後結果會送到這段聊天，也可以先到工作台看。",
    "result_workbench": "已允許，助理還在做，做完的結果會在工作台。",
    "result_elsewhere": "已允許。結果另外送到這段聊天。",
    "earlier_failed": "（這一則沒有完成，請到工作台查看。）",
    "earlier_busy": "（當時助理在忙，這一則沒有執行；需要的話請再傳一次。）",
    "earlier_more": "還有更早的回覆，會附在你下一則訊息的回覆裡，也可以到工作台查看。",
    "new_chat": "已開新對話，下一則訊息會從新的對話開始；先前的對話留在工作台。",
    # ADR-0028 step 2: a press of an old suggestion card.
    "suggestion_retired": "這張建議卡已停用，按了不會做任何事。現在修復改由批准卡處理：助理要改東西時，會另外送一張批准卡給你。",
    "answered": "已送出你的回答，助理會接著做。",
    # On the pressed card: which answer was sent; ``going_on``: an alert's or a schedule's turn, which goes on by itself.
    "answered_card": "已送出你的回答：「{answer}」。",
    "answered_card_going_on": "已送出你的回答：「{answer}」，助理會接著做。",
    "typed_answer": "✅ 已送出你的回答：「{answer}」。",
    "question_gone": "找不到這張卡對應的問題，請到工作台查看。",
}
# ADR-0009 §8 sentences, kept exactly as written there (three await Neal's confirmation; the workbench page holds the
# same literals). The relay forwards only ``text``, so the API adds the sentence to a final reply's text.
NOTICE_TEXT = {
    "environment_updated": "助理已更新到新版本，工作檔也一起帶過來了。",
    "environment_switched_without_files": "上次換環境時沒有搬工作檔，當時舊環境的檔案不會出現在現在的環境。",
    "environment_source_retired": "上次換環境時，舊環境已失效或被平台刪除，沒有搬工作檔；之前 VM 裡的工作檔可能已經不在了。",
    "environment_rolled_back": "助理已退回先前的版本；剛才中斷的訊息請再送一次。",  # Neal 2026-10-19
    "earlier_version_unfinished": "這則訊息是較早的版本接下的，目前環境無法接續；請用新訊息再送一次。",
}
log = logging.getLogger(__name__)
_IDENTIFIER = re.compile(ID_PATTERN)
_STOP_ROUTINE = re.compile(r"停用(?:(?P<all>所有|全部)排程|排程(?:\s+(?P<code>[0-9]{6}))?)")


# The one §8 notice a Teams reply carries: it asks the owner to act (send the interrupted message again).
TEAMS_NOTICE_KINDS = frozenset({"environment_rolled_back"})


def notice_text(notice):
    """The §8 sentence Teams shows for ``notice``, or None. Only 已退回 (``TEAMS_NOTICE_KINDS``), without the no-files
    sentence. The others are the workbench's only, so Teams neither shows nor clears them: drift and U3's veto (ADR-0009
    M4.2/M4.6), and from 2026-12-07 the switch and work-file sentences, which every dev deploy left at the end of the
    next Teams reply, often an alert follow-up it had nothing to do with (ADR-0009 §8 補充)."""
    return NOTICE_TEXT[notice.kind] if notice.kind in TEAMS_NOTICE_KINDS else None


def _this_chat(message):
    """A relay sends ``reference`` only from a personal chat (``FA_TEAMS_RELAY_SEND_REFERENCE``); it is that chat's."""
    if message.reference is not None and message.reference.conversation.id != message.chat_id:
        raise ValueError("reference must address the chat the message came from")
    return message


# ``<routine ID>:<version ID>``: neither holds a colon, or the comma Teams joins ticked boxes with.
RoutineKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}:[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]


class RelayTurn(WireModel):
    """One Teams message; the relay sends the same body on every poll."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    text: Annotated[str, Field(min_length=1)]
    reference: RelayReference | None = None

    _chat = model_validator(mode="after")(_this_chat)


class RelayDecision(WireModel):
    """One Teams approval command (「允許 123456」 / 「拒絕 123456」); the relay sends the same body on every poll.

    Only an approval choice exists here: no rule text, question answer or Connect decision can be expressed."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    choice: Literal["allow_once", "deny"]
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    reference: RelayReference | None = None

    _chat = model_validator(mode="after")(_this_chat)


class RelayAnswer(WireModel):
    """One press on a question's button: ``pick`` a choice by its number, or ``other`` with what the owner typed in
    ``text`` (an unattended turn's card only). The question and its choices come from the notice, never from here."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    notice: Annotated[str, Field(pattern=QUESTION_KEY)]
    pick: Literal["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "other"]
    text: Annotated[str, Field(min_length=1, max_length=OTHER_CHARS)] | None = None
    reference: RelayReference | None = None

    _chat = model_validator(mode="after")(_this_chat)

    @model_validator(mode="after")
    def _typed_only_for_other(self):
        if (self.text is None) != (self.pick != "other"):
            raise ValueError("only an own reply carries text")
        return self


class RelayRoutineStop(WireModel):
    """One press on a 停用排程 card: the ticked routines, each the ``key`` the card listed (its ID and the version the
    owner saw)."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    routines: Annotated[tuple[RoutineKey, ...], Field(min_length=1, max_length=MAX_CARD_ROUTINES)]
    reference: RelayReference | None = None

    _chat = model_validator(mode="after")(_this_chat)


class RelayAck(WireModel):
    """The relay received a final reply that carried these request IDs; their records in this chat can go."""

    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    request_ids: Annotated[tuple[Annotated[str, Field(pattern=ID_PATTERN)], ...],
                           Field(min_length=1, max_length=PENDING_MAX + 1)]


class RelayReset(WireModel):
    """One Teams 「/foundry_new_preview」: this chat's next message opens a new FA conversation."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None


class RelayImageRead(WireModel):
    """One screenshot of the turn a Teams message started: the same ``activity_id`` and ``chat_id`` the relay sent.

    ``request_id``: a decision's reply names the turn it decided, not this message's, so the relay sends the ``request_id`` the reply gave and the read follows it (ADR-0021
    addendum); without it the turn is the one this message started."""

    activity_id: Annotated[str, Field(min_length=1, max_length=256)]
    chat_id: Annotated[str, Field(min_length=1, max_length=512)]
    user_oid: Annotated[str, Field(max_length=64)] | None = None
    version_id: ImageVersion
    request_id: Annotated[str, Field(pattern=ID_PATTERN)] | None = None


class RelayImage(WireModel):
    version_id: ImageVersion
    media_type: Literal["image/png"]
    byte_length: Annotated[int, Field(ge=1)]
    # Only on a decision's reply: the turn the image belongs to, which the relay sends back to
    # ``IMAGES_PATH``.
    request_id: Annotated[str, Field(pattern=ID_PATTERN)] | None = Field(
        default=None, exclude_if=lambda value: value is None)


class RelayImageContent(WireModel):
    version_id: ImageVersion
    media_type: Literal["image/png"]
    png_base64: EncodedImage


class RelayAckResult(WireModel):
    cleared: int


class RelayStep(WireModel):
    """One action as fields: the relay shows them, the same way in every message (its ``Step``)."""

    tool: str
    target: str
    arguments: dict[str, JsonValue]
    # The Azure resource the arguments name, when they do, and what the assistant wrote for the owner, when it did; an
    # older relay refuses either (``NotifyRelayClient.send``).
    subject: str | None = Field(default=None, exclude_if=lambda value: value is None)
    explanation: NativeHitlExplanation | None = Field(default=None, exclude_if=lambda value: value is None)
    # Only a routine proposal's, so never in a notice: its schedule in plain words, which the relay shows with its
    # instruction in place of the tool, the target and the arguments.
    schedule: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RelayApproval(WireModel):
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]
    summary: str
    # Never sent: the relay's model has no such field; the text that points at the buttons lists it instead.
    detail: str = Field("", exclude=True)
    # Only to a relay that shows it (``STEPS_HEADER``).
    step: RelayStep | None = Field(default=None, exclude_if=lambda value: value is None)


class RelayRoutine(WireModel):
    key: RoutineKey
    title: str


class RelayRoutines(WireModel):
    """What a 停用排程 card lists, and whether every box starts ticked (停用所有排程)."""

    ticked: bool
    items: Annotated[tuple[RelayRoutine, ...], Field(min_length=1, max_length=MAX_CARD_ROUTINES)]


class RelayQuestion(WireModel):
    """The question a reply asks, for a button per choice; ``notice`` is what a press names (``RelayAnswer``)."""

    notice: str
    choices: tuple[str, ...]
    # Only to a relay whose card says the question (``ONE_CARD_HEADER``): the question as asked, whether typing an answer
    # of one's own works, and all of it as a message, for when Teams takes no card.
    question: str | None = Field(default=None, exclude_if=lambda value: value is None)
    allow_freeform: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    text: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RelayReply(WireModel):
    state: Literal["done", "running", "needs_approval", "busy", "refused", "failed"]
    # "" only to a relay whose cards say the rest (``ONE_CARD_HEADER``).
    text: str
    # Request IDs whose reply this text carries and that this chat still records; the relay acknowledges them.
    confirm: tuple[str, ...] | None = Field(default=None, exclude_if=lambda value: value is None)
    # ADR-0009 §4 end: a final owner reply carries the Agent's pending notice only when Teams has a sentence for it
    # (``TEAMS_NOTICE_KINDS``; the sentence is also in ``text``, where ``_noticed`` says, which is all the relay
    # forwards); the route clears it after this reply is written. Switch, drift and veto notices stay for the
    # workbench (§8 補充).
    environment_notice: NativeEnvironmentNotice | None = Field(default=None, exclude_if=lambda value: value is None)
    # This poll took nothing (a ``_BeforeAdmission``), so the relay never counts it as running: no poll's answer proves
    # an earlier poll's send was not taken, so a message no poll confirmed ends unconfirmed. An older relay ignores it.
    not_dispatched: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    # What a pressed button card now is, so the relay can mark it: a decision's card (ADR-0020 §3), a question card's,
    # or a 停用排程 card's (``stopped``: every ticked routine is off; ``unstopped``: not all are, the text says which).
    # None means nothing was decided on a card (no card, retry, refused, ...) and the buttons stay usable; only a
    # 停用排程 card takes one press either way, and the relay marks it unconfirmed. An older relay ignores it.
    card: Literal["allowed", "denied", "handled", "expired", "answered", "stopped", "unstopped"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    # ``text`` only says what became of the pressed card, so the relay writes it on that card and sends no message. A
    # typed command has no card and an older relay ignores this: both still send ``text``.
    card_only: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    # What the pressed card says instead, when ``text`` has more to say than that. Only for ``ONE_CARD_HEADER``.
    card_text: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # Only for FA's own messages about the turn, never sent: why it failed (``failure_reason``), which ``text`` says too.
    reason: str | None = Field(default=None, exclude=True)
    # ``FA_TEAMS_RELAY_IMAGES``: only on a completed turn's reply or an approval decision's, in the turn's order; the relay fetches each
    # through IMAGES_PATH. ``workbench_url`` comes with them when configured. An older relay ignores both.
    images: Annotated[tuple[RelayImage, ...], Field(min_length=1, max_length=MAX_TURN_IMAGES)] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    workbench_url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # ``FA_TEAMS_RELAY_APPROVAL_BUTTONS``: only on a reply of this message's own turn, or of the turn that holds this
    # message (never a carried earlier one), the cards that turn waits for in ``text``'s order. To a relay that
    # acknowledges (a one-to-one chat, which shows the buttons) ``text`` then points at the cards and lists what each
    # would run (Neal 2026-12-14) unless the card's ``step`` says it; otherwise it keeps the command pairs.
    approvals: tuple[RelayApproval, ...] | None = Field(default=None, exclude_if=lambda value: value is None)
    # Only on a 停用排程 or 停用所有排程 reply. An older relay ignores it and shows ``text``, which names the workbench.
    routines: RelayRoutines | None = Field(default=None, exclude_if=lambda value: value is None)
    # Only on a reply of the owner's own turn, or of the turn this message waits for, that asks with choices, where
    # typing answers it too (not for another conversation's turn: ``_ahead``). ``text`` is whole without it, unless the
    # relay's card says the question
    # (``ONE_CARD_HEADER``). An older relay ignores this.
    question: RelayQuestion | None = Field(default=None, exclude_if=lambda value: value is None)
    # Only on a running reply, for a relay that sends it at once (``AHEAD_HEADER``): what another conversation's turn,
    # which this message waits behind, waits for the owner to do, as a reply of its own.
    ahead: "RelayReply | None" = Field(default=None, exclude_if=lambda value: value is None)


HANDLED = RelayReply(state="failed", text=TEXT["handled"], card="handled", card_only=True)
# No card state: the old card keeps its buttons, and every press gets the same words.
SUGGESTION_RETIRED = RelayReply(state="failed", text=TEXT["suggestion_retired"])
EXPIRED = RelayReply(state="failed", text=TEXT["expired"], card="expired", card_only=True)
CLOSED = EXPIRED.model_copy(update={"text": TEXT["closed"]})
ANSWERED = RelayReply(state="done", text=TEXT["answered"], card="answered", card_only=True)


def teams_relay_agents(environ) -> dict[str, str] | None:
    """None when off; otherwise the strict relay oid -> agent_id map (fails startup when malformed)."""
    enabled = environ.get(ENABLED_ENV, "")
    if enabled in {"", "0"}:
        return None
    if enabled != "1":
        raise ValueError(ENABLED_ENV + " must be absent, 0 or 1")
    try:
        agents = json.loads(environ[AGENTS_ENV])
    except (KeyError, ValueError):
        raise ValueError(AGENTS_ENV + " must be a JSON object of relay oid to agent_id") from None
    if not isinstance(agents, dict) or not agents or not all(
            isinstance(oid, str) and str(UUID(oid)) == oid and isinstance(agent, str)
            and _IDENTIFIER.fullmatch(agent) for oid, agent in agents.items()):
        raise ValueError(AGENTS_ENV + " needs canonical relay oids, each mapped to an agent_id")
    return agents


def _id(prefix, *parts):
    """``tr-``/``tc-``/``tp-`` + 40 hex: 43 characters, inside ``models.ID_PATTERN``."""
    return prefix + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:40]


def _partition(scope):
    return CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id)


def follow_chat(chat, conversation_id, now, *, keep_other=False):
    """Point ``chat``'s typed messages at ``conversation_id`` for FOLLOW_SECONDS from ``now``: a Responses lane
    conversation (the only lane a Teams message runs on) of a turn this call just started or answered, so a later poll
    never points it back after a reset or a newer alert. ``keep_other``: a pointer at another conversation stays. A
    failed write never changes the caller's reply."""
    try:
        chat.follow(conversation_id, int(now) + FOLLOW_SECONDS, keep_other=keep_other)
    except Problem as error:
        log.warning("FA_TEAMS_CHAT_FOLLOW_SKIPPED code=%s", error.body["error"]["code"])


def _pending(records, scope, relay_oid, agent_id, clock):
    """The owner's late replies for this relay: ``tp-`` + relay, Agent and owner, never another owner's or Team's."""
    return Pending(records, scope, agent_id, _id("tp-", relay_oid, agent_id, scope.human_oid), clock)


def _recorded(pending):
    """The request IDs this owner's relay records. An unreadable record only means that a code matches by conversation
    and that the first repeat of a workbench choice leaves an ended turn's reply to a later message."""
    try:
        return frozenset(entry["rid"] for entry in pending.entries())
    except Problem as error:
        log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
        return frozenset()


def _instruction(rid, conversation_id, text):
    """The Hosted turn of a Teams message or card press; 422 when its text is not one bounded text turn."""
    try:
        return InstructionSubmit(request_id=rid, content=text, conversation_id=conversation_id)
    except ValidationError:
        raise Problem(422, "NATIVE_REQUEST_INVALID", "the Teams message is not one bounded text turn") from None


def _said(answer):
    """The line that tells the owner ``answer`` was sent."""
    quote = answer if len(answer) <= TYPED_QUOTE_CHARS else answer[:TYPED_QUOTE_CHARS - 1] + "…"
    return TEXT["typed_answer"].format(answer=quote)


def _on_card(name, answer):
    """TEXT ``name`` for the pressed card: ``answer`` on one line, as the relay shows what it did not word itself."""
    return TEXT[name].format(answer=preview(visible(" ".join(answer.split()))))


def detached_reply(hitl, choice):
    """What the card of a detached step says once ``choice`` is saved."""
    executor = getattr(hitl, "detached_executor", None)
    text = ("denied" if choice == "deny" else "detached_allowed_unrun" if executor is None else
            "detached_allowed" if executor.results() is not None else "detached_allowed_workbench")
    return RelayReply(state="done", text=TEXT[text], card_only=True, card="denied" if choice == "deny" else "allowed")


def _decision_id(pid, command, revision, etag):
    """One decision ID per Teams message and rules version: polls repeat it, a rules change or a message typed again
    makes a new one."""
    return _id("td-", pid, command.chat_id, command.activity_id, command.choice, str(revision), etag or "")


def visible(value):
    """The relay's escaping: control, format and line/paragraph separator characters written as ``\\uXXXX`` (each
    grows to six characters)."""
    return "".join(f"\\u{ord(char):04x}" if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} else char
                   for char in value)


def shown_arguments(card):
    """The arguments as canonical JSON (``canonical_bytes``): the exact material the card's digest binds."""
    return json.dumps(card.arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def shown_target(action):
    """Where ``action`` acts, as the owner knows it: a shell or desktop call's own target is a folder the platform fills
    in (``NativeHitlRuntime._action``), always on the assistant's computer."""
    return "助理的電腦" if action.category in {"shell", "desktop"} else action.target


def relay_step(command, shape=RelayStep, **fields):
    """The saved card ``command`` as the fields the relay shows; ``shape``: a ``RelayStep`` with ``fields`` of its own."""
    action = command.action
    subject = arm_resource_hint(action.arguments.get("request"), "{name}（{group}）")
    return shape(tool=action.tool, target=shown_target(action), arguments=action.arguments,
                 explanation=command.explanation, subject=subject if 0 < len(subject) <= 2048 else None,
                 schedule=_routine_when(action.arguments) if action.category == "routine" else None, **fields)


# What the assistant wrote for the owner about its action, as the relay words it (its ``NOTICE_*`` and ``step_why``).
NOTICE_PURPOSE = "目的："
NOTICE_REASON = "原因："
NOTICE_UNSAID = "助理沒有寫這個動作的目的和原因。"


def why_lines(explanation):
    """Why the assistant wants an action, in its own words, or that it wrote none."""
    if explanation is None:
        return [NOTICE_UNSAID]
    purpose, reason = (visible(" ".join(text.split())) for text in (explanation.purpose, explanation.reason))
    return [NOTICE_PURPOSE + purpose, NOTICE_REASON + reason]


# The cards' details of one reply together stay within this many UTF-16 bytes, so with the rest of its text the reply
# stays within ``REPLY_UTF16_BYTES``; a card past what is left leaves its arguments to the workbench.
DETAILS_UTF16_BYTES = 16_000


def _routine_schedule(arguments):
    """A routine card's draft schedule in plain words, as the workbench card says it (index.html ``routineWhen``)."""
    every, at = arguments.get("every_minutes"), arguments.get("local_time")
    return (f"全天每 {every} 分鐘，從 {at} 起算" if every else f"每天 {at}") + f"（{arguments.get('time_zone')}）執行"


def _routine_when(arguments):
    """``_routine_schedule`` with the owner's name for the usual zone."""
    return _routine_schedule(arguments).replace("（Asia/Taipei）", "（台北時間）")


def _routine_line(definition, room=ROUTINE_CHARS):
    """A routine in one line: its schedule and at most ``room`` characters of its instruction. A longer one shows its
    start and its end, because checks often differ only in what they name last."""
    # Cut after ``visible``, so hidden characters written out cannot make it longer.
    words = visible(" ".join(definition.content.split()))
    if len(words) > room:
        tail = room * 3 // 8
        words = words[:room - tail - 1] + "…" + words[-tail:]
    return f"{_routine_when(definition.schedule.model_dump())}：{words}"


def _routine_titles(definitions):
    """One checkbox title each. Routines whose lines are the same also say when each was approved, so the owner can tell
    their boxes apart."""
    lines = [_routine_line(item) for item in definitions]
    return [line if lines.count(line) == 1 else
            f"{line}（台北時間 {item.approved_at.astimezone(TAIPEI):%m-%d %H:%M:%S} 批准）"
            for item, line in zip(definitions, lines)]


def _routine_card(active, ticked):
    """The reply that lists ``active`` routines for the relay's card, at most MAX_CARD_ROUTINES of them: by time of day,
    then the interval ones."""
    if not active:
        return RelayReply(state="done", text=TEXT["routine_none"])
    active = sorted(active, key=lambda item: (item.schedule.every_minutes or 0, item.schedule.local_time))
    shown = active[:MAX_CARD_ROUTINES]
    more = len(active) - len(shown)
    text = TEXT["routine_pick" if not ticked else "routine_pick_first" if more else "routine_pick_all"].format(
        count=len(active), shown=len(shown))
    return RelayReply(
        state="done", text=text + ("\n\n" + TEXT["routine_more"].format(more=more) if more else ""),
        routines=RelayRoutines(ticked=ticked, items=tuple(
            RelayRoutine(key=f"{item.routine_id}:{item.request_id}", title=title)
            for item, title in zip(shown, _routine_titles(shown)))))


def _current_routine(service, owner, agent_id, routine_id):
    """The routine's current definition; a read that keeps meeting other writes is left to the relay's next poll."""
    for _ in range(CAS_ATTEMPTS):
        try:
            return service.read(owner, agent_id, routine_id).definition
        except Problem as error:
            if error.body["error"]["code"] != "BEHAVIOR_CONFLICT":
                raise
    raise _routines_unconfirmed()


def _routines_unconfirmed():
    return Problem(503, "NATIVE_ROUTINE_UNCONFIRMED", "the routines kept changing; send the same request again")


def _unlinked(text):
    """``text`` for a Markdown reply: a zero-width space, as in the relay's ``routines_card``, keeps what the assistant
    wrote from becoming a link or a tag, which would show the owner its words and hide where it goes."""
    return text.replace("](", "]\u200b(").replace("<", "<\u200b")


def _detail(command, brief=False):
    """What the owner approves, as the card notice shows it (ADR-0020 §3 「看得見」), escaped the same way. A blank line
    between the fields: a reply is Markdown, and Teams joins lines that only a single newline separates (dev 2026-12-15).
    ``brief``: without the arguments (a routine's content), said to be left out."""
    action = command.action
    if action.category == "routine":
        shown = {"排程": _routine_schedule(action.arguments), "內容": action.arguments.get("content", "")}
    else:
        shown = {"工具": action.tool, "目標": shown_target(action), "參數": shown_arguments(action)}
    lines = [*why_lines(command.explanation), *(f"{label}：{visible(value)}" for label, value in shown.items())]
    return _unlinked("\n\n".join(
        [*lines[:-1], TEXT["detail_brief"].format(label=[*shown][-1])] if brief else lines))


def _summary(pending):
    action = pending.command.action
    if action.category == "routine":
        # A group chat shows no detail, so the summary itself names the schedule and what it runs.
        # Model-drafted: whitespace collapsed and other unprintable characters (bidi, format) dropped.
        content = "".join(c for c in " ".join(str(action.arguments.get("content", "")).split()) if c.isprintable())
        return f"（排程：{_routine_schedule(action.arguments)}：{content[:120]}{'…' if len(content) > 120 else ''}）"
    tool = " ".join(str(action.tool).split())[:60]
    arguments = getattr(action, "arguments", None)
    request = arguments.get("request") if isinstance(arguments, dict) else None
    hint = " ".join(arm_resource_hint(request).split())[:120]
    body = "，".join(part for part in (tool, hint) if part)
    return "（" + body + "）" if body else ""


class TeamsRelay:
    def __init__(self, composition, agents, records, hitl=None, clock=time.time, notify=None, card_notice=False,
                 result_notice=False, workbench=None, images=False, approval_buttons=False, follow=False,
                 followable=lambda chat, conversation_id: True, proposals=None):
        self.composition, self.agents, self.records, self.hitl = composition, agents, records, hitl
        # The HITL routes' RoutineProposalDecisions: their service saves an allowed card's routine through it.
        self.proposals = proposals
        self.clock, self.notify, self.card_notice = clock, notify or {}, card_notice
        self.result_notice, self.workbench, self.images = result_notice, workbench, images
        # Whether a flow that writes the chat's follow pointer is on (``follow_chat``); off, it is never read.
        self.approval_buttons, self.follow = approval_buttons, follow
        # Whether a chat may continue that conversation of another: not when other people read only one of the two.
        self.followable = followable

    def _reach(self, scope, relay_oid, agent_id, reference):
        """After the owner check: keep the owner's personal-chat address for the Agent's registered notify relay only.
        True when the row holds this message's address, so a result can be sent here unprompted. A failed write never
        changes this message's reply; the next message writes it again."""
        relay = self.notify.get(agent_id)
        if reference is None or relay is None or relay.relay_oid != relay_oid:
            return False
        reach = TeamsReach(self.records, CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id), agent_id,
                           reach_key(relay_oid, agent_id, scope.human_oid))
        try:
            reach.remember(reference, int(self.clock()))
        except Problem as error:
            log.warning("FA_TEAMS_REACH_SKIPPED code=%s", error.body["error"]["code"])
            return False
        return True

    def _scope(self, agent_id):
        """The Agent's scope, or None when it was retired: the relay then answers in words, not with a raw 410."""
        try:
            return resolve_agent_scope(self.composition.runtime.store, self.composition.config, agent_id)
        except Problem as error:
            if error.body["error"]["code"] != "AGENT_RETIRED":
                raise
            return None

    def turn(self, relay_oid, turn: RelayTurn, *, catch_up=False, time_zone=None, steps=False,
             one_card=False, ahead=False, note="") -> RelayReply:
        """``note``: what the assistant is told beside the message; never read as a command or an answer."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if turn.user_oid is None or turn.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        self._reach(scope, relay_oid, agent_id, turn.reference)
        stop = _STOP_ROUTINE.fullmatch(turn.text.strip()) if catch_up else None
        if stop is not None:
            return self._stop_routine(scope, agent_id, stop["code"], ticked=stop["all"] is not None)
        # The accepted trust edge: the allowlisted relay vouches for the platform oid, which equals the Team owner.
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read", "submit"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        chat = Chat(self.records, scope, agent_id, relay_oid, turn.chat_id)
        rid = _id(RELAY_PREFIX, relay_oid, turn.chat_id, turn.activity_id)
        pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
        submitted = False
        try:
            original, _ = self._read(gateway, owner, rid)
        except Problem as error:
            # NATIVE_SESSION_CHANGED: the selected version has no session yet, so nothing was read. The submit of the
            # same deterministic RID answers it (503 not_dispatched: the relay polls and sends it again).
            if error.body["error"]["code"] not in {"NATIVE_RID_MISSING", "NATIVE_SESSION_CHANGED"}:
                raise
            if self.card_notice and catch_up:
                # Only a one-to-one chat (``catch_up``) gets question cards; a typed answer is never sent as a turn.
                typed = self._typed_answer(gateway, owner, scope, agent_id, relay_oid, chat, rid, turn.text, steps,
                                           one_card)
                if typed is not None:
                    return typed
            followed = self._followed(chat, catch_up)
            conversation_id = followed or chat.conversation_id()
            previous = self._claim(gateway, owner, chat, rid, conversation_id)
            if previous is _WAIT:
                return RelayReply(state="running", text=TEXT["running"], not_dispatched=True)
            slotted = previous is not None and (previous.status in {"started", "completed"} or (
                previous.status == "accepted" and previous.dispatch is not None
                and previous.dispatch.inflight_request_id == previous.request_id))
            if conversation_id is None and slotted and previous.command.conversation_id is None:
                # The chat's first message is admitted but has not written TeamsChat yet: its conversation, not a new one.
                # The row is written here too, since this message's later polls no longer read that receipt.
                conversation_id = previous.conversation_id
                chat.remember(conversation_id)
            held, holder = self._held(gateway, owner, conversation_id, chat, pending, rid, catch_up, steps, one_card)
            if held is not None and held.state == "running":
                return held
            if held is not None:
                # A final reply like any other: it carries earlier replies, their approval codes and a notice. The
                # owner sends again later, so this unsent message no longer holds the next one.
                self._release(chat, rid)
                held = self._settle(gateway, owner, pending, rid, held, None, True, catch_up=catch_up, skip=holder)
                return self._noticed(gateway, agent_id, held, before=True)
            try:
                original, submitted = self._submit(gateway, owner, rid, conversation_id, turn.text + note, time_zone)
            except Problem as error:
                if error.status < 500:
                    # Refused before admission, never sent again: the next message need not wait for it.
                    self._release(chat, rid)
                raise
            if original is None:
                # Nothing taken now; "running" keeps the relay resending this RID. Neither code proves no earlier poll's
                # send was taken (NATIVE_RID_MISSING "does not prove nonacceptance"; a moved session hides the RID), so
                # Teams never says to resend here (rule 7).
                return RelayReply(state="running", text=TEXT["running"], not_dispatched=True)
            if followed is not None and submitted and original.status != "busy_refused":
                follow_chat(chat, followed, self.clock(), keep_other=True)
        else:
            if original.command.content != turn.text + note:
                raise Problem(409, "NATIVE_RID_CONFLICT", "the Teams message differs from its original turn")
            if original.status == "accepted":
                # A Responses POST that the first attempt could not confirm is sent again with the same RID.
                original, _ = reconcile(gateway, owner, original.command)
        if original.command.conversation_id is None and original.status != "busy_refused":
            # A later poll repairs a crash between admission and this write (the receipt keeps the CID it opened), but
            # only in a chat never reset: after /foundry_new_preview it would bind the new conversation to this one.
            if submitted:
                chat.remember(original.conversation_id)
            else:
                chat.repair(original.conversation_id)
        reply = self._with_images(gateway, owner, original,
                                  self._reply(gateway, owner, original, chat, catch_up, steps, one_card))
        reply = self._settle(gateway, owner, pending, rid, reply, rid, original.status in TERMINAL, catch_up=catch_up)
        if catch_up and reply.state == "running":
            reply = self._queued(gateway, owner, original, reply, chat, pending, rid,
                                 steps=steps, one_card=one_card, shows=ahead)
        return self._noticed(gateway, agent_id, reply)

    def _routine_service(self, scope, *actions):
        """The routine service and the owner it acts for."""
        from .native_routines import NativeRoutineService

        return NativeRoutineService(self.composition, enabled=configured_native_turns()), BehaviorPrincipal(
            str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None, frozenset(actions))

    def _stop_routine(self, scope, agent_id, code, *, ticked=False):
        """The owner's 停用排程: the active routines for a card (``ticked``: 停用所有排程), or the one ``code`` names
        disabled."""
        service, owner = self._routine_service(scope, "read", *(() if code is None else ("approve",)))
        for _ in range(CAS_ATTEMPTS):
            try:
                routines, after = [], None
                while True:
                    page = service.list(owner, agent_id, after)
                    routines += [view.definition for view in page.definitions if view.definition.kind == "routine"]
                    after = page.next_after
                    if after is None:
                        break
                break
            except Problem as error:
                if error.status >= 500:
                    raise
                reason = error.body["error"]["code"]
                if reason == "BEHAVIOR_CONFLICT":
                    continue
                log.warning("FA_TEAMS_RELAY_ROUTINE_UNREAD code=%s", reason)
                return RelayReply(state="failed", text=TEXT["routine_unread"])
        else:
            raise _routines_unconfirmed()
        if code is None:
            return _routine_card([item for item in routines if item.enabled], ticked)
        found = [item for item in routines if approval_code(item.routine_id) == code]
        if len(found) != 1:
            return RelayReply(state="failed", text=TEXT["duplicate" if found else "routine_unknown"])
        if self._disable(service, owner, agent_id, found[0], found[0].request_id) is not None:
            return RelayReply(state="failed", text=TEXT["routine_unstopped"])
        return RelayReply(state="done", text=TEXT["routine_stopped"].format(routine=_routine_line(found[0])))

    @staticmethod
    def _disable(service, owner, agent_id, current, version_id):
        """None once the routine ``current`` (as read) is off, else the code that says why it stays on. A resend finds
        it already off and writes nothing. The control store has one guard row, so any other write beside this one is a
        conflict: read again and answer what is read; a version other than ``version_id``, which the owner did not see,
        stays on (``NATIVE_ROUTINE_CHANGED``)."""
        for _ in range(CAS_ATTEMPTS):
            if not current.enabled:
                return None
            reason = "NATIVE_ROUTINE_CHANGED"
            if current.request_id == version_id:
                try:
                    service.publish(owner, agent_id, routine_disable_change(current))
                    log.warning("FA_TEAMS_RELAY_ROUTINE_STOPPED agent_id=%s", agent_id)
                    return None
                except Problem as error:
                    # A 5xx may have been written: the relay polls again and reads the routine first.
                    if error.status >= 500:
                        raise
                    reason = error.body["error"]["code"]
                if reason in {"BEHAVIOR_CONFLICT", "NATIVE_ROUTINE_CHANGED"}:
                    try:
                        current = _current_routine(service, owner, agent_id, current.routine_id)
                        continue
                    except Problem as error:
                        if error.status >= 500:
                            raise
                        reason = error.body["error"]["code"]
            log.warning("FA_TEAMS_RELAY_ROUTINE_UNSTOPPED code=%s", reason)
            return reason
        # Nothing read says how it ended, so claim nothing: the relay polls the same message again.
        raise _routines_unconfirmed()

    def stop_routines(self, relay_oid, command: RelayRoutineStop) -> RelayReply:
        """A press on a 停用排程 card: each ticked routine disabled at the version the card listed, one write each. A
        press sent again finds them off and says the same; one changed or enabled again since stays on. The reply names
        each, first those still on: only they need the owner. When none could be read, it names no ``card``. Never
        reaches the model."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if command.user_oid is None or command.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        self._reach(scope, relay_oid, agent_id, command.reference)
        service, owner = self._routine_service(scope, "read", "approve")
        # Longer than on the card: what tells look-alikes apart there, the time of approval, is gone once one is off (a
        # disabled version's is when it was disabled).
        room = min(STOPPED_ROUTINE_CHARS, STOPPED_CHARS // len(command.routines))
        stopped, changed, unstopped, unread = [], [], [], 0
        for routine_id, version_id in dict.fromkeys(tuple(key.split(":")) for key in command.routines):
            try:
                current = _current_routine(service, owner, agent_id, routine_id)
                if current.kind != "routine":
                    raise Problem(422, "TEAMS_ROUTINE_INVALID", "the press names something other than a routine")
            except Problem as error:
                if error.status >= 500:
                    raise
                log.warning("FA_TEAMS_RELAY_ROUTINE_UNREAD code=%s", error.body["error"]["code"])
                unread += 1
                unstopped.append("- " + TEXT["routine_unnamed"])
                continue
            reason = self._disable(service, owner, agent_id, current, version_id)
            (stopped if reason is None else changed if reason == "NATIVE_ROUTINE_CHANGED" else unstopped).append(
                f"- {_routine_line(current, room)}")
        if unread == len(stopped) + len(changed) + len(unstopped):
            return RelayReply(state="failed", text=TEXT["routine_unread"])
        parts = [TEXT[name].format(count=len(lines), routines="\n".join(lines)) for name, lines in (
            ("routines_changed", changed), ("routines_unstopped", unstopped), ("routines_stopped", stopped)) if lines]
        kept = changed or unstopped
        return RelayReply(state="failed" if kept else "done", text="\n\n".join(parts),
                          card="unstopped" if kept else "stopped")

    def answer(self, relay_oid, command: RelayAnswer, *, steps=False, one_card=False) -> RelayReply:
        """A press on a question's button: the owner's answer, written once and only while the notice this relay sent
        still takes one (``answer_by``, and its turn has not closed), so a late press is told 已過期 rather than dropped
        after the turn stopped waiting. A repeat of the same press is the same answer; any other press is told the
        answer already saved. Never reaches the model, never approves anything. No one else sends the result of the
        owner's own turn (``interactive``), so this press's polls carry it, as a typed answer's do. ``one_card``: the
        pressed card says which answer was sent."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if command.user_oid is None or command.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        self._reach(scope, relay_oid, agent_id, command.reference)
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read", "submit"}))
        notice, view = self._question(owner, scope, agent_id, relay_oid, command.notice)
        if notice is None:
            return RelayReply(state="failed", text=TEXT["question_gone"])
        asked = view.question.command.question
        freeform = command.pick == "other"
        if freeform and (not asked.allow_freeform or not command.text.strip()) or not freeform and int(
                command.pick) > len(asked.choices):
            raise Problem(422, "TEAMS_ANSWER_INVALID", "the press names no choice or permitted reply of this question")
        text = command.text.strip() if freeform else asked.choices[int(command.pick) - 1]
        chat = Chat(self.records, scope, agent_id, relay_oid, command.chat_id)
        own = view.question.command.wait == "interactive"
        key = _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id)
        # With ``key`` each press has an answer ID of its own, so only one gets the turn's reply: the press that
        # answered, or the first to repeat the workbench's answer (``mine``).
        rid = _id("ta-", notice.question_id, command.pick, text, *([key] if own else []))
        gateway = NativeTurnGateway(
            self.composition.for_agent(agent_id), enabled=configured_native_turns()) if own else None

        def mine(saved):
            return own and saved.answer == text and self._takes_over(
                gateway, owner, chat, _recorded(_pending(self.records, scope, relay_oid, agent_id, self.clock)), rid,
                saved, asked.call.request_id, notice.question_id)

        reply = self._answer(owner, chat, notice, view, rid, text, freeform, mine)
        if reply != ANSWERED:
            return reply
        if view.question.command.wait == "detached":  # ``ask_owner``: no turn goes on with it by itself
            return reply.model_copy(update={"text": _on_card("answered_card", text) if one_card else _said(text)})
        if not own:
            return reply.model_copy(update={"text": _on_card("answered_card_going_on", text)}) if one_card else reply
        return self._asker(gateway, owner, scope, agent_id, relay_oid, chat, key, asked.call.request_id,
                           "" if one_card else _said(text), steps, one_card).model_copy(update={
                               "card": "answered", "card_text": _on_card("answered_card", text) if one_card else None})

    def _takes_over(self, gateway, owner, chat, recorded, own, saved, turn, item):
        """Whether Teams message ``own`` gets what ``turn`` does next although ``saved``, the choice it repeats on
        ``item`` (a card or a question), was made in the workbench: it is the first here to do so (``Chat.take``), while
        Teams has not got that turn's reply, which is still to come or ``recorded``."""
        def owed():
            if turn in recorded:
                return True
            try:
                return self._read(gateway, owner, turn)[0].status not in TERMINAL
            except Problem as error:
                if error.status >= 500:
                    raise
                return False  # no turn to follow is readable here

        return not saved.request_id.startswith(("td-", "ta-")) and chat.take(item, own, owed)

    def _question(self, owner, scope, agent_id, relay_oid, key):
        """The question notice ``key`` this relay sent for ``agent_id`` and its question's readback, or Nones."""
        from .native_question_notice import read_notice  # it imports CHAT_PARTITION from this module

        notice, _ = read_notice(self.records, _partition(scope), key)
        if (self.hitl is None or notice is None or notice.state != "sent"
                or (notice.agent_id, notice.relay_oid) != (agent_id, relay_oid)):
            return None, None
        return notice, self.hitl.read_question(owner, notice.question_id)

    def _typed_answer(self, gateway, owner, scope, agent_id, relay_oid, chat, rid, text, steps, one_card):
        """The final reply when this message (``rid``) answers the question waiting in this chat, else None: the
        message is then sent as usual. Its answer's ID adds ``rid``, so this message's polls all get the same reply,
        while a later message, or one after a press, finds the question 已處理過 and is sent. Its first match binds it
        to that question (``Chat.bind``), so a later poll never answers a question asked since."""
        from .native_question_notice import question_notice_key  # it imports CHAT_PARTITION from this module

        words = text.strip()
        if not words or words.startswith("/"):
            return None
        try:
            bound = chat.bound(rid)
            if bound is None:
                key, until, _ = chat.asked()
                # Past ``answer_by`` the answer reads EXPIRED anyway.
                if key is None or self.clock() >= until + LEASE_SECONDS:
                    return None
                # Decided on a message's first poll: one an earlier poll sent on as usual (it is the chat's newest)
                # never answers a card sent since. A message that answered wrote no ``tq-``, so its polls still answer.
                if chat.latest()[0] == rid:
                    return None
            else:
                key = question_notice_key(bound)
            notice, view = self._question(owner, scope, agent_id, relay_oid, key)
            picked = None if notice is None else _typed_pick(view.question.command.question, words, one_card)
            if picked is None:
                return None
            if bound is None and chat.bind(rid, notice.question_id) != notice.question_id:
                # Another poll of this message bound it first: only that question may take it.
                return self._typed_answer(gateway, owner, scope, agent_id, relay_oid, chat, rid, text, steps, one_card)
        except Problem as error:
            # A 5xx is polled again rather than sending a message that may be this card's answer.
            code = error.body["error"]["code"]
            if error.status >= 500 and not code.endswith("_INVALID"):
                raise
            log.warning("FA_TEAMS_TYPED_ANSWER_SKIPPED code=%s", code)
            return None
        pick, answer = picked
        reply = self._answer(owner, chat, notice, view, _id("ta-", notice.question_id, pick, answer, rid), answer,
                             pick == "other")
        if reply.card in {"handled", "expired"}:
            return None
        if reply != ANSWERED:
            return reply
        said = _said(answer)
        if view.question.command.wait == "interactive":
            # No one else sends an interactive turn's result here: this message's polls carry it, as a decision's do.
            return self._asker(gateway, owner, scope, agent_id, relay_oid, chat, rid,
                               view.question.command.question.call.request_id, said, steps, one_card)
        return RelayReply(state="done", text=said)

    def _asker(self, gateway, owner, scope, agent_id, relay_oid, chat, key, request_id, said, steps, one_card):
        """The reply of the turn ``request_id`` whose question message or press ``key`` answered, as ``_decided`` gives
        an interactive card's: its result once it ended, else the running text or what it waits for next; each led
        by ``said`` ("" when the pressed card says it), before catch-up composes it, so its size counts."""
        def lead(reply):
            return reply.model_copy(update={"text": _paragraphs(said, reply.text)})

        original, _ = self._read(gateway, owner, request_id)
        pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
        reply = lead(self._reply(gateway, owner, original, chat, True, steps, one_card))
        reply = self._with_images(gateway, owner, original, reply, named=True)
        settled = self._settle(gateway, owner, pending, key, reply, original.request_id, original.status in TERMINAL,
                               catch_up=True, first=True)
        # A recorded running turn's text is replaced by the catch-up promise, which drops ``said``.
        return lead(settled) if settled.text == TEXT["running_catch_up"] else settled

    def _answer(self, owner, chat, notice, view, rid, text, freeform, mine=lambda saved: False):
        """Write ``text`` as the owner's answer ``rid`` to ``notice``'s question while it still takes one: ANSWERED
        (also when ``rid`` is the answer already saved, or ``mine`` says that one is this message's to follow), HANDLED
        with the answer that was, EXPIRED, or a retry when another write won."""
        asked = view.question.command.question
        for attempt in range(2):
            if view.answer is not None:
                return ANSWERED if view.answer.request_id == rid or mine(view.answer) else HANDLED.model_copy(update={
                    "text": _on_card("answered_before", view.answer.answer)})
            detached = view.question.command.wait == "detached"
            if detached and view.turn_closed:
                return EXPIRED.model_copy(update={"text": TEXT["question_moved_on"]})
            if view.observed_at >= notice.answer_by or view.expired or view.turn_closed:
                return EXPIRED
            if attempt:
                # Another write won the same commit and nothing was saved: the owner presses again.
                return RelayReply(state="failed", text=TEXT["retry"])
            try:
                self.hitl.submit(owner, NativeHitlAnswer(
                    request_id=rid, question_id=notice.question_id, question_digest=view.reference.question_digest,
                    answer=text, was_freeform=freeform))
                if self.follow and not detached:
                    # The turn goes on in its own conversation: what the owner types next continues there too.
                    self._follow_turn(owner, notice.agent_id, chat, asked.call.request_id)
                return ANSWERED
            except Problem as error:
                code = error.body["error"]["code"]
                if not code.startswith("NATIVE_HITL_") and not (error.status == 412 and code == "BEHAVIOR_CONFLICT"):
                    raise
            view = self.hitl.read_question(owner, notice.question_id)

    def _with_images(self, gateway, owner, original, reply, *, named=False):
        """``reply`` naming the screenshots ``original`` delivered. Their read never changes the text reply: without
        it Teams gets the text alone, as a relay without image support does, and the workbench still has them.

        ``named``: ``reply`` answers an approval decision, whose turn is not the one this message
        started, so each image names the turn it belongs to (``request_id``) for ``image``."""
        if not self.images or original.status != "completed" or named and reply.state != "done":
            return reply
        try:
            listing, _ = gateway.read(owner, NativeImagesRead(
                conversation_id=original.conversation_id, request_id=original.request_id))
        except Problem as error:
            log.warning("FA_TEAMS_RELAY_IMAGES_SKIPPED code=%s", error.body["error"]["code"])
            return reply
        if not listing.entries:
            return reply
        images = tuple(RelayImage(version_id=entry.version_id, media_type=entry.media_type,
                                  byte_length=entry.byte_length, request_id=original.request_id if named else None)
                       for entry in listing.entries)
        return reply.model_copy(update={"images": images, "workbench_url": self.workbench})

    def image(self, relay_oid, command: RelayImageRead) -> RelayImageContent:
        """One screenshot of a completed turn. Without ``request_id`` it is the turn this relay's message started in
        this chat: the RID comes from the caller's own oid and the chat it names, so a relay reads only its own
        messages' turns. With ``request_id`` (an approval decision's reply) the RID comes from
        the body: any completed turn of this Agent, for its owner only (ADR-0021 addendum)."""
        agent_id = self.agents[relay_oid]
        scope = resolve_agent_scope(self.composition.runtime.store, self.composition.config, agent_id)
        if command.user_oid is None or command.user_oid != scope.human_oid:
            raise Problem(403, "TEAMS_RELAY_NOT_OWNER", "only the owner's chat screenshots can be read")
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        rid = _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id) if command.request_id is None else (
            command.request_id)
        original, _ = self._read(gateway, owner, rid)
        if original.agent_id != agent_id:
            # The gateway already reads only this Agent's records; checked again because the RID now comes from the body.
            raise Problem(404, "NATIVE_RID_MISSING", "no such original turn")
        if original.status != "completed":
            raise Problem(409, "TEAMS_RELAY_IMAGE_NOT_READY", "the turn has not completed")
        content, _ = gateway.read(owner, NativeImageRead(
            conversation_id=original.conversation_id, request_id=rid, version_id=command.version_id))
        return RelayImageContent(version_id=content.entry.version_id, media_type=content.entry.media_type,
                                 png_base64=content.png_base64)

    def result(self, relay_oid, chat_id, user_oid, request_id):
        """What the completed turn ``request_id`` of this chat's conversation answered, for people other than the
        owner: without the earlier replies, approvals and notices a reply adds for the owner. None when it is no such
        turn."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None or user_oid != scope.human_oid:
            return None
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        try:
            original, _ = self._read(gateway, owner, request_id)
        except Problem as error:
            if error.body["error"]["code"] not in {"NATIVE_RID_MISSING", "NATIVE_SESSION_CHANGED"}:
                raise
            return None
        chat = Chat(self.records, scope, agent_id, relay_oid, chat_id)
        if original.status != "completed" or original.conversation_id != chat.conversation_id():
            return None
        reply = ended_reply(gateway, owner, original)
        return reply.text if reply.state == "done" else None

    @staticmethod
    def _read(gateway, owner, rid):
        """The original receipt. A read that lost its CAS race (412, which the API marks ``automatic_retry``; its RID-keyed
        usage entry) is read again with the same RID: the next read finds the winner's commit. A 409 is a real conflict,
        and other errors are not retried here (the relay polls a 5xx again itself)."""
        for attempt in range(CAS_ATTEMPTS):
            try:
                return gateway.read(owner, NativeRead(request_id=rid))
            except Problem as error:
                if error.status != 412 or error.body["error"]["code"] != "BEHAVIOR_CONFLICT" or attempt == CAS_ATTEMPTS - 1:
                    raise

    @staticmethod
    def _noticed(gateway, agent_id, reply, *, before=False):
        """ADR-0009 §4 end: only a final reply (the one Teams shows) carries the pending notice, read from the binding
        row here, on the read path too; a running poll's text is never shown, so it carries nothing. Only
        ``TEAMS_NOTICE_KINDS`` have a Teams sentence; the rest stay pending for the workbench (§8 補充). ``before``: it
        goes above a held message's reply, which speaks of the card right below it."""
        if reply.state in {"running", "refused"}:
            return reply
        notice = gateway.owner_notice(agent_id)
        sentence = None if notice is None else notice_text(notice)
        if sentence is None:
            return reply
        text = _paragraphs(sentence, reply.text) if before else _paragraphs(reply.text, sentence)
        return reply.model_copy(update={"text": text, "environment_notice": notice})

    def clear_notice(self, relay_oid, notice):
        """After the final reply carrying ``notice`` was written to the relay (ADR-0009 §4 end)."""
        agent_id = self.agents[relay_oid]
        NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns()).clear_notice(
            agent_id, notice)

    def _follow_turn(self, owner, agent_id, chat, rid):
        """``follow_chat`` to turn ``rid``'s conversation when a Teams message can continue it (the Responses lane)."""
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        try:
            turn, _ = self._read(gateway, owner, rid)
        except Problem as error:
            log.warning("FA_TEAMS_CHAT_FOLLOW_SKIPPED code=%s", error.body["error"]["code"])
            return
        if turn.state_profile == NATIVE_RESPONSES_PROFILE:
            follow_chat(chat, turn.conversation_id, self.clock())

    def _followed(self, chat, personal):
        """The alert turn's conversation this chat's typed message continues, or None: only in a one-to-one chat
        (``personal``: the relay acknowledges only there), and only before the pointer's ``until``."""
        if not (self.follow and personal):
            return None
        conversation_id, until, _ = chat.followed()
        live = conversation_id is not None and self.clock() < until
        return conversation_id if live and self.followable(chat, conversation_id) else None

    def _queued(self, gateway, owner, original, reply, chat, pending, key, *, steps, one_card, shows):
        """The running ``reply`` of this message's turn ``original``, corrected while another conversation's turn, which
        waits for the owner, keeps it from starting: ``text`` says so, and ``ahead`` is what that turn waits for
        (``shows``: ``AHEAD_HEADER``)."""
        turn, asks = self._ahead(gateway, owner, original, chat, pending, key,
                                 steps=steps, one_card=one_card, shows=shows)
        if turn is not None and reply.text == TEXT["running_catch_up"]:  # else no reply comes with the next message
            reply = reply.model_copy(update={"text": TEXT["queued_catch_up"]})
        if asks is None:
            return reply
        log.warning("FA_TEAMS_RELAY_AHEAD agent_id=%s", original.agent_id)
        return reply.model_copy(update={"ahead": asks.model_copy(update={
            "text": _paragraphs(TEXT["queued"], asks.text)})})

    def _ahead(self, gateway, owner, original, chat, pending, key, *, steps, one_card, shows=True):
        """``(turn, asks)``: the turn waiting for the owner that ``original`` waits behind (``turn_ahead``), and what it
        waits for, as ``_asks`` shows it in the one-to-one ``chat`` (None unless ``shows``). Nones when there is no such
        turn, or it cannot be read now. A turn whose approval is shown is recorded for this chat, so its code works here
        (``_decide``) and its reply comes here too, even when the workbench started it. Not an alert or routine turn
        with card notices on: its code works by the card's own notice, and the API sends its result."""
        if self.hitl is None:
            return None, None
        try:
            _, turn = turn_ahead(self.hitl, gateway, owner, original)
            asks = None if turn is None or not shows else self._asks(
                owner, turn, chat, True, steps, one_card, again=True, typing=False)
            if asks is not None and (turn.human_origin or not self.card_notice) and (
                    self._waiting(owner, turn) == "needs_approval"):
                pending.record(turn.request_id, key, int(self.clock()))
            return turn, asks
        except Problem as error:
            log.warning("FA_TEAMS_RELAY_AHEAD_UNREAD code=%s", error.body["error"]["code"])
            return None, None

    def _held(self, gateway, owner, conversation_id, chat, pending, key, personal, steps, one_card):
        """``(reply, holder)``: a reply that keeps this message unsent while Hosted would refuse it, else None (send it
        now); ``holder``: the turn whose open card the reply shows, so the earlier replies skip it, else None. It is
        the holder, never recorded here (the API sends an alert or routine turn's result), or, while that one has not
        started either, the turn it waits behind (``_ahead``).

        Neal 2026-12-02: a second Teams message waits for the first instead of 「正在忙」. Hosted refuses a human turn
        while a Responses holder of the current session has not ended (``turn_order``'s ``slot:``), so only then is
        this message held; the relay polls the same body and it goes out on the first poll after the holder ends.
        A holder another session left is accepted behind by Hosted, so this message is sent. An owner's holder not
        sent yet is sent again first (``reconcile``, as its own poll does), since a held message no longer advances it
        through Hosted's refusal. A holder waiting for the owner (a card or a question) does not end by itself, so
        that answers at once: this message was not sent, and the same card or question again (Neal 2026-12-25), as the
        holder's own reply shows it. Shown again, a question takes a typed answer in ``chat`` even after its typing
        window ended."""
        if conversation_id is None:
            return None, None
        try:
            conversation, _ = gateway.read(owner, NativeConversationRead(conversation_id=conversation_id))
            current, holder_id = conversation.execution_hosted_session_id, conversation.inflight_request_id
            if current is None or holder_id is None:
                return None, None
            holder, _ = gateway.read(owner, NativeRead(request_id=holder_id))
            if holder.hosted_session_id != current or holder.status not in {"accepted", "started"}:
                return None, None
            if holder.status == "accepted":
                if not holder.human_origin:
                    return None, None  # sent as before: Hosted's refusal path advances a peer or routine holder
                try:
                    reconcile(gateway, owner, holder.command)
                except Problem as error:
                    # A 5xx (e.g. the platform took it but Hosted has not confirmed yet) still holds; the next poll
                    # tries again. A 4xx is a real conflict: send as before.
                    if error.status < 500:
                        return None, None
        except Problem:
            return None, None  # the submit answers as it did before this check
        asks = self._asks(owner, holder, chat, personal, steps, one_card, again=True)
        if asks is None and personal:
            # Or the holder has not started either, behind another conversation's turn.
            holder, asks = self._ahead(gateway, owner, holder, chat, pending, key,
                                       steps=steps, one_card=one_card)
        if asks is None:
            # Not sent, so nothing confirms receipt: past the wait bound the relay says so rather than promise anything.
            return RelayReply(state="running", text=TEXT["running"], not_dispatched=True), None
        # ``state`` is what the holder's own reply has: in the log only this line says the message was not sent.
        log.warning("FA_TEAMS_RELAY_HELD agent_id=%s", holder.agent_id)
        return asks.model_copy(update={"text": _paragraphs(TEXT["held"], asks.text)}), holder.request_id

    def _claim(self, gateway, owner, chat, rid, conversation_id):
        """Name this message the chat's newest before it is sent; ``_WAIT`` until Hosted's slot names the one before.

        Dev 2026-12-02 (run 4942): Hosted took the first message's slot ~3 s after its relay poll began, so a second
        message 1 s later still read the ended turn before it in ``_held`` and Hosted refused it. This row closes that
        gap: once the earlier message has a receipt, ``_held`` decides as before. The earlier message's own polls keep
        its name fresh; a name left by a relay that stopped polling no longer holds anyone (``LATEST_STALE_SECONDS``).
        Returns the earlier message's receipt (None when there is none or it was not read) once this one may go on;
        a stale name in a chat with a conversation is not read (``_held`` covers a turn still running there)."""
        for _ in range(CAS_ATTEMPTS):
            named, at, etag = chat.latest()
            now = int(self.clock())
            previous = None
            if named == rid:
                if now - at < LATEST_REFRESH_SECONDS or chat.mark(rid, now, etag):
                    return None
                continue
            if named is not None and (now - at < LATEST_STALE_SECONDS or conversation_id is None):
                try:
                    previous, _ = self._read(gateway, owner, named)
                except Problem as error:
                    # A moved session hides a RID too: not admitted there yet, so it still goes first.
                    if error.body["error"]["code"] not in {"NATIVE_RID_MISSING", "NATIVE_SESSION_CHANGED"}:
                        raise
                    if now - at < LATEST_STALE_SECONDS:
                        return _WAIT
                else:
                    # Hosted writes the receipt before the slot names it (native_turns ``_submit_locked``), and refuses
                    # by the slot; a receipt queued behind a left holder never takes it soon, hence the same bound.
                    if (previous.status == "accepted" and now - at < LATEST_STALE_SECONDS
                            and (previous.dispatch is None or previous.dispatch.inflight_request_id != named)):
                        return _WAIT
            if chat.mark(rid, now, etag):
                return previous
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing; send the same request again")

    @staticmethod
    def _release(chat, rid):
        """Unname ``rid`` (``at`` 0 is stale) if it is still the newest; a failure only makes the next message wait."""
        try:
            named, _, etag = chat.latest()
            if named == rid:
                chat.mark(rid, 0, etag)
        except Problem as error:
            log.warning("FA_TEAMS_RELAY_LATEST_KEPT code=%s", error.body["error"]["code"])

    @staticmethod
    def _submit(gateway, owner, rid, conversation_id, text, time_zone=None):
        """The receipt and whether this send admitted it (a concurrent send may have, with another generation's CID)."""
        command = _instruction(rid, conversation_id, text)
        try:
            # The first poll's reply is rarely final: the slot notice is added to the final reply instead (_noticed).
            original, _ = gateway.submit(owner, command, state_profile=NATIVE_RESPONSES_PROFILE,
                                         owner_time_zone=time_zone)
        except _BeforeAdmission as error:
            # Nothing was admitted; the relay's next poll sends the same RID and body again.
            if error.status >= 500 or error.server_following:
                return None, False
            raise
        except Problem as error:
            # A concurrent first send of this message was admitted first, maybe already with this chat's new CID.
            if error.body["error"]["code"] != "NATIVE_RID_CONFLICT":
                raise
            original, _ = gateway.read(owner, NativeRead(request_id=rid))
            if original.command.content != text:
                raise
            return original, False
        return original, True

    def decision(self, relay_oid, command: RelayDecision, *, catch_up=False, steps=False,
                 one_card=False) -> RelayReply:
        """Approve or deny one approval card by its code; never reaches the model, never changes rules."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if command.user_oid is None or command.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        reached = self._reach(scope, relay_oid, agent_id, command.reference)
        approver = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                     frozenset({"read", "approve"}))
        chat = Chat(self.records, scope, agent_id, relay_oid, command.chat_id)
        conversation_id, followed = chat.conversation_id(), self._followed(chat, catch_up)
        pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
        # A code shown with an earlier message (another conversation's card, carried here) works where it is shown.
        recorded = _recorded(pending) if catch_up else frozenset()
        if self.hitl is None:
            return RelayReply(state="failed", text=TEXT["no_card"])
        owner = BehaviorPrincipal(str(scope.tenant_id), scope.human_oid, scope.team_id, "human", None,
                                  frozenset({"read", "submit"}))
        gateway = NativeTurnGateway(self.composition.for_agent(agent_id), enabled=configured_native_turns())
        result, background = self._decide(
            approver, agent_id, conversation_id, command, recorded, relay_oid, personal=catch_up, followed=followed,
            takes_over=partial(self._takes_over, gateway, owner, chat, recorded))
        key = _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id)
        if isinstance(result, RelayReply):
            # A fixed answer about the code (no card, duplicate, handled, expired) stays exactly that.
            return result
        reply = self._decided(gateway, owner, pending, scope, relay_oid, key, result, background, reached, command,
                              catch_up=catch_up, steps=steps, one_card=one_card)
        # This choice is saved on the card, whatever its turn does next.
        return reply.model_copy(update={"card": "allowed" if command.choice == "allow_once" else "denied"})

    def _decided(self, gateway, owner, pending, scope, relay_oid, key, result, background, reached, command, *,
                 catch_up, steps, one_card):
        """The reply once ``command``'s choice is saved on the card of ``result``'s turn."""
        if background and command.choice == "deny":
            # ADR-0020 §3: a background deny never carries the turn's result, even one that already ended.
            return RelayReply(state="done", text=TEXT["denied"], card_only=True)
        original, _ = gateway.read(owner, NativeRead(request_id=result.request_id))
        chat = Chat(self.records, scope, original.agent_id, relay_oid, command.chat_id)
        reply = self._reply(gateway, owner, original, chat, catch_up, steps, one_card)
        done = original.status in TERMINAL
        if background:
            # Never recorded in TeamsPending: a background result is not held for the owner's next message.
            if self.result_notice and catch_up:
                return self._inline(gateway, owner, pending, scope, relay_oid, key, original, reply, done, reached)
            if reply.state == "running":
                return reply
            reply = self._with_images(gateway, owner, original, reply, named=True)
            return self._settle(gateway, owner, pending, key, reply, original.request_id if done else None, done,
                                catch_up=catch_up, first=True)
        reply = self._with_images(gateway, owner, original, reply, named=True)
        reply = self._settle(gateway, owner, pending, key, reply, original.request_id, done, catch_up=catch_up,
                             first=True)
        if command.choice == "deny" and reply.state == "running":
            # Shown only when the relay stops waiting for the turn: a typed deny has no card that says it was taken.
            reply = reply.model_copy(update={"text": _paragraphs(TEXT["denied"], reply.text)})
        return reply

    def _inline(self, gateway, owner, pending, scope, relay_oid, key, original, reply, done, reached):
        """ADR-0020 section 3 「不重複」: a Teams allow of a background card waits for the turn's result as this
        message's final reply (``ResultNotice`` ``inline``), and the relay's acknowledgement of ``confirm`` marks it sent.
        Running past the relay's wait, the text says where the result will come; ending without it (another card
        waits) releases the row at once. A row the result event already took means the result comes on its own."""
        notices = ResultNotices(self.records, CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id))
        now, rid = datetime.fromtimestamp(self.clock(), timezone.utc), result_root(original)
        notices.hold(rid, original.agent_id, relay_oid, key, now)
        # A handed-off turn reads ``unknown`` while its continuation still owns the result (ADR-0020 N18).
        if reply.state == "running" or continuation_owns_outcome(
                original, lambda command: gateway.read(owner, command)[0]):
            return RelayReply(state="running", text=TEXT["result_later" if reached else "result_workbench"])
        if not done:
            notices.release(rid, key, now)
            return self._settle(gateway, owner, pending, key, reply, None, False, catch_up=True, first=True)
        text, shape = result_text(original.command.content, reply.text, self.workbench)
        carry, notice = notices.reply(rid, shape, relay_oid, now)
        state = None if notice is None else notice.state
        if carry or state not in {"inline", "sending", "sent"}:
            reply = self._with_images(gateway, owner, original, reply.model_copy(update={"text": text}), named=True)
        else:
            # Sent or being sent on its own, or held past its window or by another relay: the result event owns it.
            reply = RelayReply(state="done", text=TEXT["result_elsewhere"], card_only=True)
        log.warning("FA_RESULT_NOTICE_REPLY agent_id=%s state=%s shape=%s carry=%s", original.agent_id, state, shape,
                    carry)
        reply = self._settle(gateway, owner, pending, key, reply, None, False, catch_up=True, first=True)
        if not carry:
            return reply
        return reply.model_copy(update={"confirm": (rid, *(reply.confirm or ()))})

    def reset(self, relay_oid, command: RelayReset) -> RelayReply:
        """Point this chat at a new FA conversation from its next message on; the old one stays in the workbench.

        Sending the same reset again changes nothing and gets the same reply."""
        agent_id = self.agents[relay_oid]
        scope = self._scope(agent_id)
        if scope is None:
            return RelayReply(state="refused", text=TEXT["retired"])
        if command.user_oid is None or command.user_oid != scope.human_oid:
            return RelayReply(state="refused", text=TEXT["refused"])
        Chat(self.records, scope, agent_id, relay_oid, command.chat_id).reset(
            _id(RELAY_PREFIX, relay_oid, command.chat_id, command.activity_id))
        return RelayReply(state="done", text=TEXT["new_chat"])

    def ack(self, relay_oid, command: RelayAck) -> RelayAckResult:
        """Clear the records of replies the relay received; IDs this owner's relay does not record are ignored."""
        agent_id = self.agents[relay_oid]
        scope = resolve_agent_scope(self.composition.runtime.store, self.composition.config, agent_id)
        if command.user_oid is None or command.user_oid != scope.human_oid:
            raise Problem(403, "TEAMS_RELAY_NOT_OWNER", "only the owner's chat records can be acknowledged")
        pending = _pending(self.records, scope, relay_oid, agent_id, self.clock)
        cleared = []

        def clear(entries):
            kept = [entry for entry in entries if entry["rid"] not in command.request_ids]
            cleared[:] = [entry["rid"] for entry in entries if entry["rid"] in command.request_ids]
            return kept

        pending.change(clear)
        marked = 0
        if self.result_notice:
            # A background turn's result carried by a final reply (``_inline``) is never in TeamsPending.
            notices = ResultNotices(self.records, CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id))
            now = datetime.fromtimestamp(self.clock(), timezone.utc)
            marked = sum(notices.acknowledge(rid, relay_oid, now) for rid in command.request_ids if rid not in cleared)
        return RelayAckResult(cleared=len(cleared) + marked)

    def _settle(self, gateway, owner, pending, key, reply, main_rid, main_done, *, catch_up, first=False, skip=None):
        """Record a turn whose reply Teams has not got; add the earlier replies that ended to a final reply.

        ``key`` is the Teams message being answered (its ``tr-`` ID) and ``main_rid`` the turn whose state ``reply``
        shows; ``skip``: a turn ``reply`` also shows, left out of the earlier replies but never recorded here. The relay shows a running text only when it stops waiting, so a ``running`` reply carries nothing; it
        says the reply comes with the next message. ``catch_up`` is false for a relay that never acknowledges: it gets
        ``reply`` unchanged and nothing is recorded. ``reply`` comes first (``first``, a decision's result) or when it
        asks for approval, so its codes stay at the top; otherwise the earlier replies come first, in time order, also
        before a held message's reply (``skip``), which speaks of the card right below it.

        Extra reads are bounded without more state: a running poll reads nothing more; a final reply (once per Teams
        message, again only when its response was lost) reads at most ``PENDING_MAX`` recorded turns, skipping those
        handed to another message in the last ``LEASE_SECONDS``: one receipt read each, plus the result pages of an
        ended one or the card reads of a waiting one.
        """
        if not catch_up or reply.state == "refused":
            return reply
        now = int(self.clock())
        recorded = True
        if main_rid is not None and not main_done:
            try:
                pending.record(main_rid, key, now)
            except Problem as error:
                # The turn and its reply are unaffected; only catching up on it later may not happen.
                log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
                recorded = False
        if reply.state == "running":
            # Promise the next message only when this turn is recorded; otherwise the plain text (workbench) holds.
            return reply.model_copy(update={"text": TEXT["running_catch_up"]}) if recorded else reply
        try:
            entries = pending.entries()
        except Problem as error:
            # Nothing is cleared without this read: the reply goes out alone and every record stays for later.
            log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
            return reply
        main = main_rid if main_done and any(entry["rid"] == main_rid for entry in entries) else None
        first = first or skip is None and reply.state == "needs_approval"
        ready, waiting = [], []
        for entry in entries:
            # Only an ended reply is ever handed to a message, so one handed elsewhere recently is not read again.
            item = (self._earlier(gateway, owner, entry["rid"])
                    if entry["rid"] not in {main_rid, skip} and _available(entry, key, now) else None)
            if item is not None:
                (ready if item[3] else waiting).append(item[:3])
        _, shown = _compose(ready, waiting, reply.text, first=first)
        wanted = set(shown) | ({main} if main else set())
        granted = set()

        def lease(entries):
            granted.clear()
            leased = []
            for entry in entries:
                if entry["rid"] in wanted and (entry["rid"] == main or _available(entry, key, now)):
                    granted.add(entry["rid"])
                    entry = {**entry, "to": key, "at": now}
                leased.append(entry)
            return leased

        if wanted:
            try:
                pending.change(lease)
            except Problem as error:
                # The earlier replies wait for a later message; this message's own reply still goes out.
                log.warning("FA_TEAMS_RELAY_CATCH_UP_SKIPPED code=%s", error.body["error"]["code"])
                granted.clear()
        text, shown = _compose([item for item in ready if item[0] in granted], waiting, reply.text, first=first,
                               more=len(wanted - {main}) < len(ready))
        confirm = tuple(rid for rid in (main, *shown) if rid in granted)
        if text == reply.text and not confirm:
            return reply
        return reply.model_copy(update={"text": text, "card_only": None, **({"confirm": confirm} if confirm else {})})

    def _earlier(self, gateway, owner, rid):
        """``(rid, message, text, ended)`` for a recorded turn that ended or waits for the owner, else None.

        An ended turn's text is its reply. A waiting one's is its approval (or question / Connect) text: never in
        ``confirm``, so it stays recorded and is shown again until it is handled and its reply comes."""
        try:
            original, _ = gateway.read(owner, NativeRead(request_id=rid))
            ended = original.status in TERMINAL
            if original.status == "completed":
                body = _result(gateway, owner, original)
            elif original.failure_code == NATIVE_STATE_FULL:
                body = TEXT["state_full"]
            elif ended:
                body = TEXT["earlier_failed" if original.status == "unknown" else "earlier_busy"]
            else:
                waiting = self._waiting(owner, original)
                if waiting is None:
                    return None
                body = (_approval_text(self._approvals(owner, original)) if waiting == "needs_approval" else
                        TEXT[waiting] if waiting == "connect" else
                        self._asked(owner, original, cut=QUESTION_PREVIEW_CHARS)[0])
                if body is None:
                    return None
        except Problem as error:
            # An unreadable earlier turn never blocks this message's reply; the next final reply tries it again.
            log.warning("FA_TEAMS_RELAY_CATCH_UP_UNREADABLE code=%s", error.body["error"]["code"])
            return None
        return rid, opening(original.command.content), body, ended

    def _decide(self, approver, agent_id, conversation_id, command, recorded=frozenset(), relay_oid=None, *,
                personal, followed=None, takes_over=lambda own, saved, turn, item: False):
        """``(outcome, background)``: the original turn once this choice is recorded on the one matching card, else a
        fixed reply; ``background`` when card notices are on and that card is a background one. A detached card's
        recorded choice is a fixed reply too: its turn ended without waiting, so that turn's result is not this
        choice's outcome (ADR-0028 step 2).

        An interactive card matches when it is this Agent's and belongs to this chat's conversation, the alert
        conversation its typed messages continue (``followed``), or to a turn this
        owner's relay records (``recorded``): its code was shown with a later message, maybe in a new conversation.
        With card notices on, a background or detached card matches only when this relay sent its notice with the code
        shown (ADR-0020 §3), wherever its turn runs, and only from a one-to-one chat (``personal``: the relay
        acknowledges only there); any other is answered from the workbench. With none of these, a press of an old card
        whose step no longer waits (its conversation is not this chat's any more) still hears what became of it.
        ``takes_over``: ``_takes_over`` for this message."""
        found, hidden, past = [], False, []
        for pid in find_approval_ids(self.hitl, approver, command.code):
            readback = self.hitl.read(approver, pid)
            call = readback.approval.call
            if call.agent_id != agent_id:
                continue
            if self.card_notice and readback.pending.command.wait in NOTICE_WAITS:
                if personal and self._notified(approver, pid, relay_oid):
                    found.append(readback)
                else:
                    hidden = True
            elif call.conversation_id in {conversation_id, followed} or call.request_id in recorded:
                found.append(readback)
            elif self.approval_buttons and personal and self._settled(readback, command) is not None:
                past.append(readback)
        found = found or past
        if not found:
            return RelayReply(state="failed", text=TEXT["background_workbench" if hidden else "no_card"]), False
        if len(found) > 1:
            return RelayReply(state="failed", text=TEXT["same_code"]), False
        readback = found[0]
        wait = readback.pending.command.wait
        noticed = self.card_notice and wait in NOTICE_WAITS

        def mine(decision):
            pid = readback.approval.pending_id
            own = _decision_id(pid, command, decision.expected_rules_revision, decision.expected_rules_etag)
            # A detached card's turn did not wait for it: there is nothing for another message to follow.
            return decision.request_id == own or wait != "detached" and takes_over(
                own, decision, readback.approval.call.request_id, pid)

        # A button and the typed command decide the same card: only one message gets the turn's reply (``mine``). A
        # notified background card's result has a row of its own for that (``_inline``, with result notices on). Buttons
        # are only in a one-to-one chat; a group chat or channel keeps answering a repeat with the turn.
        once = self.approval_buttons and personal and not (noticed and wait == "background")
        outcome = self._choose(approver, readback, command, mine if once else None)
        # A detached card's turn ended without waiting: its result is not this choice's outcome.
        if wait == "detached" and not isinstance(outcome, RelayReply):
            outcome = detached_reply(self.hitl, command.choice)
        return outcome, noticed and wait == "background"

    def _notified(self, approver, pid, relay_oid):
        """Whether ``relay_oid`` sent this card's notice to the owner with its code shown (ADR-0020 §5)."""
        from .native_card_notice import CardNotices  # it imports CHAT_PARTITION from this module

        notice, _ = CardNotices(self.hitl, self.records)._load(approver, pid)
        return notice is not None and notice.state == "sent" and notice.shown is True and notice.relay_oid == relay_oid

    def _choose(self, approver, readback, command, mine=None):
        """Record ``command``'s choice on the matched card: its original turn, else a fixed refusal reply."""
        writes = readback.pending.command.action.category == "routine" and command.choice == "allow_once"
        if writes and self.proposals is None:
            # Nothing here could write the card's routine, and an allow must never be recorded without it.
            return RelayReply(state="failed", text=TEXT["approval_workbench"])
        for attempt in range(2):
            outcome = self._settled(readback, command, mine)
            if outcome is not None:
                return outcome
            rules = self.hitl.rules(approver)
            pid = readback.approval.pending_id
            lost = False
            decision = NativeHitlDecision(
                request_id=_decision_id(pid, command, rules.revision, rules.etag),
                pending_id=pid, pending_digest=readback.approval.pending_digest, choice=command.choice,
                expected_rules_revision=rules.revision, expected_rules_etag=rules.etag)
            try:
                # As the workbench's /decisions: an allow on a routine card saves the card's own routine with it.
                self.hitl.submit(approver, decision)
            except Problem as error:
                code = error.body["error"]["code"]
                if code in NATIVE_ROUTINE_ERRORS:
                    # Only a routine card's allow raises these, and records nothing: the API's error handler would
                    # hide the code.
                    log.warning("FA_TEAMS_RELAY_ROUTINE_REFUSED code=%s", code)
                    return RelayReply(state="failed", text=TEXT[
                        "routine_disabled" if code == "NATIVE_ROUTINE_PROPOSALS_DISABLED" else "routine_refused"])
                # A concurrent decision or a rules change: read the card again and judge its saved state.
                lost = error.status == 412 and code == "BEHAVIOR_CONFLICT"
                if not (code.startswith("NATIVE_HITL_") or lost) or (attempt and not lost):
                    raise
            readback = self.hitl.read(approver, pid)
            if lost and self._settled(readback, command, mine) is None:
                # Another write won the same commit and nothing was saved; this message's ID stays read-only.
                return RelayReply(state="failed", text=TEXT["retry"])
        return self._settled(readback, command, mine) or HANDLED

    @staticmethod
    def _settled(readback, command, mine=None):
        """None while the card still waits; its original turn when this same choice is saved; else a fixed reply.

        The saved choice decides, so a card that Hosted later closed as expired still answers its first choice.
        ``mine``: whether this Teams message is the one to get that turn; without it any message that chose the same."""
        decision = readback.decision
        saved = decision.choice if decision is not None else None
        if saved is not None:
            # A workbench "allow by rule" answers a Teams 「允許」 like an allow once.
            same = {"allow_rule": "allow_once"}.get(saved, saved) == command.choice
            if not same or mine is not None and not mine(decision):
                # The choice the store holds, never one taken from the request.
                card = "denied" if saved == "deny" else "allowed"
                return HANDLED.model_copy(update={
                    "card": card, "text": TEXT[card + ("_before" if same else "_instead")]})
            call = readback.approval.call
            return NativeHitlTurn(agent_id=call.agent_id, conversation_id=call.conversation_id,
                                  request_id=call.request_id)
        if readback.authorization is not None or readback.status not in ("pending", "expired", "interrupted"):
            # Without a decision: a rule already let the call run.
            return HANDLED
        if readback.status == "expired" or readback.status == "pending" and readback.expired:
            return EXPIRED
        return CLOSED if readback.status == "interrupted" or readback.wait_ended else None

    def _reply(self, gateway, owner, original, chat=None, personal=False, steps=False, one_card=False):
        """``original`` as this message's reply shows it; the rest as ``_asks`` takes it."""
        if original.status in TERMINAL:
            return ended_reply(gateway, owner, original)
        return self._asks(owner, original, chat, personal, steps, one_card) or RelayReply(
            state="running", text=TEXT["running"])

    def _asks(self, owner, original, chat, personal, steps, one_card, *, again=False, typing=True):
        """The reply that shows what turn ``original`` waits for the owner to do; None when that is nothing. ``chat``:
        the chat it goes to, where a question it shows can be answered by typing (``_show``) when that is a one-to-one
        chat (``personal``). ``steps``: its relay shows what an approval card would run (``STEPS_HEADER``).
        ``one_card``: ``text`` leaves out what a card of that relay says (``ONE_CARD_HEADER``): a question with
        choices, or approvals that all carry their step. ``again``: for a message this turn holds (``_held``) or
        keeps waiting (``_ahead``), so a card that came to this chat on its own, a background turn's, is shown again
        too. ``typing``: a question it shows takes a typed answer; else a press or the workbench answers it."""
        waiting = self._waiting(owner, original)
        if waiting == "question":
            asked, question = self._asked(owner, original, chat if personal and self.card_notice else None,
                                          one_card=one_card, again=again, typing=typing)
            return None if asked is None else RelayReply(state="needs_approval", text=asked, question=question)
        if waiting != "needs_approval":
            return None if waiting is None else RelayReply(state="needs_approval", text=TEXT[waiting])
        try:
            cards = self._approvals(owner, original, DETAILS_UTF16_BYTES if personal else None,
                                    steps and self.approval_buttons, chat.chat[0] if again and personal else None)
        except Problem:
            if not again:
                raise
            cards = None  # the card itself is unreadable now: point to the workbench rather than fail this poll
        if again and not cards:
            # None: also a background card that has not come to this chat. Empty: decided since ``_waiting`` read it.
            return RelayReply(state="needs_approval", text=TEXT["background_workbench"]) if cards is None else None
        listed = tuple(cards) if self.approval_buttons and cards else None
        bare = sum(card.step is None for card in listed or ())
        text = _approval_text(cards)
        if personal and listed and bare <= RELAY_BUTTON_CARDS:
            # A one-to-one chat gets a button card per listed approval right after this text, so the text drops the typed
            # commands (Neal 2026-12-08) but still shows what each code would run (Neal 2026-12-14), unless its card does
            # (``step``, Neal 2026-12-24). No text: the cards say everything (Neal 2026-12-25).
            text = "" if one_card and not bare else _paragraphs(TEXT["approval_buttons"], *(
                f"（代碼 {card.code}）\n\n{card.detail}" for card in listed if card.detail))
        return RelayReply(state="needs_approval", text=text, approvals=listed)

    def _waiting(self, owner, original):
        """The TEXT key of what this turn waits for: an open approval card, question or Connect card, else None."""
        if self.hitl is None:
            return None
        query = NativeHitlPendingQuery(turn=NativeHitlTurn(
            agent_id=original.agent_id, conversation_id=original.conversation_id, request_id=original.request_id))
        if any(self._waited_for(owner, item.approval.pending_id) for item in self.hitl.pending(owner, query).attention):
            return "needs_approval"
        return ("question" if self.hitl.questions(owner, query).attention else
                "connect" if self.hitl.consents(owner, query).attention else None)

    def _waited_for(self, owner, pid):
        """Whether its turn waits for open approval card ``pid``: a turn goes on after a detached one (ADR-0028 step 2).
        A card unreadable now counts, for whoever shows it to say so."""
        try:
            return self.hitl.read(owner, pid).pending.command.wait != "detached"
        except Problem:
            return True

    def _asked(self, owner, original, chat=None, *, cut=None, one_card=False, again=False, typing=True):
        """``(text, question)`` of the first open question on ``original``. ``text``: the question (at most ``cut``
        characters, then no choices), its choices, and how to answer: by typing in ``chat`` when ``_show`` made that
        work there; with ``one_card`` only what the card leaves out, maybe nothing. ``question``: its choices for
        buttons, where typing works too unless ``typing`` is off, with ``one_card`` also what the card says and ``text``; None for a
        background one, whose own card has them, unless that is shown ``again``. ``typing``: as ``_asks``. Both None
        when no question is open any more."""
        query = NativeHitlPendingQuery(turn=NativeHitlTurn(
            agent_id=original.agent_id, conversation_id=original.conversation_id, request_id=original.request_id))
        attention = self.hitl.questions(owner, query).attention
        if not attention:
            return None, None
        item, question, last = attention[0], None, TEXT["question_workbench"]
        if cut is not None:
            return "\n\n".join((TEXT["question"], teams_lines(preview(item.text, cut)), last)), None
        if chat is not None and not typing:
            if item.choices and (key := self._show(chat, item, typing=False)):
                last, question = TEXT["question_press"], RelayQuestion(notice=key, choices=item.choices)
        elif chat is not None and (key := self._show(chat, item)):
            how = (("回覆其中一個選項或你自己的回答" if item.allow_freeform else "回覆其中一個選項") if item.choices
                   else "打字回答")
            last = TEXT["question_typed"].format(how=how)
            if item.choices and (again or item.wait == "interactive"):
                question = RelayQuestion(notice=key, choices=item.choices)
        # Teams joins lines that only a single newline separates, and takes one after a list into its last item (dev
        # 2026-12-25).
        text = _paragraphs(TEXT["question"], teams_lines(item.text), choice_lines(item.choices), last)
        # The card and ``question.text`` leave this to the reply's own text.
        own = TEXT["question_own"] if question and item.allow_freeform and not typing else ""
        if one_card and question:
            question = question.model_copy(update={
                "question": item.text, "allow_freeform": typing and item.allow_freeform, "text": text})
            text = ""
        return _paragraphs(text, own), question

    def _show(self, chat, item, typing=True):
        """Make question ``item`` answerable in ``chat``, by a press and, with ``typing``, by a typed message
        (``_typed_answer``): an interactive question gets its ``QuestionNotice`` row here, created ``sent`` by this
        relay; a background one only when Hosted's report and this relay already sent it. The notice's key once the
        chat names it, else None; a failed read or write is only logged."""
        from .native_question_notice import QuestionNotice, question_notice_key, read_notice

        key, relay_oid = question_notice_key(item.item_id), chat.chat[0]
        try:
            notice, _ = read_notice(self.records, chat.partition, key)
            if notice is None and item.wait == "interactive":
                try:
                    self.records.create(chat.partition, key, QuestionNotice(
                        question_id=item.item_id, agent_id=chat.agent_id, answer_by=item.expires_at, state="sent",
                        attempts=1, relay_oid=relay_oid,
                        sent_at=datetime.fromtimestamp(self.clock(), timezone.utc)).model_dump(mode="json"))
                except Problem as error:
                    if error.body["error"]["code"] != "ALREADY_EXISTS":
                        raise
                notice, _ = read_notice(self.records, chat.partition, key)
            if (notice is None or notice.state != "sent"
                    or (notice.agent_id, notice.relay_oid) != (chat.agent_id, relay_oid)):
                return None
            if not typing:
                return key
            until = int(notice.answer_by.timestamp())
            if item.wait == "interactive":
                # An interactive question waits a day: a message typed hours later is a new request, not its answer.
                until = min(until, int(self.clock()) + FOLLOW_SECONDS)
            chat.ask(key, until)
        except Problem as error:
            log.warning("FA_TEAMS_QUESTION_SHOW_SKIPPED code=%s", error.body["error"]["code"])
            return None
        return key

    def _approvals(self, owner, original, details=None, steps=False, noticed=None):
        """The ``RelayApproval`` of each open interactive approval card on this turn (a routine card shows its
        schedule in plain words). None when one is a background or detached card: its code is shown only in its notice, with the
        card's full content (ADR-0020 §3). ``details``: the UTF-16 bytes the cards' details may take together (Neal
        2026-12-14, a one-to-one chat only); a card past what is left leaves its arguments to the workbench; None: no details.
        ``steps``: each card carries its ``step`` instead, within ``STEPS_BYTES`` together. ``noticed``: the relay whose
        own notice of such a card already showed it in full, code included; that card is listed too."""
        query = NativeHitlPendingQuery(turn=NativeHitlTurn(
            agent_id=original.agent_id, conversation_id=original.conversation_id, request_id=original.request_id))
        cards, room = [], STEPS_BYTES
        for item in self.hitl.pending(owner, query).attention:
            pid = item.approval.pending_id
            pending = self.hitl.read(owner, pid).pending
            if self.card_notice and pending.command.wait in NOTICE_WAITS and not (
                    noticed and self._notified(owner, pid, noticed)):
                return None
            step, detail = None, ""
            if steps:
                step = relay_step(pending.command)
                size = len(step.model_dump_json().encode("utf-8"))
                step, room = (step, room - size) if size <= room else (None, room)
            if step is None and details is not None:
                detail = next((text for text in (_detail(pending.command), _detail(pending.command, brief=True))
                               if _size(text) <= details), TEXT["detail_workbench"])
                details -= _size(detail)
            cards.append(RelayApproval(code=approval_code(pid), summary=_summary(pending), detail=detail, step=step))
        return cards


def _typed_pick(asked, words, one_card):
    """``(pick, answer)`` when ``words`` answer question ``asked``: a choice's exact text, its number where the owner sees
    one (a relay without ``one_card`` numbers them all), or any other text where the question allows its own reply; else
    None. Elsewhere a number is what it says: 「2」 to 「7 天」 or 「30 天」 is 2 days, and 「3」 may be a choice."""
    numbers = range(1, len(asked.choices) + 1) if numbered(asked.choices) or not one_card else ()
    named = {**{str(n): n for n in numbers}, **{choice.strip(): n for n, choice in enumerate(asked.choices, 1)}}
    if words in named:
        return str(named[words]), asked.choices[named[words] - 1]
    if asked.allow_freeform and len(words) <= OTHER_CHARS:
        return "other", words
    return None


def _approval_text(cards):
    """One command pair per card of ``TeamsRelay._approvals``."""
    if cards is None:
        return TEXT["approval_again"]
    return "\n\n".join(f"這一步需要你批准{_unlinked(card.summary)}。" + (f"\n\n{card.detail}\n\n" if card.detail else "")
                       + f"允許請回覆「允許 {card.code}」，拒絕請回覆「拒絕 {card.code}」；也可以到工作台處理。"
                       for card in cards) or TEXT["approval_workbench"]


def _available(entry, key, now):
    """A recorded reply this message may carry: already handed to it, or not handed to another one recently."""
    return entry["to"] == key or now - entry["at"] >= LEASE_SECONDS


def _size(text):
    return len(text.encode("utf-16-le"))


def _paragraphs(*parts):
    """``parts`` a blank line apart, without the empty ones."""
    return "\n\n".join(filter(None, parts))


def _compose(items, waiting, reply, *, first=False, more=False):
    """Earlier messages still waiting for the owner, then each earlier reply under its message in recorded order (with a
    heading each), a separator and this message's reply; with ``first`` this message's reply leads instead. An empty
    ``reply`` (its card says it all) leaves the earlier ones alone, without a separator.

    Returns the text and the request IDs of the replies it carries. Earlier replies that do not fit within
    ``REPLY_UTF16_BYTES`` wait for the next message (``more`` says some already do); one that alone is too long is cut
    with a workbench pointer. Waiting texts are short and always shown whole."""
    held = "\n\n".join([WAITING_HEADING, *("「" + message + "」\n\n" + body for _, message, body in waiting)]
                       ) if waiting else ""
    budget = REPLY_UTF16_BYTES - _size("\n\n".join((held, CATCH_UP_HEADING, TEXT["earlier_more"], CATCH_UP_SEPARATOR,
                                                    reply)))
    blocks, shown = [], []
    for rid, message, body in items:
        block = "「" + message + "」\n\n" + body
        if _size(block) + 4 > budget:
            room = budget - _size("「" + message + "」\n\n" + CATCH_UP_CUT) - 4
            if blocks or room < CUT_MIN_UTF16_BYTES:
                break
            cut = body.encode("utf-16-le")[:room - room % 2].decode("utf-16-le", errors="ignore")
            block = "「" + message + "」\n\n" + cut + CATCH_UP_CUT
        blocks.append(block)
        shown.append(rid)
        budget -= _size(block) + 4
    more = [TEXT["earlier_more"]] if more or len(blocks) < len(items) else []
    sections = [held] if held else []
    if blocks:
        sections.append("\n\n".join([CATCH_UP_HEADING, *blocks, *more]))
    if not sections:
        return reply, []
    earlier = "\n\n".join(sections)
    if not reply:
        return earlier, shown
    if first:
        return "\n\n".join([reply, CATCH_UP_SEPARATOR, earlier]), shown
    return "\n\n".join([earlier, CATCH_UP_SEPARATOR, reply]), shown


class Chat:
    """``TeamsChat``: one platform conversation -> one FA CID until the next reset, each row created once in the
    Agent's Team partition and never changed, so every row keeps the shape every API version reads.

    ``TeamsChatReset``, a row of its own, lists the chat's ``/foundry_new_preview`` messages (their ``tr-`` IDs), newest
    last; the current ``TeamsChat`` key adds the newest one, so a chat never reset keeps its first key. A turn reads
    the reset row once: a submit writes the conversation it opened under the key it read."""

    def __init__(self, records, scope, agent_id, relay_oid, chat_id):
        self._open(records, _partition(scope), agent_id, relay_oid, chat_id)

    @classmethod
    def in_partition(cls, records, partition, agent_id, relay_oid, chat_id):
        """The same chat for a caller that holds the Team's partition (from the owner's principal), not a scope."""
        chat = cls.__new__(cls)
        chat._open(records, partition, agent_id, relay_oid, chat_id)
        return chat

    def _open(self, records, partition, agent_id, relay_oid, chat_id):
        self.records, self.partition, self.agent_id, self.chat = records, partition, agent_id, (relay_oid, chat_id)
        self.reset_key = _id("tn-", relay_oid, chat_id)
        self._resets = None

    def _load_resets(self):
        """The chat's reset IDs and the row's ETag; ``[], None`` for a chat never reset."""
        try:
            record = self.records.get(self.partition, self.reset_key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return [], None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != RESET_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (RESET_SCHEMA, self.reset_key, self.agent_id)
                or not isinstance(stored["resets"], list) or not 0 < len(stored["resets"]) <= RESETS_MAX
                or not all(isinstance(rid, str) and _IDENTIFIER.fullmatch(rid) for rid in stored["resets"])):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored Teams chat reset does not match its key")
        return list(stored["resets"]), record.etag

    def _resets_now(self):
        if self._resets is None:
            self._resets, _ = self._load_resets()
        return self._resets

    @property
    def key(self):
        return _id("tc-", *self.chat, *self._resets_now()[-1:])

    def conversation_id(self):
        try:
            stored = self.records.get(self.partition, self.key).payload
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None
        if (not isinstance(stored, dict) or set(stored) != CHAT_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (CHAT_SCHEMA, self.key, self.agent_id)
                or not isinstance(stored["conversation_id"], str)
                or not _IDENTIFIER.fullmatch(stored["conversation_id"])):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored Teams chat does not match its key")
        return stored["conversation_id"]

    def remember(self, conversation_id):
        try:
            self.records.create(self.partition, self.key, {
                "schema": CHAT_SCHEMA, "key": self.key, "agent_id": self.agent_id, "conversation_id": conversation_id})
        except Problem as error:
            # The first message of this chat (or a later repair) already wrote it; the original row stays.
            if error.body["error"]["code"] != "ALREADY_EXISTS":
                raise

    def repair(self, conversation_id):
        """``remember`` for a poll after the submit, only in a chat never reset: the turn may predate the reset."""
        if not self._resets_now():
            self.remember(conversation_id)

    @property
    def follow_key(self):
        """``tf-``: the conversation this chat's typed messages continue for a while; a reset changes the key, so it
        ends there."""
        return _id("tf-", self.key)

    def followed(self):
        """``(conversation_id, until, etag)`` of that pointer, or Nones when there is none."""
        try:
            record = self.records.get(self.partition, self.follow_key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None, None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != FOLLOW_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (FOLLOW_SCHEMA, self.follow_key, self.agent_id)
                or not isinstance(stored["conversation_id"], str) or not _IDENTIFIER.fullmatch(stored["conversation_id"])
                or type(stored["until"]) is not int):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored Teams chat follow does not match its key")
        return stored["conversation_id"], stored["until"], record.etag

    def follow(self, conversation_id, until, *, keep_other=False):
        """Point the pointer at ``conversation_id`` until ``until`` by compare-and-swap; one already there with nearly
        as long left changes nothing, and with ``keep_other`` neither does one at another conversation."""
        for _ in range(CAS_ATTEMPTS):
            named, at, etag = self.followed()
            if named == conversation_id and at >= until - FOLLOW_REFRESH_SECONDS or keep_other and named not in {
                    None, conversation_id}:
                return
            payload = {"schema": FOLLOW_SCHEMA, "key": self.follow_key, "agent_id": self.agent_id,
                       "conversation_id": conversation_id, "until": until}
            try:
                if etag is None:
                    self.records.create(self.partition, self.follow_key, payload)
                else:
                    self.records.replace(self.partition, self.follow_key, payload, etag)
            except Problem as error:
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing")

    @property
    def question_key(self):
        """``tg-``: the newest question card sent to this chat, which its typed messages may answer; a reset changes
        the key, so it ends there."""
        return _id("tg-", self.key)

    def asked(self):
        """``(notice, until, etag)``: that card's ``QuestionNotice`` key and ``answer_by``, or Nones."""
        try:
            record = self.records.get(self.partition, self.question_key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None, None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != QUESTION_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (QUESTION_SCHEMA, self.question_key,
                                                                             self.agent_id)
                or not isinstance(stored["notice"], str) or not re.fullmatch(QUESTION_KEY, stored["notice"])
                or type(stored["until"]) is not int):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored Teams chat question does not match its key")
        return stored["notice"], stored["until"], record.etag

    def ask(self, notice, until):
        """Name ``notice`` the card this chat's typed messages answer until ``until`` by compare-and-swap; the card
        sent last wins."""
        for _ in range(CAS_ATTEMPTS):
            named, at, etag = self.asked()
            if (named, at) == (notice, until):
                return
            payload = {"schema": QUESTION_SCHEMA, "key": self.question_key, "agent_id": self.agent_id,
                       "notice": notice, "until": until}
            try:
                if etag is None:
                    self.records.create(self.partition, self.question_key, payload)
                else:
                    self.records.replace(self.partition, self.question_key, payload, etag)
            except Problem as error:
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing")

    def bound(self, rid):
        """The question ID typed message ``rid`` answered (``tw-``), or None before its first answer."""
        key = _id("tw-", rid)
        try:
            stored = self.records.get(self.partition, key).payload
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None
        if (not isinstance(stored, dict) or set(stored) != TYPED_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (TYPED_SCHEMA, key, self.agent_id)
                or not isinstance(stored["question_id"], str) or not re.fullmatch(r"[0-9a-f]{64}", stored["question_id"])):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored Teams typed answer does not match its key")
        return stored["question_id"]

    def bind(self, rid, question_id):
        """Bind typed message ``rid`` to ``question_id``, once; the question it is bound to, since a concurrent first
        write wins."""
        key = _id("tw-", rid)
        try:
            self.records.create(self.partition, key, {"schema": TYPED_SCHEMA, "key": key, "agent_id": self.agent_id,
                                                      "question_id": question_id})
        except Problem as error:
            if error.body["error"]["code"] != "ALREADY_EXISTS":
                raise
            return self.bound(rid)
        return question_id

    def take(self, item, own, owed):
        """Whether message ``own`` is the one of this chat that follows the turn of ``item``, a card or question the
        workbench settled first: the first that came while ``owed()``. ``tv-`` names it, written once, so every later
        poll of a message gets the answer of its first."""
        key = _id("tv-", *self.chat, item)
        row = {"schema": TAKEN_SCHEMA, "key": key, "agent_id": self.agent_id, "message": own}
        try:
            return self.records.get(self.partition, key).payload == row
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
        if not owed():
            return False
        try:
            self.records.create(self.partition, key, row)
        except Problem as error:
            if error.body["error"]["code"] != "ALREADY_EXISTS":
                raise
            return self.records.get(self.partition, key).payload == row
        return True

    @property
    def latest_key(self):
        """``tq-``: the newest message of this chat (since its last reset) that is about to be sent."""
        return _id("tq-", self.key)

    def latest(self):
        """``(rid, at, etag)`` of that message, or Nones before the first one."""
        try:
            record = self.records.get(self.partition, self.latest_key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None, None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != LATEST_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (LATEST_SCHEMA, self.latest_key, self.agent_id)
                or not isinstance(stored["rid"], str) or not _IDENTIFIER.fullmatch(stored["rid"])
                or type(stored["at"]) is not int):
            raise Problem(502, "TEAMS_CHAT_INVALID", "the stored newest Teams message does not match its key")
        return stored["rid"], stored["at"], record.etag

    def mark(self, rid, at, etag):
        """Name ``rid`` the newest by compare-and-swap on ``etag`` (None: the first); False when another wrote first."""
        payload = {"schema": LATEST_SCHEMA, "key": self.latest_key, "agent_id": self.agent_id, "rid": rid, "at": at}
        try:
            if etag is None:
                self.records.create(self.partition, self.latest_key, payload)
            else:
                self.records.replace(self.partition, self.latest_key, payload, etag)
        except Problem as error:
            if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                raise
            return False
        return True

    def reset(self, rid):
        """Make ``rid`` (a reset message) the newest reset by compare-and-swap; a known one changes nothing."""
        for _ in range(CAS_ATTEMPTS):
            resets, etag = self._load_resets()
            if rid in resets:
                return
            payload = {"schema": RESET_SCHEMA, "key": self.reset_key, "agent_id": self.agent_id,
                       "resets": [*resets, rid][-RESETS_MAX:]}
            try:
                if etag is None:
                    self.records.create(self.partition, self.reset_key, payload)
                else:
                    self.records.replace(self.partition, self.reset_key, payload, etag)
            except Problem as error:
                # Another reset of this chat wrote first: read it again and add this one after it.
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing; send the same request again")


class Pending:
    """``TeamsPending``: the turns whose reply the owner's Teams has not got yet, for one relay and its Agent.

    A row of its own next to ``TeamsChat`` (same Team partition), so a ``TeamsChat`` row keeps the shape every API
    version reads. Keyed by relay, Agent and owner rather than by platform conversation, so a late reply still comes
    with the next message after ``/foundry_new_preview`` started a new conversation. ``pending`` keeps recorded order:
    ``rid``, the Teams message ``to`` that last carried (or waited for) it and ``at`` when. It changes only by ETag
    compare-and-swap; once created the row stays (an empty list when nothing waits)."""

    def __init__(self, records, scope, agent_id, key, clock=time.time):
        self.records, self.agent_id, self.key, self.clock = records, agent_id, key, clock
        self.partition = CHAT_PARTITION.format(tenant=scope.tenant_id, team=scope.team_id)

    def _load(self):
        try:
            record = self.records.get(self.partition, self.key)
        except Problem as error:
            if error.body["error"]["code"] != "NOT_FOUND":
                raise
            return None, None
        stored = record.payload
        if (not isinstance(stored, dict) or set(stored) != PENDING_KEYS
                or (stored["schema"], stored["key"], stored["agent_id"]) != (PENDING_SCHEMA, self.key, self.agent_id)
                or not _valid_pending(stored["pending"])):
            raise Problem(502, "TEAMS_PENDING_INVALID", "the stored Teams pending replies do not match their key")
        # Not carried or recorded for PENDING_MAX_AGE (e.g. kept through a relay rollback): too old to bring up, and the
        # workbench has had it all along. A row written under a higher cap keeps its newest, as recording does. The
        # next change writes the shorter list.
        now = int(self.clock())
        kept = [entry for entry in stored["pending"] if now - entry["at"] < PENDING_MAX_AGE][-PENDING_MAX:]
        if len(kept) < len(stored["pending"]):
            # Repeats on every read until a change writes the shorter list, so info; record() warns once per drop.
            log.info("FA_TEAMS_RELAY_PENDING_TRIMMED count=%d", len(stored["pending"]) - len(kept))
            stored = {**stored, "pending": kept}
        return stored, record.etag

    def entries(self):
        stored, _ = self._load()
        return [] if stored is None else [dict(entry) for entry in stored["pending"]]

    def change(self, update):
        """Replace ``pending`` with ``update(pending)`` by compare-and-swap, creating the row on its first change."""
        for _ in range(CAS_ATTEMPTS):
            stored, etag = self._load()
            before = [] if stored is None else [dict(entry) for entry in stored["pending"]]
            after = update([dict(entry) for entry in before])
            if after == before:
                return after
            payload = {"schema": PENDING_SCHEMA, "key": self.key, "agent_id": self.agent_id, "pending": after}
            try:
                if stored is None:
                    self.records.create(self.partition, self.key, payload)
                else:
                    self.records.replace(self.partition, self.key, payload, etag)
            except Problem as error:
                # Another poll, message or acknowledgement wrote first: read it again and redo the change.
                if error.body["error"]["code"] not in {"ETAG_CONFLICT", "ALREADY_EXISTS"}:
                    raise
                continue
            return after
        raise Problem(503, "TEAMS_CHAT_BUSY", "the Teams chat kept changing; send the same request again")

    def record(self, rid, key, now):
        """Keep ``rid`` until a reply carrying it is acknowledged; ``key`` is the message waiting for it now."""

        def add(entries):
            if any(entry["rid"] == rid for entry in entries):
                return entries
            entries.append({"rid": rid, "to": key, "at": now})
            if len(entries) > PENDING_MAX:
                # Bounded row: the oldest waiting reply is dropped from Teams; it stays in the workbench.
                log.warning("FA_TEAMS_RELAY_PENDING_DROPPED count=%d", len(entries) - PENDING_MAX)
            return entries[-PENDING_MAX:]

        self.change(add)


def _valid_pending(entries):
    """Shape only: the cap can change between writes, so a longer list is trimmed on read rather than refused."""
    return (isinstance(entries, list)
            and len({entry.get("rid") for entry in entries if isinstance(entry, dict)}) == len(entries)
            and all(isinstance(entry, dict) and set(entry) == {"rid", "to", "at"}
                    and all(isinstance(entry[name], str) and _IDENTIFIER.fullmatch(entry[name]) for name in ("rid", "to"))
                    and type(entry["at"]) is int for entry in entries))


def ended_reply(gateway, owner, original):
    """An ended turn as Teams shows it: its result, or the fixed text the workbench also shows for it."""
    if original.status == "unknown" and (original.environment_notice is not None
                                         and original.environment_notice.kind == "earlier_version_unfinished"):
        # ADR-0009 §7a (e): say why and that a new message is needed, as the workbench does.
        return RelayReply(state="failed", text=NOTICE_TEXT["earlier_version_unfinished"],
                          reason="這則是較早的版本接下的，目前環境無法接續")
    if original.failure_code == NATIVE_MODEL_OUTPUT_LIMIT:
        return RelayReply(state="failed", text=TEXT["output_limit"], reason=failure_reason(original))
    if original.failure_code == NATIVE_STATE_FULL:
        return RelayReply(state="failed", text=TEXT["state_full"], reason=failure_reason(original))
    state = {"busy_refused": "busy", "unknown": "failed", "completed": "done"}[original.status]
    if state == "failed":
        reason = failure_reason(original, _public_steps(gateway, owner, original))
        return RelayReply(state=state, text=TEXT[state].format(reason=reason), reason=reason)
    return RelayReply(state=state, text=_result(gateway, owner, original) if state == "done" else TEXT[state])


def _public_steps(gateway, owner, original):
    """The turn's public steps, or none: a reply never waits on them being there."""
    try:
        snapshot, _ = gateway.read(owner, NativeProgressRead(
            conversation_id=original.conversation_id, request_id=original.request_id))
        return snapshot.progress.events
    except Exception as error:
        log.warning("FA_FAILURE_REASON_STEPS_UNREAD code=%s", type(error).__name__)
        return ()


def _result(gateway, owner, original):
    status, _ = gateway.read(owner, NativeTurnStatusRead(
        conversation_id=original.conversation_id, request_id=original.request_id))
    if status.text is not None:
        return status.text
    parts, part = [], 0
    while part is not None:
        page, _ = gateway.read(owner, NativeResult(
            conversation_id=original.conversation_id, request_id=original.request_id, part=part))
        parts.append(page.text)
        part = page.next_part
    text, result = "".join(parts), status.receipt.result
    raw = text.encode("utf-8")
    if len(raw) != result.text_bytes or hashlib.sha256(raw).hexdigest() != result.text_sha256:
        raise Problem(502, "NATIVE_RESULT_INCOMPLETE", "the complete original result length or hash differs")
    return text


def _acknowledges(request):
    return request.headers.getlist(ACK_HEADER) == ["1"]


def _shows_steps(request):
    """Only a one-to-one chat (``_acknowledges``) shows what a card would run (Neal 2026-12-14)."""
    return _acknowledges(request) and request.headers.getlist(STEPS_HEADER) == ["1"]


def _shows_ahead(request):
    """Only a one-to-one chat (``_acknowledges``) shows another conversation's card or question."""
    return _acknowledges(request) and request.headers.getlist(AHEAD_HEADER) == ["1"]


def _one_card(request):
    """A card that says it all says what an approval would run too, so this header goes with the other two."""
    return _shows_steps(request) and request.headers.getlist(ONE_CARD_HEADER) == ["1"]


def install_teams_relay_routes(app, composition, *, environ=None, records=None, clock=time.time) -> None:
    environ = os.environ if environ is None else environ
    agents = teams_relay_agents(environ)
    # Parsed even with relays off, so a map naming a relay that is not allowlisted stops startup either way.
    notify = notify_relays(environ, agents)
    if agents is None:
        return
    if records is None and getattr(app.state, "team_data", None) is not None:
        records = app.state.team_data.records
    if records is None or composition.runtime.work_policy is None:
        raise ValueError(ENABLED_ENV + " requires native turns and the Team data Table")
    card_notice, result_notice, workbench = card_notice_enabled(environ), result_notice_enabled(environ), None
    images, approval_buttons = _switch(IMAGES_ENV, environ), _switch_default_on(APPROVAL_BUTTONS_ENV, environ)
    if result_notice and not card_notice:
        raise ValueError(RESULT_NOTICE_ENV + " requires " + CARD_NOTICE_ENV + "=1")
    if result_notice or images:
        from .native_card_notice import workbench_url  # it imports CHAT_PARTITION from this module

        workbench = workbench_url(environ)
    service = TeamsRelay(composition, agents, records, hitl=getattr(app.state, "native_hitl", None), clock=clock,
                         notify=notify, card_notice=card_notice, result_notice=result_notice, workbench=workbench,
                         images=images, approval_buttons=approval_buttons,
                         follow=card_notice or _switch(ALERT_RESULT_NOTICE_ENV, environ),
                         proposals=getattr(app.state, "routine_proposals", None))
    tokens = composition.verifier.tokens

    async def relay_identity(request):
        if len(request.headers.getlist("authorization")) != 1:
            raise Problem(401, "BEHAVIOR_UNAUTHENTICATED", "one authorization header is required")
        claims = await run_in_threadpool(tokens.verified_claims, request)
        relay_oid = claims["oid"]
        if relay_oid not in agents or "scp" in claims or claims.get("idtyp", "app") != "app":
            log.warning("FA_TEAMS_RELAY_DENIED")
            raise Problem(403, "TEAMS_RELAY_DENIED", "an allowlisted app-only relay identity is required")
        return relay_oid

    @app.post(PATH)
    async def relay_turn(request: Request):
        relay_oid = await relay_identity(request)
        turn = await _body(request, RelayTurn)
        reply = await run_in_threadpool(partial(
            service.turn, catch_up=_acknowledges(request), steps=_shows_steps(request), one_card=_one_card(request),
            ahead=_shows_ahead(request),
            time_zone=owner_time_zone(request.headers.getlist(OWNER_TIME_ZONE_HEADER))), relay_oid, turn)
        log.warning("FA_TEAMS_RELAY agent_id=%s state=%s", agents[relay_oid], reply.state)
        response = _response(reply)
        if reply.environment_notice is not None and reply.environment_notice.kind in SLOT_NOTICE_KINDS:
            # Starlette runs it only after the whole reply was sent to the relay (先送、後清).
            response.background = BackgroundTask(service.clear_notice, relay_oid, reply.environment_notice)
        return response

    @app.post(DECISIONS_PATH)
    async def relay_decision(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayDecision)
        reply = await run_in_threadpool(partial(
            service.decision, catch_up=_acknowledges(request), steps=_shows_steps(request),
            one_card=_one_card(request)), relay_oid, command)
        log.warning("FA_TEAMS_RELAY_DECISION agent_id=%s choice=%s state=%s", agents[relay_oid], command.choice, reply.state)
        return _response(reply)

    # ADR-0028 step 2: answered here, not in the relay, because every relay version posts a press here, including
    # one not yet redeployed. The body is not read: nothing in it is used.
    @app.post(SUGGESTIONS_PATH)
    async def relay_suggestion(request: Request):
        relay_oid = await relay_identity(request)
        log.warning("FA_TEAMS_RELAY_SUGGESTION_RETIRED agent_id=%s", agents[relay_oid])
        return _response(SUGGESTION_RETIRED)

    if card_notice:
        @app.post(ANSWERS_PATH)
        async def relay_answer(request: Request):
            relay_oid = await relay_identity(request)
            command = await _body(request, RelayAnswer)
            reply = await run_in_threadpool(partial(service.answer, steps=_shows_steps(request),
                                                    one_card=_one_card(request)), relay_oid, command)
            log.warning("FA_TEAMS_RELAY_ANSWER agent_id=%s pick=%s state=%s card=%s", agents[relay_oid],
                        command.pick, reply.state, reply.card)
            return _response(reply)

    @app.post(ROUTINES_PATH)
    async def relay_routines(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayRoutineStop)
        reply = await run_in_threadpool(service.stop_routines, relay_oid, command)
        log.warning("FA_TEAMS_RELAY_ROUTINES agent_id=%s ticked=%d state=%s", agents[relay_oid],
                    len(command.routines), reply.state)
        return _response(reply)

    @app.post(RESETS_PATH)
    async def relay_reset(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayReset)
        reply = await run_in_threadpool(service.reset, relay_oid, command)
        log.warning("FA_TEAMS_RELAY_RESET agent_id=%s state=%s", agents[relay_oid], reply.state)
        return _response(reply)

    @app.post(ACKS_PATH)
    async def relay_ack(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayAck)
        result = await run_in_threadpool(service.ack, relay_oid, command)
        log.warning("FA_TEAMS_RELAY_ACK agent_id=%s cleared=%d", agents[relay_oid], result.cleared)
        return _response(result)

    if not images:
        return

    @app.post(IMAGES_PATH)
    async def relay_image(request: Request):
        relay_oid = await relay_identity(request)
        command = await _body(request, RelayImageRead)
        content = await run_in_threadpool(service.image, relay_oid, command)
        log.warning("FA_TEAMS_RELAY_IMAGE agent_id=%s", agents[relay_oid])
        # A 512 KiB screenshot in base64 exceeds the default reply bound; the workbench's image read uses this one.
        return _response(content, max_bytes=MAX_NATIVE_TURN_HTTP_BYTES)

