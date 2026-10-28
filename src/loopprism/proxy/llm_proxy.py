"""Optional LLM API capture proxy.

Sits between an agent (Claude Code, Codex, any SDK client) and the real LLM
API. Requests and responses are forwarded byte for byte; a copy is parsed on
the side to record what each call sent, what it cost and how long each phase
took (see ``docs/llm-capture.md``).

Routes (mounted next to the MCP proxy by ``ProxyServer(llm_proxy=...)``):

    /v1/messages                    Anthropic (stream and non-stream)
    /v1/responses                   OpenAI Responses (Codex)
    /v1/chat/completions            OpenAI Chat Completions
    /v1/{anything else}             forwarded, not recorded
    /llm/{provider}/{path}          same, with the provider in the URL;
                                    provider is anthropic | openai | chatgpt

Design rules:
    * the agent sees exactly the bytes the upstream sent (no re-encoding, no
      header rewriting beyond hop-by-hop headers);
    * recording happens in a background task after the bytes have been
      handed on, and any failure there is logged and dropped.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import time
import uuid
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..cost.pricing import lookup, usage_cost
from ..trace.collector import TraceCollector
from ..utils.logging import logger
from .llm_capture import (
    ANTHROPIC,
    KEPT_REQUEST_HEADERS,
    OPENAI,
    ResponseTap,
    extract_session_id,
    request_stats,
)

DEFAULT_UPSTREAMS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    # Codex signed in with ChatGPT talks to this instead of api.openai.com.
    "chatgpt": "https://chatgpt.com/backend-api/codex",
}
# provider name in the URL → response format
_FORMAT = {"anthropic": ANTHROPIC, "openai": OPENAI, "chatgpt": OPENAI}

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_ALL_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]


@dataclass
class LLMCaptureSettings:
    """Knobs for the capture proxy. Retention is off by default."""

    upstreams: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_UPSTREAMS)
    )
    # False drops system/tools/messages; only a small summary is kept.
    store_request_bodies: bool = True
    # Keep at most this many calls / this many days. 0 = no limit.
    max_calls: int = 0
    retention_days: int = 0
    prune_every: int = 20  # run retention after this many inserts


class _PassthroughResponse(Response):
    """Streams upstream bytes to the client without touching them."""

    def __init__(
        self,
        status_code: int,
        raw_headers: list[tuple[bytes, bytes]],
        body: AsyncIterator[bytes],
    ) -> None:
        self.status_code = status_code
        self.raw_headers = raw_headers
        self.body_iterator = body
        self.background = None

    async def __call__(self, scope, receive, send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        body = self.body_iterator
        try:
            async for chunk in body:
                await send(
                    {
                        "type": "http.response.body",
                        "body": chunk,
                        "more_body": True,
                    }
                )
            await send({"type": "http.response.body", "body": b""})
        finally:
            await body.aclose()  # type: ignore[attr-defined]


@dataclass
class _Call:
    """Everything known about one call while it is in flight."""

    provider: str  # response format: anthropic | openai
    upstream_name: str
    path: str
    method: str
    started_at: datetime
    t0: float
    request_body: bytes
    request_headers: dict[str, str]
    status_code: Optional[int] = None
    response_headers: dict[str, str] = field(default_factory=dict)
    response_bytes: int = 0
    tap: Optional[ResponseTap] = None
    transport_error: Optional[str] = None
    aborted: bool = False
    end: float = 0.0


class LLMProxy:
    """Passthrough + recorder for Anthropic and OpenAI style APIs."""

    def __init__(
        self,
        collector: TraceCollector,
        settings: Optional[LLMCaptureSettings] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.collector = collector
        self.settings = settings or LLMCaptureSettings()
        self._client = client
        self._owns_client = client is None
        self._tasks: set[asyncio.Task] = set()
        self._inserts = 0

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        if self._client is None:
            # No overall timeout: reasoning calls can stream for minutes.
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, read=None),
                follow_redirects=False,
            )
            # httpx would add its own User-Agent/Accept-Encoding when the
            # agent sent none; forward exactly what the agent sent instead.
            self._client.headers.clear()
        await self._prune()

    async def close(self) -> None:
        await self.drain()
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def drain(self) -> None:
        """Wait for in-flight recordings (used on shutdown and in tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- routing ----------------------------------------------------------

    def routes(self) -> list[Route]:
        """Routes to mount *before* the MCP catch-all."""
        return [
            Route(
                "/llm/{provider}/{rest:path}",
                self._prefixed,
                methods=_ALL_METHODS,
            ),
            Route("/v1/{rest:path}", self._bare, methods=_ALL_METHODS),
        ]

    async def _prefixed(self, request: Request) -> Response:
        name = request.path_params["provider"]
        if name not in self.settings.upstreams:
            return JSONResponse(
                {
                    "error": f"Unknown LLM provider: {name}",
                    "providers": sorted(self.settings.upstreams),
                },
                status_code=404,
            )
        return await self.forward(request, name, "/" + request.path_params["rest"])

    async def _bare(self, request: Request) -> Response:
        path = request.url.path
        if path.startswith("/v1/messages") or "anthropic-version" in request.headers:
            name = "anthropic"
        else:
            name = "openai"
        return await self.forward(request, name, path)

    # -- forwarding -------------------------------------------------------

    @staticmethod
    def _captured(provider: str, method: str, path: str) -> bool:
        if method != "POST":
            return False
        path = path.rstrip("/")
        if provider == ANTHROPIC:
            return path.endswith("/messages")
        return path.endswith("/responses") or path.endswith("/chat/completions")

    async def forward(
        self, request: Request, upstream_name: str, path: str
    ) -> Response:
        assert self._client is not None, "LLMProxy.start() not called"
        t0 = time.perf_counter()
        started_at = datetime.now(timezone.utc)
        base = self.settings.upstreams[upstream_name].rstrip("/")
        url = base + path
        if request.url.query:
            url += "?" + request.url.query

        body = await request.body()
        fmt = _FORMAT.get(upstream_name, OPENAI)
        capture = self._captured(fmt, request.method, path)

        headers = [
            (k, v)
            for k, v in request.headers.raw
            if k.decode("latin-1").lower() not in _HOP_BY_HOP
            and k.lower() not in (b"host", b"content-length")
        ]
        call = _Call(
            provider=fmt,
            upstream_name=upstream_name,
            path=path,
            method=request.method,
            started_at=started_at,
            t0=t0,
            request_body=body if capture else b"",
            request_headers={k: v for k, v in request.headers.items()},
        )

        try:
            upstream_request = self._client.build_request(
                request.method, url, headers=headers, content=body or None
            )
            upstream = await self._client.send(upstream_request, stream=True)
        except httpx.HTTPError as exc:
            call.transport_error = f"{type(exc).__name__}: {exc}"
            call.end = time.perf_counter()
            if capture:
                self._schedule(call)
            logger.warning("LLM upstream error for %s: %s", url, exc)
            return JSONResponse(
                {
                    "type": "error",
                    "error": {
                        "type": "loopprism_upstream_error",
                        "message": f"Could not reach {base}: {exc}",
                    },
                },
                status_code=502,
            )

        call.status_code = upstream.status_code
        call.response_headers = {k: v for k, v in upstream.headers.items()}
        if capture:
            call.tap = ResponseTap(
                fmt,
                t0,
                upstream.headers.get("content-type", ""),
                upstream.headers.get("content-encoding", ""),
            )

        raw_headers = [
            (k, v)
            for k, v in upstream.headers.raw
            if k.decode("latin-1").lower() not in _HOP_BY_HOP
        ]
        return _PassthroughResponse(
            upstream.status_code,
            raw_headers,
            self._relay(upstream, call, capture),
        )

    async def _relay(
        self, upstream: httpx.Response, call: _Call, capture: bool
    ) -> AsyncIterator[bytes]:
        completed = False
        try:
            async for chunk in upstream.aiter_raw():
                call.response_bytes += len(chunk)
                if call.tap is not None:
                    call.tap.feed(chunk, time.perf_counter())
                yield chunk
            completed = True
        except httpx.HTTPError as exc:
            call.transport_error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            call.end = time.perf_counter()
            call.aborted = not completed
            try:
                await asyncio.shield(upstream.aclose())
            except BaseException:  # noqa: BLE001 - never mask the stream
                pass
            if capture:
                self._schedule(call)

    # -- recording --------------------------------------------------------

    def _schedule(self, call: _Call) -> None:
        try:
            task = asyncio.get_running_loop().create_task(self._record(call))
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _record(self, call: _Call) -> None:
        try:
            row = self.build_row(call)
            await self.collector.insert_llm_call(row)
            self._inserts += 1
            if self._inserts % max(1, self.settings.prune_every) == 0:
                await self._prune()
        except Exception as exc:  # recording must never matter to the agent
            logger.warning("LLM call recording failed: %s", exc)

    async def _prune(self) -> None:
        s = self.settings
        if not (s.max_calls or s.retention_days):
            return
        try:
            await self.collector.prune_llm_calls(
                max_calls=s.max_calls or None,
                max_age_days=s.retention_days or None,
            )
        except Exception as exc:
            logger.warning("LLM call pruning failed: %s", exc)

    # -- row construction ---------------------------------------------------

    def build_row(self, call: _Call) -> dict[str, Any]:
        """Turn a finished call into an ``llm_calls`` row."""
        tap = call.tap
        if tap is not None:
            tap.finish(call.end)
        raw = call.request_body
        note: Optional[str] = tap.note if tap else None

        body_json: Optional[dict[str, Any]] = None
        try:
            if call.request_headers.get("content-encoding", "") == "gzip":
                raw = gzip.decompress(raw)
            elif call.request_headers.get("content-encoding", "") == "deflate":
                raw = zlib.decompress(raw)
            parsed = json.loads(raw) if raw else None
            body_json = parsed if isinstance(parsed, dict) else None
        except Exception:
            note = note or "request body is not JSON"

        headers = {k.lower(): v for k, v in call.request_headers.items()}
        session_id, session_source = extract_session_id(headers, body_json)

        usage = dict(tap.usage) if tap else {}
        model = (tap.model if tap else None) or (
            body_json.get("model") if body_json else None
        )
        cost: Optional[float] = None
        if model and usage:
            pricing = lookup(model)
            total_in = (
                usage.get("input_tokens", 0)
                + usage.get("cache_read_tokens", 0)
                + usage.get("cache_write_tokens", 0)
                + usage.get("cache_write_1h_tokens", 0)
            )
            cost = usage_cost(
                model,
                {
                    **usage,
                    "long_context": bool(
                        pricing and total_in > pricing.long_context_threshold
                    ),
                },
            )

        status = "ok"
        error_type = tap.error_type if tap else None
        error_message = tap.error_message if tap else None
        if call.transport_error:
            status = "error"
            error_type = error_type or "transport_error"
            error_message = error_message or call.transport_error
        elif call.status_code is not None and call.status_code >= 400:
            status = "error"
            error_type = error_type or f"http_{call.status_code}"
        elif error_type:
            status = "error"
        elif call.aborted:
            status = "aborted"

        timing = (
            tap.timing(call.end)
            if tap
            else {"total_ms": round((call.end - call.t0) * 1000.0, 1)}
        )
        stats = request_stats(body_json, len(call.request_body))
        if tap:
            stats["content_blocks"] = tap.content_block_types
            stats["stream"] = tap.is_sse
        kept_headers = {
            k: v for k, v in headers.items() if k in KEPT_REQUEST_HEADERS
        }
        response_headers = {k.lower(): v for k, v in call.response_headers.items()}
        store_body = self.settings.store_request_bodies and body_json is not None

        return {
            "id": str(uuid.uuid4()),
            "timestamp": call.started_at.strftime("%Y-%m-%d %H:%M:%S"),
            "provider": call.upstream_name,
            "endpoint": call.path,
            "model": model,
            "session_id": session_id,
            "session_id_source": session_source,
            "stream": 1 if (tap and tap.is_sse) else 0,
            "status": status,
            "status_code": call.status_code,
            "error_type": error_type,
            "error_message": error_message,
            "stop_reason": tap.stop_reason if tap else None,
            "request_id": (
                response_headers.get("request-id")
                or response_headers.get("x-request-id")
                or (tap.response_id if tap else None)
            ),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_tokens"),
            "cache_write_tokens": usage.get("cache_write_tokens"),
            "cache_write_1h_tokens": usage.get("cache_write_1h_tokens"),
            "reasoning_tokens": usage.get("reasoning_tokens"),
            "cost_usd": cost,
            **timing,
            "request_bytes": len(call.request_body),
            "response_bytes": call.response_bytes,
            "request_json": json.dumps(body_json) if store_body else None,
            "request_stats": json.dumps(stats),
            "request_headers": json.dumps(kept_headers),
            "capture_note": note,
        }
