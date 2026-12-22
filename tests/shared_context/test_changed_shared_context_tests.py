"""scripts/changed_shared_context_tests.py runs only the shared_context test files a PR adds or modifies."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "changed_shared_context_tests.py"
SC = "tests/shared_context/"
PASS = "def test_ok():\n    assert True\n"
FAIL = "def test_broken():\n    assert False\n"


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                   cwd=repo, check=True, capture_output=True)


def _write(repo, files):
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body, encoding="utf-8")


def _repo(tmp_path, base, change, deleted=()):
    """A repo with a base commit and a PR commit (the two deselect lists exist, empty, unless given); returns it."""
    _git(tmp_path, "init", "-q")
    _write(tmp_path, {SC + "ci-quarantine.txt": "", SC + "known-failing-on-main.txt": "", **base})
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _write(tmp_path, change)
    for name in deleted:
        (tmp_path / name).unlink()
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "change")
    return tmp_path


def _script(repo, *args, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}  # not the real job summary or output
    done = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=repo, capture_output=True, text=True,
                          env=dict(base, **env))
    return done.returncode, done.stdout + done.stderr


def _plan(repo):
    output = repo / "out.txt"
    code, text = _script(repo, GITHUB_OUTPUT=str(output))
    assert code == 0, text
    listed = [line.strip() for line in text.splitlines() if line.startswith("  ")]
    return listed, output.read_text(encoding="utf-8").strip()


def test_added_and_modified_test_files_are_listed_and_nothing_else(tmp_path):
    repo = _repo(
        tmp_path,
        {SC + "test_old.py": PASS, SC + "test_edit.py": PASS, SC + "test_gone.py": PASS, SC + "test_moved.py": PASS},
        {SC + "test_new.py": PASS, SC + "test_edit.py": PASS + "\n\ndef test_more():\n    pass\n",
         SC + "conftest.py": "X = 1\n", SC + "helper.py": "X = 1\n", "tests/unit/test_other.py": PASS,
         SC + "sub/test_deep.py": PASS, SC + "test_moved_to.py": PASS},
        deleted=[SC + "test_gone.py", SC + "test_moved.py"])
    listed, output = _plan(repo)
    assert listed == [SC + "test_edit.py", SC + "test_moved_to.py", SC + "test_new.py"]
    assert output == "files=3"


def test_a_pr_without_such_files_plans_zero_and_runs_nothing(tmp_path):
    repo = _repo(tmp_path, {SC + "test_old.py": FAIL}, {SC + "helper.py": "X = 1\n"}, deleted=[SC + "test_old.py"])
    assert _plan(repo) == ([], "files=0")
    assert _script(repo, "--run") == (0, "no added or modified shared_context test files\n")


def test_run_runs_the_changed_file_and_not_the_untouched_failing_one(tmp_path):
    repo = _repo(tmp_path, {SC + "test_untouched.py": FAIL, SC + "test_edit.py": PASS},
                 {SC + "test_edit.py": PASS + "\n\ndef test_more():\n    assert 1\n"})
    code, text = _script(repo, "--run")
    assert code == 0 and "2 passed" in text and "test_untouched" not in text


def test_a_failing_new_test_fails_the_check_and_says_how_to_quarantine(tmp_path):
    repo = _repo(tmp_path, {SC + "test_old.py": PASS}, {SC + "test_new.py": FAIL})
    code, text = _script(repo, "--run")
    assert code == 1 and "test_broken" in text
    assert "::error title=changed shared_context tests fail::" in text and "ci-quarantine.txt" in text


def test_listed_tests_are_deselected_from_the_prs_own_lists(tmp_path):
    both = "def test_broken():\n    assert False\n\n\ndef test_fine():\n    assert True\n"
    repo = _repo(tmp_path, {SC + "test_old.py": PASS},
                 {SC + "test_new.py": both,
                  SC + "ci-quarantine.txt": f"# header\n\n{SC}test_new.py::test_broken  # needs the Windows runtime\n"})
    code, text = _script(repo, "--run")
    assert code == 0 and "1 passed, 1 deselected" in text


def test_the_known_failing_list_is_read_too_and_all_deselected_still_passes(tmp_path):
    repo = _repo(tmp_path, {},
                 {SC + "test_new.py": FAIL, SC + "known-failing-on-main.txt": f"{SC}test_new.py::test_broken  # r\n"})
    code, text = _script(repo, "--run")
    assert code == 0 and "1 deselected" in text


def test_only_ids_of_the_changed_files_are_deselected(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("changed_shared_context_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "tests" / "shared_context").mkdir(parents=True)
    (tmp_path / SC / "ci-quarantine.txt").write_text(
        f"# c\n{SC}test_a.py::test_x[p-1]  # r\n{SC}test_b.py::test_y  # r\n", encoding="utf-8")
    (tmp_path / SC / "known-failing-on-main.txt").write_text(f"{SC}test_a.py::TestK::test_z  # r\n\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert module.deselect_args([SC + "test_a.py"]) == [
        "--deselect", SC + "test_a.py::test_x[p-1]", "--deselect", SC + "test_a.py::TestK::test_z"]


def test_a_run_that_takes_too_long_stops_with_a_message(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    spec = importlib.util.spec_from_file_location("changed_shared_context_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = _repo(tmp_path, {},
                 {SC + "test_slow.py": "import time\n\n\ndef test_slow():\n    time.sleep(30)\n"})
    monkeypatch.chdir(repo)
    assert module.run("HEAD^1", timeout=2) == 1
    assert "::error title=changed tests timed out::" in capsys.readouterr().out


def test_a_changed_file_that_collects_no_tests_fails_instead_of_passing(tmp_path):
    repo = _repo(tmp_path, {}, {SC + "test_typo.py": "def tst_ok():\n    assert True\n"})
    code, text = _script(repo, "--run")
    assert code == 1 and "no tests ran" in text and "::error title=changed shared_context tests fail::" in text


def test_without_a_base_it_is_an_error_not_a_silent_pass(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "x").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "only")
    for args in ((), ("--run",)):
        code, text = _script(tmp_path, *args)
        assert code == 1 and "cannot diff" in text
