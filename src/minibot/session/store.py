"""JSONL-based session state persistence."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .compaction import model_history
from .messages import normalize_session_message

PREVIEW_MAX_LEN = 60


@dataclass(frozen=True)
class SessionMeta:
    """Metadata for a persisted session."""

    session_id: str
    path: Path
    created_at: datetime
    modified_at: datetime
    message_count: int
    preview: str  # first user message, truncated

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "path": str(self.path),
            "created_at": self.created_at.isoformat(),
            "modified_at": self.modified_at.isoformat(),
            "message_count": self.message_count,
            "preview": self.preview,
        }


class SessionStore:
    """Low-level JSONL reader/writer for session history.

    Storage layout: ``<sessions_dir>/yyyy/mm/dd/<session_id>.jsonl``
    """

    def __init__(self, sessions_dir: Path) -> None:
        self._root = sessions_dir.resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._metadata: dict[Path, tuple[tuple[int, ...], SessionMeta]] = {}

    @staticmethod
    def _date_subdir(dt: datetime) -> str:
        return f"{dt:%Y/%m/%d}"

    def _resolve_path(self, session_id: str, date: datetime) -> Path:
        return self._root / self._date_subdir(date) / f"{session_id}.jsonl"

    def _find_path(self, session_id: str) -> Path | None:
        """Find an existing session file by scanning date subdirs."""
        for path in self._root.rglob(f"{session_id}.jsonl"):
            return path
        return None

    def runtime_state_path(self, session_id: str) -> Path | None:
        """Return the runtime sidecar path for an existing session file."""
        path = self._find_path(session_id)
        if path is None:
            return None
        return path.with_suffix(".runtime.json")

    def create(self, session_id: str, date: datetime | None = None) -> Path:
        """Create an empty JSONL file and return its path."""
        dt = date or datetime.now()
        path = self._resolve_path(session_id, dt)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
        return path

    def append(self, session_id: str, message: dict) -> None:
        """Append a single message to the session JSONL file."""
        path = self._find_path(session_id)
        if path is None:
            path = self.create(session_id)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(message, ensure_ascii=False) + "\n")

    def overwrite(self, session_id: str, messages: list[dict]) -> None:
        """Rewrite the session JSONL file with the provided messages."""
        path = self._find_path(session_id)
        if path is None:
            path = self.create(session_id)
        self._write_jsonl_atomic(path, messages)

    def project_durable_messages(self, session_id: str, messages: list[dict]) -> None:
        """Publish a journal snapshot idempotently while the run owns the session."""
        path = self._find_path(session_id)
        if path is None:
            path = self.create(session_id)
        previous = self._read_jsonl(path)
        positions = {
            message["message_id"]: index for index, message in enumerate(previous) if message.get("message_id")
        }
        result_anchors = self._tool_results_before_saved_answers(messages, previous, positions)
        insertions: dict[str, list[dict]] = {}
        for message in messages:
            message_id = message.get("message_id")
            if not message_id:
                continue
            if message_id in result_anchors:
                insertions.setdefault(result_anchors[message_id], []).append(message)
            elif message_id not in positions:
                positions[message_id] = len(previous)
                previous.append(message)
            elif message.get("interaction_type") == "askuserquestion":
                index = positions[message_id]
                previous[index] = {**previous[index], **message}
        if insertions:
            previous = [
                message
                for existing in previous
                for message in (*insertions.get(existing.get("message_id"), ()), existing)
            ]
        self._write_jsonl_atomic(path, previous)

    @staticmethod
    def _tool_results_before_saved_answers(
        messages: list[dict], previous: list[dict], positions: dict[str, int],
    ) -> dict[str, str]:
        anchors: dict[str, str] = {}
        pending_results: list[str] = []
        answer_id = None
        for message in reversed(messages):
            message_id = message.get("message_id")
            responds_to = message.get("answer_to_question_id")
            role = message.get("role")
            if role == "user" and responds_to:
                if message_id in positions and previous[positions[message_id]].get("answer_to_question_id") == responds_to:
                    answer_id = message_id
            elif role == "tool":
                if answer_id is not None and message_id and message_id not in positions:
                    pending_results.append(message_id)
            else:
                if (
                    answer_id is not None
                    and message.get("interaction_type") == "askuserquestion"
                    and message_id in positions
                    and positions[message_id] < positions[answer_id]
                ):
                    anchors.update(dict.fromkeys(pending_results, answer_id))
                pending_results.clear()
                answer_id = None
        return anchors

    @staticmethod
    def _write_jsonl_atomic(path: Path, messages: list[dict]) -> None:
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as tmp:
                temp_path = Path(tmp.name)
                for message in messages:
                    tmp.write(json.dumps(message, ensure_ascii=False) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            temp_path.replace(path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def update_message(
        self,
        session_id: str,
        message_id: str,
        updater: Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        """Update the first persisted message with a matching message_id."""
        path = self._find_path(session_id)
        if path is None:
            return None

        messages = self._read_jsonl(path)
        for index, message in enumerate(messages):
            if message.get("message_id") != message_id:
                continue

            current = dict(message)
            updated = updater(current)
            messages[index] = dict(updated) if updated is not None else current
            self._write_jsonl_atomic(path, messages)
            return messages[index]

        return None

    def save_runtime_state(self, session_id: str, payload: dict[str, Any]) -> None:
        """Persist runtime sidecar state as a small JSON file."""
        path = self.runtime_state_path(session_id)
        if path is None:
            session_path = self.create(session_id)
            path = session_path.with_suffix(".runtime.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_json_atomic(path, payload)

    def load_runtime_state(self, session_id: str) -> dict[str, Any] | None:
        """Load runtime sidecar state if present."""
        path = self.runtime_state_path(session_id)
        if path is None or not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def delete_runtime_state(self, session_id: str, *, expected: dict[str, Any] | None = None) -> bool:
        """Delete the sidecar if present and, when supplied, matching expected."""
        path = self.runtime_state_path(session_id)
        if path is None or not path.exists():
            return False
        if expected is not None and json.loads(path.read_text(encoding="utf-8")) != expected:
            return False
        path.unlink()
        return True

    def load_transcript(self, session_id: str) -> list[dict]:
        """Load all persisted messages in chronological order."""
        path = self._find_path(session_id)
        if path is None:
            return []
        return [normalize_session_message(message) for message in self._read_jsonl(path)]

    def load(self, session_id: str) -> list[dict]:
        """Load the model's history rather than the displayed transcript."""
        return model_history(self.load_transcript(session_id))

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:
        messages: list[dict] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                messages.append(json.loads(line))
        return messages

    def delete(self, session_id: str) -> bool:
        """Delete a session file. Returns True if found and deleted."""
        path = self._find_path(session_id)
        if path is None:
            return False
        runtime_path = path.with_suffix(".runtime.json")
        path.unlink()
        if runtime_path.exists():
            runtime_path.unlink()
        # Clean up empty parent date dirs
        for parent in [path.parent, path.parent.parent, path.parent.parent.parent]:
            if parent == self._root:
                break
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        return True

    def list_sessions(self) -> list[SessionMeta]:
        """List all sessions, sorted by modification time descending."""
        previous = self._metadata
        current = {}
        for path in self._root.rglob("*.jsonl"):
            try:
                stat = path.stat()
            except OSError:
                continue
            # Detect appends, in-place edits, and atomic replacement by other processes.
            revision = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            cached = previous.get(path)
            current[path] = cached if cached and cached[0] == revision else (revision, self._build_meta(path, stat))
        self._metadata = current
        return sorted((meta for _, meta in current.values()), key=lambda meta: meta.modified_at, reverse=True)

    def _build_meta(self, path: Path, stat: os.stat_result) -> SessionMeta:
        # macOS provides st_birthtime; Linux often does not. Fall back to st_ctime.
        created_ts = getattr(stat, "st_birthtime", None)
        if created_ts is None:
            created_ts = stat.st_ctime
        created_at = datetime.fromtimestamp(created_ts)
        modified_at = datetime.fromtimestamp(stat.st_mtime)

        messages = self._read_jsonl(path)
        preview = ""
        for msg in messages:
            if msg.get("role") == "user":
                raw = msg.get("content", "")
                preview = (raw[:PREVIEW_MAX_LEN - 3] + "...") if len(raw) > PREVIEW_MAX_LEN else raw
                break

        return SessionMeta(
            session_id=path.stem,
            path=path,
            created_at=created_at,
            modified_at=modified_at,
            message_count=len(messages),
            preview=preview,
        )

    @staticmethod
    def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
        """Write JSON to disk atomically within the target directory."""
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            json.dump(payload, tmp, ensure_ascii=False)
            tmp.flush()
            tmp_path = Path(tmp.name)
        tmp_path.replace(path)
