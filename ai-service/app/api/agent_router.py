"""
ai-service/app/api/agent_router.py

FastAPI router for the Agent chat system.

Endpoints:
  POST /agents/chat       - SSE streaming chat response
  GET  /agents/sessions    - List user sessions
  GET  /agents/health      - Agent system health check

The /agents/chat endpoint uses Server-Sent Events (SSE) to stream
AgentEvents in real-time to the frontend. Each event is a JSON line
in SSE format.

Security: All endpoints validate the X-AI-Secret header (same as
other ai-service endpoints) or accept proxied JWT from lms-service.
"""
from __future__ import annotations

import logging

import httpx
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request, Query
from uuid import UUID
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agents.core.orchestrator import handle_chat_message
from app.agents.memory.mtm import mtm
from app.core.config import get_settings
from app.services.course_search import CourseSearchRequest, run_course_search, search_scope

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/agents", tags=["agents"])


# -- Request/Response models --------------------------------------------------

class UserContext(BaseModel):
    """User identity context injected from the frontend JWT session."""
    name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[str] = None


class ActiveCourseHint(BaseModel):
    """
    Hint from the frontend about a course the user has access to.

    Accepted for client compatibility. Browser hints cannot seed the
    authorization/context cache; the agent loads courses through LMS.
    """
    id: int
    title: Optional[str] = None
    status: Optional[str] = None
    role: Optional[str] = None  # "owner" | "student"


class SystemContext(BaseModel):
    """
    Out-of-band context the FE supplies when the user opens "Ask AI"
    from inside a micro-lesson. This is invisibly stitched into the
    agent's system prompt so the model knows exactly which lesson the
    student is reading, without bloating the visible chat history.

    Fields are optional - the FE typically provides ``lesson_text``
    plus ``lesson_id`` / ``node_id``. The model never sees this dict
    raw; it is rendered through ``_format_system_context`` in
    ``agents/core/prompts.py``.
    """
    lesson_id: Optional[int] = None
    lesson_title: Optional[str] = None
    node_id: Optional[int] = None
    course_id: Optional[int] = None
    lesson_text: Optional[str] = Field(default=None, max_length=20000)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=5000)
    agent_type: str = Field(
        default="mentor",
        pattern="^(teacher|mentor)$",
    )
    course_id: Optional[int] = None
    session_id: Optional[str] = None
    request_id: Optional[UUID] = None
    user_id: int = Field(..., gt=0)
    user_context: Optional[UserContext] = None
    active_courses: Optional[list[ActiveCourseHint]] = None
    page_context: Optional[dict] = None
    system_context: Optional[SystemContext] = None
    chat_mode: str = Field(default="standard", pattern="^(flash|standard|deep)$")


class RenameSessionRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)


class SessionListResponse(BaseModel):
    sessions: list[dict]


# -- Auth helper --------------------------------------------------------------

def _verify_secret(x_ai_secret: str | None):
    """Verify the X-AI-Secret header."""
    if not x_ai_secret or x_ai_secret != settings.ai_service_secret:
        raise HTTPException(status_code=401, detail="Invalid AI service secret")


@router.post("/course-search")
async def course_search_endpoint(
    body: CourseSearchRequest,
    x_ai_secret: str | None = Header(None, alias="X-AI-Secret"),
):
    _verify_secret(x_ai_secret)
    async with httpx.AsyncClient(timeout=5) as client:
        try:
            scope = await search_scope(client, body)
            return await run_course_search(body, scope, client)
        except PermissionError:
            raise HTTPException(status_code=403, detail="Course unavailable for this role") from None
        except (httpx.HTTPError, TimeoutError, ValueError):
            logger.warning("Course search unavailable", exc_info=True)
            raise HTTPException(status_code=503, detail="Course search unavailable") from None


# -- SSE Chat Endpoint -------------------------------------------------------

@router.post("/chat")
async def chat_endpoint(
    body: ChatRequest,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """
    SSE streaming chat endpoint.

    The client sends a POST with the message and receives a stream
    of Server-Sent Events. Each event is a JSON object with:
      - type: event type (text_delta, tool_start, tool_result, etc.)
      - data: event payload
      - session_id: the active session
      - turn_id: identifier for this turn

    Example frontend usage:
    ```javascript
    const response = await fetch('/api/ai/agents/chat', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-AI-Secret': '...'},
        body: JSON.stringify({message: "Explain OOP", agent_type: "mentor", user_id: 1, chat_mode: "flash"}),
    });
    const reader = response.body.getReader();
    // Read SSE events...
    ```
    """
    _verify_secret(x_ai_secret)

    if body.request_id:
        from app.agents.core import chat_execution
        if not body.session_id:
            raise HTTPException(400, "A session is required for a resumable turn")
        await _owned_session(body.session_id, body.user_id, body.agent_type)
        payload = body.model_dump(mode="json")
        async def source():
            async for event in handle_chat_message(
                **{key: value for key, value in payload.items() if key not in {"request_id", "active_courses"}},
                active_courses_hint=payload.get("active_courses"),
            ):
                yield event
        await chat_execution.start(body.user_id, body.session_id, str(body.request_id), payload, source)
        return _execution_stream(chat_execution.replay(body.user_id, body.session_id, str(body.request_id)))

    logger.info(
        "Chat request: user=%d, agent=%s, mode=%s, msg='%s'",
        body.user_id, body.agent_type, body.chat_mode, body.message[:60],
    )

    async def event_stream():
        try:
            active_hint = (
                [c.model_dump() for c in body.active_courses]
                if body.active_courses else None
            )
            async for event in handle_chat_message(
                user_id=body.user_id,
                agent_type=body.agent_type,
                message=body.message,
                course_id=body.course_id,
                session_id=body.session_id,
                user_context=body.user_context.model_dump() if body.user_context else None,
                active_courses_hint=active_hint,
                page_context=body.page_context,
                system_context=body.system_context.model_dump() if body.system_context else None,
                chat_mode=body.chat_mode,
            ):
                yield event.to_sse()
        except Exception as exc:
            logger.error("Chat stream error: %s", exc)
            from app.agents.events import AgentEvent, AgentEventType
            error_event = AgentEvent(
                type=AgentEventType.ERROR,
                data={"error": str(exc)},
                session_id=body.session_id or "error",
            )
            yield error_event.to_sse()

    from app.agents.core.sse_keepalive import with_keepalive

    return StreamingResponse(
        with_keepalive(event_stream()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # disable nginx buffering
        },
    )


# -- Session history ----------------------------------------------------------

async def _owned_session(session_id: str, user_id: int, agent_type: str | None = None):
    info = await mtm.get_session(session_id)
    if not info or info["user_id"] != user_id or (agent_type and info["agent_type"] != agent_type):
        raise HTTPException(404, "Conversation not found")


def _execution_stream(source):
    return StreamingResponse(source, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@router.get("/sessions/{session_id}/turn")
async def get_chat_execution(session_id: str, user_id: int = Query(..., gt=0),
                             x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    _verify_secret(x_ai_secret)
    await _owned_session(session_id, user_id)
    from app.agents.core import chat_execution
    return {"turn": await chat_execution.latest(user_id, session_id)}


@router.get("/sessions/{session_id}/turn/events")
async def replay_chat_execution(session_id: str, request_id: UUID, after: int = Query(0, ge=0, le=20000),
                                user_id: int = Query(..., gt=0),
                                x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    _verify_secret(x_ai_secret)
    await _owned_session(session_id, user_id)
    from app.agents.core import chat_execution
    await chat_execution.inspect(user_id, session_id, str(request_id))
    return _execution_stream(chat_execution.replay(user_id, session_id, str(request_id), after))


class CancelChatExecution(BaseModel):
    request_id: UUID
    user_id: int = Field(..., gt=0)


@router.post("/sessions/{session_id}/turn/cancel")
async def cancel_chat_execution(session_id: str, body: CancelChatExecution,
                                x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret")):
    _verify_secret(x_ai_secret)
    await _owned_session(session_id, body.user_id)
    from app.agents.core import chat_execution
    return await chat_execution.cancel(body.user_id, session_id, str(body.request_id))

@router.get("/sessions")
async def list_sessions(
    user_id: int,
    agent_type: Optional[str] = None,
    limit: int = 10,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """List recent chat sessions for a user."""
    _verify_secret(x_ai_secret)

    sessions = await mtm.list_sessions(
        user_id=user_id,
        agent_type=agent_type,
        limit=limit,
    )
    return {"sessions": sessions}

class NewSessionRequest(BaseModel):
    user_id: int
    agent_type: str = Field(pattern="^(teacher|mentor)$")
    course_id: Optional[int] = None

@router.post("/sessions/new")
async def create_new_session(
    body: NewSessionRequest,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Force create a completely new session (instead of reusing recent)."""
    _verify_secret(x_ai_secret)
    session_data = await mtm.create_new_session(
        user_id=body.user_id,
        agent_type=body.agent_type,
        course_id=body.course_id,
    )
    return session_data

@router.get("/sessions/{session_id}/messages")
async def get_session_messages(
    session_id: str,
    user_id: int,
    limit: int = 100,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Get the persistent message history for a session."""
    _verify_secret(x_ai_secret)
    from app.agents.memory.message_store import message_store
    messages = await message_store.get_messages(session_id=session_id, limit=limit, user_id=user_id)
    return {"messages": messages}


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Delete a session and cascade delete its messages."""
    _verify_secret(x_ai_secret)
    await mtm.delete_session(session_id)
    return {"status": "ok"}


@router.put("/sessions/{session_id}")
async def rename_session(
    session_id: str,
    body: RenameSessionRequest,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Rename a session's title."""
    _verify_secret(x_ai_secret)
    await mtm.update_title(session_id, body.title)
    return {"status": "ok", "title": body.title}


# -- Notebook CRUD Proxy -------------------------------------------------------

class NotebookEntryRequest(BaseModel):
    title: str
    content: str
    course_id: Optional[int] = None
    node_id: Optional[int] = None
    annotation: Optional[dict] = None

@router.get("/notebook")
async def list_notebook(
    user_id: int,
    course_id: Optional[int] = None,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Proxy request to personalize-service to load saved notebook entries."""
    _verify_secret(x_ai_secret)
    import httpx
    url = f"{settings.personalize_service_url}/personalize/notebook"
    params = {"user_id": user_id}
    if course_id is not None:
        params["course_id"] = course_id
    headers = {"X-AI-Secret": settings.ai_service_secret}
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(url, params=params, headers=headers)
        if res.status_code != 200:
            raise HTTPException(status_code=res.status_code, detail=res.text)
        return {"notes": res.json()}
    except Exception as e:
        logger.error(f"Failed to proxy list_notebook: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/notebook")
async def create_notebook_entry(
    body: NotebookEntryRequest,
    user_id: int,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Save a student-authored or explicitly approved AI note."""
    _verify_secret(x_ai_secret)
    title, content = body.title.strip(), body.content.strip()
    if not title or not content:
        raise HTTPException(status_code=400, detail="title and content are required")
    if len(title) > 180 or len(content) > 100_000:
        raise HTTPException(status_code=400, detail="notebook entry is too large")
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.post(
                f"{settings.personalize_service_url}/personalize/notebook",
                json={"user_id": user_id, "title": title, "content": content, "course_id": body.course_id, "node_id": body.node_id, "annotation": body.annotation},
                headers={"X-AI-Secret": settings.ai_service_secret},
            )
        if res.status_code != 200:
            raise HTTPException(status_code=res.status_code, detail=res.text)
        return res.json()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to save notebook entry: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/notebook/{entry_id}")
async def update_notebook_entry(
    entry_id: str,
    body: NotebookEntryRequest,
    user_id: int,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Update an existing notebook entry (title/content)."""
    _verify_secret(x_ai_secret)
    title, content = body.title.strip(), body.content.strip()
    if not title or not content:
        raise HTTPException(status_code=400, detail="title and content are required")
    if len(title) > 180 or len(content) > 100_000:
        raise HTTPException(status_code=400, detail="notebook entry is too large")
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.put(
                f"{settings.personalize_service_url}/personalize/notebook/{entry_id}",
                json={"user_id": user_id, "title": title, "content": content, **({"annotation": body.annotation} if "annotation" in body.model_fields_set else {})},
                headers={"X-AI-Secret": settings.ai_service_secret},
            )
        if res.status_code != 200:
            raise HTTPException(status_code=res.status_code, detail=res.text)
        return res.json()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update notebook entry: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/notebook/{entry_id}")
async def delete_notebook_entry(
    entry_id: str,
    user_id: int,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Proxy request to personalize-service to delete a notebook entry."""
    _verify_secret(x_ai_secret)
    import httpx
    url = f"{settings.personalize_service_url}/personalize/notebook/{entry_id}"
    params = {"user_id": user_id}
    headers = {"X-AI-Secret": settings.ai_service_secret}
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.delete(url, params=params, headers=headers)
        if res.status_code != 200:
            raise HTTPException(status_code=res.status_code, detail=res.text)
        return res.json()
    except Exception as e:
        logger.error(f"Failed to proxy delete_notebook_entry: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


# -- Notifications Proxy --------------------------------------------------------

@router.get("/notifications")
async def list_notifications(
    user_id: int,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """Proxy request to personalize-service to load study alerts."""
    _verify_secret(x_ai_secret)
    import httpx
    url = f"{settings.personalize_service_url}/personalize/analytics/gold/struggle-alerts"
    params = {"user_id": user_id}
    headers = {"X-AI-Secret": settings.ai_service_secret}
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(url, params=params, headers=headers)
        if res.status_code != 200:
            raise HTTPException(status_code=res.status_code, detail=res.text)
        return {"alerts": res.json()}
    except Exception as e:
        logger.error(f"Failed to proxy list_notifications: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


# -- Message feedback ---------------------------------------------------------

class FeedbackRequest(BaseModel):
    """Thumbs up/down on a specific assistant message."""
    message_id: int = Field(..., gt=0)
    session_id: str = Field(..., min_length=1)
    rating: Optional[str] = Field(..., pattern="^(like|dislike)$")


@router.post("/feedback")
async def submit_message_feedback(
    body: FeedbackRequest,
    user_id: int,
    x_ai_secret: Optional[str] = Header(None, alias="X-AI-Secret"),
):
    """
    Persist per-message feedback for offline quality evaluation.

    The message must exist and belong to the given session; the (message,
    user) pair is unique - re-rating the same message updates the rating.
    """
    _verify_secret(x_ai_secret)
    from app.core.database import get_ai_conn

    try:
        async with get_ai_conn() as conn:
            owner = await conn.fetchrow(
                """SELECT m.id
                   FROM agent_messages m
                   JOIN agent_sessions s ON s.id = m.session_id
                   WHERE m.id = $1 AND m.session_id = $2 AND s.user_id = $3 AND m.role = 'assistant'""",
                body.message_id, body.session_id, user_id,
            )
            if not owner:
                raise HTTPException(status_code=404, detail="Message not found for this user/session")

            if body.rating is None:
                await conn.execute(
                    "DELETE FROM agent_message_feedback WHERE message_id = $1 AND user_id = $2",
                    body.message_id, user_id,
                )
            else:
                await conn.execute(
                    """INSERT INTO agent_message_feedback (message_id, session_id, user_id, rating)
                       VALUES ($1, $2, $3, $4)
                       ON CONFLICT (message_id, user_id)
                       DO UPDATE SET rating = EXCLUDED.rating, created_at = NOW()""",
                    body.message_id, body.session_id, user_id, body.rating,
                )

        return {"status": "ok", "rating": body.rating}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to store feedback: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


# -- Health check -------------------------------------------------------------

@router.get("/health")
async def agent_health():
    """Agent system health check."""
    from app.agents.tools.registry import list_all_tools

    tools = list_all_tools()
    return {
        "status": "ok",
        "agents": list(tools.keys()),
        "tools": {k: len(v) for k, v in tools.items()},
    }
