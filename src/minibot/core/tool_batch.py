from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import json
from typing import Any

from .model_reply import ModelToolCall
from .run_store import Message, RunJournal, StepState
from .runtime_budget import RuntimeBudget, RuntimeBudgetExceeded
from .tool_args import parse_tool_arguments
from ..tools.builtin.ask_user import normalize_ask_user_prompt_and_options
from ..tools.result import ToolOutcome


def is_ask_user_tool(name: str) -> bool:
    return name.strip().lower() == "askuserquestion"


@dataclass(frozen=True)
class ToolInvocation:
    call: ModelToolCall
    arguments: dict[str, Any]
    parse_note: str | None
    invalid: bool
    durable: tuple[RunJournal, StepState] | None

    @property
    def is_question(self) -> bool:
        return is_ask_user_tool(self.call.name)


class ToolBatch:
    """Plan or restore steps, settle outcomes, and build the next model input."""

    def __init__(
        self,
        assistant: Message,
        calls: list[tuple[ModelToolCall, StepState | None]],
        journal: RunJournal | None,
    ) -> None:
        self.assistant = assistant
        self._calls = calls
        self._journal = journal

    @classmethod
    def plan(
        cls,
        messages: list[Message],
        assistant: Message,
        calls: Sequence[ModelToolCall],
        journal: RunJournal | None,
    ) -> ToolBatch:
        model_calls = [call.as_message() for call in calls if not is_ask_user_tool(call.name)]
        if model_calls:
            assistant["tool_calls"] = model_calls
        if journal is not None:
            planned = [(call.id, call.name, call.arguments) for call in calls]
            return cls._from_steps(assistant, journal.plan_batch(messages, assistant, planned), journal)
        return cls(assistant, [(call, None) for call in calls], None)

    @classmethod
    def restore(cls, journal: RunJournal) -> ToolBatch | None:
        assistant = journal.checkpoint().assistant_message
        if assistant is None:
            return None
        return cls._from_steps(assistant, journal.batch_steps(assistant["message_id"]), journal)

    @classmethod
    def _from_steps(cls, assistant: Message, steps: list[StepState], journal: RunJournal) -> ToolBatch:
        calls = [(ModelToolCall(step.provider_call_id, step.name, step.arguments), step) for step in steps]
        return cls(assistant, calls, journal)

    async def run(
        self,
        messages: list[Message],
        budget: RuntimeBudget,
        *,
        new_message_id: Callable[[], str],
        report_call: Callable[[ToolInvocation], Awaitable[None]],
        execute: Callable[[ToolInvocation], Awaitable[ToolOutcome]],
        report_result: Callable[[ToolInvocation, Message, ToolOutcome], Awaitable[None]],
        receive_answer: Callable[[Message], Awaitable[Message]],
        report_answer: Callable[[Message], Awaitable[None]],
        publish_messages: Callable[[list[Message]], None] | None,
    ) -> None:
        assistant = self.assistant
        journal = self._journal
        start = len(messages)
        tool_results: list[Message] = []
        answers: list[Message] = []
        model_calls: list[Message] = []
        budget_stop: RuntimeBudgetExceeded | None = None

        def result_message(call: ModelToolCall, args: dict[str, Any], output: str, outcome: ToolOutcome) -> Message:
            return {
                "role": "tool", "message_id": new_message_id(),
                "parent_user_message_id": assistant["parent_user_message_id"], "tool_call_id": call.id,
                "tool_name": call.name, "tool_args": args, "content": output, **outcome.metadata(),
            }

        def show_question(question: Message) -> None:
            if len(messages) == start:
                assistant.update({
                    "content": assistant["content"] if assistant["content"].strip() else question["prompt"],
                    "interaction_type": "askuserquestion",
                    "question_id": question["question_id"],
                    "question_prompt": question["prompt"],
                    "question_options": list(question["options"]),
                    "question_allow_free_text": question["allow_free_text"],
                    "question_required": question["required"],
                    "question_pending": True,
                })
                messages.append(assistant)

        def record_result(call: ModelToolCall, result: Message) -> None:
            tool_results.append(result)
            if journal is not None or not is_ask_user_tool(call.name):
                model_calls.append(call.as_message())

        def record_answer_and_update_live_history(answer: Message) -> None:
            assistant["question_pending"] = False
            answers.append(answer)
            if journal is None:
                messages.append(answer)

        for call, step in self._calls:
            is_question = is_ask_user_tool(call.name)
            durable = None
            question = None
            if journal is not None and step is not None:
                durable = (journal, step)
                journal.check_pause()
                question = step.question
                if step.status == "completed":
                    assert step.result is not None
                    if question is None:
                        record_result(call, step.result)
                    else:
                        show_question(question)
                        record_answer_and_update_live_history(step.result)
                    continue

            if question is None:
                if budget_stop is None:
                    try:
                        budget.start_tool()
                    except RuntimeBudgetExceeded as exc:
                        if journal is not None:
                            raise
                        budget_stop = exc
                if budget_stop is not None:
                    # Pair advertised calls with results in the next request.
                    if not is_question:
                        refusal = ToolOutcome(str(budget_stop), "refused")
                        record_result(call, result_message(call, {}, refusal.text, refusal))
                    continue

                parsed, parse_note = parse_tool_arguments(call.arguments)
                invocation = ToolInvocation(call, parsed if parsed is not None else {}, parse_note, parsed is None, durable)
                await report_call(invocation)
                try:
                    outcome = await execute(invocation)
                except RuntimeBudgetExceeded as exc:
                    if journal is not None:
                        raise
                    budget_stop = exc
                    outcome = ToolOutcome(str(exc), "timeout" if exc.limit == "max_wall_time" else "refused")

                if is_question and not outcome.is_error:
                    question = self._question_payload(outcome, question_id=step.step_id if step is not None else call.id)

            if question is not None:
                show_question(question)

                async def wait_for_answer() -> Message:
                    return await receive_answer(question)

                with budget.pause():
                    answer = await journal.wait(step, "user_question", wait_for_answer, question=question) if (
                        journal is not None and step is not None
                    ) else await wait_for_answer()
                answer_message = {
                    "role": "user",
                    "content": answer["answer_text"],
                    "message_id": new_message_id(),
                    "answer_to_question_id": question["question_id"],
                    "selected_option_value": answer["selected_option_value"],
                }
                if journal is not None and step is not None:
                    journal.finish_step(step, answer_message)
                record_answer_and_update_live_history(answer_message)
                await report_answer(answer_message)
                continue

            output = outcome.text
            if (
                not invocation.invalid and invocation.parse_note
                and outcome.artifact_id is None and outcome.artifact_eligible
            ):
                output = f"Warning: {invocation.parse_note}\n{output}"
            result = result_message(call, invocation.arguments, output, outcome)
            if journal is not None and step is not None:
                journal.finish_step(
                    step, result, artifact_id=outcome.artifact_id,
                    error=(outcome.hook_error or outcome.text) if outcome.is_error else None,
                )
            await report_result(invocation, result, outcome)
            if not is_question or budget_stop is None:
                record_result(call, result)

        assistant.pop("tool_calls", None)
        if model_calls:
            assistant["tool_calls"] = model_calls

        messages[start:] = [assistant, *tool_results, *answers]
        if budget_stop is not None:
            raise budget_stop
        if journal is not None:
            journal.save_messages(messages)
        elif publish_messages is not None:
            publish_messages(messages)

    def _question_payload(self, outcome: ToolOutcome, *, question_id: str) -> Message:
        raw = json.loads(outcome.text)
        prompt = str(raw.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("askuserquestion requires a non-empty prompt")
        prompt, options = normalize_ask_user_prompt_and_options(prompt, raw.get("options") or [])
        return {
            "question_id": question_id,
            "prompt": prompt,
            "options": options,
            "allow_free_text": bool(raw.get("allow_free_text", True)),
            "required": bool(raw.get("required", True)),
            "message_id": self.assistant["message_id"],
        }
