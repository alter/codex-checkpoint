import json
import tempfile
import unittest
from pathlib import Path

from codex_checkpoint import launcher
from codex_checkpoint.hooks import configure


class LauncherTests(unittest.TestCase):
    def test_stock_commands(self):
        for args in (
            ["completion", "zsh"],
            ["-m", "foo", "review"],
            ["--remote", "ws://localhost"],
        ):
            self.assertTrue(launcher.passthrough(args))
        for args in (["-m", "review", "resume"], ["--", "review"], ["explain review"]):
            self.assertFalse(launcher.passthrough(args))

    def test_config_forwarding(self):
        command = launcher.server_args(
            "codex", "/tmp/rpc", ["-cmodel='test'", "-pprofile"]
        )
        self.assertIn("-cmodel='test'", command)
        self.assertIn("-pprofile", command)

    def test_hook_install_preserves_existing_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hooks.json"
            original = [{"hooks": [{"type": "command", "command": "true"}]}]
            path.write_text(json.dumps({"hooks": {"Stop": original}}))
            configure(path, True)
            configure(path, True)
            self.assertEqual(len(json.loads(path.read_text())["hooks"]["Stop"]), 2)
            configure(path, False)
            self.assertEqual(json.loads(path.read_text())["hooks"]["Stop"], original)

    def test_resume_last_directory(self):
        for args in (["resume", "--last"], ["-m", "test", "resume", "--last"]):
            self.assertEqual(launcher.tui_args(args), ["-C", str(Path.cwd()), *args])
        for args in (
            ["resume", "--last", "--all"],
            ["-C", "other", "resume", "--last"],
            ["resume", "--last", "--cd=other"],
            ["resume", "--last", "-Cother"],
            ["resume", "session-id"],
            ["resume", "--", "--last"],
            ["-m", "resume", "fork", "--last"],
        ):
            self.assertEqual(launcher.tui_args(args), args)
