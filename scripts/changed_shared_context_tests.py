"""Runs the tests/shared_context test files a PR adds or modifies, in the PR's own version.

The full suite takes 11-22 minutes per shard, so it runs weekly (shared-context-tests.yml), not on every PR. That left
a test file broken from the day it was added until the next Monday, and nobody noticed for four weeks. This runs just
the test_*.py files the PR touches, so a new or edited test is run once on Linux CI before it merges. Deleted and
renamed-away files are not run, and a PR that touches no such file runs nothing.

Tests listed in ci-quarantine.txt or known-failing-on-main.txt (as the PR has them) are deselected, exactly as the
weekly run does. Old versions of edited tests are a different check (changed_existing_tests.py, the old-tests job).
A file that collects no tests fails only when it is the only one run. Not followed: edits to conftest.py, fixtures or helper modules that test files import; the weekly run covers those.

python3 scripts/changed_shared_context_tests.py [BASE]          list the files; sets files=N for CI
python  scripts/changed_shared_context_tests.py --run [BASE]    run them (needs the shared_context test venv)

BASE defaults to HEAD^1, the base side of the PR merge commit CI checks out; locally the merge-base with BASE is used.
Run it from the repo root. Commit first: uncommitted edits are not seen. --run stops after TIMEOUT_SECONDS, so a PR that touches very many test
files fails with a message instead of waiting for the job limit; run the weekly workflow by hand on the branch then.
Exit 1 when a test fails or the time is up.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

PATHSPEC = ":(top,glob)tests/shared_context/test_*.py"
DESELECT_LISTS = ("tests/shared_context/ci-quarantine.txt", "tests/shared_context/known-failing-on-main.txt")
APP_PATH = "src/fa-shared-context-poc"
TIMEOUT_SECONDS = 12 * 60
QUARANTINE_HINT = ("Fix the test. Only a test that needs the pinned Windows runtime goes in "
                   "tests/shared_context/ci-quarantine.txt, with a `# reason`; the lists only shrink.")


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          check=True).stdout


def changed_files(base):
    """Added or modified test files under the PR, sorted; the rename of a file counts as an add."""
    base = git("merge-base", base, "HEAD").strip()  # CI: HEAD^1 itself
    names = git("diff", "--name-only", "--no-renames", "--diff-filter=AM", "-z", base, "HEAD", "--", PATHSPEC)
    return sorted(n for n in names.split("\0") if n)


def deselect_args(files):
    """--deselect arguments from both lists for the files that run (same parsing as the weekly workflow)."""
    wanted = set(files)
    args = []
    for name in DESELECT_LISTS:
        for line in Path(name).read_text(encoding="utf-8").splitlines():
            node = line.split("#", 1)[0].strip()
            if node and node.split("::", 1)[0] in wanted:
                args += ["--deselect", node]
    return args


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def plan(base):
    files = changed_files(base)
    print(f"{len(files)} added or modified shared_context test file(s) to run:", *files, sep="\n  ")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"files={len(files)}\n")
    return 0


def run(base, timeout=TIMEOUT_SECONDS):
    files = changed_files(base)
    if not files:
        print("no added or modified shared_context test files")
        return 0
    with tempfile.TemporaryDirectory(prefix="changed-tests-") as tmp:
        env = dict(os.environ, PYTHONPATH=os.path.abspath(APP_PATH))
        deselect = deselect_args(files)
        command = [sys.executable, "-m", "pytest", *files, "-q", "-rfE", "-p", "no:cacheprovider", "--durations=10",
                   f"--basetemp={os.path.join(tmp, 'pytest')}", *deselect]
        try:
            done = subprocess.run(command, env=env, timeout=timeout)
            code = done.returncode
        except subprocess.TimeoutExpired:
            print(f"::error title=changed tests timed out::{len(files)} changed test file(s) did not finish in "
                  f"{timeout // 60} minutes. Run the shared-context-tests workflow by hand on this branch instead.")
            summary(["### Changed shared_context tests", "", f"**timed out** after {timeout // 60} minutes"])
            return 1
    ok = code == 0 or (code == 5 and bool(deselect))  # 5 with a deselect list: every test is on it; without: none collected
    if not ok:
        print(f"::error title=changed shared_context tests fail::pytest exit {code} on {len(files)} file(s) this PR "
              f"adds or modifies (see the log for the failing test). {QUARANTINE_HINT}")
    summary(["### Changed shared_context tests", ""] + [f"- `{f}`" for f in files]
            + ["", "passed" if ok else f"**failed** (pytest exit {code})"])
    return 0 if ok else 1


def main(argv):
    mode = argv[0] if argv and argv[0] == "--run" else None
    args = argv[1:] if mode else argv
    base = args[0] if args else "HEAD^1"
    try:
        return (run if mode else plan)(base)
    except (OSError, subprocess.CalledProcessError) as error:
        lines = str(getattr(error, "stderr", "") or error).strip().splitlines()
        print(f"::error::changed_shared_context_tests: cannot diff or run against {base}: {lines[0] if lines else type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
