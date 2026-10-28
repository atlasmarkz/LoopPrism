"""Read routes for calls recorded by the LLM API capture proxy."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request

router = APIRouter(tags=["llm-calls"])


@router.get("/llm-calls/status")
async def llm_capture_status(request: Request):
    """Whether capture is running in this process, and how it is configured."""
    collector = request.app.state.collector
    _, total = await collector.list_llm_calls(limit=1)
    status = getattr(request.app.state, "llm_status", None)
    result: dict = {"enabled": status is not None, "stored_calls": total}
    if status:
        s = status["settings"]
        result.update(
            proxy_port=status["proxy_port"],
            store_request_bodies=s.store_request_bodies,
            max_calls=s.max_calls,
            retention_days=s.retention_days,
            upstreams=s.upstreams,
        )
    return result


@router.get("/llm-calls")
async def list_llm_calls(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session_id: Optional[str] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    status: Optional[str] = Query(None, description="ok | error | aborted"),
    since: Optional[str] = Query(None, description="UTC 'YYYY-MM-DD HH:MM:SS'"),
    until: Optional[str] = None,
    order: str = Query("desc", pattern="^(asc|desc)$"),
):
    """Captured LLM calls, newest first. Request bodies are not included."""
    calls, total = await request.app.state.collector.list_llm_calls(
        limit=limit,
        offset=offset,
        session_id=session_id,
        model=model,
        provider=provider,
        status=status,
        since=since,
        until=until,
        order=order,
    )
    return {"calls": calls, "total": total, "limit": limit, "offset": offset}


@router.get("/llm-calls/{call_id}")
async def get_llm_call(call_id: str, request: Request):
    """One call with its full request (system, tools, messages) if stored."""
    call = await request.app.state.collector.get_llm_call(call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="LLM call not found")
    return call
