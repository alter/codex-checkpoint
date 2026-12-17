import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from codex_checkpoint.memory import Memory


def handoff(**fields):
    return {
        "objective": "Finish the task",
        "next_step": "Run the targeted checks",
        "task_complete": False,
        **fields,
    }


class MemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cwd = str(self.root / "workspace")

    def memory(self, **settings):
        return Memory(self.root, "thread-1", self.cwd, {"memory": settings})

    def test_checkpoint_round_trips_original_arguments(self):
        memory = self.memory()
        data = handoff(
            decisions=[{"reason": "Fits the project", "decision": "Use SQLite"}]
        )
        checkpoint = memory.save("turn-1", data)
        self.assertEqual(self.memory().read(checkpoint), data)
        self.assertEqual(
            memory.latest(),
            {"id": checkpoint, "turn": "turn-1", "task_complete": False},
        )
        self.assertIn("Use SQLite — Fits the project", memory.restore())

    def test_prunes_archive_and_preserves_decision_history(self):
        memory = self.memory(max_checkpoints=1)
        first = memory.save(
            "turn-1",
            handoff(
                decisions=[
                    {"decision": "Choose SQLite", "reason": "Simpler setup"},
                ]
            ),
        )
        second = memory.save("turn-2", handoff(completed=["Created schema"]))
        self.assertFalse((memory.checkpoints / first).exists())
        with self.assertRaises(FileNotFoundError):
            memory.read(first)
        self.assertEqual(memory.latest()["id"], second)
        self.assertIn("Choose SQLite", memory.restore())
        self.assertIn(
            "Choose SQLite", json.loads(memory.search("sqlite"))[0]["excerpt"]
        )

    def test_excluded_memory_is_absent_from_all_saved_views(self):
        memory = self.memory(
            save_decisions=False, save_failed_attempts=False, save_constraints=False
        )
        public = handoff()
        memory.save(
            "turn-1",
            {
                **public,
                "decisions": [{"decision": "private-marker", "reason": "Excluded"}],
                "failed_attempts": [
                    {"approach": "private-marker", "reason": "Excluded"}
                ],
                "constraints": ["private-marker"],
            },
        )
        memory.backup()
        self.assertEqual(memory.read(), public)
        self.assertEqual(json.loads(memory.search("private-marker")), [])
        for path in memory.session.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"private-marker", path.read_bytes())

    def test_detects_corruption_and_wrong_working_directory(self):
        memory = self.memory()
        checkpoint = memory.save("turn-1", handoff())
        other = Memory(self.root, "thread-1", "/other", {})
        with self.assertRaisesRegex(ValueError, "working directory"):
            other.read()
        with self.assertRaises(ValueError):
            Memory(self.root, "../outside", self.cwd, {})
        with self.assertRaises(FileNotFoundError):
            memory.read("../../outside")
        (memory.checkpoints / checkpoint / "handoff.md").write_text("modified")
        with self.assertRaisesRegex(ValueError, "checksum"):
            memory.latest()

    def test_rejects_malformed_manifest_and_metadata(self):
        memory = self.memory()
        checkpoint = memory.save("turn-1", handoff())
        manifest = memory.session / "memory.json"
        original = manifest.read_bytes()
        manifest.write_text("[]")
        with self.assertRaises(ValueError):
            memory.latest()
        manifest.write_bytes(original)
        (memory.checkpoints / checkpoint / "metadata.json").write_text("[]")
        with self.assertRaises(ValueError):
            memory.latest()

    def test_restore_is_bounded_and_prioritizes_the_next_step(self):
        memory = self.memory(max_restore_tokens=260)
        memory.save("turn-1", handoff(objective="🎃" * 2000))
        restored = memory.restore()
        self.assertIn("Run the targeted checks", restored)
        self.assertLessEqual(len(restored.encode()), 260)

    def test_failed_manifest_publish_keeps_previous_checkpoint_readable(self):
        memory = self.memory()
        first = memory.save("turn-1", handoff())
        from codex_checkpoint.memory import _write_file

        def fail_manifest(path, data):
            if path.name == "memory.json":
                raise OSError("simulated manifest failure")
            _write_file(path, data)

        with (
            patch("codex_checkpoint.memory._write_file", side_effect=fail_manifest),
            self.assertRaisesRegex(OSError, "simulated manifest failure"),
        ):
            memory.save("turn-2", handoff(task_complete=True))
        self.assertEqual(memory.latest()["id"], first)
        self.assertFalse(memory.read()["task_complete"])
        self.assertEqual(
            (memory.session / "HANDOFF.md").read_bytes(),
            (memory.checkpoints / first / "handoff.md").read_bytes(),
        )
        memory.save("turn-3", handoff(task_complete=True))
        self.assertEqual(memory.latest()["turn"], "turn-3")

    def test_concurrent_writes_are_serialized(self):
        def save(index):
            return self.memory().save(f"turn-{index}", handoff(objective=str(index)))

        with ThreadPoolExecutor(max_workers=4) as executor:
            ids = list(executor.map(save, range(6)))
        memory = self.memory()
        self.assertEqual(len(set(ids)), 6)
        for index, checkpoint in enumerate(ids):
            self.assertEqual(memory.read(checkpoint)["objective"], str(index))

    def test_backup_survives_checkpoint_pruning(self):
        memory = self.memory(max_checkpoints=1)
        first = memory.save("turn-1", handoff())
        memory.backup()
        memory.save("turn-2", handoff(task_complete=True))
        backup = json.loads((memory.session / "emergency.json").read_text())
        self.assertEqual(backup["metadata"]["id"], first)
        self.assertEqual(backup["metadata"]["data"], handoff())
