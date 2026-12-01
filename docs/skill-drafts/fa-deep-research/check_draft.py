"""Validate this skill draft with FA's own owner-draft wire model.

Usage: python -I check_draft.py <path to src/fa-shared-context-poc of the FA tree to check against>
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESOURCES = ["source-tiers.md", "ledger-schema.json", "verifier-prompt.md", "report-template.md"]
MEDIA = {".md": "text/markdown", ".json": "application/json"}
TITLE = "fa-deep-research"
REQUEST_LIMIT = 128 * 1024


def frontmatter_description(body):
    head = body.split("---", 2)[1]
    line = next(line for line in head.splitlines() if line.startswith("description:"))
    return line.removeprefix("description:").strip()


def main(fa_src):
    sys.path.insert(0, str(Path(fa_src).resolve()))
    from shared_context.team_skill_draft_wire import OwnerSkillDraftInput

    body = (HERE / "SKILL.md").read_text(encoding="utf-8")
    json.loads((HERE / "ledger-schema.json").read_text(encoding="utf-8"))
    payload = {
        "schema_version": "fa-team-owner-skill-draft-v1",
        "title": TITLE,
        "arguments": {
            "purpose": frontmatter_description(body),
            "body": body,
            "resources": [{"name": name, "media_type": MEDIA[Path(name).suffix],
                           "text": (HERE / name).read_text(encoding="utf-8")} for name in RESOURCES],
        },
    }
    OwnerSkillDraftInput.model_validate(payload)
    request_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    assert request_bytes <= REQUEST_LIMIT, f"request {request_bytes} bytes exceeds {REQUEST_LIMIT}"

    args = payload["arguments"]
    print(f"title {len(TITLE)}/64 chars")
    print(f"purpose {len(args['purpose'].encode('utf-8'))}/512 bytes")
    print(f"body {len(body.encode('utf-8'))}/8192 bytes")
    for item in args["resources"]:
        print(f"{item['name']} {len(item['text'])}/8192 chars, {len(item['text'].encode('utf-8'))}/8192 bytes (workbench file limit)")
    print(f"request {request_bytes}/{REQUEST_LIMIT} bytes")
    print("PASS: OwnerSkillDraftInput accepted the draft")


if __name__ == "__main__":
    main(sys.argv[1])
