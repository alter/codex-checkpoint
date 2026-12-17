"""Adapted from conPACT codex_cli.py, MIT (see LICENSE.conPACT)."""

import argparse
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

EVENTS = (
    "Stop",
    "SessionStart",
    "PreCompact",
    "PostCompact",
    "Interrupt",
    "UserPromptSubmit",
)


def configure(path, install):
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        if not install:
            return
        data = {}
    hooks = data.setdefault("hooks", {})
    command = shlex.join([sys.executable, "-I", "-m", "codex_checkpoint.hooks"])
    for event in EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise TypeError(f"Invalid hook groups for {event}")
        retained = []
        for group in groups:
            handlers = group["hooks"]
            other = [
                h
                for h in handlers
                if not h.get("command", "").endswith(" -I -m codex_checkpoint.hooks")
            ]
            if other or not handlers:
                retained.append({**group, "hooks": other})
        if install:
            retained.append(
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                            "timeout": 3 if event == "Interrupt" else 20,
                        }
                    ]
                }
            )
        if retained or event in hooks:
            hooks[event] = retained
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["install", "uninstall"])
    args = parser.parse_args()
    path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "hooks.json"
    configure(path, args.action == "install")
    print(path)


if __name__ == "__main__":
    endpoint = os.environ.get("CODEX_CHECKPOINT_SOCKET")
    if endpoint:
        from .tools import Context

        try:
            result = Context(endpoint).request({"hook": json.load(sys.stdin)})
            if "error" not in result:
                print(json.dumps(result))
        except (OSError, ValueError):
            pass
