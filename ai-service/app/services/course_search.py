"""Read-only search and course-scoped profile views for Cowork."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.database import get_ai_conn
from app.services.graphrag_service import graphrag_service

SearchRole = Literal["student", "teacher"]
settings = get_settings()


class CourseSearchRequest(BaseModel):
    user_id: int = Field(gt=0)
    course_id: int = Field(gt=0)
    role: SearchRole
    query: str = Field(default="", max_length=1000)
    graph: bool = True
    personalize: bool = False
    limit: int = Field(default=10, ge=1, le=15)


@dataclass
class SearchScope:
    course_id: int
    role: SearchRole
    titles: dict[int, str]
    failed_sources: list[dict]


async def search_scope(client: httpx.AsyncClient, request: CourseSearchRequest) -> SearchScope:
    # Resolve membership before each search or profile read, including after role changes.
    res = await client.get(
        f"{settings.lms_service_url.rstrip('/')}/api/v1/courses/{request.course_id}/search-scope",
        headers={"X-API-Secret": settings.ai_service_secret, "X-User-Id": str(request.user_id)},
        params={"role": request.role},
    )
    if res.status_code in (403, 404):
        raise PermissionError
    res.raise_for_status()
    rows = res.json()["data"]
    failures = [
        {"content_id": row["id"], "title": row["title"]}
        for row in rows if request.role == "teacher" and row.get("index_failed")
    ]
    return SearchScope(request.course_id, request.role, {row["id"]: row["title"] for row in rows}, failures)


async def visible_concepts(scope: SearchScope, ids: set[int] | None = None) -> dict[int, dict]:
    if ids == set() or not scope.titles:
        return {}
    async with get_ai_conn() as conn:
        rows = await conn.fetch("""
            SELECT id, COALESCE(NULLIF(name_vi, ''), name) AS title, source_content_id
            FROM knowledge_nodes
            WHERE course_id = $1 AND ($2::bigint[] IS NULL OR id = ANY($2::bigint[]))
                AND source_content_id = ANY($3::bigint[])
        """, scope.course_id, list(ids) if ids is not None else None, list(scope.titles))
    return {row["id"]: dict(row) for row in rows}


async def load_profile(client: httpx.AsyncClient, scope: SearchScope, user_id: int) -> dict:
    path = (
        f"student/{user_id}/course/{scope.course_id}" if scope.role == "student"
        else f"teaching/course/{scope.course_id}"
    )
    try:
        res = await client.get(
            f"{settings.personalize_service_url.rstrip('/')}/personalize/{path}",
            headers={"X-AI-Secret": settings.ai_service_secret}, timeout=3,
        )
        res.raise_for_status()
        data = res.json()
    except (httpx.HTTPError, ValueError):
        return {"status": "unavailable", "concepts": []}

    if scope.role == "student":
        raw = [{"node_id": node_id} for node_id in data.get("struggle_nodes", [])[:20]]
        metrics = {key: data.get(key) for key in (
            "completed_lessons", "correct_checks_count", "incorrect_checks_count", "last_updated",
        )}
        status = "ready" if data.get("profile_available") else "empty"
    else:
        raw = data.get("concepts", [])
        metrics = {}
        status = "ready" if raw else "empty"

    names = await visible_concepts(scope, {row["node_id"] for row in raw})
    concepts = [
        {**row, "title": names[row["node_id"]]["title"]}
        for row in raw if row["node_id"] in names
    ]
    if scope.role == "teacher" and not concepts:
        status = "empty"
    return {"status": status, "concepts": concepts, **metrics}


async def run_course_search(
    request: CourseSearchRequest, scope: SearchScope, client: httpx.AsyncClient,
) -> dict:
    query = request.query.strip()
    if not query:
        return {
            "role": scope.role,
            "profile": await load_profile(client, scope, request.user_id),
            "index_failures": scope.failed_sources[:10],
            "index_failure_count": len(scope.failed_sources),
        }

    profile = None
    if request.personalize and scope.role == "student":
        profile = await load_profile(client, scope, request.user_id)
    weak_nodes = [row["node_id"] for row in profile["concepts"]] if profile else []

    started = monotonic()
    async with asyncio.timeout(15):
        names = await visible_concepts(scope) if request.graph else {}
        ctx = await graphrag_service.retrieve(
            query=query, course_id=scope.course_id, content_ids=list(scope.titles),
            top_k=request.limit, min_similarity=0.2, direct_search=True,
            graph_enabled=request.graph, weak_node_ids=weak_nodes, allowed_node_ids=list(names),
        )
    if ctx.base_failed:
        raise TimeoutError("Base retrieval unavailable")

    results = []
    for rank, chunk in enumerate(
        (chunk for chunk in ctx.ranked_chunks if chunk.content_id in scope.titles), 1,
    ):
        results.append({
            "rank": rank,
            "chunk_id": chunk.chunk_id,
            "reference": {
                "title": scope.titles[chunk.content_id],
                # The stored match preserves Markdown and avoids repeated overlap from hydrated parents.
                "content": chunk.child_text or chunk.chunk_text,
                "source_type": "material",
                "content_id": chunk.content_id,
                "page_number": chunk.page_number,
                "start_time_sec": chunk.start_time_sec,
                "end_time_sec": chunk.end_time_sec,
            },
            "trace": {
                "vector_rank": chunk.vector_rank,
                "keyword_rank": chunk.keyword_rank,
                "base_rank": ctx.base_ranks.get(chunk.chunk_id),
                "via_graph": chunk.chunk_id in ctx.graph_chunk_ids,
                "profile_boost": chunk.chunk_id in ctx.boosted_chunk_ids,
                "parent_context": chunk.child_text is not None,
                "concept": names.get(chunk.node_id, {}).get("title"),
            },
        })
    return {
        "role": scope.role, "results": results,
        "trace": {
            "elapsed_ms": round((monotonic() - started) * 1000),
            "candidate_count": ctx.total_candidates,
            "graph_status": ctx.graph_status,
            "edges": [
                {"from": names[edge.source]["title"], "to": names[edge.target]["title"], "type": edge.relation_type}
                for edge in ctx.edges if edge.source in names and edge.target in names
            ][:12],
            "prerequisites": [names[node_id]["title"] for node_id in ctx.prereq_node_ids if node_id in names][:8],
            "personalization": (
                "off" if profile is None else
                "unavailable" if profile["status"] == "unavailable" else
                "applied" if any(hit["trace"]["profile_boost"] for hit in results) else "no_match"
            ),
        },
    }
