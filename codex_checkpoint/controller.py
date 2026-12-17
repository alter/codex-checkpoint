"""Coordinate checkpoints with native Codex turns and compaction notifications."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from time import time
from uuid import uuid4

from .memory import Memory

LOG = logging.getLogger(__name__)
THREAD_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
INTENT_METHODS = {
    "thread/archive",
    "thread/delete",
    "thread/revert",
    "thread/unsubscribe",
    "turn/start",
    "turn/steer",
    "turn/interrupt",
    "thread/compact/start",
    "thread/queue/add",
    "thread/queue/start",
    "review/start",
}
NOTICE = (
    (
        "Finish the current logical step and choose a checkpoint before compaction. "
        "Call save_handoff with progress, decisions and their reasons, constraints, "
        "and the next step, then call request_compaction and finish this turn. "
        "If the task is nearly done, finish it without compaction."
    ),
    (
        "Finish the current operation and save a handoff now. If work remains, "
        "call request_compaction after the save succeeds and finish this turn."
    ),
    (
        "Save a handoff urgently. If work remains, call request_compaction after "
        "the save succeeds and finish this turn."
    ),
)
STORAGE_ERRORS = (OSError, ValueError, KeyError)


def _text_input(text: str) -> list[dict]:
    return [{"type": "text", "text": text, "text_elements": []}]


@dataclass
class _Thread:
    id: str
    cwd: str
    session: str
    memory: Memory
    fd: int
    phase: str = "working"
    active: str | None = None
    requested_turn: str | None = None
    compact_turn: str | None = None
    checkpoint: str | None = None
    delivered: str | None = None
    last_attempt: float = 0
    attempts: int = 0
    accepted: bool = False
    compacted: bool = False
    completed: bool = False
    native: bool = False
    pending_native: str | None = None
    user_start: bool = False
    queued_input: bool = False
    blocked: bool = False
    level: int = 0
    tokens: int | None = None
    window: int | None = None
    ended: set[str] = field(default_factory=set)


class Controller:
    """A single connection's view of the threads opened through that connection."""

    def __init__(self, root: Path, config: dict, send: Callable[[dict], None]):
        self.root = Path(root)
        self.config = config
        self.send = send
        self.lock = RLock()
        self.threads: dict[str, _Thread] = {}
        self.requests: dict[str, tuple[str, str]] = {}
        self.open_requests: set[str | int] = set()
        self.closed = False
        self.enabled = config.get("codex-checkpoint", {}).get("enabled", True)

    def _bind(self, info: dict) -> None:
        thread, cwd = info.get("id"), info.get("cwd")
        if not isinstance(thread, str) or not THREAD_ID.fullmatch(thread):
            return
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            return
        if info.get("parentThreadId") or info.get("ephemeral"):
            return
        cwd = str(Path(cwd).resolve())
        if existing := self.threads.get(thread):
            if existing.cwd != cwd:
                existing.blocked = True
                self._abort(existing, "recovery")
            return
        directory = self.root / "sessions" / thread
        fd = None
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            memory = Memory(self.root, thread, cwd, self.config)
            path = directory / "state.json"
            saved = (
                json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            )
            if not isinstance(saved, dict) or (
                saved and (saved.get("thread") != thread or saved.get("cwd") != cwd)
            ):
                raise ValueError("codex-checkpoint state has a different identity")
            state = _Thread(thread, cwd, info.get("sessionId") or thread, memory, fd)
            state.delivered = saved.get("delivered")
            state.checkpoint = saved.get("checkpoint")
            state.last_attempt = float(saved.get("last_attempt", 0))
            state.attempts = int(saved.get("attempts", 0))
            if saved.get("phase") in {"ready", "compacting", "restoring", "recovery"}:
                state.phase = "recovery"
            self.threads[thread] = state
        except (*STORAGE_ERRORS, TypeError):
            if fd is not None:
                os.close(fd)
            LOG.warning(
                "Could not acquire codex-checkpoint state for thread %s", thread
            )

    def _persist(self, s: _Thread) -> bool:
        directory = self.root / "sessions" / s.id
        data = {
            "thread": s.id,
            "cwd": s.cwd,
            "phase": s.phase,
            "turn": s.active,
            "requested_turn": s.requested_turn,
            "compact_turn": s.compact_turn,
            "checkpoint": s.checkpoint,
            "delivered": s.delivered,
            "last_attempt": s.last_attempt,
            "attempts": s.attempts,
        }
        temp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as handle:
                temp = Path(handle.name)
                json.dump(data, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, directory / "state.json")
            os.fsync(s.fd)
            return True
        except OSError:
            s.phase = "recovery"
            s.blocked = True
            LOG.warning("Could not persist codex-checkpoint state for thread %s", s.id)
            return False
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def _abort(self, s: _Thread, phase: str = "paused") -> None:
        self.requests = {
            key: req for key, req in self.requests.items() if req[0] != s.id
        }
        s.phase = phase
        s.requested_turn = s.compact_turn = None
        s.accepted = s.compacted = s.completed = False
        s.native = False
        s.pending_native = None
        self._persist(s)

    def _rpc(self, s: _Thread, method: str, **params) -> None:
        request_id = f"codex-checkpoint-{uuid4()}"
        if method != "turn/steer":
            self.requests[request_id] = (s.id, method)
        try:
            self.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": {"threadId": s.id, **params},
                }
            )
        except (OSError, RuntimeError, ValueError):
            self.requests.pop(request_id, None)
            self._abort(s, "recovery")
            LOG.warning(
                "codex-checkpoint could not send %s for thread %s", method, s.id
            )

    def client(self, message: dict) -> None:
        """Record user intent before forwarding the user's frame upstream."""
        with self.lock:
            if self.closed or not self.enabled:
                return
            method, params = message.get("method"), message.get("params") or {}
            if method in {"thread/start", "thread/resume", "thread/fork"}:
                self.open_requests.add(message.get("id"))
                if method == "thread/start" and params.get("ephemeral"):
                    return
                for state in self.threads.values():
                    if (
                        state.active
                        or state.pending_native
                        or state.phase
                        in {
                            "ready",
                            "compacting",
                            "restoring",
                        }
                    ):
                        self._abort(state)
                return
            s = self.threads.get(params.get("threadId"))
            if not s or method not in INTENT_METHODS:
                return
            if method in {"thread/queue/add", "thread/queue/start"}:
                s.queued_input = True
            s.user_start = method == "turn/start" and s.active is None
            if (
                method == "turn/start"
                and params.get("cwd")
                and str(Path(params["cwd"]).resolve()) != s.cwd
            ):
                s.blocked = True
            # Manual /compact can defer SessionStart until the next prompt.
            pending = s.pending_native if s.user_start and not s.blocked else None
            self._abort(s)
            s.pending_native = pending
            if method == "thread/compact/start" and not s.blocked:
                s.native = True
                s.phase = "working"

    def _usage(self, s: _Thread, params: dict) -> None:
        if params.get("turnId") != s.active or s.active is None:
            return
        usage = params.get("tokenUsage", {})
        window = usage.get("modelContextWindow")
        tokens = (usage.get("last") or {}).get("totalTokens")
        if (
            type(window) is not int
            or window <= 0
            or type(tokens) is not int
            or tokens < 0
        ):
            s.tokens = s.window = None
            return
        s.tokens, s.window = tokens, window
        if s.phase not in {"working", "preparing"} or s.native or s.blocked:
            return
        cfg = self.config.get("context", {})
        thresholds = (
            cfg.get("prepare_threshold", 0.50),
            cfg.get("save_threshold", 0.65),
            cfg.get("emergency_threshold", 0.75),
        )
        ratio = tokens / window
        level = max(
            (index for index, cutoff in enumerate(thresholds, 1) if ratio >= cutoff),
            default=0,
        )
        if level <= s.level:
            return
        s.level = level
        s.phase = "preparing"
        if level == 3:
            try:
                s.memory.backup()
            except STORAGE_ERRORS:
                LOG.warning(
                    "Could not back up codex-checkpoint memory for thread %s", s.id
                )
        self._rpc(
            s,
            "turn/steer",
            expectedTurnId=s.active,
            input=_text_input(
                f"[codex-checkpoint] Context usage {ratio:.0%}. {NOTICE[level - 1]}"
            ),
        )

    def _start(self, s: _Thread, turn: str) -> None:
        if turn in s.ended or turn == s.active:
            return
        if s.phase == "compacting":
            if s.compact_turn is not None or s.active is not None:
                self._abort(s)
            else:
                s.compact_turn = turn
                self._persist(s)
        elif s.phase in {"ready", "finished"}:
            self._abort(s)
        if s.user_start:
            s.phase = "working"
            s.attempts = 0
            s.checkpoint = None
            s.user_start = False
            s.native = False
            s.queued_input = False
        elif s.phase == "restoring":
            s.phase = "working"
            self._persist(s)
        s.active = turn
        s.level = 0
        s.tokens = s.window = None

    def _complete(self, s: _Thread, turn: dict) -> None:
        turn_id = turn.get("id")
        if turn_id is None or turn_id != s.active:
            return
        s.ended.add(turn_id)
        s.active = None
        if turn.get("status") != "completed":
            self._abort(
                s, "paused" if turn.get("status") == "interrupted" else "recovery"
            )
            return
        has_item = any(
            item.get("type") == "contextCompaction" for item in turn.get("items", [])
        )
        if s.phase == "compacting" and turn_id == s.compact_turn:
            s.compacted |= has_item
            if not s.compacted:
                self._abort(s, "recovery")
                return
            s.completed = True
            self._finish_compaction(s)
        elif s.phase == "ready" and turn_id == s.requested_turn:
            if s.native or has_item or s.queued_input:
                self._abort(s)
                return
            try:
                self._verify_checkpoint(s, turn_id)
            except STORAGE_ERRORS:
                self._abort(s, "recovery")
                return
            s.phase = "compacting"
            s.last_attempt = time()
            s.attempts += 1
            if self._persist(s):
                self._rpc(s, "thread/compact/start")
        elif s.phase == "preparing":
            s.phase = "working"

    def _verify_checkpoint(self, s: _Thread, turn: str | None) -> dict:
        latest = s.memory.latest()
        if (
            not latest
            or latest.get("turn") != turn
            or latest.get("id") != s.checkpoint
            or latest.get("task_complete") is not False
        ):
            raise ValueError("The queued handoff no longer matches this turn")
        if self.config.get("recovery", {}).get("verify_checkpoint", True):
            s.memory.read(s.checkpoint)
        return latest

    def _finish_compaction(self, s: _Thread) -> None:
        if s.phase != "compacting" or not (s.accepted and s.compacted and s.completed):
            return
        if s.blocked or s.queued_input:
            self._abort(s)
            return
        requested_turn = s.requested_turn
        s.attempts = 0
        self._abort(s, "restoring")
        if s.blocked:
            return
        if (
            not self.config.get("codex-checkpoint", {}).get("auto_resume", True)
            or s.delivered == s.checkpoint
        ):
            self._abort(s, "working")
            return
        try:
            self._verify_checkpoint(s, requested_turn)
            restoration = s.memory.restore()
            if not restoration:
                raise ValueError("The handoff contains no recovery context")
        except STORAGE_ERRORS:
            self._abort(s, "recovery")
            return
        s.delivered = s.checkpoint
        if self._persist(s):
            self._rpc(
                s,
                "turn/start",
                input=_text_input(
                    "[codex-checkpoint] Continue the unfinished user task. Verify the checkpoint "
                    "against current files and the latest user instructions before acting.\n\n"
                    + restoration
                ),
            )

    def event(self, message: dict) -> None:
        with self.lock:
            if self.closed or not self.enabled:
                return
            request_id = message.get("id")
            method, params = message.get("method"), message.get("params") or {}
            if method is None and request_id in self.open_requests:
                self.open_requests.remove(request_id)
                result = message.get("result") or {}
                self._bind(result.get("thread") or {})
            if method == "thread/started":
                self._bind(params.get("thread") or {})
            if method is None and (request := self.requests.pop(request_id, None)):
                s = self.threads[request[0]]
                if request[1] == "thread/compact/start" and s.phase == "compacting":
                    if "error" in message or "result" not in message:
                        self._abort(s, "recovery")
                    else:
                        s.accepted = True
                        self._finish_compaction(s)
                elif request[1] == "turn/start" and "error" in message:
                    self._abort(s, "recovery")
            s = self.threads.get(params.get("threadId"))
            if s is None or s.blocked:
                return
            if method == "thread/tokenUsage/updated":
                self._usage(s, params)
            elif method == "turn/started":
                if isinstance(turn := (params.get("turn") or {}).get("id"), str):
                    self._start(s, turn)
            elif method == "turn/completed":
                self._complete(s, params.get("turn") or {})
            elif method in {"item/started", "item/completed"}:
                item_type = (params.get("item") or {}).get("type")
                event_turn = params.get("turnId")
                if item_type == "userMessage" and event_turn == s.compact_turn:
                    self._abort(s)
                if item_type != "contextCompaction":
                    return
                if event_turn == s.compact_turn and s.phase == "compacting":
                    if method == "item/completed":
                        s.compacted = True
                elif event_turn == s.active and event_turn is not None:
                    if s.phase == "ready":
                        self._abort(s, "working")
                    s.native = True

    def tool(self, thread: str, name: str, args: dict):
        with self.lock:
            s = self.threads.get(thread)
            if not self.enabled or self.closed or not s or s.blocked:
                return {
                    "error": "codex-checkpoint has no verified workspace for this thread"
                }
            try:
                if name == "context_status":
                    return {
                        "phase": s.phase,
                        "turn": s.active,
                        "checkpoint": s.checkpoint,
                        "tokens": s.tokens,
                        "context_window": s.window,
                        "fraction": s.tokens / s.window if s.window else None,
                    }
                if name == "save_handoff":
                    if not s.active or s.phase not in {
                        "working",
                        "preparing",
                        "ready",
                        "finished",
                        "recovery",
                    }:
                        return {
                            "error": "codex-checkpoint requires an active work turn"
                        }
                    if s.phase == "ready":
                        self._abort(s, "working")
                    s.checkpoint = s.memory.save(s.active, args)
                    s.phase = "finished" if args["task_complete"] else "working"
                    if not self._persist(s):
                        return {
                            "error": "Handoff saved, but controller state could not be recorded"
                        }
                    return {"checkpoint": s.checkpoint}
                if name == "request_compaction":
                    return self._queue(s)
                if name == "read_handoff":
                    return s.memory.read(args.get("checkpoint"))
                if name == "search_history":
                    query = args.get("query")
                    if not isinstance(query, str) or not query.strip():
                        return {"error": "A search query is required"}
                    return {"matches": json.loads(s.memory.search(query))}
                return {"error": "Unknown codex-checkpoint tool"}
            except (*STORAGE_ERRORS, TypeError) as exc:
                if name in {"save_handoff", "request_compaction"}:
                    self._abort(s, "recovery")
                if isinstance(exc, ValueError):
                    return {"error": str(exc)}
                return {
                    "error": "codex-checkpoint could not verify or access the saved handoff"
                }

    def _queue(self, s: _Thread) -> dict:
        if s.phase == "ready":
            return {"queued": True, "checkpoint": s.checkpoint}
        if (
            not s.active
            or s.phase not in {"working", "preparing"}
            or s.native
            or s.queued_input
        ):
            return {
                "error": "The current codex-checkpoint turn cannot be queued for compaction"
            }
        self._verify_checkpoint(s, s.active)
        cfg = self.config.get("compaction", {})
        if cfg.get("strategy", "agent_decides") != "agent_decides":
            return {"error": "Agent-requested compaction is disabled"}
        if s.attempts > cfg.get("max_consecutive_retries", 2):
            return {
                "error": "codex-checkpoint reached its consecutive compaction retry limit"
            }
        if time() - s.last_attempt < cfg.get("min_interval_seconds", 300):
            return {"error": "The minimum interval between compactions has not elapsed"}
        s.phase = "ready"
        s.requested_turn = s.active
        if not self._persist(s):
            return {"error": "codex-checkpoint could not record the compaction request"}
        return {"queued": True, "checkpoint": s.checkpoint}

    def hook(self, event: dict) -> dict:
        with self.lock:
            if self.closed or not self.enabled:
                return {}
            cwd = event.get("cwd")
            if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                return {}
            cwd = str(Path(cwd).resolve())
            thread = event.get("thread_id")
            session = event.get("session_id")
            if thread:
                matches = [
                    s for s in self.threads.values() if s.id == thread and s.cwd == cwd
                ]
            else:
                matches = [
                    s
                    for s in self.threads.values()
                    if session and session in {s.session, s.id} and s.cwd == cwd
                ]
            if len(matches) != 1 or matches[0].blocked:
                return {}
            s = matches[0]
            name = event.get("hook_event_name")
            turn = event.get("turn_id")
            if turn and s.active and turn != s.active:
                return {}
            if name == "Interrupt":
                self._abort(s)
            elif (
                name == "PreCompact"
                and s.phase == "compacting"
                and event.get("trigger") in {"auto", "automatic"}
            ):
                self._abort(s, "working")
                s.native = True
            elif name == "PreCompact" and s.phase in {"working", "preparing", "ready"}:
                if s.phase == "ready":
                    self._abort(s, "working")
                s.native = True
            elif name == "PostCompact" and s.native:
                s.pending_native = s.checkpoint
                LOG.info("Observed native compaction for thread %s", s.id)
            elif (
                name == "SessionStart"
                and event.get("source") == "compact"
                and (
                    s.pending_native
                    or (s.native and s.phase in {"working", "preparing"})
                )
            ):
                try:
                    expected = s.pending_native or s.checkpoint
                    s.pending_native = None
                    latest = s.memory.latest()
                    checkpoint = latest.get("id")
                    if (
                        checkpoint != expected
                        or not checkpoint
                        or checkpoint == s.delivered
                        or latest.get("task_complete") is not False
                    ):
                        return {}
                    context = s.memory.restore()
                    if context:
                        s.delivered = checkpoint
                        if self._persist(s):
                            return {
                                "hookSpecificOutput": {
                                    "hookEventName": "SessionStart",
                                    "additionalContext": context,
                                }
                            }
                except STORAGE_ERRORS:
                    self._abort(s, "recovery")
            # Stop leaves the request queued. The definitive status arrives via turn/completed.
            return {}

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            for s in self.threads.values():
                if s.phase in {"ready", "compacting", "restoring"}:
                    self._abort(s, "recovery")
                os.close(s.fd)
            self.threads.clear()
            self.requests.clear()
            self.open_requests.clear()
