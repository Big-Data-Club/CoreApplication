"""Video evidence survives the actual agent tool's public result boundary."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agents.tools.mentor.search_materials import SearchMaterialsTool
from app.core.config import get_settings
from app.services.graphrag_service import graphrag_service
from app.services.rag_service import RetrievedChunk


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["The Bellman equation on this slide.", "[Visual evidence at 00:00] Bellman equation shown on the slide."])
async def test_course_material_tool_serializes_video_time_zero_and_passage_end(monkeypatch, text):
    settings = get_settings().model_copy(update={"graphrag_enabled": False})
    monkeypatch.setattr("app.core.config.get_settings", lambda: settings)
    chunk = RetrievedChunk(
        chunk_id=101, chunk_text=text, similarity=0.8,
        source_type="video", page_number=None, start_time_sec=0, end_time_sec=37,
        content_id=1771, node_id=None, language="en",
    )
    retrieve = AsyncMock(return_value=SimpleNamespace(ranked_chunks=[chunk]))
    monkeypatch.setattr(graphrag_service, "retrieve", retrieve)

    @asynccontextmanager
    async def connection():
        yield SimpleNamespace(fetch=AsyncMock(return_value=[{"content_id": 1771, "title": "RL lecture"}]))

    monkeypatch.setattr("app.core.database.get_ai_conn", connection)
    result = await SearchMaterialsTool().execute(query="Bellman equation", _course_id=27, _content_id=1771)
    assert result.status == "success"
    source = result.model_dump()["data"]["chunks"][0]
    assert source["source_type"] == "video"
    assert source["text"] == text
    assert (source["start_time_sec"], source["end_time_sec"]) == (0, 37)
    assert (source["content_id"], source["chunk_id"]) == (1771, 101)
    assert source["title"] == "RL lecture"
    assert retrieve.call_args.kwargs["course_id"] == 27
