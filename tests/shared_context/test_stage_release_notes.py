"""Every stage release says what is new, changed, fixed and to watch for (deploy/stage/release_notes.py)."""

import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "stage"))
import release_notes

GOOD = {"version": "2026.12.28-84", "milestone": "第 84 版：一句話",
        "notes": {"new": ["甲", "乙"], "changed": [], "fixed": ["丙"], "notice": ["丁"]}}


def test_the_notes_have_the_four_sections_and_say_when_one_is_empty(tmp_path, capsys):
    source, out = tmp_path / "release.json", tmp_path / "notes.md"
    source.write_text(json.dumps(GOOD), encoding="utf-8")
    assert release_notes.main([str(source), str(out)]) == 0
    assert capsys.readouterr().out == "version=2026.12.28-84\n"
    assert out.read_text(encoding="utf-8") == (
        "第 84 版：一句話\n\n## 新功能\n\n- 甲\n- 乙\n\n## 調整\n\n這版沒有。\n\n## 修正的問題\n\n- 丙\n\n## 升級要注意\n\n- 丁\n")


@pytest.mark.parametrize("change", [
    {"notes": None}, {"notes": {"new": ["甲"], "changed": [], "fixed": []}}, {"notes": {"new": [], "changed": [], "fixed": [], "notice": []}},
    {"notes": {"new": "甲", "changed": [], "fixed": [], "notice": []}}, {"notes": {"new": [" "], "changed": [], "fixed": [], "notice": []}},
    {"milestone": " "}, {"version": "v 1"}, {"version": "1" * 41}])
def test_an_incomplete_release_is_refused(tmp_path, change):
    source = tmp_path / "release.json"
    source.write_text(json.dumps({**GOOD, **change}), encoding="utf-8")
    assert release_notes.main([str(source)]) == 1


def test_the_release_in_this_repo_has_complete_notes():
    release = json.loads((ROOT / "deploy" / "stage" / "release.json").read_text(encoding="utf-8"))
    if release["version"] == "2026.12.27-83":
        pytest.skip("released before the notes were required")
    release_notes.render(release)
