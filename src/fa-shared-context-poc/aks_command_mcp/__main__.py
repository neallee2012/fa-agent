"""python -m aks_command_mcp: sign az in with this app's user-assigned identity, then serve MCP on 0.0.0.0:8080.

Needs AZURE_CLIENT_ID (the UAMI's client ID) and AZURE_SUBSCRIPTION_ID; AKS_MCP_READ_ONLY=1 marks the tool read-only.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

import uvicorn

from .server import create_app


def main() -> int:
    client_id, subscription = os.environ.get("AZURE_CLIENT_ID", ""), os.environ.get("AZURE_SUBSCRIPTION_ID", "")
    if not client_id or not subscription:
        print("AZURE_CLIENT_ID and AZURE_SUBSCRIPTION_ID are required", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    login = subprocess.run(["az", "login", "--identity", "--client-id", client_id, "--allow-no-subscriptions",
                            "--output", "none", "--only-show-errors"], stdin=subprocess.DEVNULL, check=False)
    if login.returncode != 0:
        print("az login --identity failed; check AZURE_CLIENT_ID and the identity attached to this app", file=sys.stderr)
        return 3
    app = create_app(subscription, read_only=os.environ.get("AKS_MCP_READ_ONLY") == "1")
    uvicorn.run(app, host="0.0.0.0", port=8080, log_level="warning", proxy_headers=False, server_header=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
