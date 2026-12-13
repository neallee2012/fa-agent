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
