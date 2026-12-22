"""scripts/check_agent_docs.py: the CURRENT-STATE header must not name a commit (stale as soon as the PR merges)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_agent_docs

TITLE = "# CURRENT-STATE — FA 開工摘要\n\n> **非權威快照**；先讀 AGENTS 與本檔。\n"
SECTIONS = "\n## 近期完成\n\n- a\n\n## 下一步\n\n- b\n"
# The header line #1527 merged (2026-12-13): it named 9ef15219 (#1526), and main was 7563b12b once it merged.
HEADER_1527 = "> 2026-12-13（+08）；核對origin/main " + chr(96) + "9ef15219" + chr(96) + "（#1526）；stage是第73版（2026.12.14-73）。\n"


def header_problems(header: str, body: str = "") -> list[str]:
    raw = (TITLE + header + SECTIONS + body).encode("utf-8")
    return [p for p in check_agent_docs.current_state_problems(raw) if "names a commit" in p]


def test_the_header_merged_by_1527_fails_and_names_the_fix():
    found = header_problems(HEADER_1527)
    assert [p.split(": the header")[0] for p in found] == ["docs/status/CURRENT-STATE.md:4"] * 2
    assert "(origin/main)" in found[0] and "(9ef15219)" in found[1]
    assert "Keep the update date only" in found[0]


@pytest.mark.parametrize("header", [
    "> 核對 origin/main 一次。\n",
    "> 基準 " + chr(96) + "2ec5913d4f" + chr(96) + "。\n",
    "> base 0411e175。\n",
])
def test_any_commit_in_the_header_fails(header):
    assert header_problems(header)


@pytest.mark.parametrize("header", [
    "> 2026-12-14（+08）；stage是第73版（2026.12.14-73）。**第58版起**（Neal 11-23同意）；GUARD=\"1\"。\n",
    "> 20261214 8192 bytes catalog 4096 bytes deadbeefcafe facade.\n",
    "> run_id_1234abc5 and env stage_7563b12b are names, not commits.\n",
])
def test_dates_numbers_and_words_in_the_header_pass(header):
    assert header_problems(header) == []


def test_a_commit_below_the_header_is_left_to_the_sections():
    assert header_problems("> 2026-12-14（+08）。\n", body="\n## 去哪找細節\n\n見 " + chr(96) + "7563b12b" + chr(96) + "\n") == []


# The header line 71d50e76 (2026-12-08) kept: deploy/stage/release.json was already 2026.12.05-71.
HEADER_1208 = "> 2026-12-03（+08）；stage是第64版（2026.12.02-64，[紀錄](../progress.md#stage-v64-1202)）。\n"


def stage_problems(header: str) -> list[str]:
    raw = (TITLE + header + SECTIONS).encode("utf-8")
    return [p for p in check_agent_docs.current_state_problems(raw) if "stage version" in p]


@pytest.mark.parametrize("header", [
    HEADER_1208,
    HEADER_1527,
    "> stage 目前是第 75 版。\n",
    "> 已上 stage v74。\n",
    "> stage: v74。\n",
    "> stage仍是第34版。\n",
    "> stage release是第74版。\n",
    "> 第75版已上stage。\n",
    "> stage（第75版）。\n",
    "> stage " + chr(96) + "2026.10.05-14" + chr(96) + "。\n",
    "> stage版本見[release.json](../../deploy/stage/release.json)（2026.12.15-75）。\n",
])
def test_a_stage_version_in_the_header_fails_and_names_the_source(header):
    found = stage_problems(header)
    assert found and all("deploy/stage/release.json" in p for p in found)


@pytest.mark.parametrize("header", [
    "> stage版本見[release.json](../../deploy/stage/release.json)。**第58版起**不能退回第57版前；73版起stage API不能退回73版前。\n",
    "> stage閒置逾時3600。\n",
    "> 56版起刪除後API不能退回56版前；stage不能退回第73版前。\n",
    "> stage不能退回第73版。\n",
    "> stage自第73版以後不能退回；stage第 73 版 起不能關。\n",
    "> stage（v3 API）只送v3。\n",
])
def test_rollback_notes_and_settings_in_the_header_pass(header):
    assert stage_problems(header) == []


def test_the_repository_docs_pass():
    assert check_agent_docs.problems(ROOT) == []
