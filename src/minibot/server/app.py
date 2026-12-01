"""FastAPI application for Minibot WebUI + SDK server."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Iterator, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from ..config.schema import WorkspaceMemoryProvider
from ..core.run_store import DurableRunError
from ..memory.remote_novelmemo import RemoteNovelMemoUnavailable
from ..memory.source import MemoryWorkspaceChanged
from ..memory.workspace import MemoryRevisionConflict
from ..trace_view import TraceCompactionSamples, TraceSession, compaction_samples
from ._streamed_turn import StreamedTurn, TurnSource
from .manager import AgentManager
from .models import (
    AvailableModelResponse,
    BotConfigResponse,
    BotConfigUpdate,
    BotCreateRequest,
    MemoryNodeBatchDeleteRequest,
    MemoryNamespaceCreateRequest,
    MemoryNodeCreateRequest,
    MemoryNodeDeleteRequest,
    MemoryNodeUpdateRequest,
    MemoryWorkspaceConfigUpdate,
    MemoryWorkspaceDocumentUpdate,
    BotMetaResponse,
    ChatRequest,
    ConfigResponse,
    ConfigUpdate,
    DashboardResponse,
    FetchedModelResponse,
    MCPServerInfo,
    MCPServerUpdateRequest,
    PlatformConnectionCreateRequest,
    PlatformConnectionResponse,
    PlatformConnectionUpdateRequest,
    MessageDeleteResponse,
    PendingQuestionResponse,
    MessageRegenerateRequest,
    MessageRegenerateResponse,
    SessionMessagesResponse,
    ResolveRunStepRequest,
    SkillCreateRequest,
    SkillDeleteResponse,
    ModelCreateRequest,
    ModelDeleteRequest,
    ModelDeleteResponse,
    ModelResponse,
    ModelUpdateRequest,
    ProviderCreateRequest,
    ProviderResponse,
    ProviderUpdateRequest,
    SkillInfo,
    SubmitUserAnswerRequest,
    SubmitToolApprovalRequest,
    SubagentCandidateResponse,
)


@contextmanager
def _memory_workspace_http_errors() -> Iterator[None]:
    try:
        yield
    except (MemoryWorkspaceChanged, MemoryRevisionConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (FileNotFoundError, KeyError) as exc:
        raise HTTPException(status_code=404, detail="Memory workspace or document not found") from exc
    except RemoteNovelMemoUnavailable as exc:
        raise HTTPException(status_code=502, detail="Novel Memo MCP service is unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Permission denied while accessing memory") from exc


@contextmanager
def _run_http_errors() -> Iterator[None]:
    try:
        yield
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Session or run not found") from exc
    except (DurableRunError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _frame_stream_event(event: dict[str, Any]) -> str:
    payload = json.dumps(event, ensure_ascii=False)
    return f"event: {event.get('type', 'message')}\ndata: {payload}\n\n"


class _TurnStreamingResponse(StreamingResponse):
    def __init__(
        self, request: Request, session_id: str, turn: StreamedTurn, *,
        start: Literal["after_headers", "lock_before_headers", "prepare_before_headers"] = "after_headers",
        new_session: bool = False,
    ) -> None:
        self._request = request
        self._session_id = session_id
        self._turn = turn
        self._start = start
        self._new_session = new_session
        self._chunks = self._stream_chunks()
        super().__init__(
            self._chunks,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with AsyncExitStack() as stack:
            if self._start != "after_headers":
                await stack.enter_async_context(self._turn.hold())
            if self._start == "prepare_before_headers":
                await self._turn.prepare()
            await super().__call__(scope, receive, send)

    async def stream_response(self, send: Send) -> None:
        async with aclosing(self._chunks):
            await super().stream_response(send)

    async def _stream_chunks(self) -> AsyncGenerator[str, None]:
        async with AsyncExitStack() as stack:
            if self._start == "after_headers":
                await stack.enter_async_context(self._turn.hold())
            if self._new_session:
                yield _frame_stream_event({
                    "type": "system", "session_id": self._session_id, "message": "session_created",
                })
            try:
                async for event in self._turn:
                    if await self._request.is_disconnected():
                        return
                    yield _frame_stream_event(event)
            except Exception as exc:
                yield _frame_stream_event({
                    "type": "system", "session_id": self._session_id, "message": str(exc),
                })


def _resolve_static_dir(server_dir: Path) -> Path | None:
    candidates = [
        server_dir / "static",
        server_dir.parents[2] / "webui" / "dist",
    ]
    for candidate in candidates:
        if (candidate / "index.html").exists():
            return candidate
    return None


def create_app(*, workdir: str | Path | None = None) -> FastAPI:
    manager = AgentManager(workdir=Path(workdir).resolve() if workdir is not None else None)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await manager.start_platform_runtimes()
        try:
            yield
        finally:
            await manager.stop_platform_runtimes()

    app = FastAPI(title="Minibot Server", version="0.1.0", lifespan=lifespan)

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/config", response_model=ConfigResponse)
    async def get_config() -> Any:
        return manager.config_snapshot()

    @app.put("/api/config")
    async def put_config(update: ConfigUpdate) -> dict[str, str]:
        await manager.update_config(update.model_dump(exclude_unset=True))
        return {"status": "ok"}

    @app.get("/api/dashboard", response_model=DashboardResponse)
    async def get_dashboard() -> Any:
        return manager.dashboard_snapshot()

    @app.get("/api/platforms", response_model=list[PlatformConnectionResponse])
    async def list_platforms() -> Any:
        return manager.list_platforms()

    @app.post("/api/platforms", response_model=PlatformConnectionResponse)
    async def create_platform(req: PlatformConnectionCreateRequest) -> Any:
        try:
            return await manager.create_platform(req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/platforms/{platform_id}", response_model=PlatformConnectionResponse)
    async def get_platform(platform_id: str) -> Any:
        try:
            return manager.platform_snapshot(platform_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Platform not found") from exc

    @app.put("/api/platforms/{platform_id}", response_model=PlatformConnectionResponse)
    async def update_platform(platform_id: str, req: PlatformConnectionUpdateRequest) -> Any:
        try:
            return await manager.update_platform(platform_id, req.model_dump(exclude_unset=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Platform not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/platforms/{platform_id}")
    async def delete_platform(platform_id: str) -> dict[str, bool]:
        deleted = await manager.delete_platform(platform_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Platform not found")
        return {"deleted": True}

    @app.get("/api/bots", response_model=list[BotMetaResponse])
    async def list_bots() -> list[dict[str, Any]]:
        return manager.list_bots()

    @app.post("/api/bots", response_model=BotMetaResponse)
    async def create_bot(req: BotCreateRequest) -> dict[str, Any]:
        return await manager.create_bot(name=req.name)

    @app.delete("/api/bots/{bot_id}")
    async def delete_bot(bot_id: str) -> dict[str, Any]:
        try:
            ok = await manager.delete_bot(bot_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"deleted": ok}

    @app.get("/api/bots/{bot_id}/config", response_model=BotConfigResponse)
    async def get_bot_config(bot_id: str) -> Any:
        return manager.bot_config_snapshot(bot_id)

    @app.put("/api/bots/{bot_id}/config")
    async def put_bot_config(bot_id: str, update: BotConfigUpdate) -> dict[str, str]:
        try:
            await manager.update_bot_config(bot_id, update.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.get("/api/bots/{bot_id}/memory/workspace/config")
    async def get_memory_workspace_config(bot_id: str) -> dict[str, str | None]:
        with _memory_workspace_http_errors():
            return manager.memory_workspace_config(bot_id)

    @app.put("/api/bots/{bot_id}/memory/workspace/config")
    async def put_memory_workspace_config(bot_id: str, update: MemoryWorkspaceConfigUpdate) -> dict[str, str | None]:
        with _memory_workspace_http_errors():
            return await manager.configure_memory_workspace(
                bot_id, update.provider, update.vault_path, connection=update.connection, mcp_url=update.mcp_url,
            )

    @app.get("/api/bots/{bot_id}/memory/workspace")
    async def get_memory_workspace(bot_id: str, provider: WorkspaceMemoryProvider, path: str = "") -> dict[str, Any]:
        with _memory_workspace_http_errors():
            return await manager.active_memory_source(bot_id, provider).directory(path)

    @app.get("/api/bots/{bot_id}/memory/workspace/document")
    async def get_memory_workspace_document(bot_id: str, provider: WorkspaceMemoryProvider, path: str) -> dict[str, Any]:
        with _memory_workspace_http_errors():
            return await manager.active_memory_source(bot_id, provider).document(path)

    @app.put("/api/bots/{bot_id}/memory/workspace/document")
    async def put_memory_workspace_document(bot_id: str, update: MemoryWorkspaceDocumentUpdate) -> dict[str, Any]:
        with _memory_workspace_http_errors():
            return await manager.save_memory_workspace_document(
                bot_id, update.provider, update.path, update.content, update.revision,
                triggers=update.triggers, disclosure=update.disclosure,
            )

    @app.get("/api/bots/{bot_id}/memory/workspace/search")
    async def search_memory_workspace(bot_id: str, provider: WorkspaceMemoryProvider, query: str) -> list[dict[str, Any]]:
        with _memory_workspace_http_errors():
            return await manager.active_memory_source(bot_id, provider).search(query)

    @app.get("/api/bots/{bot_id}/memory/workspace/graph")
    async def get_memory_workspace_graph(bot_id: str, provider: WorkspaceMemoryProvider) -> list[dict[str, Any]]:
        with _memory_workspace_http_errors():
            return await manager.active_memory_source(bot_id, provider).graph()

    @app.get("/api/bots/{bot_id}/memory/namespaces")
    async def list_memory_namespaces(bot_id: str) -> Any:
        return manager.list_memory_namespaces(bot_id)

    @app.post("/api/bots/{bot_id}/memory/namespaces")
    async def create_memory_namespace(bot_id: str, req: MemoryNamespaceCreateRequest) -> Any:
        try:
            return await manager.create_memory_namespace(bot_id, req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/bots/{bot_id}/memory/nodes")
    async def create_memory_node(bot_id: str, req: MemoryNodeCreateRequest) -> Any:
        try:
            return manager.create_memory_node(bot_id, req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/bots/{bot_id}/memory/node")
    async def update_memory_node(bot_id: str, req: MemoryNodeUpdateRequest) -> Any:
        try:
            return manager.update_memory_node(bot_id, req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/bots/{bot_id}/memory/node")
    async def delete_memory_node(bot_id: str, req: MemoryNodeDeleteRequest) -> Any:
        try:
            return manager.delete_memory_node(bot_id, uri=req.uri)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/bots/{bot_id}/memory/nodes")
    async def delete_memory_nodes(bot_id: str, req: MemoryNodeBatchDeleteRequest) -> Any:
        try:
            return manager.delete_memory_nodes(bot_id, uris=req.uris)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/bots/{bot_id}/memory/tree")
    async def get_memory_tree(bot_id: str) -> Any:
        try:
            return manager.memory_tree(bot_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/bots/{bot_id}/memory/graph")
    async def get_memory_graph(bot_id: str) -> Any:
        try:
            return manager.memory_graph(bot_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/bots/{bot_id}/memory/node")
    async def get_memory_node(bot_id: str, uri: str) -> Any:
        try:
            return manager.memory_node(bot_id, uri=uri)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Memory node not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/bots/{bot_id}/memory/search")
    async def search_memory(bot_id: str, query: str, limit: int = 8) -> Any:
        try:
            return manager.memory_search(bot_id, query=query, limit=limit)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/bots/{bot_id}/memory/views/{view_name}")
    async def get_memory_view(bot_id: str, view_name: str) -> Any:
        if view_name not in {"boot", "index", "glossary"}:
            raise HTTPException(status_code=404, detail="Unknown memory view")
        try:
            return {"uri": f"system://{view_name}", "content": manager.memory_view(bot_id, view_name)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/bots/{bot_id}/subagent-candidates", response_model=list[SubagentCandidateResponse])
    async def get_subagent_candidates(bot_id: str) -> Any:
        return manager.subagent_candidates(bot_id)

    @app.get("/api/skills", response_model=list[SkillInfo])
    async def list_skills() -> Any:
        return manager.skills_snapshot()

    @app.post("/api/skills", response_model=SkillInfo)
    async def create_skill(req: SkillCreateRequest) -> Any:
        try:
            return await manager.create_skill(req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/skills/{scope}/{folder_name}", response_model=SkillDeleteResponse)
    async def delete_skill(scope: str, folder_name: str) -> Any:
        try:
            return await manager.delete_skill(scope=scope, folder_name=folder_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/mcp/servers", response_model=list[MCPServerInfo])
    async def list_mcp_servers() -> Any:
        return await manager.mcp_servers_snapshot()

    @app.put("/api/mcp/servers/{name}", response_model=MCPServerInfo)
    async def update_mcp_server(name: str, req: MCPServerUpdateRequest) -> Any:
        try:
            return await manager.update_mcp_server(name, req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mcp/servers/{name}/connect", response_model=MCPServerInfo)
    async def connect_mcp_server(name: str) -> Any:
        try:
            return await manager.connect_mcp_server(name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mcp/servers/{name}/disconnect", response_model=MCPServerInfo)
    async def disconnect_mcp_server(name: str) -> Any:
        try:
            return await manager.disconnect_mcp_server(name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/models/available", response_model=list[AvailableModelResponse])
    async def list_available_models() -> Any:
        return manager.active_models_snapshot()

    @app.post("/api/providers", response_model=ProviderResponse)
    async def create_provider(req: ProviderCreateRequest) -> Any:
        return manager.create_provider(req.model_dump(exclude_unset=True))

    @app.put("/api/providers/{provider_id}", response_model=ProviderResponse)
    async def update_provider(provider_id: str, req: ProviderUpdateRequest) -> Any:
        try:
            return manager.update_provider(provider_id, req.model_dump(exclude_unset=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Provider not found") from exc

    @app.get("/api/providers/{provider_id}/models", response_model=list[ModelResponse])
    async def list_provider_models(provider_id: str) -> Any:
        return manager.list_provider_models(provider_id)

    @app.post("/api/providers/{provider_id}/fetch-models", response_model=list[FetchedModelResponse])
    async def fetch_provider_models(provider_id: str) -> Any:
        try:
            return await manager.fetch_provider_models(provider_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Provider not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/providers/{provider_id}/models", response_model=list[ModelResponse])
    async def create_provider_models(provider_id: str, req: ModelCreateRequest) -> Any:
        try:
            return manager.create_models_for_provider(provider_id, req.model_dump(exclude_unset=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Provider not found") from exc

    @app.post("/api/providers/{provider_id}/models/delete", response_model=ModelDeleteResponse)
    async def delete_provider_models(provider_id: str, req: ModelDeleteRequest) -> Any:
        try:
            return manager.delete_models_for_provider(provider_id, req.model_dump(exclude_unset=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Provider not found") from exc

    @app.put("/api/models/{model_id}", response_model=ModelResponse)
    async def update_model(model_id: str, req: ModelUpdateRequest) -> Any:
        try:
            return manager.update_model(model_id, req.model_dump(exclude_unset=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Model not found") from exc

    def _session_meta(bot_id: str) -> list[dict[str, Any]]:
        sessions = manager.sessions_for(bot_id).list_all()
        out: list[dict[str, Any]] = []
        for meta in sessions:
            out.append(
                {
                    "session_id": meta.session_id,
                    "path": str(meta.path),
                    "created_at": meta.created_at.isoformat(),
                    "modified_at": meta.modified_at.isoformat(),
                    "message_count": meta.message_count,
                    "preview": meta.preview,
                }
            )
        return out

    @app.get("/api/sessions")
    async def list_sessions_default() -> list[dict[str, Any]]:
        return _session_meta("default")

    @app.get("/api/bots/{bot_id}/sessions")
    async def list_sessions(bot_id: str) -> list[dict[str, Any]]:
        return _session_meta(bot_id)

    @app.post("/api/sessions")
    async def create_session() -> dict[str, str]:
        session_id = manager.sessions_for("default").create()
        return {"session_id": session_id}

    @app.post("/api/bots/{bot_id}/sessions")
    async def create_bot_session(bot_id: str) -> dict[str, str]:
        session_id = manager.sessions_for(bot_id).create()
        return {"session_id": session_id}

    def _session_page(bot_id: str, session_id: str, limit: int | None, before: str | None) -> dict[str, Any]:
        try:
            return manager.session_message_page(bot_id, session_id, limit=limit, before=before)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sessions/{session_id}", response_model=SessionMessagesResponse)
    async def get_session(
        session_id: str, limit: int | None = Query(default=None, ge=1, le=100),
        before: str | None = Query(default=None, max_length=64),
    ) -> dict[str, Any]:
        return _session_page("default", session_id, limit, before)

    @app.get("/api/bots/{bot_id}/sessions/{session_id}", response_model=SessionMessagesResponse)
    async def get_bot_session(
        bot_id: str, session_id: str, limit: int | None = Query(default=None, ge=1, le=100),
        before: str | None = Query(default=None, max_length=64),
    ) -> dict[str, Any]:
        return _session_page(bot_id, session_id, limit, before)

    @app.get("/api/bots/{bot_id}/sessions/{session_id}/trace", response_model=TraceSession)
    def get_bot_session_trace(bot_id: str, session_id: str, response: Response) -> TraceSession:
        response.headers["Cache-Control"] = "no-store"
        try:
            return manager.session_trace(bot_id, session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc

    @app.get("/api/bots/{bot_id}/sessions/{session_id}/compaction-samples", response_model=TraceCompactionSamples)
    def get_bot_session_compaction_samples(bot_id: str, session_id: str, response: Response) -> TraceCompactionSamples:
        response.headers["Cache-Control"] = "no-store"
        try:
            trace = manager.session_trace(bot_id, session_id, include_unowned=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        return compaction_samples(trace)

    @app.get("/api/bots/{bot_id}/sessions/{session_id}/runs")
    def list_session_runs(bot_id: str, session_id: str, response: Response) -> list[dict[str, Any]]:
        response.headers["Cache-Control"] = "no-store"
        with _run_http_errors():
            return manager.session_runs(bot_id, session_id)

    @app.get("/api/bots/{bot_id}/sessions/{session_id}/runs/{run_id}")
    def get_session_run(bot_id: str, session_id: str, run_id: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with _run_http_errors():
            return manager.session_run_detail(bot_id, session_id, run_id)

    @app.post("/api/bots/{bot_id}/sessions/{session_id}/runs/{run_id}/resume")
    async def resume_session_run(
        bot_id: str, session_id: str, run_id: str, request: Request, *, background: bool = False,
    ) -> StreamingResponse:
        async def prepare() -> TurnSource:
            with _run_http_errors():
                return await manager.prepare_coding_run_resume(bot_id, session_id, run_id, background=background)

        lock = await manager.session_lock(bot_id, session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="This session already has a running request")
        return _TurnStreamingResponse(request, session_id, StreamedTurn(lock, prepare), start="prepare_before_headers")

    @app.post("/api/bots/{bot_id}/sessions/{session_id}/runs/{run_id}/steps/{step_id}/resolve")
    async def resolve_session_run_step(
        bot_id: str, session_id: str, run_id: str, step_id: str, req: ResolveRunStepRequest,
    ) -> dict[str, bool]:
        lock = await manager.session_lock(bot_id, session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="This session already has a running request")
        async with lock:
            with _run_http_errors():
                await manager.resolve_coding_run_step(bot_id, session_id, run_id, step_id, req.output, is_error=req.is_error)
        return {"resolved": True}

    @app.post("/api/bots/{bot_id}/sessions/{session_id}/tool-approvals/{approval_id}")
    async def submit_tool_approval(
        bot_id: str, session_id: str, approval_id: str, req: SubmitToolApprovalRequest,
    ) -> dict[str, str]:
        try:
            manager.submit_tool_approval(bot_id, session_id, approval_id, req.approved)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.get("/api/bots/{bot_id}/sessions/{session_id}/pending-question", response_model=PendingQuestionResponse | None)
    async def get_bot_pending_question(bot_id: str, session_id: str) -> Any:
        try:
            return await manager.pending_question_snapshot(bot_id, session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/bots/{bot_id}/sessions/{session_id}/answer")
    async def submit_bot_session_answer(
        bot_id: str,
        session_id: str,
        req: SubmitUserAnswerRequest,
    ) -> dict[str, str]:
        try:
            await manager.submit_user_answer(bot_id, session_id, req.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.post("/api/bots/{bot_id}/sessions/{session_id}/answer/stream")
    async def submit_bot_session_answer_stream(
        bot_id: str,
        session_id: str,
        req: SubmitUserAnswerRequest,
        request: Request,
    ) -> StreamingResponse:
        lock = await manager.session_lock(bot_id, session_id)
        turn = StreamedTurn(lock, partial(
            manager.prepare_user_answer_stream, bot_id, session_id, req.model_dump(exclude_unset=True),
        ))
        return _TurnStreamingResponse(request, session_id, turn, start="lock_before_headers")

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, Any]:
        return await delete_bot_session("default", session_id)

    @app.delete("/api/bots/{bot_id}/sessions/{session_id}")
    async def delete_bot_session(bot_id: str, session_id: str) -> dict[str, Any]:
        try:
            ok = await manager.delete_session(bot_id, session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"deleted": ok}

    @app.delete(
        "/api/bots/{bot_id}/sessions/{session_id}/messages/{message_id}",
        response_model=MessageDeleteResponse,
    )
    async def delete_bot_session_message(bot_id: str, session_id: str, message_id: str) -> dict[str, Any]:
        try:
            lock = await manager.session_lock(bot_id, session_id)
            async with lock:
                return await manager.delete_message_turn(bot_id, session_id, message_id)
        except ValueError as exc:
            detail = str(exc)
            if detail == "Session not found":
                raise HTTPException(status_code=404, detail=detail) from exc
            raise HTTPException(status_code=400, detail=detail) from exc

    @app.post(
        "/api/bots/{bot_id}/sessions/{session_id}/messages/{message_id}/regenerate",
        response_model=MessageRegenerateResponse,
    )
    async def regenerate_bot_session_message(bot_id: str, session_id: str, message_id: str) -> dict[str, Any]:
        try:
            lock = await manager.session_lock(bot_id, session_id)
            async with lock:
                return await manager.regenerate_message_turn(bot_id, session_id, message_id)
        except ValueError as exc:
            detail = str(exc)
            if detail == "Session not found":
                raise HTTPException(status_code=404, detail=detail) from exc
            raise HTTPException(status_code=400, detail=detail) from exc

    @app.post("/api/bots/{bot_id}/sessions/{session_id}/messages/{message_id}/regenerate/stream")
    async def stream_regenerate_bot_session_message(
        bot_id: str,
        session_id: str,
        message_id: str,
        req: MessageRegenerateRequest,
        request: Request,
    ) -> StreamingResponse:
        async def prepare() -> TurnSource:
            try:
                prompt = manager.prepare_regenerate_message_turn(bot_id, session_id, message_id)
                return await _prepare_chat_source(bot_id, session_id, prompt, req.reasoning_effort)
            except ValueError as exc:
                detail = str(exc)
                if detail == "Session not found":
                    raise HTTPException(status_code=404, detail=detail) from exc
                raise HTTPException(status_code=400, detail=detail) from exc

        lock = await manager.session_lock(bot_id, session_id)
        turn = StreamedTurn(lock, prepare)
        return _TurnStreamingResponse(request, session_id, turn, start="prepare_before_headers")

    @app.post("/api/sessions/{session_id}/cancel")
    async def cancel_session(session_id: str) -> dict[str, str]:
        try:
            bot = await manager.get_bot("default", session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        bot.cancel()
        return {"status": "ok"}

    @app.post("/api/bots/{bot_id}/sessions/{session_id}/cancel")
    async def cancel_bot_session(bot_id: str, session_id: str) -> dict[str, str]:
        try:
            bot = await manager.get_bot(bot_id, session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        bot.cancel()
        return {"status": "ok"}

    @app.post("/api/chat")
    async def chat(req: ChatRequest) -> Any:
        session_id = req.session_id or manager.sessions_for("default").create()
        lock = await manager.session_lock("default", session_id)
        async with lock:
            try:
                bot = await manager.get_bot("default", session_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                result = await bot.chat(
                    req.prompt,
                    session_id=session_id,
                    reasoning_effort=req.reasoning_effort,
                )
            except Exception as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "session_id": result.session_id,
            "assistant_text": result.assistant_text,
            "messages": result.messages,
            "usage": result.usage,
        }

    @app.post("/api/bots/{bot_id}/chat")
    async def bot_chat(bot_id: str, req: ChatRequest) -> Any:
        session_id = req.session_id or manager.sessions_for(bot_id).create()
        lock = await manager.session_lock(bot_id, session_id)
        async with lock:
            try:
                bot = await manager.get_bot(bot_id, session_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                result = await bot.chat(
                    req.prompt,
                    session_id=session_id,
                    reasoning_effort=req.reasoning_effort,
                )
            except Exception as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "session_id": result.session_id,
            "assistant_text": result.assistant_text,
            "messages": result.messages,
            "usage": result.usage,
        }

    async def _prepare_chat_source(
        bot_id: str, session_id: str, prompt: str, reasoning_effort: str | None,
    ) -> TurnSource:
        bot = await manager.get_bot(bot_id, session_id)
        return TurnSource(bot, bot.stream(
            prompt, session_id=session_id, reasoning_effort=reasoning_effort, stop_on_ask_user_question=True,
        ))

    @app.post("/api/stream")
    async def stream(req: ChatRequest, request: Request) -> StreamingResponse:
        return await bot_stream("default", req, request)

    @app.post("/api/bots/{bot_id}/stream")
    async def bot_stream(bot_id: str, req: ChatRequest, request: Request) -> StreamingResponse:
        session_id = req.session_id or manager.sessions_for(bot_id).create()
        try:
            manager.assert_bot_chat_ready(bot_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        lock = await manager.session_lock(bot_id, session_id)
        turn = StreamedTurn(lock, partial(
            _prepare_chat_source, bot_id, session_id, req.prompt, req.reasoning_effort,
        ))
        return _TurnStreamingResponse(request, session_id, turn, new_session=req.session_id is None)

    static_dir = _resolve_static_dir(Path(__file__).resolve().parent)
    if static_dir is not None:
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="ui")
    else:
        @app.get("/", include_in_schema=False)
        async def ui_unavailable() -> HTMLResponse:
            return HTMLResponse(
                """
                <html>
                  <body style="font-family: sans-serif; padding: 2rem; line-height: 1.5;">
                    <h1>Minibot WebUI is not built</h1>
                    <p>
                      Build the frontend first:
                      <code>cd webui &amp;&amp; npm install &amp;&amp; npm run build</code>
                    </p>
                  </body>
                </html>
                """.strip(),
                status_code=503,
            )

    @app.exception_handler(HTTPException)
    async def _http_exc(_request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    return app


app = create_app()
