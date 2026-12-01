"""Compaction records in the transcript and their model history projection."""

from typing import Any, Literal, TypedDict


class CompactionCheckpoint(TypedDict):
    version: Literal[1]
    covered_through_message_id: str
    first_retained_message_id: str | None
    after_message_id: str
    trigger: Literal["usage", "estimate"]
    tokens_before: int
    tokens_after: int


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
