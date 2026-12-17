import json
import tempfile
import unittest
from pathlib import Path

from codex_checkpoint.controller import Controller

HANDOFF = {
    "objective": "Finish the migration",
    "decisions": [{"decision": "Use WAL", "reason": "Readers must keep running"}],
    "next_step": "Run the migration",
    "task_complete": False,
}


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = {"compaction": {"min_interval_seconds": 0}}
        self.sent = []
        self.connect()
        self.start()

    def connect(self):
        self.controller = Controller(self.root, self.config, self.sent.append)
        self.addCleanup(self.controller.close)
        self.controller.event(
            {
                "method": "thread/started",
                "params": {
                    "thread": {
                        "id": "thread",
                        "sessionId": "session",
                        "cwd": str(self.root),
                    }
                },
            }
        )

    def client(self, method, **params):
        self.controller.client(
            {"method": method, "id": 1, "params": {"threadId": "thread", **params}}
        )

    def server(self, method, **params):
        self.controller.event(
            {"method": method, "params": {"threadId": "thread", **params}}
        )

    def start(self, turn="work", user=True):
        if user:
            self.client("turn/start")
        self.server("turn/started", turn={"id": turn})

    def finish(self, turn, status="completed", **fields):
        self.server("turn/completed", turn={"id": turn, "status": status, **fields})

    def tool(self, name, **args):
        return self.controller.tool("thread", name, args)

    def hook(self, name, **kwargs):
        return self.controller.hook(
            {
                "session_id": "session",
                "cwd": str(self.root),
                "hook_event_name": name,
                **kwargs,
            }
        )

    def queue(self):
        checkpoint = self.tool("save_handoff", **HANDOFF)["checkpoint"]
        self.assertEqual(
            self.tool("request_compaction"), {"queued": True, "checkpoint": checkpoint}
        )
        self.assertEqual(self.sent, [])
        return checkpoint

    def compact_item(self, turn="compact"):
        self.server(
            "item/completed",
            turnId=turn,
            item={"id": "item", "type": "contextCompaction"},
        )

    def acknowledge(self):
        self.controller.event({"id": self.sent[0]["id"], "result": {}})

    def test_resume_requires_matching_item_completion_and_acceptance(self):
        checkpoint = self.queue()
        self.finish("stale")
        self.assertEqual(self.sent, [])
        self.finish("work")
        self.assertEqual(
            [item["method"] for item in self.sent], ["thread/compact/start"]
        )
        self.start("compact", user=False)
        self.compact_item("work")
        self.compact_item()
        self.finish("compact")
        self.assertEqual(len(self.sent), 1)
        self.acknowledge()
        self.assertEqual(
            [item["method"] for item in self.sent],
            ["thread/compact/start", "turn/start"],
        )
        text = self.sent[1]["params"]["input"][0]["text"]
        self.assertIn("Readers must keep running", text)
        self.assertIn("Run the migration", text)
        self.finish("compact")
        self.acknowledge()
        self.assertEqual(len(self.sent), 2)
        saved = json.loads((self.root / "sessions/thread/state.json").read_text())
        self.assertEqual(saved["delivered"], checkpoint)

    def test_failed_and_unconfirmed_compactions_do_not_resume(self):
        self.queue()
        self.finish("work")
        self.acknowledge()
        self.start("compact", user=False)
        self.compact_item("work")
        self.finish("compact")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.tool("context_status")["phase"], "recovery")

    def test_exception_in_compact_request_does_not_resume(self):
        self.queue()
        self.finish("work")
        self.controller.event({"id": self.sent[0]["id"], "error": {"code": -1}})
        self.start("compact", user=False)
        self.compact_item()
        self.finish("compact")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.tool("context_status")["phase"], "recovery")

    def test_user_start_cancels_pending_resume(self):
        self.queue()
        self.finish("work")
        self.acknowledge()
        self.start("compact", user=False)
        self.client("turn/start")
        self.compact_item()
        self.finish("compact")
        self.assertEqual(len(self.sent), 1)

    def test_background_title_thread_does_not_cancel_work(self):
        self.client("thread/start", ephemeral=True, threadSource="thread_title")
        self.queue()

    def test_switching_chats_prevents_late_requests_from_previous_turn(self):
        self.tool("save_handoff", **HANDOFF)
        self.client("thread/resume")
        self.assertIn("error", self.tool("request_compaction"))
        self.finish("work")
        self.assertEqual(self.sent, [])

    def test_cancelled_work_never_compacts(self):
        self.queue()
        self.client("turn/interrupt", turnId="work")
        self.finish("work")
        self.assertEqual(self.sent, [])
        self.assertIn("error", self.tool("request_compaction"))

    def test_native_compaction_restores_once_and_does_not_start_turn(self):
        self.queue()
        self.hook("PreCompact")
        self.compact_item("work")
        self.hook("PostCompact")
        context = self.hook("SessionStart", source="compact")
        self.assertIn(
            "Run the migration", context["hookSpecificOutput"]["additionalContext"]
        )
        self.assertEqual(self.hook("SessionStart", source="compact"), {})
        self.finish("work")
        self.assertEqual(self.sent, [])

    def test_manual_compact_delivers_on_next_prompt(self):
        self.tool("save_handoff", **HANDOFF)
        self.finish("work")
        self.client("thread/compact/start")
        self.start("manual", user=False)
        self.hook("PreCompact")
        self.compact_item("manual")
        self.hook("PostCompact")
        self.finish("manual")
        self.start("next")
        context = self.hook("SessionStart", source="compact")
        self.assertIn(
            "Run the migration", context["hookSpecificOutput"]["additionalContext"]
        )
        self.assertEqual(self.hook("SessionStart", source="compact"), {})
        self.assertEqual(self.sent, [])

    def test_restart_preserves_memory_without_replaying_ready_work(self):
        checkpoint = self.queue()
        self.controller.close()
        self.connect()
        self.finish("work")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.tool("read_handoff", checkpoint=checkpoint), HANDOFF)
        self.assertEqual(self.tool("context_status")["phase"], "recovery")

    def test_threshold_notices_use_last_usage_and_only_notify_once_per_tier(self):
        def usage(last):
            self.server(
                "thread/tokenUsage/updated",
                turnId="work",
                tokenUsage={
                    "total": {"totalTokens": 5_000},
                    "modelContextWindow": 100,
                    "last": {"totalTokens": last},
                },
            )

        usage(49)
        self.assertEqual(self.sent, [])
        usage(50)
        usage(54)
        usage(65)
        usage(75)
        usage(85)
        self.assertEqual([item["method"] for item in self.sent], ["turn/steer"] * 3)
        self.assertTrue(
            all(item["params"]["expectedTurnId"] == "work" for item in self.sent)
        )
        self.assertEqual(self.tool("context_status")["fraction"], 0.85)

    def test_new_work_needs_its_own_checkpoint(self):
        self.tool("save_handoff", **HANDOFF)
        self.finish("work")
        self.start("new-work")
        self.assertIn("error", self.tool("request_compaction"))
        self.finish("new-work")
        self.assertEqual(self.sent, [])

    def test_finished_handoff_prevents_compaction(self):
        self.tool("save_handoff", **(HANDOFF | {"task_complete": True}))
        self.assertIn("error", self.tool("request_compaction"))
        self.finish("work")
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
