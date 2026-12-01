"""Verify journal and replay semantics against real process termination."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import pytest

from src.minibot import Minibot
from src.minibot.config import BashConfig, Config, LLMConfig, RuntimeBudgetConfig, ToolPermissionsConfig
from src.minibot.config.schema import HooksConfig, MemoryConfig, SessionConfig, TeamsConfig, ToolsConfig
from src.minibot.core.run_store import DurableRunBusy, DurableRunError, DurableRunPaused, RunJournal
from src.minibot.core.runtime_budget import RuntimeBudgetExceeded
from src.minibot.core.workspace import legacy_workspace_identity
from src.minibot.server.manager import AgentManager
from src.minibot.session.store import SessionStore


def append_line(path, line):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def lines(path):
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def bot_for(root, *, approvals=False, session_id="recovery", config=None, durable=True, **kwargs):
    if config is None:
        config = Config(
            workdir=root, app_home=root / "home",
            llm=LLMConfig(api_key="durable-run-test", stream_enabled=False),
            memory=MemoryConfig(enabled=False), teams=TeamsConfig(enabled=False),
            hooks=HooksConfig(enabled=False), session=SessionConfig(sessions_dir=str(root / "sessions")),
            tool_permissions=ToolPermissionsConfig(mode="manual", rules={"effect": "ask"}) if approvals
            else ToolPermissionsConfig(),
        )

    def effect(label: str) -> str:
        append_line(root / "effects.txt", label)
        return label if label != "first" else label + " 日志" * 20_000

    return Minibot(config=config, session_id=session_id, tools=[effect], durable_execution=durable, **kwargs)


def call(name, arguments, *, call_id="duplicate-provider-id"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def response(*calls):
    return {"choices": [{"finish_reason": "tool_calls" if calls else "stop",
                        "message": {"content": "" if calls else "done", "tool_calls": list(calls)}}]}


async def no_stream(**kwargs):
    raise RuntimeError("Test provider uses non-streaming output")


def use_model(bot, root, *, before_request=None, calls=None):
    if calls is None:
        calls = [call("effect", {"label": "first"}), call("effect", {"label": "second"})]

    async def model(*, messages, **kwargs):
        if before_request is not None:
            before_request()
        append_line(root / "model.jsonl", json.dumps(messages))
        return response() if any(
            msg.get("role") == "tool" or msg.get("content") == "Antwort" for msg in messages
        ) else response(*calls)

    bot.agent.client.create_message_async = model
    bot.agent.client.create_message_stream_async = no_stream


def prepare_compaction(root, *, finished):
    bot = bot_for(root)
    bot.config.llm.max_context_tokens = 22_000
    bot.config.llm.max_tokens = 800
    originals = ["Earlier constraint " + "约" * (0 if finished else 10_000), "以前的答复",
                 "Recent request " + "近" * (0 if finished else 4_500), "最近的答复",
                 "Current request " + "新" * (0 if finished else 4_200)]
    bot._session_manager.overwrite(bot.session_id, [
        {"role": role, "message_id": f"original-{index}", "content": content}
        for index, (role, content) in enumerate(zip(["user", "assistant"] * 2, originals[:4], strict=True))
    ])

    async def model(*, system, **kwargs):
        reply = response()
        if system.startswith("Summarize the earlier conversation"):
            reply["choices"][0]["message"]["content"] = "原文摘要"
        else:
            assert finished
            reply["usage"] = {"prompt_tokens": 17_999, "completion_tokens": 1, "total_tokens": 18_000}
        return reply

    bot.agent.client.create_message_async = model
    return bot, originals


def worker(root, fault):
    if fault in {"before_compaction_marker", "before_finished_compaction_marker"}:
        finished = fault == "before_finished_compaction_marker"
        bot, originals = prepare_compaction(root, finished=finished)
        save = RunJournal.save_messages

        def save_then_stop(journal, messages, *, complete=False):
            save(journal, messages, complete=complete)
            if messages[0].get("is_compaction"):
                assert complete == finished
                os._exit(77)

        RunJournal.save_messages = save_then_stop
        asyncio.run(bot.chat(originals[-1]))
        return

    def stop(detail="ready"):
        (root / "ready").write_text(detail, encoding="utf-8")
        while True:
            time.sleep(1)

    async def wait_approval(request):
        stop(request.approval_id)

    async def grant_approval(request):
        return True

    bot = bot_for(
        root, approvals=fault in {"approval", "after_approval"},
        tool_approval_handler=grant_approval if fault == "after_approval" else wait_approval,
    )
    calls = None
    if fault == "readonly":
        (root / "file.txt").write_text("read-only", encoding="utf-8")
        calls = [call("read_file", {"path": "file.txt"}), call("effect", {"label": "second"})]
    use_model(bot, root, before_request=stop if fault == "before_model" else None, calls=calls)
    event_to_stop = {
        "before_dispatch": "tool_call",
        "after_journal": "tool_result",
        "after_approval": "tool_approval_resolved",
    }.get(fault)
    if event_to_stop:
        original_emit = bot.agent._emit

        async def emit(event, **kwargs):
            if event.get("type") == event_to_stop:
                stop(event.get("approval_id", "ready"))
            await original_emit(event, **kwargs)

        bot.agent._emit = emit
    if fault in {"after_effect", "readonly"}:
        original_finish = RunJournal.finish_step

        def finish(self, step, result, **kwargs):
            stop()
            return original_finish(self, step, result, **kwargs)

        RunJournal.finish_step = finish
    asyncio.run(bot.chat("Run the batch"))


async def wait_for_file(path, child):
    for _ in range(500):
        if child.poll() is not None:
            pytest.fail(f"Fault-injection child exited first: {child.communicate()}")
        if path.exists() and path.stat().st_size > 0:
            return path.read_text(encoding="utf-8")
        await asyncio.sleep(0.02)
    pytest.fail("The child missed the fault-injection checkpoint")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "effects_before", "steps_before", "run_status"),
    [
        ("before_model", [], [], "interrupted"),
        ("before_dispatch", [], ["planned", "planned"], "interrupted"),
        ("after_effect", ["first"], ["recovery_required", "planned"], "recovery_required"),
        ("after_journal", ["first"], ["completed", "planned"], "interrupted"),
        ("approval", [], ["planned", "planned"], "interrupted"),
        ("after_approval", [], ["planned", "planned"], "interrupted"),
        ("readonly", [], ["executing", "planned"], "interrupted"),
    ],
)
async def test_restart_replays_only_unfinished_safe_work(tmp_path, fault, effects_before, steps_before, run_status):
    approvals = []
    uses_approval = fault in {"approval", "after_approval"}

    async def approve(request):
        approvals.append(request.approval_id)
        return True

    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path), fault],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )
    try:
        old_approval = await wait_for_file(tmp_path / "ready", child)
        bot = bot_for(tmp_path, approvals=uses_approval, tool_approval_handler=approve)
        [live_run] = bot.list_runs(incomplete_only=True)
        assert live_run.owner_pid == child.pid
        assert live_run.status == ("waiting" if uses_approval else "running")
        with pytest.raises(DurableRunBusy):
            await bot.resume_run(live_run.run_id)
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)
    assert child.returncode < 0 or os.name == "nt"

    [run] = bot.list_runs(incomplete_only=True)
    assert run.status == run_status
    assert run.owner_pid is None
    steps = bot.list_run_steps(run.run_id)
    assert [step.status for step in steps] == steps_before
    assert len({step.step_id for step in steps}) == len(steps)
    assert lines(tmp_path / "effects.txt") == effects_before
    model_requests_before_resume = len(lines(tmp_path / "model.jsonl"))

    use_model(bot, tmp_path)
    if fault == "after_effect":
        with pytest.raises(DurableRunError, match="recovery_required"):
            await bot.resume_run(run.run_id)
        assert lines(tmp_path / "effects.txt") == ["first"]
        other = bot_for(tmp_path, session_id="other")
        with pytest.raises(DurableRunError, match="unavailable"):
            other.resolve_run_step(run.run_id, steps[0].step_id, "verified externally")
        bot.resolve_run_step(run.run_id, steps[0].step_id, "verified externally")

    result = await bot.resume_run(run.run_id)
    assert result.assistant_text == "done"
    assert lines(tmp_path / "effects.txt") == (["second"] if fault == "readonly" else ["first", "second"])
    assert bot.list_runs(incomplete_only=True) == []
    [finished] = bot.list_runs()
    assert (finished.status, finished.segment) == ("completed", 2)
    first, second = bot.list_run_steps(run.run_id)
    assert first.status == second.status == "completed"
    assert first.provider_call_id == second.provider_call_id
    assert first.step_id != second.step_id
    model_requests = [json.loads(row) for row in lines(tmp_path / "model.jsonl")]
    assert len(model_requests) - model_requests_before_resume == (2 if fault == "before_model" else 1)
    request_batch = model_requests[-1][1:]
    assert [msg["role"] for msg in request_batch] == ["assistant", "tool", "tool"]
    assert [item["id"] for item in request_batch[0]["tool_calls"]] == [first.provider_call_id, second.provider_call_id]
    assert [item["tool_call_id"] for item in request_batch[1:]] == [first.provider_call_id, second.provider_call_id]
    if uses_approval:
        assert len(approvals) == 2 and old_approval not in approvals
    if fault not in {"after_effect", "readonly"}:
        assert first.artifact_id
        assert first.artifact_id in request_batch[1]["content"]


@pytest.mark.asyncio
async def test_pause_at_boundary_and_completed_attach_preserves_newer_history(tmp_path):
    bot = bot_for(tmp_path)
    use_model(bot, tmp_path)
    original_emit = bot.agent._emit

    async def pause_after_first(event, **kwargs):
        if event.get("type") == "tool_result":
            [active] = bot.list_runs(incomplete_only=True)
            assert bot.pause_run(active.run_id)
        await original_emit(event, **kwargs)

    bot.agent._emit = pause_after_first
    with pytest.raises(DurableRunPaused):
        await bot.chat("Run the batch")
    assert lines(tmp_path / "effects.txt") == ["first"]
    [run] = bot.list_runs(incomplete_only=True)
    assert run.status == "interrupted"
    with pytest.raises(DurableRunError, match="unfinished"):
        await bot.chat("Must not enter history")
    assert all(msg["content"] != "Must not enter history" for msg in bot.messages)

    bot.agent._emit = original_emit
    config = replace(bot.config, tool_permissions=ToolPermissionsConfig(mode="manual", default="deny"))
    resumed = bot_for(tmp_path, config=config)
    use_model(resumed, tmp_path)
    await resumed.resume_run(run.run_id)
    assert resumed.list_run_steps(run.run_id)[1].result["tool_status"] == "refused"
    assert lines(tmp_path / "effects.txt") == ["first"]
    await resumed.chat("New turn")
    await resumed.resume_run(run.run_id)
    assert any(msg["content"] == "New turn" for msg in resumed.messages)


@pytest.mark.asyncio
async def test_ask_user_survives_reopen_and_keeps_rest_of_batch(tmp_path):
    calls = [call("askuserquestion", {"prompt": "Choose a value"}), call("effect", {"label": "second"})]
    bot = bot_for(tmp_path)
    use_model(bot, tmp_path, calls=calls)
    events = [event async for event in bot.stream("Ask first", stop_on_ask_user_question=True)]
    [question] = [event for event in events if event["type"] == "ask_user_question"]
    [run] = bot.list_runs(incomplete_only=True)
    assert run.status == "waiting"
    assert run.wait_reason == "user_question"
    assert lines(tmp_path / "effects.txt") == []

    reopened = bot_for(tmp_path)
    use_model(reopened, tmp_path, calls=calls)
    resumed = [event async for event in reopened.resume_pending_question_stream(
        durable_run_id=run.run_id, question_id=question["question_id"], answer_text="Antwort",
    )]
    assert any(event["type"] == "ask_user_answer_received" for event in resumed)
    assert reopened.list_runs()[0].status == "completed"
    assert lines(tmp_path / "effects.txt") == ["second"]
    assert [msg["content"] for msg in reopened.messages if msg["role"] == "user"] == ["Ask first", "Antwort"]
    assert reopened._session_manager.load_runtime_state(reopened.session_id) is None
    model_request = json.loads(lines(tmp_path / "model.jsonl")[-1])
    assert [message["role"] for message in model_request] == ["user", "assistant", "tool", "user"]
    assert model_request[1]["tool_calls"][0]["function"]["name"] == "effect"


def use_mixed_batch_model(bot, requests, *, last_call=None):
    async def create(**kwargs):
        if kwargs.get("stream"):
            raise RuntimeError("Test provider uses non-streaming output")
        requests.append(json.loads(json.dumps(kwargs["messages"])))
        if len(requests) == 1:
            return response(
                call("effect", {"label": "before"}, call_id="before"),
                call("askuserquestion", {"prompt": "Choose a value"}, call_id="question"),
                last_call or call("effect", {"label": "after"}, call_id="after"),
            )
        return response()

    bot.agent.client._async_client.chat.completions.create = create


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "stream", "reopen"])
async def test_mixed_question_batch_provider_order_and_effects(tmp_path, mode):
    answer = "Antwort 東京"
    bot = bot_for(tmp_path, durable=mode == "reopen")
    requests = []
    use_mixed_batch_model(bot, requests)

    if mode == "chat":
        async def answer_question(question):
            assert question["question_id"] == "question"
            assert lines(tmp_path / "effects.txt") == ["before"]
            return {"answer_text": answer}

        bot.agent.ask_user_handler = answer_question
        await bot.chat("Ask while working")
    else:
        events = []
        async for event in bot.stream("Ask while working", stop_on_ask_user_question=mode == "reopen"):
            events.append(event)
            if event["type"] == "ask_user_question":
                assert lines(tmp_path / "effects.txt") == ["before"]
                if mode == "stream":
                    await bot.submit_user_answer(question_id=event["question_id"], answer_text=answer)
        [question] = [event for event in events if event["type"] == "ask_user_question"]
        if mode == "reopen":
            [run] = bot.list_runs(incomplete_only=True)
            assert (run.status, run.wait_reason) == ("waiting", "user_question")
            steps_before = bot.list_run_steps(run.run_id)
            assert [step.status for step in steps_before] == ["completed", "waiting", "planned"]
            bot = bot_for(tmp_path)
            use_mixed_batch_model(bot, requests)
            events.extend([event async for event in bot.resume_pending_question_stream(
                durable_run_id=run.run_id, question_id=question["question_id"], answer_text=answer,
            )])
            assert [step.step_id for step in bot.list_run_steps(run.run_id)] == [
                step.step_id for step in steps_before
            ]

        assert [event["type"] for event in events if event["type"] in {
            "assistant_end", "tool_call", "tool_result", "ask_user_question", "ask_user_answer_received",
        }] == [
            "assistant_end", "tool_call", "tool_result", "tool_call", "ask_user_question",
            "ask_user_answer_received", "tool_call", "tool_result", "assistant_end",
        ]

    assert lines(tmp_path / "effects.txt") == ["before", "after"]
    assert len(requests) == 2

    def assert_batch(messages, answer_id):
        assert [message["role"] for message in messages] == ["user", "assistant", "tool", "tool", "user"]
        assert [call["id"] for call in messages[1]["tool_calls"]] == ["before", "after"]
        assert [result["tool_call_id"] for result in messages[2:4]] == ["before", "after"]
        assert [(message["content"], message["answer_to_question_id"])
                for message in messages if message.get("answer_to_question_id")] == [(answer, answer_id)]

    answer_id = question["question_id"] if mode != "chat" else "question"
    assert_batch(requests[-1][1:], answer_id)
    reopened = bot_for(tmp_path, durable=mode == "reopen")
    use_mixed_batch_model(reopened, requests)
    await reopened.chat("Next turn")
    assert_batch(requests[-1][1:-2], answer_id)
    assert lines(tmp_path / "effects.txt") == ["before", "after"]


@pytest.mark.asyncio
async def test_legacy_question_batch_reopens_with_ordered_model_history(tmp_path):
    session_path = tmp_path / "sessions" / "2026" / "06" / "03" / "recovery.jsonl"
    session_path.parent.mkdir(parents=True)
    transcript = [
        {"role": "user", "message_id": "covered", "content": "Previous turn"},
        {"role": "user", "message_id": "first", "content": "Ask while working"},
        {
            "role": "assistant", "message_id": "batch", "parent_user_message_id": "first",
            "content": "继续？", "interaction_type": "askuserquestion", "question_id": "question",
            "question_pending": False,
            "tool_calls": [
                call("effect", {"label": "before"}, call_id="before"),
                call("effect", {"label": "after"}, call_id="after"),
            ],
        },
        {"role": "user", "message_id": "answer", "content": "继续", "answer_to_question_id": "question"},
        {
            "role": "tool", "message_id": "first-result", "parent_user_message_id": "first",
            "tool_call_id": "before", "content": "before",
        },
        {
            "role": "tool", "message_id": "second-result", "parent_user_message_id": "first",
            "tool_call_id": "after", "content": "after",
        },
        {
            "role": "assistant", "message_id": "checkpoint", "is_compaction": True, "content": "Summary",
            "compaction": {
                "version": 1, "covered_through_message_id": "covered", "first_retained_message_id": "first",
                "after_message_id": "second-result", "trigger": "estimate",
                "tokens_before": 9000, "tokens_after": 2000,
            },
        },
    ]
    raw = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in transcript)
    session_path.write_text(raw, encoding="utf-8")

    reopened = bot_for(tmp_path, durable=False)
    assert reopened._session_manager.load_transcript(reopened.session_id) == transcript
    assert reopened.messages == [transcript[-1], *transcript[1:-1]]
    assert session_path.read_text(encoding="utf-8") == raw
    requests = []

    async def complete(**kwargs):
        requests.append(kwargs["messages"])
        return response()

    reopened.agent.client._async_client.chat.completions.create = complete
    await reopened.chat("Next turn")
    [messages] = requests
    assert [message["message_id"] for message in messages[1:-1]] == [
        "checkpoint", "first", "batch", "first-result", "second-result", "answer",
    ]
    assert messages[-2]["content"] == "继续"
    assert session_path.read_text(encoding="utf-8").startswith(raw)


@pytest.mark.asyncio
async def test_live_question_answer_persists_when_later_tool_is_interrupted(tmp_path):
    bot = bot_for(tmp_path, durable=False)
    bot.config.tool_permissions = ToolPermissionsConfig(mode="manual", default="allow", rules={"block": "ask"})
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def block() -> str:
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    bot.register_tool(block)
    requests = []
    use_mixed_batch_model(bot, requests, last_call=call("block", {}, call_id="after"))
    async with asyncio.timeout(5):
        async for event in bot.stream("Ask while working"):
            if event["type"] == "ask_user_question":
                await bot.submit_user_answer(question_id=event["question_id"], answer_text="回答")
            elif event["type"] == "ask_user_answer_received":
                persisted = bot._session_manager.load_transcript(bot.session_id)
                assert [message["content"] for message in persisted if message.get("answer_to_question_id")] == ["回答"]
            elif event["type"] == "tool_approval_request":
                bot.submit_tool_approval(event["approval_id"], True)
                await started.wait()
                bot.cancel()

    reopened = bot_for(tmp_path, durable=False)
    assert [message["content"] for message in reopened.messages if message.get("answer_to_question_id")] == ["回答"]
    assert not any(message.get("question_pending") for message in reopened.messages)
    assert stopped.is_set()
    assert lines(tmp_path / "effects.txt") == ["before"]
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_budget_resets_at_explicit_resume_boundary(tmp_path):
    bot = bot_for(tmp_path)
    bot.config.runtime_budget = RuntimeBudgetConfig(max_tool_calls=1)
    use_model(bot, tmp_path)
    with pytest.raises(RuntimeBudgetExceeded):
        await bot.chat("One tool per segment")
    [run] = bot.list_runs(incomplete_only=True)
    assert run.status == "interrupted"
    assert lines(tmp_path / "effects.txt") == ["first"]
    assert (await bot.resume_run(run.run_id)).assistant_text == "done"
    assert lines(tmp_path / "effects.txt") == ["first", "second"]


@pytest.mark.asyncio
async def test_webui_answer_resumes_the_same_durable_run(tmp_path, monkeypatch):
    monkeypatch.setenv("MINIBOT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENAI_API_KEY", "durable-run-test")
    manager = AgentManager(workdir=tmp_path)
    manager._base_config.durable_execution = True
    manager._base_config.mcp.enabled = False
    manager._base_config.memory.enabled = False
    manager._base_config.teams.enabled = False
    bot_id = (await manager.create_bot(name="Durable question"))["bot_id"]
    sessions = manager.sessions_for(bot_id)
    session_id = sessions.create()
    bot = await manager.get_bot(bot_id, session_id)
    use_model(bot, tmp_path, calls=[call("askuserquestion", {"prompt": "Choose a value"})])
    events = [event async for event in bot.stream("Ask first", stop_on_ask_user_question=True)]
    [question_event] = [event for event in events if event["type"] == "ask_user_question"]
    [run] = bot.list_runs(incomplete_only=True)
    manager._clear_session_cache(bot_id, session_id, preserve_lock=True)
    reopened = await manager.get_bot(bot_id, session_id)
    use_model(reopened, tmp_path)
    question = await manager.pending_question_snapshot(bot_id, session_id)
    assert question["question_id"] == question_event["question_id"]
    history = sessions.load(session_id)
    sidecar = sessions.load_runtime_state(session_id)
    with pytest.raises(ValueError, match="Resume or abandon unfinished durable run"):
        await manager.regenerate_message_turn(bot_id, session_id, question["message_id"])
    with pytest.raises(ValueError, match="Resume or abandon unfinished durable run"):
        await manager.delete_message_turn(bot_id, session_id, question["message_id"])
    with pytest.raises(ValueError, match="Resume or abandon unfinished durable run"):
        await manager.delete_session(bot_id, session_id)
    with pytest.raises(DurableRunError, match="Resume or abandon unfinished durable run"):
        reopened.delete_session(session_id)
    assert sessions.load(session_id) == history
    assert sessions.load_runtime_state(session_id) == sidecar
    events = [event async for event in manager.submit_user_answer_stream(
        bot_id, session_id, {"question_id": question["question_id"], "answer_text": "Antwort"},
    )]
    assert any(event.get("content") == "done" for event in events)
    assert sessions.load_runtime_state(session_id) is None
    [finished] = reopened.list_runs()
    assert (finished.run_id, finished.status, finished.segment) == (run.run_id, "completed", 2)
    assert [message["content"] for message in sessions.load(session_id) if message["role"] == "user"] == [
        "Ask first", "Antwort",
    ]


@pytest.mark.asyncio
async def test_compaction_preserves_original_prompt_and_completed_tool_in_jsonl(tmp_path):
    bot = bot_for(tmp_path)
    bot.config.llm.max_context_tokens = 8_192
    bot.config.llm.max_tokens = 512
    reply = response()
    reply["usage"] = {"prompt_tokens": 6_700, "completion_tokens": 10, "total_tokens": 6_710}
    summary = response()
    summary["choices"][0]["message"]["content"] = "Compacted summary"
    replies = iter([response(), response(call("effect", {"label": "second"})), reply, summary])

    async def model(**kwargs):
        return next(replies)

    bot.agent.client.create_message_async = model
    await bot.chat("Earlier turn to summarize")
    result = await bot.chat("Original unabridged prompt")

    path = bot._session_manager.store._find_path(bot.session_id)
    stored = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert result.assistant_text == "done"
    assert stored[0]["content"] == "Earlier turn to summarize"
    assert any(message["content"] == "Original unabridged prompt" for message in stored)
    assert any(message["role"] == "tool" and message["content"] == "second" for message in stored)
    assert any(message.get("is_compaction") for message in stored)
    assert stored[-2]["content"] == "done"
    assert stored[-1]["compaction"]["after_message_id"] == stored[-2]["message_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [False, True])
async def test_resume_publishes_committed_compaction_before_using_it(tmp_path, monkeypatch, finished):
    fault = "before_finished_compaction_marker" if finished else "before_compaction_marker"
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path), fault],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )
    assert child.returncode == 77, (child.stdout, child.stderr)

    read_text = Path.read_text
    named_temporary_file = tempfile.NamedTemporaryFile

    def read_utf8(path, *args, **kwargs):
        if path.name == "recovery.jsonl":
            assert kwargs.get("encoding") == "utf-8"
        return read_text(path, *args, **kwargs)

    def write_utf8(*args, **kwargs):
        if kwargs.get("prefix") == ".recovery.jsonl.":
            assert kwargs.get("encoding") == "utf-8"
        return named_temporary_file(*args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_utf8)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", write_utf8)
    reopened = bot_for(tmp_path)
    reopened.config.llm.max_context_tokens = 22_000
    reopened.config.llm.max_tokens = 800
    sessions = SessionStore(tmp_path / "sessions")
    [run] = reopened.list_runs(incomplete_only=True)
    with reopened.agent.run_store.claim(reopened.session_id, run.run_id) as journal:
        checkpoint = journal.checkpoint()
    assert checkpoint.finished == finished
    marker = checkpoint.messages[0]
    assert marker["content"] == "原文摘要"
    before = sessions.load_transcript(reopened.session_id)
    assert len(before) == (6 if finished else 5)
    assert not any(row.get("is_compaction") for row in before)
    assert marker["compaction"]["after_message_id"] == before[-1]["message_id"]
    requests = []

    async def model(*, messages, **kwargs):
        requests.append(messages)
        [visible_marker] = [row for row in sessions.load_transcript(reopened.session_id) if row.get("is_compaction")]
        assert visible_marker == marker
        assert [row["message_id"] for row in messages if row.get("is_compaction")] == [marker["message_id"]]
        assert not any(row.get("message_id") == "original-0" for row in messages)
        return response()

    reopened.agent.client.create_message_async = model
    reopened.agent.client.create_message_stream_async = no_stream
    events = [event async for event in reopened.resume_run_stream(run.run_id)]
    assert not any(event["type"] == "context_compaction" for event in events)
    resumed = await reopened.resume_run(run.run_id)
    assert resumed.assistant_text == "done"
    assert len(requests) == (0 if finished else 1)
    after = sessions.load_transcript(reopened.session_id)
    assert after[:len(before)] == before
    assert after[len(before)] == marker
    assert [row["content"] for row in after[len(before) + 1:]] == ([] if finished else ["done"])
    [completed] = reopened.list_runs()
    assert completed.status == "completed"


@pytest.mark.asyncio
async def test_compaction_publication_io_error_leaves_durable_run_resumable(tmp_path, monkeypatch):
    bot, originals = prepare_compaction(tmp_path, finished=False)
    write_jsonl = SessionStore._write_jsonl_atomic

    def reject_marker(path, messages):
        if any(row.get("is_compaction") for row in messages):
            raise OSError("session storage unavailable")
        write_jsonl(path, messages)

    with monkeypatch.context() as fault:
        fault.setattr(SessionStore, "_write_jsonl_atomic", staticmethod(reject_marker))
        with pytest.raises(DurableRunError, match="compaction checkpoint"):
            await bot.chat(originals[-1])
    [run] = bot.list_runs(incomplete_only=True)
    assert run.status == "interrupted"
    sessions = SessionStore(tmp_path / "sessions")
    assert [row["content"] for row in sessions.load_transcript(bot.session_id)] == originals

    reopened = bot_for(tmp_path)
    reopened.config.llm.max_context_tokens = 22_000
    reopened.config.llm.max_tokens = 800

    async def model(*, messages, **kwargs):
        assert messages[0]["content"] == "原文摘要"
        assert sessions.load_transcript(bot.session_id)[-1]["message_id"] == messages[0]["message_id"]
        return response()

    reopened.agent.client.create_message_async = model
    assert (await reopened.resume_run(run.run_id)).assistant_text == "done"
    assert [row["content"] for row in sessions.load_transcript(bot.session_id)] == [*originals, "原文摘要", "done"]


@pytest.mark.asyncio
async def test_durable_compaction_without_transcript_keeps_sdk_history_current(tmp_path):
    config = Config(
        workdir=tmp_path, app_home=tmp_path / "home",
        llm=LLMConfig(api_key="test", stream_enabled=False, max_context_tokens=22_000, max_tokens=800),
        hooks=HooksConfig(enabled=False), memory=MemoryConfig(enabled=False), teams=TeamsConfig(enabled=False),
        session=SessionConfig(enabled=False, sessions_dir=str(tmp_path / "sessions")),
    )
    bot = bot_for(tmp_path, config=config)
    bot.messages = [
        {"role": "user", "message_id": "old", "content": "约" * 10_000},
        {"role": "assistant", "message_id": "old-reply", "content": "以前的答复"},
        {"role": "user", "message_id": "recent", "content": "近" * 4_500},
        {"role": "assistant", "message_id": "recent-reply", "content": "最近的答复"},
    ]

    async def model(*, system, messages, **kwargs):
        if system.startswith("Summarize the earlier conversation"):
            reply = response()
            reply["choices"][0]["message"]["content"] = "原文摘要"
            return reply
        assert bot.messages == messages
        if any(message["role"] == "tool" for message in messages):
            return response()
        return response(call("effect", {"label": "settled"}))

    bot.agent.client.create_message_async = model
    result = await bot.chat("新" * 4_200)
    assert result.assistant_text == "done"
    assert result.messages[0]["content"] == "原文摘要"
    [run] = bot.list_runs()
    reopened = bot_for(tmp_path, config=config)
    for _ in range(2):
        resumed = await reopened.resume_run(run.run_id)
        assert reopened.messages == resumed.messages == result.messages
    assert not list((tmp_path / "sessions").rglob("*.jsonl"))


@pytest.mark.asyncio
async def test_scope_uses_configured_workspace_and_session_storage(tmp_path):
    bot = bot_for(tmp_path)
    use_model(bot, tmp_path)
    await bot.chat("Run the batch")
    [run] = bot.list_runs()

    local_with_unused_image = replace(bot.config, tools=ToolsConfig(bash=BashConfig(image="different")))
    assert legacy_workspace_identity(local_with_unused_image) == bot.agent.workspace_identity
    for config in (
        replace(bot.config, tools=ToolsConfig(bash=BashConfig(backend="disabled"))),
        replace(bot.config, session=SessionConfig(sessions_dir=str(tmp_path / "other-sessions"))),
        replace(bot.config, workdir=tmp_path / "other-workdir"),
    ):
        reopened = bot_for(tmp_path, config=config)
        assert reopened.list_runs() == []
        with pytest.raises(DurableRunError, match="unavailable"):
            await reopened.resume_run(run.run_id)


if __name__ == "__main__":
    worker(Path(sys.argv[1]), sys.argv[2])


@pytest.mark.asyncio
async def test_explicit_stop_does_not_restore_in_background(tmp_path, monkeypatch):
    monkeypatch.setenv("MINIBOT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENAI_API_KEY", "durable-run-test")
    manager = AgentManager(workdir=tmp_path)
    manager._base_config.durable_execution = True
    manager._base_config.mcp.enabled = False
    manager._base_config.memory.enabled = False
    manager._base_config.teams.enabled = False
    session_id = manager.sessions_for("default").create()
    bot = await manager.get_bot("default", session_id)
    model_started = asyncio.Event()

    async def model(**kwargs):
        model_started.set()
        await asyncio.Future()

    async def no_stream(**kwargs):
        raise RuntimeError("Test provider uses non-streaming output")

    bot.agent.client.create_message_async = model
    bot.agent.client.create_message_stream_async = no_stream

    async def consume():
        return [event async for event in bot.stream("Stop this request")]

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(model_started.wait(), timeout=5)
        bot.cancel()
        await asyncio.wait_for(consumer, timeout=5)
        [run] = manager.session_runs("default", session_id)
        assert run["status"] == "interrupted"
        assert run["can_resume"] and not run["resume_on_attach"]
        with pytest.raises(DurableRunError):
            await manager.prepare_coding_run_resume("default", session_id, run["run_id"], background=True)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await bot.agent.close_client()
