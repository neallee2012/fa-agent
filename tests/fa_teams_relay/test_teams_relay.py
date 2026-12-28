"""The relay's real ASGI app (Foundry Activity host) against a fake FA API and a fake Bot Connector; no Azure, Teams or
model. Run with the relay's pinned packages (src/fa-teams-relay/requirements.txt) plus pytest."""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from microsoft_agents.activity import ResourceResponse
from starlette.testclient import TestClient

SOURCE = Path(__file__).resolve().parents[2] / "src" / "fa-teams-relay" / "main.py"
spec = importlib.util.spec_from_file_location("fa_teams_relay_main", SOURCE)
relay_main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay_main)

API = "https://fa-api.example.test"
AUDIENCE = "api://00000000-0000-4000-8000-0000000000aa"
OWNER = "0e0e0e0e-0000-4000-8000-0000000000bb"
CHAT = "a:teams-chat"
# Group chat and channel conversation IDs (built in parts: the public export scans for literal Teams IDs).
GROUP = "19:" + "0" * 32 + "@thread" + ".v2"
CHANNEL = "19:" + "0" * 32 + "@thread" + ".tacv2"
TENANT = "0e0e0e0e-0000-4000-8000-0000000000dd"


class Credential:
    async def get_token(self, scope):
        assert scope == AUDIENCE + "/.default"
        return SimpleNamespace(token="synthetic-relay-token")


class FakeApi:
    """The FA API route: answers each POST with the next scripted reply (the last one repeats); None drops it."""

    def __init__(self, *replies):
        self.replies, self.posts, self.paths, self.acks, self.steps, self.one_cards = list(replies), [], [], [], [], []
        self.aheads = []

    def __call__(self, request):
        self.paths.append(request.url.path)
        self.acks.append(request.headers.get_list("x-fa-relay-ack"))
        self.steps.append(request.headers.get_list("x-fa-relay-steps"))
        self.one_cards.append(request.headers.get_list("x-fa-relay-one-card"))
        self.aheads.append(request.headers.get_list("x-fa-relay-ahead"))
        self.posts.append((request.headers["authorization"], json.loads(request.content)))
        reply = self.replies[0] if len(self.replies) == 1 else self.replies.pop(0)
        if reply is None:
            raise httpx.ConnectError("synthetic unreachable API", request=request)
        return httpx.Response(reply[0], json=reply[1])


class Clock:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Connector:
    """Where the adapter hands activities to the Bot Connector; activity types in ``fail`` raise instead, "final"
    fails only a message that closes a stream and "update" every card update. ``script`` plays the next card updates:
    "fail" raises, "hang" never answers. ``at`` is the clock reading of each update Teams took."""

    def __init__(self, clock):
        self.sent, self.fail, self.updates, self.script, self.at, self.clock = [], set(), [], [], [], clock

    async def update(self, context, activity):
        step = self.script.pop(0) if self.script else None
        if "update" in self.fail or step == "fail":
            raise RuntimeError("synthetic Bot Connector failure")
        if step == "hang":
            await asyncio.sleep(30)
        self.updates.append(activity)
        self.at.append(self.clock())
        return ResourceResponse(id=activity.id)

    async def __call__(self, context, activities):
        for activity in activities:
            if activity.type in self.fail or "final" in self.fail and activity.type == "message" and streams(activity):
                raise RuntimeError("synthetic Bot Connector failure")
            self.sent.append(activity)
        return [ResourceResponse(id="sent-%d" % len(self.sent)) for _ in activities]

    def texts(self):
        return [activity.text for activity in self.sent if activity.type == "message"]


def running(text="這一輪還在跑，完成後結果在工作台。"):
    return 200, {"state": "running", "text": text}


# An API older than catch-up answers this; the relay shows it as it is and promises nothing more.
STILL_RUNNING = running()[1]["text"]
UNCONFIRMED = "暫時無法確認助理有沒有收到；請先到工作台查看，再決定要不要重傳。"
NOT_DISPATCHED = 200, {"state": "running", "text": STILL_RUNNING, "not_dispatched": True}
# Polls at 0, 3, ..., 279 s: the last one leaves less than POLL_SECONDS before the 280 s bound.
POLLS, SLEPT = 94, 279


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    clients = []

    def start(*replies, reference=False):
        fake, clock = FakeApi(*replies), Clock()
        connector = Connector(clock)
        api = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(fake))
        host = relay_main.build_app(api, reference=reference, clock=clock, sleep=clock.sleep)
        host.adapter.send_activities = connector
        host.adapter.update_activity = connector.update
        client = TestClient(host).__enter__()
        clients.append(client)

        def say(text="今天的待辦？", *, activity="act-1", user=OWNER, conversation=CHAT, kind="personal",
                attachments=None, tenant=TENANT, value=None, reply_to=None):
            connector.sent.clear()
            connector.updates.clear()
            connector.at.clear()
            body = {"type": "message", "id": activity, **({} if text is None else {"text": text}), "channelId": "msteams",
                    "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"},
                    "recipient": {"id": "28:relay"}, "conversation": {
                        "id": conversation, "conversationType": kind, **({"tenantId": tenant} if tenant else {})},
                    **({} if attachments is None else {"attachments": attachments}),
                    **({} if value is None else {"value": value}),
                    **({} if reply_to is None else {"replyToId": reply_to})}
            response = client.post("/activity/messages", json=body,
                                   headers={} if user is None else {"x-agent-user-id": user})
            assert response.status_code == 202, response.text
            assert connector.sent[0].type == "typing" or "typing" in connector.fail
            replies = connector.texts()
            assert len(replies) <= 1
            return replies[0] if replies else None

        return SimpleNamespace(say=say, fake=fake, clock=clock, connector=connector)

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def test_owner_gets_the_reply_and_the_api_gets_the_teams_identity(chat):
    case = chat((200, {"state": "done", "text": "三件事。"}))
    assert case.say() == "三件事。"
    assert case.fake.posts == [("Bearer synthetic-relay-token", {
        "activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER, "text": "今天的待辦？"})]
    assert case.clock.sleeps == []


def test_one_timing_line_per_message(chat, capsys, caplog):
    case = chat((200, {"state": "done", "text": "三件事。"}))
    case.say()
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FA_RELAY_TIMING ")]
    assert len(lines) == 1
    assert [r.getMessage() for r in caplog.records if r.name == "fa_teams_relay"] == lines  # what App Insights keeps
    fields = dict(part.split("=", 1) for part in lines[0].split()[1:])
    assert fields["activity"] == relay_main.hashlib.sha256(b"act-1").hexdigest()[:12]
    times = [int(fields[name]) for name in ("received_ms", "first_feedback_ms", "api_final_ms", "sent_ms")]
    assert times == sorted(times)


def test_polls_the_same_body_every_three_seconds_until_a_final_state(chat):
    case = chat(running(), (503, {"error": {"code": "NATIVE_RESPONSE_UNCONFIRMED"}}), running(),
                (200, {"state": "needs_approval", "text": "這一步需要你批准，請到工作台處理，批准後結果會在工作台。"}))
    assert case.say() == "這一步需要你批准，請到工作台處理，批准後結果會在工作台。"
    assert case.clock.sleeps == [3, 3, 3]
    assert len({json.dumps(body) for _, body in case.fake.posts}) == 1 and len(case.fake.posts) == 4


def test_a_turn_longer_than_the_old_110_second_bound_still_gets_its_reply(chat):
    case = chat(*[running()] * 67, (200, {"state": "done", "text": "完成"}))
    assert case.say() == "完成"
    assert sum(case.clock.sleeps) == 201 and len(case.fake.posts) == 68


def test_the_same_activity_sent_twice_posts_the_same_body(chat):
    # The API's RID dedupe makes the second one read the first turn; the relay keeps no record of its own.
    case = chat((200, {"state": "done", "text": "三件事。"}))
    assert case.say() == case.say() == "三件事。"
    assert case.fake.posts[0] == case.fake.posts[1]


@pytest.mark.parametrize("state,text", [("busy", "Agent 正在忙，請稍後再傳。"), ("refused", "這個助理只回應它的主人。")])
def test_busy_and_refused_answer_at_once_without_resending(chat, state, text):
    case = chat((200, {"state": state, "text": text}))
    assert case.say(user="0e0e0e0e-0000-4000-8000-0000000000cc") == text
    assert len(case.fake.posts) == 1


def test_missing_caller_header_is_refused_without_calling_the_api(chat):
    case = chat((200, {"state": "done", "text": "unused"}))
    assert case.say(user=None) == "這個助理只回應它的主人。"
    assert case.fake.posts == []


def test_stops_waiting_at_280_seconds_with_the_apis_running_text(chat):
    case = chat(running())
    assert case.say() == STILL_RUNNING
    assert case.clock.now - 1000.0 < 280 and sum(case.clock.sleeps) == SLEPT
    assert len(case.fake.posts) == POLLS


@pytest.mark.parametrize("failure", [(503, {"error": {"code": "TABLE_UNAVAILABLE"}}), None])
def test_an_api_that_never_answered_2xx_says_receipt_is_unconfirmed(chat, failure):
    case = chat(failure)
    assert case.say() == UNCONFIRMED
    assert sum(case.clock.sleeps) == SLEPT and len(case.fake.posts) == POLLS


def test_api_errors_after_a_running_reply_still_say_running(chat):
    case = chat(running(), (503, {"error": {"code": "TABLE_UNAVAILABLE"}}))
    assert case.say() == STILL_RUNNING


def test_a_message_no_poll_confirmed_is_unconfirmed_never_running(chat):
    # #903: a poll that sent nothing confirms nothing, and no reply proves an earlier poll's send was not taken.
    assert chat(NOT_DISPATCHED).say() == UNCONFIRMED


@pytest.mark.parametrize("failure", [(503, {"error": {"code": "TABLE_UNAVAILABLE"}}), None])
def test_a_message_taken_once_still_says_running_whatever_later_polls_answer(chat, failure):
    assert chat(NOT_DISPATCHED, failure).say() == UNCONFIRMED
    assert chat(NOT_DISPATCHED, running(), failure).say() == STILL_RUNNING
    assert chat(running(), NOT_DISPATCHED).say() == STILL_RUNNING


def test_a_refusal_before_any_turn_is_not_retried(chat):
    case = chat((403, {"error": {"code": "BEHAVIOR_ACCESS_DENIED"}}))
    assert case.say() == UNCONFIRMED
    assert len(case.fake.posts) == 1


IMAGE = {"contentType": "image/png", "contentUrl": "https://example.test/cat.png"}
HTML = {"contentType": "text/html", "content": "<p>看這張</p>"}


@pytest.mark.parametrize("text,attachments", [("", [IMAGE]), ("看這張", [HTML, IMAGE]), ("   ", None)])
def test_a_file_image_or_empty_message_gets_the_text_only_answer_and_no_api_call(chat, text, attachments):
    case = chat((200, {"state": "done", "text": "unused"}))
    assert case.say(text, attachments=attachments) == "這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。"
    assert case.fake.posts == []


def test_the_html_copy_teams_adds_to_a_typed_message_is_still_text(chat):
    case = chat((200, {"state": "done", "text": "好。"}))
    assert case.say("看這張", attachments=[HTML]) == "好。"
    assert case.fake.posts[0][1]["text"] == "看這張"


URL = "https://learn.example.test/azure/alerts/overview?tabs=portal&view=fa-dev-long-value-1234"


@pytest.mark.parametrize("cut", ["…", "..."])
def test_a_url_teams_cut_goes_to_the_api_whole(chat, cut, capsys):
    short = URL[:60] + cut
    case = chat((200, {"state": "done", "text": "好。"}))
    html = f'<p>整理：<a href="{URL.replace("&", "&amp;")}" title="x">{short.replace("&", "&amp;")}</a>謝謝</p>'
    assert case.say(f"整理：\n{short}謝謝", attachments=[{"contentType": "text/html", "content": html}]) == "好。"
    assert case.fake.posts[0][1]["text"] == f"整理：\n{URL}謝謝"
    out = capsys.readouterr().out
    assert "FA_RELAY_SHORT_LINKS count=1 found=1 left=0" in out and "learn.example" not in out


@pytest.mark.parametrize("html", [
    None, "<p>沒有連結</p>", '<a href="https://evil.example.test/{url}">{short}</a>', "<a>{short}</a>",
    '<a href="{url} x">{short}</a>', '<a href="{cut}">{short}</a>',
    '<a href="{cut}%E2%80%A6">{short}</a>', '<a href="{cut}...">{short}</a>', '<a href="{url}">{short}</a>' * 2,
    '<a href="{url}">{short}'])
def test_a_cut_url_without_a_matching_address_stays_as_typed(chat, html):
    short = URL[:60] + "…"
    case = chat((200, {"state": "done", "text": "好。"}))
    attachments = html and [{"contentType": "text/html", "content": html.format(short=short, url=URL, cut=URL[:60])}]
    case.say(f"看 {short}", attachments=attachments)
    assert case.fake.posts[0][1]["text"] == f"看 {short}"


TITLE = "Azure 監視器警示概觀 - Azure Monitor | Microsoft Learn"


def test_a_link_teams_shows_by_its_page_title_goes_to_the_api_with_its_address(chat, capsys):
    case = chat((200, {"state": "done", "text": "好。"}))
    html = f'<p><a href="{URL.replace("&", "&amp;")}" title="x">{TITLE.replace(" - ", "&nbsp;- ")}</a>&nbsp;</p>'
    assert case.say(TITLE, attachments=[{"contentType": "text/html", "content": html}]) == "好。"
    assert case.fake.posts[0][1]["text"] == f"{TITLE} <{URL}>"
    out = capsys.readouterr().out
    assert "FA_RELAY_TITLE_LINKS found=1 left=0" in out and "learn.example" not in out and "監視器" not in out


@pytest.mark.parametrize("text,html,expected", [
    ("看 文件 和 文件說明", '<a href="{url}">文件說明</a><a href="{url}-b">文件</a>', "看 文件 <{url}-b> 和 文件說明 <{url}>"),
    ("甲 甲", '<a href="{url}">甲</a><a href="{url}-b">甲</a>', "甲 <{url}> 甲 <{url}-b>"),
    ("這裡 這裡", '<a href="{url}">這裡</a>', "這裡 這裡" + relay_main.MORE_LINKS.format(links="這裡 <{url}>")),  # which one is unknown
    ("甲\n乙", '<a href="{url}">甲<br>乙</a>', "甲\n乙 <{url}>"),
    ("好", '<blockquote><a href="{url}">舊標題</a></blockquote>好', "好"),
    ("標題", '<blockquote><a href="{url}">標題</a></blockquote><a href="{url}">標題</a>',
     "標題" + relay_main.MORE_LINKS.format(links="標題 <{url}>")),
    ("https://a.example.test/learn", '<a href="{url}">learn</a>',
     "https://a.example.test/learn" + relay_main.MORE_LINKS.format(links="learn <{url}>")),
    ("{url}", '<a href="{url}">{url}</a>', "{url}"),
    ("learn.example.test", '<a href="https://learn.example.test/">learn.example.test</a>', "learn.example.test"),
    ("寫信", '<a href="mailto:a@example.test">寫信</a>', "寫信"),
    ("看圖", '<a href="{url}"><img src="x"></a>', "看圖"),
    ("看 {cut}… 和 標題", '<a href="{url}">{cut}…</a><a href="{url}-b">標題</a>', "看 {url} 和 標題 <{url}-b>"),
])
def test_a_title_gets_its_address_in_place_or_under_the_message(text, html, expected):
    text, html, expected = (item.format(url=URL, cut=URL[:60]) for item in (text, html, expected))
    assert relay_main.full_links(text, [SimpleNamespace(content=html)]) == expected


def test_an_address_that_would_push_the_message_past_the_api_bound_is_left_out(capsys):
    item = SimpleNamespace(content=f'<a href="{URL}{"x" * 8192}">標題</a>')
    assert relay_main.full_links("標題", [item]) == "標題" + relay_main.NO_ADDRESS.format(count=1)
    full = "標題" + "x" * 8180  # no room for the note either
    assert relay_main.full_links(full, [item]) == full
    assert "FA_RELAY_TITLE_LINKS found=1 left=1" in capsys.readouterr().out


def test_a_html_copy_the_parser_refuses_does_not_cost_the_message(chat, monkeypatch):
    def refuse(self, content):
        raise AssertionError("expected name token")

    monkeypatch.setattr(relay_main.Links, "__init__", refuse)
    case = chat((200, {"state": "done", "text": "好。"}))
    assert case.say(f"看 {URL[:60]}…", attachments=[HTML]) == "好。"
    assert case.fake.posts[0][1]["text"] == f"看 {URL[:60]}…"


@pytest.mark.parametrize("extra,sent_whole", [(8192 - 2, True), (8192 - 1, False)])
def test_links_that_would_push_the_message_past_the_api_bound_stay_cut(chat, extra, sent_whole):
    short, url = URL[:60] + "…", URL + "x" * (extra - len(URL))
    case = chat((200, {"state": "done", "text": "好。"}))
    html = f'<a href="{url}">{short}</a>'
    assert case.say(short, attachments=[{"contentType": "text/html", "content": html}]) == "好。"
    assert case.fake.posts[0][1]["text"] == (url if sent_whole else short)


def test_a_bare_ampersand_in_an_address_is_not_read_as_an_entity():
    url = URL + "&timespan=PT1H&copy=1"
    assert relay_main.Links(f'<a href="{url}">{url}</a><a href="{url.replace("&", "&amp;")}">y</a>').found == [
        (url, url), ("y", url)]


def test_an_address_with_dots_of_its_own_counts_as_written_out(capsys):
    short, url = "https://github.example/o/r/comp…", "https://github.example/o/r/compare/v1...v2"
    cut = "https://example.test/pasted…"  # its address is cut too, so it stays
    item = SimpleNamespace(content=f'<a href="{url}">{short}</a> <a href="{cut}">{cut}</a>')
    assert relay_main.full_links(f"{short} 和 {cut}", [item]) == f"{url} 和 {cut}"
    assert "FA_RELAY_SHORT_LINKS count=2 found=2 left=1" in capsys.readouterr().out


def test_two_urls_cut_to_the_same_text_keep_their_order():
    short, links = URL[:40] + "…", [URL + "-a", URL + "-b"]
    html = "".join(f'<a href="{link}">{short}</a>' for link in links)
    item = SimpleNamespace(content_type="text/html", content=html)
    assert relay_main.full_links(f"{short} 和 {short}", [item]) == " 和 ".join(links)
    assert relay_main.full_links("等一下... 好…", [item]) == "等一下... 好…"


@pytest.mark.parametrize("text,expected", [
    ("每天 **9:10（台北時間）**整理", "每天 **9:10（台北時間）**\u200a整理"),
    ("設定**「重點」**：好", "設定\u200a**「重點」**：好"),
    ("v2**（新）**上線", "v2\u200a**（新）**\u200a上線"),
    ("好~~~ **a）**b", "好~~~ **a）**\u200ab"),
    ("**一）**二 **三）**四", "**一）**\u200a二 **三）**\u200a四"),
    ("**費用：**¥123，已付", "**費用：**\u200a¥123，已付"), ("**費用：**$123", None),
    ("首次為 **12 月 25 日**。", None), ("**（全部）** 好", None), ("**結論：**\n好", None), ("**粗體**接著", None),
    ("`**a）**b`", None), ("```\n**a）**b\n```", None), ("```\n**a）**b", None), ("~~~\n**a）**b\n~~~", None),
    ("- ```\n  **a）**b\n  ```", None), ("``a`b **x）**y``", None), ("x**(n+1) + y**(m)", None),
    ("(a+b)**2 - (a-b)**2 = 4ab", None), ("f(**opts) 和 g(**kw)", None), ("2**10 是 1024，**不是** 1000", None),
    ("來源為 **`*`**（任何來源），**必須**收窄", None), ("路徑 **/logs 的檔案，**不要**刪除", None),
    ("路徑 **/a，**不要**刪除 **/b", None), ("王****，是**重點**", None), ("****（x）**好", None),
    ("2**3 和 4**5", None), ("**沒有結尾）整理", None)])
def test_bold_next_to_chinese_text_gets_the_space_markdown_needs(text, expected):
    assert relay_main.bold(text) == (expected or text)


@pytest.mark.parametrize("text,expected", [
    ("網址 https://aka.ms/a，關聯 ID", "網址 <https://aka.ms/a>，關聯 ID"),
    ("見「https://a.b/c?d=1&e=2」。", "見「<https://a.b/c?d=1&e=2>」。"),
    ("(https://a.b/c)，好", "(<https://a.b/c>)，好"), ("看 https://a.b/c.。", "看 <https://a.b/c>.。"),
    ("**https://a.b/c**：好", "**<https://a.b/c>**：好"),
    ("https://a.b/1、https://a.b/2；好", "<https://a.b/1>、<https://a.b/2>；好"),
    ("https://zh.wikipedia.org/wiki/台北，好", "<https://zh.wikipedia.org/wiki/台北>，好"),
    ("https://a.b/哈利·波特，好", "<https://a.b/哈利·波特>，好"), ("https://a.b/c_，好", "<https://a.b/c_>，好"),
    ("https://a.b/dn(v=ws.11)，好", "<https://a.b/dn(v=ws.11)>，好"),
    ("https://a.b/哈利·波特 好", None), ("https://a.b/2020–21_season ok", None), ("https://a.b/ที่ ok", None),
    ("https://a.b/c 關聯", None), ("https://a.b/c, ok", None), ("https://a.b/c\n，", None), ("https://a.b/A_(台北)", None),
    ("<https://a.b/c>，好", None), ("[https://a.b/c](https://a.b/c)，好", None), ("[見「x」](https://a.b/c)，好", None),
    ("[x](https://a.b/A_(c))，好", None), ("[a [b]](https://a.b/c)，好", None),
    ("[https://a.b/…](https://a.b/c?u=https://d.e/f)，好", None), ('<a href="https://a.b/c">「好」</a>', None),
    ("`https://a.b/c，好`", None), ("```\nhttps://a.b/c，好\n```", None)])
def test_a_bare_url_ends_before_chinese_punctuation(text, expected):
    assert relay_main.as_markdown(text) == (expected or text)


@pytest.mark.parametrize("reply,space", [
    ({"state": "done"}, "\u200a"), ({"state": "needs_approval"}, "\u200a"),  # the second is a question
    ({"state": "needs_approval", "approvals": [{"code": "123456", "summary": "", "detail": None}]}, "")])
def test_a_reply_goes_out_with_its_bold_working_but_an_approval_as_it_is(chat, reply, space):
    assert chat((200, {**reply, "text": "**9:10（台北）**整理"})).say() == f"**9:10（台北）**{space}整理"


APPROVAL = ("這一步需要你批准（shell）。允許請回覆「允許 123456」，拒絕請回覆「拒絕 123456」；也可以到工作台處理。")


@pytest.mark.parametrize("text,choice", [
    ("允許 123456", "allow_once"), ("拒絕 123456", "deny"), ("  允許   123456  ", "allow_once")])
def test_the_exact_approval_command_goes_to_decisions_and_never_to_turns(chat, text, choice):
    case = chat((200, {"state": "done", "text": "三件事。"}))
    assert case.say(text) == "三件事。"
    assert case.fake.paths == ["/teams-relay/v1/decisions"]
    assert case.fake.posts == [("Bearer synthetic-relay-token", {
        "activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER, "choice": choice, "code": "123456"})]


@pytest.mark.parametrize("text", ["允許他吧", "允許 12345", "允許 1234567", "請允許 123456", "允許 123456 謝謝",
                                  "同意 123456", "允許123456", "允許 １２３４５６"])
def test_a_near_miss_is_an_ordinary_turn(chat, text):
    case = chat((200, {"state": "done", "text": "好。"}))
    assert case.say(text) == "好。"
    assert case.fake.paths == ["/teams-relay/v1/turns"]
    assert case.fake.posts[0][1]["text"] == text and "choice" not in case.fake.posts[0][1]


def test_a_decision_polls_the_same_body_every_three_seconds_until_the_turn_ends(chat):
    case = chat(running(), (503, {"error": {"code": "TABLE_UNAVAILABLE"}}), running(),
                (200, {"state": "done", "text": "已經辦好。"}))
    assert case.say("允許 123456") == "已經辦好。"
    assert case.clock.sleeps == [3, 3, 3]
    assert set(case.fake.paths) == {"/teams-relay/v1/decisions"} and len(case.fake.posts) == 4
    assert len({json.dumps(body) for _, body in case.fake.posts}) == 1


def test_a_decision_the_api_never_answered_says_unconfirmed(chat):
    case = chat(None)
    assert case.say("拒絕 123456") == UNCONFIRMED
    assert sum(case.clock.sleeps) == SLEPT


@pytest.mark.parametrize("text", [
    "這段聊天裡找不到這個代碼的批准卡，可能已經處理過或過期了。還在等你批准的，請到工作台看。", "代碼重複，請到工作台處理。",
    "這張卡已經處理過了。", "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。", APPROVAL])
def test_the_apis_fixed_decision_texts_are_returned_as_they_are(chat, text):
    case = chat((200, {"state": "failed", "text": text}))
    assert case.say("允許 123456") == text and len(case.fake.posts) == 1


NEW_CHAT = "已開新對話。先前的對話留在工作台。"


@pytest.mark.parametrize("text", ["/foundry_new_preview", "  /foundry_new_preview\n"])
def test_the_new_conversation_command_goes_to_resets_and_never_to_turns(chat, text):
    case = chat((200, {"state": "done", "text": NEW_CHAT}))
    assert case.say(text) == NEW_CHAT
    assert case.fake.paths == ["/teams-relay/v1/resets"]
    assert case.fake.posts == [("Bearer synthetic-relay-token", {
        "activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER})]


@pytest.mark.parametrize("text", ["/foundry_new_preview 請開新的", "/FOUNDRY_NEW_PREVIEW", "foundry_new_preview"])
def test_other_text_never_asks_for_a_new_conversation(chat, text):
    case = chat((200, {"state": "done", "text": "好。"}))
    assert case.say(text) == "好。"
    assert case.fake.paths == ["/teams-relay/v1/turns"]


def test_an_api_without_the_resets_route_says_unconfirmed(chat):
    case = chat((404, {"detail": "Not Found"}))
    assert case.say("/foundry_new_preview") == UNCONFIRMED and len(case.fake.posts) == 1


CAUGHT_UP = "先前的回覆：\n「今天的待辦？」\n三件事。\n\n——\n好。"
RIDS = ["tr-" + "2" * 40, "tr-" + "1" * 40]


def test_a_reply_carrying_earlier_replies_is_acknowledged_after_it_is_sent(chat):
    case = chat(running(), (200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}), (200, {"cleared": 2}))
    assert case.say("下一步？", activity="act-2") == CAUGHT_UP
    assert case.fake.paths == ["/teams-relay/v1/turns"] * 2 + ["/teams-relay/v1/acks"]
    assert case.fake.posts[-1] == ("Bearer synthetic-relay-token", {
        "chat_id": CHAT, "user_oid": OWNER, "request_ids": RIDS})


def test_a_reply_that_could_not_be_sent_is_never_acknowledged(chat, capsys):
    case = chat((200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}))
    case.connector.fail = {"message"}
    assert case.say() is None
    assert case.fake.paths == ["/teams-relay/v1/turns"]
    out = capsys.readouterr().out
    assert "FA_RELAY_SEND_FAILED error=RuntimeError" in out and " sent_ms=- " in out


def test_a_failed_typing_indicator_never_holds_back_the_reply(chat, capsys):
    case = chat((200, {"state": "done", "text": "三件事。"}))
    case.connector.fail = {"typing"}
    assert case.say() == "三件事。"
    assert " first_feedback_ms=- " in capsys.readouterr().out


def streams(activity):
    return [(item.stream_type, item.stream_sequence, item.stream_id) for item in activity.entities or ()
            if item.type == "streaminfo"]


def test_a_one_to_one_chat_shows_a_status_line_the_reply_replaces(chat):
    case = chat(running(), (200, {"state": "done", "text": "三件事。"}))
    assert case.say() == "三件事。"
    opened, reply = case.connector.sent[0], case.connector.sent[-1]
    assert (opened.text, streams(opened)) == (relay_main.WORKING, [("informative", 1, "")])
    assert streams(reply) == [("final", None, "sent-1")]


@pytest.mark.parametrize("conversation,kind", [(GROUP, "groupChat"), (CHANNEL, "channel")])
def test_other_chats_get_the_typing_indicator_and_a_plain_reply(chat, conversation, kind):
    case = chat((200, {"state": "done", "text": "三件事。"}))
    assert case.say(conversation=conversation, kind=kind) == "三件事。"
    assert not any(streams(activity) for activity in case.connector.sent)


def test_a_reply_whose_stream_was_closed_goes_out_on_its_own_and_is_acknowledged(chat, capsys):
    # The SDK's StreamingResponse would swallow a stream Teams closed and send nothing; the relay sends the reply plain.
    case = chat(running(), (200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}), (200, {"cleared": 2}))
    case.connector.fail = {"final"}
    assert case.say() == CAUGHT_UP and streams(case.connector.sent[-1]) == []
    assert case.fake.paths == ["/teams-relay/v1/turns"] * 2 + ["/teams-relay/v1/acks"]
    assert "FA_RELAY_STREAM_CLOSED error=RuntimeError" in capsys.readouterr().out


def test_a_streamed_reply_that_could_not_be_sent_at_all_is_never_acknowledged(chat, capsys):
    case = chat(running(), (200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}))
    case.connector.fail = {"message"}
    assert case.say() is None
    assert streams(case.connector.sent[0]) == [("informative", 1, "")]
    assert case.fake.paths == ["/teams-relay/v1/turns"] * 2 and "FA_RELAY_SEND_FAILED" in capsys.readouterr().out


def test_without_a_status_line_the_reply_is_plain(chat):
    case = chat((200, {"state": "done", "text": "三件事。"}))
    case.connector.fail = {"typing"}
    assert case.say() == "三件事。" and streams(case.connector.sent[-1]) == []


@pytest.mark.parametrize("failure", [None, (503, {"error": {"code": "TABLE_UNAVAILABLE"}}),
                                     (403, {"error": {"code": "TEAMS_RELAY_NOT_OWNER"}})])
def test_a_failed_acknowledgement_never_holds_back_the_reply(chat, failure):
    case = chat((200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}), failure)
    assert case.say() == CAUGHT_UP
    assert case.fake.paths == ["/teams-relay/v1/turns", "/teams-relay/v1/acks"] and case.clock.sleeps == []


def test_a_decision_reply_that_carries_earlier_replies_is_acknowledged_too(chat):
    case = chat((200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}), (200, {"cleared": 2}))
    assert case.say("允許 123456") == CAUGHT_UP
    assert case.fake.paths == ["/teams-relay/v1/decisions", "/teams-relay/v1/acks"]


def test_no_acknowledgement_without_confirm_or_after_the_wait_ends(chat):
    case = chat((200, {"state": "done", "text": "三件事。"}))
    assert case.say() == "三件事。" and case.fake.paths == ["/teams-relay/v1/turns"]
    timeout = chat(running())
    assert timeout.say() == STILL_RUNNING
    assert set(timeout.fake.paths) == {"/teams-relay/v1/turns"}


def test_every_request_from_a_one_to_one_chat_says_the_relay_acknowledges(chat):
    case = chat(running(), (200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}), (200, {"cleared": 2}))
    case.say()
    decision = chat((200, {"state": "failed", "text": "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。"}))
    decision.say("允許 123456")
    assert case.fake.acks == [["1"]] * 3 and decision.fake.acks == [["1"]]
    assert all(fake.steps == fake.one_cards == fake.acks for fake in (case.fake, decision.fake))


def test_at_the_wait_bound_the_relay_shows_the_apis_own_running_text(chat):
    # Only an API that records late replies for this relay promises the next message; the relay adds no promise.
    promise = "這一輪還在跑；完成後，回覆會附在你下一則訊息的回覆前面，也可以先到工作台看。"
    assert chat(running(promise)).say() == promise
    assert chat(running()).say("允許 123456") == STILL_RUNNING


@pytest.mark.parametrize("conversation,kind", [(GROUP, "groupChat"), (CHANNEL, "channel"), (CHAT, None),
                                               (CHAT, "Personal")],
                         ids=["group-or-copilot-window", "channel", "missing", "other-case"])
def test_only_a_personal_chat_says_the_relay_acknowledges(chat, conversation, kind):
    # Without the header the API records and adds nothing, so a group or channel never carries the owner's other replies.
    case = chat(running(), (200, {"state": "done", "text": "好。"}))
    assert case.say(conversation=conversation, kind=kind) == "好。"
    decision = chat((200, {"state": "failed", "text": "這張卡已經過期，沒有生效。還需要的話，請在這裡寫出要做什麼。"}))
    decision.say("允許 123456", conversation=conversation, kind=kind)
    assert case.fake.acks == [[], []] and decision.fake.acks == [[]]
    assert all(fake.steps == fake.one_cards == fake.acks for fake in (case.fake, decision.fake))


# ADR-0020 §1: what a proactive send needs, in the SDK reference's JSON names, and nothing else.
REFERENCE = {"serviceUrl": "https://smba.example.test/teams/", "bot": {"id": "28:relay"},
             "conversation": {"id": CHAT, "tenantId": TENANT, "conversationType": "personal"}}


def test_with_the_flag_a_one_to_one_turn_and_decision_carry_the_chat_address(chat):
    case = chat((200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS}), (200, {"cleared": 2}), reference=True)
    case.say()
    decision = chat((200, {"state": "done", "text": "好。"}), reference=True)
    decision.say("允許 123456")
    assert case.fake.posts[0][1] == {"activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER, "text": "今天的待辦？",
                                     "reference": REFERENCE}
    assert decision.fake.posts[0][1] == {"activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER,
                                         "choice": "allow_once", "code": "123456", "reference": REFERENCE}
    # The other routes' bodies are unchanged: an API of any version takes them.
    assert case.fake.paths[-1] == "/teams-relay/v1/acks" and "reference" not in case.fake.posts[-1][1]


def test_with_the_flag_a_reset_body_stays_as_it_was(chat):
    case = chat((200, {"state": "done", "text": NEW_CHAT}), reference=True)
    case.say("/foundry_new_preview")
    assert case.fake.posts[0][1] == {"activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER}


def test_without_the_flag_no_body_carries_an_address(chat):
    case = chat((200, {"state": "done", "text": "好。"}))
    case.say()
    case.say("允許 123456", activity="act-2")
    assert [body for _, body in case.fake.posts if "reference" in body] == []


@pytest.mark.parametrize("conversation,kind", [(GROUP, "groupChat"), (CHANNEL, "channel"), (CHAT, None)])
def test_with_the_flag_only_a_one_to_one_chat_sends_its_address(chat, conversation, kind):
    case = chat((200, {"state": "done", "text": "好。"}), reference=True)
    case.say(conversation=conversation, kind=kind)
    case.say("允許 123456", activity="act-2", conversation=conversation, kind=kind)
    assert [body for _, body in case.fake.posts if "reference" in body] == []


@pytest.mark.parametrize("tenant", [None, "t" * 65], ids=["missing", "too-long"])
def test_an_address_the_api_would_refuse_is_left_out_and_the_message_still_goes(chat, capsys, tenant):
    case = chat((200, {"state": "done", "text": "三件事。"}), reference=True)
    assert case.say(tenant=tenant) == "三件事。"
    assert "reference" not in case.fake.posts[0][1]
    assert "FA_RELAY_NO_REFERENCE" in capsys.readouterr().out


@pytest.mark.parametrize("value,expected", [(None, False), ("", False), ("0", False), ("1", True)])
def test_the_flag_is_off_unless_set_to_1(value, expected):
    assert relay_main.send_reference({} if value is None else {relay_main.SEND_REFERENCE_ENV: value}) is expected


@pytest.mark.parametrize("value", ["true", "yes", "2"])
def test_any_other_flag_value_stops_startup(value):
    with pytest.raises(ValueError, match=relay_main.SEND_REFERENCE_ENV):
        relay_main.send_reference({relay_main.SEND_REFERENCE_ENV: value})


# ADR-0020 §3: a card button press (Action.Submit) arrives as a message whose value is the button's data, with no text.
CARD_MESSAGE = "card-msg-1"


def press(choice="allow_once", code="123456", **extra):
    return {"fa_choice": choice, "code": code, **extra}


NO_NEWS = "如果一直沒有更新，請到工作台查看。"


def card_lines(update):
    [attachment] = update.attachments
    assert attachment.content_type == "application/vnd.microsoft.card.adaptive"
    return [run["text"] for block in attachment.content["body"] for run in block["inlines"]]


def card_buttons(update):
    """The buttons that decide; a card's others (its exact JSON, the workbench) carry no data."""
    return [(action["title"], action["data"]) for action in update.attachments[0].content.get("actions", ())
            if "data" in action]


def decided(card, text="已拒絕，這一步沒有執行。", state="done"):
    return 200, {"state": state, "text": text, **({} if card is None else {"card": card})}


@pytest.mark.parametrize("choice,typed", [("allow_once", "允許 123456"), ("deny", "拒絕 123456")])
@pytest.mark.parametrize("reference", [False, True])
def test_a_press_sends_exactly_the_body_the_typed_command_sends(chat, choice, typed, reference):
    typing = chat((200, {"state": "done", "text": "好。"}), reference=reference)
    typing.say(typed)
    pressing = chat((200, {"state": "done", "text": "好。"}), reference=reference)
    assert pressing.say(None, value=press(choice), reply_to=CARD_MESSAGE) == "好。"
    assert pressing.fake.paths == typing.fake.paths == ["/teams-relay/v1/decisions"]
    assert pressing.fake.posts == typing.fake.posts
    assert pressing.fake.acks == typing.fake.acks == [["1"]]


def test_only_the_choice_and_code_of_the_button_data_are_read(chat):
    case = chat((200, {"state": "done", "text": "好。"}))
    value = {**press(), "user_oid": "0e0e0e0e-0000-4000-8000-0000000000cc", "tool": "shell", "pending_id": "a" * 64,
             "chat_id": "a:other", "choice": "deny", "activity_id": "act-9"}
    case.say(None, value=value, reply_to=CARD_MESSAGE)
    assert case.fake.posts == [("Bearer synthetic-relay-token", {
        "activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER, "choice": "allow_once", "code": "123456"})]


@pytest.mark.parametrize("value", [
    press(code=123456), press(code="12345"), press(code="1234567"), press(code="１２３４５６"), press(code="1" * 100_000),
    press(code=None), press(choice="allow_rule"), press(choice="允許"), press(choice=["allow_once"]),
    press(choice={"allow_once": 1}), {"code": "123456"}, {"fa_choice": "deny"}, [press()], "允許 123456", 123456,
    {"action": press()}],
    ids=["int-code", "5-digits", "7-digits", "fullwidth", "oversized", "null-code", "rule", "chinese-choice",
         "list-choice", "dict-choice", "no-choice", "no-code", "list", "string", "number", "nested"])
def test_any_other_button_data_sends_nothing(chat, value):
    case = chat((200, {"state": "done", "text": "unused"}))
    assert case.say(None, value=value, reply_to=CARD_MESSAGE) == "這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。"
    assert case.fake.posts == [] and case.connector.updates == []
    assert case.say("今天的待辦？", value=value, reply_to=CARD_MESSAGE) == "unused"
    assert case.fake.paths == ["/teams-relay/v1/turns"] and case.connector.updates == []


def test_a_press_without_the_platforms_user_is_refused_without_calling_the_api(chat):
    case = chat((200, {"state": "done", "text": "unused"}))
    value = press(user_oid=OWNER)
    assert case.say(None, value=value, reply_to=CARD_MESSAGE, user=None) == "這個助理只回應它的主人。"
    assert case.fake.posts == [] and case.connector.updates == []


def test_a_typed_command_wins_over_button_data_and_other_text_does_not(chat):
    case = chat((200, {"state": "done", "text": "好。"}))
    case.say("拒絕 654321", value=press(), reply_to=CARD_MESSAGE)
    assert case.fake.posts[-1][1]["choice"] == "deny" and case.fake.posts[-1][1]["code"] == "654321"
    assert case.connector.updates == []
    for text in ("好", "/foundry_new_preview"):
        case.say(text, value=press(), reply_to=CARD_MESSAGE)
        assert case.fake.paths[-1] == "/teams-relay/v1/decisions"
        assert case.fake.posts[-1][1]["choice"] == "allow_once" and case.fake.posts[-1][1]["code"] == "123456"


@pytest.mark.parametrize("card,line", [("allowed", "✅ 已允許（代碼 123456）"), ("denied", "⛔ 已拒絕（代碼 123456）"),
                                       ("handled", "已處理過（代碼 123456）"), ("expired", "已過期（代碼 123456）")])
def test_the_pressed_card_loses_its_buttons_at_once_and_then_shows_what_the_api_decided(chat, card, line):
    case = chat(running(), decided(card))
    assert case.say(None, value=press(), reply_to=CARD_MESSAGE) == "已拒絕，這一步沒有執行。"
    working, final = case.connector.updates
    assert working.id == final.id == CARD_MESSAGE
    assert card_lines(working) == ["處理中…（代碼 123456）", NO_NEWS] and card_buttons(working) == []
    assert card_lines(final) == [line] and card_buttons(final) == []


@pytest.mark.parametrize("replies", [
    [decided(None, "這次沒有送成，請再傳一次同樣的指令。", "failed")],
    [decided(None, "這段聊天裡找不到這個代碼的批准卡，可能已經處理過或過期了。還在等你批准的，請到工作台看。", "failed")],
    [(403, {"error": {"code": "TEAMS_RELAY_DENIED"}})],
    [None],
    [decided("bogus", "好。")],
], ids=["retry", "no-card", "403", "unreachable", "unknown-card"])
def test_a_press_that_decided_nothing_gives_the_card_its_buttons_back(chat, replies):
    case = chat(*replies)
    case.say(None, value=press("deny"), reply_to=CARD_MESSAGE)
    final = case.connector.updates[-1]
    assert final.id == CARD_MESSAGE
    assert card_buttons(final) == [("允許", press("allow_once")), ("拒絕", press("deny"))]
    assert card_lines(final) == ["請按「允許」或「拒絕」（代碼 123456）。"]


def test_a_card_decided_while_its_turn_still_runs_shows_decided_at_the_first_poll_and_only_once(chat):
    case = chat((200, {"state": "running", "text": STILL_RUNNING, "card": "allowed"}))
    assert case.say(None, value=press(), reply_to=CARD_MESSAGE) == STILL_RUNNING
    assert len(case.fake.posts) == POLLS
    assert [card_lines(update) for update in case.connector.updates] == [
        ["處理中…（代碼 123456）", NO_NEWS], ["✅ 已允許（代碼 123456）"]]
    assert case.connector.at == [1000.0, 1000.0]


def test_a_denied_card_shows_it_at_the_first_poll_and_the_turns_reply_comes_as_a_message(chat):
    case = chat((200, {"state": "running", "text": STILL_RUNNING, "card": "denied"}), decided("denied", "沒有取得截圖。"))
    assert case.say(None, value=press("deny"), reply_to=CARD_MESSAGE) == "沒有取得截圖。"
    assert [card_lines(update) for update in case.connector.updates] == [
        ["處理中…（代碼 123456）", NO_NEWS], ["⛔ 已拒絕（代碼 123456）"]]


def test_a_decided_card_that_failed_to_show_while_running_is_shown_again_at_the_end(chat):
    case = chat((200, {"state": "running", "text": STILL_RUNNING, "card": "allowed"}),
                decided(None, "好。"))
    case.connector.script = [None, "fail", "fail"]
    assert case.say(None, value=press(), reply_to=CARD_MESSAGE) == "好。"
    assert [card_lines(update) for update in case.connector.updates] == [
        ["處理中…（代碼 123456）", NO_NEWS], ["✅ 已允許（代碼 123456）"]]


@pytest.mark.parametrize("later", [
    [running()],
    [running(), (409, {"error": "conflict"})],
    [decided(None, "好。")],
], ids=["poll-without-card", "4xx-after-confirmed", "final-without-card"])
def test_a_confirmed_card_state_sticks_through_later_polls_without_it(chat, later):
    case = chat((200, {"state": "running", "text": STILL_RUNNING, "card": "allowed"}), *later)
    text = case.say(None, value=press(), reply_to=CARD_MESSAGE)
    assert text != UNCONFIRMED
    assert [card_lines(update) for update in case.connector.updates] == [
        ["處理中…（代碼 123456）", NO_NEWS], ["✅ 已允許（代碼 123456）"]]
    assert all(card_buttons(update) == [] for update in case.connector.updates)


def test_a_hung_card_update_never_holds_back_the_decision_and_is_tried_twice(chat, monkeypatch, capsys):
    monkeypatch.setattr(relay_main, "WORKING_SECONDS", 0.05)
    monkeypatch.setattr(relay_main, "UPDATE_SECONDS", 0.05)
    case = chat(decided("denied"))
    case.connector.script = ["hang", "hang", None]
    assert case.say(None, value=press("deny"), reply_to=CARD_MESSAGE) == "已拒絕，這一步沒有執行。"
    assert case.fake.paths == ["/teams-relay/v1/decisions"]
    assert [card_lines(update) for update in case.connector.updates] == [["⛔ 已拒絕（代碼 123456）"]]
    assert capsys.readouterr().out.count("FA_RELAY_CARD_UPDATE_FAILED error=TimeoutError") == 2


def test_the_processing_card_bound_is_short_and_the_decided_card_bound_is_short_too():
    assert relay_main.WORKING_SECONDS <= 5 and relay_main.UPDATE_SECONDS <= 10


def test_a_press_the_api_refused_leaves_the_card_at_processing_without_buttons(chat, capsys):
    case = chat(decided(None, "這個助理只回應它的主人。", "refused"))
    assert case.say(None, value=press("deny"), reply_to=CARD_MESSAGE) == "這個助理只回應它的主人。"
    [working] = case.connector.updates
    assert card_lines(working) == ["處理中…（代碼 123456）", NO_NEWS] and card_buttons(working) == []
    assert "FA_RELAY_CARD_REFUSED" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["groupChat", "channel"])
def test_a_press_outside_a_one_to_one_chat_decides_as_typed_but_edits_no_message(chat, kind):
    case = chat(decided("allowed", "好。"))
    assert case.say(None, value=press(), reply_to=CARD_MESSAGE, kind=kind, conversation=GROUP) == "好。"
    assert case.fake.paths == ["/teams-relay/v1/decisions"] and case.connector.updates == []


def test_a_typed_command_with_a_file_gets_the_text_only_answer_as_before_buttons(chat):
    case = chat(decided("allowed", "unused"))
    assert case.say("允許 123456", attachments=[IMAGE], reply_to=CARD_MESSAGE) == "這則沒有送給助理：這裡只能傳文字，檔案和圖片請到工作台傳。"
    assert case.fake.posts == [] and case.connector.updates == []
    assert case.say("允許 123456", attachments=[HTML]) == "unused"
    assert case.fake.paths == ["/teams-relay/v1/decisions"]


def test_a_second_press_goes_to_the_api_with_its_own_activity_and_shows_the_same_result(chat):
    case = chat(decided("allowed", "三件事。"))
    first = case.say(None, value=press(), reply_to=CARD_MESSAGE, activity="act-1")
    first_card = card_lines(case.connector.updates[-1])
    second = case.say(None, value=press(), reply_to=CARD_MESSAGE, activity="act-2")
    assert first == second == "三件事。"
    assert [body["activity_id"] for _, body in case.fake.posts] == ["act-1", "act-2"]
    assert first_card == card_lines(case.connector.updates[-1]) == ["✅ 已允許（代碼 123456）"]


def test_a_failed_card_update_never_holds_back_the_reply_or_its_acknowledgement(chat, capsys):
    case = chat((200, {"state": "done", "text": CAUGHT_UP, "confirm": RIDS, "card": "allowed"}), (200, {"cleared": 2}))
    case.connector.fail = {"update"}
    assert case.say(None, value=press(), reply_to=CARD_MESSAGE) == CAUGHT_UP
    assert case.fake.paths == ["/teams-relay/v1/decisions", "/teams-relay/v1/acks"]
    out = capsys.readouterr().out
    # One try for 處理中, two for the decided card.
    assert out.count("FA_RELAY_CARD_UPDATE_FAILED error=RuntimeError") == 3 and "123456" not in out


def test_a_press_without_the_card_message_id_still_decides_and_updates_nothing(chat):
    case = chat(decided("denied"))
    assert case.say(None, value=press("deny")) == "已拒絕，這一步沒有執行。"
    assert case.fake.paths == ["/teams-relay/v1/decisions"] and case.connector.updates == []


def test_a_typed_command_updates_no_card(chat):
    case = chat(decided("allowed", "好。"))
    assert case.say("允許 123456", reply_to=CARD_MESSAGE) == "好。"
    assert case.connector.updates == []
