import asyncio
from contextlib import asynccontextmanager
from io import StringIO
import json
from pathlib import Path

import pytest
from rich.console import Console

from src.minibot.agent import Agent
from src.minibot.config.schema import (
    ContextOffloadingConfig, HookDefinition, HooksConfig, RuntimeBudgetConfig, SessionConfig,
    ToolPermissionsConfig,
)
from src.minibot.core.artifacts import ArtifactStore
from src.minibot.core.runtime_budget import RuntimeBudgetExceeded
from src.minibot.events import AsyncQueueEventSink
from src.minibot.hooks.events import HookResult
from src.minibot.sdk import Minibot
from src.minibot.tools.builtin.file import ReadFileTool
from src.minibot.tools.builtin.workspace_backend import LocalBackend
from src.minibot.tools.function import FunctionTool
from src.minibot.utils import output
from tests.test_agent_streaming import _response
from tests.test_bash_interrupt import config
from tests.test_task_regression import ScriptedProvider, tool_turn
from tests.test_tool_outcomes import TurnClient, call


class ReadGate:
    def __init__(self):
        self.started = asyncio.Queue()
        self.releases = {}
        self.active = set()
        self.finalized = []

    async def run(self, path, operation, *args, **kwargs):
        self.active.add(path)
        self.started.put_nowait(path)
        try:
            if path in self.releases:
                await self.releases[path].wait()
            return await operation(*args, **kwargs)
        finally:
            self.active.remove(path)
            self.finalized.append(path)

    def hold(self, *paths):
        self.releases.update({path: asyncio.Event() for path in paths})

    def release(self, path):
        self.releases[path].set()


@pytest.fixture
def read_gate(monkeypatch):
    gate = ReadGate()
    read_file, list_dir = LocalBackend.read_file, LocalBackend.list_dir

    async def read(backend, path, **kwargs):
        return await gate.run(path, read_file, backend, path, **kwargs)

    async def listing(backend, path):
        return await gate.run(path, list_dir, backend, path)

    monkeypatch.setattr(LocalBackend, "read_file", read)
    monkeypatch.setattr(LocalBackend, "list_dir", listing)
    return gate


def file_call(slot, path, name="read_file", **args):
    return call(name, json.dumps({"path": path, **args}), id=slot)


def agent_for(tmp_path, calls, *, cfg=None, **handlers):
    cfg = cfg or config(tmp_path, backend="disabled")
    queue = asyncio.Queue()
    agent = Agent(cfg, event_sink=AsyncQueueEventSink(queue), **handlers)
    agent.client = TurnClient(calls)
    return agent, queue


@asynccontextmanager
async def running(operation):
    task = asyncio.create_task(operation)
    try:
        async with asyncio.timeout(5):
            yield task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def next_event(queue, kind):
    while (event := await queue.get())["type"] != kind:
        pass
    return event


def trace_rows(directory):
    return [
        json.loads(line)
        for path in directory.glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


@pytest.mark.asyncio
async def test_four_reads_overlap_and_keep_results_ordered_across_write(tmp_path, read_gate):
    files = ["a.txt", "b.txt", "c.txt", "d.txt"]
    contents = {name: f"Read {name} in 東京 " * 12 for name in files}
    for name, content in contents.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    (tmp_path / "listing").mkdir()
    (tmp_path / "listing" / "entry.txt").touch()
    cfg = config(tmp_path, backend="disabled")
    cfg.context_offloading = ContextOffloadingConfig(threshold_chars=32)
    cfg.trace_dir = tmp_path / "traces"

    reads = ["a.txt", "listing", "b.txt", "c.txt", "d.txt"]
    calls = [
        file_call(path, path, "list_dir" if path == "listing" else "read_file") for path in reads
    ]
    calls += [
        file_call("write", "a.txt", "write_file", content="changed Ω"),
        file_call("after", "a.txt"),
    ]
    agent, events = agent_for(tmp_path, calls, cfg=cfg)
    read_gate.hold(*reads[:4])
    async with running(agent.run_loop([{"role": "user", "content": "Read files then write."}])) as task:
        assert [await read_gate.started.get() for _ in range(4)] == reads[:4]
        assert read_gate.active == set(reads[:4])
        assert read_gate.started.empty()
        for path in reversed(reads[:4]):
            read_gate.release(path)
            assert (await next_event(events, "tool_result"))["tool_call_id"] == path
        assert [await read_gate.started.get() for _ in range(2)] == ["d.txt", "a.txt"]
        await task

    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "changed Ω"
    request = agent.client.requests[-1]
    advertised = next(message["tool_calls"] for message in request if message.get("tool_calls"))
    assert [item["id"] for item in advertised] == [item.id for item in calls]
    results = [message for message in request if message["role"] == "tool"]
    assert [item["tool_call_id"] for item in results] == [item.id for item in calls]
    assert json.loads(results[1]["content"]) == ["entry.txt"]
    assert results[-1]["content"] == "changed Ω"

    rows = trace_rows(cfg.trace_dir)
    starts = {row["invocation_id"]: row for row in rows if row["event"] == "tool_start"}
    ends = [row for row in rows if row["event"] == "tool_end"]
    assert [row["tool_call_id"] for row in ends] == [*reversed(reads[:4]), "d.txt", "write", "after"]
    assert [starts[row["invocation_id"]]["tool_call_id"] for row in ends] == [row["tool_call_id"] for row in ends]
    store = ArtifactStore(cfg.app_home, tmp_path, Path(cfg.session.sessions_dir), agent.session_id, 1024)
    artifacts = {
        starts[row["invocation_id"]]["tool_call_id"]: store.read_all(row["artifact_id"])[1]
        for row in rows if row["event"] == "artifact_created"
    }
    assert artifacts == contents


@pytest.mark.asyncio
@pytest.mark.parametrize("barrier", ["approval", "ask_user", "override"])
async def test_interactive_and_overridden_tools_form_serial_barriers(tmp_path, read_gate, barrier):
    cfg = config(tmp_path, backend="disabled")
    first = tmp_path / "first"
    first.mkdir()
    for path in ("middle", "last"):
        (tmp_path / path).write_text(path, encoding="utf-8")
    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def wait():
        assert not read_gate.active
        entered.set()
        await proceed.wait()

    async def approve(request):
        await wait()
        return True

    async def answer(question):
        await wait()
        return {"answer_text": "Continue Ω"}

    class CustomRead(ReadFileTool):
        async def execute_result(self, **kwargs):
            await wait()
            return await super().execute_result(**kwargs)

    center = file_call("middle", "middle")
    if barrier == "approval":
        cfg.tool_permissions = ToolPermissionsConfig(mode="manual", default="allow", rules={"read_file": "ask"})
    elif barrier == "ask_user":
        center = call("askuserquestion", '{"prompt": "Continue?"}', id="question")
    last = file_call("last", ".", "list_dir") if barrier == "approval" else file_call("last", "last")
    calls = [file_call("first", "first", "list_dir"), center, last]
    agent, _ = agent_for(tmp_path, calls, cfg=cfg, tool_approval_handler=approve, ask_user_handler=answer)
    if barrier == "override":
        agent.tool_registry.register(CustomRead(tmp_path, backend=agent.workspace_backend))

    read_gate.hold("first")
    async with running(agent.run_loop([{"role": "user", "content": "Run the tools."}])) as task:
        assert await read_gate.started.get() == "first"
        assert not entered.is_set()
        assert read_gate.started.empty()
        read_gate.release("first")
        await entered.wait()
        assert read_gate.started.empty()
        proceed.set()
        result = await task

    assert [message["content"] for message in result if message.get("answer_to_question_id")] == (
        ["Continue Ω"] if barrier == "ask_user" else []
    )
    assert read_gate.finalized == (
        ["first", "middle", "."] if barrier == "approval" else
        ["first", "middle", "last"] if barrier == "override" else ["first", "last"]
    )


@pytest.mark.asyncio
async def test_enabled_tool_hooks_keep_local_reads_serial(tmp_path, read_gate, monkeypatch):
    cfg = config(tmp_path, backend="disabled")
    cfg.hooks = HooksConfig(enabled=True, hooks=[
        HookDefinition(event="pre_tool_call", handler="unused"),
        HookDefinition(event="post_tool_call", handler="unused"),
    ])
    for path in ("first", "last"):
        (tmp_path / path).write_text(path, encoding="utf-8")
    calls = [file_call(path, path) for path in ("first", "last")]
    agent, _ = agent_for(tmp_path, calls, cfg=cfg)
    effects = []

    async def hook(*, context, **kwargs):
        effects.append((context.event.value, context.tool_args["path"]))
        return HookResult(success=True)

    monkeypatch.setattr(agent.hook_manager.executor, "execute", hook)
    read_gate.hold("first")
    async with running(agent.run_loop([{"role": "user", "content": "Read the files."}])) as task:
        assert await read_gate.started.get() == "first"
        assert effects == [("pre_tool_call", "first")]
        assert read_gate.started.empty()
        read_gate.release("first")
        await task
    assert effects == [
        ("pre_tool_call", "first"), ("post_tool_call", "first"),
        ("pre_tool_call", "last"), ("post_tool_call", "last"),
    ]


@pytest.mark.asyncio
async def test_replaced_tool_waits_for_active_read_and_precedes_later_read(tmp_path, read_gate):
    for path in ("first", "later"):
        (tmp_path / path).write_text(path, encoding="utf-8")
    (tmp_path / "middle").mkdir()
    calls = [file_call("first", "first"), file_call("middle", "middle", "list_dir"), file_call("later", "later")]
    agent, events = agent_for(tmp_path, calls)
    replaced = asyncio.Event()
    effects = []

    async def replacement(path: str) -> str:
        assert read_gate.finalized == ["first"]
        effects.append(path)
        return "custom listing"

    class ReplacingSink(AsyncQueueEventSink):
        async def emit(self, event):
            if event["type"] == "tool_call" and event["tool_call_id"] == "middle":
                await asyncio.sleep(0)
                agent.tool_registry.register(FunctionTool(replacement, name="list_dir"))
                replaced.set()
            await super().emit(event)

    agent.event_sink = ReplacingSink(events)
    read_gate.hold("first")
    async with running(agent.run_loop([{"role": "user", "content": "Read first, middle and later."}])) as task:
        assert await read_gate.started.get() == "first"
        await replaced.wait()
        assert effects == []
        assert read_gate.started.empty()
        read_gate.release("first")
        await task
    assert effects == ["middle"]
    assert read_gate.finalized == ["first", "later"]
    assert [message["content"] for message in agent.client.requests[-1] if message["role"] == "tool"] == [
        "first", "custom listing", "later",
    ]


@pytest.mark.asyncio
async def test_sdk_cancel_reuses_completed_sibling_when_resuming(tmp_path, read_gate):
    for path in ("unfinished", "completed"):
        (tmp_path / path).write_text(f"original {path}", encoding="utf-8")
    cfg = config(tmp_path, backend="disabled")
    cfg.session = SessionConfig(sessions_dir=str(tmp_path / "sessions"))
    cfg.trace_dir = tmp_path / "traces"
    bot = Minibot(config=cfg, session_id="parallel", durable_execution=True)
    calls = [
        file_call("slow", "unfinished"), file_call("fast", "completed"),
        file_call("barrier", "target", "write_file", content="written"),
    ]
    bot.agent.client = ScriptedProvider(tool_turn(*calls))
    read_gate.hold("unfinished", "completed")

    async def cancel_after_fast_result():
        async for event in bot.stream("Read files and then write."):
            if event["type"] == "tool_result":
                assert event["tool_call_id"] == "fast"
                bot.cancel()

    async with running(cancel_after_fast_result()) as task:
        assert [await read_gate.started.get() for _ in range(2)] == ["unfinished", "completed"]
        read_gate.release("completed")
        await task

    assert read_gate.finalized == ["completed", "unfinished"]
    [run] = bot.list_runs(incomplete_only=True)
    assert run.status == "interrupted"
    steps = bot.list_run_steps(run.run_id)
    assert [(step.status, step.provider_call_id) for step in steps] == [
        ("executing", "slow"), ("completed", "fast"), ("planned", "barrier"),
    ]
    assert not (tmp_path / "target").exists()
    interrupted = [row for row in trace_rows(cfg.trace_dir) if row["event"] == "tool_end"]
    assert [(row["tool_call_id"], row["status"]) for row in interrupted] == [
        ("fast", "success"), ("slow", "interrupted"),
    ]

    (tmp_path / "unfinished").write_text("retry succeeded Ω", encoding="utf-8")
    (tmp_path / "completed").write_text("must not read again", encoding="utf-8")
    read_gate.release("unfinished")
    reopened = Minibot(config=cfg, session_id="parallel", durable_execution=True)

    def finish(messages):
        results = [message for message in messages if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in results] == ["slow", "fast", "barrier"]
        assert [message["content"] for message in results[:2]] == ["retry succeeded Ω", "original completed"]
        return _response(content="done")

    reopened.agent.client = ScriptedProvider(finish)
    result = await reopened.resume_run(run.run_id)
    assert result.assistant_text == "done"
    assert (tmp_path / "target").read_text(encoding="utf-8") == "written"
    assert read_gate.finalized == ["completed", "unfinished", "unfinished"]
    assert [step.step_id for step in reopened.list_run_steps(run.run_id)] == [step.step_id for step in steps]


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
async def test_count_cap_allows_admitted_read_to_finish_without_later_effects(tmp_path, read_gate, durable):
    (tmp_path / "first").write_text("first Ω", encoding="utf-8")
    cfg = config(tmp_path, backend="disabled")
    cfg.runtime_budget = RuntimeBudgetConfig(max_tool_calls=1)
    calls = [
        file_call("first", "first"), file_call("second", "second"),
        file_call("barrier", "target", "write_file", content="too late"),
    ]
    if durable:
        cfg.session = SessionConfig(sessions_dir=str(tmp_path / "sessions"))
        bot = Minibot(config=cfg, session_id="count-cap", durable_execution=True)
        agent = bot.agent
        agent.client = TurnClient(calls)
    else:
        agent, _ = agent_for(tmp_path, calls, cfg=cfg)
    messages = [{"role": "user", "content": "Read files."}]
    read_gate.hold("first")
    async with running(agent.run_loop(messages)) as task:
        assert await read_gate.started.get() == "first"
        read_gate.release("first")
        with pytest.raises(RuntimeBudgetExceeded) as error:
            await task
    assert error.value.limit == "max_tool_calls"
    if durable:
        [run] = bot.list_runs(incomplete_only=True)
        steps = bot.list_run_steps(run.run_id)
        assert [step.status for step in steps] == ["completed", "planned", "planned"]
        assert steps[0].result["content"] == "first Ω"
    else:
        assert [message["tool_status"] for message in messages if message["role"] == "tool"] == [
            "success", "refused", "refused",
        ]
    assert read_gate.finalized == ["first"]
    assert not (tmp_path / "target").exists()


@pytest.mark.asyncio
async def test_wall_budget_stops_overlapping_reads_and_keeps_barrier_from_running(tmp_path, monkeypatch):
    active = set()
    started = []
    finalized = []

    async def stall(backend, path, **kwargs):
        active.add(path)
        started.append(path)
        try:
            await asyncio.Future()
        finally:
            active.remove(path)
            finalized.append(path)

    monkeypatch.setattr(LocalBackend, "read_file", stall)
    cfg = config(tmp_path, backend="disabled")
    cfg.runtime_budget = RuntimeBudgetConfig(max_wall_time=1)
    calls = [
        file_call("first", "first"), file_call("second", "second"),
        file_call("barrier", "target", "write_file", content="too late"),
    ]
    agent, _ = agent_for(tmp_path, calls, cfg=cfg)
    messages = [{"role": "user", "content": "Read files."}]
    async with running(agent.run_loop(messages)) as task:
        with pytest.raises(RuntimeBudgetExceeded) as error:
            await task
    assert error.value.limit == "max_wall_time"
    assert started == ["first", "second"]
    assert active == set()
    assert set(finalized) == {"first", "second"}
    assert [message["tool_status"] for message in messages if message["role"] == "tool"] == [
        "timeout", "timeout", "refused",
    ]
    assert not (tmp_path / "target").exists()


@pytest.mark.asyncio
async def test_parallel_reads_render_in_rich_terminal(tmp_path, read_gate, monkeypatch):
    terminal = StringIO()
    console = Console(file=terminal, force_terminal=True)
    monkeypatch.setattr(output, "rich_enabled", lambda: True)
    monkeypatch.setattr(output, "get_console", lambda: console)
    for path in ("first", "second"):
        (tmp_path / path).write_text(f"Contents of {path}", encoding="utf-8")
    read_gate.hold("first", "second")
    agent = Agent(config(tmp_path, backend="disabled"))
    agent.client = TurnClient([file_call(path, path) for path in ("first", "second")])

    async with running(agent.run_loop([{"role": "user", "content": "Read two files."}])) as task:
        assert [await read_gate.started.get() for _ in range(2)] == ["first", "second"]
        read_gate.release("second")
        read_gate.release("first")
        await task

    assert "Contents of first" in terminal.getvalue()
    assert "Contents of second" in terminal.getvalue()
