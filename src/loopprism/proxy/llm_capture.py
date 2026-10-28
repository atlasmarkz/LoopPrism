"""Parsing for the LLM API capture proxy.

Everything here is pure (no I/O): a streaming tap that watches response bytes
as they pass through, plus helpers for the request side. The proxy forwards
the original bytes untouched and only *reads* them through these classes, so a
bug here can lose a recording but never change what the agent sees.
"""

from __future__ import annotations

import json
import re
import zlib
from typing import Any, Optional

ANTHROPIC = "anthropic"
OPENAI = "openai"

# Response bodies larger than this are not buffered for parsing (non-stream).
MAX_BUFFERED_BYTES = 32 * 1024 * 1024

# Request headers worth keeping next to a call. Never auth headers.
KEPT_REQUEST_HEADERS = (
    "anthropic-version",
    "anthropic-beta",
    "user-agent",
    "x-app",
    "x-claude-code-session-id",
    "session_id",
    "session-id",
    "x-session-id",
    "conversation_id",
    "originator",
    "openai-beta",
    "content-type",
)

# Checked in order. The first header present wins.
SESSION_HEADERS = (
    "x-claude-code-session-id",
    "session_id",
    "session-id",
    "x-session-id",
    "conversation_id",
)

_SESSION_IN_USER_ID = re.compile(r"session_([0-9a-fA-F-]{8,})")


# ---------------------------------------------------------------------------
# Request side
# ---------------------------------------------------------------------------


def extract_session_id(
    headers: dict[str, str], body: Optional[dict[str, Any]]
) -> tuple[Optional[str], Optional[str]]:
    """Best-effort agent session id and where it came from.

    Claude Code sends ``X-Claude-Code-Session-Id`` and also embeds the id in
    ``metadata.user_id`` (``..._session_<uuid>`` or a JSON string with a
    ``session_id`` key). Codex sends a ``session_id`` header and uses the same
    id as ``prompt_cache_key``. Returns ``(None, None)`` when nothing matches.
    """
    for name in SESSION_HEADERS:
        value = headers.get(name)
        if value:
            return value.strip(), f"header:{name}"
    if isinstance(body, dict):
        meta = body.get("metadata")
        user_id = meta.get("user_id") if isinstance(meta, dict) else None
        if isinstance(user_id, str) and user_id:
            if user_id.lstrip().startswith("{"):
                try:
                    sid = json.loads(user_id).get("session_id")
                except (ValueError, AttributeError):
                    sid = None
                if sid:
                    return str(sid), "body:metadata.user_id"
            m = _SESSION_IN_USER_ID.search(user_id)
            if m:
                return m.group(1), "body:metadata.user_id"
        key = body.get("prompt_cache_key")
        if isinstance(key, str) and key:
            return key, "body:prompt_cache_key"
    return None, None


def request_stats(body: Optional[dict[str, Any]], raw_len: int) -> dict:
    """Small summary of a request, kept even when the body is dropped."""
    stats: dict[str, Any] = {"body_bytes": raw_len}
    if not isinstance(body, dict):
        return stats
    messages = body.get("messages")
    if messages is None:
        messages = body.get("input")
    if isinstance(messages, list):
        stats["message_count"] = len(messages)
    elif isinstance(messages, str):
        stats["message_count"] = 1
    tools = body.get("tools")
    if isinstance(tools, list):
        stats["tool_count"] = len(tools)
    system = body.get("system", body.get("instructions"))
    if system is not None:
        stats["system_chars"] = len(
            system if isinstance(system, str) else json.dumps(system)
        )
    for key in (
        "max_tokens",
        "max_output_tokens",
        "temperature",
        "thinking",
        "reasoning",
        "output_config",
        "stream",
    ):
        if key in body:
            stats[key] = body[key]
    return stats


# ---------------------------------------------------------------------------
# Response side
# ---------------------------------------------------------------------------


class SSEParser:
    """Incremental server-sent-events parser (``\\n``, ``\\r\\n`` or ``\\r``)."""

    def __init__(self) -> None:
        self._buf = b""
        self._event = ""
        self._data: list[str] = []

    def feed(self, chunk: bytes) -> list[tuple[str, str]]:
        events: list[tuple[str, str]] = []
        buf = self._buf + chunk
        tail = b""
        if buf.endswith(b"\r"):  # may be the first half of \r\n
            buf, tail = buf[:-1], b"\r"
        lines = re.split(rb"\r\n|\r|\n", buf)
        self._buf = lines.pop() + tail  # incomplete last line
        for raw in lines:
            line = raw.decode("utf-8", "replace")
            if line == "":
                if self._data or self._event:
                    events.append((self._event, "\n".join(self._data)))
                self._event, self._data = "", []
            elif line.startswith(":"):
                continue
            else:
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "event":
                    self._event = value
                elif field == "data":
                    self._data.append(value)
        return events


class _Decoder:
    """Undo Content-Encoding on a copy of the bytes (never on the real ones)."""

    def __init__(self, encoding: str) -> None:
        self.supported = True
        self._d: Any = None
        enc = (encoding or "").strip().lower()
        if enc in ("", "identity"):
            self._d = None
        elif enc in ("gzip", "x-gzip"):
            self._d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif enc == "deflate":
            self._d = zlib.decompressobj()
        elif enc == "zstd":
            try:
                import zstandard  # type: ignore

                self._d = zstandard.ZstdDecompressor().decompressobj()
            except Exception:
                self.supported = False
        elif enc == "br":
            try:
                import brotli  # type: ignore

                self._d = brotli.Decompressor()
            except Exception:
                self.supported = False
        else:
            self.supported = False

    def decode(self, chunk: bytes) -> bytes:
        if self._d is None:
            return chunk
        if hasattr(self._d, "decompress"):
            return self._d.decompress(chunk)
        return self._d.process(chunk)  # brotli


def _ms(t: Optional[float], t0: float) -> Optional[float]:
    return None if t is None else round((t - t0) * 1000.0, 1)


class ResponseTap:
    """Reads a response as it streams by and extracts the numbers we record.

    ``feed(chunk, now)`` takes raw (possibly compressed) bytes and the
    monotonic time they arrived. All parsing errors are swallowed: the tap
    just stops and ``note`` says why.
    """

    def __init__(
        self,
        provider: str,
        t0: float,
        content_type: str = "",
        content_encoding: str = "",
    ) -> None:
        self.provider = provider
        self.t0 = t0
        self.is_sse = "text/event-stream" in (content_type or "").lower()
        self._decoder = _Decoder(content_encoding)
        self._sse = SSEParser()
        self._body = bytearray()
        self._broken = False
        self.note: Optional[str] = None
        if not self._decoder.supported:
            self._broken = True
            self.note = f"unsupported content-encoding: {content_encoding}"

        self.model: Optional[str] = None
        self.response_id: Optional[str] = None
        self.stop_reason: Optional[str] = None
        self.error_type: Optional[str] = None
        self.error_message: Optional[str] = None
        self.completed = False
        self.usage: dict[str, int] = {}
        self.content_block_types: list[str] = []

        self.first_byte_t: Optional[float] = None
        self.first_token_t: Optional[float] = None
        self.last_token_t: Optional[float] = None
        self.durations = {"thinking": 0.0, "answer": 0.0, "tool_use": 0.0}
        self._open: dict[Any, tuple[str, float]] = {}
        # chat/completions has no block events; track phases from deltas.
        self._reasoning_first: Optional[float] = None
        self._content_first: Optional[float] = None
        self._content_last: Optional[float] = None

    # -- feeding ----------------------------------------------------------

    def feed(self, chunk: bytes, now: float) -> None:
        if not chunk:
            return
        if self.first_byte_t is None:
            self.first_byte_t = now
        if self._broken:
            return
        try:
            data = self._decoder.decode(chunk)
            if self.is_sse:
                for event, payload in self._sse.feed(data):
                    self._on_event(event, payload, now)
            elif len(self._body) + len(data) <= MAX_BUFFERED_BYTES:
                self._body += data
            else:
                self._broken = True
                self.note = "response too large to parse"
        except Exception as exc:  # parsing must never affect the stream
            self._broken = True
            self.note = f"response parse failed: {type(exc).__name__}"

    def finish(self, now: float) -> None:
        """Call once when the response ended (or was cut off)."""
        if self._broken:
            return
        try:
            if not self.is_sse and self._body:
                self._on_json_body(json.loads(bytes(self._body)))
            # Close blocks the stream never closed (aborted calls).
            for kind, started in self._open.values():
                self.durations[kind] += max(0.0, now - started)
            self._open.clear()
            if self._reasoning_first is not None:
                end = self._content_first or self.last_token_t or now
                self.durations["thinking"] += max(
                    0.0, end - self._reasoning_first
                )
            if self._content_first is not None:
                end = self._content_last or now
                self.durations["answer"] += max(0.0, end - self._content_first)
        except Exception as exc:
            self.note = f"response parse failed: {type(exc).__name__}"

    # -- helpers ----------------------------------------------------------

    def _token(self, now: float) -> None:
        if self.first_token_t is None:
            self.first_token_t = now
        self.last_token_t = now

    def _merge_usage(self, **values: Any) -> None:
        for key, value in values.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                self.usage[key] = int(value)

    def _set_error(self, err: Any) -> None:
        if isinstance(err, dict):
            self.error_type = str(err.get("type") or err.get("code") or "error")
            self.error_message = str(err.get("message") or "")[:2000]
        elif err:
            self.error_type = "error"
            self.error_message = str(err)[:2000]

    # -- dispatch ---------------------------------------------------------

    def _on_event(self, event: str, payload: str, now: float) -> None:
        if payload.strip() == "[DONE]":
            self.completed = True
            return
        try:
            data = json.loads(payload)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type") or event
        if kind == "error" and "error" in data:
            self._set_error(data["error"])
            return
        if self.provider == ANTHROPIC:
            self._anthropic_event(kind, data, now)
        elif "choices" in data or kind == "chat.completion.chunk":
            self._chat_chunk(data, now)
        else:
            self._responses_event(kind, data, now)

    def _on_json_body(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        if "error" in data and data.get("type") in (None, "error"):
            self._set_error(data["error"])
        self.model = data.get("model") or self.model
        self.response_id = data.get("id") or self.response_id
        self.completed = "error" not in data
        if self.provider == ANTHROPIC:
            self._anthropic_usage(data.get("usage"))
            self.stop_reason = data.get("stop_reason")
            for block in data.get("content") or []:
                if isinstance(block, dict) and block.get("type"):
                    self.content_block_types.append(block["type"])
        else:
            self._openai_usage(data.get("usage"))
            for item in data.get("output") or []:
                if isinstance(item, dict) and item.get("type"):
                    self.content_block_types.append(item["type"])
            for choice in data.get("choices") or []:
                self.stop_reason = choice.get("finish_reason") or self.stop_reason
            if data.get("status") not in (None, "completed"):
                self.stop_reason = data.get("status")

    # -- Anthropic --------------------------------------------------------

    def _anthropic_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        cc = usage.get("cache_creation")
        self._merge_usage(
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cache_read_tokens=usage.get("cache_read_input_tokens"),
        )
        if isinstance(cc, dict):
            self._merge_usage(
                cache_write_tokens=cc.get("ephemeral_5m_input_tokens"),
                cache_write_1h_tokens=cc.get("ephemeral_1h_input_tokens"),
            )
        elif usage.get("cache_creation_input_tokens") is not None:
            # No TTL breakdown: it is the default 5-minute cache.
            self._merge_usage(
                cache_write_tokens=usage.get("cache_creation_input_tokens")
            )

    def _anthropic_event(self, kind: str, data: dict, now: float) -> None:
        if kind == "message_start":
            msg = data.get("message") or {}
            self.model = msg.get("model") or self.model
            self.response_id = msg.get("id") or self.response_id
            self._anthropic_usage(msg.get("usage"))
        elif kind == "content_block_start":
            block = data.get("content_block") or {}
            btype = block.get("type") or "unknown"
            self.content_block_types.append(btype)
            if btype in ("thinking", "redacted_thinking"):
                phase = "thinking"
            elif btype == "text":
                phase = "answer"
            else:
                phase = "tool_use"
            self._open[data.get("index")] = (phase, now)
        elif kind == "content_block_delta":
            self._token(now)
        elif kind == "content_block_stop":
            started = self._open.pop(data.get("index"), None)
            if started:
                self.durations[started[0]] += max(0.0, now - started[1])
        elif kind == "message_delta":
            delta = data.get("delta") or {}
            self.stop_reason = delta.get("stop_reason") or self.stop_reason
            self._anthropic_usage(data.get("usage"))
        elif kind == "message_stop":
            self.completed = True

    # -- OpenAI -----------------------------------------------------------

    def _openai_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        inp = usage.get("input_tokens", usage.get("prompt_tokens"))
        out = usage.get("output_tokens", usage.get("completion_tokens"))
        in_d = (
            usage.get("input_tokens_details")
            or usage.get("prompt_tokens_details")
            or {}
        )
        out_d = (
            usage.get("output_tokens_details")
            or usage.get("completion_tokens_details")
            or {}
        )
        cached = in_d.get("cached_tokens") or 0
        if isinstance(inp, (int, float)):
            # OpenAI counts cached tokens inside input; we store uncached.
            self._merge_usage(input_tokens=max(0, int(inp) - int(cached)))
        self._merge_usage(
            output_tokens=out,
            cache_read_tokens=cached if "cached_tokens" in in_d else None,
            reasoning_tokens=out_d.get("reasoning_tokens"),
        )

    def _responses_event(self, kind: str, data: dict, now: float) -> None:
        if kind in ("response.created", "response.in_progress"):
            resp = data.get("response") or {}
            self.model = resp.get("model") or self.model
            self.response_id = resp.get("id") or self.response_id
        elif kind == "response.output_item.added":
            item = data.get("item") or {}
            itype = item.get("type") or "unknown"
            self.content_block_types.append(itype)
            if itype == "reasoning":
                phase = "thinking"
            elif itype == "message":
                phase = "answer"
            else:
                phase = "tool_use"
            self._open[data.get("output_index")] = (phase, now)
        elif kind == "response.output_item.done":
            started = self._open.pop(data.get("output_index"), None)
            if started:
                self.durations[started[0]] += max(0.0, now - started[1])
        elif kind.endswith(".delta"):
            self._token(now)
        elif kind in (
            "response.completed",
            "response.incomplete",
            "response.failed",
        ):
            resp = data.get("response") or {}
            self.model = resp.get("model") or self.model
            self.response_id = resp.get("id") or self.response_id
            self._openai_usage(resp.get("usage"))
            status = resp.get("status")
            if kind == "response.completed":
                self.completed = True
            else:
                self.stop_reason = (
                    (resp.get("incomplete_details") or {}).get("reason")
                    or status
                    or kind.rsplit(".", 1)[-1]
                )
            if resp.get("error"):
                self._set_error(resp["error"])

    def _chat_chunk(self, data: dict, now: float) -> None:
        self.model = data.get("model") or self.model
        self.response_id = data.get("id") or self.response_id
        self._openai_usage(data.get("usage"))
        for choice in data.get("choices") or []:
            delta = choice.get("delta") or {}
            if choice.get("finish_reason"):
                self.stop_reason = choice["finish_reason"]
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                self._token(now)
                if self._reasoning_first is None:
                    self._reasoning_first = now
            if delta.get("content") or delta.get("tool_calls"):
                self._token(now)
                if self._content_first is None:
                    self._content_first = now
                self._content_last = now

    # -- result -----------------------------------------------------------

    def timing(self, end: float) -> dict[str, Optional[float]]:
        """Timing fields for the llm_calls row (milliseconds)."""
        streamed = self.first_token_t is not None
        rate = None
        out = self.usage.get("output_tokens")
        if (
            streamed
            and out
            and self.last_token_t is not None
            and self.last_token_t > self.first_token_t
        ):
            rate = round(out / (self.last_token_t - self.first_token_t), 2)
        have_phases = self.is_sse and not self._broken
        return {
            "first_byte_ms": _ms(self.first_byte_t, self.t0),
            "ttft_ms": _ms(self.first_token_t, self.t0),
            "total_ms": _ms(end, self.t0),
            "thinking_ms": (
                round(self.durations["thinking"] * 1000.0, 1)
                if have_phases
                else None
            ),
            "answer_ms": (
                round(self.durations["answer"] * 1000.0, 1)
                if have_phases
                else None
            ),
            "tool_use_ms": (
                round(self.durations["tool_use"] * 1000.0, 1)
                if have_phases
                else None
            ),
            "output_tokens_per_s": rate,
        }
