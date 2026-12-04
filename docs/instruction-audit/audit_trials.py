"""Report injection and commands for the trial transcript review."""

import json
from pathlib import Path
import subprocess
import sys


def json_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def main(lab, session_dir):
    for path in sorted((lab / "control").glob("*.jsonl")):
        if path.stem.startswith("judge-"):
            continue
        events = json_lines(path)
        if not events:
            continue
        thread = events[0]["thread_id"]
        match, = session_dir.rglob(f"*-{thread}.jsonl")
        rollout = json_lines(match)
        checkout = lab / path.stem
        root = subprocess.check_output(
            ["git", "-C", checkout, "show", "HEAD:AGENTS.md"], encoding="utf-8",
        ).strip()
        task = (Path(__file__).parent / "task.txt").read_text(encoding="utf-8").strip()
        injected = []
        developer = []
        for row in rollout:
            message = row["payload"]
            if row["type"] != "response_item" or message.get("type") != "message":
                continue
            contents = [part.get("text", "") for part in message.get("content", [])]
            if message.get("role") == "user":
                injected.extend(contents)
            if message.get("role") == "developer":
                developer.extend(contents)
        usage = next((row["usage"] for row in events if row["type"] == "turn.completed"), None)
        first_input = next((
            row["payload"]["info"]["last_token_usage"]["input_tokens"]
            for row in rollout if row["type"] == "event_msg"
            and row["payload"].get("type") == "token_count" and row["payload"].get("info")
        ), None)
        assert any(task in item for item in injected)
        print(json.dumps({
            "trial": path.stem,
            "root_injected": any(root in message for message in injected),
            "root_bytes": len(root.encode("utf-8")) + 1,
            "host_skill_catalog": any("diagnosing-bugs/SKILL.md" in message for message in developer),
            "first_input_tokens": first_input,
            "usage": usage,
            "commands": [
                {"command": item["command"], "status": item["status"],
                 "output_characters": len(item.get("aggregated_output", ""))}
                for row in events if row["type"] == "item.completed"
                and (item := row.get("item", {})).get("type") == "command_execution"
            ],
        }))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
