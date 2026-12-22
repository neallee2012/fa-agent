"""Keeps one tracking issue open while the weekly shared-context-tests run is red.

The whole shared_context suite runs only weekly, not on a PR, so the weekly run on main is the check; once it was red for
four weeks (2026-11-09 to 11-30) and nobody looked. .github/workflows/weekly-red-issue.yml calls this when that run finishes:

  red    (failure, timed_out, startup_failure)  open the issue labelled `weekly-red`, or comment on the open one
  green  (success)                              comment on the open issue and close it
  other  (cancelled, skipped, ...)              nothing

One open issue at a time, found by its label, so a second red week adds a comment, not another issue. A red run already
named in the issue or its comments is not added again (a re-delivered event changes nothing); a green run always closes
(a re-run of a red run keeps its URL).
Not handled: a green re-run of an older run closes the issue even when a newer run is red; the next red week reopens one.

Environment: CONCLUSION, RUN_URL, RUN_NUMBER, HEAD_SHA (the finished run), GH_REPO and GH_TOKEN (for the gh CLI).
The token needs only `issues: write`.
"""

import json
import os
import subprocess
import sys

LABEL = "weekly-red"
LABEL_DESCRIPTION = "Weekly shared-context-tests run on main is red (opened by weekly-red-issue.yml)"
TITLE = "每週 shared-context-tests 紅燈"
RED = {"failure", "timed_out", "startup_failure"}
GREEN = {"success"}


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def describe(run):
    return f"[run #{run['number']}]({run['url']}) (commit `{run['sha'][:8]}`)"


def red_body(run):
    return (f"每週一的 `shared-context-tests` 在 main 上紅燈了：{describe(run)}。\n\n"
            "整組測試只有每週一跑，這個 issue 就是提醒。打開上面的 run，看是哪幾個 shard 失敗，再修好。\n\n"
            "之後每週還是紅的，會在這裡加留言，不會另開 issue。下一次在 main 上跑綠燈，這個 issue 會自動關閉。")


def red_comment(run):
    return f"仍然紅燈：{describe(run)}。"


def green_comment(run):
    return f"綠燈了：{describe(run)}。關閉這個 issue。"


def open_issue(gh):
    """The oldest open issue with the label as {number, text}, or None. `text` holds the body and all comments."""
    found = json.loads(gh("issue", "list", "--state", "open", "--label", LABEL, "--limit", "20",
                          "--json", "number,body,comments"))
    if not found:
        return None
    issue = min(found, key=lambda i: i["number"])
    return {"number": issue["number"],
            "text": "\n".join([issue["body"] or "", *(c["body"] or "" for c in issue["comments"])])}


def sync(conclusion, run, gh=gh):
    """Applies the rule above; returns what it did: created, commented, closed, seen, none or ignored."""
    if conclusion not in RED | GREEN:
        return "ignored"
    issue = open_issue(gh)
    if conclusion in GREEN:  # before the "seen" check: a re-run of a red run keeps its URL and can turn green
        if not issue:
            return "none"
        gh("issue", "close", str(issue["number"]), "--comment", green_comment(run))
        return "closed"
    if issue and run["url"] in issue["text"]:
        return "seen"
    if issue:
        gh("issue", "comment", str(issue["number"]), "--body", red_comment(run))
        return "commented"
    gh("label", "create", LABEL, "--color", "B60205", "--description", LABEL_DESCRIPTION, "--force")
    gh("issue", "create", "--title", TITLE, "--label", LABEL, "--body", red_body(run))
    return "created"


def main():
    env = os.environ
    try:
        run = {"url": env["RUN_URL"], "number": env["RUN_NUMBER"], "sha": env["HEAD_SHA"]}
        conclusion = env["CONCLUSION"]
    except KeyError as missing:
        print(f"::error::weekly_red_issue: {missing} is not set")
        return 1
    if not all(run.values()):  # an empty URL would match any issue text and read as "seen"
        print("::error::weekly_red_issue: RUN_URL, RUN_NUMBER and HEAD_SHA must not be empty")
        return 1
    try:
        done = sync(conclusion, run, gh)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        detail = (getattr(error, "stderr", "") or str(error)).strip().splitlines()
        print(f"::error::weekly_red_issue: gh failed: {detail[0] if detail else type(error).__name__}")
        return 1
    print(f"weekly run {run['number']} concluded {conclusion}: {done}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
