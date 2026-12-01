from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal


TurnHint = Literal["start", "answer", "read_only", "delete", "regenerate"]


def _starts_user_turn(message: dict[str, Any]) -> bool:
    return message.get("role") == "user" and not message.get("answer_to_question_id")


def user_turn_starts(messages: list[dict[str, Any]]) -> list[int]:
    """Find prompt boundaries for model retention, keeping Ask User answers in their turn."""
    return [index for index, message in enumerate(messages) if _starts_user_turn(message)]


@dataclass(frozen=True)
class TurnBounds:
    start: int
    end: int


class TranscriptTurns:
    """Resolve turns against all persisted messages, including rows outside a page."""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = messages
        self._starts: list[int] = []
        self._message_indices: dict[str, int] = {}
        self._parent_indices: dict[int, int] = {}
        self._checkpoint_index = -1
        self._latest_parented_reply_index: int | None = None
        user_indices: dict[str, int] = {}
        for index, message in enumerate(messages):
            message_id = message.get("message_id")
            if isinstance(message_id, str):
                self._message_indices.setdefault(message_id, index)
            if _starts_user_turn(message):
                self._starts.append(index)
                self._latest_parented_reply_index = None
            if message.get("is_compaction"):
                self._checkpoint_index = index

            role = message.get("role")
            if role == "user" and isinstance(message_id, str):
                user_indices[message_id] = index
            if role == "assistant":
                parent_id = message.get("parent_user_message_id")
                if parent_id and isinstance(parent_id, str) and parent_id in user_indices:
                    self._parent_indices[index] = user_indices[parent_id]
                if message_id and parent_id:
                    self._latest_parented_reply_index = index

    @property
    def page_starts(self) -> list[int]:
        """Include the transcript preamble with the first turn on the oldest page."""
        return [0, *self._starts[1:]]

    def action_turn(self, message_id: str, *, regenerate: bool = False) -> TurnBounds:
        index = self._message_indices.get(message_id)
        if index is None:
            raise ValueError("Message not found")
        turn = self._resolve_assistant(index)
        if isinstance(turn, str):
            raise ValueError(turn)
        if regenerate and (error := self._regeneration_error(turn)):
            raise ValueError(error)
        return turn

    def rows_with_hints(
        self, start: int = 0, stop: int | None = None,
    ) -> Iterator[tuple[dict[str, Any], TurnHint | None]]:
        for index in range(start, len(self._messages) if stop is None else stop):
            message = self._messages[index]
            hint: TurnHint | None = None
            if message.get("role") == "user":
                hint = "start" if _starts_user_turn(message) else "answer"
            elif message.get("role") == "assistant":
                hint = self._assistant_hint(index)
            yield message, hint

    def _resolve_assistant(self, index: int) -> TurnBounds | str:
        assistant = self._messages[index]
        if assistant.get("role") != "assistant" or assistant.get("is_compaction"):
            return "Only assistant messages support this action"
        position = bisect_right(self._starts, index)
        if not position:
            return "Could not find the user message for this assistant turn"
        start = self._starts[position - 1]
        if self._parent_indices.get(index, start) < start:
            return "Message turn is invalid"
        if self._checkpoint_index >= start:
            return "Turns at or before the latest compaction checkpoint are read-only"
        end = self._starts[position] if position < len(self._starts) else len(self._messages)
        return TurnBounds(start, end)

    def _regeneration_error(self, turn: TurnBounds) -> str | None:
        if turn.end != len(self._messages):
            return "Only the latest assistant turn can be regenerated"
        if not str(self._messages[turn.start].get("content") or "").strip():
            return "Cannot regenerate an empty user message"
        return None

    def _assistant_hint(self, index: int) -> TurnHint:
        message_id = self._messages[index].get("message_id")
        if not isinstance(message_id, str) or not message_id or self._message_indices.get(message_id) != index:
            return "read_only"
        turn = self._resolve_assistant(index)
        if isinstance(turn, str):
            return "read_only"
        if index == self._latest_parented_reply_index and self._regeneration_error(turn) is None:
            return "regenerate"
        return "delete"
