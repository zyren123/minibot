import type { ContextCompaction, ContextCompactionEvent } from "./types";

function parseCompaction(value: unknown): ContextCompaction | null {
  if (
    !value || typeof value !== "object" ||
    !("version" in value) || value.version !== 1 ||
    !("covered_through_message_id" in value) || typeof value.covered_through_message_id !== "string" ||
    !("first_retained_message_id" in value) ||
    (value.first_retained_message_id !== null && typeof value.first_retained_message_id !== "string") ||
    !("after_message_id" in value) || typeof value.after_message_id !== "string" ||
    !("trigger" in value) || (value.trigger !== "usage" && value.trigger !== "estimate") ||
    !("tokens_before" in value) || typeof value.tokens_before !== "number" ||
    !Number.isSafeInteger(value.tokens_before) || value.tokens_before < 0 ||
    !("tokens_after" in value) || typeof value.tokens_after !== "number" ||
    !Number.isSafeInteger(value.tokens_after) || value.tokens_after < 0
  ) return null;

  return {
    version: value.version,
    covered_through_message_id: value.covered_through_message_id,
    first_retained_message_id: value.first_retained_message_id,
    after_message_id: value.after_message_id,
    trigger: value.trigger,
    tokens_before: value.tokens_before,
    tokens_after: value.tokens_after,
  };
}

export function parseContextCompactionEvent(value: unknown): ContextCompactionEvent | "invalid" | null {
  if (!value || typeof value !== "object" || !("type" in value) || value.type !== "context_compaction") return null;
  const compaction = "compaction" in value ? parseCompaction(value.compaction) : null;
  if (
    !compaction ||
    !("message_id" in value) || typeof value.message_id !== "string" || !value.message_id ||
    !("content" in value) || typeof value.content !== "string"
  ) return "invalid";

  return {
    type: value.type,
    session_id: "session_id" in value && typeof value.session_id === "string" ? value.session_id : undefined,
    message_id: value.message_id,
    content: value.content,
    compaction,
    context_usage: { total_tokens: compaction.tokens_after },
  };
}
