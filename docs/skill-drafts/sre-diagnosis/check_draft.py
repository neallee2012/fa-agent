"""Validate the skill draft and the example binding with FA's own wire models, and print their sizes.

Usage: python -I check_draft.py <path to src/fa-shared-context-poc of the FA tree to check against>
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TITLE = "sre-diagnosis"


def main(fa_src):
    sys.path.insert(0, str(Path(fa_src).resolve()))
    from shared_context.behavior_assistant_wire import InstructionSubmit
    from shared_context.team_skill_draft_wire import OwnerSkillDraftInput

    body = (HERE / "SKILL.md").read_text(encoding="utf-8")
    head = body.split("---", 2)[1]
    purpose = next(line for line in head.splitlines() if line.startswith("description:")).removeprefix("description:").strip()
    payload = {"schema_version": "fa-team-owner-skill-draft-v1", "title": TITLE,
               "arguments": {"purpose": purpose, "body": body, "resources": []}}
    OwnerSkillDraftInput.model_validate(payload)
    print(f"purpose {len(purpose.encode('utf-8'))}/512 bytes")
    print(f"body {len(body.encode('utf-8'))}/8192 bytes")

    binding = (HERE / "binding-example.txt").read_text(encoding="utf-8")
    InstructionSubmit.transport_text(binding)  # the limit AlertBindingChange.content uses
    print(f"binding {len(binding.encode('utf-8'))} bytes UTF-8, "
          f"{len(json.dumps(binding, ensure_ascii=False).encode('utf-8'))}/8192 bytes as JSON")
    print("PASS")


if __name__ == "__main__":
    main(sys.argv[1])
