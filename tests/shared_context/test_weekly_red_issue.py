"""scripts/weekly_red_issue.py keeps one tracking issue for the red weekly run; the gh CLI is faked here."""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "weekly_red_issue.py"
spec = importlib.util.spec_from_file_location("weekly_red_issue", SCRIPT)
weekly = importlib.util.module_from_spec(spec)
spec.loader.exec_module(weekly)

RUN_1 = {"url": "https://github.com/o/r/actions/runs/101", "number": "11", "sha": "a" * 40}
RUN_2 = {"url": "https://github.com/o/r/actions/runs/202", "number": "12", "sha": "b" * 40}
RUN_3 = {"url": "https://github.com/o/r/actions/runs/303", "number": "13", "sha": "c" * 40}


class FakeGh:
    """The few gh calls the script makes, over an in-memory list of issues."""

    def __init__(self, open_issues=()):
        self.issues = {n: {"number": n, "body": b, "comments": [{"body": c} for c in cs], "labels": ["weekly-red"]}
                       for n, b, cs in open_issues}
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ("issue", "list"):
            assert args[args.index("--label") + 1] == "weekly-red" and "open" in args
            return json.dumps([i for i in self.issues.values() if "weekly-red" in i["labels"]])
        if args[:2] == ("issue", "comment"):
            self.issues[int(args[2])]["comments"].append({"body": args[args.index("--body") + 1]})
        elif args[:2] == ("issue", "close"):
            self.issues[int(args[2])]["comments"].append({"body": args[args.index("--comment") + 1]})
            del self.issues[int(args[2])]
        elif args[:2] == ("issue", "create"):
            number = max([0, *self.issues]) + 1
            self.issues[number] = {"number": number, "body": args[args.index("--body") + 1], "comments": [],
                                   "labels": [args[args.index("--label") + 1]]}
        return ""

    def writes(self):
        return [c[:2] for c in self.calls if c[:2] != ("issue", "list")]


def test_a_red_run_opens_one_issue_with_the_label_and_the_run_link():
    gh = FakeGh()
    assert weekly.sync("failure", RUN_1, gh) == "created"
    (issue,) = gh.issues.values()
    assert RUN_1["url"] in issue["body"] and issue["labels"] == ["weekly-red"]
    assert ("label", "create") in gh.writes() and weekly.TITLE in gh.calls[-1]


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
def test_every_red_conclusion_counts(conclusion):
    assert weekly.sync(conclusion, RUN_1, FakeGh()) == "created"


def test_a_second_red_week_comments_on_the_open_issue_instead_of_opening_another():
    gh = FakeGh()
    weekly.sync("failure", RUN_1, gh)
    assert weekly.sync("failure", RUN_2, gh) == "commented"
    assert weekly.sync("failure", RUN_3, gh) == "commented"
    (issue,) = gh.issues.values()
    assert len(issue["comments"]) == 2 and RUN_3["url"] in issue["comments"][1]["body"]
    assert [c[:2] for c in gh.calls].count(("issue", "create")) == 1


def test_a_run_already_in_the_issue_is_not_added_again():
    gh = FakeGh()
    weekly.sync("failure", RUN_1, gh)
    weekly.sync("failure", RUN_2, gh)
    before = len(gh.writes())
    assert weekly.sync("failure", RUN_1, gh) == "seen"
    assert weekly.sync("failure", RUN_2, gh) == "seen"
    assert len(gh.writes()) == before


def test_a_green_run_comments_and_closes_the_open_issue():
    gh = FakeGh()
    weekly.sync("failure", RUN_1, gh)
    assert weekly.sync("success", RUN_2, gh) == "closed"
    assert gh.issues == {} and ("issue", "close") in gh.writes()
    assert weekly.sync("failure", RUN_3, gh) == "created"  # a new red after green starts a new issue


def test_a_rerun_of_a_red_run_that_turns_green_closes_the_issue_although_its_url_is_in_it():
    gh = FakeGh()
    weekly.sync("failure", RUN_1, gh)
    assert weekly.sync("success", RUN_1, gh) == "closed"
    assert gh.issues == {}
    assert weekly.sync("success", RUN_1, gh) == "none"  # the same green event again changes nothing


def test_a_green_run_with_no_open_issue_does_nothing():
    gh = FakeGh()
    assert weekly.sync("success", RUN_1, gh) == "none"
    assert gh.writes() == []


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped", "neutral", "action_required", "stale", ""])
def test_other_conclusions_change_nothing_and_do_not_even_call_gh(conclusion):
    gh = FakeGh([(5, "red", [])])
    assert weekly.sync(conclusion, RUN_1, gh) == "ignored"
    assert gh.calls == []


def test_with_two_open_labelled_issues_the_oldest_is_the_one_updated():
    gh = FakeGh([(9, "later", []), (4, "first", []), (12, "newest", [])])
    assert weekly.sync("failure", RUN_1, gh) == "commented"
    assert gh.issues[4]["comments"] and not gh.issues[9]["comments"]


def test_gh_is_run_with_the_cli_and_failures_are_reported(monkeypatch, capsys):
    calls = []

    def fake_run(command, **kwargs):  # never the real gh: this is the only process the script starts
        calls.append(command)
        if command[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
        if command[:3] == ["gh", "issue", "create"]:
            raise subprocess.CalledProcessError(1, command, stderr="HTTP 403: no issues permission\n")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(weekly.subprocess, "run", fake_run)
    for name, value in (("CONCLUSION", "failure"), ("RUN_URL", RUN_1["url"]), ("RUN_NUMBER", "11"), ("HEAD_SHA", RUN_1["sha"])):
        monkeypatch.setenv(name, value)
    assert weekly.main() == 1
    assert "::error::weekly_red_issue: gh failed: HTTP 403" in capsys.readouterr().out
    assert [c[:3] for c in calls] == [["gh", "issue", "list"], ["gh", "label", "create"], ["gh", "issue", "create"]]


def test_an_empty_run_url_is_an_error_not_a_match_for_every_issue():
    env = dict(os.environ, CONCLUSION="failure", RUN_URL="", RUN_NUMBER="11", HEAD_SHA=RUN_1["sha"])
    done = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert done.returncode == 1 and "must not be empty" in done.stdout


def test_a_missing_input_is_an_error_not_a_silent_pass():
    env = {k: v for k, v in os.environ.items() if k not in ("CONCLUSION", "RUN_URL", "RUN_NUMBER", "HEAD_SHA")}
    done = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert done.returncode == 1 and "::error::weekly_red_issue:" in done.stdout


def test_the_workflow_gives_issues_write_to_that_one_job_only():
    root = SCRIPT.parent.parent / ".github" / "workflows"
    if not (root / "weekly-red-issue.yml").exists():
        pytest.skip("no .github/workflows in this copy (the public export drops it)")
    issue_flow = (root / "weekly-red-issue.yml").read_text(encoding="utf-8")
    grants = re.compile(r"^\s+issues: write", re.MULTILINE)  # a permission line, not a comment about it
    assert len(grants.findall(issue_flow)) == 1 and "workflows: [shared-context-tests]" in issue_flow
    top = issue_flow.split("\npermissions:\n", 1)[1].split("\njobs:", 1)[0]
    assert "write" not in top  # the workflow-level permissions block stays read-only
    for path in root.glob("*.yml"):
        if path.name != "weekly-red-issue.yml":
            assert not grants.search(path.read_text(encoding="utf-8")), path.name
