"""scripts/check_adr_run_records.py: a change may not add a run-record heading (實測 / 驗證結果) to an ADR."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t"}
ADR = "docs/adr/0028-sre-as-application.md"
# The heading #1527 appended to ADR-0028 on 2026-12-13 (its run record went into the ADR, not docs/progress.md).
HEADING_1527 = "### 第 5 步的 stage 實測（12-13，台北時間）"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args], check=True,
                          capture_output=True, env=GIT_ENV).stdout.decode().strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "docs" / "adr").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / ADR).write_text("# ADR-0028\n\n## 決定\n\n內容\n\n### 第 3 步的 dev 實測（12-12，台北時間）\n\n舊紀錄\n",
                            encoding="utf-8", newline="\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def change(repo: Path, rel: str, text: str) -> tuple[int, str]:
    base = git(repo, "rev-parse", "HEAD")
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    out = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "check_adr_run_records.py"), "--src", str(repo),
                          "--base", base], capture_output=True, text=True, encoding="utf-8")
    return out.returncode, out.stdout


def test_the_heading_1527_added_fails_and_points_to_progress(repo):
    old = (repo / ADR).read_text(encoding="utf-8")
    code, out = change(repo, ADR, old + "\n" + HEADING_1527 + "\n\n經過\n")
    assert code == 1
    assert out.startswith(f"{ADR}:11: new run-record heading") and "docs/progress.md" in out


@pytest.mark.parametrize("heading", ["## 驗證結果（2026-12-09～10，dev r5127）", "## [dev 實測] run16 證據",
                                     "#### Logic App 實測"])
def test_every_record_heading_shape_seen_on_main_fails_in_a_new_adr(repo, heading):
    assert change(repo, "docs/adr/0029-new.md", f"# ADR-0029\n\n{heading}\n")[0] == 1


@pytest.mark.parametrize("rel, text", [
    ("docs/adr/0029-new.md", "# ADR-0029\n\n## 待驗（上線前要在 dev 用實測證明）\n\n## 驗證（核准、實作後）\n"),
    ("docs/progress.md", "## 第 5 步的 stage 實測（12-13）\n"),
    ("docs/adr/0029-new.md", "# ADR-0029\n\n本段在 dev 實測過，見 [progress](../progress.md#x)。\n"),
])
def test_plans_records_in_progress_and_prose_pass(repo, rel, text):
    assert change(repo, rel, text)[0] == 0


# Plan / status headings on main (ADR-0013, ADR-0017, ADR-0020) and their likely variants are not run records.
@pytest.mark.parametrize("heading", ["## 風險與待 dev 實測", "## 待驗（上線前要在 dev 用實測證明）",
                                     "## 補充：告警回合結果通知（Neal 2026-12-05 決定；程式預設關，stage 第 69 版起已開，還沒實測）",
                                     "### 第 6 步（尚未實測）", "### 未實測的路徑", "## 待 stage 實測", "## 待實測"])
def test_plan_and_not_yet_run_headings_pass(repo, heading):
    assert change(repo, "docs/adr/0029-new.md", f"# ADR-0029\n\n{heading}\n")[0] == 0


@pytest.mark.parametrize("heading", ["## 驗證結果（待驗收項目見下）", "### 待批准卡的 dev 實測（12-15）",
                                     "### 等待逾時的 dev 實測（12-15）"])
def test_records_that_mention_a_wait_word_still_fail(repo, heading):
    assert change(repo, "docs/adr/0029 new name.md", f"# ADR-0029\n\n{heading}\n")[0] == 1


def test_editing_an_existing_record_heading_is_not_a_new_record(repo):
    old = (repo / ADR).read_text(encoding="utf-8")
    assert change(repo, ADR, old.replace("dev 實測（12-12", "dev 實測（2026-12-12"))[0] == 0


def test_a_bad_revision_is_a_usage_error(repo):
    out = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "check_adr_run_records.py"), "--src", str(repo),
                          "--base", "nope"], capture_output=True, text=True)
    assert out.returncode == 2


def test_renaming_an_adr_keeps_its_records_and_a_line_starting_with_plus_plus_does_not_hide_the_rest(repo):
    old = (repo / ADR).read_text(encoding="utf-8")
    (repo / ADR).unlink()
    assert change(repo, "docs/adr/0030-sre-as-application.md", old)[0] == 0
    code, out = change(repo, "docs/adr/0030-sre-as-application.md", old + "\n++ 一行以 ++ 開頭\n\n" + HEADING_1527 + "\n")
    assert code == 1 and "0030-sre-as-application.md:13: new run-record heading" in out


WORKFLOW = ROOT / ".github" / "workflows" / "agent-docs.yml"


@pytest.mark.skipif(not WORKFLOW.is_file(), reason=".github/workflows is not part of the public copy")
def test_the_workflow_runs_the_check_on_adr_pull_requests():
    text = WORKFLOW.read_text(encoding="utf-8")
    pr_paths = text.split("pull_request:", 1)[1].split("push:", 1)[0]
    assert '"docs/adr/**"' in pr_paths and '"scripts/check_adr_run_records.py"' in pr_paths
    assert "fetch-depth: 2" in text and "check_adr_run_records.py --base HEAD^1 --head HEAD" in text
