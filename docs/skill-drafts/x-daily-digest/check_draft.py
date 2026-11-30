"""Validate this skill draft with FA's own owner-draft wire model.

Usage: python -I check_draft.py <path to src/fa-shared-context-poc of the FA tree to check against>
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESOURCES = ["config.json", "x-api.md", "style.md"]
MEDIA = {".md": "text/markdown", ".json": "application/json"}
TITLE = "x-daily-digest"
REQUEST_LIMIT = 128 * 1024
RESOURCE_BYTES = 8192


def frontmatter_description(body):
    head = body.split("---", 2)[1]
    line = next(line for line in head.splitlines() if line.startswith("description:"))
    return line.removeprefix("description:").strip()


def main(fa_src):
    sys.path.insert(0, str(Path(fa_src).resolve()))
    from shared_context.team_skill_draft_wire import OwnerSkillDraftInput

    body = (HERE / "SKILL.md").read_text(encoding="utf-8")
    config = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    groups = config["account_groups"]
    names = [name.lower() for group in groups for name in group]
    assert len(names) == len(set(names)), "an account appears twice"
    assert "poteto" in groups[0], "the first group must include poteto"
    for group in groups:
        query = "(" + " OR ".join(f"from:{name}" for name in group) + ") -is:reply"
        assert len(query) <= config["budget"]["query_chars"], f"group starting {group[0]} is {len(query)} chars"
    budget = config["budget"]
    first_pages = len(groups) + bool(config["list_id"])
    assert first_pages + budget["reserve_calls"] <= budget["max_x_calls"], "first pages plus reserve_calls exceed max_x_calls"
    print(f"{len(names)} accounts in {len(groups)} groups, {budget['max_x_calls'] - first_pages - budget['reserve_calls']} calls left for more pages")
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
        size = len(item["text"].encode("utf-8"))
        assert size <= RESOURCE_BYTES, f"{item['name']} {size} bytes exceeds {RESOURCE_BYTES}"
        print(f"{item['name']} {size}/{RESOURCE_BYTES} bytes")
    print(f"request {request_bytes}/{REQUEST_LIMIT} bytes")
    print("PASS: OwnerSkillDraftInput accepted the draft")


if __name__ == "__main__":
    main(sys.argv[1])
