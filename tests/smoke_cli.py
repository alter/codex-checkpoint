"""Opt-in macOS smoke test using the real TUI and a loopback Responses fixture."""

import http.server
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pexpect


class API(http.server.BaseHTTPRequestHandler):
    count = 0
    restored = 0

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        API.count += 1
        n = API.count
        if "Continue the unfinished user task" in str(
            data.get("input")
        ) and "verify-resume-456" in str(data.get("input")):
            API.restored += 1
        if "compact" in self.path:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {"output": [{"type": "compaction", "encrypted_content": "mock"}]}
                ).encode()
            )
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def event(t, **kw):
            self.wfile.write(
                (
                    "event: " + t + "\ndata: " + json.dumps(dict(type=t, **kw)) + "\n\n"
                ).encode()
            )

        event(
            "response.created",
            response={"id": "r" + str(n), "status": "in_progress", "output": []},
        )
        if n in (1, 2):
            name = ["save_handoff", "request_compaction"][n - 1]
            item = {
                "type": "function_call",
                "namespace": "mcp__codex_checkpoint",
                "name": name,
                "call_id": "call" + str(n),
                "arguments": json.dumps(
                    {
                        "objective": "probe",
                        "next_step": "verify-resume-456",
                        "task_complete": False,
                    }
                    if n == 1
                    else {}
                ),
            }
        else:
            item = {
                "type": "message",
                "id": "msg" + str(n),
                "role": "assistant",
                "content": [{"type": "output_text", "text": "ok"}],
            }
        event("response.output_item.added", output_index=0, item=item)
        event("response.output_item.done", output_index=0, item=item)
        event(
            "response.completed",
            response={
                "id": "r" + str(n),
                "status": "completed",
                "output": [item],
                "usage": {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
            },
        )


def main():
    api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), API)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "CODEX_HOME": tmp}
        (root / "config.toml").write_text(f'''model_provider="mock"
model="gpt-5.4"
[model_providers.mock]
name="mock"
base_url="http://127.0.0.1:{api.server_port}/v1"
wire_api="responses"
[projects."{tmp}"]
trust_level="trusted"
''')
        env.update(
            TERM="xterm-256color", CODEX_CHECKPOINT_HOME=tmp + "/data", USER="test"
        )
        (root / "data").mkdir()
        (root / "data/config.toml").write_text('[logging]\nlevel="debug"\n')
        child = pexpect.spawn(
            str(Path(sys.executable).with_name("codex-checkpoint")),
            ["--no-alt-screen", "probe"],
            env=env,
            cwd=tmp,
            dimensions=(40, 130),
            timeout=0.3,
        )
        end = time.monotonic() + 20
        output = b""
        while time.monotonic() < end:
            try:
                raw = child.read_nonblocking(65536, 0.3)
                output += raw
                if b"\x1b[6n" in raw:
                    child.send(b"\x1b[1;1R")
            except pexpect.TIMEOUT:
                if API.restored:
                    break
            except pexpect.EOF:
                break
        child.send(b"\x03\x03")
        child.close(force=True)
        states = [
            json.loads(p.read_text()) for p in root.glob("data/sessions/*/state.json")
        ]
        assert (
            API.restored == 1 and len(states) == 1 and states[0]["delivered"] == "001"
        ), (states, API.restored, output[-1200:])
        print("One checkpoint restored in the original Codex TUI session.")


if __name__ == "__main__":
    main()
