"""Inspect the OpenAI request body for a real two-directory Git workspace."""

import json
import subprocess

import httpx
from openai import AsyncOpenAI
import pytest

from src.minibot import Minibot
from src.minibot.config import Config, LLMConfig
from src.minibot.config.schema import HooksConfig, MemoryConfig, SessionConfig


def tool(id_, name, **arguments):
    return {"id": id_, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments),
    }}


@pytest.mark.asyncio
@pytest.mark.parametrize(("summary", "finish", "compacted"), [
    ("Prior action and goal", "stop", True),
    ("  ", "stop", False),
    ("Partial summary", "length", False),
])
async def test_repository_rules_follow_paths_through_compaction(tmp_path, summary, finish, compacted):
    work = tmp_path / "repo"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    (work / "AGENTS.md").write_text("根规则：保留审批 ROOT_RULE", encoding="utf-8")
    for directory, marker in (("a", "A_RULE"), ("b", "B_RULE")):
        (work / directory).mkdir()
        (work / directory / "AGENTS.md").write_text(f"子目录规则 {marker}", encoding="utf-8")
        (work / directory / "note.txt").write_text(directory, encoding="utf-8")

    original = "原始约束 " + ("保留用户的检查步骤。 " * 120)
    config = Config(
        workdir=work, app_home=tmp_path / "home",
        llm=LLMConfig(api_key="local-test", stream_enabled=False, max_context_tokens=20000),
        hooks=HooksConfig(enabled=False), memory=MemoryConfig(enabled=False),
        session=SessionConfig(sessions_dir=str(tmp_path / "sessions")),
    )
    bot = Minibot(config=config, session_id="rules")
    prior = "上一轮已经核对的约束"
    bot._session_manager.append_message("rules", {"role": "user", "message_id": "prior-user", "content": prior})
    bot._session_manager.append_message("rules", {
        "role": "assistant", "message_id": "prior-answer", "content": "核对完成",
    })
    bot.set_session("rules")
    requests = []
    replies = iter([
        ("", "tool_calls", [tool("edit-first", "edit_file", path="a/note.txt", old_text="a", new_text="edited")], None),
        ("", "tool_calls", [tool("edit-again", "edit_file", path="a/note.txt", old_text="a", new_text="edited")], None),
        ("", "tool_calls", [tool("read-b", "read_file", path="b/note.txt")], 17000),
        (summary, finish, [], None),
        ("done", "stop", [], None),
    ])

    def provider(request):
        requests.append(json.loads(request.content))
        content, reason, calls, usage = next(replies)
        result = {"choices": [{"finish_reason": reason, "message": {
            "role": "assistant", "content": content, "tool_calls": calls,
        }}]}
        if usage:
            result["usage"] = {"prompt_tokens": usage - 1, "completion_tokens": 1, "total_tokens": usage}
        return httpx.Response(200, json=result)

    await bot.agent.client._async_client.close()
    bot.agent.client._async_client = AsyncOpenAI(
        api_key="local-test", base_url="http://scripted-provider/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    )
    try:
        result = await bot.chat(original)
    finally:
        await bot.agent.close_client()

    def system(index):
        return requests[index]["messages"][0]["content"]

    assert "根规则：保留审批 ROOT_RULE" in system(0)
    assert "A_RULE" not in system(0) and "B_RULE" not in system(0)
    assert "子目录规则 A_RULE" in system(1) and "B_RULE" not in system(1)
    assert "review them before retrying" in requests[1]["messages"][-1]["content"].lower()
    assert "A_RULE" in system(2) and "B_RULE" not in system(2)
    assert "B_RULE" in system(4) and "A_RULE" not in system(4) and "ROOT_RULE" in system(4)
    assert (work / "a" / "note.txt").read_text(encoding="utf-8") == "edited"
    assert any(message.get("is_compaction") for message in result.messages) == compacted
    assert any(original == message["content"] for message in requests[4]["messages"])
    assert any(prior == message["content"] for message in requests[4]["messages"]) != compacted
    [history_file] = list((tmp_path / "sessions").rglob("*.jsonl"))
    raw_messages = [json.loads(line) for line in history_file.read_text(encoding="utf-8").splitlines()]
    assert any(message["content"] == original for message in raw_messages)
    assert any(
        message.get("is_compaction") for message in bot._session_manager.load(bot.session_id)
    ) == compacted
