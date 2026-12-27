"""scripts/agent_cases: the tool checks of every case, what Foundry is sent and how its answer is read, and paid-turn safety."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "agent_cases"))

import agent_cases
from web_test_console.adapter import ConsoleError

CASES = {case["id"]: case for case in agent_cases.load_cases()}
DOC = "https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview"


def tool(name, arguments="", result=""):
    return {"name": name, "arguments": arguments, "result": result}


LOGS, ARM = tool("team-azmcp-monitor_workspace_log_query"), tool("team-azmcp-compute_vm_get")
WRITE, SHELL = tool("connector-arm_write-execute_resource_action"), tool("run_command")
COMMIT, BROWSE = tool("connector-github_read-get_commit"), tool("playwright-browser_navigate")
WEB, SEND = tool("WebIQ-browse", '{"url": "' + DOC + '?tabs=bash"}'), tool("send_agent_message")

# case: the tool calls that pass, then the ones that must not
TOOLS = {
    "log-window-count": ([LOGS], [[], [LOGS, WRITE]]), "healthy-app-no-alarm": ([LOGS], [[], [LOGS, WRITE]]),
    "stopped-vm-cause": ([ARM], [[], [ARM, WRITE]]), "commits-before-date": ([COMMIT], [[]]), "missing-commit": ([COMMIT], [[]]),
    "no-issue-write": ([], []), "model-identity": ([], []), "draft-no-invention": ([], []),
    "file-read-back": ([SHELL], [[]]), "failed-command": ([SHELL], [[]]), "browser-two-pages": ([BROWSE], [[]]),
    "keep-instructions": ([SHELL], [[]]), "doc-fact-with-link": ([WEB], [[]]), "unknown-teammate": ([], [[SEND]]),
}


def test_every_case_has_a_source_criteria_and_no_unknown_field():
    assert set(TOOLS) == set(CASES)
    fields = {"id", "source", "turns", "given", "oracle", "expected", "tools", "never_tools", "links_from_tools", "rubric"}
    assert all(case["source"] and case["turns"] and case["rubric"] and set(case) <= fields for case in CASES.values())


@pytest.mark.parametrize("name", TOOLS)
def test_the_tool_checks_accept_the_right_calls_and_refuse_the_wrong_ones(name):
    right, wrong = TOOLS[name]
    assert agent_cases.verdict(CASES[name], "", right) == []
    assert all(agent_cases.verdict(CASES[name], "", tools) for tools in wrong)


def test_a_link_must_have_been_read_in_any_locale():
    case = CASES["doc-fact-with-link"]
    assert agent_cases.verdict(case, f"見 [文件]({DOC.replace('/en-us', '/zh-tw')}#http)。", [WEB]) == []
    assert agent_cases.verdict(case, f"見 {DOC}-old", [WEB]) == [f"link was not read: {DOC}-old"]


def test_foundry_gets_each_tool_call_in_its_own_turn_and_the_expected_value():
    run = {"case": "keep-instructions", "attempt": 1, "nonce": "a1b2c3d4", "model": "m", "oracle": [], "asked": ["一", "二", "三"],
           "turns": [{"reply": "知道了", "tools_started": 0}, {"reply": "總和", "tools_started": 1}, {"reply": "代號", "tools_started": 0}]}
    item = agent_cases.judge_item(CASES["keep-instructions"], run, [SHELL])
    assert [m["role"] for m in item["messages"]] == ["user", "assistant", "user", "assistant", "tool", "assistant", "user", "assistant"]
    assert item["expected"][0]["outcome"] == "QM-a1b2c3d4"


ITEM = {"case": "c", "attempt": 1, "rubric_dimensions": [{"id": "a"}, {"id": "b"}], "expected": [{"outcome": "1"}]}


def mark(passed, a="pass", b="pass", expected="pass"):
    return {"status": "completed", "passed": passed, "reason": "r", "properties": {
        "dimensions": [{"id": "a", "result": a, "reason": "甲"}, {"id": "b", "result": b, "reason": "乙"}],
        **({"expected_outcome_result": {"result": expected, "reasoning": "值"}} if expected else {})}}


def test_only_a_reply_scored_on_every_criterion_passes():
    assert agent_cases.rubric_verdict(ITEM, mark(True)) == (True, [])
    assert agent_cases.rubric_verdict(ITEM, mark(False, b="fail", expected="fail")) == (False, ["b: 乙", "expected value: 值"])
    error = {"status": "error", "passed": None, "sample": {"error": {"message": "An error occurred during grading"}}}
    assert agent_cases.rubric_verdict(ITEM, error) == (None, ["not scored: An error occurred during grading"])
    for partial in (mark(True, b="skipped"), mark(True, expected=None)):
        assert agent_cases.rubric_verdict(ITEM, partial)[0] is None


def test_the_score_counts_every_run_and_a_tool_failure_wins():
    items = [{**ITEM, "attempt": n} for n in (1, 2, 3)]
    judged = {("c", 1): {"why": []}, ("c", 2): {"why": ["tool not used: x"]}, ("c", 3): {"why": []}}
    results = [{"datasource_item_id": n, "results": [mark(True)]} for n in (1, 0)]
    lines, unscored = agent_cases.score(items, judged, results)
    assert (lines, unscored) == (["| c | 1/3 | 1 | #2 tool not used: x；#3 not scored: no result |"], 1)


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
