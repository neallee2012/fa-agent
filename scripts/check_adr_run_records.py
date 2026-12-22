#!/usr/bin/env python3
"""Fail when a change adds a run-record heading (實測 / 驗證結果) to an ADR; run records belong in docs/progress.md.

Usage:  python3 scripts/check_adr_run_records.py --base <rev> [--head <rev>] [--src <checkout>]

docs/CONVENTIONS.md puts detailed progress, deployment and test-run records in docs/progress.md; an ADR keeps the
decision. From 12-07 to 12-13 five docs PRs (#1517, #1519, #1522, #1526, #1527) still appended a "…實測" section to
ADR-0028, so every test run edited the ADR, CURRENT-STATE and progress. Only headings this change adds are checked:
records already in ADRs stay, and a heading the same change removes from the same file (an edit or rename) offsets
one added there; a renamed ADR keeps its records. A planning or status heading (PLAN: 待驗, 待…實測,
還沒／尚未／未實測, "not run yet") is not a record. Exit 0 / 1 / 2 (usage).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

RECORD_HEADING = re.compile(r"^#{1,6}\s.*(?:實測|驗證結果)")
PLAN = re.compile(r"待驗(?!收)|待\s*(?:dev|stage|prod)?\s*實測|(?:還沒|尚未|未)實測", re.IGNORECASE)
FILE = re.compile(r"^\+\+\+ b/(docs/adr/[^\n]+\.md)$")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def is_record(line: str) -> bool:
    return bool(RECORD_HEADING.match(line)) and not PLAN.search(line)


def added_records(diff: str) -> list[tuple[str, int, str]]:
    """(file, line, heading) for each run-record heading the diff adds to docs/adr/*.md beyond those it removes."""
    added: list[tuple[str, int, str]] = []
    removed: Counter[str] = Counter()
    path, line, in_hunk = None, 0, False
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            path, in_hunk = None, False
        elif not in_hunk and raw.startswith("+++ "):
            m = FILE.match(raw.rstrip("\t"))  # git appends a tab to a path with a space
            path = m.group(1) if m else None
        elif not in_hunk and raw.startswith("--- "):
            continue
        elif m := HUNK.match(raw):
            line, in_hunk = int(m.group(1)), True
        elif path and raw.startswith("+"):
            if is_record(raw[1:]):
                added.append((path, line, raw[1:].strip()))
            line += 1
        elif path and raw.startswith("-"):
            if is_record(raw[1:]):
                removed[path] += 1
        elif path and raw.startswith(" "):
            line += 1
    kept: list[tuple[str, int, str]] = []
    for item in added:
        if removed[item[0]]:
            removed[item[0]] -= 1
        else:
            kept.append(item)
    return kept


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--src", default=str(Path(__file__).resolve().parents[1]))
    args = ap.parse_args(argv)
    try:
        # -M: a renamed ADR shows only its edited lines, so its existing records are not new.
        diff = subprocess.run(["git", "-C", args.src, "-c", "core.quotepath=false", "diff", "--no-ext-diff", "-M",
                               "--src-prefix=a/", "--dst-prefix=b/", "-U0", args.base, args.head, "--", "docs/adr/"],
                              check=True, capture_output=True).stdout.decode("utf-8")
    except (subprocess.CalledProcessError, UnicodeDecodeError) as exc:
        why = type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            why += ": " + exc.stderr.decode("utf-8", "replace").strip().split("\n")[0]
        print(f"FAIL: could not diff {args.base}..{args.head} ({why})")
        return 2
    found = added_records(diff)
    for path, line, heading in found:
        print(f"{path}:{line}: new run-record heading {heading[:80]!r}. Put run records in docs/progress.md "
              "(docs/CONVENTIONS.md: 詳細進度、部署與交接紀錄) and link it from the ADR in one line.")
    print("ADR run records OK" if not found else f"{len(found)} run-record heading(s) added to ADRs")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
