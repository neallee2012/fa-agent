"""scripts/agent_cases: the tool checks of every case, what Foundry is sent and how its answer is read, and paid-turn safety."""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "agent_cases"))

import agent_cases
import shared_context.behavior_agent_versions as versions
from shared_context.behavior_private_memory import unavailable_reason
from shared_context.native_assembly import AssemblyPart, NativeAssembly
from shared_context.native_private_memory import NativePrivateMemory
from shared_context.native_team_memory import NativeTeamMemory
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


def assembled(private=("omitted", "not_configured"), team=("omitted", "not_configured")):
    return NativeAssembly(state="recorded", parts=(
        AssemblyPart(name="user_prompt", state="included"),
        *(AssemblyPart(name=name, state=state, reason=reason)
          for name, (state, reason) in (("private_memory", private), ("team_memory", team)))))


class Receipt:
    observed_assembly = assembled()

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
    assert not agent_cases.ran_with_memory(got)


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


@pytest.mark.parametrize("assembly", [
    assembled(private=("included", None)), assembled(team=("included", "partial_search")),
    assembled(private=("omitted", "no_results")),  # nothing was read, but this turn is saved for the next one
    NativeAssembly(state="partial", reason="item_bound")])
def test_a_turn_not_shown_to_be_without_memory_counts_as_with_memory(assembly):
    turn = {"status": "completed", "memory": agent_cases.memory(SimpleNamespace(observed_assembly=assembly))}
    assert agent_cases.ran_with_memory(turn)


def test_an_unfinished_turn_counts_as_with_memory_only_when_it_had_some(capsys):
    early, late = ({"status": "unknown", "memory": {"private_memory": reason, "team_memory": reason}}
                   for reason in ("not_reached", "included"))
    assert [agent_cases.ran_with_memory(turn) for turn in (early, late, {"status": "unknown", "memory": None})] == [
        False, True, False]
    agent_cases.warn_of_memory([{"turns": [early]}])
    assert not capsys.readouterr().out
    agent_cases.warn_of_memory([{"turns": [early, late]}, {"turns": [{"status": "completed"}]}, {"turns": [early]}])
    assert "2 of 3 runs had long-term memory" in capsys.readouterr().out


def test_send_stops_at_the_first_run_with_memory_and_never_adds_to_it(paid, monkeypatch):
    args, submitted = paid
    args.repeat = 3

    def remembered(client, token, request_id, content, conversation, model):
        submitted.append(request_id)
        return "conv_1", {"request_id": request_id, "status": "completed", "failure": None, "reply": "好", "usage": [],
                          "memory": {"private_memory": "included", "team_memory": "not_configured"}, "seconds": 1}

    monkeypatch.setattr(agent_cases, "one_turn", remembered)
    for _ in range(2):
        with pytest.raises(SystemExit, match="long-term memory"):
            agent_cases.send(args)
    assert len(submitted) == 1 == len(agent_cases.rows(args.out / "runs.jsonl"))


MEMORY = {"FA_PRIVATE_MEMORY_STORE": "store", "FA_MEMORY_EXTRACTION_MODEL": "m", "FA_TEAM_MEMORY_ENABLED": "1"}


class Foundry:
    """One assistant whose version 7 has memory; a created version is active at once."""

    endpoint = "https://account.services.ai.azure.com/api/projects/p"

    def __init__(self):
        self.versions, self.served = [], "7"
        self.create_version("a", metadata={"fa_build": "b" * 64}, definition={
            "kind": "hosted", "image": "i", "environment_variables": {"FA_NATIVE_TURNS": "foundry-native-v3", **MEMORY}})

    def create_version(self, name, *, definition, metadata):
        self.versions.append({"name": name, "version": str(7 + len(self.versions)), "status": "active", "metadata": metadata,
                              "definition": copy.deepcopy(definition), "agent_guid": "guid",
                              "instance_identity": {"principal_id": "oid"}})

    def list_versions(self, name):
        return copy.deepcopy(self.versions)

    def get_version(self, name, version):
        return copy.deepcopy(self.versions[int(version) - 7])

    def get_agent(self, name):
        return {"name": name, "state": "enabled", "versions": {"latest": self.versions[-1]}, "agent_endpoint": {"protocol_configuration": {}, "version_selector": {
            "version_selection_rules": [{"type": "FixedRatio", "agent_version": self.served, "traffic_percentage": 100}]}}}

    def update_route(self, name, endpoint):
        self.served = endpoint["version_selector"]["version_selection_rules"][0]["agent_version"]


@pytest.fixture
def foundry(monkeypatch):
    monkeypatch.setattr(versions, "_POLL_SECONDS", 0)
    return Foundry()


def test_memory_off_routes_to_a_copy_without_the_store_and_memory_on_routes_back(foundry):
    for _ in range(2):  # the second time reuses the copy
        agent_cases.switch_memory(foundry, "a")
        assert foundry.served == "8"
        with pytest.raises(SystemExit, match="already runs with memory off"):
            agent_cases.switch_memory(foundry, "a")
        agent_cases.switch_memory(foundry, "a", "7")
        assert foundry.served == "7"
    with pytest.raises(SystemExit, match="already runs with memory on"):
        agent_cases.switch_memory(foundry, "a", "7")
    assert len(foundry.versions) == 2
    original, bare = (foundry.get_version("a", number)["definition"] for number in ("7", "8"))
    environment = {**bare.pop("environment_variables"), "FOUNDRY_AGENT_NAME": "a",
                   "FOUNDRY_PROJECT_ENDPOINT": foundry.endpoint}
    assert original.pop("environment_variables") == {"FA_NATIVE_TURNS": "foundry-native-v3", **MEMORY}
    assert original == bare
    for kind in (NativePrivateMemory, NativeTeamMemory):
        assert kind.from_environment(None, environ=environment) is None
        assert kind.from_environment(None, environ={**environment, **MEMORY}) is not None
    for backend in ("foundry", "cosmos"):
        assert unavailable_reason({**environment, "FA_MEMORY_BACKEND": backend}) in agent_cases.MEMORY_OFF


def test_memory_on_goes_back_to_the_named_version_even_when_an_older_copy_was_reused(foundry):
    agent_cases.switch_memory(foundry, "a")
    definition = foundry.get_version("a", "7")["definition"]
    definition["environment_variables"]["FA_PRIVATE_MEMORY_STORE"] = "newer"
    foundry.create_version("a", metadata={"fa_build": "b" * 64}, definition=definition)
    foundry.served = "9"
    agent_cases.switch_memory(foundry, "a")
    assert foundry.served == "8"
    foundry.versions[1]["definition"]["container_protocol_versions"] = []  # a default the service may add on read
    agent_cases.switch_memory(foundry, "a", "9")
    assert foundry.served == "9"


def test_an_assistant_that_serves_latest_is_pinned_to_the_copy(foundry, capsys):
    foundry.served = "@latest"
    agent_cases.switch_memory(foundry, "a")
    assert foundry.served == "8"
    assert "memory-on --version 7" in capsys.readouterr().out


def test_a_version_published_meanwhile_is_never_routed_away_from(foundry, monkeypatch):
    create = foundry.create_version

    def deployed(name, **version):
        create(name, **version)
        foundry.served = "9"

    monkeypatch.setattr(foundry, "create_version", deployed)
    with pytest.raises(SystemExit, match="published meanwhile"):
        agent_cases.switch_memory(foundry, "a")
    assert foundry.served == "9"
    foundry.served = "8"
    foundry.versions[-1]["definition"]["image"] = "deployed while memory was off"
    with pytest.raises(SystemExit, match="is not version 7 without memory"):
        agent_cases.switch_memory(foundry, "a", "7")
    assert foundry.served == "8"
