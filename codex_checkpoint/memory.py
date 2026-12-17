"""Durable, thread-local handoffs for codex-checkpoint."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path


def _array(item: dict) -> dict:
    return {"type": "array", "items": item}


def _record(*fields: str) -> dict:
    return {
        "type": "object",
        "properties": {field: {"type": "string"} for field in fields},
        "required": list(fields),
        "additionalProperties": False,
    }


SAVE_SCHEMA = {
    "type": "object",
    "properties": {
        "objective": {"type": "string"},
        "completed": _array({"type": "string"}),
        "decisions": _array(_record("decision", "reason")),
        "failed_attempts": _array(_record("approach", "reason")),
        "changed_files": _array({"type": "string"}),
        "verification": _array({"type": "string"}),
        "constraints": _array({"type": "string"}),
        "next_step": {"type": "string"},
        "remaining": _array({"type": "string"}),
        "task_complete": {"type": "boolean"},
    },
    "required": ["objective", "next_step", "task_complete"],
    "additionalProperties": False,
}

_THREAD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_CHECKPOINT_ID = re.compile(r"[0-9]{3,18}")
_PRIVACY_FIELDS = ("decisions", "failed_attempts", "constraints")
_HISTORY_FIELDS = ("completed", "decisions", "verification")
_SECTIONS = {
    "objective": "Objective",
    "next_step": "Next step",
    "completed": "Completed",
    "verification": "Verification",
    "decisions": "Decisions",
    "failed_attempts": "Failed attempts",
    "changed_files": "Changed files",
    "constraints": "User constraints",
    "remaining": "Remaining work",
    "task_complete": "Task complete",
}


def _validate(value: object, schema: dict, field: str) -> None:
    kind = schema["type"]
    expected = {"array": list, "boolean": bool, "object": dict, "string": str}
    if not isinstance(value, expected[kind]):
        raise ValueError(f"{field} must be a JSON {kind}")  # noqa: TRY004 - invalid JSON payload
    if kind == "object":
        properties = schema["properties"]
        if value.keys() - properties.keys() or schema["required"] - value.keys():
            raise ValueError(f"{field} has unexpected or missing arguments")
        for name, item in value.items():
            _validate(item, properties[name], name)
    elif kind == "array":
        for item in value:
            _validate(item, schema["items"], field)


def _json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode()


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError(f"Invalid memory directory: {path.name}") from None
    else:
        _sync_directory(path.parent)


def _read_file(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError(f"Invalid memory file: {path.name}")
        return source.read()


def _write_file(path: Path, contents: bytes) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(contents)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _section(field: str, value: object) -> str:
    if isinstance(value, list):
        item_schema = SAVE_SCHEMA["properties"][field]["items"]
        entries = [
            " — ".join(entry[name] for name in item_schema["required"])
            if isinstance(entry, dict)
            else entry
            for entry in value
        ]
        body = "\n".join(f"- {entry}" for entry in entries)
    elif isinstance(value, bool):
        body = "Yes" if value else "No"
    else:
        body = value
    return f"## {_SECTIONS[field]}\n\n{body}\n\n"


def _markdown(data: dict) -> str:
    return "".join(_section(field, data[field]) for field in _SECTIONS if field in data)


class Memory:
    """Archive handoffs and publish the current checkpoint with one manifest."""

    def __init__(self, root: Path, thread: str, cwd: str, config: dict):
        if not _THREAD_ID.fullmatch(thread):
            raise ValueError("Invalid codex-checkpoint thread ID")
        self.root = root.resolve()
        self.session = self.root / "sessions" / thread
        self.checkpoints = self.session / "checkpoints"
        self.identity = {"thread": thread, "cwd": str(Path(cwd).resolve())}
        settings = config.get("memory", {})
        recovery = config.get("recovery", {})
        self.limit = settings.get("max_checkpoints", 10)
        self.restore_budget = settings.get("max_restore_tokens", 4000)
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("max_checkpoints must be a positive integer")
        if type(self.restore_budget) is not int or self.restore_budget < 1:
            raise ValueError("max_restore_tokens must be a positive integer")
        self.excluded = {
            field
            for field in _PRIVACY_FIELDS
            if not settings.get(f"save_{field}", True)
        }
        self.verify_checkpoint = recovery.get("verify_checkpoint", True)

    @contextmanager
    def _locked(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _directory(self.session.parent)
        _directory(self.session)
        lock = self.session / ".memory.lock"
        fd = os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Invalid memory lock")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _manifest(self) -> dict:
        try:
            manifest = json.loads(_read_file(self.session / "memory.json"))
        except FileNotFoundError:
            return {"identity": self.identity, "checkpoints": [], "history": {}}
        if not isinstance(manifest, dict):
            raise ValueError("Invalid memory manifest")  # noqa: TRY004 - malformed on-disk JSON
        if manifest.get("identity") != self.identity:
            raise ValueError(
                "Memory belongs to a different thread or working directory"
            )
        ids = manifest.get("checkpoints")
        if not isinstance(ids, list) or not all(
            isinstance(item, str) and _CHECKPOINT_ID.fullmatch(item) for item in ids
        ):
            raise ValueError("Invalid checkpoint list")
        history = manifest.get("history")
        if not isinstance(history, dict) or history.keys() - {
            *_HISTORY_FIELDS,
            "constraints",
        }:
            raise ValueError("Invalid memory history")
        for field, entries in history.items():
            _validate(entries, SAVE_SCHEMA["properties"][field], field)
        return manifest

    def _archive(self, checkpoint: str) -> tuple[dict, dict]:
        if not _CHECKPOINT_ID.fullmatch(checkpoint):
            raise ValueError("Invalid checkpoint ID")
        folder = self.checkpoints / checkpoint
        for path in (self.checkpoints, folder):
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError("Invalid checkpoint directory")
        metadata = json.loads(_read_file(folder / "metadata.json"))
        if not isinstance(metadata, dict) or not isinstance(metadata.get("turn"), str):
            raise ValueError("Invalid checkpoint metadata")  # noqa: TRY004 - malformed on-disk JSON
        if (
            metadata.get("identity") != self.identity
            or metadata.get("id") != checkpoint
        ):
            raise ValueError("Checkpoint identity mismatch")
        handoff = _read_file(folder / "handoff.md")
        digest = metadata.pop("sha256", None)
        if sha256(_json(metadata) + handoff).hexdigest() != digest:
            raise ValueError("Checkpoint checksum mismatch")
        data = metadata.get("data")
        _validate(data, SAVE_SCHEMA, "handoff")
        return metadata, self._filtered(data)

    def _filtered(self, data: dict) -> dict:
        return {key: value for key, value in data.items() if key not in self.excluded}

    def _select(self, manifest: dict, checkpoint: str | None) -> str:
        ids = manifest["checkpoints"]
        if checkpoint is None and ids:
            return ids[-1]
        if checkpoint is not None and checkpoint in ids:
            return checkpoint
        raise FileNotFoundError("codex-checkpoint checkpoint not found")

    def save(self, turn: str, data: dict) -> str:
        """Persist the handoff and return the committed checkpoint ID."""
        if not isinstance(turn, str) or not turn:
            raise ValueError("Invalid codex-checkpoint turn ID")
        _validate(data, SAVE_SCHEMA, "handoff")
        data = self._filtered(data)
        with self._locked():
            manifest = self._manifest()
            _directory(self.checkpoints)
            ids = manifest["checkpoints"]
            number = int(ids[-1]) + 1 if ids else 1
            checkpoint = f"{number:03d}"
            while os.path.lexists(self.checkpoints / checkpoint):
                number += 1
                checkpoint = f"{number:03d}"

            handoff = _markdown(data).encode()
            metadata = {
                "id": checkpoint,
                "identity": self.identity,
                "turn": turn,
                "created_at": datetime.now(UTC).isoformat(),
                "data": data,
            }
            metadata["sha256"] = sha256(_json(metadata) + handoff).hexdigest()
            with tempfile.TemporaryDirectory(dir=self.checkpoints) as temporary:
                staging = Path(temporary)
                _write_file(staging / "handoff.md", handoff)
                _write_file(staging / "metadata.json", _json(metadata))
                staging.rename(self.checkpoints / checkpoint)
                _sync_directory(self.checkpoints)
            if self.verify_checkpoint:
                self._archive(checkpoint)

            history = self._filtered(manifest["history"])
            for field in _HISTORY_FIELDS:
                if field in data:
                    entries = history.setdefault(field, [])
                    entries.extend(item for item in data[field] if item not in entries)
            if "constraints" in data:
                history["constraints"] = data["constraints"]

            ids = [*ids, checkpoint]
            new_manifest = {
                "identity": self.identity,
                "checkpoints": ids[-self.limit :],
                "history": history,
            }
            _write_file(self.session / "memory.json", _json(new_manifest))
            # Only publish Markdown views of committed checkpoints.
            _write_file(self.session / "HANDOFF.md", handoff)
            _write_file(
                self.session / "DECISIONS.md",
                _markdown(
                    {
                        "decisions": history.get("decisions", []),
                    }
                ).encode(),
            )
            _write_file(
                self.session / "PROGRESS.md",
                _markdown(
                    {
                        "completed": history.get("completed", []),
                        "verification": history.get("verification", []),
                        "remaining": data.get("remaining", []),
                        "task_complete": data["task_complete"],
                    }
                ).encode(),
            )
            _write_file(
                self.session / "CONSTRAINTS.md",
                _markdown(
                    {
                        "constraints": history.get("constraints", []),
                    }
                ).encode(),
            )

            for expired in ids[: -self.limit]:
                shutil.rmtree(self.checkpoints / expired, ignore_errors=True)
            if len(ids) > self.limit:
                _sync_directory(self.checkpoints)
            return checkpoint

    def read(self, checkpoint: str | None = None) -> dict:
        """Return the saved arguments after verifying the selected checkpoint."""
        with self._locked():
            return self._archive(self._select(self._manifest(), checkpoint))[1]

    def latest(self) -> dict:
        """Return identifying information about the latest verified handoff."""
        with self._locked():
            manifest = self._manifest()
            if not manifest["checkpoints"]:
                return {}
            checkpoint = self._select(manifest, None)
            metadata, data = self._archive(checkpoint)
            return {
                "id": checkpoint,
                "turn": metadata["turn"],
                "task_complete": data["task_complete"],
            }

    def restore(self) -> str:
        """Build a bounded continuation prompt from the latest verified handoff."""
        with self._locked():
            manifest = self._manifest()
            checkpoint = self._select(manifest, None)
            _, data = self._archive(checkpoint)
            history = self._filtered(manifest["history"])
            for field in ("decisions", "constraints"):
                if field in history:
                    data[field] = history[field]
        notice = b"Review these saved notes against current files and the latest user instructions.\n\n"
        budget = self.restore_budget
        if budget < len(notice) * 2:
            notice = b""
        next_step = _section("next_step", data.pop("next_step")).encode()
        objective = _section("objective", data.pop("objective")).encode()
        essential = budget - len(notice)
        next_step = next_step[: max(essential // 2, essential - len(objective))]
        rest = (objective + _markdown(data).encode())[: essential - len(next_step)]
        # A token consumes at least one byte in Codex's byte-based tokenizers.
        return (
            notice.decode()
            + next_step.decode(errors="ignore")
            + rest.decode(errors="ignore")
        )

    def search(self, query: str) -> str:
        """Find case-insensitive matches in session notes and retained handoffs."""
        term = query.strip().casefold()
        with self._locked():
            manifest = self._manifest()
            results = []

            def match(checkpoint: str | None, field: str, value: object) -> None:
                for item in value if isinstance(value, list) else [value]:
                    candidate = (
                        item if isinstance(item, str) else _json(item).decode().strip()
                    )
                    start = candidate.casefold().find(term)
                    if start >= 0 and len(results) < 20:
                        offset = max(0, start - 80)
                        results.append(
                            {
                                "checkpoint": checkpoint,
                                "field": field,
                                "excerpt": candidate[offset : offset + 320],
                            }
                        )

            if term:
                for checkpoint in reversed(manifest["checkpoints"]):
                    _, data = self._archive(checkpoint)
                    for field, value in data.items():
                        match(checkpoint, field, value)
                for field, value in self._filtered(manifest["history"]).items():
                    match(None, field, value)
            return _json(results).decode()

    def backup(self) -> None:
        """Keep a separate copy of the last verified handoff for recovery."""
        with self._locked():
            manifest = self._manifest()
            if manifest["checkpoints"]:
                checkpoint = self._select(manifest, None)
                metadata, data = self._archive(checkpoint)
                metadata["data"] = data
                handoff = _markdown(data)
                _write_file(
                    self.session / "emergency.json",
                    _json(
                        {
                            "metadata": metadata,
                            "handoff": handoff,
                            "sha256": sha256(
                                _json(metadata) + handoff.encode()
                            ).hexdigest(),
                        }
                    ),
                )
