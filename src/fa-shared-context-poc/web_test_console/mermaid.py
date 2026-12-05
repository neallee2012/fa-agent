"""Same-origin mermaid ESM files for assistant-message diagrams."""
from pathlib import Path

from fastapi.responses import Response

from .adapter import require

MERMAID = Path(__file__).with_name("mermaid").resolve()


def install_mermaid_routes(app):
    @app.get("/mermaid/{path:path}")
    def mermaid(path: str):
        target = (MERMAID / path).resolve()
        require(target.is_relative_to(MERMAID) and target.suffix == ".mjs" and target.is_file(),
                "LOCAL_REQUEST_DENIED", 404)
        return Response(target.read_bytes(), media_type="text/javascript; charset=utf-8")
