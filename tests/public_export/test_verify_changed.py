"""scripts/public_export/verify_changed.py: the PR-time leak check runs verify [2] and [4] on changed files only.

Offline, no network. Fixture values are assembled at runtime so this file never trips the export's own sweeps.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "scripts" / "public_export"
sys.path.insert(0, str(TOOLS))

import verify_changed

SECRET = "Zephyr" + "Quill"
OWNER = "acme" + "-private"
MAPPING = {
    "guids": {}, "guid_prefix_scrub": False, "truncated_prefixes": [], "keep_guids": {}, "synthetic_guid_sha256": [],
    "rules": [{"id": "fixture-name", "category": "resource-name", "type": "literal", "find": SECRET,
               "replace": "examplename", "ignore_case": True, "bounded": False,
               "verify_absent_regex": "(?i)" + "zephyr" + "q"}],
    "gitleaks_known_false_positives": [],
    "residual_allow": [{"pattern": "^owner-repo:" + OWNER + "/public-copy$", "why": "fixture public repo"}],
    "repo_owners": [OWNER],
}
GUID = "8d4e1b72" + "-c95a-4f03-b6e8-" + "71a2d03c5f94"
REVIEW = TOOLS / "review.json"
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "core.autocrlf=false", *args], check=True,
                          capture_output=True, env=GIT_ENV).stdout.decode().strip()


def commit(repo: Path, files: dict[str, str | bytes | None], message: str = "change") -> str:
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8", newline="\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    commit(repo, {"scripts/public_export/mapping.json": json.dumps(MAPPING),
                  # Already on the base branch: a changed-files check must not re-flag what the PR did not touch.
                  "docs/old.md": f"old note: {GUID}\n",
                  "docs/keep.md": "nothing private\n"}, "base")
    return repo


def run(repo: Path, base: str, capsys) -> tuple[int, str]:
    code = verify_changed.main(["--src", str(repo), "--base", base, "--head", "HEAD"])
    return code, capsys.readouterr().out


def test_an_unruled_private_repo_added_by_the_pr_fails_without_printing_it(repo, capsys):
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/adr/0022.md": f"[POC](https://github.com/{OWNER}/sre-poc-" + "lessons)\n"})
    code, out = run(repo, base, capsys)
    assert code == 1
    assert "UNREVIEWED owner-repo acme... x1 e.g. docs/adr/0022.md:1" in out
    assert "sre-poc" not in out and "residual_allow" in out.splitlines()[-1]


def test_a_new_unreviewed_guid_or_a_leftover_original_fails(repo, capsys):
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/handoff-like/notes.md": f"run id {GUID.replace('8d4e', '9d4e')}\n",
                  "src/x.py": "NAME = '" + "zephyr" + "q-other'\n"})
    code, out = run(repo, base, capsys)
    assert code == 1
    assert "UNREVIEWED guid 9d4e... x1 e.g. docs/handoff-like/notes.md:1" in out
    assert "PRESENT rule fixture-name absent-regex at src/x.py:1" in out


def test_clean_changes_pass_and_only_changed_exported_text_is_read(repo, capsys):
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/keep.md": f"now names {SECRET} and {OWNER}/public-copy\n",  # replaced / allowed
                  "docs/old.md": None,                                                 # deleted: not read
                  "deploy/dev/dev.json": f'{{"id": "{GUID}"}}\n',                      # excluded from the export
                  "docs/img.png": b"\x89PNG\r\n\x1a\n\x00\xff" + GUID.encode()})       # binary: copied as-is
    code, out = run(repo, base, capsys)
    assert code == 0, out
    assert "changed files: 1 text checked, 1 binary skipped" in out and out.rstrip().endswith("RESULT: PASS")


def test_an_untouched_bad_file_on_the_base_is_not_reflagged_but_editing_it_is(repo, capsys):
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/keep.md": "still nothing private\n"})
    assert run(repo, base, capsys)[0] == 0
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/old.md": f"old note: {GUID}\nedited\n"})
    assert run(repo, base, capsys)[0] == 1


def test_the_head_trees_mapping_is_used_so_a_pr_can_fix_its_own_leak(repo, capsys):
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/a.md": f"see {OWNER}/new-public-thing\n"})
    assert run(repo, base, capsys)[0] == 1
    fixed = {**MAPPING, "residual_allow": MAPPING["residual_allow"] + [
        {"pattern": "^owner-repo:" + re.escape(OWNER) + "/new-public-thing$", "why": "reviewed public"}]}
    # The mapping changed, so the whole tree is checked: drop the base's unreviewed note to isolate this fix.
    commit(repo, {"scripts/public_export/mapping.json": json.dumps(fixed), "docs/old.md": None})
    code, out = run(repo, base, capsys)
    assert code == 0, out
    assert "replace rules changed, whole tree: 2 text checked" in out


def test_a_pr_that_only_narrows_the_rules_rechecks_files_it_did_not_touch(repo, capsys):
    commit(repo, {"docs/old.md": None, "docs/keep.md": f"public copy: {OWNER}/public-copy\n"})
    base = git(repo, "rev-parse", "HEAD")
    assert run(repo, base, capsys)[0] == 0
    commit(repo, {"scripts/public_export/mapping.json": json.dumps({**MAPPING, "residual_allow": []})})
    code, out = run(repo, base, capsys)
    assert code == 1
    assert "replace rules changed, whole tree" in out and "UNREVIEWED owner-repo acme... x1 e.g. docs/keep.md:1" in out


def test_a_bad_revision_is_a_usage_error(repo, capsys):
    code, out = run(repo, "no-such-rev", capsys)
    assert code == 2 and out.startswith("FAIL: could not read the change")


@pytest.mark.skipif(not REVIEW.is_file(), reason="review.json is not part of the public copy")
def test_with_the_real_mapping_the_1467_and_1524_shapes_fail_and_a_clean_doc_passes(repo, capsys):
    """#1467 added notes with unreviewed run GUIDs; #1446 linked a private POC repo no rule named (fixed in #1524)."""
    mapping = json.loads((TOOLS / "mapping.json").read_text(encoding="utf-8"))
    owner = mapping["repo_owners"][0]
    commit(repo, {"scripts/public_export/mapping.json": json.dumps(mapping)})
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/notes/run14.md": f"assistant {GUID.replace('8d4e', '7d4e')}\n",
                  "docs/adr/0022.md": f"[POC](https://github.com/{owner}/new-private-" + "poc)\n"})
    code, out = run(repo, base, capsys)
    assert code == 1
    assert "UNREVIEWED guid 7d4e..." in out and "UNREVIEWED owner-repo" in out
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"docs/adr/0029.md": f"公開副本：https://github.com/{owner}/fa-agent\n"})
    assert run(repo, base, capsys)[0] == 0


WORKFLOW = ROOT / ".github" / "workflows" / "public-export-changed.yml"


@pytest.mark.skipif(not WORKFLOW.is_file(), reason=".github/workflows is not part of the public copy")
def test_the_workflow_runs_on_pull_request_with_read_only_contents_and_no_secrets():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"(?m)^on:\n  pull_request:\n\n", text) and "pull_request_target" not in text
    assert re.search(r"(?m)^permissions:\n  contents: read\n\n", text) and "secrets." not in text
    assert "persist-credentials: false" in text and "fetch-depth: 2" in text
    assert "verify_changed.py --src . --base HEAD^1 --head HEAD" in text and "gitleaks" not in text.split("name:", 1)[1]
