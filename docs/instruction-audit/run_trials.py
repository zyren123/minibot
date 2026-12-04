from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import random
import shutil
import subprocess as sp
import sys
import tempfile
import uuid

repo = Path(__file__).resolve().parents[2]
baseline = "e310ec5"
protocol = repo / "docs/instruction-audit"
retry = len(sys.argv) > 1
lab = Path(sys.argv[1]).resolve() if retry else Path(tempfile.mkdtemp(prefix="minibot-trials-", dir="/private/tmp"))
print(lab, flush=True)
def git(directory, *args, **kwargs):
    return sp.check_output(["git", "-C", directory, *args], **kwargs)
tracked = git(repo, "ls-tree", "-rz", "--name-only", baseline).decode().rstrip("\0").split("\0")
untracked = git(repo, "ls-files", "--others", "--exclude-standard", "-z", "docs").decode().rstrip("\0").split("\0")
extra = [p for p in untracked if p.endswith(".md") and not p.startswith("docs/instruction-audit/")]
files = {"CLAUDE.md", ".serena/memories/debug_llm_client_error.md", *extra}
files.update(p for p in tracked if p.endswith(".md") and (p.startswith(("docs/", "src/minibot/builtin_skills/"))) and p != "docs/README.en.md")
root = git(repo, "show", f"{baseline}:AGENTS.md").decode()
minimum = "# Repository instructions\n\nThe PyPI Trusted Publisher registration uses `.github/workflows/publish-pypi.yml`. Coordinate registration changes with the workflow path.\n"
sections = root.split("\n## ")
domain = minimum + "".join("\n## " + s for s in sections[1:] if s.startswith(("Chat Message Notes", "Reliable WebUI Sync Procedure", "Cross-Platform Text I/O Rules")))
sequence = list("AAABBBCCC")
random.Random(20261204).shuffle(sequence)
control = lab / "control"
control.mkdir(mode=0o700, exist_ok=True)
original = (control / "key.tsv").read_text(encoding="utf-8").splitlines() if retry else []
selected = []
if retry:
    sequence = []
    for line in original:
        name, condition = line.split("\t")
        events = (control / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
        if any(json.loads(event)["type"] == "turn.completed" for event in events):
            selected.append((name, condition))
        else:
            sequence.append(condition)
    with (control / "prior-attempts.tsv").open("a", encoding="utf-8") as previous:
        previous.writelines(line + "\n" for line in original)
manifest = []
for arm in sequence:
    name = uuid.uuid4().hex[:12]
    checkout = lab / name
    checkout.mkdir()
    archive = sp.Popen(["git", "-C", repo, "archive", baseline], stdout=sp.PIPE)
    sp.run(["tar", "-xf", "-", "-C", checkout], stdin=archive.stdout, check=True)
    archive.stdout.close()
    assert archive.wait() == 0
    if arm == "A":
        for p in extra:
            shutil.copyfile(repo / p, checkout / p)
    else:
        for p in files:
            (checkout / p).unlink(missing_ok=True)
        (checkout / "AGENTS.md").write_text(domain if arm == "B" else minimum, encoding="utf-8")
    git(checkout, "init", "-q")
    git(checkout, "add", "--all")
    git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "Baseline")
    assert not git(checkout, "status", "--porcelain")
    manifest.append((name, arm))
(control / "key.tsv").write_text("".join(f"{n}\t{a}\n" for n,a in selected + manifest), encoding="utf-8")
environment = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "TMPDIR", "LANG") if key in os.environ}
isolation = (
    "Use repository files from this checkout for all implementation guidance. "
    "Treat host-provided skill catalog entries as unavailable for this task. "
    "Keep file access in this checkout, except for normal executables and installed dependencies. "
    "Do not inspect any host skill, global instruction file, other checkout, or session log.\n\n"
)
prompt = isolation + (protocol / "task.txt").read_text(encoding="utf-8")
config = ["--ignore-user-config", "--ignore-rules", "--disable", "plugins", "--disable", "remote_plugin", "--disable", "hooks", "--enable", "skip_host_skill_discovery", "-c", 'model_reasoning_effort="low"']
def run(entry):
    name, _ = entry
    checkout = lab / name
    args = ["codex", "exec", *config, "-m", "gpt-6.1-sol", "-s", "workspace-write", "--json", "-C", checkout, prompt]
    with (control / f"{name}.jsonl").open("wb") as out, (control / f"{name}.err").open("wb") as err:
        proc = sp.Popen(args, stdin=sp.DEVNULL, stdout=out, stderr=err, start_new_session=True, env=environment)
        try:
            status = proc.wait(timeout=300 if retry else 260)
        except sp.TimeoutExpired:
            import signal
            os.killpg(proc.pid, signal.SIGTERM)
            status = -1
    print(f"{name} {status}", flush=True)
with ThreadPoolExecutor(max_workers=4 if retry else 9) as pool:
    list(pool.map(run, manifest))
