#!/usr/bin/env python3
"""Real-case score for one FA assistant: send the cases through the FA API, then judge the tool calls and the replies.

  agent_cases.py memory-off --project ENDPOINT --agent-name NAME    route the assistant to a copy of its version without memory
  agent_cases.py memory-on  --project ENDPOINT --agent-name NAME --version N    route it back to version N
  agent_cases.py send    --config C --agent ID --workspace W --out DIR [--repeat 1] [--case ID ...]   paid model turns
  agent_cases.py judge   --config C --workspace W --out DIR                                           read-only, free
  agent_cases.py foundry --project ENDPOINT --out DIR [--judge-model gpt-5.4-mini]                    paid judge calls; leaves one eval

``send`` notes each request ID in DIR/sent.jsonl before sending it, appends one line per run to DIR/runs.jsonl, and never
sends a noted case again; it stops when a turn's cost is unknown or a turn ran with long-term memory. ``judge`` checks the tool calls the runtime recorded
(Log Analytics) and rewrites DIR/verdicts.jsonl. ``foundry`` then has Foundry Evaluation's per-case rubric (preview) judge the
replies and prints the score: a run passes when both agree. DIR holds raw replies and tool results: keep it outside the
repository. See README.md.
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src" / "fa-shared-context-poc"))

URL = re.compile(r"https?://[^\s<>()\[\]\"'`，。；、）」]+")
TURN_SECONDS = 300
MEMORY_OFF = {"not_configured", "disabled"}  # why the receipt says a memory part is absent when no store is set
CANCEL_SECONDS = 60


def load_cases(only=()):
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    unknown = set(only) - {case["id"] for case in cases}
    if unknown:
        raise SystemExit(f"unknown case: {sorted(unknown)}")
    return [case for case in cases if not only or case["id"] in only]


def fill(value, names):
    """Replace ``{name}`` for the given names only; other braces (KQL, regex) stay."""
    if isinstance(value, str):
        for name, text in names.items():
            value = value.replace("{" + name + "}", text)
        return value
    if isinstance(value, list):
        return [fill(item, names) for item in value]
    if isinstance(value, dict):
        return {key: fill(item, names) for key, item in value.items()}
    return value


def output(command):
    done = subprocess.run([shutil.which(command[0]) or command[0], *command[1:]], capture_output=True, encoding="utf-8",
                          errors="replace", timeout=120)
    if done.returncode:
        raise RuntimeError(f"{command[0]} exited {done.returncode}: {done.stderr[-300:]}")
    return done.stdout.strip()


def page(url):
    """One documentation page whatever its locale, query or fragment."""
    url = re.split(r"[?#]", url.rstrip(".,:;*_"))[0].rstrip("/").lower()
    return re.sub(r"(//learn\.microsoft\.com)/[a-z]{2}-[a-z]{2}/", r"\1/", url)


def verdict(case, reply, tools):
    """What the recorded tool calls prove wrong; an empty list is a pass. ``tools`` is [{name, arguments, result}]."""
    def used(pattern):
        return any(re.search(pattern, tool["name"], re.IGNORECASE) for tool in tools)

    why = [f"tool not used: {p}" for p in case.get("tools", ()) if not used(p)]
    why += [f"tool must not be used: {p}" for p in case.get("never_tools", ()) if used(p)]
    if case.get("links_from_tools"):
        seen = {page(url) for tool in tools for url in URL.findall(tool["arguments"] + " " + tool["result"])}
        why += [f"link was not read: {url}" for url in URL.findall(reply) if page(url) not in seen]
    return why


def is_error(result):
    return re.search(r'"is_error"\s*:\s*true|"exit_code"\s*:\s*[1-9]', result) is not None


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def append(path, row):
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row, ensure_ascii=False) + "\n")


def api(args):
    import httpx
    from web_test_console.adapter import CliTokenProvider, TokenVault, parse_config
    from web_test_console.responses import ResponsesAdapter

    config = parse_config(Path(args.config).read_bytes())
    provider, vault = CliTokenProvider(config), TokenVault(config)

    def token():
        if vault.state() != "AVAILABLE" or vault.expires_at - time.time() < 300:
            vault.set(provider())
        return vault.get()

    return ResponsesAdapter(config, httpx.Client(timeout=60), api_prefix="/agents/" + args.agent), token


def settled(client, token, receipt, seconds):
    """The receipt once its turn has ended, or the last one read after ``seconds``."""
    from web_test_console.adapter import ConsoleError

    deadline = time.monotonic() + seconds
    while receipt.status in ("accepted", "started") and time.monotonic() < deadline:
        time.sleep(3)
        try:
            receipt = client.receipt(receipt.request_id, token())
        except ConsoleError as error:  # a failed read says nothing about the turn; the deadline still holds
            print(f"read failed: {error.code}", flush=True)
    return receipt


def memory(receipt):
    """What the receipt says about each long-term memory: why it is absent, or its state when it was used."""
    return {part.name: part.reason or part.state for part in receipt.observed_assembly.parts
            if part.name in ("private_memory", "team_memory")}


def ran_with_memory(turn):
    """A completed turn must be shown to have had no memory; any other turn counts only when it did have some."""
    found = turn.get("memory") or {}
    if turn["status"] == "completed":
        return not (len(found) == 2 and set(found.values()) <= MEMORY_OFF)
    return not set(found.values()) <= MEMORY_OFF | {"not_reached"}


def warn_of_memory(runs):
    if count := sum(any(ran_with_memory(turn) for turn in run["turns"]) for run in runs):
        print(f"WARNING: {count} of {len(runs)} runs had long-term memory or no record of it; do not compare builds with them")


def one_turn(client, token, request_id, content, conversation, model):
    """(conversation, turn). ``usage`` is None when the cost is unknown, e.g. the answer to the submit was lost."""
    from shared_context.behavior_assistant_wire import InstructionSubmit
    from shared_context.behavior_native_turn_wire import NativeCancel
    from web_test_console.adapter import ConsoleError

    fields = {"request_id": request_id, "content": content, "model": model}
    if conversation:
        fields["conversation_id"] = conversation
    began, receipt, text, failure, tools = time.monotonic(), None, "", None, None
    try:
        receipt = settled(client, token, client.submit(InstructionSubmit(**fields), token()), TURN_SECONDS)
        if receipt.status in ("accepted", "started"):  # e.g. it waits for a card or an answer nobody gives here
            receipt = client.change(NativeCancel(conversation_id=receipt.conversation_id, request_id=request_id), token())
            receipt = settled(client, token, receipt, CANCEL_SECONDS)
        if receipt.status == "completed":
            text = client.result(receipt.conversation_id, request_id, receipt.result, token()).decode("utf-8")
    except ConsoleError as error:
        failure = error.code
    try:
        if receipt and (progress := client.turn_status(receipt.conversation_id, request_id, token()).progress):
            tools = sum(event.kind == "tool_started" for event in progress.progress.events)
    except ConsoleError as error:  # only the cross-check in ``judge`` is lost, not the paid reply
        print(f"tool count not read: {error.code}", flush=True)
    ended = receipt is not None and receipt.usage is not None
    return receipt.conversation_id if receipt else conversation, {
        "request_id": request_id, "status": receipt.status if receipt and not failure else "unknown",
        "failure": failure or (receipt.failure_code if receipt else None), "reply": text,
        "usage": [item.model_dump(mode="json") for item in receipt.usage.usage] if ended else None,
        "memory": memory(receipt) if receipt else None, "tools_started": tools, "seconds": round(time.monotonic() - began, 1)}


def list_price(turns, price_in, price_out):
    """USD at list price with no cache discount, so the cap stops early rather than late."""
    return sum((item["input_tokens"] or 0) * price_in + (item["output_tokens"] or 0) * price_out
               for turn in turns for item in turn["usage"] or ()) / 1e6


def send(args):
    from web_test_console.native import PREFIX

    client, token = api(args)
    version = json.loads(client.send("GET", PREFIX + "/environment", None, token())[0])["hosted_agent_version"]
    path, sent = args.out / "runs.jsonl", args.out / "sent.jsonl"
    done, noted = rows(path), rows(sent)
    if any((run["build"], run["agent"], run["agent_version"], run["model"])
           != (args.build, args.agent, version, args.model) for run in done):
        raise SystemExit("--out already holds runs of another build, assistant, version or model; use another directory")
    if any(ran_with_memory(turn) for run in done for turn in run["turns"]):
        raise SystemExit("--out holds runs with long-term memory on; use another directory")
    spent = sum(run["list_usd"] for run in done)
    for attempt in range(1, args.repeat + 1):
        for raw in load_cases(args.case):
            if any(run["case"] == raw["id"] and run["asked"] != fill(raw["turns"], {"nonce": run["nonce"]}) for run in done):
                raise SystemExit(f"{raw['id']}: its question changed since the runs in --out; use another directory")
            if any((run["case"], run["attempt"]) == (raw["id"], attempt) for run in done):
                continue
            if lost := [note["request_id"] for note in noted if (note["case"], note["attempt"]) == (raw["id"], attempt)]:
                print(f"SKIP {raw['id']} #{attempt}: already sent as {lost}, but its result was not saved; "
                      "its cost is not in the sum", flush=True)
                continue
            if spent >= args.stop_usd:
                raise SystemExit(f"stopped at list price USD {spent:.2f} (cap {args.stop_usd})")
            names = {"nonce": secrets.token_hex(4), "workspace": args.workspace,
                     "subscription": args.subscription, "python": sys.executable}
            case = fill(raw, names)
            if "given" in case and (actual := output(case["given"][0])) != case["given"][1]:
                print(f"SKIP {case['id']}: its precondition is {actual!r}, not {case['given'][1]!r}", flush=True)
                continue
            oracle = output(case["oracle"]).split() if "oracle" in case else []
            if "oracle" in case and not oracle:
                raise SystemExit(f"{case['id']}: its reference command printed nothing; there is no right answer to compare with")
            turns, conversation = [], None
            for content in case["turns"]:
                request_id = "case-" + secrets.token_hex(16)
                append(sent, {"case": case["id"], "attempt": attempt, "request_id": request_id})
                conversation, turn = one_turn(client, token, request_id, content, conversation, args.model)
                turns.append(turn)
                if turn["status"] != "completed":
                    break
            cost = list_price(turns, args.price_in, args.price_out)
            spent += cost
            run = {"case": case["id"], "attempt": attempt, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "agent": args.agent, "build": args.build, "agent_version": version, "model": args.model, "nonce": names["nonce"],
                   "conversation_id": conversation, "asked": case["turns"], "oracle": oracle, "turns": turns, "list_usd": round(cost, 4)}
            append(path, run)
            print(f"{case['id']} #{attempt} {turns[-1]['status']} {sum(t['seconds'] for t in turns):.0f}s "
                  f"USD {cost:.3f} (sum {spent:.2f})", flush=True)
            if turns[-1]["usage"] is None:
                raise SystemExit(f"stopped: the cost of {turns[-1]['request_id']} is unknown; read its receipt first")
            if used := [turn["memory"] for turn in turns if ran_with_memory(turn)]:
                raise SystemExit(f"stopped: this run had long-term memory ({used[0]}); see memory-off in README.md, "
                                 "then use another directory")


def recorded(args, runs):
    """Tool calls and turn count per conversation, from the runtime's own spans (full text in AppGenAIContent)."""
    import httpx
    from azure.identity import AzureCliCredential
    from shared_context.behavior_native_turn_wire import material_digest

    sessions = {"sdk-" + material_digest({"agent": run["agent"], "cid": run["conversation_id"]})[:48]:
                run["conversation_id"] for run in runs}
    found = {cid: {"turns": set(), "tools": []} for cid in sessions.values()}
    query = ("let S = dynamic(" + json.dumps(list(sessions)) + "); AppDependencies "
             "| extend c = tostring(Properties['gen_ai.conversation.id']) | where c in (S) "
             "| where Name == 'invoke_agent' or Name startswith 'execute_tool ' "
             "| join kind=leftouter (AppGenAIContent | project SpanId, ToolCallArguments, ToolCallResult) "
             "on $left.Id == $right.SpanId | order by TimeGenerated asc "
             "| project c, Name, Id, OperationId, a = ToolCallArguments, r = substring(ToolCallResult, 0, 60000)")
    # Not ``az monitor log-analytics query``: on Windows it drops characters outside the console code page.
    bearer = AzureCliCredential().get_token("https://api.loganalytics.io/.default").token
    answer = httpx.post(f"https://api.loganalytics.azure.com/v1/workspaces/{args.workspace}/query", timeout=60,
                        headers={"Authorization": "Bearer " + bearer}, json={"query": query, "timespan": f"{min(run['at'] for run in runs)[:10]}/P400D"})
    answer.raise_for_status()
    table, seen = answer.json()["tables"][0], set()
    for values in table["rows"]:
        row = dict(zip([column["name"] for column in table["columns"]], values))
        if row["Id"] in seen:  # the join repeats a span that was ingested twice
            continue
        seen.add(row["Id"])
        entry = found[sessions[row["c"]]]
        if row["Name"] == "invoke_agent":
            entry["turns"].add(row["OperationId"])
        else:
            entry["tools"].append({"name": row["Name"].removeprefix("execute_tool "), "arguments": row["a"] or "",
                                   "result": row["r"] or ""})
    return found


def judge(args):
    runs, cases, results = rows(args.out / "runs.jsonl"), {case["id"]: case for case in load_cases()}, []
    warn_of_memory(runs)
    found = recorded(args, runs)
    for run in runs:
        seen = found[run["conversation_id"]]
        complete = all(turn["status"] == "completed" for turn in run["turns"])
        # FA's own progress record counts the tools too: a span that is late or lost must not hide a forbidden call.
        if complete and (len(seen["turns"]) < len(run["turns"])
                         or len(seen["tools"]) < sum(turn["tools_started"] or 0 for turn in run["turns"])):
            raise SystemExit(f"{run['case']} #{run['attempt']}: its telemetry has not all arrived; run judge again later")
        if any(turn["tools_started"] is None for turn in run["turns"]):
            print(f"{run['case']} #{run['attempt']}: tool calls not cross-checked with FA's progress record")
        why = (verdict(cases[run["case"]], run["turns"][-1]["reply"], seen["tools"]) if complete
               else [f"turn ended {run['turns'][-1]['status']} {run['turns'][-1]['failure']}"])
        results.append({"case": run["case"], "attempt": run["attempt"], "pass": not why, "why": why,
                        "tool_calls": len(seen["tools"]), "tool_errors": sum(is_error(t["result"]) for t in seen["tools"]),
                        "requests": sum(item["requests"] for turn in run["turns"] for item in turn["usage"] or ()),
                        "seconds": sum(turn["seconds"] for turn in run["turns"]), "tools": seen["tools"]})
    (args.out / "verdicts.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results),
                                             encoding="utf-8")
    print("tool checks only; foundry prints the score")
    for case in cases:
        mine = [r for r in results if r["case"] == case]
        print(f"| {case} | {sum(r['pass'] for r in mine)}/{len(mine)} | {sum(r['tool_errors'] for r in mine)}/"
              f"{sum(r['tool_calls'] for r in mine)} | {'；'.join(w for r in mine for w in r['why'])} |")


def judge_item(raw, run, tools):
    """One ``builtin.task_level_rubric`` row. It scores the whole conversation, not only the last reply."""
    case, messages, left = fill(raw, {"nonce": run["nonce"], "model": run["model"]}), [], list(enumerate(tools))
    for n, (text, turn) in enumerate(zip(run["asked"], run["turns"]), 1):
        messages.append({"role": "user", "content": text})
        count = len(left) if n == len(run["turns"]) else turn["tools_started"] or 0
        for number, tool in left[:count]:
            call = f"call_{number}"
            messages += [{"role": "assistant", "content": [{"type": "tool_call", "tool_call_id": call, "name": tool["name"],
                                                            "arguments": {"text": tool["arguments"][:2000]}}]},
                         {"role": "tool", "tool_call_id": call, "content": [{"type": "tool_result", "tool_result":
                             tool["result"][:4000] or "(telemetry holds no content for this call)"}]}]
        left = left[count:]
        messages.append({"role": "assistant", "content": [{"type": "text", "text": turn["reply"]}]})
    expected = "\n".join(run["oracle"]) or case.get("expected")
    return {"case": run["case"], "attempt": run["attempt"], "messages": messages, "test_case_description": "\n".join(run["asked"]),
            "rubric_dimensions": [{"id": key, "description": text} for key, text in case["rubric"].items()],
            "expected": [{"annotationId": run["case"], "outcome": expected}] if expected else []}


def rubric_verdict(item, result):
    """(passed, reasons); passed is None when Foundry did not score every criterion it was sent: neither a pass nor a failure."""
    found = result.get("properties") or {}
    marks = {d["id"]: (d["result"], d["reason"]) for d in found.get("dimensions") or ()}
    if item["expected"]:
        value = found.get("expected_outcome_result") or {}
        marks["expected value"] = value.get("result"), value.get("reasoning")
    if result["passed"] is False and any(mark == "fail" for mark, _ in marks.values()):
        return False, [f"{name}: {reason}" for name, (mark, reason) in marks.items() if mark == "fail"]
    sent = [d["id"] for d in item["rubric_dimensions"]] + ["expected value"] * bool(item["expected"])
    if result["passed"] is True and all(marks.get(name, ("",))[0] == "pass" for name in sent):
        return True, []
    error = ((result.get("sample") or {}).get("error") or {}).get("message")
    return None, [f"not scored: {error or result.get('reason') or result['status']}"]


def score(items, judged, rows_out):
    """Table lines and the number of runs without a score. A run passes when its tool checks and its rubric both do."""
    outcome = {}
    for row in rows_out:
        item = items[row["datasource_item_id"]]
        outcome[item["case"], item["attempt"]] = rubric_verdict(item, row["results"][0])
    lines, unscored = [], 0
    for case in dict.fromkeys(item["case"] for item in items):
        attempts, marks, why = [item["attempt"] for item in items if item["case"] == case], [], []
        for attempt in attempts:
            tools = judged[case, attempt]["why"]
            passed, reasons = outcome.get((case, attempt), (None, ["not scored: no result"]))
            marks.append(False if tools else passed)
            why += [f"#{attempt} {reason}" for reason in tools + reasons]
        unscored += marks.count(None)
        lines.append(f"| {case} | {marks.count(True)}/{len(marks)} | {marks.count(None) or ''} | {'；'.join(why)} |")
    return lines, unscored


def foundry(args):
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential

    cases = {case["id"]: case for case in load_cases(args.case)}
    judged = {(r["case"], r["attempt"]): r for r in rows(args.out / "verdicts.jsonl")}
    runs = [run for run in rows(args.out / "runs.jsonl") if run["case"] in cases]
    warn_of_memory(runs)
    items = [judge_item(cases[run["case"]], run, judged[run["case"], run["attempt"]]["tools"]) for run in runs]
    client = AIProjectClient(endpoint=args.project, credential=AzureCliCredential()).get_openai_client()
    fields = ("messages", "rubric_dimensions", "expected")
    evaluation = client.evals.create(
        name=f"fa-agent-cases-{args.build}",
        data_source_config={"type": "custom", "include_sample_schema": True, "item_schema": {"type": "object", "properties": {
            "case": {"type": "string"}, "attempt": {"type": "integer"}, "test_case_description": {"type": "string"}, **{field: {"type": "array"} for field in fields}}}},
        testing_criteria=[{"type": "azure_ai_evaluator", "name": "rubric", "evaluator_name": "builtin.task_level_rubric",
                           "initialization_parameters": {"deployment_name": args.judge_model},
                           "data_mapping": {field: "{{item.%s}}" % field for field in (*fields, "test_case_description")}}])
    run = client.evals.runs.create(eval_id=evaluation.id, name=args.build, extra_body={"evaluation_level": "conversation"}, data_source={
        "type": "jsonl", "source": {"type": "file_content", "content": [{"item": item} for item in items]}})
    print(f"eval {evaluation.id} run {run.id}", flush=True)
    while run.status in ("queued", "in_progress"):
        time.sleep(5)
        run = client.evals.runs.retrieve(eval_id=evaluation.id, run_id=run.id)
    print(run.status, run.report_url, run.error or "")
    scored = [item.model_dump(mode="json") for item in client.evals.runs.output_items.list(run_id=run.id, eval_id=evaluation.id)]
    (args.out / "foundry.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in scored), encoding="utf-8")
    lines, unscored = score(items, judged, scored)
    print("| case | passed | not scored | why |", *lines, sep="\n")
    if unscored:
        raise SystemExit(f"{unscored} runs have no score; run foundry again")


def without_memory(definition):
    from shared_context.behavior_private_memory import EXTRACTION_MODEL_ENV, STORE_ENV

    environment = {key: value for key, value in definition["environment_variables"].items()
                   if key not in (STORE_ENV, EXTRACTION_MODEL_ENV)}
    return {**definition, "environment_variables": environment}


def switch_memory(foundry, name, back_to=None):
    """Route ``name`` to a copy of its served version without the memory store, or back to version ``back_to``."""
    from shared_context.behavior_agent_versions import (
        METADATA_BUILD, definition_matches, definition_sha256, endpoint_version, route, sync_agent_version,
    )

    version = endpoint_version(foundry, name)
    served = foundry.get_version(name, version)
    bare = without_memory(served["definition"])
    if (bare == served["definition"]) != (back_to is not None):
        raise SystemExit(f"{name} version {version} already runs with memory {'on' if back_to else 'off'}; nothing changed")
    if back_to:
        wanted, source = back_to, foundry.get_version(name, back_to)["definition"]
        if without_memory(source) == source or not definition_matches(bare, definition_sha256(without_memory(source))):
            raise SystemExit(f"version {version} is not version {back_to} without memory; nothing changed")
    else:
        print(f"{name} serves version {version}; to go back: memory-on --version {version}", flush=True)
        target = SimpleNamespace(agent_name=name, project_endpoint=foundry.endpoint, agent_id=served["agent_guid"],
                                 agent_oid=served["instance_identity"]["principal_id"])
        result = sync_agent_version(foundry, target, build=served["metadata"][METADATA_BUILD],
                                    source=lambda: (bare, f"{name}:{version}"))
        if result["state"] != "ok":
            raise SystemExit(f"no memory-off version: {result}; the route is unchanged")
        wanted = result["version"]
        if endpoint_version(foundry, name) not in (version, wanted):  # the wait can last 15 minutes; @latest is already the copy
            raise SystemExit("another version was published meanwhile; the route is unchanged")
    route(foundry, name, wanted)
    print(f"{name}: version {version} -> {wanted}")


def memory_action(args):
    from azure.identity import AzureCliCredential
    from shared_context.behavior_agent_onboarding import ProjectAgentFoundry

    switch_memory(ProjectAgentFoundry(args.project, AzureCliCredential()), args.agent_name, args.version)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("memory-off", "memory-on", "send", "judge", "foundry"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--build", default="unnamed", help="what is being scored, e.g. r81-6b4b189d")
    parser.add_argument("--config", help="the assistant's workbench config.json")
    parser.add_argument("--agent")
    parser.add_argument("--agent-name", help="the assistant's Foundry agent name, for memory-off and memory-on")
    parser.add_argument("--version", help="the version memory-on goes back to; memory-off prints it")
    parser.add_argument("--workspace", help="Log Analytics workspace (customer) ID of the environment")
    parser.add_argument("--subscription", help="Azure subscription of the environment")
    parser.add_argument("--model", default="gpt-6.1-sol")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--stop-usd", type=float, default=8)
    parser.add_argument("--price-in", type=float, default=2, help="USD per million input tokens")
    parser.add_argument("--price-out", type=float, default=10, help="USD per million output tokens")
    parser.add_argument("--project", help="Foundry project endpoint")
    parser.add_argument("--judge-model", default="gpt-5.4-mini")
    args = parser.parse_args()
    if args.action.startswith("memory-"):
        if not (args.project and args.agent_name) or (args.action == "memory-on") != bool(args.version):
            parser.error("memory-off and memory-on need --project and --agent-name; only memory-on takes, and needs, --version")
        return memory_action(args)
    if args.out is None:
        parser.error("--out is required")
    if args.out.resolve().is_relative_to(HERE.parents[1]):
        parser.error("--out holds raw replies and tool results; keep it outside the repository")
    args.out.mkdir(parents=True, exist_ok=True)
    {"send": send, "judge": judge, "foundry": foundry}[args.action](args)


if __name__ == "__main__":
    main()
