"""Private local transport between the stdio MCP process and its owning proxy."""

import json
import socket
from dataclasses import dataclass

from .memory import SAVE_SCHEMA


@dataclass
class Context:
    endpoint: str

    def request(self, payload):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(15)
            sock.connect(self.endpoint)
            sock.sendall(json.dumps(payload).encode() + b"\n")
            with sock.makefile("rb") as stream:
                return json.loads(stream.readline())


class UnknownTool(ValueError):
    pass


def schema(**fields):
    return {
        "type": "object",
        "properties": {key: {"type": value} for key, value in fields.items()},
        "additionalProperties": False,
    }


TOOLS = [
    {"name": name, "description": description, "inputSchema": spec}
    for name, description, spec in [
        (
            "context_status",
            "Inspect current context usage and checkpoint status.",
            schema(),
        ),
        (
            "save_handoff",
            "Save task facts and next step before compaction. Omit secrets.",
            SAVE_SCHEMA,
        ),
        (
            "request_compaction",
            "Queue compaction after this turn. Call last after save_handoff and end the turn.",
            schema(),
        ),
        (
            "read_handoff",
            "Read a checkpoint. Defaults to the latest.",
            schema(checkpoint="string"),
        ),
        (
            "search_history",
            "Search this thread's saved history.",
            dict(schema(query="string"), required=["query"]),
        ),
    ]
]


def call_tool(name, arguments, ctx):
    if name not in {tool["name"] for tool in TOOLS}:
        raise UnknownTool(name)
    reply = ctx.request({"name": name, "arguments": arguments})
    return {
        "isError": "error" in reply,
        "content": [{"type": "text", "text": json.dumps(reply, ensure_ascii=False)}],
    }
