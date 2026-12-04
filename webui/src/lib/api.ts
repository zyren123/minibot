import type {
  AvailableModel,
  BotConfig,
  BotMeta,
  ChatStreamEvent,
  Config,
  DeletedMessageResult,
  DeletedModelsResult,
  DurableRunDetail,
  DurableRunSummary,
  MemoryWorkspaceConfig,
  MemoryWorkspaceDirectory,
  MemoryWorkspaceDocument,
  MemoryWorkspaceEntry,
  MemoryWorkspaceProvider,
  UpdateMemoryWorkspaceConfig,
  SkillDeleteResult,
  DashboardData,
  FetchedModel,
  MCPServerInfo,
  Message,
  PendingQuestion,
  PlatformConnection,
  ProviderRecord,
  ReasoningEffort,
  RegisteredModel,
  RegeneratedMessageResult,
  SessionData,
  SessionMeta,
  SkillInfo,
  SubagentCandidate,
  StreamEvent,
  UpdateMCPServerRequest,
  UpdateMemoryWorkspaceDocument,
} from "./types";
import { parseContextCompactionEvent } from "./contextCompaction";
import { parseToolApprovalEvent } from "./toolApprovals";

async function requireOk(response: Response): Promise<Response> {
  if (!response.ok) throw new Error(await response.text());
  return response;
}

function jsonBody(method: "POST" | "PUT", body: unknown): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await requireOk(await fetch(path, init));
  return response.json();
}

export async function apiGet<T>(path: string): Promise<T> {
  return requestJson<T>(path);
}

export async function apiPut<T>(path: string, body: unknown): Promise<T> {
  return requestJson<T>(path, jsonBody("PUT", body));
}

export async function apiPost<T>(path: string, body: unknown): Promise<T> {
  return requestJson<T>(path, jsonBody("POST", body));
}

function apiDelete<T>(path: string): Promise<T> {
  return requestJson<T>(path, { method: "DELETE" });
}

function botPath(botId: string) {
  return `/api/bots/${encodeURIComponent(botId)}`;
}

function sessionPath(botId: string, sessionId: string) {
  return `${botPath(botId)}/sessions/${encodeURIComponent(sessionId)}`;
}

function messagePath(botId: string, sessionId: string, messageId: string) {
  return `${sessionPath(botId, sessionId)}/messages/${encodeURIComponent(messageId)}`;
}

export async function listBots(): Promise<BotMeta[]> {
  return apiGet<BotMeta[]>("/api/bots");
}

export async function createBot(name?: string): Promise<BotMeta> {
  return apiPost<BotMeta>("/api/bots", { name: name?.trim() || null });
}

export async function deleteBot(botId: string): Promise<{ deleted: boolean }> {
  return apiDelete(botPath(botId));
}

export async function getBotConfig(botId: string): Promise<BotConfig> {
  return apiGet<BotConfig>(`${botPath(botId)}/config`);
}

export async function updateBotConfig(
  botId: string,
  body: Partial<BotConfig> & { api_key?: string | null },
): Promise<{ status: string }> {
  return apiPut<{ status: string }>(`${botPath(botId)}/config`, body);
}

export class MemoryWorkspaceRequestError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

async function requestMemoryWorkspace<T>(botId: string, route: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${botPath(botId)}/memory/workspace${route}`, init);
  if (!response.ok) {
    const error: unknown = await response.json().catch(() => null);
    const message = error && typeof error === "object" && "detail" in error && typeof error.detail === "string"
      ? error.detail
      : response.statusText;
    throw new MemoryWorkspaceRequestError(response.status, message);
  }
  return response.json();
}

export function getMemoryWorkspaceConfig(botId: string, signal?: AbortSignal) {
  return requestMemoryWorkspace<MemoryWorkspaceConfig>(botId, "/config", { signal });
}

export function updateMemoryWorkspaceConfig(
  botId: string,
  config: UpdateMemoryWorkspaceConfig,
) {
  return requestMemoryWorkspace<MemoryWorkspaceConfig>(botId, "/config", jsonBody("PUT", config));
}

export function getMemoryWorkspaceDirectory(
  botId: string, provider: MemoryWorkspaceProvider, path: string, signal?: AbortSignal,
) {
  return requestMemoryWorkspace<MemoryWorkspaceDirectory>(
    botId, `?${new URLSearchParams({ provider, path })}`, { signal },
  );
}

export function getMemoryWorkspaceDocument(
  botId: string, provider: MemoryWorkspaceProvider, path: string, signal?: AbortSignal,
) {
  return requestMemoryWorkspace<MemoryWorkspaceDocument>(
    botId, `/document?${new URLSearchParams({ provider, path })}`, { signal },
  );
}

export function updateMemoryWorkspaceDocument(botId: string, update: UpdateMemoryWorkspaceDocument) {
  return requestMemoryWorkspace<MemoryWorkspaceDocument>(botId, "/document", jsonBody("PUT", update));
}

export function searchMemoryWorkspace(
  botId: string, provider: MemoryWorkspaceProvider, query: string, signal?: AbortSignal,
) {
  return requestMemoryWorkspace<MemoryWorkspaceEntry[]>(
    botId, `/search?${new URLSearchParams({ provider, query })}`, { signal },
  );
}

export function getMemoryWorkspaceGraph(botId: string, provider: MemoryWorkspaceProvider, signal?: AbortSignal) {
  return requestMemoryWorkspace<MemoryWorkspaceEntry[]>(
    botId, `/graph?${new URLSearchParams({ provider })}`, { signal },
  );
}

export async function listDashboard(): Promise<DashboardData> {
  return apiGet<DashboardData>("/api/dashboard");
}

export async function listPlatforms(): Promise<PlatformConnection[]> {
  return apiGet<PlatformConnection[]>("/api/platforms");
}

export async function createPlatform(body: {
  name: string;
  kind?: "feishu" | "telegram" | "whatsapp";
  enabled?: boolean;
  bound_bot_id: string;
  app_id?: string;
  app_secret?: string;
}): Promise<PlatformConnection> {
  return apiPost<PlatformConnection>("/api/platforms", body);
}

export async function updatePlatform(
  platformId: string,
  body: {
    name?: string | null;
    enabled?: boolean | null;
    bound_bot_id?: string | null;
    app_id?: string | null;
    app_secret?: string | null;
  },
): Promise<PlatformConnection> {
  return apiPut<PlatformConnection>(`/api/platforms/${encodeURIComponent(platformId)}`, body);
}

export async function deletePlatform(platformId: string): Promise<{ deleted: boolean }> {
  return apiDelete(`/api/platforms/${encodeURIComponent(platformId)}`);
}

export async function listAvailableModels(): Promise<AvailableModel[]> {
  return apiGet<AvailableModel[]>("/api/models/available");
}

export async function listSubagentCandidates(botId: string): Promise<SubagentCandidate[]> {
  return apiGet<SubagentCandidate[]>(`${botPath(botId)}/subagent-candidates`);
}

export async function createProvider(body: {
  name: string;
  base_url: string;
  api_key?: string | null;
  enabled?: boolean;
}): Promise<ProviderRecord> {
  return apiPost<ProviderRecord>("/api/providers", body);
}

export async function updateProvider(
  providerId: string,
  body: { name?: string | null; base_url?: string | null; api_key?: string | null; enabled?: boolean | null },
): Promise<ProviderRecord> {
  return apiPut<ProviderRecord>(`/api/providers/${encodeURIComponent(providerId)}`, body);
}

export async function fetchProviderModels(providerId: string): Promise<FetchedModel[]> {
  return apiPost<FetchedModel[]>(`/api/providers/${encodeURIComponent(providerId)}/fetch-models`, {});
}

export async function createProviderModels(
  providerId: string,
  body: { model_names: string[]; added_via?: string },
): Promise<RegisteredModel[]> {
  return apiPost<RegisteredModel[]>(`/api/providers/${encodeURIComponent(providerId)}/models`, body);
}

export async function deleteProviderModels(
  providerId: string,
  body: { model_ids: string[] },
): Promise<DeletedModelsResult> {
  return apiPost<DeletedModelsResult>(`/api/providers/${encodeURIComponent(providerId)}/models/delete`, body);
}

export async function updateModel(
  modelId: string,
  body: { label?: string | null; enabled?: boolean | null },
): Promise<RegisteredModel> {
  return apiPut<RegisteredModel>(`/api/models/${encodeURIComponent(modelId)}`, body);
}

export async function listSkills(): Promise<SkillInfo[]> {
  return apiGet<SkillInfo[]>("/api/skills");
}

export async function createSkill(body: {
  name: string;
  description?: string | null;
  scope?: "user" | "project";
}): Promise<SkillInfo> {
  return apiPost<SkillInfo>("/api/skills", body);
}

export async function deleteSkill(scope: string, folderName: string): Promise<SkillDeleteResult> {
  return apiDelete(`/api/skills/${encodeURIComponent(scope)}/${encodeURIComponent(folderName)}`);
}

export async function listMcpServers(): Promise<MCPServerInfo[]> {
  return apiGet<MCPServerInfo[]>("/api/mcp/servers");
}

export async function updateMcpServer(name: string, body: UpdateMCPServerRequest): Promise<MCPServerInfo> {
  return apiPut<MCPServerInfo>(`/api/mcp/servers/${encodeURIComponent(name)}`, body);
}

export async function connectMcpServer(name: string): Promise<MCPServerInfo> {
  return apiPost<MCPServerInfo>(`/api/mcp/servers/${encodeURIComponent(name)}/connect`, {});
}

export async function disconnectMcpServer(name: string): Promise<MCPServerInfo> {
  return apiPost<MCPServerInfo>(`/api/mcp/servers/${encodeURIComponent(name)}/disconnect`, {});
}

export async function listSessions(botId: string): Promise<SessionMeta[]> {
  return apiGet<SessionMeta[]>(`${botPath(botId)}/sessions`);
}

export async function createSession(botId: string): Promise<{ session_id: string }> {
  return apiPost<{ session_id: string }>(`${botPath(botId)}/sessions`, {});
}

export async function deleteSession(botId: string, sessionId: string): Promise<{ deleted: boolean }> {
  return apiDelete(sessionPath(botId, sessionId));
}

export async function loadSession(
  botId: string,
  sessionId: string,
  page?: { limit: number; before?: string },
): Promise<SessionData> {
  const route = sessionPath(botId, sessionId);
  if (!page) return apiGet<SessionData>(route);
  const query = new URLSearchParams({ limit: String(page.limit) });
  if (page.before !== undefined) query.set("before", page.before);
  return apiGet<SessionData>(`${route}?${query}`);
}

export async function getPendingQuestion(botId: string, sessionId: string): Promise<PendingQuestion | null> {
  const response = await requireOk(await fetch(`${sessionPath(botId, sessionId)}/pending-question`));
  return response.status === 204 ? null : response.json();
}

type QuestionAnswer = {
  question_id: string;
  answer_text: string;
  selected_option_value?: string | null;
};

export async function submitPendingQuestionAnswer(
  botId: string,
  sessionId: string,
  body: QuestionAnswer,
): Promise<{ status: string }> {
  return apiPost<{ status: string }>(
    `${sessionPath(botId, sessionId)}/answer`,
    body,
  );
}

export async function submitToolApproval({
  botId, sessionId, approvalId, approved,
}: {
  botId: string;
  sessionId: string;
  approvalId: string;
  approved: boolean;
}): Promise<"accepted" | "stale"> {
  const resp = await fetch(
    `${sessionPath(botId, sessionId)}/tool-approvals/${encodeURIComponent(approvalId)}`,
    jsonBody("POST", { approved }),
  );
  if (resp.status === 409) return "stale";
  await requireOk(resp);
  return "accepted";
}

export async function* submitPendingQuestionAnswerStream(
  botId: string,
  sessionId: string,
  body: QuestionAnswer,
): AsyncGenerator<StreamEvent> {
  const resp = await fetch(
    `${sessionPath(botId, sessionId)}/answer/stream`,
    jsonBody("POST", body),
  );
  yield* streamResponse(await requireOk(resp));
}

export async function deleteSessionMessage(
  botId: string,
  sessionId: string,
  messageId: string,
): Promise<DeletedMessageResult> {
  return apiDelete(messagePath(botId, sessionId, messageId));
}

export async function regenerateSessionMessage(
  botId: string,
  sessionId: string,
  messageId: string,
): Promise<RegeneratedMessageResult> {
  return apiPost<RegeneratedMessageResult>(
    `${messagePath(botId, sessionId, messageId)}/regenerate`,
    {},
  );
}

async function* streamResponse(resp: Response): AsyncGenerator<StreamEvent> {
  if (!resp.body) return;

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    while (true) {
      const sep = buffer.indexOf("\n\n");
      if (sep === -1) break;
      const rawEvent = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);

      const lines = rawEvent.split("\n");
      let data = "";
      for (const line of lines) {
        if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (!data) continue;
      try {
        const payload: unknown = JSON.parse(data);
        const specialized = parseToolApprovalEvent(payload) ?? parseContextCompactionEvent(payload);
        if (specialized === "invalid") continue;
        yield specialized ?? (payload as ChatStreamEvent);
      } catch {
        yield { type: "system", message: "Failed to parse stream event.", data: { raw: data } };
      }
    }
  }
}

export async function getConfig(): Promise<Config> {
  return apiGet<Config>("/api/config");
}

export async function updateConfig(body: Partial<Config> & { api_key?: string | null }): Promise<{ status: string }> {
  return apiPut<{ status: string }>("/api/config", body);
}

export async function cancelSession(botId: string, sessionId: string): Promise<{ status: string }> {
  return apiPost<{ status: string }>(
    `${sessionPath(botId, sessionId)}/cancel`,
    {},
  );
}

export async function* streamChat(
  botId: string,
  sessionId: string | null,
  prompt: string,
  reasoningEffort?: ReasoningEffort | null,
): AsyncGenerator<StreamEvent> {
  const resp = await fetch(`${botPath(botId)}/stream`, jsonBody("POST", {
    session_id: sessionId,
    prompt,
    reasoning_effort: reasoningEffort || null,
  }));
  yield* streamResponse(await requireOk(resp));
}

export async function* streamRegenerateSessionMessage(
  botId: string,
  sessionId: string,
  messageId: string,
  reasoningEffort?: ReasoningEffort | null,
): AsyncGenerator<StreamEvent> {
  const resp = await fetch(
    `${messagePath(botId, sessionId, messageId)}/regenerate/stream`,
    jsonBody("POST", { reasoning_effort: reasoningEffort || null }),
  );
  yield* streamResponse(await requireOk(resp));
}


function sessionRunsPath(botId: string, sessionId: string) {
  return `${sessionPath(botId, sessionId)}/runs`;
}

export function listDurableRuns(botId: string, sessionId: string): Promise<DurableRunSummary[]> {
  return apiGet(sessionRunsPath(botId, sessionId));
}

export function getDurableRun(botId: string, sessionId: string, runId: string): Promise<DurableRunDetail> {
  return apiGet(`${sessionRunsPath(botId, sessionId)}/${encodeURIComponent(runId)}`);
}

export function resolveDurableStep(
  botId: string, sessionId: string, runId: string, stepId: string, output: string, isError: boolean,
): Promise<{ resolved: boolean }> {
  return apiPost(
    `${sessionRunsPath(botId, sessionId)}/${encodeURIComponent(runId)}/steps/${encodeURIComponent(stepId)}/resolve`,
    { output, is_error: isError },
  );
}

export async function* streamDurableRunResume(
  botId: string, sessionId: string, runId: string,
): AsyncGenerator<StreamEvent> {
  const resp = await fetch(`${sessionRunsPath(botId, sessionId)}/${encodeURIComponent(runId)}/resume?background=true`, { method: "POST" });
  if (resp.status === 409) return;
  yield* streamResponse(await requireOk(resp));
}
