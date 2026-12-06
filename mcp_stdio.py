"""Canvas MCP over stdio (official MCP SDK). Same tools as POST /mcp.

Usage: CANVAS_API_KEY=canvas_sk_... python mcp_stdio.py
The key must be minted in the web UI; the server it points at is the
same SQLite DB (set CANVAS_DATA_DIR to match the web app).
"""
import os

import core

KEY_RAW = os.environ.get("CANVAS_API_KEY", "")
key = core.verify_api_key(KEY_RAW)
if not key:
    raise SystemExit("Set CANVAS_API_KEY to a valid canvas_sk_... key minted in the web UI.")

try:
    from mcp.server import FastMCP
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as e:
        raise SystemExit("Install the official MCP SDK: pip install 'mcp>=1.0,<3'") from e

mcp = FastMCP("canvas-mcp")


@mcp.tool()
def canvas_get_whiteboard() -> str:
    return core.tool_get_whiteboard(key, {})["summary"]


@mcp.tool()
def canvas_add_comment(x: float, y: float, text: str, target_object_id: int = None) -> str:
    r = core.tool_add_comment(key, {"x": x, "y": y, "text": text,
                                    "target_object_id": target_object_id})
    return r.get("summary") or r.get("error", "")


@mcp.tool()
def canvas_remove_comment(comment_id: int) -> str:
    r = core.tool_remove_comment(key, {"comment_id": comment_id})
    return r.get("summary") or r.get("error", "")


@mcp.tool()
def canvas_reset_whiteboard(confirm: bool = False) -> str:
    r = core.tool_reset_whiteboard(key, {"confirm": confirm})
    return r.get("summary") or r.get("error", "")


if __name__ == "__main__":
    mcp.run()
