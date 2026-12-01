from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, TypedDict

from ..core.run_store import DurableRunError, RunJournal, RuntimeCheckpoint


class CompactionCheckpoint(TypedDict):
    version: Literal[1]
    covered_through_message_id: str
    first_retained_message_id: str | None
    after_message_id: str
    trigger: Literal["usage", "estimate"]
    tokens_before: int
    tokens_after: int


class CompactionSnapshot:
    def __init__(self, marker: dict, retained: list[dict]) -> None:
        self._marker = marker
        self.messages = [marker, *retained]

    def commit(
        self, messages: list[dict], *, journal: RunJournal | None,
        publish_messages: Callable[[list[dict]], None] | None, turn_complete: bool,
    ) -> None:
        """Replace model history only after the checkpoint is visible in the transcript."""
        if journal is not None:
            if publish_messages is not None:
                publish_messages(messages)
            journal.save_messages(self.messages, complete=turn_complete)
            if publish_messages is not None:
                _publish_committed_checkpoint(self.messages, publish_messages)
        elif publish_messages is not None:
            publish_messages([*messages, self._marker])
        messages[:] = self.messages


class CheckpointPublicationError(DurableRunError):
    """The run journal has a compaction checkpoint that needs transcript publication."""


def _publish_committed_checkpoint(
    messages: list[dict], publish_messages: Callable[[list[dict]], None],
) -> None:
    try:
        publish_messages(messages)
    except OSError as exc:
        raise CheckpointPublicationError(
            f"Could not publish the saved compaction checkpoint. Resume the durable run to retry. {exc}"
        ) from exc


def restore_compaction(
    checkpoint: RuntimeCheckpoint, publish_messages: Callable[[list[dict]], None] | None, *, completed: bool,
) -> None:
    """Reconcile a saved checkpoint before replay or return, without a new compaction event."""
    if publish_messages is None:
        return
    if active_compaction_id(checkpoint.messages) is not None:
        _publish_committed_checkpoint(checkpoint.messages, publish_messages)
    elif checkpoint.finished or completed:
        publish_messages(checkpoint.messages)


def message_id(message: dict[str, Any]) -> str | None:
    value = message.get("message_id")
    return value if isinstance(value, str) and value else None


def active_compaction_id(messages: list[dict]) -> str | None:
    for message in reversed(messages):
        if message.get("is_compaction"):
            checkpoint = message.get("compaction")
            if isinstance(checkpoint, dict) and checkpoint.get("version") == 1:
                return message_id(message)
            return None
    return None


def model_history(transcript: list[dict]) -> list[dict]:
    positions = {message_id(message): index for index, message in enumerate(transcript)}
    for index in range(len(transcript) - 1, -1, -1):
        marker = transcript[index]
        if not marker.get("is_compaction"):
            continue
        checkpoint = marker.get("compaction")
        following = [message for message in transcript[index + 1:] if not message.get("is_compaction")]
        if not isinstance(checkpoint, dict) or checkpoint.get("version") != 1:
            return [marker, *following]
        covered_id = checkpoint.get("covered_through_message_id")
        after_id = checkpoint.get("after_message_id")
        retained_id = checkpoint.get("first_retained_message_id")
        if not isinstance(covered_id, str) or not isinstance(after_id, str):
            continue
        covered = positions.get(covered_id, -1)
        after = positions.get(after_id, -1)
        if not 0 <= covered <= after == index - 1:
            continue
        if retained_id is None and covered == after:
            return [marker, *following]
        if isinstance(retained_id, str) and covered < (start := positions.get(retained_id, -1)) <= after:
            retained = [message for message in transcript[start:index] if not message.get("is_compaction")]
            return [marker, *retained, *following]
    return [message for message in transcript if not message.get("is_compaction")]
