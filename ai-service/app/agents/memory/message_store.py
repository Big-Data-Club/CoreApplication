"""
ai-service/app/agents/memory/message_store.py

Persistent Message Store for Agent Chat History.
Saves exact conversation turns to PostgreSQL so they survive beyond Redis TTL.
Also supplies bounded, owner-scoped dialogue when Redis expires or is stale.
"""
import json
import logging
from contextvars import ContextVar
from typing import Optional

from app.core.database import get_ai_conn

logger = logging.getLogger(__name__)
active_chat_request: ContextVar[str | None] = ContextVar("active_chat_request", default=None)


def _custom_json_serializer(obj):
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return obj.model_dump()
    if hasattr(obj, "dict") and callable(obj.dict):
        return obj.dict()
    try:
        return str(obj)
    except Exception:
        return "<Unserializable Object>"


class MessageStore:
    async def search_history(self, session_id: str, user_id: int, query: str = "", limit: int = 10, role: str = "user") -> list[dict]:
        """Literal, bounded archive lookup; ownership remains in the SQL query."""
        needle = query[:160].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        async with get_ai_conn() as conn:
            rows = await conn.fetch(
                """SELECT id,role,content FROM (
                     SELECT m.id,m.role,m.content FROM agent_messages m
                     JOIN agent_sessions s ON s.id=m.session_id
                     WHERE m.session_id=$1 AND s.user_id=$2
                       AND m.role IN ('user','assistant') AND ($3='all' OR m.role=$3)
                       AND ($4='' OR m.content ILIKE $5 ESCAPE E'\\\\')
                     ORDER BY m.id DESC LIMIT $6
                   ) history ORDER BY id""",
                session_id, user_id, role, query[:160], f"%{needle}%", min(max(limit, 1), 20),
            )
        return [dict(row) for row in rows]

    async def get_recent_context(self, session_id: str, user_id: int, limit: int = 30) -> list[dict]:
        """Return the latest dialogue, chronologically; failures must not look empty."""
        async with get_ai_conn() as conn:
            rows = await conn.fetch(
                """SELECT id, role, content, metadata FROM (
                     SELECT m.id, m.role, m.content, m.metadata
                     FROM agent_messages m JOIN agent_sessions s ON s.id = m.session_id
                     WHERE m.session_id = $1 AND s.user_id = $2
                       AND m.role IN ('user', 'assistant')
                     ORDER BY m.id DESC LIMIT $3
                   ) recent ORDER BY id ASC""", session_id, user_id, min(max(limit, 1), 100),
            )
        result = []
        for row in rows:
            meta = row["metadata"] or {}
            if isinstance(meta, str):
                meta = json.loads(meta)
            role = row["role"]
            if ((meta.get("context") or {}).get("status") in {
                    "needs_course_choice", "needs_data", "needs_clarification"
                } and role == "assistant"):
                role = "clarification"
            content = row["content"] or ""
            if meta.get("incomplete") and role == "assistant":
                content += "\n[This earlier answer was interrupted/incomplete.]"
            result.append({"role": role, "content": content})
        return result

    async def get_unconsolidated(
        self, session_id: str, user_id: int, after_id: int, limit: int = 100,
    ) -> list[dict]:
        """Read a bounded, ordered batch only for the session owner.

        Errors propagate: a worker must not advance its cursor on an empty
        result caused by a transient database failure.
        """
        async with get_ai_conn() as conn:
            rows = await conn.fetch(
                """SELECT m.id, m.role, m.content
                   FROM agent_messages AS m
                   JOIN agent_sessions AS s ON s.id = m.session_id
                   WHERE m.session_id = $1 AND s.user_id = $2 AND m.id > $3
                     AND m.role IN ('user', 'assistant')
                   ORDER BY m.id ASC LIMIT $4""",
                session_id, user_id, after_id, limit,
            )
        return [dict(row) for row in rows]

    async def save_message(
        self,
        session_id: str,
        role: str,
        content: str,
        metadata: Optional[dict] = None
    ) -> Optional[int]:
        """Save a single message to persistent history. Returns the DB id."""
        if active_chat_request.get():
            metadata = {**(metadata or {}), "request_id": active_chat_request.get()}
        try:
            async with get_ai_conn() as conn:
                row = await conn.fetchrow(
                    """INSERT INTO agent_messages (session_id, role, content, metadata)
                       VALUES ($1, $2, $3, $4::jsonb)
                       RETURNING id""",
                    session_id,
                    role,
                    content,
                    json.dumps(metadata, ensure_ascii=False, default=_custom_json_serializer) if metadata else '{}'
                )
                return int(row["id"]) if row else None
        except Exception as exc:
            logger.error("Failed to save message to persistent store: %s", exc)
            return None

    async def get_messages(self, session_id: str, limit: int = 100, *, user_id: int) -> list[dict]:
        """Retrieve recent persistent messages for a session."""
        try:
            async with get_ai_conn() as conn:
                rows = await conn.fetch(
                    """SELECT * FROM (
                         SELECT m.id, m.role, m.content, m.metadata, m.created_at, f.rating AS feedback
                         FROM agent_messages m JOIN agent_sessions s ON s.id = m.session_id
                         LEFT JOIN agent_message_feedback f ON f.message_id = m.id AND f.user_id = $3
                         WHERE m.session_id = $1 AND s.user_id = $3
                         ORDER BY m.id DESC LIMIT $2
                       ) recent ORDER BY id ASC""",
                    session_id,
                    min(max(limit, 1), 200), user_id,
                )
            
            result = []
            for row in rows:
                meta = row["metadata"]
                if isinstance(meta, str):
                    meta = json.loads(meta)
                
                result.append({
                    "id": str(row["id"]),
                    "role": row["role"],
                    "feedback": row["feedback"],
                    "content": row["content"],
                    "metadata": meta or {},
                    "created_at": row["created_at"].isoformat() if row["created_at"] else None
                })
            return result
        except Exception as exc:
            logger.error("Failed to fetch persistent messages: %s", exc)
            raise


# Singleton
message_store = MessageStore()
