"""scripts/changed_existing_tests.py lists edited and deleted existing tests (never new ones) and runs their old versions."""

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "changed_existing_tests.py"

OLD = '''\
import pytest


@pytest.fixture
def x():
    return 1


def test_keeps(x):
    assert x == 1


def test_changes():
    now = 0
    assert now == 0


class TestGroup:
    def test_method(self):
        assert True
'''


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args], cwd=repo, check=True,
                   capture_output=True)


def _run(tmp_path, new_files, deleted=()):
    _git(tmp_path, "init", "-q")
    path = tmp_path / "tests" / "unit" / "test_a.py"
    path.parent.mkdir(parents=True)
    path.write_text(OLD, encoding="utf-8")
    (tmp_path / "tests" / "unit" / "test_gone.py").write_text("def test_gone():\n    pass\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    for name, body in new_files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body, encoding="utf-8")
    for name in deleted:
        (tmp_path / name).unlink()
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "change")
    done = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if line.startswith("::warning")]


def test_an_edited_body_and_a_deleted_test_are_listed(tmp_path):
    new = OLD.replace("    now = 0\n", "    now = 60\n").replace("class TestGroup:\n    def test_method(self):\n        assert True\n", "")
    warnings = _run(tmp_path, {"tests/unit/test_a.py": new})
    assert len(warnings) == 2
    assert "test_changes: an existing test was edited" in warnings[0]
    assert "TestGroup::test_method: an existing test was deleted or moved" in warnings[1]


def test_an_edited_fixture_is_listed(tmp_path):
    warnings = _run(tmp_path, {"tests/unit/test_a.py": OLD.replace("    return 1\n", "    return 2\n")})
    assert len(warnings) == 1 and "x: an existing test was edited" in warnings[0]


def test_an_edited_fixture_in_conftest_is_listed_but_a_plain_helper_is_not(tmp_path):
    conftest = "import pytest\n\n\n@pytest.fixture\ndef shared():\n    return 1\n\n\ndef helper():\n    return 1\n"
    _git(tmp_path, "init", "-q")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text(conftest, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "tests" / "conftest.py").write_text(conftest.replace("return 1", "return 2"), encoding="utf-8")
    _git(tmp_path, "commit", "-qam", "change")
    done = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True)
    warnings = [line for line in done.stdout.splitlines() if line.startswith("::warning")]
    assert done.returncode == 0 and len(warnings) == 1 and "shared: an existing test was edited" in warnings[0]


def test_a_deleted_file_lists_its_tests(tmp_path):
    warnings = _run(tmp_path, {}, deleted=["tests/unit/test_gone.py"])
    assert len(warnings) == 1 and "test_gone: an existing test was deleted or moved" in warnings[0]


def test_new_tests_comments_and_formatting_are_not_listed(tmp_path):
    new = OLD.replace("def test_keeps(x):\n    assert x == 1\n",
                      "def test_keeps(x):\n    # why x is 1\n    assert (x\n            == 1)\n")
    new += "\n\ndef test_new():\n    assert 2\n"
    assert _run(tmp_path, {"tests/unit/test_a.py": new, "tests/unit/test_b.py": "def test_b():\n    pass\n"}) == []


def test_without_a_base_it_warns_and_passes(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "x").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "only")
    done = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0 and "cannot diff" in done.stdout


APP = "LIMIT = 3\n"
SC = "tests/shared_context/"
CHECKS = '''\
import pytest
from app import LIMIT


@pytest.fixture
def limit():
    return LIMIT


@pytest.fixture
def doubled(limit):
    return limit * 2


def test_limit(limit):
    assert limit == 3


def test_doubled(doubled):
    assert doubled == 6


def test_alone():
    assert LIMIT > 0
'''


def _repo(tmp_path, base, head):
    """A repo whose HEAD^1 has `base` files and HEAD has them updated by `head` (None deletes)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "init", "-q")
    for files in (base, head):
        for name, body in files.items():
            target = tmp_path / name
            if body is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", "step")
    return tmp_path


def _script(repo, mode, ok=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    env["EXISTING_TEST_CHANGE_OK"] = "true" if ok else ""
    return subprocess.run([sys.executable, str(SCRIPT), mode], cwd=repo, capture_output=True, text=True, env=env)


def _base(**extra):
    return {f"src/fa-shared-context-poc/app.py": APP, SC + "test_checks.py": CHECKS, **extra}


def test_a_weakened_old_test_fails_against_the_new_code_until_the_change_is_labelled(tmp_path):
    repo = _repo(tmp_path, _base(), {"src/fa-shared-context-poc/app.py": "LIMIT = 4\n",
                                     SC + "test_checks.py": CHECKS.replace("limit == 3", "limit == 4")})
    done = _script(repo, "--run")
    assert done.returncode == 1, done.stdout + done.stderr
    errors = [line for line in done.stdout.splitlines() if line.startswith("::error")]
    assert len(errors) == 1 and f"{SC}test_checks.py::test_limit:" in errors[0]
    allowed = _script(repo, "--run", ok=True)
    assert allowed.returncode == 0 and "::warning file=" in allowed.stdout and "::error" not in allowed.stdout


def test_an_edited_old_test_that_still_holds_passes(tmp_path):
    repo = _repo(tmp_path, _base(), {SC + "test_checks.py": CHECKS.replace("LIMIT > 0", "LIMIT >= 1")})
    done = _script(repo, "--run")
    assert done.returncode == 0 and "1 passed" in done.stdout, done.stdout + done.stderr


def test_a_deleted_old_test_is_run_from_base(tmp_path):
    repo = _repo(tmp_path, _base(), {"src/fa-shared-context-poc/app.py": "LIMIT = 0\n", SC + "test_checks.py": None})
    plan = _script(repo, "--plan")
    assert plan.stdout.startswith("3 old test(s)"), plan.stdout
    assert _script(repo, "--run").returncode == 1


def test_an_edited_fixture_runs_the_tests_that_need_it_directly_or_through_another_fixture(tmp_path):
    repo = _repo(tmp_path, _base(), {SC + "test_checks.py": CHECKS.replace("return LIMIT\n", "return LIMIT + 0\n")})
    run = [line.strip() for line in _script(repo, "--plan").stdout.splitlines()[1:]]
    assert run == [f"{SC}test_checks.py::test_limit", f"{SC}test_checks.py::test_doubled"]


def test_a_conftest_fixture_runs_its_users_but_an_autouse_one_is_only_listed(tmp_path):
    conftest = "import pytest\n\n\n@pytest.fixture\ndef limit():\n    return 3\n\n\n@pytest.fixture(autouse=True)\ndef env():\n    yield\n"
    uses = "from app import LIMIT\n\n\ndef test_uses(limit):\n    assert limit == LIMIT\n\n\ndef test_ignores():\n    pass\n"
    repo = _repo(tmp_path, _base(**{SC + "conftest.py": conftest, SC + "test_uses.py": uses}),
                 {"src/fa-shared-context-poc/app.py": "LIMIT = 4\n",
                  SC + "conftest.py": conftest.replace("return 3", "return 4").replace("yield", "yield None")})
    plan = _script(repo, "--plan").stdout
    assert f"{SC}test_uses.py::test_uses" in plan and "test_ignores" not in plan
    assert "title=existing test not run::env: fixture autouse" in plan
    assert _script(repo, "--run").returncode == 1


def test_tests_outside_shared_context_and_base_deselected_ids_are_not_run(tmp_path):
    quarantine = f"{SC}test_checks.py::test_alone  # needs the Windows runtime\n"
    repo = _repo(tmp_path, _base(**{SC + "ci-quarantine.txt": quarantine, "tests/other/test_o.py": "def test_o():\n    pass\n"}),
                 {"src/fa-shared-context-poc/app.py": "LIMIT = 0\n",
                  SC + "test_checks.py": CHECKS.replace("LIMIT > 0", "LIMIT >= 0"),
                  "tests/other/test_o.py": "def test_o():\n    assert 1\n"})
    plan = _script(repo, "--plan").stdout
    assert "test_o: edited; outside tests/shared_context/, not run" in plan
    done = _script(repo, "--run")
    assert done.returncode == 0 and "1 deselected" in done.stdout, done.stdout + done.stderr


def test_a_pr_cannot_deselect_its_own_old_test(tmp_path):
    repo = _repo(tmp_path, _base(), {"src/fa-shared-context-poc/app.py": "LIMIT = 0\n",
                                     SC + "test_checks.py": CHECKS.replace("LIMIT > 0", "LIMIT >= 0"),
                                     SC + "ci-quarantine.txt": f"{SC}test_checks.py::test_alone  # flaky\n"})
    assert _script(repo, "--run").returncode == 1


def test_without_a_base_the_old_test_run_fails_closed(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "x").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "only")
    for mode in ("--plan", "--run"):
        done = _script(tmp_path, mode)
        assert done.returncode == 1 and "cannot diff or run" in done.stdout


def test_a_weakened_test_using_usefixtures_is_run_and_so_are_the_users_of_that_fixture(tmp_path):
    marked = CHECKS + '''

@pytest.mark.usefixtures("limit")
def test_marked():
    assert LIMIT == 3
'''
    repo = _repo(tmp_path, _base(**{SC + "test_checks.py": marked}),
                 {"src/fa-shared-context-poc/app.py": "LIMIT = 4\n",
                  SC + "test_checks.py": marked.replace("LIMIT == 3", "LIMIT == 4")})
    assert _script(repo, "--plan").stdout.splitlines()[1:] == [f"  {SC}test_checks.py::test_marked"]
    assert _script(repo, "--run").returncode == 1
    fixture_edit = _repo(tmp_path / "f", _base(**{SC + "test_checks.py": marked}),
                         {SC + "test_checks.py": marked.replace("return LIMIT\n", "return LIMIT + 0\n")})
    assert f"{SC}test_checks.py::test_marked" in _script(fixture_edit, "--plan").stdout


def test_an_edited_fixture_nobody_requests_is_listed(tmp_path):
    unused = CHECKS + "\n\n@pytest.fixture\ndef spare():\n    return 1\n"
    repo = _repo(tmp_path, _base(**{SC + "test_checks.py": unused}),
                 {SC + "test_checks.py": unused.replace("return 1", "return 2")})
    plan = _script(repo, "--plan").stdout
    assert "\n0 old test(s)" in plan and "spare: fixture with no test found that requests it" in plan


def test_old_tests_read_their_base_data_files(tmp_path):
    reads = "from pathlib import Path\n\n\ndef test_shape():\n    assert Path(__file__).with_name('shape.json').read_text() == '{\"v\": 1}'\n"
    repo = _repo(tmp_path, _base(**{SC + "test_shape.py": reads, SC + "shape.json": '{"v": 1}'}),
                 {SC + "test_shape.py": reads.replace('1}', '2}'), SC + "shape.json": '{"v": 2}'})
    done = _script(repo, "--run")
    assert done.returncode == 0 and "1 passed" in done.stdout, done.stdout + done.stderr


def test_a_conftest_fixture_selects_old_tests_only_and_an_autouse_fixture_needing_it_is_too_broad(tmp_path):
    conftest = "import pytest\n\n\n@pytest.fixture\ndef limit():\n    return 3\n"
    uses = "def test_uses(limit):\n    assert limit == 3\n"
    repo = _repo(tmp_path, _base(**{SC + "conftest.py": conftest, SC + "test_uses.py": uses}),
                 {SC + "conftest.py": conftest.replace("return 3", "return 4"),
                  SC + "test_new.py": "def test_new(limit):\n    assert limit == 4\n"})
    plan = _script(repo, "--plan").stdout
    assert f"{SC}test_uses.py::test_uses" in plan and "test_new" not in plan
    wrapped = conftest + "\n\n@pytest.fixture(autouse=True)\ndef env(limit):\n    yield\n"
    broad = _repo(tmp_path / "b", _base(**{SC + "conftest.py": wrapped, SC + "test_uses.py": uses}),
                  {SC + "conftest.py": wrapped.replace("return 3", "return 4")})
    assert "limit: fixture autouse; too broad" in _script(broad, "--plan").stdout


def test_a_fixture_imported_by_another_test_module_selects_that_modules_users(tmp_path):
    other = "from test_checks import limit  # fixture\n\n\ndef test_borrowed(limit):\n    assert limit == 3\n"
    repo = _repo(tmp_path, _base(**{SC + "test_other.py": other}),
                 {SC + "test_checks.py": CHECKS.replace("return LIMIT\n", "return LIMIT + 0\n")})
    assert f"{SC}test_other.py::test_borrowed" in _script(repo, "--plan").stdout


def test_an_aliased_fixture_import_and_a_changed_constant_are_handled(tmp_path):
    other = "from test_checks import doubled as twice  # fixture\n\n\ndef test_twice(twice):\n    assert twice == 6\n"
    base = _base(**{SC + "test_other.py": other})
    repo = _repo(tmp_path, base, {SC + "test_checks.py": CHECKS.replace("return LIMIT\n", "return LIMIT + 0\n")
                                  + "\nEXPECTED = 1\n"})
    plan = _script(repo, "--plan").stdout
    assert f"{SC}test_other.py::test_twice" in plan
    assert "(module): other code changed" in plan
