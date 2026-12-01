"""Run the same compaction regression against the Minibot on PYTHONPATH."""

import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from minibot import Minibot
from minibot.config import Config, LLMConfig
from minibot.config.schema import HooksConfig, MemoryConfig, SessionConfig


def reply(content, finish="stop", total=None):
    result = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
    if total is not None:
        result["usage"] = {"prompt_tokens": total - 1, "completion_tokens": 1, "total_tokens": total}
    return result


async def check(summary, finish, advances):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        bot = Minibot(config=Config(
            workdir=root, app_home=root / "home", durable_execution=True,
            llm=LLMConfig(api_key="local-check", stream_enabled=False, max_context_tokens=20000),
            hooks=HooksConfig(enabled=False), memory=MemoryConfig(enabled=False),
            session=SessionConfig(sessions_dir=str(root / "sessions")),
        ), session_id="compaction-check")
        constraint = "施工约束：保留手工审批。"
        responses = iter((reply("Started"), reply("Acknowledged", total=17000), reply(summary, finish)))

        async def model(**kwargs):
            return next(responses)

        bot.agent.client.create_message_async = model
        try:
            await bot.chat(constraint)
            result = await bot.chat("Continue the same task.")
            advanced = any(message.get("is_compaction") for message in result.messages)
            assert advanced == advances, f"Compaction boundary advanced={advanced} for {finish} {summary!r}"
            history = bot._session_manager.load(bot.session_id)
            assert any(message["role"] == "user" and message.get("content") == constraint for message in history) != advances
        finally:
            await bot.agent.close_client()


async def main():
    problems = []
    for summary, finish, advances in (
        ("   ", "stop", False),
        ("Incomplete summary", "length", False),
        ("施工约束：保留手工审批。", "stop", True),
    ):
        try:
            await check(summary, finish, advances)
        except AssertionError as exc:
            problems.append(str(exc))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        raise SystemExit(1)
    print("Compaction boundary checks passed")


if __name__ == "__main__":
    asyncio.run(main())
