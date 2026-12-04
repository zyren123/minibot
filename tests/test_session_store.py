"""Tests for SessionStore JSONL persistence."""

import json
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

from src.minibot.core.model_context import prepare_model_request
from src.minibot.session.store import SessionStore, PREVIEW_MAX_LEN


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "sessions")


def test_append_and_load(store: SessionStore) -> None:
    sid = "abcd1234"
    store.create(sid)
    store.append(sid, {"role": "user", "content": "hello"})
    store.append(sid, {"role": "assistant", "content": "hi"})

    messages = store.load(sid)
    assert len(messages) == 2
    assert messages[0] == {"role": "user", "content": "hello"}
    assert messages[1] == {"role": "assistant", "content": "hi"}


def test_load_nonexistent(store: SessionStore) -> None:
    assert store.load("nonexistent") == []


def test_list_sessions(store: SessionStore) -> None:
    store.create("aaa")
    store.append("aaa", {"role": "user", "content": "first"})
    store.create("bbb")
    store.append("bbb", {"role": "user", "content": "second"})

    sessions = store.list_sessions()
    ids = [s.session_id for s in sessions]
    assert "aaa" in ids
    assert "bbb" in ids
    for s in sessions:
        assert s.message_count >= 1


def test_list_refreshes_metadata_after_external_changes(
    store: SessionStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = SessionStore(tmp_path / "sessions")
    writer.append("edited", {"role": "user", "content": "original"})
    writer.create("untouched")
    assert len(store.list_sessions()) == 2

    read_jsonl = store._read_jsonl
    reads = []

    def track_read(path: Path) -> list[dict]:
        reads.append(path.stem)
        return read_jsonl(path)

    monkeypatch.setattr(store, "_read_jsonl", track_read)
    writer.append("edited", {"role": "assistant", "content": "reply"})
    assert {m.session_id: m.message_count for m in store.list_sessions()} == {"edited": 2, "untouched": 0}
    assert reads == ["edited"]

    writer.overwrite("edited", [{"role": "user", "content": "replacement"}])
    assert {m.session_id: m.preview for m in store.list_sessions()} == {"edited": "replacement", "untouched": ""}
    assert reads == ["edited", "edited"]

    writer.delete("edited")
    writer.create("new")
    assert {m.session_id for m in store.list_sessions()} == {"new", "untouched"}
    assert reads == ["edited", "edited", "new"]


def test_delete_session(store: SessionStore) -> None:
    store.create("del-me")
    store.append("del-me", {"role": "user", "content": "bye"})
    assert store.delete("del-me") is True
    assert store.load("del-me") == []
    assert store.delete("del-me") is False


def test_runtime_sidecar_round_trip(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    read_text = Path.read_text
    named_temporary_file = tempfile.NamedTemporaryFile

    def read_utf8(path, *args, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        return read_text(path, *args, **kwargs)

    def write_utf8(*args, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        return named_temporary_file(*args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_utf8)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", write_utf8)
    store.create("sess-1")
    payload = {
        "version": 1,
        "state": "awaiting_user_answer",
        "assistant_message_id": "msg-assistant-1",
        "pending_question": {"question_id": "ask-1", "prompt": "哪个任务？"},
    }

    store.save_runtime_state("sess-1", payload)

    assert store.load_runtime_state("sess-1") == payload


def test_projection_inserts_tool_results_before_saved_answers(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    read_text = Path.read_text
    named_temporary_file = tempfile.NamedTemporaryFile

    def read_utf8(path, *args, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        return read_text(path, *args, **kwargs)

    def write_utf8(*args, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        return named_temporary_file(*args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_utf8)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", write_utf8)
    earlier = {"role": "user", "message_id": "earlier", "content": "Run"}
    assistant = {
        "role": "assistant", "message_id": "assistant", "content": "继续？",
        "interaction_type": "askuserquestion", "question_id": "question", "question_pending": False,
    }
    answer = {"role": "user", "message_id": "answer", "content": "是", "answer_to_question_id": "question"}
    results = [
        {"role": "tool", "message_id": "before", "tool_call_id": "before", "content": "前"},
        {"role": "tool", "message_id": "after", "tool_call_id": "after", "content": "后"},
    ]
    later = {"role": "assistant", "message_id": "later", "content": "Done"}
    marker = {"role": "assistant", "message_id": "marker", "content": "Summary", "is_compaction": True}
    store.overwrite("question", [earlier, assistant, answer, later])

    snapshot = [marker, assistant, *results, answer, later]
    store.project_durable_messages("question", snapshot)
    store.project_durable_messages("question", snapshot)

    assert store.load_transcript("question") == [earlier, assistant, *results, answer, later, marker]


@pytest.mark.parametrize(
    ("call_ids", "answer_ids", "result_ids"),
    [
        pytest.param(["one", "two"], ["question"], ["one"], id="partial"),
        pytest.param(["one", "two"], ["question"], ["two", "one"], id="wrong-order"),
        pytest.param(["one", "one"], ["question"], ["one", "one"], id="duplicate-call"),
        pytest.param(["one"], ["unrelated"], ["one"], id="unlinked-answer"),
        pytest.param(["one"], ["question", "unrelated"], ["one"], id="extra-answer"),
        pytest.param(["one"], ["question"], ["one", "two"], id="extra-result"),
        pytest.param([None], ["question"], ["tool-call-1"], id="generated-id-is-not-advertised"),
    ],
)
def test_model_request_keeps_partial_and_ambiguous_question_batches(
    store: SessionStore, call_ids, answer_ids, result_ids,
) -> None:
    assistant = {
        "role": "assistant", "message_id": "assistant", "content": "Continue?",
        "interaction_type": "askuserquestion", "question_id": "question", "question_pending": False,
        "tool_calls": [{"id": call_id, "name": "work", "arguments": "{}"} for call_id in call_ids],
    }
    answers = [
        {"role": "user", "message_id": f"answer-{index}", "content": "Yes", "answer_to_question_id": answer_id}
        for index, answer_id in enumerate(answer_ids)
    ]
    results = [
        {"role": "tool", "message_id": f"result-{index}", "content": "Done", "tool_call_id": result_id}
        for index, result_id in enumerate(result_ids)
    ]
    store.overwrite("question", [assistant, *answers, *results])

    history = store.load("question")
    request = prepare_model_request(history, "", None, 100, window_tokens=1000, tool_output_chars=100)
    assert request.messages == store.load_transcript("question")


def test_update_message_rewrites_matching_message(store: SessionStore) -> None:
    store.create("sess-1")
    store.append("sess-1", {"role": "assistant", "message_id": "msg-a", "content": "hel"})

    store.update_message("sess-1", "msg-a", lambda item: {**item, "content": "hello"})

    assert store.load("sess-1")[0]["content"] == "hello"


def test_update_message_preserves_records_before_last_compaction(store: SessionStore) -> None:
    store.create("sess-1")
    store.append("sess-1", {"role": "user", "message_id": "msg-user-1", "content": "before compact"})
    store.append(
        "sess-1",
        {
            "role": "assistant",
            "message_id": "msg-compact",
            "content": "**[SYSTEM: Context Compacted]**",
            "is_compaction": True,
        },
    )
    store.append("sess-1", {"role": "assistant", "message_id": "msg-a", "content": "hel"})

    store.update_message("sess-1", "msg-a", lambda item: {**item, "content": "hello"})

    path = store._find_path("sess-1")
    assert path is not None
    raw_messages = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert raw_messages[0]["message_id"] == "msg-user-1"
    assert raw_messages[1]["message_id"] == "msg-compact"
    assert raw_messages[2]["content"] == "hello"
    assert store.load("sess-1") == raw_messages[1:]


def test_delete_session_also_removes_runtime_sidecar(store: SessionStore) -> None:
    store.create("sess-1")
    store.save_runtime_state("sess-1", {"version": 1, "state": "streaming"})
    runtime_path = store.runtime_state_path("sess-1")
    assert runtime_path is not None
    assert runtime_path.exists()

    assert store.delete("sess-1") is True
    assert not runtime_path.exists()


def test_session_meta_preview(store: SessionStore) -> None:
    sid = "prev"
    store.create(sid)
    long_text = "x" * 100
    store.append(sid, {"role": "user", "content": long_text})

    sessions = store.list_sessions()
    meta = next(s for s in sessions if s.session_id == sid)
    assert len(meta.preview) <= PREVIEW_MAX_LEN
    assert meta.preview.endswith("...")


def test_date_subdir_structure(store: SessionStore) -> None:
    sid = "dated"
    dt = datetime(2026, 3, 13, 10, 30)
    path = store.create(sid, date=dt)
    assert "2026/03/13" in str(path)
    assert path.name == "dated.jsonl"


def test_jsonl_format(store: SessionStore) -> None:
    sid = "fmt"
    store.create(sid)
    msg = {"role": "user", "content": "test 中文"}
    store.append(sid, msg)

    path = store._find_path(sid)
    assert path is not None
    raw = path.read_text(encoding="utf-8").strip()
    assert json.loads(raw) == msg
