"""ruff.toml: the alert-path regex ban (TID251) must keep naming files that exist, or a rename switches it off."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALERT_PATH = ["native_alert_watch", "native_result_notice", "native_result_event", "native_routine_wire",
              "native_alert_event"]


def config() -> dict:
    return tomllib.loads((ROOT / "ruff.toml").read_text(encoding="utf-8"))


def test_the_re_ban_is_selected_and_explains_the_fix():
    lint = config()["lint"]
    assert "TID251" in lint["select"]
    assert "approval-card records" in lint["flake8-tidy-imports"]["banned-api"]["re"]["msg"]


def test_only_the_five_alert_path_modules_keep_the_ban_and_all_of_them_exist():
    ignores = config()["lint"]["per-file-ignores"]
    negated = [k for k, v in ignores.items() if "TID251" in v]  # any other TID251 ignore could cover the five
    assert len(negated) == 1 and negated[0].startswith("!") and ignores[negated[0]] == ["TID251"]
    m = re.fullmatch(r"!(?P<dir>[\w./-]+)/\{(?P<names>[\w,]+)\}\.py", negated[0])
    assert m, negated[0]
    names = m["names"].split(",")
    assert sorted(names) == sorted(ALERT_PATH)
    missing = [n for n in names if not (ROOT / m["dir"] / f"{n}.py").is_file()]
    assert missing == [], f"renamed or deleted; update ruff.toml per-file-ignores: {missing}"
