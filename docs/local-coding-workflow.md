# Replay a local coding run

The replay fixes the compaction boundary in Minibot at commit
`b978a32c07826c5516d80d4da386ae9b00f139b5`. It uses the HTTP API, two real
process exits, one SQLite journal, and a scripted OpenAI-compatible transport.

1. Install the project dependencies with `uv sync`.
2. From the repository root, run `uv run python scripts/replay_local_coding.py`.
3. Open `run.json` in the printed evidence directory. It contains the run ID,
   both interruptions, the final Git diff, and both test results. The same
   command exits 1 on the base checkout and 0 after the edit.
4. To inspect the completed run in WebUI, build the frontend with
   `npm --prefix webui run build`, then run
   `uv run bash scripts/sync_webui_static.sh`. Start the replay server with
   `uv run python scripts/replay_local_coding.py --serve <evidence-directory>`.
   Open the URL printed by the replay. The **Changes** tab shows the base and
   command results. Select a changed file to open the Git diff viewer. On
   desktop, switch between **Split** and **Unified**. Use the hunk arrows to
   review separated changes. Expand **Run details** for the run ID,
   its last completed tool, and the interruption history.

To walk through recovery, add `--stop-at interrupted` to step 2. Opening the
printed chat automatically reattaches to the same run. The replay server then
exits after applying the edit and before recording its outcome. Restart it with
the same `--serve` command. In chat, verify the file shown in the prompt, record
the observed result, and answer the subsequent Ask User question in chat. You can
start directly at the verification prompt with `--stop-at recovery`.

The replay also saves the OpenAI request bodies in `provider.jsonl`, the
pre-verification API response in `before-resolution.json`, and the journal in
`home/runs/journal.sqlite3`. It creates an independent detached checkout. The
source checkout keeps its clean index and working tree. After completion, the
replay makes a further edit in the disposable copy and checks that the saved diff
stays the same.

## Use a dedicated checkout

For your own coding run, start the WebUI server at the root of a clean Git
checkout reserved for the run. Keep `MINIBOT_HOME` outside that checkout. Add
the following settings to that home's `config/default.yaml`.

```yaml
durable_execution: true
coding_workflow: true
```

Send your task in the default Bot's chat. Minibot pins the checkout's current
commit on run creation and saves the final diff under the run ID. Keep other
editors and processes from writing to the dedicated checkout until the run ends.
You provide the checkout. The server uses the explicitly configured durability
setting.

When a chat reconnects, Minibot attaches to an eligible interrupted run. An
explicit **Stop** or a budget limit holds the run for a deliberate resume through
the SDK. If a tool may already have changed the checkout, verify its effects
before recording an outcome. Ask User questions continue to use the chat form.

Root `AGENTS.md` rules go into the normal model requests. File tools load the
rules on the paths in their latest batch, and a write waits until the model has
seen that directory's rules. For shell work in a subdirectory, start by
inspecting it with `list_dir` or `read_file`. Original messages remain in the
session JSONL when a valid summary advances the model's history boundary.
