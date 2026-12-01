"""Tests for context compaction logic in the Agent."""

import pytest
import asyncio
import json

import httpx
from openai import AsyncOpenAI

from src.minibot.agent import Agent
from src.minibot.config.schema import Config, LLMConfig
from src.minibot.core.model_context import plan_compaction, prepare_model_request
from src.minibot.events import AsyncQueueEventSink
from src.minibot.server import app as server
from src.minibot.server.manager import AgentManager
from src.minibot.session.manager import SessionManager


class MockMessage:
    def __init__(self, content, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []

class MockChoice:
    def __init__(self, message, finish_reason="stop"):
        self.message = message
        self.finish_reason = finish_reason

class MockUsage:
    def __init__(self, total_tokens):
        self.prompt_tokens = total_tokens // 2
        self.completion_tokens = total_tokens // 2
        self.total_tokens = total_tokens

class MockResponse:
    def __init__(self, content, total_tokens=None, finish_reason="stop"):
        self.choices = [MockChoice(MockMessage(content), finish_reason=finish_reason)]
        self.usage = MockUsage(total_tokens) if total_tokens is not None else None


class MockLLMClient:
    def __init__(self):
        self.responses = []
        self.stream_responses = []
        self.call_count = 0
        self.stream_call_count = 0

    async def create_message_async(self, **kwargs):
        self.call_count += 1
        if self.responses:
            return self.responses.pop(0)
        return MockResponse("default sync response")

    async def create_message_stream_async(self, **kwargs):
        self.stream_call_count += 1
        
        # Async generator for chunks
        async def _gen():
            if self.stream_responses:
                resp = self.stream_responses.pop(0)
                for chunk in resp:
                    yield chunk
            else:
                yield {"choices": [{"delta": {"content": "default"}, "finish_reason": None}]}
                yield {"choices": [{"delta": {"content": " stream response"}, "finish_reason": "stop"}], "usage": MockUsage(100)}
                
        class AsyncIter:
            def __aiter__(self_iter):
                return _gen()
                
        return AsyncIter()

    async def close(self):
        pass


@pytest.fixture
def mock_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    config = Config(
        workdir=tmp_path,
        llm=LLMConfig(max_context_tokens=20000, stream_enabled=False),
    )
    agent = Agent(config=config, role="solo")
    agent.client = MockLLMClient()
    agent.silent = True
    queue: asyncio.Queue = asyncio.Queue()
    agent.event_sink = AsyncQueueEventSink(queue)
    agent._test_event_queue = queue
    return agent


@pytest.mark.asyncio
async def test_agent_run_loop_triggers_compaction(mock_agent):
    mock_agent.client.responses = [
        MockResponse("This message makes the context very long.", total_tokens=17000),
        MockResponse("This is the compacted summary."),
    ]
    messages = [
        {"role": "user", "message_id": "old-user", "content": "Original task"},
        {"role": "assistant", "message_id": "old-reply", "content": "Original answer"},
        {"role": "user", "message_id": "recent-user", "content": "Continue with this constraint"},
    ]
    final_messages = await mock_agent.run_loop(messages)
    assert mock_agent.client.call_count == 2
    marker, recent, reply = final_messages
    assert marker["is_compaction"] is True
    assert marker["content"] == "This is the compacted summary."
    assert recent["message_id"] == "recent-user"
    assert reply["content"] == "This message makes the context very long."
    assert marker["compaction"]["covered_through_message_id"] == "old-reply"
    assert marker["compaction"]["after_message_id"] == reply["message_id"]

    emitted = []
    while not mock_agent._test_event_queue.empty():
        emitted.append(await mock_agent._test_event_queue.get())
    compaction_event = next(
        event
        for event in emitted
        if event.get("type") == "system" and event.get("data", {}).get("context_compacted") is True
    )
    assert compaction_event["data"]["context_usage"]["total_tokens"] > 0
    assert compaction_event["data"]["auto_compact_threshold_tokens"] == 16000
    update, = [event for event in emitted if event["type"] == "context_compaction"]
    assert update["message_id"] == marker["message_id"] and update["compaction"] == marker["compaction"]
    assert [event["type"] for event in emitted if event["type"].startswith("model_generation_")] == [
        "model_generation_start", "model_generation_end",
    ]


@pytest.mark.asyncio
async def test_large_input_is_compacted_before_dispatch_without_provider_usage(mock_agent):
    mock_agent.client.responses = [MockResponse("Earlier requirement stays in force"), MockResponse("Done")]
    messages = [
        {"role": "user", "message_id": "earlier", "content": "x" * 64_000},
        {"role": "assistant", "message_id": "earlier-reply", "content": "Ready"},
        {"role": "user", "message_id": "current", "content": "Continue the task"},
    ]
    marker, current, reply = await mock_agent.run_loop(messages)
    assert marker["compaction"]["trigger"] == "estimate"
    assert marker["content"] == "Earlier requirement stays in force"
    assert current["message_id"] == "current" and reply["content"] == "Done"


@pytest.mark.asyncio
async def test_session_manager_skips_before_compaction(tmp_path):
    session_mgr = SessionManager(tmp_path / "sessions")
    s_id = session_mgr.create()
    
    messages_to_write = [
        {"role": "user", "content": "msg 1"},
        {"role": "assistant", "content": "msg 2"},
        {"role": "user", "content": "msg 3"},
        {"role": "assistant", "content": "Compacted form", "is_compaction": True},
        {"role": "user", "content": "msg 4"},
    ]
    
    for msg in messages_to_write:
        session_mgr.append_message(s_id, msg)
        
    loaded = session_mgr.load(s_id)
    assert len(loaded) == 2
    assert loaded[0]["content"] == "Compacted form"
    assert loaded[0].get("is_compaction") is True
    assert loaded[1]["content"] == "msg 4"


def test_compaction_keeps_whole_turns_up_to_budget():
    history = [
        {"role": "user", "message_id": "u1", "content": "old"},
        {"role": "assistant", "message_id": "a1", "content": "old answer"},
        {"role": "user", "message_id": "u2", "content": "detailed context " * 110},
        {"role": "assistant", "message_id": "a2", "content": "done"},
        {"role": "user", "message_id": "u3", "content": "keep this instruction"},
        {"role": "assistant", "message_id": "a3", "content": "", "tool_calls": [
            {"id": "read", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "message_id": "t3", "content": "tool evidence", "tool_call_id": "read"},
    ]
    wide = plan_compaction(history, "system", None, target_tokens=2000, output_tokens=64, tool_output_chars=200)
    tight = plan_compaction(history, "system", None, target_tokens=450, output_tokens=64, tool_output_chars=200)
    assert wide and [message["message_id"] for message in wide.retained] == ["u2", "a2", "u3", "a3", "t3"]
    assert tight and [message["message_id"] for message in tight.retained] == ["u3", "a3", "t3"]
    marker = {"role": "assistant", "is_compaction": True, "message_id": "c1",
              "content": "Retain the original constraint", "compaction": {"version": 1}}
    request = prepare_model_request(
        [marker, *wide.retained], "system", None, 64, window_tokens=450, tool_output_chars=200,
    )
    assert [message["message_id"] for message in request.messages] == ["c1", "u3", "a3", "t3"]


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
async def test_reopened_session_keeps_two_boundaries_and_links_actual_requests(tmp_path, monkeypatch, durable):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("MINIBOT_HOME", str(home))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://scripted-provider/v1")

    old, recent, after_first, after_second = "原文一", "保留这条原文", "检查恢复", "继续同一会话"
    requests = []
    replies = iter([
        ("回复一", 10), ("回复二", 17_000), ("检查点一摘要", None),
        ("回复三", 17_000), ("检查点二摘要", None), ("回复四", 17_000), ("   ", None),
    ])

    def respond(request):
        requests.append(json.loads(request.content)["messages"])
        content, tokens = next(replies)
        body = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}]}
        if tokens:
            body["usage"] = {"prompt_tokens": tokens - 1, "completion_tokens": 1, "total_tokens": tokens}
        return httpx.Response(200, json=body)

    def open_app():
        manager = AgentManager(workdir=work)
        config = manager._base_config
        config.durable_execution = durable
        config.trace_dir = home / "traces"
        config.llm.max_context_tokens = 20_000
        config.llm.stream_enabled = False
        config.mcp.enabled = config.teams.enabled = config.hooks.enabled = False
        get_bot = manager.get_bot
        agents = []

        async def get_scripted_bot(bot_id, session_id):
            bot = await get_bot(bot_id, session_id)
            if bot.agent not in agents:
                agents.append(bot.agent)
                await bot.agent.client._async_client.close()
                bot.agent.client._async_client = AsyncOpenAI(
                    api_key="test", base_url="http://scripted-provider/v1",
                    http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
                )
            return bot

        monkeypatch.setattr(manager, "get_bot", get_scripted_bot)
        monkeypatch.setattr(server, "AgentManager", lambda **kwargs: manager)
        return httpx.ASGITransport(app=server.create_app(workdir=work)), agents

    base = "/api/bots/default/sessions"
    transport, agents = open_app()
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        session = (await client.post(base)).raise_for_status().json()["session_id"]
        uri = f"{base}/{session}"
        first = await client.post("/api/bots/default/chat", json={"session_id": session, "prompt": old})
        second = await client.post("/api/bots/default/chat", json={"session_id": session, "prompt": recent})
        assert first.raise_for_status().json()["assistant_text"] == "回复一"
        assert second.raise_for_status().json()["assistant_text"] == "回复二"
        [first_boundary] = [item for item in (await client.get(uri)).json()["messages"] if item["is_compaction"]]
    for agent in agents:
        await agent.close_client()

    transport, agents = open_app()
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for prompt, reply in [(after_first, "回复三"), (after_second, "回复四")]:
            result = await client.post("/api/bots/default/chat", json={"session_id": session, "prompt": prompt})
            assert result.raise_for_status().json()["assistant_text"] == reply

        snapshot = (await client.get(uri)).raise_for_status().json()
        assert snapshot["session_id"] == session
        messages = snapshot["messages"]
        assert [message["content"] for message in messages] == [
            old, "回复一", recent, "回复二", "检查点一摘要", after_first, "回复三", "检查点二摘要", after_second, "回复四",
        ]
        c1, c2 = [message for message in messages if message["is_compaction"]]
        assert c1 == first_boundary
        assert c1["compaction"]["covered_through_message_id"] == messages[1]["message_id"]
        assert c1["compaction"]["after_message_id"] == messages[3]["message_id"]

        events = [event for run in (await client.get(uri + "/trace")).json()["runs"] for event in run["events"]]
        assert sum(event["label"] == "Context compacted" for event in events) == 2
        assert sum(event["label"] == "Context compaction failed" for event in events) == 1
        exported = (await client.get(uri + "/compaction-samples")).raise_for_status().json()
        assert exported["session_id"] == session
        assert [sample["compaction_id"] for sample in exported["samples"]] == [c1["message_id"], c2["message_id"]]
        for sample, request in zip(exported["samples"], [requests[3], requests[5]], strict=True):
            assert sample["input_message_ids"] == [message["message_id"] for message in request if "message_id" in message]
    for agent in agents:
        await agent.close_client()

    assert [message["content"] for message in requests[3] if message["role"] != "system"] == [
        "检查点一摘要", recent, "回复二", after_first,
    ]
    assert [message["content"] for message in requests[5] if message["role"] != "system"] == [
        "检查点二摘要", after_first, "回复三", after_second,
    ]
