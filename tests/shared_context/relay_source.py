"""The relay's own code (src/fa-teams-relay/main.py), to check what the API sends against what the relay takes and
says. Only its standard library and pydantic imports are followed, so whatever needs a Teams package is left out."""

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

PATH = Path(__file__).resolve().parents[2] / "src" / "fa-teams-relay" / "main.py"


def relay_source():
    names = {"__name__": "relay_source"}
    for node in ast.parse(PATH.read_text("utf-8")).body:
        module = {ast.Import: lambda: node.names[0].name, ast.ImportFrom: lambda: node.module}.get(type(node))
        if module is not None and module().split(".")[0] not in {"pydantic", *sys.stdlib_module_names}:
            continue
        try:
            exec(compile(ast.Module([node], []), str(PATH), "exec"), names)
        except NameError:
            continue
    return SimpleNamespace(**names)
