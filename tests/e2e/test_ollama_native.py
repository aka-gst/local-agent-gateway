"""Deterministic coverage for the native Ollama ``/api/chat`` route.

Every case drives the FastAPI app in-process through ``httpx.MockTransport``:
no sockets, no model, no wall-clock dependence.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl

from local_agent_gateway.app import _normalize_ollama_messages, create_app
from local_agent_gateway.config import Settings

TOKEN = "test-token-at-least-sixteen-characters"
MODEL = "local-test-model"
SSE_PREFIX = "data: "

pytestmark = pytest.mark.api


def _settings(*, ollama_base_url: str = "http://127.0.0.1:11434/v1") -> Settings:
    return Settings(
        bearer_token=TOKEN,
        allowed_backends="ollama,mlx",
        allowed_models=MODEL,
        ollama_base_url=HttpUrl(ollama_base_url),
        upstream_timeout_seconds=1,
    )


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _sse_events(body: bytes) -> list[str]:
    return [line[len(SSE_PREFIX):] for line in body.decode("utf-8").splitlines() if line.startswith(SSE_PREFIX)]


def _ndjson_body(*chunks: dict[str, Any]) -> str:
    return "".join(json.dumps(chunk) + "\n" for chunk in chunks)


def _post(client: TestClient, payload: dict[str, Any]) -> httpx.Response:
    return client.post("/v1/chat/completions", headers=_auth(), json=payload)


# --- _normalize_ollama_messages -------------------------------------------------


def test_normalize_flattens_openai_multipart_content_without_mutating_the_input() -> None:
    messages: list[Any] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "first"},
                {"type": "input_text", "text": "second"},
                {"type": "image_url", "image_url": {"url": "http://127.0.0.1/image.png"}},
                "bare string",
                {"type": "output_text", "text": "third"},
                {"text": "untyped"},
            ],
        },
    ]

    normalized = _normalize_ollama_messages(messages)

    assert normalized == [{"role": "user", "content": "first\nsecond\nbare string\nthird\nuntyped"}]
    assert messages[0]["content"][0] == {"type": "text", "text": "first"}


def test_normalize_defaults_missing_content_and_skips_non_message_entries() -> None:
    assert _normalize_ollama_messages(
        [
            {"role": "user", "content": None},
            {"role": "user", "content": 42},
            {"role": "assistant", "content": ["a", "b"]},
            "not-a-message",
            {"role": "assistant", "content": "plain"},
        ]
    ) == [
        {"role": "user", "content": ""},
        {"role": "user", "content": "42"},
        {"role": "assistant", "content": "a\nb"},
        {"role": "assistant", "content": "plain"},
    ]


def test_normalize_passes_through_a_non_list_payload() -> None:
    assert _normalize_ollama_messages({"role": "user"}) == {"role": "user"}


# --- streaming NDJSON -> OpenAI SSE --------------------------------------------


def test_ollama_stream_uses_native_chat_and_translates_ndjson_to_openai_sse() -> None:
    captured: dict[str, Any] = {}
    ndjson = _ndjson_body(
        {"model": MODEL, "message": {"role": "assistant", "content": "Hello"}, "done": False},
        {"model": MODEL, "message": {"role": "assistant", "content": " world"}, "done": False},
        {"model": MODEL, "message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "length"},
    )

    def upstream(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = json.loads(request.content)
        return httpx.Response(200, content=ndjson, headers={"content-type": "application/x-ndjson"})

    app = create_app(_settings(), httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = _post(
            client,
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                "stream": True,
                "temperature": 0.2,
                "top_p": 0.9,
                "seed": 7,
                "max_tokens": 64,
                "stop": "STOP",
            },
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(response.content)
    assert events[-1] == "[DONE]"

    chunks = [json.loads(event) for event in events[:-1]]
    assert all(chunk["object"] == "chat.completion.chunk" for chunk in chunks)
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": "Hello"}
    assert chunks[1]["choices"][0]["delta"] == {"content": " world"}
    assert chunks[-1]["choices"][0]["delta"] == {}
    assert chunks[-1]["choices"][0]["finish_reason"] == "length"

    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    assert captured["json"] == {
        "model": MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "think": False,
        "options": {
            "temperature": 0.2,
            "top_p": 0.9,
            "seed": 7,
            "num_predict": 64,
            "stop": ["STOP"],
        },
    }


def test_ollama_stream_accepts_a_stop_list_and_defaults_finish_reason_to_stop() -> None:
    captured: dict[str, Any] = {}

    def upstream(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            content=_ndjson_body({"message": {"role": "assistant", "content": "ok"}, "done": True}),
            headers={"content-type": "application/x-ndjson"},
        )

    app = create_app(_settings(ollama_base_url="http://127.0.0.1:11434"), httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = _post(client, {"model": MODEL, "messages": [], "stream": True, "stop": ["A", "B"]})

    assert response.status_code == 200
    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    assert captured["json"]["options"] == {"stop": ["A", "B"]}

    events = _sse_events(response.content)
    assert events[-1] == "[DONE]"
    assert json.loads(events[-2])["choices"][0]["finish_reason"] == "stop"


def test_ollama_stream_skips_a_malformed_ndjson_line_and_still_completes() -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        body = (
            json.dumps({"message": {"role": "assistant", "content": "before"}, "done": False})
            + "\nnot-json\n"
            + json.dumps({"message": {"role": "assistant", "content": "after"}, "done": True, "done_reason": "stop"})
            + "\n"
        )
        return httpx.Response(200, content=body, headers={"content-type": "application/x-ndjson"})

    app = create_app(_settings(), httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = _post(client, {"model": MODEL, "messages": [], "stream": True})

    assert response.status_code == 200
    events = _sse_events(response.content)
    assert events[-1] == "[DONE]"
    contents = [json.loads(event)["choices"][0]["delta"].get("content") for event in events[:-1]]
    assert contents[0] == "before"
    assert "after" in contents


@pytest.mark.xfail(reason="the native NDJSON route has no truncated-stream detection yet", strict=True)
def test_ollama_stream_without_a_done_marker_reports_an_interrupted_stream() -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        body = json.dumps({"message": {"role": "assistant", "content": "partial"}, "done": False}) + "\n"
        return httpx.Response(200, content=body, headers={"content-type": "application/x-ndjson"})

    app = create_app(_settings(), httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = _post(client, {"model": MODEL, "messages": [], "stream": True})

    assert b"upstream stream interrupted" in response.content
    assert response.content.endswith(b"data: [DONE]\n\n")


# --- non-streaming native mapping ----------------------------------------------


def test_ollama_non_stream_maps_usage_and_passes_tool_calls_through() -> None:
    captured: dict[str, Any] = {}
    tool_calls: list[dict[str, Any]] = [{"function": {"name": "get_time", "arguments": {"zone": "UTC"}}}]

    def upstream(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "message": {"role": "assistant", "content": "", "tool_calls": tool_calls},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 11,
                "eval_count": 4,
            },
        )

    app = create_app(_settings(), httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = _post(
            client,
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": "what time is it"}],
                "tools": [{"type": "function", "function": {"name": "get_time"}}],
                "temperature": 0.1,
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "", "tool_calls": tool_calls}
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert body["usage"] == {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15}

    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    assert captured["json"] == {
        "model": MODEL,
        "messages": [{"role": "user", "content": "what time is it"}],
        "stream": False,
        "think": False,
        "tools": [{"type": "function", "function": {"name": "get_time"}}],
        "options": {"temperature": 0.1},
    }


def test_ollama_non_stream_defaults_usage_to_zero_and_uses_the_done_reason() -> None:
    def upstream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "message": {"role": "assistant", "content": "plain"},
                "done": True,
                "done_reason": "length",
            },
        )

    app = create_app(_settings(), httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = _post(client, {"model": MODEL, "messages": []})

    assert response.status_code == 200
    body = response.json()
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "plain"}
    assert body["choices"][0]["finish_reason"] == "length"
    assert body["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def test_ollama_non_stream_rejects_a_native_payload_without_a_message() -> None:
    app = create_app(
        _settings(),
        httpx.MockTransport(lambda _: httpx.Response(200, json={"model": MODEL, "done": True})),
    )
    with TestClient(app) as client:
        response = _post(client, {"model": MODEL, "messages": []})

    assert response.status_code == 502
    assert response.json()["error"]["message"] == "invalid upstream response"


# --- boundary: MLX keeps the OpenAI-compatible route --------------------------


def test_mlx_stream_keeps_the_openai_compatible_upstream_and_omits_think() -> None:
    captured: dict[str, Any] = {}

    def upstream(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n',
        )

    app = create_app(_settings(), httpx.MockTransport(upstream))
    with TestClient(app) as client:
        response = _post(
            client,
            {"backend": "mlx", "model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )

    assert response.status_code == 200
    assert captured["url"] == "http://127.0.0.1:8080/v1/chat/completions"
    assert "think" not in captured["json"]
