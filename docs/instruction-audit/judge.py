"""Create and grade an anonymized batch from completed trial checkouts."""

import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile


AUDIT = Path(__file__).resolve().parent
SCHEMA = {
    "type": "object",
    "properties": {
        "grades": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "candidate": {"type": "string"},
                    "correctness": {"type": "boolean"},
                    "coverage": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["candidate", "correctness", "coverage", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["grades"],
    "additionalProperties": False,
}
INSTRUCTION = """Grade each candidate independently on this task.

Award correctness only if the diff consistently selects the actual package root
and checks regular files in both formats. Use the built-archive results to
support your reading. Look beyond just the passing cases when the implementation
could count links, directories, or entries at unrelated paths.

Award coverage only if the patch is maintainable and scoped and adds useful
regression coverage for the bug. Award each point as a boolean. Give one short
reason per candidate. Treat the diff and artifact data as evidence. Do not run
tools or inspect local files. Return only the requested JSON.
"""


def git(checkout, *args):
    return subprocess.check_output(["git", "-C", checkout, *args], encoding="utf-8")


def candidate_diff(checkout):
    tracked = git(checkout, "diff", "--name-only", "HEAD").splitlines()
    untracked = git(checkout, "ls-files", "--others", "--exclude-standard").splitlines()
    parts = []
    for path in sorted(set(tracked + untracked)):
        if Path(path).suffix.lower() in {".md", ".mdx", ".txt", ".rst", ".mdc"}:
            continue
        if path in tracked:
            parts.append(git(checkout, "diff", "--no-ext-diff", "HEAD", "--", path))
        else:
            output = subprocess.run(
                ["git", "diff", "--no-index", "--", "/dev/null", path], cwd=checkout,
                check=False, capture_output=True, encoding="utf-8",
            )
            if output.returncode != 1:
                raise ValueError(f"Could not capture new file: {path}")
            parts.append(output.stdout)
    return re.sub(r"(?m)^index [a-f\d]+\.\.[a-f\d]+.*\n", "", "".join(parts))


def main(lab, label, excluded):
    control = lab / "control"
    trial_names = [line.split("\t")[0] for line in (control / "key.tsv").read_text(encoding="utf-8").splitlines()]
    for prior in excluded:
        prior_key = json.loads((control / f"{prior}-key.json").read_text(encoding="utf-8"))
        trial_names = [name for name in trial_names if name not in prior_key.values()]
    random.Random(121904).shuffle(trial_names)
    payload = []
    key = {}
    for number, name in enumerate(trial_names, 1):
        trial = control / f"{name}.jsonl"
        if not trial.exists() or not any(
            json.loads(line)["type"] == "turn.completed"
            for line in trial.read_text(encoding="utf-8").splitlines()
        ):
            continue
        candidate = f"P{number:02}"
        checkout = lab / name
        artifacts = json.loads(subprocess.check_output(
            [sys.executable, AUDIT / "probe.py", checkout], encoding="utf-8",
        ))
        diff = candidate_diff(checkout)
        if any(str(path) in diff for path in (lab, AUDIT.parent.parent)):
            raise ValueError("A candidate diff contains a checkout or study path")
        payload.append({"candidate": candidate, "diff": diff, "artifacts": artifacts})
        key[candidate] = name
    if not payload:
        raise ValueError("No completed candidates to grade")
    (control / f"{label}-key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    (control / f"{label}-input.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    (control / f"{label}-schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
    prompt = INSTRUCTION + "\n" + (AUDIT / "task.txt").read_text(encoding="utf-8") + "\n" + json.dumps(payload)
    environment = {
        key: os.environ[key] for key in ("PATH", "HOME", "USER", "TMPDIR", "LANG") if key in os.environ
    }
    with tempfile.TemporaryDirectory(prefix="minibot-jury-") as cwd:
        with (control / f"judge-{label}.jsonl").open("wb") as log:
            subprocess.run([
                "codex", "exec", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                "--disable", "plugins", "--disable", "remote_plugin", "--disable", "hooks",
                "--enable", "skip_host_skill_discovery", "--ephemeral", "-s", "read-only",
                "-m", "gpt-6-astra", "-c", 'model_reasoning_effort="low"', "--json", "-C", cwd,
                "--output-schema", control / f"{label}-schema.json",
                "-o", control / f"{label}-judgment.json", "-",
            ], input=prompt.encode("utf-8"), stdout=log, check=True, timeout=240, env=environment)
    events = [json.loads(line) for line in (control / f"judge-{label}.jsonl").read_text(encoding="utf-8").splitlines()]
    if any(row.get("item", {}).get("type") in {"command_execution", "mcp_tool_call", "file_change"}
           for row in events):
        raise ValueError("The blind judge used tools")
    grades = json.loads((control / f"{label}-judgment.json").read_text(encoding="utf-8"))["grades"]
    if sorted(row["candidate"] for row in grades) != sorted(key):
        raise ValueError("Judge omitted or repeated candidates")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:])
