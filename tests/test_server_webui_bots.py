import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.minibot.session.manager import SessionManager


@pytest.fixture()
def server_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "minibot_home"
    workdir = tmp_path / "workdir"
    home.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MINIBOT_HOME", str(home))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    return {"home": home, "workdir": workdir}


@pytest.fixture()
def client(server_env: dict[str, Path]) -> TestClient:
    from src.minibot.server.app import create_app

    app = create_app(workdir=server_env["workdir"])
    return TestClient(app)


@pytest.mark.asyncio
async def test_answer_stream_preserves_trace_parent_after_cache_restart(server_env, monkeypatch):
    import json
    from src.minibot.server.manager import AgentManager
    from tests.test_tool_outcomes import TurnClient, call
    from tests.test_run_traces import records

    manager = AgentManager(workdir=server_env["workdir"])
    manager._base_config.trace_dir = server_env["home"] / "traces"
    manager._base_config.mcp.enabled = False
    manager._base_config.teams.enabled = False
    manager._base_config.hooks.enabled = False
    bot_id = (await manager.create_bot(name="Trace resume"))["bot_id"]
    sessions = manager.sessions_for(bot_id)
    session_id = sessions.create()
    sidecar_path = sessions.runtime_state_path(session_id)
    assert sidecar_path is not None
    read_text = Path.read_text

    def read_runtime_state(path, *args, **kwargs):
        if path == sidecar_path:
            assert kwargs.get("encoding") == "utf-8"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_runtime_state)
    bot = await manager.get_bot(bot_id, session_id)
    bot.agent.client = TurnClient([call("askuserquestion", json.dumps({"prompt": "选哪个？"}))])
    async for _ in bot.stream("run", stop_on_ask_user_question=True):
        pass
    pending = await manager.pending_question_snapshot(bot_id, session_id)
    assert pending is not None and pending["prompt"] == "选哪个？"
    first, = records(manager._base_config.trace_dir)
    original_get = manager.get_bot

    async def get_bot(*args):
        resumed = await original_get(*args)
        assert resumed is not bot
        resumed.agent.client = TurnClient([])
        return resumed

    monkeypatch.setattr(manager, "get_bot", get_bot)
    events = [event async for event in manager.submit_user_answer_stream(bot_id, session_id, {
        "question_id": "call-1", "answer_text": "这个",
    })]
    generation_pair = ["model_generation_start", "model_generation_end"]
    generation_events = [event["type"] for event in events if event["type"] in generation_pair]
    assert generation_events[:2] == generation_pair
    assert generation_events == generation_pair * (len(generation_events) // 2)
    runs = records(manager._base_config.trace_dir)
    resumed, = [run for run in runs if run[0]["parent_run_id"]]
    assert resumed[0]["parent_run_id"] == first[0]["run_id"]
    assert first[-1]["status"] == "waiting_for_user"
    assert resumed[-1]["status"] == "completed"
    messages = sessions.load(session_id)
    answers = [message["content"] for message in messages if message.get("answer_to_question_id") == "call-1"]
    assert answers == ["这个"]
    assert messages[-1]["content"] == "done"


def test_bots_crud_and_config_persistence(client: TestClient, server_env: dict[str, Path]) -> None:
    resp = client.get("/api/bots")
    assert resp.status_code == 200
    bots = resp.json()
    default_bot = next((b for b in bots if b["bot_id"] == "default"), None)
    assert default_bot is not None
    assert default_bot["name"] == "Minibot"

    default_cfg = client.get("/api/bots/default/config").json()
    assert default_cfg["name"] == "Minibot"

    created = client.post("/api/bots", json={"name": "Test Bot"}).json()
    bot_id = created["bot_id"]
    assert bot_id and bot_id != "default"

    cfg = client.get(f"/api/bots/{bot_id}/config").json()
    assert cfg["bot_id"] == bot_id
    assert cfg["name"] in {"Test Bot", bot_id}
    assert cfg["max_context_tokens"] > 0
    assert cfg["auto_compact_threshold_tokens"] == int(cfg["max_context_tokens"] * 0.8)

    tool_plugin_path = str((server_env["workdir"] / "plugins.py").resolve())
    update = {
        "name": "Renamed Bot",
        "base_url": "http://example.test",
        "model": "gpt-test",
        "stream_enabled": True,
        "teams_enabled": False,
        "tool_plugins": [tool_plugin_path],
        "skills_disabled": ["some-skill"],
        "mcp_overrides": {"example": True},
        "soul": "You are a helpful bot.",
    }
    put = client.put(f"/api/bots/{bot_id}/config", json=update)
    assert put.status_code == 200, put.text

    cfg2 = client.get(f"/api/bots/{bot_id}/config").json()
    assert cfg2["name"] == "Renamed Bot"
    assert cfg2["base_url"] == "http://example.test"
    assert cfg2["model"] == "gpt-test"
    assert cfg2["stream_enabled"] is True
    assert cfg2["teams_enabled"] is False
    assert cfg2["tool_plugins"] and cfg2["tool_plugins"][0].endswith("plugins.py")
    assert cfg2["skills_disabled"] == ["some-skill"]
    assert cfg2["mcp_overrides"] == {"example": True}
    assert "helpful bot" in cfg2["soul"]

    bot_home = server_env["home"] / "bots" / bot_id
    assert (bot_home / "bot.json").exists()
    assert (bot_home / "soul.md").exists()

    deleted = client.delete(f"/api/bots/{bot_id}").json()
    assert deleted["deleted"] is True
    assert not bot_home.exists()


def test_default_bot_legacy_name_is_normalized_to_minibot(server_env: dict[str, Path]) -> None:
    from src.minibot.server.app import create_app

    (server_env["home"] / "bot.json").write_text('{"name": "Default"}\n', encoding="utf-8")
    client = TestClient(create_app(workdir=server_env["workdir"]))

    bots = client.get("/api/bots").json()
    default_bot = next((b for b in bots if b["bot_id"] == "default"), None)
    assert default_bot is not None
    assert default_bot["name"] == "Minibot"

    cfg = client.get("/api/bots/default/config").json()
    assert cfg["name"] == "Minibot"


@pytest.mark.asyncio
async def test_build_bot_config_applies_persisted_teams_enabled_and_global_upper_bound(
    server_env: dict[str, Path],
) -> None:
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    created = await manager.create_bot(name="Team Toggle Bot")
    bot_id = created["bot_id"]

    assert manager.bot_config_snapshot(bot_id)["teams_enabled"] is True

    await manager.update_bot_config(bot_id, {"teams_enabled": False})
    assert manager.bot_config_snapshot(bot_id)["teams_enabled"] is False

    cfg, _data = manager._build_bot_config(bot_id)
    assert cfg.teams.enabled is False

    manager._base_config.teams.enabled = False
    await manager.update_bot_config(bot_id, {"teams_enabled": True})

    cfg2, _data2 = manager._build_bot_config(bot_id)
    assert manager.bot_config_snapshot(bot_id)["teams_enabled"] is True
    assert cfg2.teams.enabled is False


def test_skills_endpoint_uses_configured_skills_dirs(client: TestClient, server_env: dict[str, Path]) -> None:
    skills_root = server_env["workdir"] / "skills"
    skill_dir = skills_root / "test-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: Test skill\n---\n\nDo the test.\n",
        encoding="utf-8",
    )

    put = client.put("/api/config", json={"skills_dirs": [str(skills_root)]})
    assert put.status_code == 200, put.text

    skills = client.get("/api/skills").json()
    names = {s["name"] for s in skills}
    assert "skill-installer" in names
    assert "skill-creator" in names
    assert "test-skill" in names


def test_skills_endpoint_prefers_higher_priority_override(client: TestClient, server_env: dict[str, Path]) -> None:
    skills_root = server_env["workdir"] / "skills"
    skill_dir = skills_root / "custom-skill-creator"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: skill-creator\ndescription: Override skill creator\n---\n\nCustom creator body.\n",
        encoding="utf-8",
    )

    put = client.put("/api/config", json={"skills_dirs": [str(skills_root)]})
    assert put.status_code == 200, put.text

    skills = client.get("/api/skills").json()
    by_name = {item["name"]: item["description"] for item in skills}
    assert by_name["skill-creator"] == "Override skill creator"


def test_skills_endpoint_returns_source_metadata_and_override_state(
    client: TestClient,
    server_env: dict[str, Path],
) -> None:
    project_root = server_env["workdir"] / "skills"
    project_skill = project_root / "priority-skill"
    project_skill.mkdir(parents=True, exist_ok=True)
    (project_skill / "SKILL.md").write_text(
        "---\nname: priority-skill\ndescription: Project copy\n---\n\nProject body.\n",
        encoding="utf-8",
    )

    user_root = server_env["home"] / "skills"
    user_skill = user_root / "priority-skill"
    user_skill.mkdir(parents=True, exist_ok=True)
    (user_skill / "SKILL.md").write_text(
        "---\nname: priority-skill\ndescription: User copy\n---\n\nUser body.\n",
        encoding="utf-8",
    )

    skills = client.get("/api/skills").json()
    matches = [item for item in skills if item["name"] == "priority-skill"]
    assert len(matches) == 2

    project_entry = next(item for item in matches if item["source_type"] == "project")
    user_entry = next(item for item in matches if item["source_type"] == "user")

    assert project_entry["is_active"] is True
    assert project_entry["override_count"] == 1
    assert project_entry["deletable"] is False
    assert user_entry["is_active"] is False
    assert user_entry["deletable"] is True
    assert user_entry["overridden_by_source_type"] == "project"


def test_create_and_delete_user_skill_via_api(client: TestClient, server_env: dict[str, Path]) -> None:
    created = client.post(
        "/api/skills",
        json={
            "name": "Inbox Triage",
            "description": "Sort urgent messages before responding.",
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["name"] == "inbox-triage"
    assert body["source_type"] == "user"
    assert body["deletable"] is True
    assert Path(body["resolved_path"]) == (server_env["home"] / "skills" / "inbox-triage").resolve()
    assert (server_env["home"] / "skills" / "inbox-triage" / "SKILL.md").exists()

    deleted = client.delete("/api/skills/user/inbox-triage")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert not (server_env["home"] / "skills" / "inbox-triage").exists()


def test_skill_delete_rejects_non_user_scope(client: TestClient, server_env: dict[str, Path]) -> None:
    project_root = server_env["workdir"] / "skills"
    project_skill = project_root / "repo-only"
    project_skill.mkdir(parents=True, exist_ok=True)
    (project_skill / "SKILL.md").write_text(
        "---\nname: repo-only\ndescription: Project skill\n---\n\nBody.\n",
        encoding="utf-8",
    )

    deleted = client.delete("/api/skills/project/repo-only")
    assert deleted.status_code == 400
    assert "Only user skills can be deleted" in deleted.text


def test_mcp_servers_endpoint_includes_connected_state(
    server_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.minibot.mcp.manager import MCPManager
    from src.minibot.server.app import create_app

    (server_env["home"] / "config").mkdir(parents=True, exist_ok=True)
    (server_env["home"] / "config" / "mcp_servers.yaml").write_text(
        (
            "enabled: true\n"
            "servers:\n"
            "  - name: duck\n"
            "    transport: stdio\n"
            "    command: duck-cmd\n"
            "    args: [\"serve\"]\n"
            "    enabled: true\n"
            "  - name: remote\n"
            "    transport: sse\n"
            "    url: https://example.invalid/mcp\n"
            "    enabled: false\n"
        ),
        encoding="utf-8",
    )

    async def fake_connect_all(self: MCPManager) -> dict[str, Exception | None]:
        for server in self.config.servers:
            if server.enabled:
                self._clients[server.name] = SimpleNamespace(is_connected=True)
        return {server.name: None for server in self.config.servers}

    monkeypatch.setattr(MCPManager, "connect_all", fake_connect_all)

    client = TestClient(create_app(workdir=server_env["workdir"]))
    resp = client.get("/api/mcp/servers")
    assert resp.status_code == 200, resp.text

    body = {item["name"]: item for item in resp.json()}
    assert body["duck"]["connected"] is True
    assert body["duck"]["enabled_default"] is True
    assert body["remote"]["connected"] is False
    assert body["remote"]["enabled_default"] is False


def test_put_mcp_server_updates_stdio_config_and_runtime_state(
    server_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.minibot.mcp.manager import MCPManager
    from src.minibot.server.app import create_app

    config_dir = server_env["home"] / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "mcp_servers.yaml"
    config_path.write_text(
        (
            "enabled: true\n"
            "servers:\n"
            "  - name: duck\n"
            "    transport: stdio\n"
            "    command: duck-cmd\n"
            "    args: [\"serve\"]\n"
            "    enabled: true\n"
        ),
        encoding="utf-8",
    )

    async def fake_connect_all(self: MCPManager) -> dict[str, Exception | None]:
        for server in self.config.servers:
            if server.enabled:
                self._clients[server.name] = SimpleNamespace(is_connected=True)
        return {server.name: None for server in self.config.servers}

    async def fake_connect_server(self: MCPManager, name: str) -> Exception | None:
        self._clients[name] = SimpleNamespace(is_connected=True)
        return None

    async def fake_disconnect_server(self: MCPManager, name: str) -> None:
        self._clients.pop(name, None)

    monkeypatch.setattr(MCPManager, "connect_all", fake_connect_all)
    monkeypatch.setattr(MCPManager, "connect_server", fake_connect_server)
    monkeypatch.setattr(MCPManager, "disconnect_server", fake_disconnect_server)

    client = TestClient(create_app(workdir=server_env["workdir"]))
    resp = client.put(
        "/api/mcp/servers/duck",
        json={"command": "new-duck", "args": ["--stdio"], "enabled_default": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["command"] == "new-duck"
    assert body["args"] == ["--stdio"]
    assert body["enabled_default"] is False
    assert body["connected"] is False

    saved = config_path.read_text(encoding="utf-8")
    assert "command: new-duck" in saved
    assert "--stdio" in saved
    assert "enabled: false" in saved


@pytest.mark.parametrize("transport", ["sse", "streamable_http"])
def test_put_mcp_server_updates_http_url(
    server_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    from src.minibot.mcp.manager import MCPManager
    from src.minibot.server.app import create_app

    monkeypatch.setenv("MINIBOT_TEST_MCP_HEADER", "Bearer synthetic-token")
    config_dir = server_env["home"] / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "mcp_servers.yaml"
    config_path.write_text(
        (
            "enabled: true\n"
            "servers:\n"
            "  - name: remote\n"
            f"    transport: {transport}\n"
            "    url: https://old.example.invalid/mcp\n"
            "    headers:\n"
            "      Authorization: ${MINIBOT_TEST_MCP_HEADER}\n"
            "    enabled: false\n"
        ),
        encoding="utf-8",
    )

    async def fake_connect_all(self: MCPManager) -> dict[str, Exception | None]:
        return {}

    async def fake_connect_server(self: MCPManager, name: str) -> Exception | None:
        self._clients[name] = SimpleNamespace(is_connected=True)
        return None

    monkeypatch.setattr(MCPManager, "connect_all", fake_connect_all)
    monkeypatch.setattr(MCPManager, "connect_server", fake_connect_server)

    client = TestClient(create_app(workdir=server_env["workdir"]))
    resp = client.put(
        "/api/mcp/servers/remote",
        json={"url": "https://new.example.invalid/mcp", "enabled_default": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["url"] == "https://new.example.invalid/mcp"
    assert body["enabled_default"] is True
    assert body["connected"] is True
    assert "headers" not in body
    assert "synthetic-token" not in resp.text

    saved = config_path.read_text(encoding="utf-8")
    assert "https://new.example.invalid/mcp" in saved
    assert "enabled: true" in saved
    assert "${MINIBOT_TEST_MCP_HEADER}" in saved


def test_sessions_are_isolated_and_deletable(client: TestClient) -> None:
    bot_id = client.post("/api/bots", json={"name": "Sessions Bot"}).json()["bot_id"]

    default_sid = client.post("/api/sessions", json={}).json()["session_id"]
    bot_sid = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]

    default_sessions = client.get("/api/sessions").json()
    bot_sessions = client.get(f"/api/bots/{bot_id}/sessions").json()

    assert any(s["session_id"] == default_sid for s in default_sessions)
    assert all(s["session_id"] != bot_sid for s in default_sessions)

    assert any(s["session_id"] == bot_sid for s in bot_sessions)
    assert all(s["session_id"] != default_sid for s in bot_sessions)

    deleted = client.delete(f"/api/bots/{bot_id}/sessions/{bot_sid}").json()
    assert deleted["deleted"] is True

    missing = client.get(f"/api/bots/{bot_id}/sessions/{bot_sid}")
    assert missing.status_code == 404


def test_manager_delete_session_clears_cache(server_env: dict[str, Path]) -> None:
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    bot_id = manager._bot_store.create_bot(name="Cache Bot").bot_id
    sid = manager.sessions_for(bot_id).create()

    bot = asyncio.run(manager.get_bot(bot_id, sid))
    assert manager._bots.get((bot_id, sid)) is bot

    ok = asyncio.run(manager.delete_session(bot_id, sid))
    assert ok is True
    assert (bot_id, sid) not in manager._bots


def test_session_load_returns_structured_message_metadata(client: TestClient, server_env: dict[str, Path]) -> None:
    session_id = client.post("/api/sessions", json={}).json()["session_id"]
    manager = SessionManager(server_env["home"] / "sessions")
    manager.overwrite(
        session_id,
        [
            {"role": "user", "content": "hello", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "world",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
                "reasoning": "step by step",
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                "context_usage": {"total_tokens": 6},
            },
        ],
    )

    resp = client.get(f"/api/sessions/{session_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["messages"][1]["message_id"] == "msg-assistant-1"
    assert body["messages"][1]["parent_user_message_id"] == "msg-user-1"
    assert body["messages"][1]["reasoning"] == "step by step"
    assert body["messages"][1]["usage"] == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    assert body["messages"][1]["context_usage"] == {"prompt_tokens": None, "completion_tokens": None, "total_tokens": 6}


def test_message_turn_delete_removes_full_turn(client: TestClient, server_env: dict[str, Path]) -> None:
    bot_id = client.post("/api/bots", json={"name": "Delete Turn Bot"}).json()["bot_id"]
    session_id = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]
    manager = SessionManager(server_env["home"] / "bots" / bot_id / "sessions")
    manager.overwrite(
        session_id,
        [
            {"role": "user", "content": "first", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "tool preface",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
            },
            {
                "role": "tool",
                "content": "tool output",
                "message_id": "msg-tool-1",
                "parent_user_message_id": "msg-user-1",
            },
            {
                "role": "assistant",
                "content": "first answer",
                "message_id": "msg-assistant-2",
                "parent_user_message_id": "msg-user-1",
            },
            {"role": "user", "content": "second", "message_id": "msg-user-2"},
            {
                "role": "assistant",
                "content": "second answer",
                "message_id": "msg-assistant-3",
                "parent_user_message_id": "msg-user-2",
            },
        ],
    )

    resp = client.delete(f"/api/bots/{bot_id}/sessions/{session_id}/messages/msg-assistant-2")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["deleted_message_ids"] == ["msg-user-1", "msg-assistant-1", "msg-tool-1", "msg-assistant-2"]
    remaining_ids = [item["message_id"] for item in body["messages"]]
    assert remaining_ids == ["msg-user-2", "msg-assistant-3"]


def test_message_regenerate_rewrites_latest_turn(
    client: TestClient,
    server_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Regenerate Bot"}).json()["bot_id"]
    session_id = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]
    session_mgr = SessionManager(server_env["home"] / "bots" / bot_id / "sessions")
    session_mgr.overwrite(
        session_id,
        [
            {"role": "user", "content": "persisted", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "old answer",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
            },
        ],
    )

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id
        assert requested_session_id == session_id

        class FakeBot:
            async def chat(self, prompt: str, *, session_id: str | None = None):
                assert prompt == "persisted"
                assert session_id == requested_session_id
                messages = [
                    {
                        "role": "user",
                        "content": "persisted",
                        "message_id": "msg-user-new",
                    },
                    {
                        "role": "assistant",
                        "content": "new answer",
                        "message_id": "msg-assistant-new",
                        "parent_user_message_id": "msg-user-new",
                        "reasoning": "updated reasoning",
                        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
                    },
                ]
                session_mgr.overwrite(requested_session_id, messages)
                return SimpleNamespace(
                    session_id=requested_session_id,
                    messages=messages,
                    assistant_text="new answer",
                    usage={"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
                )

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    resp = client.post(f"/api/bots/{bot_id}/sessions/{session_id}/messages/msg-assistant-1/regenerate", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["regenerated_from_message_id"] == "msg-assistant-1"
    assert body["messages"][-1]["content"] == "new answer"
    assert body["messages"][-1]["reasoning"] == "updated reasoning"
    assert body["messages"][-1]["usage"] == {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}

    persisted = client.get(f"/api/bots/{bot_id}/sessions/{session_id}")
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["messages"][-1]["message_id"] == "msg-assistant-new"


def test_message_regenerate_stream_rewrites_latest_turn_and_streams_events(
    client: TestClient,
    server_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Regenerate Stream Bot"}).json()["bot_id"]
    session_id = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]
    session_mgr = SessionManager(server_env["home"] / "bots" / bot_id / "sessions")
    session_mgr.overwrite(
        session_id,
        [
            {"role": "user", "content": "persisted", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "old answer",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
            },
        ],
    )
    seen: dict[str, object] = {}

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id
        assert requested_session_id == session_id

        class FakeBot:
            async def chat(self, *_args, **_kwargs):
                raise AssertionError("stream regenerate should not call chat()")

            async def stream(
                self,
                prompt: str,
                *,
                session_id: str | None = None,
                reasoning_effort: str | None = None,
                stop_on_ask_user_question: bool = False,
            ):
                seen["stream"] = {
                    "prompt": prompt,
                    "session_id": session_id,
                    "reasoning_effort": reasoning_effort,
                }
                assert session_mgr.load(requested_session_id) == []
                messages = [
                    {
                        "role": "user",
                        "content": "persisted",
                        "message_id": "msg-user-new",
                    },
                    {
                        "role": "assistant",
                        "content": "new streamed answer",
                        "message_id": "msg-assistant-new",
                        "parent_user_message_id": "msg-user-new",
                        "reasoning": "updated reasoning",
                        "usage": {"prompt_tokens": 2, "completion_tokens": 4, "total_tokens": 6},
                    },
                ]
                session_mgr.overwrite(requested_session_id, messages)
                yield {
                    "type": "assistant_start",
                    "message_id": "msg-assistant-new",
                    "parent_user_message_id": "msg-user-new",
                }
                yield {
                    "type": "assistant_delta",
                    "message_id": "msg-assistant-new",
                    "parent_user_message_id": "msg-user-new",
                    "delta_text": "new streamed answer",
                }
                yield {
                    "type": "assistant_end",
                    "message_id": "msg-assistant-new",
                    "parent_user_message_id": "msg-user-new",
                    "content": "new streamed answer",
                    "reasoning": "updated reasoning",
                    "usage": {"prompt_tokens": 2, "completion_tokens": 4, "total_tokens": 6},
                }

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    resp = client.post(
        f"/api/bots/{bot_id}/sessions/{session_id}/messages/msg-assistant-1/regenerate/stream",
        json={"reasoning_effort": "high"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert seen["stream"] == {
        "prompt": "persisted",
        "session_id": session_id,
        "reasoning_effort": "high",
    }
    assert "assistant_start" in resp.text
    assert "new streamed answer" in resp.text
    assert "updated reasoning" in resp.text

    persisted = client.get(f"/api/bots/{bot_id}/sessions/{session_id}")
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["messages"][-1]["message_id"] == "msg-assistant-new"


def _stream_request_scope(path: str, spec_version: str = "2.4") -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
        "headers": [(b"content-type", b"application/json")], "query_string": b"",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["answer", "regenerate"])
async def test_stream_disconnect_before_headers_releases_session(server_env, monkeypatch, operation):
    import json

    import httpx
    from starlette.requests import ClientDisconnect

    from src.minibot.server import app as server
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    manager._base_config.mcp.enabled = False
    monkeypatch.setattr(server, "AgentManager", lambda **kwargs: manager)
    app = server.create_app(workdir=server_env["workdir"])
    sessions = manager.sessions_for("default")
    session_id = sessions.create()
    sessions.overwrite(session_id, [
        {"role": "user", "content": "原始问题", "message_id": "original"},
        {"role": "assistant", "content": "旧回复", "message_id": "reply", "parent_user_message_id": "original"},
    ])
    prefix = f"/api/bots/default/sessions/{session_id}"
    route, payload = {
        "answer": ("/answer/stream", {"question_id": "question", "answer_text": "这个"}),
        "regenerate": ("/messages/reply/regenerate/stream", {}),
    }[operation]
    raw_payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": raw_payload, "more_body": False}

    async def send(message):
        assert message["type"] == "http.response.start"
        raise OSError("client closed")

    with pytest.raises(ClientDisconnect):
        await app(_stream_request_scope(prefix + route), receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        response = await asyncio.wait_for(api.post(
            prefix + "/answer/stream", json={"question_id": "question", "answer_text": "这个"},
        ), timeout=5)
    assert response.status_code == 200
    assert "event: system" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_regenerate_stream_validation_precedes_headers(server_env, monkeypatch, spec_version):
    from src.minibot.server import app as server
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    monkeypatch.setattr(server, "AgentManager", lambda **kwargs: manager)
    app = server.create_app(workdir=server_env["workdir"])
    session_id = manager.sessions_for("default").create()

    for target, expected in [("missing-session", 404), (session_id, 400)]:
        request_read = False
        sent = []

        async def receive():
            nonlocal request_read
            if request_read:
                await asyncio.Future()
            request_read = True
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def send(message):
            sent.append(message)

        path = f"/api/bots/default/sessions/{target}/messages/unknown/regenerate/stream"
        await asyncio.wait_for(app(_stream_request_scope(path, spec_version), receive, send), 5)
        starts = [message for message in sent if message["type"] == "http.response.start"]
        assert len(starts) == 1
        assert starts[0]["status"] == expected
        assert dict(starts[0]["headers"])[b"content-type"] == b"application/json"


@pytest.mark.asyncio
@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_regenerate_stream_preserves_preflight_io_error(server_env, monkeypatch, spec_version):
    from src.minibot.server import app as server
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    monkeypatch.setattr(server, "AgentManager", lambda **kwargs: manager)
    app = server.create_app(workdir=server_env["workdir"])
    sessions = manager.sessions_for("default")
    session_id = sessions.create()
    sessions.overwrite(session_id, [
        {"role": "user", "content": "original", "message_id": "question"},
        {"role": "assistant", "content": "reply", "message_id": "reply", "parent_user_message_id": "question"},
    ])
    failure = OSError("history write failed")

    def fail_to_write(*args, **kwargs):
        raise failure

    monkeypatch.setattr(sessions, "overwrite", fail_to_write)
    request_read = False
    sent = []

    async def receive():
        nonlocal request_read
        if request_read:
            await asyncio.Future()
        request_read = True
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    path = f"/api/bots/default/sessions/{session_id}/messages/reply/regenerate/stream"
    with pytest.raises(OSError) as raised:
        await asyncio.wait_for(app(_stream_request_scope(path, spec_version), receive, send), 5)
    assert raised.value is failure
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [500]
    assert not (await manager.session_lock("default", session_id)).locked()


@pytest.mark.asyncio
async def test_stream_disconnect_does_not_cancel_replacement_producer(server_env, monkeypatch):
    import json

    from src.minibot.server import app as server
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    manager._base_config.mcp.enabled = False
    monkeypatch.setattr(server, "AgentManager", lambda **kwargs: manager)
    app = server.create_app(workdir=server_env["workdir"])
    sessions = manager.sessions_for("default")
    session_id = sessions.create()
    bot = await manager.get_bot("default", session_id)
    producers = {}
    finish_replacement = asyncio.Event()

    async def run(prompt, **kwargs):
        producers[prompt] = asyncio.current_task()
        await bot.agent._emit({"type": "assistant_start", "message_id": prompt})
        if prompt == "replacement":
            await finish_replacement.wait()
        await bot.agent._emit({"type": "assistant_end", "message_id": prompt, "content": "完成"})

    monkeypatch.setattr(bot, "_run_once", run)
    raw_payload = json.dumps({"session_id": session_id, "prompt": "original"}).encode("utf-8")
    request_read = False
    disconnected = False

    async def receive():
        nonlocal request_read
        if not request_read:
            request_read = True
            return {"type": "http.request", "body": raw_payload, "more_body": False}
        if disconnected:
            return {"type": "http.disconnect"}
        await asyncio.Future()

    async def send(message):
        nonlocal disconnected
        if message["type"] == "http.response.body" and message["more_body"] and not disconnected:
            await asyncio.wait_for(asyncio.shield(producers["original"]), 5)
            replacement = bot.stream("replacement")
            await asyncio.wait_for(anext(replacement), 5)
            await replacement.aclose()
            disconnected = True

    try:
        await asyncio.wait_for(app(_stream_request_scope("/api/stream"), receive, send), 5)
        assert disconnected
        current = sessions.load_runtime_state(session_id)
        assert current is not None and current["assistant_message_id"] == "replacement"
    finally:
        finish_replacement.set()
        if "replacement" in producers:
            await asyncio.wait_for(producers["replacement"], 5)

    assert sessions.load(session_id)[-1]["content"] == "完成"
    assert sessions.load(session_id)[-1]["completion_state"] == "complete"


@pytest.mark.asyncio
async def test_aborted_stream_attempt_preserves_detached_owner(server_env, monkeypatch):
    import json

    from src.minibot.server import app as server
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    manager._base_config.mcp.enabled = False
    monkeypatch.setattr(server, "AgentManager", lambda **kwargs: manager)
    app = server.create_app(workdir=server_env["workdir"])
    sessions = manager.sessions_for("default")
    session_id = sessions.create()
    bot = await manager.get_bot("default", session_id)
    producer = None
    complete = asyncio.Event()

    async def run(prompt, **kwargs):
        nonlocal producer
        assert prompt == "first"
        producer = asyncio.current_task()
        await bot.agent._emit({"type": "assistant_start", "message_id": "active"})
        await complete.wait()
        await bot.agent._emit({"type": "assistant_end", "message_id": "active", "content": "完成"})

    monkeypatch.setattr(bot, "_run_once", run)
    stream = bot.stream
    stream_attempted = asyncio.Event()

    def observe_attempt(*args, **kwargs):
        stream_attempted.set()
        return stream(*args, **kwargs)

    reader = stream("first")
    await asyncio.wait_for(anext(reader), 5)
    await reader.aclose()
    monkeypatch.setattr(bot, "stream", observe_attempt)
    request_read = False
    raw_payload = json.dumps({"session_id": session_id, "prompt": "second"}).encode("utf-8")

    async def receive():
        nonlocal request_read
        if not request_read:
            request_read = True
            return {"type": "http.request", "body": raw_payload, "more_body": False}
        await stream_attempted.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        return None

    try:
        await asyncio.wait_for(app(_stream_request_scope("/api/stream", "2.3"), receive, send), 5)
        assert stream_attempted.is_set()
        current = sessions.load_runtime_state(session_id)
        assert current is not None and current["assistant_message_id"] == "active"
    finally:
        complete.set()
        assert producer is not None
        await asyncio.wait_for(producer, 5)

    assert sessions.load(session_id)[-1]["completion_state"] == "complete"


def test_dashboard_provider_models_and_chat_gating(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.minibot.server.manager.AgentManager._fetch_provider_model_names",
        lambda self, **kwargs: asyncio.sleep(0, result=["gpt-4.1-mini", "gpt-4.1"]),
    )

    provider = client.post(
        "/api/providers",
        json={
            "name": "OpenAI Compatible",
            "base_url": "https://example.invalid/v1",
            "api_key": "secret-key",
        },
    )
    assert provider.status_code == 200, provider.text
    provider_id = provider.json()["provider_id"]

    fetched = client.post(f"/api/providers/{provider_id}/fetch-models", json={})
    assert fetched.status_code == 200, fetched.text
    fetched_names = [item["model_name"] for item in fetched.json()]
    assert fetched_names == ["gpt-4.1", "gpt-4.1-mini"]

    imported = client.post(
        f"/api/providers/{provider_id}/models",
        json={"model_names": ["gpt-4.1-mini"], "added_via": "fetched"},
    )
    assert imported.status_code == 200, imported.text
    model_id = imported.json()[0]["model_id"]

    bot_id = client.post("/api/bots", json={"name": "Model Bot"}).json()["bot_id"]
    put = client.put(
        f"/api/bots/{bot_id}/config",
        json={"chat_model_id": model_id},
    )
    assert put.status_code == 200, put.text

    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200, dashboard.text
    body = dashboard.json()
    assert any(item["provider_id"] == provider_id for item in body["providers"])
    assert any(item["model_id"] == model_id for item in body["models"])
    assert any(item["model_id"] == model_id for item in body["available_models"])

    cfg = client.get(f"/api/bots/{bot_id}/config").json()
    assert cfg["chat_model_id"] == model_id
    assert cfg["chat_ready"] is True

    disabled = client.put(f"/api/providers/{provider_id}", json={"enabled": False})
    assert disabled.status_code == 200, disabled.text

    cfg2 = client.get(f"/api/bots/{bot_id}/config").json()
    assert cfg2["chat_ready"] is False
    assert "disabled" in cfg2["chat_disabled_reason"].lower()

    rejected = client.post(f"/api/bots/{bot_id}/chat", json={"prompt": "hello"})
    assert rejected.status_code == 400


def test_chat_and_stream_endpoints_forward_reasoning_effort(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Reasoning Bot"}).json()["bot_id"]
    seen: dict[str, object] = {}

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id

        class FakeBot:
            async def chat(
                self,
                prompt: str,
                *,
                session_id: str | None = None,
                reasoning_effort: str | None = None,
            ):
                seen["chat"] = {
                    "prompt": prompt,
                    "session_id": session_id,
                    "reasoning_effort": reasoning_effort,
                }
                return SimpleNamespace(
                    session_id=requested_session_id,
                    assistant_text="ok",
                    messages=[{"role": "assistant", "content": "ok", "message_id": "msg-assistant-1"}],
                    usage=None,
                )

            async def stream(
                self,
                prompt: str,
                *,
                session_id: str | None = None,
                reasoning_effort: str | None = None,
                stop_on_ask_user_question: bool = False,
            ):
                seen["stream"] = {
                    "prompt": prompt,
                    "session_id": session_id,
                    "reasoning_effort": reasoning_effort,
                }
                yield {
                    "type": "assistant_end",
                    "message_id": "msg-assistant-2",
                    "content": "stream-ok",
                    "reasoning": "step by step",
                }

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    chat = client.post(
        f"/api/bots/{bot_id}/chat",
        json={"session_id": "sess-chat", "prompt": "hello", "reasoning_effort": "high"},
    )
    assert chat.status_code == 200, chat.text
    assert seen["chat"] == {
        "prompt": "hello",
        "session_id": "sess-chat",
        "reasoning_effort": "high",
    }

    stream = client.post(
        f"/api/bots/{bot_id}/stream",
        json={"session_id": "sess-stream", "prompt": "hello stream", "reasoning_effort": "low"},
    )
    assert stream.status_code == 200, stream.text
    assert seen["stream"] == {
        "prompt": "hello stream",
        "session_id": "sess-stream",
        "reasoning_effort": "low",
    }


def test_stream_endpoint_forwards_todo_snapshot_events(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Todo Bot"}).json()["bot_id"]

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id

        class FakeBot:
            async def stream(
                self,
                prompt: str,
                *,
                session_id: str | None = None,
                reasoning_effort: str | None = None,
                stop_on_ask_user_question: bool = False,
            ):
                yield {
                    "type": "todo_snapshot",
                    "todo": {
                        "title": "Current plan",
                        "completed": 1,
                        "total": 2,
                        "visible": True,
                        "completed_at": None,
                        "items": [
                            {"id": "todo-1", "label": "Inspect layout", "status": "done"},
                            {"id": "todo-2", "label": "Render dock", "status": "active", "detail": "Rendering"},
                        ],
                    },
                }
                yield {
                    "type": "assistant_end",
                    "message_id": "msg-assistant-2",
                    "content": "stream-ok",
                }

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    stream = client.post(
        f"/api/bots/{bot_id}/stream",
        json={"session_id": "sess-stream", "prompt": "hello stream"},
    )
    assert stream.status_code == 200, stream.text
    assert "event: todo_snapshot" in stream.text
    assert '"title": "Current plan"' in stream.text
    assert '"status": "active"' in stream.text


def test_stream_endpoint_forwards_ask_user_question_events(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Ask Bot"}).json()["bot_id"]

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id

        class FakeBot:
            async def stream(
                self,
                prompt: str,
                *,
                session_id: str | None = None,
                reasoning_effort: str | None = None,
                stop_on_ask_user_question: bool = False,
            ):
                yield {
                    "type": "ask_user_question",
                    "question_id": "ask-call-1",
                    "prompt": "Which task?",
                    "options": [{"label": "Shipping", "value": "shipping"}],
                    "allow_free_text": True,
                    "required": True,
                    "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
                    "context_usage": {"total_tokens": 7},
                    "context_compacted": True,
                }
                yield {
                    "type": "assistant_end",
                    "message_id": "msg-assistant-2",
                    "content": "done",
                }

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    stream = client.post(
        f"/api/bots/{bot_id}/stream",
        json={"session_id": "sess-stream", "prompt": "hello stream"},
    )
    assert stream.status_code == 200, stream.text
    assert "event: ask_user_question" in stream.text
    assert '"question_id": "ask-call-1"' in stream.text
    assert '"prompt": "Which task?"' in stream.text
    assert '"usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10}' in stream.text
    assert '"context_usage": {"total_tokens": 7}' in stream.text
    assert '"context_compacted": true' in stream.text


def test_pending_question_snapshot_and_answer_submission_endpoints(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Answer Bot"}).json()["bot_id"]
    seen: dict[str, object] = {}

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id
        assert requested_session_id == "sess-answer"

        class FakeBot:
            def pending_question(self):
                return {
                    "question_id": "ask-call-1",
                    "message_id": "msg-assistant-1",
                    "prompt": "Which queue?",
                    "options": [
                        {"label": "Shipping", "value": "shipping"},
                        {"label": "Billing", "value": "billing"},
                    ],
                    "allow_free_text": True,
                    "required": True,
                }

            async def submit_user_answer(
                self,
                *,
                question_id: str,
                answer_text: str,
                selected_option_value: str | None = None,
            ):
                seen["answer"] = {
                    "question_id": question_id,
                    "answer_text": answer_text,
                    "selected_option_value": selected_option_value,
                }

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    pending = client.get(f"/api/bots/{bot_id}/sessions/sess-answer/pending-question")
    assert pending.status_code == 200, pending.text
    assert pending.json()["question_id"] == "ask-call-1"
    assert pending.json()["message_id"] == "msg-assistant-1"
    assert pending.json()["options"][1]["value"] == "billing"

    submitted = client.post(
        f"/api/bots/{bot_id}/sessions/sess-answer/answer",
        json={
            "question_id": "ask-call-1",
            "answer_text": "Shipping",
            "selected_option_value": "shipping",
        },
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json() == {"status": "ok"}
    assert seen["answer"] == {
        "question_id": "ask-call-1",
        "answer_text": "Shipping",
        "selected_option_value": "shipping",
    }


def test_pending_question_endpoint_returns_null_when_idle(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Idle Bot"}).json()["bot_id"]

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id
        assert requested_session_id == "sess-idle"

        class FakeBot:
            def pending_question(self):
                return None

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    pending = client.get(f"/api/bots/{bot_id}/sessions/sess-idle/pending-question")
    assert pending.status_code == 200, pending.text
    assert pending.json() is None


def test_pending_question_endpoint_reads_persisted_runtime_sidecar(
    client: TestClient,
    server_env: dict[str, Path],
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Persisted Pending Bot"}).json()["bot_id"]
    session_id = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]
    session_mgr = SessionManager(server_env["home"] / "bots" / bot_id / "sessions")
    session_mgr.overwrite(
        session_id,
        [
            {"role": "user", "content": "help", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "Which queue?",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
                "interaction_type": "askuserquestion",
                "question_id": "ask-call-1",
                "question_pending": True,
            },
        ],
    )
    session_mgr.save_runtime_state(
        session_id,
        {
            "version": 1,
            "state": "awaiting_user_answer",
            "assistant_message_id": "msg-assistant-1",
            "pending_question": {
                "question_id": "ask-call-1",
                "message_id": "msg-assistant-1",
                "prompt": "Which queue?",
                "options": [
                    {"label": "Shipping", "value": "shipping"},
                    {"label": "Billing", "value": "billing"},
                ],
                "allow_free_text": True,
                "required": True,
            },
        },
    )

    pending = client.get(f"/api/bots/{bot_id}/sessions/{session_id}/pending-question")
    assert pending.status_code == 200, pending.text
    assert pending.json() == {
        "question_id": "ask-call-1",
        "message_id": "msg-assistant-1",
        "prompt": "Which queue?",
        "options": [
            {"label": "Shipping", "value": "shipping"},
            {"label": "Billing", "value": "billing"},
        ],
        "allow_free_text": True,
        "required": True,
    }


def test_session_endpoint_preserves_tool_metadata_for_webui(
    client: TestClient,
    server_env: dict[str, Path],
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Tool Metadata Bot"}).json()["bot_id"]
    session_id = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]
    session_mgr = SessionManager(server_env["home"] / "bots" / bot_id / "sessions")
    session_mgr.overwrite(
        session_id,
        [
            {"role": "user", "content": "remember this", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "name": "create_memory",
                        "arguments": '{"title":"荷月","kind":"memory"}',
                    }
                ],
            },
            {
                "role": "tool",
                "content": "Created memory://characters/heyue",
                "message_id": "msg-tool-1",
                "parent_user_message_id": "msg-user-1",
                "tool_call_id": "call-1",
                "tool_name": "create_memory",
                "tool_args": {"title": "荷月", "kind": "memory"},
            },
        ],
    )

    response = client.get(f"/api/bots/{bot_id}/sessions/{session_id}")
    assert response.status_code == 200, response.text

    payload = response.json()
    assert payload["messages"][1]["tool_calls"] == [
        {
            "id": "call-1",
            "type": "function",
            "function": {
                "name": "create_memory",
                "arguments": '{"title":"荷月","kind":"memory"}',
            },
        }
    ]
    assert payload["messages"][2]["tool_name"] == "create_memory"
    assert payload["messages"][2]["tool_args"] == {"title": "荷月", "kind": "memory"}


def test_answer_stream_endpoint_appends_answer_and_resumes_events(
    client: TestClient,
    server_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Resume Bot"}).json()["bot_id"]
    session_id = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]
    session_mgr = SessionManager(server_env["home"] / "bots" / bot_id / "sessions")
    session_mgr.overwrite(
        session_id,
        [
            {"role": "user", "content": "help", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "Which queue?",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
                "interaction_type": "askuserquestion",
                "question_id": "ask-call-1",
                "question_pending": True,
            },
        ],
    )
    session_mgr.save_runtime_state(
        session_id,
        {
            "version": 1,
            "state": "awaiting_user_answer",
            "assistant_message_id": "msg-assistant-1",
            "pending_question": {
                "question_id": "ask-call-1",
                "message_id": "msg-assistant-1",
                "prompt": "Which queue?",
                "options": [
                    {"label": "Shipping", "value": "shipping"},
                    {"label": "Billing", "value": "billing"},
                ],
                "allow_free_text": True,
                "required": True,
            },
        },
    )

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id
        assert requested_session_id == session_id

        class FakeBot:
            async def resume_pending_question_stream(
                self,
                *,
                question_id: str,
                answer_text: str,
                selected_option_value: str | None = None,
                reasoning_effort: str | None = None,
            ):
                assert question_id == "ask-call-1"
                assert answer_text == "Shipping"
                assert selected_option_value == "shipping"
                assert reasoning_effort is None

                loaded = session_mgr.load(requested_session_id)
                assert loaded[1]["question_pending"] is False
                assert loaded[2]["role"] == "user"
                assert loaded[2]["content"] == "Shipping"
                assert loaded[2]["answer_to_question_id"] == "ask-call-1"
                assert loaded[2]["selected_option_value"] == "shipping"

                session_mgr.overwrite(
                    requested_session_id,
                    loaded
                    + [
                        {
                            "role": "assistant",
                            "content": "Follow shipping.",
                            "message_id": "msg-assistant-2",
                            "parent_user_message_id": loaded[2]["message_id"],
                        }
                    ],
                )
                yield {
                    "type": "assistant_start",
                    "message_id": "msg-assistant-2",
                    "parent_user_message_id": loaded[2]["message_id"],
                }
                yield {
                    "type": "assistant_delta",
                    "message_id": "msg-assistant-2",
                    "parent_user_message_id": loaded[2]["message_id"],
                    "delta_text": "Follow shipping.",
                }
                yield {
                    "type": "assistant_end",
                    "message_id": "msg-assistant-2",
                    "parent_user_message_id": loaded[2]["message_id"],
                    "content": "Follow shipping.",
                }

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    stream = client.post(
        f"/api/bots/{bot_id}/sessions/{session_id}/answer/stream",
        json={
            "question_id": "ask-call-1",
            "answer_text": "Shipping",
            "selected_option_value": "shipping",
        },
    )
    assert stream.status_code == 200, stream.text
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "assistant_start" in stream.text
    assert "Follow shipping." in stream.text

    persisted = session_mgr.load(session_id)
    assert persisted[1]["question_pending"] is False
    assert persisted[2]["content"] == "Shipping"
    assert persisted[2]["selected_option_value"] == "shipping"
    assert persisted[3]["content"] == "Follow shipping."
    assert session_mgr.load_runtime_state(session_id) is None


def test_bot_stream_endpoint_pauses_live_stream_at_pending_question(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Pause Stream Bot"}).json()["bot_id"]
    call_args: dict[str, object] = {}

    async def fake_get_bot(self, requested_bot_id: str, requested_session_id: str):
        assert requested_bot_id == bot_id

        class FakeBot:
            async def stream(
                self,
                prompt: str,
                *,
                session_id: str | None = None,
                reasoning_effort: str | None = None,
                stop_on_ask_user_question: bool = False,
            ):
                call_args["prompt"] = prompt
                call_args["session_id"] = session_id
                call_args["reasoning_effort"] = reasoning_effort
                call_args["stop_on_ask_user_question"] = stop_on_ask_user_question
                yield {
                    "type": "ask_user_question",
                    "message_id": "msg-assistant-1",
                    "question_id": "ask-call-1",
                    "prompt": "Which queue?",
                    "options": [
                        {"label": "Shipping", "value": "shipping"},
                        {"label": "Billing", "value": "billing"},
                    ],
                    "allow_free_text": True,
                    "required": True,
                }

            def cancel(self) -> None:
                return None

        return FakeBot()

    monkeypatch.setattr("src.minibot.server.manager.AgentManager.get_bot", fake_get_bot)

    response = client.post(
        f"/api/bots/{bot_id}/stream",
        json={"prompt": "help", "reasoning_effort": "medium"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert '"type": "ask_user_question"' in response.text
    assert call_args["prompt"] == "help"
    assert call_args["reasoning_effort"] == "medium"
    assert call_args["stop_on_ask_user_question"] is True


@pytest.mark.parametrize("run_fields", [{}, {"run_id": "orphan-after-restart"}])
def test_pending_question_endpoint_reconciles_stale_streaming_state(
    run_fields: dict[str, str],
    client: TestClient,
    server_env: dict[str, Path],
) -> None:
    bot_id = client.post("/api/bots", json={"name": "Stale Runtime Bot"}).json()["bot_id"]
    session_id = client.post(f"/api/bots/{bot_id}/sessions", json={}).json()["session_id"]
    session_mgr = SessionManager(server_env["home"] / "bots" / bot_id / "sessions")
    session_mgr.overwrite(
        session_id,
        [
            {"role": "user", "content": "help", "message_id": "msg-user-1"},
            {
                "role": "assistant",
                "content": "Partial answer",
                "message_id": "msg-assistant-1",
                "parent_user_message_id": "msg-user-1",
            },
        ],
    )
    session_mgr.save_runtime_state(
        session_id,
        {
            "version": 1,
            "state": "streaming",
            **run_fields,
            "assistant_message_id": "msg-assistant-1",
        },
    )

    pending = client.get(f"/api/bots/{bot_id}/sessions/{session_id}/pending-question")
    assert pending.status_code == 200, pending.text
    assert pending.json() is None

    loaded = client.get(f"/api/bots/{bot_id}/sessions/{session_id}")
    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["messages"][-1]["completion_state"] == "interrupted"
    assert session_mgr.load_runtime_state(session_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_pending_question_query_preserves_active_stream(
    server_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, resume: bool,
) -> None:
    import httpx
    from src.minibot.server.app import create_app
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    monkeypatch.setattr("src.minibot.server.app.AgentManager", lambda **kwargs: manager)
    app = create_app(workdir=server_env["workdir"])
    bot_id = (await manager.create_bot(name="Active Stream Bot"))["bot_id"]
    sessions = manager.sessions_for(bot_id)
    session_id = sessions.create()
    bot = await manager.get_bot(bot_id, session_id)
    paused = asyncio.Event()
    release = asyncio.Event()

    def chunk(content=None, finish_reason=None):
        return SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=content, tool_calls=[]),
            finish_reason=finish_reason,
        )])

    class GatedClient:
        model = "test-model"

        async def create_message_stream_async(self, **kwargs):
            async def chunks():
                yield chunk(content="Partial answer")
                paused.set()
                await release.wait()
                yield chunk(finish_reason="stop")
            return chunks()

    bot.agent.client = GatedClient()
    bot.agent.silent = True
    bot.agent.status_enabled = False
    lock = await manager.session_lock(bot_id, session_id)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        async def generate():
            if resume:
                async with lock:
                    async for _ in bot.stream_existing_messages():
                        pass
            else:
                response = await api.post(f"/api/bots/{bot_id}/stream", json={
                    "session_id": session_id, "prompt": "Say something",
                })
                assert response.status_code == 200, response.text
                sse_events = [
                    line.removeprefix("event: ")
                    for line in response.text.splitlines()
                    if line.startswith("event: ")
                ]
                assert sse_events.index("model_generation_start") < sse_events.index("assistant_delta")
                assert sse_events.index("assistant_delta") < sse_events.index("model_generation_end")
                assert sse_events.index("model_generation_end") < sse_events.index("assistant_end")

        if resume:
            sessions.append_message(session_id, {"role": "user", "content": "Continue"})
            bot.messages = sessions.load(session_id)
        task = asyncio.create_task(generate())
        try:
            await asyncio.wait_for(paused.wait(), timeout=5)
            assert lock.locked()
            before = sessions.load_runtime_state(session_id)
            messages = sessions.load(session_id)
            assert before is not None and before["state"] == "streaming"
            assert before["run_id"]
            manager._clear_bot_cache(bot_id)
            response = await api.get(f"/api/bots/{bot_id}/sessions/{session_id}/pending-question")
            assert response.status_code == 200, response.text
            assert response.json() is None
            assert (bot_id, session_id) not in manager._bots
            assert sessions.load_runtime_state(session_id) == before
            assert sessions.load(session_id) == messages
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=5)
    assert sessions.load_runtime_state(session_id) is None
    assert sessions.load(session_id)[-1]["completion_state"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["complete", "error", "interrupt"])
async def test_detached_stream_owns_session_until_finalized(
    server_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from src.minibot.agent import UserInterruptedError
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    bot_id = (await manager.create_bot(name="Detached stream"))["bot_id"]
    sessions = manager.sessions_for(bot_id)
    session_id = sessions.create()
    bot = await manager.get_bot(bot_id, session_id)
    release = asyncio.Event()
    finalizing = asyncio.Event()
    finish = asyncio.Event()
    producer = None

    async def run(prompt, **kwargs):
        nonlocal producer
        producer = asyncio.current_task()
        await bot.agent._emit({"type": "assistant_start", "message_id": "partial"})
        await release.wait()
        if outcome == "error":
            raise RuntimeError("producer failed")
        if outcome == "interrupt":
            raise UserInterruptedError("cancelled")
        await bot.agent._emit({"type": "assistant_end", "message_id": "partial", "content": "done"})

    set_tap = bot._event_router.set_tap

    async def gate_finalization(tap):
        if tap is None:
            finalizing.set()
            await finish.wait()
        await set_tap(tap)

    monkeypatch.setattr(bot, "_run_once", run)
    monkeypatch.setattr(bot._event_router, "set_tap", gate_finalization)
    reader = bot.stream("start")
    await asyncio.wait_for(anext(reader), 5)
    await reader.aclose()

    saved = sessions.load_runtime_state(session_id)
    assert saved and saved["run_id"]
    foreign = {**saved, "run_id": "other-run", "assistant_message_id": "other-message"}
    manager._clear_bot_cache(bot_id)
    replacement = await manager.get_bot(bot_id, session_id)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            await anext(replacement.stream_existing_messages())
        assert await manager.pending_question_snapshot(bot_id, session_id) is None
        assert sessions.load_runtime_state(session_id) == saved

        sessions.save_runtime_state(session_id, foreign)
        bot.cancel()
        release.set()
        await asyncio.wait_for(finalizing.wait(), 5)
        assert sessions.load_runtime_state(session_id) == foreign
        assert await manager.pending_question_snapshot(bot_id, session_id) is None
        assert sessions.load_runtime_state(session_id) is None

        sessions.save_runtime_state(session_id, saved)
        assert await manager.pending_question_snapshot(bot_id, session_id) is None
        assert sessions.load_runtime_state(session_id) == saved
    finally:
        release.set()
        finish.set()

    assert producer is not None
    if outcome == "error":
        with pytest.raises(RuntimeError, match="producer failed"):
            await asyncio.wait_for(producer, 5)
    else:
        await asyncio.wait_for(producer, 5)
    assert await manager.pending_question_snapshot(bot_id, session_id) is None
    assert sessions.load_runtime_state(session_id) is None


@pytest.mark.asyncio
async def test_detached_stream_pauses_at_question_and_allows_answer_resume(
    server_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    bot_id = (await manager.create_bot(name="Detached question"))["bot_id"]
    sessions = manager.sessions_for(bot_id)
    session_id = sessions.create()
    release = asyncio.Event()
    producer = None

    def chunk(content=None, tool_calls=None, finish_reason=None):
        return SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=content, tool_calls=tool_calls or []),
            finish_reason=finish_reason,
        )])

    class GatedClient:
        model = "test-model"
        calls = 0

        async def create_message_stream_async(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                async def question():
                    yield chunk(content="Preparing")
                    await release.wait()
                    yield chunk(tool_calls=[SimpleNamespace(
                        index=0, id="ask-detached", type="function",
                        function=SimpleNamespace(name="askuserquestion", arguments=json.dumps({
                            "prompt": "Which task?", "options": ["Shipping", "Billing"],
                        })),
                    )])
                    yield chunk(finish_reason="tool_calls")
                return question()

            async def answer():
                yield chunk(content="Resumed")
                yield chunk(finish_reason="stop")
            return answer()

    client = GatedClient()
    get_bot = manager.get_bot

    async def configured_bot(*args, **kwargs):
        bot = await get_bot(*args, **kwargs)
        bot.agent.client = client
        return bot

    monkeypatch.setattr(manager, "get_bot", configured_bot)
    bot = await manager.get_bot(bot_id, session_id)
    run_once = bot._run_once

    async def tracked_run(*args, **kwargs):
        nonlocal producer
        producer = asyncio.current_task()
        return await run_once(*args, **kwargs)

    monkeypatch.setattr(bot, "_run_once", tracked_run)
    reader = bot.stream("Help", stop_on_ask_user_question=True)
    try:
        async for event in reader:
            if event.get("type") == "assistant_delta":
                break
        await reader.aclose()
        manager._clear_bot_cache(bot_id)
        release.set()
        assert producer is not None
        await asyncio.wait_for(asyncio.shield(producer), timeout=1)
        question = await manager.pending_question_snapshot(bot_id, session_id)
        assert question is not None, sessions.load(session_id)
        assert question["question_id"] == "ask-detached"
        events = [event async for event in manager.submit_user_answer_stream(
            bot_id, session_id, {"question_id": "ask-detached", "answer_text": "Shipping"},
        )]
        assert any(event.get("content") == "Resumed" for event in events)
        expected = [
            "model_generation_start", "assistant_start", "assistant_delta",
            "model_generation_end", "assistant_end",
        ]
        resumed_turn = [event for event in events if event["type"] in expected]
        assert [event["type"] for event in resumed_turn] == expected
        assert {event["message_id"] for event in resumed_turn} == {resumed_turn[-1]["message_id"]}
        assert sessions.load_runtime_state(session_id) is None
        assert client.calls == 2
    finally:
        release.set()
        await reader.aclose()
        if producer is not None and not producer.done():
            bot.cancel()
            await asyncio.wait_for(producer, timeout=5)


def test_closing_sync_reader_finalizes_interrupted_stream(
    server_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    bot_id = asyncio.run(manager.create_bot(name="Synchronous stream"))["bot_id"]
    sessions = manager.sessions_for(bot_id)
    session_id = sessions.create()
    bot = asyncio.run(manager.get_bot(bot_id, session_id))

    async def run(prompt, **kwargs):
        await bot.agent._emit({"type": "assistant_start", "message_id": "partial"})
        await asyncio.Event().wait()

    monkeypatch.setattr(bot, "_run_once", run)
    reader = bot.stream_sync("start")
    assert next(reader)["type"] == "assistant_start"
    assert sessions.load_runtime_state(session_id)["run_id"]
    reader.close()
    assert sessions.load_runtime_state(session_id) is None
    assert sessions.load(session_id)[-1]["completion_state"] == "interrupted"


def test_closing_sync_reader_does_not_wait_for_background_tool(
    server_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    bot_id = asyncio.run(manager.create_bot(name="Background tool"))["bot_id"]
    session_id = manager.sessions_for(bot_id).create()
    bot = asyncio.run(manager.get_bot(bot_id, session_id))
    started = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    errors = []

    def background_tool():
        started.set()
        release.wait()

    async def run(prompt, **kwargs):
        await bot.agent._emit({"type": "assistant_start", "message_id": "partial"})
        await asyncio.to_thread(background_tool)

    monkeypatch.setattr(bot, "_run_once", run)

    def consume_and_close():
        reader = bot.stream_sync("start")
        try:
            assert next(reader)["type"] == "assistant_start"
        except BaseException as exc:
            errors.append(exc)
        finally:
            reader.close()
            closed.set()

    consumer = threading.Thread(target=consume_and_close, daemon=True)
    consumer.start()
    try:
        assert started.wait(5)
        assert closed.wait(2), "Closing the reader waited for the background tool"
        assert not errors
    finally:
        release.set()
        consumer.join(timeout=5)
    assert not consumer.is_alive()
    assert manager.sessions_for(bot_id).load_runtime_state(session_id) is None


def test_sync_reader_preserves_keyboard_interrupt(
    server_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    bot_id = asyncio.run(manager.create_bot(name="Interrupted reader"))["bot_id"]
    sessions = manager.sessions_for(bot_id)
    session_id = sessions.create()
    bot = asyncio.run(manager.get_bot(bot_id, session_id))
    producer_loop = None

    def interrupt():
        raise KeyboardInterrupt

    async def run(prompt, **kwargs):
        nonlocal producer_loop
        producer_loop = asyncio.get_running_loop()
        await bot.agent._emit({"type": "assistant_start", "message_id": "partial"})
        await asyncio.Event().wait()

    monkeypatch.setattr(bot, "_run_once", run)
    reader = bot.stream_sync("start")
    assert next(reader)["type"] == "assistant_start"
    assert producer_loop is not None
    producer_loop.call_later(0, interrupt)
    with pytest.raises(KeyboardInterrupt):
        next(reader)
    assert sessions.load_runtime_state(session_id) is None
    assert sessions.load(session_id)[-1]["completion_state"] == "interrupted"


def test_provider_models_can_be_deleted_in_batch(client: TestClient) -> None:
    provider_id = client.post(
        "/api/providers",
        json={
            "name": "Batch Delete Provider",
            "base_url": "https://example.invalid/v1",
            "api_key": "secret-key",
        },
    ).json()["provider_id"]

    imported = client.post(
        f"/api/providers/{provider_id}/models",
        json={"model_names": ["gpt-a", "gpt-b"], "added_via": "manual"},
    )
    assert imported.status_code == 200, imported.text
    imported_models = imported.json()
    model_a = imported_models[0]["model_id"]
    model_b = imported_models[1]["model_id"]

    bot_id = client.post("/api/bots", json={"name": "Delete Model Bot"}).json()["bot_id"]
    put = client.put(
        f"/api/bots/{bot_id}/config",
        json={"chat_model_id": model_a},
    )
    assert put.status_code == 200, put.text

    deleted = client.post(
        f"/api/providers/{provider_id}/models/delete",
        json={"model_ids": [model_a, model_b]},
    )
    assert deleted.status_code == 200, deleted.text
    body = deleted.json()
    assert body["deleted_count"] == 2
    assert set(body["deleted_model_ids"]) == {model_a, model_b}

    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200, dashboard.text
    remaining_ids = {item["model_id"] for item in dashboard.json()["models"]}
    assert model_a not in remaining_ids
    assert model_b not in remaining_ids

    cfg = client.get(f"/api/bots/{bot_id}/config").json()
    assert cfg["chat_ready"] is False
    assert "unavailable" in cfg["chat_disabled_reason"].lower()


def test_bot_subagent_candidates_and_cleanup(client: TestClient, server_env: dict[str, Path]) -> None:
    worker_id = client.post("/api/bots", json={"name": "Worker"}).json()["bot_id"]
    owner_id = client.post("/api/bots", json={"name": "Owner"}).json()["bot_id"]

    put_worker = client.put(
        f"/api/bots/{worker_id}/config",
        json={
            "subagent_exposable": True,
            "subagent_name": "Research Worker",
            "subagent_description": "Collects context before implementation.",
        },
    )
    assert put_worker.status_code == 200, put_worker.text

    candidates = client.get(f"/api/bots/{owner_id}/subagent-candidates")
    assert candidates.status_code == 200, candidates.text
    candidate_ids = {item["bot_id"] for item in candidates.json()}
    assert worker_id in candidate_ids

    attached = client.put(
        f"/api/bots/{owner_id}/config",
        json={"attached_subagent_bot_ids": [worker_id]},
    )
    assert attached.status_code == 200, attached.text

    cfg = client.get(f"/api/bots/{owner_id}/config").json()
    assert cfg["attached_subagent_bot_ids"] == [worker_id]

    from src.minibot.server.manager import AgentManager

    manager = AgentManager(workdir=server_env["workdir"])
    sid = manager.sessions_for(owner_id).create()
    bot = asyncio.run(manager.get_bot(owner_id, sid))
    agent_name = f"bot_{worker_id}"
    assert bot.agent.agent_registry.get(agent_name) is not None
    tool_names = {item["function"]["name"] for item in bot.agent.subagent_executor._get_tools_for_agent(agent_name)}
    assert "Task" not in tool_names
    assert "TeamCreate" not in tool_names

    deleted = client.delete(f"/api/bots/{worker_id}")
    assert deleted.status_code == 200, deleted.text

    cfg_after = client.get(f"/api/bots/{owner_id}/config").json()
    assert cfg_after["attached_subagent_bot_ids"] == []


@pytest.mark.parametrize("operation", ["delete", "regenerate"])
def test_complete_transcript_turns_share_model_pages_and_actions(client, server_env, monkeypatch, operation):
    import json

    from src.minibot.core.model_context import estimate_payload_tokens, prepare_model_request
    from src.minibot.server.manager import AgentManager

    fixture = json.loads((Path(__file__).parent / "fixtures" / "session_turns.json").read_text(encoding="utf-8"))
    transcript = fixture["messages"]
    session_id = client.post("/api/sessions").json()["session_id"]
    sessions = SessionManager(server_env["home"] / "sessions")
    sessions.overwrite(session_id, transcript)

    def ids(messages):
        return [message.get("message_id") for message in messages]

    latest_turn = ["new-user", "wrong-parent", "new-reply", "legacy-latest", None]
    ask_turn = ["ask-user", "question", None, "answer", "answer-reply"]
    visible = sessions.load(session_id)
    assert ids(visible) == ["checkpoint", *ask_turn, *latest_turn]
    answer_index = ids(visible).index("answer")
    partial_ask_turn = [visible[0], *visible[answer_index:]]
    request = prepare_model_request(
        visible, "Rules", None, 16,
        window_tokens=estimate_payload_tokens(("Rules", partial_ask_turn, None)) + 16,
        tool_output_chars=1000,
    )
    assert ids(request.messages) == ["checkpoint", *latest_turn]

    uri = f"/api/bots/default/sessions/{session_id}"
    newest = client.get(uri, params={"limit": 1}).json()
    assert ids(newest["messages"]) == latest_turn
    middle = client.get(uri, params={"limit": 1, "before": newest["next_before"]}).json()
    assert ids(middle["messages"]) == [*ask_turn, "checkpoint"]
    oldest = client.get(uri, params={"limit": 1, "before": middle["next_before"]}).json()
    assert ids(oldest["messages"]) == [None, None, "legacy-reply"]
    assert oldest["next_before"] is None
    full_page = oldest["messages"] + middle["messages"] + newest["messages"]
    assert [message["turn"] for message in full_page] == fixture["hints"]

    for message_id in ("question", "answer-reply", "legacy-reply"):
        assert client.delete(f"{uri}/messages/{message_id}").json()["detail"] == (
            "Turns at or before the latest compaction checkpoint are read-only"
        )
    wrong_parent = f"{uri}/messages/wrong-parent"
    assert client.delete(wrong_parent).json()["detail"] == "Message turn is invalid"
    assert client.post(f"{wrong_parent}/regenerate").json()["detail"] == "Message turn is invalid"

    async def get_bot(self, bot_id, sid):
        class FakeBot:
            async def chat(self, prompt, *, session_id):
                assert prompt == "继续"
                sessions.append_message(session_id, {"role": "user", "content": prompt, "message_id": "retry"})

        assert (bot_id, sid) == ("default", session_id)
        return FakeBot()

    monkeypatch.setattr(AgentManager, "get_bot", get_bot)
    if operation == "delete":
        response = client.delete(f"{uri}/messages/new-reply")
        expected = ids(transcript[:9])
        assert response.json()["deleted_message_ids"] == latest_turn[:-1]
    else:
        response = client.post(f"{uri}/messages/legacy-latest/regenerate")
        expected = [*ids(transcript[:9]), "retry"]
    assert response.status_code == 200, response.text
    returned = response.json()["messages"]
    assert ids(returned) == expected
    assert ids(sessions.load_transcript(session_id)) == expected
    assert [message["turn"] for message in returned] == (
        fixture["hints"][:9] + (["start"] if operation == "regenerate" else [])
    )


def test_session_history_pages_keep_whole_turns_after_compaction(client, server_env, monkeypatch):
    session_id = client.post("/api/sessions").json()["session_id"]
    sessions = SessionManager(server_env["home"] / "sessions")
    sessions.overwrite(session_id, [
        {"role": "system", "content": "规则"},
        {"role": "user", "message_id": "first", "content": "查看原始记录"},
        {"role": "assistant", "message_id": "ask", "content": "选哪一项？"},
        {"role": "tool", "message_id": "tool", "content": "等待确认"},
        {"role": "user", "message_id": "answer", "content": "蓝色", "answer_to_question_id": "call"},
        {"role": "assistant", "message_id": "reply", "content": "已处理", "parent_user_message_id": "answer"},
        {"role": "assistant", "message_id": "summary", "content": "摘要", "is_compaction": True},
        {"role": "user", "message_id": "latest", "content": "继续"},
        {"role": "assistant", "message_id": "latest-reply", "content": "完成"},
    ])
    path = next(sessions.sessions_dir.rglob(f"{session_id}.jsonl"))
    read_text = Path.read_text

    def require_utf8(file, *args, **kwargs):
        if file == path:
            assert kwargs.get("encoding") == "utf-8"
        return read_text(file, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", require_utf8)
    uri = f"/api/bots/default/sessions/{session_id}"
    latest = client.get(uri, params={"limit": 1}).json()
    assert [message["message_id"] for message in latest["messages"]] == ["latest", "latest-reply"]
    cursor = latest["next_before"]
    assert cursor

    sessions.append_message(session_id, {"role": "user", "message_id": "new", "content": "再试一次"})
    older = client.get(f"/api/sessions/{session_id}", params={"limit": 1, "before": cursor}).json()
    assert [message["message_id"] for message in older["messages"]] == [None, "first", "ask", "tool", "answer", "reply", "summary"]
    assert older["messages"][1]["content"] == "查看原始记录"
    assert older["messages"][4]["answer_to_question_id"] == "call"
    assert older["messages"][4]["turn"] == "answer"
    assert older["next_before"] is None
    assert len(client.get(uri).json()["messages"]) == 10
    assert [message["message_id"] for message in sessions.load(session_id)] == ["summary", "latest", "latest-reply", "new"]
    assert client.get(uri, params={"before": "invalid"}).status_code == 400


@pytest.mark.parametrize("operation", ["delete", "regenerate"])
def test_post_compaction_action_preserves_unrelated_original_turns(client, server_env, monkeypatch, operation):
    from src.minibot.server.manager import AgentManager

    session_id = client.post("/api/sessions").json()["session_id"]
    sessions = SessionManager(server_env["home"] / "sessions")
    original = [
        {"role": "user", "message_id": "first", "content": "最早的原文"},
        {"role": "assistant", "message_id": "summary", "content": "旧上下文摘要", "is_compaction": True},
        {"role": "assistant", "message_id": "first-reply", "content": "最早的回复", "parent_user_message_id": "first"},
    ]
    sessions.overwrite(session_id, original + [
        {"role": "user", "message_id": "latest", "content": "最新任务"},
        {"role": "assistant", "message_id": "ask", "content": "选哪一项？", "parent_user_message_id": "latest"},
        {"role": "user", "message_id": "answer", "content": "蓝色", "answer_to_question_id": "call"},
        {"role": "assistant", "message_id": "latest-reply", "content": "完成", "parent_user_message_id": "answer"},
    ])
    uri = f"/api/bots/default/sessions/{session_id}/messages"

    async def get_bot(self, bot_id, sid):
        class FakeBot:
            async def chat(self, prompt, *, session_id):
                assert prompt == "最新任务"
                sessions.append_message(session_id, {"role": "user", "message_id": "retry", "content": prompt})
                sessions.append_message(session_id, {
                    "role": "assistant", "message_id": "retry-reply", "content": "重新完成", "parent_user_message_id": "retry",
                })

        assert (bot_id, sid) == ("default", session_id)
        return FakeBot()

    monkeypatch.setattr(AgentManager, "get_bot", get_bot)
    for message_id in ("summary", "first-reply"):
        assert client.delete(f"{uri}/{message_id}").status_code == 400
    if operation == "delete":
        response = client.delete(f"{uri}/latest-reply")
    else:
        response = client.post(f"{uri}/latest-reply/regenerate")
    assert response.status_code == 200, response.text
    ids = [message["message_id"] for message in response.json()["messages"]]
    expected = ["first", "summary", "first-reply"]
    if operation == "regenerate":
        expected += ["retry", "retry-reply"]
    assert ids == expected
    persisted = client.get(f"/api/sessions/{session_id}").json()["messages"]
    assert [message["message_id"] for message in persisted] == expected
    assert persisted[0]["content"] == "最早的原文"


def test_session_overwrite_failure_keeps_original_text(tmp_path, monkeypatch):
    from src.minibot.session import store

    sessions = SessionManager(tmp_path)
    session_id = sessions.create()
    original = [
        {"role": "user", "content": "原始记录", "message_id": "original"},
        {"role": "assistant", "content": "回复", "message_id": "reply"},
    ]
    sessions.overwrite(session_id, original)
    temporary_file = store.tempfile.NamedTemporaryFile
    dumps = store.json.dumps

    def require_utf8(*args, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        return temporary_file(*args, **kwargs)

    def fail_second_row(value, **kwargs):
        if value["message_id"] == "broken":
            raise OSError("simulated interrupted write")
        return dumps(value, **kwargs)

    monkeypatch.setattr(store.tempfile, "NamedTemporaryFile", require_utf8)
    monkeypatch.setattr(store.json, "dumps", fail_second_row)
    with pytest.raises(OSError, match="interrupted write"):
        sessions.overwrite(session_id, original[:1] + [{"role": "user", "message_id": "broken", "content": "丢失"}])
    assert sessions.load(session_id) == original
    assert not list(tmp_path.rglob("*.tmp"))


def test_trace_joins_precompaction_originals_by_persisted_message_id(server_env, monkeypatch):
    from src.minibot.server import app as server
    from src.minibot.server.manager import AgentManager
    from src.minibot.traces import RunTrace

    manager = AgentManager(workdir=server_env["workdir"])
    trace_dir = server_env["home"] / "traces"
    manager._base_config.trace_dir = trace_dir
    monkeypatch.setattr(server, "AgentManager", lambda **kwargs: manager)
    sessions = manager.sessions_for("default")
    session_id = sessions.create()
    sessions.overwrite(session_id, [
        {"role": "user", "message_id": "old-user", "content": "修复空列"},
        {"role": "assistant", "message_id": "old-reply", "content": "已确认问题"},
        {"role": "assistant", "message_id": "summary", "content": "摘要", "is_compaction": True},
    ])
    trace = RunTrace(trace_dir, session_id, bot_id="default", user_message_id="old-user")
    trace.observe({"type": "assistant_end"}, message_id="old-reply")
    trace.close("completed")
    client = TestClient(server.create_app(workdir=server_env["workdir"]))
    result = client.get(f"/api/bots/default/sessions/{session_id}/trace")
    assert result.status_code == 200, result.text
    (run,) = result.json()["runs"]
    assert run["id"] == trace.run_id
    assert run["title"] == "修复空列"
    assert run["events"][-1]["fields"] == [{"label": "Message", "source": "session", "value": "已确认问题"}]
