"""Serialize TUI, server and local tool events on a single asyncio loop."""

import asyncio
import json
import logging

from .controller import Controller

LOG = logging.getLogger(__name__)


class Bridge:
    def __init__(self, root, config, process):
        self.process = process
        self.controller = Controller(root, config, self.send)
        self.calls = {}
        self.changed = asyncio.Event()

    def send(self, message):
        self.process.stdin.write(
            json.dumps(message, separators=(",", ":")).encode() + b"\n"
        )

    def observe(self, message):
        method = message.get("method")
        p = message.get("params") or {}
        item = p.get("item") or {}
        if (
            method in ("item/started", "item/completed")
            and item.get("type") == "mcpToolCall"
            and item.get("server") == "codex-checkpoint"
        ):
            key = (p["threadId"], p["turnId"], item["id"])
            if method == "item/started":
                self.calls[key] = (item["tool"], item["arguments"])
                self.changed.set()
            else:
                self.calls.pop(key, None)
        if method == "turn/completed":
            for key in list(self.calls):
                if key[:2] == (p["threadId"], p["turn"]["id"]):
                    del self.calls[key]
        if method in ("turn/started", "turn/completed", "item/started"):
            LOG.debug("Server %s", method)
        self.controller.event(message)

    async def tool(self, name, args):
        # The stdio request can arrive just before the app-server notification.
        async with asyncio.timeout(5):
            while True:
                matches = [
                    key for key, value in self.calls.items() if value == (name, args)
                ]
                if len(matches) > 1:
                    raise ValueError("Ambiguous codex-checkpoint tool call")
                if matches:
                    key = matches[0]
                    del self.calls[key]
                    return self.controller.tool(key[0], name, args)
                self.changed.clear()
                await self.changed.wait()

    async def local(self, reader, writer):
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 10))
            if "hook" in request:
                reply = self.controller.hook(request["hook"])
            else:
                reply = await self.tool(request["name"], request["arguments"])
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            reply = {"error": str(exc)}
        except TimeoutError:
            reply = {"error": "No matching active Codex call"}
        except (OSError, KeyError, TypeError) as exc:
            LOG.error("Local request failed (%s)", type(exc).__name__)
            reply = {"error": "codex-checkpoint request failed"}
        try:
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()

    async def from_tui(self, ws):
        async for raw in ws:
            message = json.loads(raw)
            if str(message.get("id", "")).startswith("codex-checkpoint-"):
                raise ValueError("Reserved RPC id")
            LOG.debug("TUI %s", message.get("method"))
            self.controller.client(message)
            self.send(message)
            await self.process.stdin.drain()

    async def from_server(self, ws):
        while raw := await self.process.stdout.readline():
            message = json.loads(raw)
            self.observe(message)
            if not str(message.get("id", "")).startswith("codex-checkpoint-"):
                await ws.send(raw.decode().rstrip())

    async def run(self, ws):
        tasks = [asyncio.create_task(f(ws)) for f in (self.from_tui, self.from_server)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.controller.close()
