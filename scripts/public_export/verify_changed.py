#!/usr/bin/env python3
"""PR-time leak check: scrub only the files a change adds or modifies and run verify's checks [2] and [4] on them.

Usage:  python verify_changed.py --src <checkout> --base <rev> [--head <rev>]

The files are the ones git diff --no-renames --diff-filter=AMT lists between <base> and <head> (default HEAD), read from
the <head> tree (never the worktree), minus scrub_export.py's exclusions. They are scrubbed with the mapping.json of
<head> and checked like the release export: [2] no original mapped value is left, [4] every residual (GUIDs, hosts,
emails, owner-repo ...) is a placeholder or in residual_allow. When the change touches the replace rules themselves
(RULE_FILES: review.json, mapping.json, scrub_export.py, verify_export.py), every exported file of <head> is checked
instead, since a dropped rule or a narrower sweep changes the result for files the PR did not touch. Exit 0 when both pass, 1 when either fails, 2 on a
usage or git error.

The release still runs the whole-tree export with gitleaks and the hash check (public-sync); this check only moves
the two checks that catch a new private name to the PR that adds it, so a leak is fixed before it reaches main.
The scrub and check code is the copy next to this script (in CI, the PR's own checkout, which is <head>).
Output names file:line and never a full value, as verify_export.py does.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scrub_export import Scrubber, decode_text, head_files, is_excluded
from verify_export import check_originals, check_residual, original_patterns

MAPPING = "scripts/public_export/mapping.json"
RULE_FILES = frozenset(f"scripts/public_export/{n}" for n in
                       ("review.json", "mapping.json", "scrub_export.py", "verify_export.py"))


def git(src: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(src), *args], check=True, capture_output=True).stdout


def split_z(out: bytes) -> list[str]:
    return sorted(n for n in out.decode("utf-8").split("\0") if n)


def changed_texts(src: Path, base: str, head: str) -> tuple[dict[str, str], int, bool]:
    """({path: text} of the exported UTF-8 files to check, number of binary files skipped, whole tree checked).

    The files are the ones the change adds or modifies, or every file of <head> when the change touches RULE_FILES.
    """
    touched = split_z(git(src, "diff", "--no-renames", "--name-only", "-z", base, head, "--"))
    whole = bool(RULE_FILES.intersection(touched))
    if whole:  # the same file set and reader as the release export
        blobs = {rel: data for rel, (_mode, data) in head_files(src, head).items()}
    else:
        names = split_z(git(src, "diff", "--no-renames", "--diff-filter=AMT", "--name-only", "-z", base, head, "--"))
        blobs = {rel: git(src, "cat-file", "blob", f"{head}:{rel}") for rel in names if not is_excluded(rel)}
    texts, binary = {}, 0
    for rel, data in sorted(blobs.items()):
        text = decode_text(data)
        if text is None:
            binary += 1
        else:
            texts[rel] = text
    return texts, binary, whole


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", required=True, help="git checkout that has both revisions")
    ap.add_argument("--base", required=True, help="revision the change starts from (e.g. the PR base)")
    ap.add_argument("--head", default="HEAD", help="revision to check (default HEAD)")
    args = ap.parse_args(argv)
    src = Path(args.src)
    try:
        mapping = json.loads(git(src, "show", f"{args.head}:{MAPPING}"))
        texts, binary, whole = changed_texts(src, args.base, args.head)
    except (subprocess.CalledProcessError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"FAIL: could not read the change ({type(exc).__name__}); --src must be a git checkout holding "
              f"--base and --head")
        return 2
    scrubber = Scrubber(mapping)
    files = {rel: scrubber.scrub(text, rel) for rel, text in texts.items()}
    scope = "replace rules changed, whole tree" if whole else "changed files"
    print(f"{scope}: {len(files)} text checked, {binary} binary skipped")
    ok = all([check_originals(files, original_patterns(mapping)), check_residual(files, mapping)])
    if ok:
        print("RESULT: PASS")
        return 0
    lead = "With the changed replace rules, an exported file" if whole else "A changed file"
    print(f"RESULT: FAIL. {lead} would publish a private value. Fix it in this PR: add a replace rule to "
          "scripts/public_export/review.json (rules) and mapping.json, exclude the path in scrub_export.py "
          "EXCLUDED_PREFIXES, or mark a reviewed value: a public GUID in keep_guids, a fake test GUID with "
          "discover.py --accept-synthetic, any other public value in residual_allow with a reason "
          "(docs/public-sync.md).")
    return 1


if __name__ == "__main__":
    sys.exit(main())
