"""Finds existing tests and fixtures that a change edits or deletes, and runs their old versions against the new code.

A behaviour change that breaks an old guarantee usually shows up as an old test that "needed a small tweak". So on a
PR, every existing test the PR edits or deletes is run in its BASE version against the PR's code. A red result means
the old test no longer holds. When that is on purpose, the PR gets the `existing-test-change` label and says in its
description which guarantee changed and why; the workflow then reports the list without running it.

A test is compared by its AST, so comments and formatting do not count. New tests are ignored. An edited fixture
selects the BASE tests that request it (by argument or usefixtures, through other fixtures of the same file or
conftest, or by importing it from the test module that defines it); one that is autouse or reached by an autouse
conftest fixture, or used by more than MAX_FIXTURE_TESTS tests, is listed but not run. Not followed: module-level
pytestmark and @pytest.fixture(name=...). Only tests/shared_context is run (the other test folders have their own
dependencies); everything else is listed as an advisory warning, and so is a change to a test module's other code
(constants, helpers, imports). Run IDs skip the Linux CI deselect lists (ci-quarantine.txt, known-failing-on-main.txt)
as they are on BASE, so a PR cannot add its own test to them.

python3 scripts/changed_existing_tests.py [BASE]          list edited and deleted tests and fixtures (warnings only)
python3 scripts/changed_existing_tests.py --plan [BASE]   also show which old tests would run; sets run=N for CI
python  scripts/changed_existing_tests.py --run [BASE]    run them (needs the shared_context test venv)

BASE defaults to HEAD^1, the base side of the PR merge commit CI checks out; locally the merge-base with BASE is used.
--run builds a throwaway worktree of HEAD (commit first), puts the BASE versions of the edited and deleted test files
back into it, and runs the selected test IDs there. Exit 1 when one of them fails, unless EXISTING_TEST_CHANGE_OK=true.
"""

import ast
import functools
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath

TESTS = ":(top,glob)tests/**/*.py"
RUN_ROOT = "tests/shared_context/"
DESELECT_LISTS = ("tests/shared_context/ci-quarantine.txt", "tests/shared_context/known-failing-on-main.txt")
APP_PATH = "src/fa-shared-context-poc"
MAX_FIXTURE_TESTS = 100
LABEL = "existing-test-change"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          check=True, cwd=cwd).stdout


@functools.cache
def show(rev, path):
    try:
        return git("show", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return ""


def is_fixture(node):
    """@pytest.fixture / @fixture, with or without arguments (not @pytest.mark.usefixtures)."""
    for d in node.decorator_list:
        f = d.func if isinstance(d, ast.Call) else d
        if getattr(f, "attr", getattr(f, "id", None)) == "fixture":
            return True
    return False


def is_autouse(node):
    return any(isinstance(k, ast.keyword) and k.arg == "autouse" and getattr(k.value, "value", False) is True
               for d in node.decorator_list for k in ast.walk(d))


def requested(node, cls=None):
    """Fixture names a function asks for: its arguments plus usefixtures strings on it and on its class."""
    names = {a.arg for a in node.args.args + node.args.kwonlyargs}
    for d in node.decorator_list + (cls.decorator_list if cls else []):
        if "usefixtures" in ast.dump(d):
            names |= {c.value for c in ast.walk(d) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    return names


@functools.cache
def functions(source):
    """[(qualified name, node, class node)] for top-level functions and those in Test* classes (nested too)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found = []

    def walk(nodes, prefix, cls):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append((prefix + node.name, node, cls))
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                walk(node.body, prefix + node.name + "::", node)

    walk(tree.body, "", None)
    return found


def test_bodies(source):
    """{qualified name: normalised AST dump} for every test function and fixture, including those in Test* classes."""
    return {name: ast.dump(node, include_attributes=False) for name, node, _ in functions(source)
            if name.rsplit("::", 1)[-1].startswith("test") or is_fixture(node)}


def other_code(source):
    """AST dump of a module without its tests, fixtures and Test* classes: constants, helpers, imports."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    keep = [n for n in tree.body if not (isinstance(n, ast.ClassDef) and n.name.startswith("Test")) and not (
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and (n.name.startswith("test") or is_fixture(n)))]
    return ast.dump(ast.Module(body=keep, type_ignores=[]))


def changed_files(base, pathspec=TESTS):
    """[(status, path)] of files modified or deleted (not added) between base and HEAD."""
    fields = git("diff", "--no-ext-diff", "--name-status", "-z", "--no-renames", base, "HEAD", "--", pathspec).split("\0")
    return [(status, path) for status, path in zip(fields[0:-1:2], fields[1::2]) if status != "A"]


def changed_tests(base):
    """[(path, name, "edited" | "deleted or moved")], base already resolved."""
    changes = []
    for status, path in changed_files(base):
        old = test_bodies(show(base, path))
        new = {} if status == "D" else test_bodies(show("HEAD", path))
        for name, body in old.items():
            if name not in new:
                changes.append((path, name, "deleted or moved"))
            elif new[name] != body:
                changes.append((path, name, "edited"))
    return changes


def is_test_module(path):
    name = PurePosixPath(path).name
    return name.startswith("test_") or name.endswith("_test.py")


def users(source, fixtures, conftest_fixtures=()):
    """Test IDs (without path) in one module that need any of `fixtures`, directly or through a fixture of this
    module or of `conftest_fixtures` ({name: requested names}); everything if one of them is autouse here."""
    funcs = functions(source)
    deps = dict(conftest_fixtures)
    deps.update({name: requested(node) for name, node, cls in funcs if cls is None and is_fixture(node)})
    wanted = closure(fixtures, deps)
    tests = [(name, node, cls) for name, node, cls in funcs if name.rsplit("::", 1)[-1].startswith("test")
             and not is_fixture(node)]
    if any(is_autouse(node) for name, node, cls in funcs if is_fixture(node) and name in wanted):
        return [name for name, _, _ in tests]
    return [name for name, node, cls in tests if requested(node, cls) & wanted]


def closure(names, deps):
    """`names` plus every fixture in `deps` ({name: requested names}) that needs one of them, transitively."""
    wanted = set(names)
    grew = True
    while grew:
        grew = False
        for name, needs in deps.items():
            if name not in wanted and needs & wanted:
                wanted.add(name)
                grew = True
    return wanted


@functools.cache
def importers(source, module):
    """{original name: local name} a test module imports from the sibling test module `module` (shared fixtures)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    return {a.name: a.asname or a.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == module for a in node.names}


def plan(base):
    """(run IDs, [(path, name, why not run)], files to restore from BASE, resolved BASE)."""
    base = git("merge-base", base, "HEAD").strip()
    restore = sorted(path for _, path in changed_files(base, f":(top){RUN_ROOT}"))  # data files too
    run, listed, fixtures = [], [], []
    changes = changed_tests(base)
    listed += [(path, "(module)", "other code changed (constants, helpers, imports); not compared, not run")
               for status, path in changed_files(base)
               if status == "M" and other_code(show(base, path)) != other_code(show("HEAD", path))]
    for path, name, how in changes:
        node = next((n for q, n, _ in functions(show(base, path)) if q == name), None)
        if not path.startswith(RUN_ROOT):
            listed.append((path, name, f"{how}; outside {RUN_ROOT}, not run"))
        elif node is not None and is_fixture(node):
            fixtures.append((path, name.rsplit("::", 1)[-1]))
        elif is_test_module(path):
            run.append(f"{path}::{name}")
        else:
            listed.append((path, name, f"{how}; not in a test module, not run"))

    def current(path):  # the file as --run will see it: BASE for restored files, HEAD for the rest
        return show(base, path) if path in restore else show("HEAD", path)

    # BASE's test modules: an old fixture selects old tests only, never tests the PR adds
    modules = [p for p in git("ls-tree", "--full-tree", "-r", "--name-only", base, RUN_ROOT).split("\n")
               if p.endswith(".py") and is_test_module(p)]
    for path, name in fixtures:
        source = current(path)
        if PurePosixPath(path).name == "conftest.py":
            conf = {q: n for q, n, cls in functions(source) if cls is None and is_fixture(n)}
            deps = {q: requested(n) for q, n in conf.items()}
            folder = str(PurePosixPath(path).parent) + "/"
            broad = any(is_autouse(conf[q]) for q in closure({name}, deps) if q in conf)
            hits = [] if broad else [f"{m}::{t}" for m in modules if m.startswith(folder)
                                     for t in users(current(m), {name}, deps)]
        elif is_test_module(path):
            stem = PurePosixPath(path).stem
            broad = False
            local = {q: requested(n) for q, n, cls in functions(source) if cls is None and is_fixture(n)}
            reach = closure({name}, local)  # this fixture and the module's fixtures built on it
            hits = [f"{path}::{t}" for t in users(source, {name})]
            for m in modules:
                imported = {alias for orig, alias in importers(current(m), stem).items() if orig in reach}
                hits += [f"{m}::{t}" for t in users(current(m), imported)] if m != path and imported else []
        else:
            listed.append((path, name, "fixture outside a test module, not run"))
            continue
        if broad or len(hits) > MAX_FIXTURE_TESTS:
            why = "autouse" if broad else f"used by {len(hits)} tests"
            listed.append((path, name, f"fixture {why}; too broad to run here, run shared-context-tests by hand on "
                                       "the branch"))
        elif not hits:
            listed.append((path, name, "fixture with no test found that requests it, not run"))
        else:
            run += hits
    return list(dict.fromkeys(run)), listed, restore, base


def first_line(error):
    lines = str(getattr(error, "stderr", "") or error).strip().splitlines()
    return lines[0] if lines else type(error).__name__


def escape(value):
    """GitHub workflow-command property escaping, so a path cannot break or extend the annotation."""
    for raw, coded in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A"), (":", "%3A"), (",", "%2C")):
        value = value.replace(raw, coded)
    return value


def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path and lines:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def advise(base):
    changes = changed_tests(git("merge-base", base, "HEAD").strip())  # CI: HEAD^1 itself
    for path, name, how in changes:
        print(f"::warning file={escape(path)},title=existing test {how}::{name}: an existing test was {how}. "
              "If behaviour changed on purpose, say so in the PR; if not, the old test may be catching a regression.")
    if changes:
        summary(["### Existing tests edited or deleted", ""] + [f"- `{p}::{n}` ({h})" for p, n, h in changes])
    print(f"{len(changes)} existing test(s) edited or deleted")
    return 0


def show_plan(base):
    run, listed, _, _ = plan(base)
    for path, name, why in listed:
        print(f"::warning file={escape(path)},title=existing test not run::{name}: {why}.")
    print(f"{len(run)} old test(s) to run against this change:", *run, sep="\n  ")
    if run and os.environ.get("EXISTING_TEST_CHANGE_OK") == "true":
        print(f"::warning title=old tests not run::The `{LABEL}` label is set, so these {len(run)} old test(s) are not "
              "run. The PR should say which guarantee changed and why.")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"run={len(run)}\n")
    if run or listed:
        summary(["### Old tests to run against this PR", ""] + [f"- `{i}`" for i in run]
                + [f"- `{p}::{n}`: {why}" for p, n, why in listed])
    return 0


def deselected(base, run):
    """--deselect args from the BASE deselect lists, only for files that run (keeps the command line short)."""
    files = {i.split("::", 1)[0] for i in run}
    ids = []
    for listed in DESELECT_LISTS:
        for line in show(base, listed).splitlines():
            node = line.split("#", 1)[0].strip()
            if node and node.split("::", 1)[0] in files:
                ids += ["--deselect", node]
    return ids


def failures(junit, run):
    """Failed node IDs (path::Class::name[param]) from pytest's JUnit XML, or None when there is none to read."""
    try:
        root = ET.parse(junit).getroot()
    except (OSError, ET.ParseError):
        return None
    modules = {i.split("::", 1)[0][:-3].replace("/", "."): i.split("::", 1)[0] for i in run}
    found = set()
    for case in root.iter("testcase"):
        if case.find("failure") is None and case.find("error") is None:
            continue
        classname = case.get("classname", "")
        module = max((m for m in modules if classname == m or classname.startswith(m + ".")), key=len, default=None)
        inner = classname[len(module) + 1:].replace(".", "::") if module else classname
        found.add("::".join(x for x in (modules.get(module, ""), inner, case.get("name", "")) if x))
    return sorted(found)


def run_old(base):
    run, _, restore, base = plan(base)
    if not run:
        print("no old tests to run")
        return 0
    with tempfile.TemporaryDirectory(prefix="old-tests-") as tmp:
        tree = os.path.join(tmp, "tree")
        git("worktree", "add", "--quiet", "--detach", tree, "HEAD")
        try:
            if restore:
                git("checkout", "--quiet", base, "--", *restore, cwd=tree)
            junit = os.path.join(tmp, "junit.xml")
            env = dict(os.environ, PYTHONPATH=os.path.join(tree, APP_PATH))
            done = subprocess.run([sys.executable, "-m", "pytest", *run, "-q", "-rfE", "-p", "no:cacheprovider",
                                   f"--junitxml={junit}", f"--basetemp={os.path.join(tmp, 'pytest')}",
                                   *deselected(base, run)], cwd=tree, env=env)
            failed = failures(junit, run)
        finally:
            git("worktree", "remove", "--force", tree)
    ok = done.returncode in (0, 5)  # 5: every selected test is on a deselect list
    allowed = os.environ.get("EXISTING_TEST_CHANGE_OK") == "true"
    level = "warning" if allowed else "error"
    if not ok:
        for test in failed or ["(pytest exit %d; see the log)" % done.returncode]:
            where = f" file={escape(test.split('::', 1)[0])}," if "::" in test else " "
            print(f"::{level}{where}title=old test fails on this PR::{test}: the BASE version of this existing test fails "
                  f"against the PR's code. If that is on purpose, add the `{LABEL}` label, say in the PR which "
                  "guarantee changed and why, and re-run this job.")
    summary(["### Old tests against this PR", "", "passed" if ok else "**failed**: "
             + ", ".join(f"`{t}`" for t in failed or [f"pytest exit {done.returncode}"])])
    return 0 if ok or allowed else 1


def main(argv):
    mode = argv[0] if argv and argv[0] in ("--plan", "--run") else None
    args = argv[1:] if mode else argv
    base = args[0] if args else "HEAD^1"
    try:
        return {None: advise, "--plan": show_plan, "--run": run_old}[mode](base)
    except (OSError, subprocess.CalledProcessError) as error:
        if mode:  # the listing is advisory; the old-test run must not pass silently
            print(f"::error::changed_existing_tests {mode}: cannot diff or run against {base}: {first_line(error)}")
            return 1
        print(f"::warning::changed_existing_tests: cannot diff {base}..HEAD: {first_line(error)}")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
