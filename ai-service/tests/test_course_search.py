from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services import course_search
from app.services.course_search import CourseSearchRequest, SearchScope
from app.services.graphrag_service import GraphRAGContext
from app.services.rag_service import RetrievedChunk


def request(**kwargs):
    return CourseSearchRequest(user_id=7, course_id=23, **kwargs)


@pytest.mark.asyncio
async def test_scope_passes_acting_role_to_lms_and_refuses_denied_course():
    def reply(call: httpx.Request):
        assert call.url.params["role"] == "teacher"
        assert call.headers["X-User-Id"] == "7"
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(PermissionError):
            await course_search.search_scope(client, request(role="teacher"))


@pytest.mark.asyncio
async def test_search_uses_only_lms_sources_and_allowlisted_graph(monkeypatch):
    def chunk(content_id):
        return RetrievedChunk(content_id, "excerpt", 0.45, "pdf", 3, None, None, content_id, 4, "vi", vector_rank=2)

    allowed = chunk(100)
    allowed.child_text = "## Figures\n\n" + ("Figure caption. " * 76) + "\n\n![Figure](https://example.test/figure.png)"
    context = GraphRAGContext(query="query", ranked_chunks=[chunk(101), allowed], base_ranks={100: 5})
    retrieve = AsyncMock(return_value=context)
    monkeypatch.setattr(course_search.graphrag_service, "retrieve", retrieve)
    monkeypatch.setattr(course_search, "visible_concepts", AsyncMock(return_value={4: {"title": "Concept"}}))
    profile = AsyncMock(return_value={"status": "ready", "concepts": [{"node_id": 4}]})
    monkeypatch.setattr(course_search, "load_profile", profile)
    scope = SearchScope(23, "student", {100: "Published"}, [])

    result = await course_search.run_course_search(
        request(role="student", query="query", personalize=True), scope, SimpleNamespace(),
    )

    kwargs = retrieve.await_args.kwargs
    assert (kwargs["content_ids"], kwargs["allowed_node_ids"], kwargs["weak_node_ids"]) == ([100], [4], [4])
    assert kwargs["direct_search"] is True
    assert kwargs["top_k"] == 10
    assert [(hit["rank"], hit["reference"]["content_id"]) for hit in result["results"]] == [(1, 100)]
    assert result["results"][0]["trace"]["vector_rank"] == 2
    assert result["results"][0]["reference"]["content"] == allowed.child_text
    assert result["trace"]["personalization"] == "no_match"


@pytest.mark.asyncio
async def test_teacher_profile_returns_only_visible_aggregate_concepts(monkeypatch):
    def reply(call: httpx.Request):
        assert call.url.path == "/personalize/teaching/course/23"
        return httpx.Response(200, json={"concepts": [
            {"node_id": 4, "learner_count": 5, "incorrect_checks": 4, "total_checks": 6},
            {"node_id": 5, "learner_count": 6, "incorrect_checks": 5, "total_checks": 7},
        ]})

    monkeypatch.setattr(course_search, "visible_concepts", AsyncMock(return_value={4: {"title": "Visible"}}))
    scope = SearchScope(23, "teacher", {100: "Source"}, [{"content_id": 100, "title": "Source"}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        result = await course_search.run_course_search(request(role="teacher"), scope, client)
    assert result["role"] == "teacher"
    assert result["index_failure_count"] == 1
    assert [concept["node_id"] for concept in result["profile"]["concepts"]] == [4]
    assert "completed_lessons" not in result["profile"]
