"""Adapted from conPACT mcp_server.py (MIT, see LICENSE.conPACT)."""

import json
import sys

from . import __version__
from . import tools as mcp_tools

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = (
    "On a codex-checkpoint context alert, finish the current operation, save a structured handoff "
    "and call request_compaction last, then end the turn. Skip compaction if finished. "
    "Never save credentials. Check restored facts against current files and user input."
)


def _reply(id_, result) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _error(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _initialize(params: dict) -> dict:
    asked = params.get("protocolVersion")
    version = (
        asked
        if asked in SUPPORTED_PROTOCOL_VERSIONS
        else SUPPORTED_PROTOCOL_VERSIONS[0]
    )
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {
            "name": "codex-checkpoint",
            "title": "codex-checkpoint",
            "version": __version__,
        },
        "instructions": INSTRUCTIONS,
    }


def _tools_call(id_, params: dict, ctx: mcp_tools.Context) -> dict:
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return _error(
            id_, INVALID_PARAMS, "tools/call needs a tool name and an arguments object"
        )
    try:
        return _reply(id_, mcp_tools.call_tool(name, arguments, ctx))
    except mcp_tools.UnknownTool:
        return _error(id_, INVALID_PARAMS, f"Unknown tool: {name}")
    except (OSError, ValueError, TypeError) as exc:  # a fault: report it without its details
        sys.stderr.write(
            f"[codex_checkpoint.mcp_server] {name} failed: {type(exc).__name__}\n"
        )
        return _error(id_, INTERNAL_ERROR, "Internal error")


def handle_message(message: dict, ctx: mcp_tools.Context) -> dict | None:
    """Answer one decoded JSON-RPC message; None when no reply is due."""
    if message.get("jsonrpc") != "2.0":
        return _error(
            message.get("id") if "id" in message else None,
            INVALID_REQUEST,
            "Invalid Request",
        )
    if "method" not in message and ("result" in message or "error" in message):
        return None  # a response to a request of ours; this server sends none
    is_request = "id" in message
    id_ = message.get("id")
    method = message.get("method")
    if not isinstance(method, str) or (
        is_request and not (id_ is None or isinstance(id_, (str, int)))
    ):
        return _error(
            id_ if isinstance(id_, (str, int)) else None,
            INVALID_REQUEST,
            "Invalid Request",
        )
    if not is_request:
        return None  # notifications (initialized, cancelled, ...) need no reply
    params = message.get("params", {})
    if not isinstance(params, dict):
        return _error(id_, INVALID_PARAMS, "params must be an object")
    if method == "initialize":
        return _reply(id_, _initialize(params))
    if method == "ping":
        return _reply(id_, {})
    if method == "tools/list":
        return _reply(id_, {"tools": mcp_tools.TOOLS})
    if method == "tools/call":
        return _tools_call(id_, params, ctx)
    if method == "resources/list":
        return _reply(id_, {"resources": []})
    if method == "prompts/list":
        return _reply(id_, {"prompts": []})
    return _error(id_, METHOD_NOT_FOUND, f"Method not found: {method}")


def handle_line(raw: bytes, ctx: mcp_tools.Context) -> dict | None:
    """Decode one line and answer it. Blank lines are ignored."""
    if not raw.strip():
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return _error(None, PARSE_ERROR, "Parse error")
    if not isinstance(message, dict):
        # Batches were removed in 2025-06-18; anything else is not a message.
        return _error(None, INVALID_REQUEST, "Invalid Request")
    return handle_message(message, ctx)


def serve(instream, outstream, ctx: mcp_tools.Context) -> int:
    """Answer each line of instream on outstream until EOF."""
    for raw in instream:
        reply = handle_line(raw, ctx)
        if reply is not None:
            outstream.write(
                json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n"
            )
            outstream.flush()
    return 0


if __name__ == "__main__":
    sys.exit(serve(sys.stdin.buffer, sys.stdout.buffer, mcp_tools.Context(sys.argv[1])))
