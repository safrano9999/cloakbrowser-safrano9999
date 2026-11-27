"""Local assets shared by the MCP metadata and both HTTP surfaces."""
import base64
from pathlib import Path

from mcp.types import Icon
from starlette.responses import FileResponse

ASSETS = Path(__file__).with_name("assets")


def server_icon() -> Icon:
    encoded = base64.b64encode((ASSETS / "mcp-icon.png").read_bytes()).decode("ascii")
    return Icon(src="data:image/png;base64," + encoded, mime_type="image/png")


async def logo(request):
    filename = "logo.png" if request.url.path == "/logo.png" else "icon.png"
    return FileResponse(ASSETS / filename, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=3600"})


async def mcp_logo(request):
    return FileResponse(ASSETS / "mcp-icon.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=3600"})
