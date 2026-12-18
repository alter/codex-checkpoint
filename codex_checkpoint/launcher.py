"""Adapted from conPACT codex_cli.launch, MIT (see LICENSE.conPACT)."""

import asyncio
import hmac
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

from websockets.asyncio.server import serve

from .bridge import Bridge

AUTH_ENV = "CODEX_CHECKPOINT_CODEX_AUTH_TOKEN"


def settings(root):
    defaults = tomllib.loads(Path(__file__).with_name("defaults.toml").read_text())
    path = root / "config.toml"
    if path.exists():
        for section, values in tomllib.loads(path.read_text()).items():
            if section not in defaults or not isinstance(values, dict):
                raise ValueError(f"Unknown section {section}")
            for key, value in values.items():
                expected = defaults[section].get(key)
                if expected is None or type(value) is not type(expected):
                    raise ValueError(f"Invalid setting {section}.{key}")
                if (
                    section == "recovery" or key in ("format", "strategy")
                ) and value != expected:
                    raise ValueError(f"Only {section}.{key}={expected} supported")
                defaults[section][key] = value
    a, b, c = defaults["context"].values()
    if not 0 < a < b < c <= 1:
        raise ValueError("Invalid context thresholds")
    for key in ("max_checkpoints", "max_restore_tokens"):
        if defaults["memory"][key] < 1:
            raise ValueError(key)
    for key in ("min_interval_seconds", "max_consecutive_retries"):
        if defaults["compaction"][key] < 0:
            raise ValueError(key)
    return defaults


def cli_tokens(args):
    """Skip option values so they cannot be mistaken for commands or flags."""
    takes_value = {
        "-c",
        "--config",
        "--enable",
        "--disable",
        "--env",
        "-i",
        "--image",
        "-m",
        "--model",
        "--local-provider",
        "-p",
        "--profile",
        "-s",
        "--sandbox",
        "-C",
        "--cd",
        "--add-dir",
        "-a",
        "--ask-for-approval",
    }
    it = iter(args)
    for arg in it:
        if arg == "--":
            break
        yield arg
        if arg in takes_value:
            next(it, None)


def tui_args(args):
    # Remote Codex has no default cwd filter for resume --last.
    command = None
    last = False
    for arg in cli_tokens(args):
        if arg in ("--all", "--cd") or arg.startswith(("-C", "--cd=")):
            return args
        if not arg.startswith("-") and command is None:
            command = arg
        if arg == "--last":
            last = True
    if command == "resume" and last:
        return ["-C", os.getcwd(), *args]
    return args


def passthrough(args):
    """Leave noninteractive commands and user-supplied remote endpoints to Codex."""
    commands = {
        "exec",
        "e",
        "review",
        "login",
        "logout",
        "mcp",
        "plugin",
        "app-server",
        "remote-control",
        "app",
        "completion",
        "update",
        "doctor",
        "sandbox",
        "debug",
        "queue",
        "archive",
        "delete",
        "migrate-rollouts",
        "migrate-nfs-db",
        "unarchive",
        "exec-server",
        "features",
        "help",
    }
    for arg in cli_tokens(args):
        if arg in ("-V", "--version", "-h", "--help", "--remote") or arg.startswith(
            "--remote="
        ):
            return True
        elif not arg.startswith("-"):
            return arg in commands
    return False


def server_args(cli, endpoint, args):
    # Preserve the same CLI config overrides for the process owning the model.
    flags = []
    it = iter(args)
    for arg in it:
        if arg == "--":
            break
        if arg in ("-c", "--config", "--enable", "--disable", "-p", "--profile"):
            flags.extend([arg, next(it, "")])
        elif arg.startswith(
            ("-c", "-p", "--config=", "--enable=", "--disable=", "--profile=")
        ):
            flags.append(arg)
    return [
        cli,
        *flags,
        "app-server",
        "--stdio",
        "-c",
        "mcp_servers.codex-checkpoint.command=" + json.dumps(sys.executable),
        "-c",
        "mcp_servers.codex-checkpoint.args="
        + json.dumps(["-I", "-m", "codex_checkpoint.mcp_server", endpoint]),
        "-c",
        "mcp_servers.codex-checkpoint.enabled=true",
        "-c",
        "mcp_servers.codex-checkpoint.default_tools_approval_mode=approve",
    ]


async def stop(child):
    if child.returncode is None:
        child.terminate()
        try:
            await asyncio.wait_for(child.wait(), 4)
        except TimeoutError:
            child.kill()
            await child.wait()


async def launch(cli, args, root, config, endpoint):
    token = secrets.token_urlsafe(32)
    used = False

    def authenticate(connection, request):
        nonlocal used
        if used or not hmac.compare_digest(
            request.headers.get("Authorization", ""), "Bearer " + token
        ):
            return connection.respond(403, "Forbidden")
        used = True

    async def handle(ws):
        proc = await asyncio.create_subprocess_exec(
            *server_args(cli, endpoint, args),
            env=dict(os.environ, CODEX_CHECKPOINT_SOCKET=endpoint),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=64 << 20,
            start_new_session=True,
        )
        try:
            bridge = Bridge(root, config, proc)
            async with await asyncio.start_unix_server(
                bridge.local, endpoint, limit=2 << 20
            ):
                await bridge.run(ws)
        finally:
            await stop(proc)

    async with serve(
        handle,
        "127.0.0.1",
        0,
        process_request=authenticate,
        origins=[None],
        max_size=64 << 20,
        compression=None,
    ) as server:
        remote = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        command = [
            cli,
            "--remote",
            remote,
            "--remote-auth-token-env",
            AUTH_ENV,
            *tui_args(args),
        ]
        child = await asyncio.create_subprocess_exec(
            *command, env={**os.environ, AUTH_ENV: token}
        )
        try:
            return await child.wait()
        finally:
            await stop(child)


def main():
    cli = shutil.which(os.environ.get("CODEX_CHECKPOINT_CODEX", "codex"))
    if not cli or os.path.samefile(cli, sys.argv[0]):
        sys.exit("Set CODEX_CHECKPOINT_CODEX to the original codex executable")
    args = sys.argv[1:]
    root = (
        Path(
            os.environ.get(
                "CODEX_CHECKPOINT_HOME", Path.home() / ".codex/codex-checkpoint"
            )
        )
        .expanduser()
        .resolve()
    )
    try:
        config = settings(root)
        if not config["codex-checkpoint"]["enabled"] or passthrough(args):
            os.execv(cli, [cli, *args])
        (root / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
        logging.basicConfig(
            filename=root / "logs/controller.log",
            level=config["logging"]["level"].upper(),
        )
        logging.getLogger("websockets").setLevel(logging.WARNING)
        with tempfile.TemporaryDirectory(
            prefix="codex-checkpoint-", dir="/tmp"
        ) as temp:
            return asyncio.run(launch(cli, args, root, config, temp + "/rpc"))
    except (ValueError, OSError) as exc:
        sys.exit(f"codex-checkpoint: {exc}")
    except KeyboardInterrupt:
        return 130
