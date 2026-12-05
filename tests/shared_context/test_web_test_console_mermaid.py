"""Vendored mermaid modules are served same-origin as JavaScript, and nothing else."""

from test_m3_auth import jwk_client, signing_key
from test_web_test_console import console  # fixture
from web_test_console import mermaid as mermaid_files

FLOW = "/mermaid/chunks/mermaid.esm.min/flowDiagram-MIYXRJYK.mjs"


def test_vendored_mermaid_modules_are_served_as_javascript_and_nothing_else(console):
    ui = console.browser
    module = ui.get("/mermaid/mermaid.esm.min.mjs")
    assert module.status_code == 200 and module.headers["content-type"] == "text/javascript; charset=utf-8"
    assert b'import("./chunks/mermaid.esm.min/flowDiagram-' in module.content
    chunk = ui.get(FLOW)
    assert chunk.status_code == 200 and chunk.headers["content-type"] == "text/javascript; charset=utf-8"
    for path in ("/mermaid/LICENSE", "/mermaid/VENDOR.txt", "/mermaid/missing.mjs",
                 "/mermaid/%2e%2e/bridge.py", "/mermaid/..%2F..%2Fweb_test_console%2Fbridge.py"):
        assert ui.get(path).status_code in {403, 404}, path
    assert (mermaid_files.MERMAID / "LICENSE").is_file() and (mermaid_files.MERMAID / "VENDOR.txt").is_file()
