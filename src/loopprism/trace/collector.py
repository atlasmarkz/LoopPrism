"""Trace collector — writes spans and traces to SQLite.

The collector is the central write path for all trace data.
It provides async methods to start and finish spans, and query traces.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import aiosqlite

from ..utils.logging import logger
from .models import Span as SpanModel
from .models import Trace as TraceModel
from .mcp_semantics import MCPSpanType


class TraceCollector:
    """Async trace data collector backed by SQLite."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: Optional[aiosqlite.Connection] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Open database and create schema if needed."""
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._create_tables()
        logger.info("TraceCollector initialized: %s", self.db_path)

    async def close(self) -> None:
        """Close the database connection."""
        if self._conn:
            await self._conn.close()
            self._conn = None

    async def _create_tables(self) -> None:
        """Create the traces and spans tables."""
        assert self._conn is not None
        await self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS traces (
                id TEXT PRIMARY KEY,
                conversation_id TEXT,
                timestamp DATETIME DEFAULT (datetime('now')),
                root_span_type TEXT,
                root_span_name TEXT,
                total_latency_ms REAL,
                total_cost_usd REAL,
                span_count INTEGER DEFAULT 0,
                error_count INTEGER DEFAULT 0,
                mcp_servers TEXT,
                tags TEXT,
                metadata TEXT
            );

            CREATE TABLE IF NOT EXISTS spans (
                id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL REFERENCES traces(id) ON DELETE CASCADE,
                parent_span_id TEXT,
                span_type TEXT DEFAULT 'generic',
                start_time DATETIME DEFAULT (datetime('now')),
                end_time DATETIME,
                latency_ms REAL,
                mcp_server_name TEXT,
                mcp_server_version TEXT,
                mcp_transport TEXT,
                mcp_request_method TEXT,
                mcp_request_id TEXT,
                tool_name TEXT,
                tool_arguments TEXT,
                tool_call_id TEXT,
                result_content_preview TEXT,
                result_size_bytes INTEGER,
                result_is_error INTEGER DEFAULT 0,
                upstream_llm_tokens INTEGER,
                downstream_llm_tokens INTEGER,
                attributes_json TEXT,
                status TEXT DEFAULT 'ok'
            );

            CREATE INDEX IF NOT EXISTS idx_spans_trace_id
                ON spans(trace_id);
            CREATE INDEX IF NOT EXISTS idx_spans_tool_name
                ON spans(tool_name);
            CREATE INDEX IF NOT EXISTS idx_spans_mcp_server
                ON spans(mcp_server_name);
            CREATE INDEX IF NOT EXISTS idx_spans_timestamp
                ON spans(start_time);
            CREATE INDEX IF NOT EXISTS idx_traces_timestamp
                ON traces(timestamp);

            CREATE TABLE IF NOT EXISTS llm_calls (
                id TEXT PRIMARY KEY,
                timestamp DATETIME DEFAULT (datetime('now')),
                provider TEXT,
                endpoint TEXT,
                model TEXT,
                session_id TEXT,
                session_id_source TEXT,
                stream INTEGER DEFAULT 0,
                status TEXT DEFAULT 'ok',
                status_code INTEGER,
                error_type TEXT,
                error_message TEXT,
                stop_reason TEXT,
                request_id TEXT,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cache_read_tokens INTEGER,
                cache_write_tokens INTEGER,
                cache_write_1h_tokens INTEGER,
                reasoning_tokens INTEGER,
                cost_usd REAL,
                first_byte_ms REAL,
                ttft_ms REAL,
                total_ms REAL,
                thinking_ms REAL,
                answer_ms REAL,
                tool_use_ms REAL,
                output_tokens_per_s REAL,
                request_bytes INTEGER,
                response_bytes INTEGER,
                request_json TEXT,
                request_stats TEXT,
                request_headers TEXT,
                capture_note TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_llm_calls_timestamp
                ON llm_calls(timestamp);
            CREATE INDEX IF NOT EXISTS idx_llm_calls_session
                ON llm_calls(session_id, timestamp);
        """)
        await self._conn.commit()
        await self._migrate()

    # Columns added after the first release. Existing databases are upgraded in
    # place; see docs/run-data-model.md.
    _TRACE_COLUMNS = {
        "session_id": "TEXT",
        "status": "TEXT DEFAULT 'running'",
        "ended_at": "DATETIME",
        "outcome": "TEXT",
        "correlation_source": "TEXT",
    }
    _SPAN_COLUMNS = {
        "seq": "INTEGER",
        "kind": "TEXT",
        "step_index": "INTEGER",
        "model": "TEXT",
        "tokens_in": "INTEGER",
        "tokens_out": "INTEGER",
        "tokens_cached": "INTEGER",
        "cost_usd": "REAL",
        "finish_reason": "TEXT",
        "error_type": "TEXT",
    }

    # llm_calls columns added after its first release go here.
    _LLM_CALL_COLUMNS: dict[str, str] = {}

    async def _migrate(self) -> None:
        """Add any missing columns to traces, spans and llm_calls (idempotent)."""
        assert self._conn is not None
        for table, columns in (
            ("traces", self._TRACE_COLUMNS),
            ("spans", self._SPAN_COLUMNS),
            ("llm_calls", self._LLM_CALL_COLUMNS),
        ):
            cursor = await self._conn.execute(f"PRAGMA table_info({table})")
            existing = {r["name"] for r in await cursor.fetchall()}
            for name, decl in columns.items():
                if name not in existing:
                    await self._conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {decl}"
                    )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_spans_trace_seq ON spans(trace_id, seq)"
        )
        await self._conn.commit()

    # ------------------------------------------------------------------
    # Trace management
    # ------------------------------------------------------------------

    async def create_trace(
        self,
        trace_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        session_id: Optional[str] = None,
        correlation_source: Optional[str] = None,
        root_span_type: Optional[str] = None,
        root_span_name: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        metadata: Optional[dict[str, Any]] = None,
        exist_ok: bool = False,
    ) -> str:
        """Create a new trace (run) record. Returns the trace_id.

        With ``exist_ok`` an already-existing trace is left untouched.

        ``conversation_id`` is a deprecated alias of ``session_id``; both
        columns are populated so older readers keep working.
        """
        assert self._conn is not None
        tid = trace_id or str(uuid.uuid4())
        session_id = session_id or conversation_id

        await self._conn.execute(
            f"""INSERT {"OR IGNORE " if exist_ok else ""}INTO traces (id, conversation_id, session_id,
               correlation_source, root_span_type,
               root_span_name, tags, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                tid,
                session_id,
                session_id,
                correlation_source,
                root_span_type,
                root_span_name,
                json.dumps(tags) if tags else None,
                json.dumps(metadata) if metadata else None,
            ),
        )
        await self._conn.commit()
        return tid

    async def find_open_run(self, session_id: str) -> Optional[str]:
        """Id of the newest still-running run for a session, if any."""
        assert self._conn is not None
        cursor = await self._conn.execute(
            """SELECT id FROM traces
               WHERE session_id = ? AND status = 'running'
               ORDER BY timestamp DESC, rowid DESC LIMIT 1""",
            (session_id,),
        )
        row = await cursor.fetchone()
        return row["id"] if row else None

    async def close_run(
        self,
        trace_id: str,
        status: str = "succeeded",
        outcome: Optional[str] = None,
    ) -> None:
        """Mark a run finished (succeeded / failed / abandoned)."""
        assert self._conn is not None
        await self._conn.execute(
            """UPDATE traces SET status = ?, ended_at = datetime('now'),
               outcome = COALESCE(?, outcome)
               WHERE id = ? AND status = 'running'""",
            (status, outcome, trace_id),
        )
        await self._conn.commit()

    async def record_run_usage(
        self,
        trace_id: str,
        total_cost_usd: Optional[float],
        usage: list[dict[str, Any]],
    ) -> None:
        """Store a run's token usage and its estimated cost.

        ``usage`` rows are kept in the run's metadata; ``total_cost_usd`` is
        None when none of the models has a known price.
        """
        assert self._conn is not None
        cursor = await self._conn.execute(
            "SELECT metadata FROM traces WHERE id = ?", (trace_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return
        try:
            metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        except (TypeError, ValueError):
            metadata = {}
        metadata["usage"] = usage
        await self._conn.execute(
            "UPDATE traces SET total_cost_usd = ?, metadata = ? WHERE id = ?",
            (total_cost_usd, json.dumps(metadata), trace_id),
        )
        await self._conn.commit()

    async def get_run_totals(self) -> dict[str, Any]:
        """Run count and summed estimated cost across all runs."""
        assert self._conn is not None
        cursor = await self._conn.execute(
            """SELECT COUNT(*) AS run_count,
                      COUNT(total_cost_usd) AS priced_runs,
                      COALESCE(SUM(total_cost_usd), 0) AS total_cost_usd
               FROM traces"""
        )
        totals = dict(await cursor.fetchone())
        # Every tool call: MCP calls seen by the proxy and agent hook events.
        cursor = await self._conn.execute(
            """SELECT COUNT(*) FROM spans
               WHERE span_type IN ('mcp.tool.call', 'agent.tool.call')"""
        )
        totals["tool_call_count"] = (await cursor.fetchone())[0]
        return totals

    _SOURCE_RANK = {"heuristic": 1, "session": 2, "explicit": 3}

    async def tag_run(
        self,
        trace_id: str,
        session_id: Optional[str] = None,
        correlation_source: Optional[str] = None,
    ) -> None:
        """Fill in correlation details learned after the run was created.

        A run opened at ``initialize`` has no session id yet; the server issues
        one in its response. ``session_id`` is only set if still empty, and
        ``correlation_source`` only ever moves to a more trustworthy value
        (heuristic < session < explicit).
        """
        assert self._conn is not None
        await self._conn.execute(
            """UPDATE traces SET
               session_id = COALESCE(session_id, ?),
               conversation_id = COALESCE(conversation_id, ?)
               WHERE id = ?""",
            (session_id, session_id, trace_id),
        )
        new_rank = self._SOURCE_RANK.get(correlation_source or "", 0)
        if new_rank:
            await self._conn.execute(
                """UPDATE traces SET correlation_source = ?
                   WHERE id = ? AND (CASE COALESCE(correlation_source, '')
                       WHEN 'explicit' THEN 3 WHEN 'session' THEN 2
                       WHEN 'heuristic' THEN 1 ELSE 0 END) < ?""",
                (correlation_source, trace_id, new_rank),
            )
        await self._conn.commit()

    async def finalize_trace(self, trace_id: str) -> None:
        """Compute and update summary stats for a completed trace."""
        assert self._conn is not None

        cursor = await self._conn.execute(
            """SELECT
                COUNT(*) as span_count,
                COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) as error_count,
                MAX(end_time) as latest_end,
                MIN(start_time) as earliest_start,
                SUM(latency_ms) as total_latency_ms
               FROM spans WHERE trace_id = ?""",
            (trace_id,),
        )
        row = await cursor.fetchone()
        if not row:
            return

        earliest = row["earliest_start"]
        latest = row["latest_end"]
        total_latency = None
        if earliest and latest:
            # Parse ISO datetime strings
            try:
                from datetime import datetime as dt
                e = dt.fromisoformat(earliest.replace("Z", "+00:00"))
                l = dt.fromisoformat(latest.replace("Z", "+00:00"))
                total_latency = (l - e).total_seconds() * 1000
            except (ValueError, TypeError):
                pass

        # Collect unique MCP servers
        cursor2 = await self._conn.execute(
            """SELECT DISTINCT mcp_server_name FROM spans
               WHERE trace_id = ? AND mcp_server_name IS NOT NULL""",
            (trace_id,),
        )
        servers = [r[0] for r in await cursor2.fetchall()]

        await self._conn.execute(
            """UPDATE traces SET
               span_count = ?, error_count = ?,
               total_latency_ms = ?,
               mcp_servers = ?
               WHERE id = ?""",
            (
                row["span_count"],
                row["error_count"],
                total_latency,
                json.dumps(servers),
                trace_id,
            ),
        )
        await self._conn.commit()

    # ------------------------------------------------------------------
    # Span lifecycle
    # ------------------------------------------------------------------

    async def start_span(
        self,
        trace_id: str,
        span_type: MCPSpanType | str,
        parent_span_id: Optional[str] = None,
        mcp_server_name: Optional[str] = None,
        mcp_server_version: Optional[str] = None,
        mcp_transport: Optional[str] = None,
        mcp_request_method: Optional[str] = None,
        mcp_request_id: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_arguments: Optional[dict[str, Any]] = None,
        tool_call_id: Optional[str] = None,
        attributes: Optional[dict[str, Any]] = None,
        step_index: Optional[int] = None,
        started_at: Optional[str] = None,
    ) -> str:
        """Start a new span. Returns the span_id.

        Each span gets ``seq``, its position within the run, assigned in the
        same statement as the insert so ordering never depends on timestamps.
        ``started_at`` (UTC, ``YYYY-MM-DD HH:MM:SS[.fff]``) backdates the start
        for events that are reported after the fact.
        """
        assert self._conn is not None
        sid = str(uuid.uuid4())

        span_type_str = (
            span_type.value if isinstance(span_type, MCPSpanType) else span_type
        )

        await self._conn.execute(
            """INSERT INTO spans (id, trace_id, parent_span_id, span_type,
               mcp_server_name, mcp_server_version, mcp_transport,
               mcp_request_method, mcp_request_id,
               tool_name, tool_arguments, tool_call_id,
               attributes_json, kind, step_index, seq, start_time)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       (SELECT COALESCE(MAX(seq), 0) + 1 FROM spans
                        WHERE trace_id = ?),
                       COALESCE(?, datetime('now')))""",
            (
                sid,
                trace_id,
                parent_span_id,
                span_type_str,
                mcp_server_name,
                mcp_server_version,
                mcp_transport,
                mcp_request_method,
                mcp_request_id,
                tool_name,
                json.dumps(tool_arguments) if tool_arguments else None,
                tool_call_id,
                json.dumps(attributes) if attributes else None,
                span_type_str,
                step_index,
                trace_id,
                started_at,
            ),
        )
        await self._conn.commit()
        return sid

    async def finish_span(
        self,
        span_id: str,
        *,
        latency_ms: float,
        result_content: Optional[list[Any]] = None,
        result_size_bytes: Optional[int] = None,
        result_is_error: bool = False,
        upstream_llm_tokens: Optional[int] = None,
        downstream_llm_tokens: Optional[int] = None,
        status: str = "ok",
        attributes: Optional[dict[str, Any]] = None,
    ) -> None:
        """Finish a span with result metadata."""
        assert self._conn is not None

        # Build preview from content
        preview = None
        if result_content:
            try:
                raw = json.dumps(result_content, default=str)
                preview = raw[:500]
                if result_size_bytes is None:
                    result_size_bytes = len(raw)
            except (TypeError, ValueError):
                preview = str(result_content)[:500]

        await self._conn.execute(
            """UPDATE spans SET
               end_time = datetime('now'),
               latency_ms = ?,
               result_content_preview = ?,
               result_size_bytes = ?,
               result_is_error = ?,
               upstream_llm_tokens = ?,
               downstream_llm_tokens = ?,
               status = ?,
               attributes_json = json_patch(COALESCE(attributes_json, '{}'), ?)
               WHERE id = ?""",
            (
                latency_ms,
                preview,
                result_size_bytes,
                1 if result_is_error else 0,
                upstream_llm_tokens,
                downstream_llm_tokens,
                status,
                json.dumps(attributes) if attributes else "{}",
                span_id,
            ),
        )
        await self._conn.commit()

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    async def get_trace(
        self,
        trace_id: str,
    ) -> Optional[tuple[dict, list[dict]]]:
        """Get a trace and all its spans."""
        assert self._conn is not None

        cursor = await self._conn.execute(
            "SELECT * FROM traces WHERE id = ?",
            (trace_id,),
        )
        trace_row = await cursor.fetchone()
        if not trace_row:
            return None

        cursor2 = await self._conn.execute(
            "SELECT * FROM spans WHERE trace_id = ? ORDER BY seq, start_time",
            (trace_id,),
        )
        span_rows = await cursor2.fetchall()

        return (dict(trace_row), [dict(r) for r in span_rows])

    async def list_traces(
        self,
        limit: int = 20,
        offset: int = 0,
        mcp_server: Optional[str] = None,
        time_from: Optional[datetime] = None,
        time_to: Optional[datetime] = None,
    ) -> list[dict]:
        """List traces with optional filters."""
        assert self._conn is not None

        query = "SELECT * FROM traces WHERE 1=1"
        params: list[Any] = []

        if mcp_server:
            query += " AND mcp_servers LIKE ?"
            params.append(f"%{mcp_server}%")
        if time_from:
            query += " AND timestamp >= ?"
            params.append(time_from.isoformat())
        if time_to:
            query += " AND timestamp <= ?"
            params.append(time_to.isoformat())

        query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        cursor = await self._conn.execute(query, params)
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_mcp_server_stats(self) -> list[dict]:
        """Get aggregated stats per MCP server."""
        assert self._conn is not None

        cursor = await self._conn.execute("""
            SELECT
                mcp_server_name,
                COUNT(*) as call_count,
                AVG(latency_ms) as avg_latency_ms,
                MAX(latency_ms) as max_latency_ms,
                SUM(result_size_bytes) as total_result_bytes,
                SUM(CASE WHEN result_is_error THEN 1 ELSE 0 END) as error_count
            FROM spans
            WHERE mcp_server_name IS NOT NULL
              AND span_type = 'mcp.tool.call'
            GROUP BY mcp_server_name
            ORDER BY call_count DESC
        """)
        return [dict(r) for r in await cursor.fetchall()]

    async def get_tool_stats(
        self,
        mcp_server: Optional[str] = None,
    ) -> list[dict]:
        """Get aggregated stats per MCP tool."""
        assert self._conn is not None

        query = """
            SELECT
                mcp_server_name,
                tool_name,
                COUNT(*) as call_count,
                AVG(latency_ms) as avg_latency_ms,
                MIN(latency_ms) as min_latency_ms,
                MAX(latency_ms) as max_latency_ms,
                AVG(result_size_bytes) as avg_result_bytes,
                SUM(CASE WHEN result_is_error THEN 1 ELSE 0 END) as error_count
            FROM spans
            WHERE span_type = 'mcp.tool.call'
              AND tool_name IS NOT NULL
        """
        params: list[Any] = []
        if mcp_server:
            query += " AND mcp_server_name = ?"
            params.append(mcp_server)

        query += " GROUP BY mcp_server_name, tool_name ORDER BY call_count DESC"

        cursor = await self._conn.execute(query, params)
        return [dict(r) for r in await cursor.fetchall()]

    async def cleanup_old_traces(self, retention_days: int = 30) -> int:
        """Delete traces older than retention_days. Returns count deleted."""
        assert self._conn is not None
        cutoff = datetime.utcnow() - timedelta(days=retention_days)

        cursor = await self._conn.execute(
            "DELETE FROM traces WHERE timestamp < ?",
            (cutoff.isoformat(),),
        )
        await self._conn.commit()
        return cursor.rowcount

    # ------------------------------------------------------------------
    # LLM API calls (optional capture proxy)
    # ------------------------------------------------------------------

    # Everything but the request body, which can be megabytes.
    _LLM_LIST_COLUMNS = (
        "id, timestamp, provider, endpoint, model, session_id, "
        "session_id_source, stream, status, status_code, error_type, "
        "error_message, stop_reason, request_id, input_tokens, output_tokens, "
        "cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, "
        "reasoning_tokens, cost_usd, first_byte_ms, ttft_ms, total_ms, "
        "thinking_ms, answer_ms, tool_use_ms, output_tokens_per_s, "
        "request_bytes, response_bytes, request_stats, request_headers, "
        "capture_note, request_json IS NOT NULL AS has_request_body"
    )

    @staticmethod
    def _llm_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        for key in ("request_stats", "request_headers"):
            try:
                d[key] = json.loads(d[key]) if d.get(key) else None
            except ValueError:
                d[key] = None
        if "has_request_body" in d:
            d["has_request_body"] = bool(d["has_request_body"])
        d["stream"] = bool(d.get("stream"))
        return d

    async def insert_llm_call(self, call: dict[str, Any]) -> str:
        """Store one captured LLM call (keys of ``call`` are column names)."""
        assert self._conn is not None
        call = dict(call)
        call.setdefault("id", str(uuid.uuid4()))
        cols = list(call)
        await self._conn.execute(
            f"INSERT INTO llm_calls ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            [call[c] for c in cols],
        )
        await self._conn.commit()
        return call["id"]

    async def list_llm_calls(
        self,
        limit: int = 50,
        offset: int = 0,
        session_id: Optional[str] = None,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        status: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
        order: str = "desc",
    ) -> tuple[list[dict[str, Any]], int]:
        """Newest calls first (``order='asc'`` for chronological) and the
        total number matching the filters. Request bodies are left out."""
        assert self._conn is not None
        where, params = [], []
        for column, value in (
            ("session_id", session_id),
            ("model", model),
            ("provider", provider),
            ("status", status),
        ):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        if since:
            where.append("timestamp >= ?")
            params.append(since)
        if until:
            where.append("timestamp <= ?")
            params.append(until)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        direction = "ASC" if order == "asc" else "DESC"

        cursor = await self._conn.execute(
            f"SELECT COUNT(*) AS n FROM llm_calls{clause}", params
        )
        total = (await cursor.fetchone())["n"]
        cursor = await self._conn.execute(
            f"SELECT {self._LLM_LIST_COLUMNS} FROM llm_calls{clause} "
            f"ORDER BY timestamp {direction}, rowid {direction} "
            "LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        return [self._llm_row(r) for r in await cursor.fetchall()], total

    async def get_llm_call(self, call_id: str) -> Optional[dict[str, Any]]:
        """One call including the parsed request body under ``request``."""
        assert self._conn is not None
        cursor = await self._conn.execute(
            f"SELECT {self._LLM_LIST_COLUMNS}, request_json "
            "FROM llm_calls WHERE id = ?",
            (call_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        d = self._llm_row(row)
        raw = d.pop("request_json", None)
        try:
            d["request"] = json.loads(raw) if raw else None
        except ValueError:
            d["request"] = None
        return d

    async def prune_llm_calls(
        self,
        max_calls: Optional[int] = None,
        max_age_days: Optional[int] = None,
    ) -> int:
        """Apply retention: drop calls older than ``max_age_days`` and keep
        only the newest ``max_calls``. Returns the number deleted."""
        assert self._conn is not None
        deleted = 0
        if max_age_days:
            cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
            cursor = await self._conn.execute(
                "DELETE FROM llm_calls WHERE timestamp < ?",
                (cutoff.strftime("%Y-%m-%d %H:%M:%S"),),
            )
            deleted += cursor.rowcount
        if max_calls:
            cursor = await self._conn.execute(
                """DELETE FROM llm_calls WHERE rowid IN (
                       SELECT rowid FROM llm_calls
                       ORDER BY timestamp DESC, rowid DESC
                       LIMIT -1 OFFSET ?)""",
                (max_calls,),
            )
            deleted += cursor.rowcount
        await self._conn.commit()
        return deleted
