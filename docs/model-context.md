# Request context limits

MiniBot checks each model request before dispatch. It estimates the input from
the system prompt, messages, and tool definitions. The same check applies to
streaming requests, non-streaming requests, and built-in `Task` subagents.

## Configure the limits

Set `max_context_tokens`, `max_tool_output_chars`, and `max_tokens` under
`llm` in the app home's `config/default.yaml`, or pass them to `LLMConfig`
in the SDK.

Set `max_context_tokens` to the model's total input and output window.
`max_tokens` sets the preferred completion cap for the main Agent and built-in
`Task` subagents. The token estimate is approximate. A provider can count the
same request differently.

## How MiniBot fits a request

The `max_tool_output_chars` limit applies to each tool result in a model
request. It must be at least 32 characters. By default, MiniBot stores large
results as [session artifacts](context-offloading.md) and puts a reference and
short preview in the tool result. The request builder clips oversized results
from legacy history or when artifact offloading is disabled. The clip includes
the truncation marker and leaves the saved history intact.

MiniBot reserves space up to the configured completion cap and remaining
[run output budget](runtime-budget.md). If the request needs more space, it
omits older turns from the model request. It retains the newest user turn,
including ask-user replies and tool calls with their results. It keeps explicit
system and developer messages and the active versioned compaction summary. The
saved conversation keeps the omitted messages.

If the retained input cannot leave the preferred output room, MiniBot reduces
the completion cap. If the input leaves no room for a completion, MiniBot
reports `context_window_exceeded` before calling the provider.

Automatic compaction checks the estimated input and reported usage at safe
message boundaries. MiniBot reserves completion space and retains recent whole
turns within the remaining budget. It summarizes the older prefix. A successful
summary adds a checkpoint to the same transcript, where Chat can show it alongside
the original messages. An invalid summary leaves the previous checkpoint active.
