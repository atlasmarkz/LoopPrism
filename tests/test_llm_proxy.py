"""LLM API capture proxy: passthrough fidelity, parsing, timing, storage."""

import asyncio
import gzip
import json
import threading
import time

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from loopprism.api.app import create_app
from loopprism.proxy.llm_capture import (
    ResponseTap,
    SSEParser,
    extract_session_id,
)
from loopprism.proxy.llm_proxy import LLMCaptureSettings, LLMProxy
from loopprism.proxy.server import ProxyServer


def sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def oai_sse(data) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data)
    return f"data: {payload}\n\n".encode()


# ---------------------------------------------------------------------------
# Fake upstream (a real HTTP server so streaming/timing are real)
# ---------------------------------------------------------------------------


class FakeUpstream:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        # path -> async generator factory (for streams) or (status, body, headers)
        self.script: dict = {}

    async def handle(self, request: Request) -> Response:
        body = await request.body()
        self.requests.append(
            {
                "path": request.url.path,
                "query": request.url.query,
                "headers": {k: v for k, v in request.headers.items()},
                "body": body,
            }
        )
        item = self.script[request.url.path]
        if callable(item):
            return StreamingResponse(
                item(), media_type="text/event-stream"
            )
        status, content, headers = item
        return Response(content, status_code=status, headers=headers)


@pytest.fixture
def upstream():
    fake = FakeUpstream()
    app = Starlette(
        routes=[
            Route(
                "/{path:path}",
                fake.handle,
                methods=["GET", "POST"],
            )
        ]
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 5
    while not server.started and time.time() < deadline:
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    fake.url = f"http://127.0.0.1:{port}"
    yield fake
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
async def llm(collector, upstream):
    proxy = LLMProxy(
        collector,
        LLMCaptureSettings(
            upstreams={
                "anthropic": upstream.url,
                "openai": upstream.url,
                "chatgpt": upstream.url + "/backend-api/codex",
            }
        ),
    )
    await proxy.start()
    yield proxy
    await proxy.close()


@pytest.fixture
async def client(llm):
    from starlette.applications import Starlette as S

    app = S(routes=llm.routes())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy"
    ) as c:
        yield c


async def only_call(collector, llm):
    await llm.drain()
    calls, total = await collector.list_llm_calls()
    assert total == 1
    return calls[0]


ANTHROPIC_REQUEST = {
    "model": "claude-sonnet-5-5",
    "max_tokens": 1024,
    "stream": True,
    "system": [{"type": "text", "text": "You are helpful."}],
    "tools": [{"name": "Bash", "description": "run", "input_schema": {}}],
    "messages": [{"role": "user", "content": "hi"}],
    "metadata": {"user_id": "user_abc_account_x_session_1234-abcd-5678-ef90"},
}

ANTHROPIC_HEADERS = {
    "x-api-key": "sk-ant-test-123",
    "authorization": "Bearer oauth-token",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "claude-code-20250219",
    "x-claude-code-session-id": "11111111-2222-3333-4444-555555555555",
    "content-type": "application/json",
}


def anthropic_stream(delay_think=0.15, delay_text=0.1):
    async def gen():
        yield sse("message_start", {
            "type": "message_start",
            "message": {
                "id": "msg_1", "type": "message", "role": "assistant",
                "model": "claude-sonnet-5-5-20260101",
                "usage": {
                    "input_tokens": 100, "output_tokens": 1,
                    "cache_read_input_tokens": 5000,
                    "cache_creation_input_tokens": 300,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 100,
                        "ephemeral_1h_input_tokens": 200,
                    },
                },
            },
        })
        yield sse("ping", {"type": "ping"})
        yield sse("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        })
        yield sse("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "hmm"},
        })
        await asyncio.sleep(delay_think)
        yield sse("content_block_stop", {"type": "content_block_stop", "index": 0})
        yield sse("content_block_start", {
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "text", "text": ""},
        })
        yield sse("content_block_delta", {
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "text_delta", "text": "Hello"},
        })
        await asyncio.sleep(delay_text)
        yield sse("content_block_delta", {
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "text_delta", "text": " world"},
        })
        yield sse("content_block_stop", {"type": "content_block_stop", "index": 1})
        yield sse("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 50},
        })
        yield sse("message_stop", {"type": "message_stop"})
    return gen


async def collect_stream_bytes(stream_fn) -> bytes:
    return b"".join([c async for c in stream_fn()])


# ---------------------------------------------------------------------------
# Anthropic
# ---------------------------------------------------------------------------


class TestAnthropic:
    async def test_streaming_passthrough_and_capture(
        self, client, upstream, llm, collector
    ):
        upstream.script["/v1/messages"] = anthropic_stream()
        expected = await collect_stream_bytes(anthropic_stream())

        req_body = json.dumps(ANTHROPIC_REQUEST).encode()
        r = await client.post(
            "/v1/messages", content=req_body, headers=ANTHROPIC_HEADERS
        )

        # Agent sees the upstream bytes, untouched.
        assert r.status_code == 200
        assert r.content == expected
        # Upstream saw the agent's body and auth headers untouched.
        seen = upstream.requests[0]
        assert seen["body"] == req_body
        assert seen["headers"]["x-api-key"] == "sk-ant-test-123"
        assert seen["headers"]["authorization"] == "Bearer oauth-token"
        assert seen["headers"]["anthropic-beta"] == "claude-code-20250219"

        call = await only_call(collector, llm)
        assert call["provider"] == "anthropic"
        assert call["endpoint"] == "/v1/messages"
        assert call["model"] == "claude-sonnet-5-5-20260101"
        assert call["status"] == "ok" and call["status_code"] == 200
        assert call["stream"] is True
        assert call["stop_reason"] == "end_turn"
        assert call["request_id"] == "msg_1"
        assert call["input_tokens"] == 100
        assert call["output_tokens"] == 50
        assert call["cache_read_tokens"] == 5000
        assert call["cache_write_tokens"] == 100
        assert call["cache_write_1h_tokens"] == 200
        assert call["cost_usd"] and call["cost_usd"] > 0
        assert call["session_id"] == "11111111-2222-3333-4444-555555555555"
        assert call["session_id_source"] == "header:x-claude-code-session-id"
        # Timing: thinking ~150ms, answer ~100ms, ttft before the first
        # token arrives, total covers everything.
        assert 120 <= call["thinking_ms"] < 600
        assert 80 <= call["answer_ms"] < 600
        assert call["ttft_ms"] is not None
        assert 0 <= call["ttft_ms"] < call["total_ms"]
        assert call["total_ms"] >= 240
        assert call["output_tokens_per_s"] > 0
        assert call["first_byte_ms"] <= call["ttft_ms"]
        assert call["request_stats"]["tool_count"] == 1
        assert call["request_stats"]["content_blocks"] == ["thinking", "text"]
        assert call["request_headers"]["anthropic-beta"] == "claude-code-20250219"
        # No credentials are stored.
        stored = json.dumps(call["request_headers"])
        assert "sk-ant" not in stored and "oauth-token" not in stored

        full = await collector.get_llm_call(call["id"])
        assert full["request"]["system"] == ANTHROPIC_REQUEST["system"]
        assert full["request"]["tools"] == ANTHROPIC_REQUEST["tools"]
        assert full["request"]["messages"] == ANTHROPIC_REQUEST["messages"]

    async def test_non_streaming(self, client, upstream, llm, collector):
        payload = json.dumps({
            "id": "msg_2", "type": "message", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 10, "output_tokens": 20,
                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 40,
            },
        }).encode()
        upstream.script["/v1/messages"] = (
            200, payload, {"content-type": "application/json", "request-id": "req_9"}
        )
        body = {**ANTHROPIC_REQUEST, "stream": False}
        r = await client.post(
            "/v1/messages", json=body, headers=ANTHROPIC_HEADERS
        )
        assert r.content == payload
        assert r.headers["request-id"] == "req_9"

        call = await only_call(collector, llm)
        assert call["stream"] is False
        assert call["model"] == "claude-opus-5-5"
        assert call["input_tokens"] == 10 and call["output_tokens"] == 20
        # Without a TTL breakdown, writes count as 5-minute writes.
        assert call["cache_write_tokens"] == 40
        assert call["cache_write_1h_tokens"] is None
        assert call["request_id"] == "req_9"
        assert call["ttft_ms"] is None and call["thinking_ms"] is None
        assert call["total_ms"] > 0

    async def test_upstream_error_passes_through(
        self, client, upstream, llm, collector
    ):
        err = json.dumps({
            "type": "error",
            "error": {"type": "rate_limit_error", "message": "slow down"},
        }).encode()
        upstream.script["/v1/messages"] = (
            429, err, {"content-type": "application/json", "retry-after": "7"}
        )
        r = await client.post(
            "/v1/messages", json=ANTHROPIC_REQUEST, headers=ANTHROPIC_HEADERS
        )
        assert r.status_code == 429
        assert r.content == err
        assert r.headers["retry-after"] == "7"
        call = await only_call(collector, llm)
        assert call["status"] == "error" and call["status_code"] == 429
        assert call["error_type"] == "rate_limit_error"
        assert call["error_message"] == "slow down"

    async def test_unreachable_upstream_is_502_and_recorded(
        self, client, upstream, llm, collector
    ):
        llm.settings.upstreams["anthropic"] = "http://127.0.0.1:9"
        r = await client.post(
            "/v1/messages", json=ANTHROPIC_REQUEST, headers=ANTHROPIC_HEADERS
        )
        assert r.status_code == 502
        call = await only_call(collector, llm)
        assert call["status"] == "error"
        assert call["error_type"] == "transport_error"

    async def test_gzip_response_forwarded_raw_and_parsed(
        self, upstream, llm, collector
    ):
        raw = gzip.compress(await collect_stream_bytes(anthropic_stream(0, 0)))

        upstream.script["/v1/messages"] = (
            200, raw,
            {"content-type": "text/event-stream", "content-encoding": "gzip"},
        )
        from starlette.applications import Starlette as S

        app = S(routes=llm.routes())
        # httpx would transparently decode gzip, so compare on the wire.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://p"
        ) as c:
            async with c.stream(
                "POST", "/v1/messages", json=ANTHROPIC_REQUEST,
                headers={**ANTHROPIC_HEADERS, "accept-encoding": "gzip"},
            ) as r:
                assert r.headers["content-encoding"] == "gzip"
                wire = b"".join([c async for c in r.aiter_raw()])
        assert wire == raw
        call = await only_call(collector, llm)
        assert call["output_tokens"] == 50
        assert call["input_tokens"] == 100

    async def test_count_tokens_forwarded_not_recorded(
        self, client, upstream, llm, collector
    ):
        upstream.script["/v1/messages/count_tokens"] = (
            200, b'{"input_tokens": 5}', {"content-type": "application/json"}
        )
        r = await client.post(
            "/v1/messages/count_tokens",
            json={"messages": []},
            headers=ANTHROPIC_HEADERS,
        )
        assert r.json() == {"input_tokens": 5}
        await llm.drain()
        _, total = await collector.list_llm_calls()
        assert total == 0

    async def test_prefixed_route_and_query(
        self, client, upstream, llm, collector
    ):
        upstream.script["/v1/messages"] = anthropic_stream(0, 0)
        r = await client.post(
            "/llm/anthropic/v1/messages?beta=true",
            json=ANTHROPIC_REQUEST,
            headers=ANTHROPIC_HEADERS,
        )
        assert r.status_code == 200
        assert upstream.requests[0]["query"] == "beta=true"
        call = await only_call(collector, llm)
        assert call["endpoint"] == "/v1/messages"

    async def test_unknown_provider_404(self, client):
        r = await client.post("/llm/nope/v1/messages", json={})
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# OpenAI
# ---------------------------------------------------------------------------


def responses_stream(delay=0.1):
    async def gen():
        yield oai_sse({
            "type": "response.created",
            "response": {"id": "resp_1", "model": "gpt-5.3-codex"},
        })
        yield oai_sse({
            "type": "response.output_item.added", "output_index": 0,
            "item": {"type": "reasoning"},
        })
        yield oai_sse({
            "type": "response.reasoning_summary_text.delta", "output_index": 0,
            "delta": "thinking",
        })
        await asyncio.sleep(delay)
        yield oai_sse({
            "type": "response.output_item.done", "output_index": 0,
            "item": {"type": "reasoning"},
        })
        yield oai_sse({
            "type": "response.output_item.added", "output_index": 1,
            "item": {"type": "message"},
        })
        yield oai_sse({
            "type": "response.output_text.delta", "output_index": 1,
            "delta": "Hi",
        })
        await asyncio.sleep(delay)
        yield oai_sse({
            "type": "response.output_text.delta", "output_index": 1,
            "delta": " there",
        })
        yield oai_sse({
            "type": "response.output_item.done", "output_index": 1,
            "item": {"type": "message"},
        })
        yield oai_sse({
            "type": "response.completed",
            "response": {
                "id": "resp_1", "model": "gpt-5.3-codex", "status": "completed",
                "usage": {
                    "input_tokens": 1000,
                    "input_tokens_details": {"cached_tokens": 800},
                    "output_tokens": 60,
                    "output_tokens_details": {"reasoning_tokens": 40},
                },
            },
        })
    return gen


class TestOpenAI:
    async def test_responses_stream(self, client, upstream, llm, collector):
        upstream.script["/v1/responses"] = responses_stream()
        expected = await collect_stream_bytes(responses_stream())
        body = {
            "model": "gpt-5.3-codex", "stream": True,
            "instructions": "be brief", "input": [{"role": "user", "content": "x"}],
            "prompt_cache_key": "01a08b18-0971-7093-a78d-3cac24e0eb1b",
        }
        r = await client.post(
            "/v1/responses", json=body,
            headers={"authorization": "Bearer sk-openai"},
        )
        assert r.content == expected
        assert upstream.requests[0]["headers"]["authorization"] == "Bearer sk-openai"

        call = await only_call(collector, llm)
        assert call["provider"] == "openai"
        assert call["model"] == "gpt-5.3-codex"
        # OpenAI counts cached tokens inside input; we store them apart.
        assert call["input_tokens"] == 200
        assert call["cache_read_tokens"] == 800
        assert call["output_tokens"] == 60
        assert call["reasoning_tokens"] == 40
        assert call["cost_usd"] > 0
        assert call["session_id"] == "01a08b18-0971-7093-a78d-3cac24e0eb1b"
        assert call["session_id_source"] == "body:prompt_cache_key"
        assert call["thinking_ms"] >= 80
        assert call["answer_ms"] >= 80
        assert call["ttft_ms"] is not None
        assert call["request_stats"]["content_blocks"] == ["reasoning", "message"]
        assert call["request_id"] == "resp_1"

    async def test_chatgpt_alias_uses_its_upstream(
        self, client, upstream, llm, collector
    ):
        upstream.script["/backend-api/codex/responses"] = responses_stream(0)
        r = await client.post(
            "/llm/chatgpt/responses",
            json={"model": "gpt-5.3-codex", "stream": True},
            headers={"session_id": "abc-123"},
        )
        assert r.status_code == 200
        call = await only_call(collector, llm)
        assert call["provider"] == "chatgpt"
        assert call["session_id"] == "abc-123"
        assert call["session_id_source"] == "header:session_id"

    async def test_chat_completions_stream(
        self, client, upstream, llm, collector
    ):
        async def gen():
            base = {"id": "c1", "object": "chat.completion.chunk", "model": "gpt-6.1-sol"}
            yield oai_sse({**base, "choices": [{"delta": {"role": "assistant"}}]})
            yield oai_sse({**base, "choices": [{"delta": {"reasoning_content": "t"}}]})
            await asyncio.sleep(0.1)
            yield oai_sse({**base, "choices": [{"delta": {"content": "A"}}]})
            await asyncio.sleep(0.1)
            yield oai_sse({**base, "choices": [{"delta": {"content": "B"}, "finish_reason": "stop"}]})
            yield oai_sse({**base, "choices": [], "usage": {
                "prompt_tokens": 50, "completion_tokens": 10,
                "prompt_tokens_details": {"cached_tokens": 20},
            }})
            yield oai_sse("[DONE]")

        upstream.script["/v1/chat/completions"] = lambda: gen()
        r = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-6.1-sol", "stream": True, "messages": []},
        )
        assert b"[DONE]" in r.content
        call = await only_call(collector, llm)
        assert call["model"] == "gpt-6.1-sol"
        assert call["input_tokens"] == 30 and call["cache_read_tokens"] == 20
        assert call["output_tokens"] == 10
        assert call["stop_reason"] == "stop"
        assert call["thinking_ms"] >= 80
        assert call["answer_ms"] >= 80

    async def test_chat_completions_non_stream(
        self, client, upstream, llm, collector
    ):
        payload = json.dumps({
            "id": "c2", "model": "gpt-6.1-sol",
            "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        }).encode()
        upstream.script["/v1/chat/completions"] = (
            200, payload, {"content-type": "application/json"}
        )
        r = await client.post(
            "/v1/chat/completions", json={"model": "gpt-6.1-sol", "messages": []}
        )
        assert r.content == payload
        call = await only_call(collector, llm)
        assert call["input_tokens"] == 7 and call["output_tokens"] == 3
        assert call["stream"] is False

    async def test_provider_inferred_for_other_v1_paths(
        self, client, upstream, llm, collector
    ):
        upstream.script["/v1/models"] = (200, b'{"data": []}', {})
        r = await client.get("/v1/models")
        assert r.json() == {"data": []}
        await llm.drain()
        assert (await collector.list_llm_calls())[1] == 0


# ---------------------------------------------------------------------------
# Recording must never affect the agent
# ---------------------------------------------------------------------------


class TestFailureIsolation:
    async def test_insert_failure_does_not_affect_response(
        self, client, upstream, llm, collector, monkeypatch
    ):
        async def boom(*a, **k):
            raise RuntimeError("disk full")

        monkeypatch.setattr(collector, "insert_llm_call", boom)
        upstream.script["/v1/messages"] = anthropic_stream(0, 0)
        expected = await collect_stream_bytes(anthropic_stream(0, 0))
        r = await client.post(
            "/v1/messages", json=ANTHROPIC_REQUEST, headers=ANTHROPIC_HEADERS
        )
        await llm.drain()  # the failed task must not raise either
        assert r.status_code == 200 and r.content == expected

    async def test_garbage_stream_passes_through(
        self, client, upstream, llm, collector
    ):
        chunks = [b"data: {not json\n\n", b"\xff\xfe\x00junk", b"event:\n\n"]

        async def gen():
            for c in chunks:
                yield c

        upstream.script["/v1/messages"] = lambda: gen()
        r = await client.post(
            "/v1/messages", json=ANTHROPIC_REQUEST, headers=ANTHROPIC_HEADERS
        )
        assert r.content == b"".join(chunks)
        call = await only_call(collector, llm)
        assert call["status"] == "ok"
        assert call["input_tokens"] is None

    async def test_parser_exception_is_swallowed(
        self, client, upstream, llm, collector, monkeypatch
    ):
        def boom(self, *a, **k):
            raise ValueError("bug in tap")

        monkeypatch.setattr(ResponseTap, "_on_event", boom)
        upstream.script["/v1/messages"] = anthropic_stream(0, 0)
        expected = await collect_stream_bytes(anthropic_stream(0, 0))
        r = await client.post(
            "/v1/messages", json=ANTHROPIC_REQUEST, headers=ANTHROPIC_HEADERS
        )
        assert r.content == expected
        call = await only_call(collector, llm)
        assert "parse failed" in call["capture_note"]

    async def test_invalid_request_body_still_forwarded(
        self, client, upstream, llm, collector
    ):
        upstream.script["/v1/messages"] = (
            400, b'{"type":"error","error":{"type":"invalid_request_error","message":"bad"}}',
            {"content-type": "application/json"},
        )
        r = await client.post(
            "/v1/messages", content=b"not json", headers=ANTHROPIC_HEADERS
        )
        assert r.status_code == 400
        assert upstream.requests[0]["body"] == b"not json"
        call = await only_call(collector, llm)
        assert call["status"] == "error"
        assert call["has_request_body"] is False  # not JSON, so not stored

    async def test_stream_is_delivered_incrementally(
        self, upstream, llm, collector
    ):
        """First bytes reach the client before the upstream has finished."""
        from starlette.applications import Starlette as S

        app = S(routes=llm.routes())
        upstream.script["/v1/messages"] = anthropic_stream(0.4, 0.0)
        body = json.dumps(ANTHROPIC_REQUEST).encode()
        sent: list[tuple[float, bytes]] = []
        t0 = time.perf_counter()
        got = False

        async def receive():
            nonlocal got
            if not got:
                got = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(30)
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.body" and msg.get("body"):
                sent.append((time.perf_counter() - t0, msg["body"]))

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "path": "/v1/messages", "raw_path": b"/v1/messages",
            "query_string": b"", "scheme": "http", "server": ("proxy", 80),
            "client": ("127.0.0.1", 1), "root_path": "",
            "headers": [(k.encode(), v.encode()) for k, v in ANTHROPIC_HEADERS.items()],
        }
        await app(scope, receive, send)
        assert len(sent) >= 3
        assert sent[0][0] < 0.3, "first chunk was held back"
        assert sent[-1][0] >= 0.4


# ---------------------------------------------------------------------------
# Settings: redaction and retention
# ---------------------------------------------------------------------------


class TestSettings:
    async def test_request_bodies_can_be_dropped(
        self, client, upstream, llm, collector
    ):
        llm.settings.store_request_bodies = False
        upstream.script["/v1/messages"] = anthropic_stream(0, 0)
        await client.post(
            "/v1/messages", json=ANTHROPIC_REQUEST, headers=ANTHROPIC_HEADERS
        )
        call = await only_call(collector, llm)
        assert call["has_request_body"] is False
        assert call["request_stats"]["message_count"] == 1
        assert call["input_tokens"] == 100  # everything else still recorded
        full = await collector.get_llm_call(call["id"])
        assert full["request"] is None

    async def test_max_calls_retention(self, client, upstream, llm, collector):
        llm.settings.max_calls = 3
        llm.settings.prune_every = 1
        upstream.script["/v1/messages"] = anthropic_stream(0, 0)
        for _ in range(6):
            await client.post(
                "/v1/messages", json=ANTHROPIC_REQUEST, headers=ANTHROPIC_HEADERS
            )
            await llm.drain()
        assert (await collector.list_llm_calls())[1] == 3

    async def test_age_retention(self, collector):
        for ts in ("2020-01-01 00:00:00", "2099-01-01 00:00:00"):
            await collector.insert_llm_call({"timestamp": ts, "provider": "x"})
        assert await collector.prune_llm_calls(max_age_days=30) == 1
        calls, total = await collector.list_llm_calls()
        assert total == 1 and calls[0]["timestamp"].startswith("2099")

    async def test_no_retention_by_default(self, collector):
        for i in range(5):
            await collector.insert_llm_call({"provider": "x"})
        s = LLMCaptureSettings()
        assert s.max_calls == 0 and s.retention_days == 0
        assert s.store_request_bodies is True
        assert (await collector.list_llm_calls())[1] == 5


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_session_id_sources(self):
        assert extract_session_id({"x-claude-code-session-id": "a"}, None) == (
            "a", "header:x-claude-code-session-id")
        uid = '{"device_id":"d","account_uuid":"u","session_id":"sess-9"}'
        assert extract_session_id({}, {"metadata": {"user_id": uid}}) == (
            "sess-9", "body:metadata.user_id")
        assert extract_session_id(
            {}, {"metadata": {"user_id": "user_x_account_y_session_abcdef12-3456"}}
        ) == ("abcdef12-3456", "body:metadata.user_id")
        assert extract_session_id({}, {"prompt_cache_key": "k"}) == (
            "k", "body:prompt_cache_key")
        assert extract_session_id({}, {"model": "m"}) == (None, None)

    def test_sse_parser_handles_split_chunks_and_crlf(self):
        p = SSEParser()
        events = []
        data = b"event: a\r\ndata: {\"x\":1}\r\n\r\ndata: 2\n\n"
        for i in range(len(data)):
            events += p.feed(data[i : i + 1])
        assert events == [("a", '{"x":1}'), ("", "2")]


# ---------------------------------------------------------------------------
# API routes and sidecar mounting
# ---------------------------------------------------------------------------


class TestApiAndMount:
    async def test_llm_calls_routes(self, collector):
        a = await collector.insert_llm_call({
            "timestamp": "2026-10-28 10:00:00", "provider": "anthropic",
            "model": "m1", "session_id": "s1", "status": "ok",
            "request_json": json.dumps({"messages": [1]}),
            "request_stats": json.dumps({"message_count": 1}),
        })
        await collector.insert_llm_call({
            "timestamp": "2026-10-28 11:00:00", "provider": "openai",
            "model": "m2", "session_id": "s2", "status": "error",
        })
        app = create_app(collector, dashboard_enabled=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            r = (await c.get("/api/llm-calls")).json()
            assert r["total"] == 2
            assert [x["model"] for x in r["calls"]] == ["m2", "m1"]
            assert "request_json" not in r["calls"][0]
            assert r["calls"][1]["has_request_body"] is True
            r = (await c.get("/api/llm-calls?session_id=s1")).json()
            assert r["total"] == 1
            r = (await c.get("/api/llm-calls?status=error&order=asc")).json()
            assert [x["model"] for x in r["calls"]] == ["m2"]
            one = (await c.get(f"/api/llm-calls/{a}")).json()
            assert one["request"] == {"messages": [1]}
            assert (await c.get("/api/llm-calls/nope")).status_code == 404
            st = (await c.get("/api/llm-calls/status")).json()
            assert st == {"enabled": False, "stored_calls": 2}

    async def test_status_when_enabled(self, collector):
        settings = LLMCaptureSettings(max_calls=10)
        app = create_app(
            collector, dashboard_enabled=False,
            llm_status={"proxy_port": 4317, "settings": settings},
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            st = (await c.get("/api/llm-calls/status")).json()
            assert st["enabled"] and st["max_calls"] == 10
            assert st["proxy_port"] == 4317 and st["retention_days"] == 0

    async def test_sidecar_mount_keeps_mcp_proxy_working(
        self, collector, upstream, mock_mcp_backend
    ):
        upstream.script["/v1/messages"] = anthropic_stream(0, 0)
        llm = LLMProxy(
            collector,
            LLMCaptureSettings(upstreams={"anthropic": upstream.url, "openai": upstream.url}),
        )
        server = ProxyServer(collector=collector, llm_proxy=llm)
        async with server:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server._app),
                base_url="http://p",
            ) as c:
                assert (await c.get("/health")).json()["status"] == "ok"
                r = await c.post(
                    "/v1/messages", json=ANTHROPIC_REQUEST,
                    headers=ANTHROPIC_HEADERS,
                )
                assert r.status_code == 200
                # MCP traffic is still routed by server name.
                r = await c.post(
                    "/mock",
                    headers={"X-LoopPrism-Backend": mock_mcp_backend},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert r.status_code == 200 and "tools" in r.json()["result"]
            await llm.drain()
        assert (await collector.list_llm_calls())[1] == 1

    async def test_llm_routes_absent_without_flag(self, collector):
        server = ProxyServer(collector=collector)
        async with server:
            paths = [getattr(r, "path", "") for r in server._app.routes]
            assert not any(p.startswith(("/v1", "/llm")) for p in paths)

    async def test_migration_adds_llm_calls_to_existing_db(self, db_path):
        import sqlite3

        from loopprism.trace.collector import TraceCollector

        c = TraceCollector(db_path)
        await c.initialize()
        await c.close()
        conn = sqlite3.connect(db_path)
        conn.execute("DROP TABLE llm_calls")
        conn.commit()
        conn.close()
        c = TraceCollector(db_path)
        await c.initialize()
        assert (await c.list_llm_calls())[1] == 0
        await c.close()
