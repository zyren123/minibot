"""Prepare the model-visible context for one request."""

from dataclasses import dataclass
import json
from typing import Any

from ..session.compaction import active_compaction_id, message_id
from ..session.messages import order_legacy_question_batches
from ..session.turns import user_turn_starts


class ContextWindowExceeded(RuntimeError):
    """The minimum retained request leaves no room for a completion."""

    def __init__(self, input_tokens: int, window_tokens: int):
        self.input_tokens = input_tokens
        self.window_tokens = window_tokens
        super().__init__(
            f"context_window_exceeded: estimated input {input_tokens} tokens leaves "
            f"no output room in a {window_tokens}-token window"
        )


@dataclass(frozen=True)
class ModelRequest:
    messages: list[dict]
    input_estimate: int
    max_tokens: int


@dataclass(frozen=True)
class CompactionPlan:
    prefix: list[dict]
    retained: list[dict]
    covered_through_message_id: str
    after_message_id: str
    summary_tokens: int
    output_tokens: int


def compaction_threshold_tokens(max_context_tokens: int) -> int:
    threshold = int(max_context_tokens * 0.8)
    return threshold if threshold > 0 else max(max_context_tokens, 1)


def estimate_text_tokens(text: str) -> int:
    if text.isascii():
        return (len(text) + 3) // 4
    ascii_chars = sum(char.isascii() for char in text)
    return (ascii_chars + 3) // 4 + len(text) - ascii_chars


def estimate_payload_tokens(payload: Any) -> int:
    return estimate_text_tokens(json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":")))


def _limit_tool_output(message: dict, limit: int) -> dict:
    content = message.get("content")
    if message.get("role") != "tool" or not isinstance(content, str) or len(content) <= limit:
        return message
    artifact_id = message.get("tool_artifact_id")
    if isinstance(artifact_id, str):
        reference = f"Artifact {artifact_id}"
        if len(reference) <= limit and content.startswith(reference):
            return {**message, "content": reference}
    marker = "\n[Tool output truncated]"
    return {**message, "content": content[:max(0, limit - len(marker))] + marker}


def plan_compaction(
    messages: list[dict], system: str, tools: list[dict] | None, *,
    target_tokens: int, output_tokens: int, tool_output_chars: int,
) -> CompactionPlan | None:
    """Find the largest recent whole-turn suffix that leaves room for a summary."""
    turns = user_turn_starts(messages)
    if not turns or not (after_id := message_id(messages[-1])):
        return None
    capacity = target_tokens - estimate_payload_tokens((system, [], tools))
    if capacity < 3:
        return None
    reserve = capacity // 2 if output_tokens >= capacity else output_tokens
    available = capacity - reserve
    summary_tokens = max(1, min(2048, available // 4))
    suffix_budget = available - summary_tokens
    visible = [_limit_tool_output(message, tool_output_chars) for message in messages]
    cuts = [(cut, covered_id) for cut in turns[1:]
            if (covered_id := message_id(messages[cut - 1])) and message_id(messages[cut])]
    low, high = 0, len(cuts)
    while low < high:
        mid = (low + high) // 2
        if estimate_payload_tokens(visible[cuts[mid][0]:]) > suffix_budget:
            low = mid + 1
        else:
            high = mid
    if low == len(cuts):
        return None
    cut, covered_id = cuts[low]
    return CompactionPlan(messages[:cut], messages[cut:], covered_id, after_id, summary_tokens, reserve)


def prepare_model_request(
    messages: list[dict],
    system: str,
    tools: list[dict] | None,
    max_tokens: int,
    *,
    window_tokens: int,
    tool_output_chars: int,
    trim_history: bool = True,
) -> ModelRequest:
    """Bound a request without rewriting its conversation history."""
    visible = [_limit_tool_output(message, tool_output_chars) for message in order_legacy_question_batches(messages)]
    estimate = estimate_payload_tokens((system, visible, tools))
    if estimate + max_tokens <= window_tokens:
        return ModelRequest(visible, estimate, max_tokens)

    # Ask-user answers belong to the same turn as the assistant's question.
    starts = [0, *(index for index in user_turn_starts(visible) if index)] if trim_history else [0]
    if len(starts) == 1:
        if estimate >= window_tokens:
            raise ContextWindowExceeded(estimate, window_tokens)
        return ModelRequest(visible, estimate, window_tokens - estimate)

    checkpoint_id = active_compaction_id(visible)
    instructions = [
        (index, message) for index, message in enumerate(visible)
        if message.get("role") in ("system", "developer")
        or (checkpoint_id is not None and message_id(message) == checkpoint_id)
    ]

    def suffix(start: int) -> ModelRequest:
        kept = [message for index, message in instructions if index < start] + visible[start:]
        return ModelRequest(kept, estimate_payload_tokens((system, kept, tools)), max_tokens)

    newest = suffix(starts[-1])
    headroom = min(max_tokens, window_tokens - newest.input_estimate)
    if headroom <= 0:
        raise ContextWindowExceeded(newest.input_estimate, window_tokens)

    # Search for the earliest whole-turn boundary that leaves this much output room.
    best = newest
    low, high = 1, len(starts) - 2
    while low <= high:
        middle = (low + high) // 2
        candidate = suffix(starts[middle])
        if candidate.input_estimate + headroom <= window_tokens:
            best = candidate
            high = middle - 1
        else:
            low = middle + 1
    return ModelRequest(best.messages, best.input_estimate, headroom)
