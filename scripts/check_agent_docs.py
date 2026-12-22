"""Checks the two docs a new session reads first: AGENTS.md and docs/status/CURRENT-STATE.md.

Run by .github/workflows/agent-docs.yml on PRs that touch them. Stdlib only: python3 scripts/check_agent_docs.py [repo root]
"""

import re
import sys
from pathlib import Path

AGENTS = "AGENTS.md"
CURRENT_STATE = "docs/status/CURRENT-STATE.md"

MAX_LINES = 60
MAX_BYTES = 8192
MAX_ITEMS = {"近期完成": 3, "下一步": 3}

# A commit in the header is behind main the moment the PR that writes it merges (8 docs PRs re-synced it 12-07..12-13).
HEADER_COMMIT = re.compile(r"origin/main|(?<![0-9A-Za-z_])(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![0-9A-Za-z_])")
# The stage version is deploy/stage/release.json; 16 CURRENT-STATE edits (10-07..12-08) copied a stale one (64 while 71).
STAGE_VERSION = re.compile(  # 第N版起／前／以後 and 退回 are rollback limits, not the current version
    r"stage(?:(?!退)[^。；\n]){0,10}?第\s*\d+\s*版(?!\s*(?:[前起後]|以[前後]|之[前後]))"
    r"|第\s*\d+\s*版\s*已?[上到]\s*stage|stage\s*:?\s*v\d+|\d{4}\.\d{2}\.\d{2}-\d+",
    re.IGNORECASE,
)
DEPLOY_STATUS = re.compile(r"第\s*\d+\s*版|[已未]開(?![始放啟發])")  # not 已開始／未開放／已開發


def current_state_problems(raw):
    problems = []
    lines = raw.decode("utf-8").splitlines()
    size = len(raw)
    if len(lines) > MAX_LINES or size > MAX_BYTES:
        problems.append(
            f"{CURRENT_STATE}: {len(lines)} lines, {size} bytes; the limit is {MAX_LINES} lines and {MAX_BYTES} bytes. "
            "Move details back to the source doc (progress, ADR, spec) and keep only the conclusion and a link."
        )
    for number, line in enumerate(lines, 1):
        if line.startswith("## "):
            break
        for match in HEADER_COMMIT.finditer(line):
            problems.append(
                f"{CURRENT_STATE}:{number}: the header names a commit ({match.group(0)}); it is stale as soon as this PR "
                "merges. Keep the update date only; git log already records the commit."
            )
        for match in STAGE_VERSION.finditer(line):
            problems.append(
                f"{CURRENT_STATE}:{number}: the header states the stage version ({match.group(0)}); it goes stale at the "
                "next release. Link deploy/stage/release.json instead; the deploy-staging run shows whether it deployed."
            )
    section, header_done = None, False
    counts, seen = dict.fromkeys(MAX_ITEMS, 0), set()
    for line in lines:
        if line.startswith("## "):
            section = next((name for name in MAX_ITEMS if line[3:].strip().startswith(name)), None)
            seen.add(section)
            header_done = False
        elif section and line.startswith("|"):
            if re.fullmatch(r"\|[\s|:-]*-[\s|:-]*", line.strip()):
                header_done = True  # the separator row; rows above it are the table header
            elif header_done:
                counts[section] += 1
        elif section and re.match(r"(?:\d+\.|[-*+])\s", line):
            counts[section] += 1
    for name, limit in MAX_ITEMS.items():
        if name not in seen:
            problems.append(f"{CURRENT_STATE}: no ## {name} section; this check counts its items, so keep the heading.")
        elif counts[name] > limit:
            problems.append(f"{CURRENT_STATE}: ## {name} has {counts[name]} items; keep at most {limit}.")
    return problems


def agents_problems(text):
    return [
        f"{AGENTS}:{number}: {match.group(0)}: deployment state belongs in deploy/dev/dev.json, deploy/stage/stage.json, "
        "deploy/azd/profile.defaults.json, deploy/stage/release.json and docs/status/CURRENT-STATE.md, not AGENTS.md"
        for number, line in enumerate(text.splitlines(), 1)
        for match in DEPLOY_STATUS.finditer(line)
    ]


def problems(root):
    return current_state_problems((root / CURRENT_STATE).read_bytes()) + agents_problems((root / AGENTS).read_text(encoding="utf-8"))


if __name__ == "__main__":
    found = problems((Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve())
    print("\n".join(found) or "agent docs OK")
    sys.exit(1 if found else 0)
