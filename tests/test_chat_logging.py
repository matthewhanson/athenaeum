"""Chat logging: one JSON line per question, answer, error and rejection (server.log_event)."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from starlette.testclient import TestClient

from athenaeum import agent as agent_module
from athenaeum.server import clip, create_app, last_user_text, stream_errors


def events(out: str) -> list[dict[str, Any]]:
    lines = [json.loads(line) for line in out.splitlines() if line.startswith('{"event"')]
    return [e for e in lines if e["event"] != "mcp_tool_call"]


def test_last_user_text_takes_the_latest_question() -> None:
    messages = [
        {"role": "user", "parts": [{"type": "text", "text": "first"}]},
        {"role": "assistant", "parts": [{"type": "text", "text": "answer"}]},
        {"role": "user", "parts": [{"type": "text", "text": "who is"}, {"type": "file"}]},
    ]
    assert last_user_text(messages) == "who is"
    assert last_user_text([]) == ""


def test_clip() -> None:
    assert clip("short", 10) == "short"
    assert clip("x" * 15, 10) == "x" * 10 + "… [5 more]"


def test_stream_errors() -> None:
    chunk = (
        'data: {"type":"text-delta","delta":"hi"}\n\ndata: {"type":"error","errorText":"boom"}\n\n'
    )
    assert stream_errors(chunk) == ["boom"]
    assert stream_errors(chunk.encode()) == ["boom"]
    assert stream_errors('data: {"type":"text-delta","delta":"an error"}\n\n') == []


async def answer(messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[Any]:
    # first a tool call, then the answer once the tool has returned
    if len(messages) == 1:
        yield {0: DeltaToolCall(name="lookup_name", json_args='{"name": "Andraax"}')}
    else:
        yield "Well met, "
        yield "seeker."


async def fail(_messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str]:
    raise RuntimeError("model unavailable")
    yield ""  # an async generator


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def make(model_fn: Any) -> TestClient:
        (tmp_path / "andraax.md").write_text("---\nid: andraax\nname: Andraax\n---\nSpeak.\n")
        monkeypatch.setenv("ATHENAEUM_INDEX", str(tmp_path / "no-index"))
        monkeypatch.setenv("ATHENAEUM_PERSONAS", str(tmp_path))
        monkeypatch.setenv("ATHENAEUM_NO_AUTH", "1")

        def lookup_name(name: str) -> str:
            return f"{name}: a Loremaster."

        # a stand-in model and tool: no index or API key needed
        def build(*_args: Any, **_kwargs: Any) -> Agent[None, str]:
            return Agent(FunctionModel(stream_function=model_fn), tools=[lookup_name])

        monkeypatch.setattr(agent_module, "build_agent", build)
        return TestClient(create_app())

    return make


BODY = {
    "id": "chat-1",
    "trigger": "submit-message",
    "messages": [{"id": "m1", "role": "user", "parts": [{"type": "text", "text": "Who are you?"}]}],
}


def test_question_and_answer_are_logged(client: Any, capsys: pytest.CaptureFixture[str]) -> None:
    with client(answer) as c:
        r = c.post("/api/chat?persona=andraax", json=BODY)
    assert r.status_code == 200
    logged = events(capsys.readouterr().out)
    question, answered = logged
    assert question["event"] == "chat_question"
    assert question["question"] == "Who are you?"
    assert question["persona"] == "andraax" and question["chat"] == "chat-1"
    assert answered["event"] == "chat_answer"
    assert answered["answer"] == "Well met, seeker."
    assert answered["tools"] == [{"tool": "lookup_name", "args": {"name": "Andraax"}}]
    assert answered["model_requests"] == 2


def test_errors_shown_to_the_reader_are_logged(
    client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    with client(fail) as c:
        r = c.post("/api/chat?persona=andraax", json=BODY)
    assert r.status_code == 200  # the error travels inside the stream
    logged = events(capsys.readouterr().out)
    assert [e["event"] for e in logged] == ["chat_question", "chat_error"]
    assert "model unavailable" in logged[1]["error"]


def test_rejections_are_logged(client: Any, capsys: pytest.CaptureFixture[str]) -> None:
    with client(answer) as c:
        assert c.post("/api/chat?persona=nobody", json=BODY).status_code == 404
        assert c.post("/api/chat?persona=andraax", content=b"not json").status_code == 400
    logged = events(capsys.readouterr().out)
    assert [(e["event"], e["status"]) for e in logged] == [
        ("chat_rejected", 404),
        ("chat_rejected", 400),
    ]
