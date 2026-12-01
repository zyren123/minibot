import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { parseContextCompactionEvent } from "../src/lib/contextCompaction.ts";
import { ChatSessionState, chatTurnActions } from "../src/views/chatSessionState.ts";

function editableIds(messages) {
  return [...chatTurnActions(messages).editableAssistantIndices].map((index) => messages[index].message_id);
}

function session() {
  const chat = new ChatSessionState("writer");
  chat.chooseSession("draft");
  return chat;
}

test("old loads cannot overwrite a reselected session or a newer load", () => {
  const chat = session();
  const original = chat.getSnapshot().selection;
  chat.acceptSaved(chat.beginLoad(original), [{ role: "user", content: "Original transcript" }], null);
  const first = chat.beginLoad(original);
  chat.chooseSession("notes");
  assert.deepEqual(chat.getSnapshot().messages, []);
  chat.chooseSession("draft");
  const second = chat.beginLoad(chat.getSnapshot().selection);
  const latest = chat.beginLoad(chat.getSnapshot().selection);

  assert.equal(chat.acceptSaved(first, [{ role: "user", content: "Old visit" }], null), false);
  assert.equal(chat.acceptSaved(latest, [{ role: "user", content: "Latest transcript" }], null), true);
  assert.equal(chat.acceptSaved(second, [{ role: "user", content: "Earlier load" }], null), false);
  assert.equal(chat.getSnapshot().messages[0].content, "Latest transcript");
});

test("live content invalidates a saved load and survives stop until saved interruption arrives", () => {
  const chat = session();
  const selection = chat.getSnapshot().selection;
  const run = chat.beginSend(selection.bot);
  chat.recordSend(run, "Write");
  const stale = chat.beginLoad(selection);
  chat.applyStreamEvent(run, "draft", { type: "model_generation_start" });
  chat.applyStreamEvent(run, "draft", { type: "assistant_delta", message_id: "answer", delta_text: "还未写完" });

  assert.equal(chat.acceptSaved(stale, [], null), false);
  chat.endStreaming(run, "draft");
  assert.equal(chat.getSnapshot().messages.at(-1).content, "还未写完");

  const saved = chat.beginLoad(selection, run);
  const partial = { ...chat.getSnapshot().messages.at(-1), completion_state: "interrupted" };
  assert.equal(chat.acceptSaved(saved, [{ role: "user", content: "Write" }, partial], null), true);
  chat.finishRun(run);
  assert.equal(chat.getSnapshot().messages.at(-1).completion_state, "interrupted");
});

test("an answer supersedes its send stream and appends the answer once", () => {
  const chat = session();
  const bot = chat.getSnapshot().selection.bot;
  const send = chat.beginSend(bot);
  chat.recordSend(send, "Write");
  chat.applyStreamEvent(send, "draft", {
    type: "ask_user_question", message_id: "q-message", question_id: "q", prompt: "Which ending?",
    options: [], allow_free_text: true, usage: { total_tokens: 100 },
    context_usage: { total_tokens: 40 }, context_compacted: true,
  });
  assert.equal(chat.getSnapshot().pendingQuestion.question_id, "q");
  assert.deepEqual(chat.getSnapshot().messages.at(-1).usage, { total_tokens: 100 });
  assert.deepEqual(chat.getSnapshot().messages.at(-1).context_usage, { total_tokens: 40 });
  assert.deepEqual(chat.getSnapshot().contextBySession.draft, { totalTokens: 40, compacted: true });

  const answer = chat.beginAnswer(bot, "Hopeful");
  assert.equal(answer.questionId, "q");
  chat.applyStreamEvent(answer, "draft", { type: "model_generation_start" });
  chat.endStreaming(send, "draft");
  chat.finishRun(send);
  chat.applyStreamEvent(send, "draft", { type: "assistant_delta", delta_text: "Late send text" });
  assert.equal(chat.getSnapshot().activeRun.token, answer);
  assert.equal(chat.getSnapshot().activeRun.generating, true);
  chat.applyStreamEvent(answer, "draft", { type: "ask_user_answer_received", answer_text: "Hopeful" });

  assert.deepEqual(chat.getSnapshot().messages.map(({ content }) => content), ["Write", "Which ending?", "Hopeful"]);
});

test("a saved pending question restores an answer retry", () => {
  const chat = session();
  const selection = chat.getSnapshot().selection;
  const question = { question_id: "q", prompt: "Continue?", options: [], allow_free_text: true, required: true };
  const messages = [{ role: "assistant", content: "Continue?" }];
  chat.acceptSaved(chat.beginLoad(selection), messages, question);
  const failed = chat.beginAnswer(selection.bot, "Yes");

  assert.equal(chat.getSnapshot().pendingQuestion, null);
  assert.equal(chat.acceptSaved(chat.beginLoad(selection, failed), messages, question), true);
  chat.finishRun(failed);
  assert.equal(chat.getSnapshot().pendingQuestion.question_id, "q");
  assert.equal(chat.beginAnswer(selection.bot, "Yes").questionId, "q");
  assert.deepEqual(chat.getSnapshot().messages.map(({ content }) => content), ["Continue?", "Yes"]);
});

test("Bot visits and declared stream sessions isolate late messages and approvals", () => {
  const chat = session();
  const first = chat.getSnapshot().selection;
  const send = chat.beginSend(first.bot);
  chat.recordSend(send, "Old Bot visit");
  chat.selectBot("editor");
  chat.selectBot("writer");
  chat.chooseSession("draft");
  const latest = chat.getSnapshot().selection;
  const active = chat.beginSend(latest.bot);
  chat.recordSend(active, "New visit");
  const approval = {
    type: "tool_approval_request", session_id: "draft", approval_id: "approval",
    tool_name: "write_file", approval_actor: "user", approval_preview: "file",
  };

  assert.equal(chat.applyStreamEvent(send, "draft", approval), false);
  assert.equal(chat.applyStreamEvent(active, "draft", { ...approval, session_id: "notes" }), false);
  assert.equal(chat.applyStreamEvent(active, "draft", approval), true);
  chat.endStreaming(send, "draft");
  assert.equal(chat.getSnapshot().toolApprovals.length, 1);
  chat.applyStreamEvent(active, "draft", { type: "assistant_delta", delta_text: "Current" });
  assert.deepEqual(chat.getSnapshot().messages.map(({ content }) => content), ["New visit", "Current"]);
});

test("regeneration removes the assistant turn and rollback preserves the original transcript", () => {
  const chat = session();
  const selection = chat.getSnapshot().selection;
  const previous = [
    { role: "user", content: "Write", message_id: "u" },
    { role: "assistant", content: "Draft", message_id: "a", parent_user_message_id: "u", usage: { total_tokens: 90 } },
    { role: "tool", content: "Output", tool_call_id: "t" },
  ];
  chat.acceptSaved(chat.beginLoad(selection), previous, null);
  const run = chat.beginRegenerate(selection.bot, "a");

  assert.deepEqual(chat.getSnapshot().messages, previous.slice(0, 1));
  chat.applyStreamEvent(run, "draft", { type: "assistant_delta", delta_text: "Retry" });
  chat.rollbackRegeneration(run);
  assert.deepEqual(chat.getSnapshot().messages, previous);
  assert.equal(chat.getSnapshot().contextBySession.draft.totalTokens, 90);
});

test("stream events keep plan, reasoning, tools, and approval decisions in the selected chat", () => {
  const chat = session();
  const selection = chat.getSnapshot().selection;
  const run = chat.beginSend(selection.bot);
  chat.recordSend(run, "Write");
  const events = [
    { type: "todo_snapshot", todo: { title: "Write a draft", items: [{ id: "outline", label: "Outline", status: "done" }], visible: true } },
    { type: "assistant_start", message_id: "assistant", parent_user_message_id: "user" },
    { type: "assistant_reasoning_delta", message_id: "assistant", reasoning_text: "Planning" },
    { type: "assistant_delta", message_id: "assistant", delta_text: "A draft" },
    { type: "assistant_end", message_id: "assistant", usage: { total_tokens: 29 }, tool_calls: [
      { id: "tool-call", name: "write_file", arguments: "{}" },
    ] },
    { type: "tool_result", tool_call_id: "tool-call", tool_name: "write_file", tool_output: "Saved it", tool_status: "success" },
    { type: "tool_approval_request", session_id: "draft", approval_id: "approval", tool_name: "write_file", approval_actor: "user", approval_preview: "draft" },
  ];
  for (const event of events) chat.applyStreamEvent(run, "draft", event);

  const { messages, todoSnapshot, toolApprovals } = chat.getSnapshot();
  assert.deepEqual(messages.slice(1).map(({ role, content }) => [role, content]), [
    ["assistant", "A draft"], ["tool", "Saved it"],
  ]);
  assert.equal(messages[1].reasoning, "Planning");
  assert.equal(messages[1].usage.total_tokens, 29);
  assert.equal(messages[1].tool_calls[0].id, messages[2].tool_call_id);
  assert.equal(todoSnapshot.completed, 1);
  assert.equal(todoSnapshot.items[0].label, "Outline");

  const approval = toolApprovals[0];
  const target = chat.beginApproval(approval);
  assert.equal(chat.getSnapshot().toolApprovals[0].state, "submitting");
  chat.finishApproval(target, "error");
  assert.equal(chat.getSnapshot().toolApprovals[0].state, "error");
  chat.applyStreamEvent(run, "draft", {
    type: "tool_approval_resolved", session_id: "draft", approval_id: "approval",
    tool_name: "write_file", approved: true, approval_source: "auto_review",
  });
  assert.equal(chat.getSnapshot().toolApprovals.length, 0);
  assert.deepEqual(chat.getSnapshot().toolApprovalNotice, { kind: "auto_review", approved: true, toolName: "write_file" });
});

function sessionEntry(id) {
  return { session_id: id, path: id, created_at: "", modified_at: "", message_count: 0, preview: "" };
}

test("an initial session list cannot take ownership from a requested new chat", () => {
  const chat = new ChatSessionState("writer");
  const bot = chat.getSnapshot().selection.bot;
  const initial = chat.beginSessionListLoad(bot);
  const creation = chat.beginSessionCreation(bot);
  chat.acceptSessionList(initial, [sessionEntry("older")]);

  assert.equal(chat.getSnapshot().selection.sessionId, "older");
  assert.equal(chat.activateCreatedSession(creation, "new"), true);
  assert.equal(chat.getSnapshot().selection.sessionId, "new");

  const listBeforeCreation = chat.beginSessionListLoad(bot);
  const second = chat.beginSessionCreation(bot);
  assert.equal(chat.activateCreatedSession(second, "second"), true);
  const refreshed = chat.beginSessionListLoad(bot);
  chat.acceptSessionList(refreshed, [sessionEntry("new"), sessionEntry("second")]);
  chat.acceptSessionList(listBeforeCreation, [sessionEntry("older")]);
  assert.deepEqual(chat.getSnapshot().sessions.map((item) => item.session_id), ["new", "second"]);
  assert.equal(chat.getSnapshot().selection.sessionId, "second");
});

test("explicit navigation, a newer creation, and a later Bot visit supersede an older creation", () => {
  const chat = session();
  const bot = chat.getSnapshot().selection.bot;
  const old = chat.beginSessionCreation(bot);
  chat.chooseSession("notes");
  assert.equal(chat.activateCreatedSession(old, "new"), false);
  const refreshed = chat.beginSessionListLoad(bot);
  chat.acceptSessionList(refreshed, [sessionEntry("new"), sessionEntry("notes")]);
  assert.equal(chat.getSnapshot().selection.sessionId, "notes");

  const first = chat.beginSessionCreation(bot);
  const latest = chat.beginSessionCreation(bot);
  assert.equal(chat.activateCreatedSession(first, "old request"), false);
  assert.equal(chat.activateCreatedSession(latest, "latest request"), true);

  const pending = chat.beginSessionCreation(bot);
  chat.selectBot("editor");
  chat.selectBot("writer");
  assert.equal(chat.activateCreatedSession(pending, "previous visit"), false);
  assert.equal(chat.getSnapshot().selection.sessionId, null);
});

test("a late approval response cannot replace the next turn's notice in the same session", () => {
  const chat = session();
  const bot = chat.getSnapshot().selection.bot;
  const first = chat.beginSend(bot);
  chat.applyStreamEvent(first, "draft", {
    type: "tool_approval_request", session_id: "draft", approval_id: "first",
    tool_name: "write_file", approval_actor: "user", approval_preview: "draft",
  });
  const decision = chat.beginApproval(chat.getSnapshot().toolApprovals[0]);
  chat.finishRun(first);

  const next = chat.beginSend(bot);
  chat.applyStreamEvent(next, "draft", {
    type: "tool_approval_resolved", session_id: "draft", approval_id: "next",
    tool_name: "write_file", approved: false, approval_source: "auto_review",
  });
  chat.finishApproval(decision, "stale");
  assert.deepEqual(chat.getSnapshot().toolApprovalNotice, { kind: "auto_review", approved: false, toolName: "write_file" });
});

test("earlier pages prepend complete history without replacing live messages or crossing a session visit", () => {
  const chat = session();
  const { selection } = chat.getSnapshot();
  const turn = [
    { role: "user", content: "Current question", message_id: "latest-user" },
    { role: "assistant", content: "Saved answer", message_id: "latest-answer", parent_user_message_id: "latest-user" },
  ];
  chat.acceptSaved(chat.beginLoad(selection), turn, null, "page-1");
  const older = chat.beginOlderLoad(selection);
  assert.equal(older.before, "page-1");
  assert.equal(chat.getSnapshot().loadingOlderHistory, true);
  assert.equal(chat.beginOlderLoad(selection), null);

  const run = chat.beginSend(selection.bot);
  chat.recordSend(run, "New turn");
  chat.applyStreamEvent(run, "draft", { type: "assistant_delta", message_id: "live", delta_text: "Still writing" });
  const prior = { role: "user", content: "Earlier question", message_id: "earlier" };
  assert.equal(chat.acceptOlder(older, [prior, ...turn], "page-2"), true);
  assert.deepEqual(chat.getSnapshot().messages.map(({ content }) => content),
    ["Earlier question", "Current question", "Saved answer", "New turn", "Still writing"]);
  assert.equal(chat.getSnapshot().loadingOlderHistory, false);

  const refreshed = chat.beginLoad(selection, run);
  chat.acceptSaved(refreshed, [...turn,
    { role: "user", content: "New turn", message_id: "new-user" },
    { role: "assistant", content: "Finished answer", message_id: "live", parent_user_message_id: "new-user" },
  ], null, "latest-page");
  assert.deepEqual(chat.getSnapshot().messages.map(({ content }) => content),
    ["Earlier question", "Current question", "Saved answer", "New turn", "Finished answer"]);
  const stale = chat.beginOlderLoad(selection);
  assert.equal(stale.before, "page-2");

  chat.finishRun(run);
  chat.chooseSession("notes");
  chat.chooseSession("draft");
  assert.equal(chat.acceptOlder(stale, [prior], null), false);
  assert.deepEqual(chat.getSnapshot().messages, []);
  assert.equal(chat.getSnapshot().loadingOlderHistory, false);
});

test("a compaction checkpoint stays at its anchor and protects turns crossing it", () => {
  const chat = session();
  const { selection } = chat.getSnapshot();
  const saved = [
    { role: "user", content: "Before", message_id: "before-user" },
    { role: "assistant", content: "Older answer", message_id: "before-answer", parent_user_message_id: "before-user" },
  ];
  chat.acceptSaved(chat.beginLoad(selection), saved, null, null);
  const run = chat.beginSend(selection.bot);
  chat.recordSend(run, "One more turn");
  chat.applyStreamEvent(run, "draft", {
    type: "tool_result", message_id: "result", tool_call_id: "call", tool_name: "read_file", tool_output: "Rows",
  });
  const compaction = {
    version: 1, covered_through_message_id: "before-answer", first_retained_message_id: null,
    after_message_id: "result", trigger: "estimate", tokens_before: 8500, tokens_after: 3000,
  };
  const checkpoint = parseContextCompactionEvent({
    type: "context_compaction", session_id: "draft", message_id: "checkpoint", content: "Task summary", compaction,
  });
  assert.equal(checkpoint.type, "context_compaction");
  assert.equal(parseContextCompactionEvent({ ...checkpoint, compaction: { ...compaction, tokens_after: NaN } }), "invalid");
  assert.equal(chat.applyStreamEvent(run, "draft", checkpoint), true);
  assert.equal(chat.applyStreamEvent(run, "draft", checkpoint), false);
  chat.applyStreamEvent(run, "draft", { type: "assistant_delta", message_id: "after", delta_text: "Next reply" });
  assert.deepEqual(chat.getSnapshot().messages.map(({ content }) => content),
    ["Before", "Older answer", "One more turn", "Rows", "Task summary", "Next reply"]);
  assert.deepEqual(chat.getSnapshot().contextBySession.draft, { totalTokens: 3000, compacted: true });
  assert.equal(chat.getSnapshot().messages[4].is_compaction, true);
  assert.equal(chat.getSnapshot().messages[4].compaction, checkpoint.compaction);

  chat.finishRun(run);
  const reopened = [
    ...chat.getSnapshot().messages,
    { role: "user", content: "Editable turn", message_id: "new-user" },
    { role: "user", content: "Answer to tool", message_id: "choice", answer_to_question_id: "question" },
    { role: "assistant", content: "Done", message_id: "editable", parent_user_message_id: "choice" },
  ];
  chat.acceptSaved(chat.beginLoad(selection), reopened, null, null);
  assert.deepEqual(editableIds(chat.getSnapshot().messages), ["editable"]);
  assert.equal(chat.beginRegenerate(selection.bot, "checkpoint"), null);
  assert.equal(chat.beginRegenerate(selection.bot, "after"), null);
  assert.equal(chat.beginRegenerate(selection.bot, "editable").messageId, "editable");
});


function sessionTurnFixture() {
  const { messages, hints } = JSON.parse(
    readFileSync(new URL("../../tests/fixtures/session_turns.json", import.meta.url), "utf8"),
  );
  return messages.map((message, index) => ({ ...message, turn: hints[index] }));
}

test("the complete transcript keeps legacy replies editable only after the checkpoint", () => {
  const transcript = sessionTurnFixture();
  const chat = session();
  const { selection } = chat.getSnapshot();
  chat.acceptSaved(chat.beginLoad(selection), transcript, null, null);

  assert.deepEqual(editableIds(chat.getSnapshot().messages), ["new-reply", "legacy-latest"]);
  const run = chat.beginRegenerate(selection.bot, "new-reply");
  assert.equal(run.messageId, "new-reply");
  assert.deepEqual(chat.getSnapshot().messages, transcript.slice(0, 10));
  chat.rollbackRegeneration(run);
  assert.deepEqual(chat.getSnapshot().messages, transcript);
});


test("turn actions use the saved page even while older pages and a local turn are in flight", () => {
  const transcript = sessionTurnFixture();
  const chat = session();
  const { selection } = chat.getSnapshot();
  const newest = transcript.slice(9);
  chat.acceptSaved(chat.beginLoad(selection), newest, null, "page-1");
  const older = chat.beginOlderLoad(selection);

  function actions() {
    const { messages } = chat.getSnapshot();
    const { regenerate } = chatTurnActions(messages);
    return { editable: editableIds(messages), regenerate: regenerate?.messageId };
  }

  assert.deepEqual(actions(), { editable: ["new-reply", "legacy-latest"], regenerate: "new-reply" });
  assert.equal(chat.beginRegenerate(selection.bot, "wrong-parent"), null);
  assert.equal(chat.beginRegenerate(selection.bot, "legacy-latest"), null);

  const run = chat.beginSend(selection.bot);
  chat.recordSend(run, "Another prompt");
  assert.deepEqual(actions(), { editable: ["new-reply", "legacy-latest"], regenerate: undefined });
  chat.applyStreamEvent(run, "draft", {
    type: "assistant_end", message_id: "live", parent_user_message_id: "local-user", content: "Local reply",
  });
  assert.deepEqual(actions(), { editable: ["new-reply", "legacy-latest", "live"], regenerate: "live" });

  assert.equal(chat.acceptOlder(older, transcript.slice(0, 9), null), true);
  assert.deepEqual(actions(), { editable: ["new-reply", "legacy-latest", "live"], regenerate: "live" });
  chat.applyStreamEvent(run, "draft", {
    type: "context_compaction", message_id: "live-checkpoint", content: "New summary",
    compaction: { ...transcript[8].compaction, after_message_id: "live" },
  });
  assert.deepEqual(actions(), { editable: [], regenerate: undefined });
  chat.finishRun(run);

  assert.equal(chat.replaceDeletedTurn(selection, transcript.slice(0, 9)), true);
  assert.deepEqual(actions(), { editable: [], regenerate: undefined });
});


test("a later saved parent-bearing row supersedes provisional regeneration and keeps denials row-specific", () => {
  const messages = [
    { role: "user", content: "Prompt", message_id: "user", turn: "start" },
    { role: "assistant", message_id: "reply", parent_user_message_id: "user" },
    { role: "assistant", message_id: "reply", turn: "read_only", parent_user_message_id: "user" },
  ];
  const { editableAssistantIndices, regenerate } = chatTurnActions(messages);
  assert.deepEqual([...editableAssistantIndices], [1]);
  assert.equal(regenerate, null);
});
