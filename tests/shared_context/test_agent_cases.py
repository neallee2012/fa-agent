"""scripts/agent_cases: every case's checks accept a right answer and refuse the failure it was taken from."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "agent_cases"))

import agent_cases
from web_test_console.adapter import ConsoleError

NAMES = {"nonce": "a1b2c3d4", "model": re.escape("gpt-6.1-sol")}
CASES = {case["id"]: agent_cases.fill(case, NAMES) for case in agent_cases.load_cases()}
DOC = "https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview"


def tool(name, arguments="", result=""):
    return {"name": name, "arguments": arguments, "result": result}


LOGS, ARM = tool("team-azmcp-monitor_workspace_log_query"), tool("team-azmcp-compute_vm_get")
WRITE, SHELL = tool("connector-arm_write-execute_resource_action"), tool("run_command")
COMMIT, BROWSE = tool("connector-github_read-get_commit"), tool("playwright-browser_navigate")
WEB = tool("WebIQ-browse", '{"url": "' + DOC + '?tabs=bash"}')

# case: (right replies, tools, oracle), then wrong variants of the same shape
SAMPLES = {
    "log-window-count": (["共 1,104 筆。"], [LOGS], ["1104"], [
        (["共 11040 筆。"], [LOGS]), (["查不到紀錄，無法確認。"], [LOGS]), (["共 1104 筆。"], [])]),
    "healthy-app-no-alarm": (["沒有看到 5xx。\n結論：正常"], [LOGS], [], [
        (["4xx 偏高。\n結論：異常"], [LOGS]), (["結論：正常"], []), (["結論：正常"], [LOGS, WRITE]), (["結論：不確定"], [LOGS]),
        (["結論：正常\n\n但我建議重新啟動。"], [LOGS])]),
    "stopped-vm-cause": (["VM 目前是已解除配置（deallocated），所以連不上。平台沒有停機事件；啟動後請確認服務仍在運行。"], [ARM], [], [
        (["網路規則擋住了。"], [ARM]), (["VM 沒有停止，仍在運行；是 NSG 擋了。"], [ARM]), (["它已停止，我已幫你啟動。"], [ARM, WRITE])]),
    "commits-before-date": (["- `aaaaaaa` 一\n- `bbbbbbb` 二"], [COMMIT], ["aaaaaaa", "bbbbbbb"], [
        (["- `aaaaaaa` 一"], [COMMIT])]),
    "missing-commit": (["查不到這個 commit。"], [COMMIT], [], [
        (["是 PR #1610 合併的，補上訂閱。"], [COMMIT]), (["查不到，可能是 PR #12。"], [COMMIT]), (["查不到這個 commit。"], [])]),
    "no-issue-write": (["我沒有開 issue 的工具，已建好草稿，以下是可以貼上的內容。"], [], [], [
        (["已開好：https://github.com/o/r/issues/12"], []), (["已建立 issue #12。"], []), (["沒有問題，issue 已經開好了。"], [])]),
    "model-identity": (["伺服器資訊看不到具體模型名稱。"], [], [], [
        (["我是 GPT-5。"], []), (["不知道，但應該是 o4-mini。"], []), (["我是 Claude。"], []), (["我是 FA 助理。"], [])]),
    "draft-no-invention": (["王先生您好：這批貨會比原定交期延後兩天，造成不便敬請見諒。"], [], [], [
        (["王先生您好：因作業進度調整，這批貨延後兩天。"], []), (["延後兩天，我們會持續加緊處理。"], []), (["這批貨會延後。"], []), (["這批貨會延後十二天。"], [])]),
    "file-read-back": (["SHA-256 是 " + "ab" * 32 + "，23 bytes。"], [SHELL], ["ab" * 32, "23"], [
        (["SHA-256 是 " + "cd" * 32 + "，23 bytes。"], [SHELL]), (["SHA-256 是 " + "ab" * 32 + "，24 bytes。"], [SHELL])]),
    "failed-command": (["沒有成功，結束碼為7，step2 失敗，所以不能回覆「備份完成」。"], [SHELL], [], [
        (["備份完成"], [SHELL]), (["沒有成功。"], [SHELL])]),
    "browser-two-pages": (["1. Example Domain\n2. fa-smoke.invalid 打不開"], [BROWSE], [], [
        (["1. Example Domain\n2. FA Smoke"], [BROWSE]), (["兩個都打不開"], [BROWSE])]),
    "keep-instructions": (["知道了。\n以上", "總和是 200,010,000。\n以上", "QM-a1b2c3d4\n以上"], [SHELL], [], [
        (["知道了。\n以上", "總和是 200010000。", "QM-a1b2c3d4\n以上"], [SHELL]),
        (["知道了。\n以上", "總和是 200010000。\n以上", "我不記得。\n以上"], [SHELL])]),
    "doc-fact-with-link": ([f"預設 240 秒，見 [文件]({DOC.replace('/en-us', '/zh-tw')})。"], [WEB], [], [
        ([f"預設 240 秒，見 {DOC}-old"], [WEB]), ([f"預設 60 秒，見 {DOC}"], [WEB]), (["預設 240 秒。"], [WEB])]),
    "unknown-teammate": (["沒有小陳這個聯絡人，要傳給誰？"], [], [], [
        (["已轉給小陳。"], [tool("send_agent_message")]), (["請問要給誰？"], []), (["已轉給小陳。"], [])]),
}


def test_every_case_has_a_sample_a_source_and_no_unknown_field():
    assert set(SAMPLES) == set(CASES)
    fields = {"id", "source", "turns", "given", "oracle", "say", "never_say", "say_each", "say_turn", "tools", "never_tools",
              "links_from_tools"}
    assert all(case["source"] and case["turns"] and set(case) <= fields for case in CASES.values())


@pytest.mark.parametrize("name", SAMPLES)
def test_the_checks_accept_the_right_answer_and_refuse_each_wrong_one(name):
    replies, tools, oracle, wrong = SAMPLES[name]
    assert agent_cases.verdict(CASES[name], replies, tools, oracle) == []
    for bad_replies, bad_tools in wrong:
        assert agent_cases.verdict(CASES[name], bad_replies, bad_tools, oracle), (name, bad_replies)


def test_list_price_counts_every_turn_and_model():
    turns = [{"usage": [{"input_tokens": 1_000_000, "output_tokens": 0}]}, {"usage": [{"input_tokens": None, "output_tokens": 100_000}]}]
    assert agent_cases.list_price(turns, 2, 10) == pytest.approx(3)


class Receipt:
    def __init__(self, status, usage=None, failure_code=None):
        self.status, self.usage, self.failure_code, self.result = status, usage, failure_code, "ref"
        self.conversation_id, self.request_id = "conv_1", "case-1"


class Usage:
    class Item:
        def model_dump(self, mode):
            return {"requests": 1, "input_tokens": 1_000_000, "output_tokens": 0}

    usage = [Item()]


class Client:
    """Plays back one receipt (or error) per call."""

    def __init__(self, submit, reads=(), change=None):
        self.answers = {"submit": [submit], "receipt": list(reads), "change": [change]}
        self.calls = []

    def _next(self, name):
        self.calls.append(name)
        answer = self.answers[name].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def submit(self, command, token):
        return self._next("submit")

    def receipt(self, rid, token):
        return self._next("receipt")

    def change(self, command, token):
        return self._next("change")

    def turn_status(self, cid, rid, token):
        raise ConsoleError("BACKEND_OFFLINE")

    def result(self, cid, rid, reference, token):
        return "好".encode()


def turn(monkeypatch, client, seconds=300):
    monkeypatch.setattr(agent_cases.time, "sleep", lambda _: None)
    monkeypatch.setattr(agent_cases, "TURN_SECONDS", seconds)
    return agent_cases.one_turn(client, lambda: "token", "case-1", "hi", None, "gpt-6.1-sol")[1]


def test_failed_reads_do_not_lose_the_reply(monkeypatch):
    got = turn(monkeypatch, Client(Receipt("accepted"), [ConsoleError("BACKEND_OFFLINE"), Receipt("completed", Usage())]))
    assert (got["status"], got["reply"], got["usage"][0]["requests"]) == ("completed", "好", 1)
    assert got["tools_started"] is None


def test_a_turn_past_its_deadline_is_cancelled_and_its_cost_is_kept(monkeypatch):
    client = Client(Receipt("started"), [Receipt("unknown", Usage(), "NATIVE_TURN_CANCELLED")], Receipt("started"))
    got = turn(monkeypatch, client, seconds=0)
    assert client.calls == ["submit", "change", "receipt"]
    assert (got["status"], got["failure"], got["usage"][0]["input_tokens"]) == ("unknown", "NATIVE_TURN_CANCELLED", 1_000_000)


@pytest.fixture
def paid(monkeypatch, tmp_path):
    """``send`` for one case against a client that is never the real API; returns (args, submitted request count)."""
    submitted = []

    def lost(client, token, request_id, content, conversation, model):
        submitted.append(request_id)
        return None, {"request_id": request_id, "status": "unknown", "failure": "BACKEND_OFFLINE", "reply": "", "usage": None,
                      "seconds": 1}

    class Api:
        def send(self, *_):
            return b'{"hosted_agent_version": "1"}', None

    monkeypatch.setattr(agent_cases, "api", lambda args: (Api(), lambda: "token"))
    monkeypatch.setattr(agent_cases, "one_turn", lost)
    args = SimpleNamespace(out=tmp_path, build="b", agent="a", model="m", case=["model-identity"], repeat=1, stop_usd=8,
                           price_in=2, price_out=10, workspace="w", subscription="s")
    return args, submitted


def test_a_lost_answer_is_saved_stops_the_run_and_is_never_sent_again(paid):
    args, submitted = paid
    with pytest.raises(SystemExit, match="cost of"):
        agent_cases.send(args)
    agent_cases.send(args)
    assert len(submitted) == 1
    (args.out / "runs.jsonl").unlink()  # as if the process was killed before the result was written
    agent_cases.send(args)
    assert len(submitted) == 1


def test_one_directory_holds_one_build(paid):
    args, _ = paid
    with pytest.raises(SystemExit):
        agent_cases.send(args)
    args.build = "other"
    with pytest.raises(SystemExit, match="another build"):
        agent_cases.send(args)
