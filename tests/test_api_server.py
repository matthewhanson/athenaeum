"""
Tests for the API server module.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from athenaeum.api_server import app


@pytest.fixture
def mock_index_dir(tmp_path, monkeypatch):
    # Create fake index directory
    index_dir = tmp_path / "index"
    index_dir.mkdir()
    (index_dir / "faiss.index").write_text("dummy")
    # Set environment variable before app is loaded
    monkeypatch.setenv("ATHENAEUM_INDEX_DIR", str(index_dir))
    return index_dir


@pytest.fixture
def client(mock_index_dir):  # noqa: ARG001
    # Create a test client for FastAPI (with mock index dir set)
    return TestClient(app)


@patch("athenaeum.api_server.get_index_dir")
def test_health_check(_mock_dir, client):  # noqa: ARG001
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@patch("athenaeum.api_server.get_index_dir")
def test_list_models(_mock_dir, client):  # noqa: ARG001
    response = client.get("/models")
    assert response.status_code == 200
    assert response.json()["object"] == "list"
    assert len(response.json()["data"]) > 0
    assert response.json()["data"][0]["id"] == "athenaeum-index-retrieval"


@patch("athenaeum.api_server.get_index_dir")
@patch("athenaeum.api_server.retrieve_context")
def test_search_endpoint(mock_retrieve, mock_dir, client, mock_index_dir):
    # Setup mock
    mock_dir.return_value = mock_index_dir
    mock_retrieve.return_value = [
        {"content": "test content", "metadata": {"path": "doc1.txt", "score": 0.9}}
    ]

    # Test endpoint
    response = client.post("/search", json={"query": "test", "limit": 1})
    assert response.status_code == 200
    result = response.json()

    # Verify structure
    assert result["object"] == "list"
    assert len(result["data"]) == 1
    assert result["data"][0]["id"] == "doc1.txt"
    assert result["data"][0]["content"] == "test content"
    assert result["model"] == "athenaeum-index-retrieval"


@patch("athenaeum.api_server.get_index_dir")
@patch("openai.OpenAI")
def test_chat_endpoint(mock_openai, mock_dir, client, mock_index_dir, monkeypatch):
    # /chat runs an OpenAI tool-calling loop; a reply without tool calls ends it at once.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CHAT_SYSTEM_PROMPT_DIR", str(mock_index_dir))  # no classification prompt
    mock_dir.return_value = mock_index_dir
    reply = MagicMock()
    reply.choices = [MagicMock(finish_reason="stop")]
    reply.choices[0].message.tool_calls = None
    reply.choices[0].message.content = "test answer"
    reply.usage.prompt_tokens, reply.usage.completion_tokens, reply.usage.total_tokens = 10, 5, 15
    mock_openai.return_value.chat.completions.create.return_value = reply

    response = client.post(
        "/chat",
        json={"messages": [{"role": "user", "content": "test question"}], "model": "test-model"},
    )
    assert response.status_code == 200
    result = response.json()

    assert result["object"] == "chat.completion"
    assert result["model"] == "test-model"
    assert len(result["choices"]) == 1
    assert result["choices"][0]["message"]["role"] == "assistant"
    assert result["choices"][0]["message"]["content"] == "test answer"
    assert result["tool_calls_made"] == 0


@patch("athenaeum.api_server.get_index_dir")
@patch("athenaeum.api_server.retrieve_context")
def test_search_endpoint_long_content(mock_retrieve, mock_dir, client, mock_index_dir):
    # Setup mock
    mock_dir.return_value = mock_index_dir
    mock_retrieve.return_value = [
        {
            "content": "a very long test content that should be truncated for the snippet",
            "metadata": {"path": "doc1.txt", "score": 0.9},
        }
    ]

    # Test endpoint
    response = client.post("/search", json={"query": "test", "limit": 1})
    assert response.status_code == 200
    result = response.json()

    # Verify structure
    assert result["object"] == "list"
    assert len(result["data"]) == 1
    assert result["data"][0]["id"] == "doc1.txt"
