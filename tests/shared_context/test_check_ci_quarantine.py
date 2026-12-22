"""scripts/check_ci_quarantine.py: every Linux CI deselect entry names a real, collected test with a reason."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_ci_quarantine.py"
QUARANTINE = "tests/shared_context/ci-quarantine.txt"
KNOWN_FAILING = "tests/shared_context/known-failing-on-main.txt"

TESTS = '''\
import pytest


def test_plain():
    pass


@pytest.mark.parametrize("n", [1, 2])
def test_param(n):
    pass


class TestGroup:
    class TestInner:
        async def test_deep(self):
            pass
'''


def repo(tmp_path, quarantine="", known_failing=""):
    (tmp_path / "tests" / "shared_context").mkdir(parents=True)
    (tmp_path / "tests" / "shared_context" / "test_a.py").write_text(TESTS, encoding="utf-8")
    (tmp_path / QUARANTINE).write_text("# header\n" + quarantine, encoding="utf-8")
    (tmp_path / KNOWN_FAILING).write_text("# header\n" + known_failing, encoding="utf-8")
    return tmp_path


def check(root, *extra):
    done = subprocess.run([sys.executable, str(SCRIPT), *extra, str(root)], capture_output=True, text=True, check=False)
    return done.returncode, done.stdout


A = "tests/shared_context/test_a.py"


def test_listed_tests_that_exist_pass(tmp_path):
    root = repo(tmp_path, f"{A}::test_plain  # needs the runtime\n{A}::test_param[1]  # needs the runtime\n"
                          f"{A}::TestGroup::TestInner::test_deep  # needs the runtime\n", f"{A}::test_param[2]  # flaky\n")
    assert check(root) == (0, "")


@pytest.mark.parametrize("entry, why", [
    (f"{A}::test_renamed  # r\n", "defines no test_renamed"),
    (f"{A}::TestGroup::test_deep  # r\n", "defines no TestGroup::test_deep"),
    ("tests/shared_context/test_gone.py::test_plain  # r\n", "naming an existing file"),
    (f" {A}::test_plain  # r\n", "naming an existing file"),
    ("tests/shared_context/ci-quarantine.txt::test_plain  # r\n", "naming an existing file"),
    (f"{A}  # r\n", "expected tests/shared_context/<file>.py::<test>"),
    (f"{A}::test_plain\n", "no `# reason`"),
    (f"{A}::test_plain  # r\n{A}::test_plain  # r\n", "already listed at"),
])
def test_a_bad_entry_fails_with_its_list_and_line(tmp_path, entry, why):
    code, out = check(repo(tmp_path, entry))
    assert code == 1 and why in out and out.startswith(f"::error::{QUARANTINE}:")


def test_a_bad_entry_in_the_known_failing_list_fails_too(tmp_path):
    code, out = check(repo(tmp_path, known_failing=f"{A}::test_renamed  # r\n"))
    assert code == 1 and KNOWN_FAILING + ":2" in out


def test_collected_mode_catches_a_changed_parameter_list(tmp_path):
    root = repo(tmp_path, f"{A}::test_param[1-old]  # r\n{A}::test_param[1]  # r\n")
    collected = tmp_path / "collected.txt"
    collected.write_text(f"{A}::test_plain\n{A}::test_param[1]\n{A}::test_param[2]\n\n3 tests collected in 0.01s\n",
                         encoding="utf-8")
    assert check(root)[0] == 0  # the file and function checks cannot see parameters
    code, out = check(root, "--collected", str(collected))
    assert code == 1 and "test_param[1-old]: pytest did not collect this ID" in out and "test_param[1]:" not in out


def test_the_real_deselect_lists_name_existing_tests():
    """Static half of the weekly --collected check, on this checkout."""
    code, out = check(ROOT)
    assert (code, out) == (0, "")
