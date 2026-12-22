"""Checks the two Linux CI deselect lists, so a renamed or deleted test cannot slip back into the weekly run unseen.

tests/shared_context/ci-quarantine.txt and known-failing-on-main.txt name pytest node IDs that
.github/workflows/shared-context-tests.yml deselects. pytest ignores a --deselect ID that matches nothing, so after a
rename, or a parameter list that changed (`[None-4]` became `[None-None-4]`), the test runs again, fails on Linux, and
the weekly job (nothing runs these tests on a PR) stays red until someone reads it. This check fails first.

python3 scripts/check_ci_quarantine.py [repo root]            every entry: has a `# reason`, is listed once, names an
                                                              existing file and test function (stdlib, seconds; run on PRs)
python3 scripts/check_ci_quarantine.py --collected FILE [root]  also: the ID is in FILE, the output of
                                                              `pytest tests/shared_context --collect-only -q` (the weekly run)
"""

import ast
import sys
from pathlib import Path

LISTS = ("tests/shared_context/ci-quarantine.txt", "tests/shared_context/known-failing-on-main.txt")


def entries(root):
    """(list, line number, node ID, reason) for every non-comment line; an ID is the text before the first `#`."""
    for name in LISTS:
        for number, line in enumerate((root / name).read_text(encoding="utf-8").splitlines(), 1):
            if line.strip() and not line.startswith("#"):
                node, _, reason = line.partition("#")
                yield name, number, node.rstrip(), reason.strip()  # leading blanks stay: --deselect would not match


def test_names(path):
    """Every `Class::name` and `name` path a test file defines (functions and methods, any nesting of classes)."""
    found = set()

    def walk(body, prefix):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.add(prefix + node.name)
            elif isinstance(node, ast.ClassDef):
                walk(node.body, prefix + node.name + "::")

    walk(ast.parse(path.read_text(encoding="utf-8")).body, "")
    return found


def problems(root, collected=None):
    root = Path(root)
    seen, names, out = {}, {}, []
    for lst, number, node, reason in entries(root):
        where = f"{lst}:{number}"
        if not reason:
            out.append(f"{where}: {node}: no `# reason`; say why Linux CI deselects it.")
        if node in seen:
            out.append(f"{where}: {node}: already listed at {seen[node]}.")
        seen.setdefault(node, where)
        file, _, rest = node.partition("::")
        test = rest.split("[", 1)[0]
        path = root / file
        if not (file.startswith("tests/shared_context/") and file.endswith(".py")) or not rest or not path.is_file():
            out.append(f"{where}: {node}: expected tests/shared_context/<file>.py::<test>[<params>] naming an existing file.")
        elif test not in names.setdefault(file, test_names(path)):
            out.append(f"{where}: {node}: {file} defines no {test}; the test was renamed or deleted, so Linux CI runs it again.")
        elif collected is not None and node not in collected:
            out.append(f"{where}: {node}: pytest did not collect this ID; its parameters changed, so Linux CI runs it again.")
    return out


def main(argv):
    args = argv[1:]
    collected = None
    if args[:1] == ["--collected"]:
        collected = {line.strip() for line in Path(args[1]).read_text(encoding="utf-8").splitlines() if "::" in line}
        args = args[2:]
    found = problems(Path(args[0]) if args else Path(__file__).resolve().parent.parent, collected)
    for line in found:
        print("::error::" + line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
