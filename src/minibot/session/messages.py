"""Helpers for normalizing persisted session messages."""

from __future__ import annotations

from typing import Any
from uuid import uuid4


def new_message_id() -> str:
    return f"msg-{uuid4().hex[:12]}"


def latest_user_message_id(messages: list[dict[str, Any]]) -> str | None:
    for message in reversed(messages):
        if message.get("role") == "user":
            identifier = message.get("message_id")
            if isinstance(identifier, str) and identifier.strip():
                return identifier
    return None


def normalize_tool_calls(value: Any) -> list[dict[str, Any]]:
    """Return tool calls in OpenAI chat-completions message shape."""
    if not isinstance(value, list):
        return []

    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(value, start=1):
        if not isinstance(raw, dict):
            continue
        tool_id = str(raw.get("id") or f"tool-call-{index}")
        nested = raw.get("function")
        function = nested if isinstance(nested, dict) else raw
        normalized.append(
            {
                "id": tool_id,
                "type": str(raw.get("type") or "function") if isinstance(nested, dict) else "function",
                "function": {
                    "name": str(function.get("name") or ""),
                    "arguments": str(function.get("arguments") or ""),
                },
            }
        )
    return normalized


def normalize_session_message(message: dict[str, Any]) -> dict[str, Any]:
    """Normalize persisted message fields needed for runtime replay."""
    normalized = dict(message)
    if "tool_calls" in normalized:
        tool_calls = normalize_tool_calls(normalized.get("tool_calls"))
        if tool_calls:
            normalized["tool_calls"] = tool_calls
        else:
            normalized.pop("tool_calls", None)
    return normalized


def order_legacy_question_batches(messages: list[dict]) -> list[dict]:
    """Place tool results before the answer in complete legacy Ask User batches."""
    ordered = list(messages)
    for index, assistant in enumerate(messages):
        question_id = assistant.get("question_id")
        if (
            assistant.get("role") != "assistant"
            or assistant.get("is_compaction")
            or assistant.get("interaction_type") != "askuserquestion"
            or assistant.get("question_pending") is not False
            or not isinstance(question_id, str)
            or not question_id
            or index + 1 == len(messages)
        ):
            continue

        answer = messages[index + 1]
        if answer.get("role") != "user" or answer.get("answer_to_question_id") != question_id:
            continue

        calls = assistant.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            continue
        call_ids = [call.get("id") if isinstance(call, dict) else None for call in calls]
        # Loaded sessions may synthesize IDs using this format when the transcript omits them.
        if any(
            not isinstance(call_id, str) or not call_id
            or (call_id.startswith("tool-call-") and call_id.removeprefix("tool-call-").isdigit())
            for call_id in call_ids
        ):
            continue
        if len(set(call_ids)) != len(call_ids):
            continue

        result_start = index + 2
        result_end = result_start + len(call_ids)
        results = messages[result_start:result_end]
        parent_id = assistant.get("parent_user_message_id")
        if len(results) != len(call_ids) or any(
            result.get("role") != "tool" or result.get("is_compaction")
            or result.get("tool_call_id") != call_id or result.get("parent_user_message_id") != parent_id
            for result, call_id in zip(results, call_ids, strict=True)
        ):
            continue
        if result_end < len(messages):
            following = messages[result_end]
            if following.get("role") == "tool" or following.get("answer_to_question_id"):
                continue

        ordered[index + 1:result_end] = [*results, answer]
    return ordered
