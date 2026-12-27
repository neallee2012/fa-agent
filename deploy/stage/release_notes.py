#!/usr/bin/env python3
"""The public Release notes of a stage release, from deploy/stage/release.json (docs/public-sync.md#release-notes).

Usage: python release_notes.py <release.json> [<notes.md to write>]
Prints version=<version>; exits 1 when the version, the one-line milestone or one of the four lists is missing.
"""
import json
import re
import sys
from pathlib import Path

SECTIONS = {"new": "新功能", "changed": "調整", "fixed": "修正的問題", "notice": "升級要注意"}


def render(release: dict) -> str:
    version, milestone, notes = (release.get(name) for name in ("version", "milestone", "notes"))
    # The limit of ci_deploy.release().
    if not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]{0,39}", version):
        raise ValueError("release.json needs a plain version")
    if not isinstance(milestone, str) or not milestone.strip():
        raise ValueError("release.json needs a non-empty milestone")
    if not isinstance(notes, dict) or set(notes) != set(SECTIONS) or not any(notes.values()) or not all(
            isinstance(items, list) and all(isinstance(item, str) and item.strip() for item in items)
            for items in notes.values()):
        raise ValueError(f"release.json needs notes with the lists {', '.join(SECTIONS)}; an empty list says there is none")
    parts = [milestone.strip()]
    for name, heading in SECTIONS.items():
        parts.append(f"## {heading}\n\n" + ("\n".join(f"- {item.strip()}" for item in notes[name]) or "這版沒有。"))
    return "\n\n".join(parts) + "\n"


def main(argv: list[str]) -> int:
    release = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    try:
        text = render(release)
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    if len(argv) > 1:
        Path(argv[1]).write_text(text, encoding="utf-8", newline="\n")
    print(f"version={release['version']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
