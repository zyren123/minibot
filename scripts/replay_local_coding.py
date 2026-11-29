"""Replay one coding run through MiniBot's HTTP API and its real SQLite journal."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import mkdtemp

import httpx
from openai import AsyncOpenAI

REPO = Path(__file__).resolve().parents[1]
BASE = "b978a32c07826c5516d80d4da386ae9b00f139b5"
AGENT = "src/minibot/agent.py"
BEFORE = '                        summary = compaction_reply.content or "Failed to summarize context."'
AFTER = (
    '                        summary = compaction_reply.content.strip()\n'
    '                        if not summary or compaction_reply.finish_reason != "stop" or compaction_reply.tool_calls:\n'
    '                            raise ValueError("The model did not return a complete compaction summary.")'
)
SESSIONS = "/api/bots/default/sessions"
COMMAND = shlex.join([
    "env", "PYTHONPATH=src", sys.executable, "-B", str(REPO / "scripts/check_compaction_boundary.py"),
])


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, encoding="utf-8")


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def paths(root):
    session = (root / "session-id").read_text(encoding="utf-8")
    return session, f"{SESSIONS}/{session}/runs"


def call(id_, name, **arguments):
    return {
        "id": id_, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def scripted_application(root, phase):
    os.environ["MINIBOT_HOME"] = str(root / "home")
    os.environ["OPENAI_API_KEY"] = "minibot-replay-local-key"
    from minibot.core.run_store import RunJournal
    from minibot.server.app import create_app
    from minibot.server.manager import AgentManager

    if phase in {"after-journal", "after-effect"}:
        finish = RunJournal.finish_step

        def fault(journal, step, result, **kwargs):
            if phase == "after-effect" and step.name == "edit_file":
                (root / "ready-for-review").touch()
                os._exit(72)
            finish(journal, step, result, **kwargs)
            if phase == "after-journal" and step.name == "bash":
                os._exit(71)

        RunJournal.finish_step = fault

    def provider(request):
        data = json.loads(request.content)
        with (root / "provider.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"phase": phase, "request": data}, ensure_ascii=False) + "\n")
        messages = data["messages"]
        tools = [item for item in messages if item.get("role") == "tool"]
        if not tools:
            message = call("baseline", "bash", command=COMMAND)
        elif [item["tool_call_id"] for item in tools] == ["baseline"]:
            message = call("fix", "edit_file", path=AGENT, old_text=BEFORE, new_text=AFTER)
        elif not any(item.get("content") == "Verified the review checkpoint" for item in messages):
            message = call("ask", "askuserquestion", prompt="Confirm the review checkpoint")
        elif not any(item["tool_call_id"] == "patched" for item in tools):
            message = call("patched", "bash", command=COMMAND)
        else:
            message = None

        reason = "tool_calls" if message else "stop"
        answer = {"role": "assistant", "content": "" if message else "The independent regression passed."}
        if message:
            answer["tool_calls"] = [message]
        if data.get("stream"):
            if message:
                message["index"] = 0
            chunk = {"choices": [{"index": 0, "delta": answer, "finish_reason": reason}]}
            body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": answer, "finish_reason": reason}]})

    get_bot = AgentManager.get_bot

    async def with_provider(manager, *args, **kwargs):
        bot = await get_bot(manager, *args, **kwargs)
        client = bot.agent.client
        if client.base_url != "http://scripted-provider/v1":
            client.base_url = "http://scripted-provider/v1"
            await client._async_client.close()
            client._async_client = AsyncOpenAI(
                api_key="replay", base_url=client.base_url,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
            )
        return bot

    AgentManager.get_bot = with_provider
    return create_app(workdir=root / "checkout")


def api(root, phase):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=scripted_application(root, phase)), base_url="http://minibot.local",
    )


async def worker(root, phase):
    async with api(root, phase) as client:
        if phase == "after-journal":
            session = (await client.post(SESSIONS)).raise_for_status().json()["session_id"]
            (root / "session-id").write_text(session, encoding="utf-8")
            response = await client.post(
                "/api/bots/default/stream",
                json={"session_id": session, "prompt": "Fix the invalid compaction boundary and verify the regression."},
            )
        else:
            _, endpoint = paths(root)
            run = (await client.get(endpoint)).raise_for_status().json()[0]
            assert run["resume_on_attach"]
            response = await client.post(f"{endpoint}/{run['run_id']}/resume?background=true")
        raise AssertionError(f"Missed the fault injection point: {response.text}")


async def complete(root):
    session, runs_path = paths(root)
    async with api(root, "complete") as client:
        async def get(path):
            return (await client.get(path)).raise_for_status().json()

        [run] = await get(runs_path)
        run_id = run["run_id"]
        endpoint = f"{runs_path}/{run_id}"
        before = await get(endpoint)
        assert before["status"] == "recovery_required" and not before["can_resume"]
        [baseline, ambiguous] = before["steps"]
        assert ambiguous["status"] == "recovery_required" and ambiguous["name"] == "edit_file"
        assert baseline["id"] == before["last_completed_step_id"]
        assert baseline["outcome"]["exit_code"] == 1
        assert "Compaction boundary advanced=True" in baseline["outcome"]["output"]
        assert [item["status"] for item in before["interruptions"]] == ["interrupted", "recovery_required"]
        assert before["git"]["snapshot"] == "working_copy"
        blocked = await client.post(f"{endpoint}/resume?background=true")
        assert blocked.status_code == 409, blocked.text
        assert git(root / "checkout", "diff", "--name-only", BASE, "--").splitlines() == [AGENT]
        assert (root / "checkout" / AGENT).read_text(encoding="utf-8").count(AFTER) == 1
        assert git(root / "source", "status", "--short") == ""
        write_json(root / "before-resolution.json", before)

        other = (await client.post(SESSIONS)).raise_for_status().json()["session_id"]
        assert (await client.get(f"{SESSIONS}/{other}/runs/{run_id}")).status_code == 404

        resolved = await client.post(f"{endpoint}/steps/{ambiguous['id']}/resolve", json={
            "output": f"Verified the patch in {AGENT}.", "is_error": False,
        })
        assert resolved.raise_for_status().json()["resolved"]
        assert (await get(endpoint))["resume_on_attach"]
        resumed = (await client.post(f"{endpoint}/resume?background=true")).raise_for_status()
        assert f'"run_id": "{run_id}"' in resumed.text and "ask_user_question" in resumed.text
        question_path = f"{SESSIONS}/{session}/pending-question"
        question = await get(question_path)
        assert question["prompt"] == "Confirm the review checkpoint"
        waiting = await get(endpoint)
        assert waiting["wait_reason"] == "user_question" and not waiting["resume_on_attach"]
        assert (await client.post(f"{endpoint}/resume?background=true")).status_code == 409
        answer = (await client.post(f"{SESSIONS}/{session}/answer/stream", json={
            "question_id": question["question_id"], "answer_text": "Verified the review checkpoint",
        })).raise_for_status()
        assert "The independent regression passed." in answer.text
        assert await get(question_path) is None

        final = await get(endpoint)
        assert final["status"] == "completed" and final["segment"] == 4
        assert final["git"]["base_commit"] == BASE and final["git"]["snapshot"] == "saved"
        [changed] = final["git"]["files"]
        [bad, good] = [step for step in final["steps"] if step["name"] == "bash"]
        assert bad["id"] == baseline["id"] and bad["outcome"] == baseline["outcome"]
        assert bad["command"] == good["command"] == COMMAND
        assert good["outcome"]["exit_code"] == 0, good["outcome"]
        assert "Compaction boundary checks passed" in good["outcome"]["output"]
        assert changed["path"] == AGENT and "@@" in changed["diff"]
        assert changed["diff"] == git(root / "checkout", "diff", BASE, "--", AGENT)
        assert git(root / "checkout", "diff", "--cached", "--name-only") == ""
        assert git(root / "source", "status", "--short") == ""
        # Change the disposable copy after completion to prove the run's saved diff stays fixed.
        file = root / "checkout" / AGENT
        content = file.read_text(encoding="utf-8")
        try:
            file.write_text(content + "\n# Modification outside the completed run.\n", encoding="utf-8")
            assert (await get(endpoint))["git"] == final["git"]
        finally:
            file.write_text(content, encoding="utf-8")

    received = [json.loads(line) for line in (root / "provider.jsonl").read_text(encoding="utf-8").splitlines()]
    assert all("### AGENTS.md" in item["request"]["messages"][0]["content"] for item in received)
    write_json(root / "run.json", final)
    return run_id


def prepare(root):
    git(REPO, "clone", "--quiet", "--no-hardlinks", str(REPO), str(root / "source"))
    git(root / "source", "worktree", "add", "--quiet", "--detach", str(root / "checkout"), BASE)
    assert git(root / "checkout", "rev-parse", "HEAD").strip() == BASE
    assert git(root / "checkout", "status", "--short") == ""
    config = root / "home" / "config"
    config.mkdir(parents=True)
    (config / "default.yaml").write_text(
        "durable_execution: true\ncoding_workflow: true\n"
        "memory:\n  enabled: false\nteams:\n  enabled: false\ncontext_offloading:\n  enabled: false\n",
        encoding="utf-8",
    )
    (config / "hooks.yaml").write_text("enabled: false\n", encoding="utf-8")
    (config / "mcp_servers.yaml").write_text("enabled: false\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New directory for Git worktrees, journal, and captured requests")
    parser.add_argument("--stop-at", choices=["interrupted", "recovery"], help="Leave the run for a browser walkthrough")
    parser.add_argument("--serve", type=Path, metavar="EXISTING_OUTPUT")
    parser.add_argument("--port", type=int, default=8769)
    parser.add_argument("--worker", choices=["after-journal", "after-effect"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        asyncio.run(worker(args.output, args.worker))
        return
    if args.serve:
        import uvicorn
        root = args.serve.resolve()
        phase = "after-effect" if not (root / "ready-for-review").exists() else "complete"
        uvicorn.run(scripted_application(root, phase), host="127.0.0.1", port=args.port)
        return
    if args.output:
        root = args.output.resolve()
        root.mkdir(parents=True)
    else:
        root = Path(mkdtemp(prefix="minibot-local-coding-"))
    print(f"Evidence directory: {root}", flush=True)
    prepare(root)
    for phase, expected in (("after-journal", 71), ("after-effect", 72)):
        result = subprocess.run(
            [sys.executable, __file__, "--worker", phase, "--output", str(root)],
            env={**os.environ, "PYTHONPATH": str(REPO / "src")},
        )
        assert result.returncode == expected, (phase, result.returncode)
        if args.stop_at == "interrupted":
            break
    if args.stop_at != "interrupted":
        (root / "ready-for-review").touch()
    if args.stop_at:
        # Inspect with a provider that does not inject another fault in the listing process.
        async def inspect():
            async with api(root, "inspect") as client:
                return (await client.get(paths(root)[1])).raise_for_status().json()[0]["run_id"]
        run_id = asyncio.run(inspect())
    else:
        run_id = asyncio.run(complete(root))
    session, _ = paths(root)
    print(f"Run ID: {run_id}")
    print(f"WebUI: http://127.0.0.1:{args.port}/?session={session}&run={run_id}")


if __name__ == "__main__":
    main()
