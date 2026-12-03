"""Read-only index inventory on an explicit disposable PostgreSQL database."""
import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app.api.endpoints import diagnose
from app.services import index_inspection


def test_inventory_covers_unassigned_visuals_and_preserves_pagination(monkeypatch):
    dsn = os.getenv("INDEX_INSPECTION_TEST_DSN")
    if not dsn:
        pytest.skip("Requires disposable INDEX_INSPECTION_TEST_DSN")
    async def run():
        conn = await asyncpg.connect(dsn)
        schema = "inspect_" + uuid4().hex
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'SET search_path TO "{schema}"')
        @asynccontextmanager
        async def connection():
            yield conn
        monkeypatch.setattr(index_inspection, "get_ai_conn", connection)
        try:
            await conn.execute("""CREATE TABLE knowledge_nodes(id bigint,course_id bigint,source_content_id bigint);
                INSERT INTO knowledge_nodes VALUES (7,27,100),(8,27,100),(9,99,200);
                CREATE TABLE document_chunks(id bigserial,course_id bigint,content_id bigint,node_id bigint,
                  chunk_text text,chunk_index int,source_type text,status text,chunk_level text,
                  page_number int,start_time_sec int,end_time_sec int,language text);
                INSERT INTO document_chunks(course_id,content_id,node_id,chunk_text,chunk_index,source_type,status,chunk_level,start_time_sec,end_time_sec,language)
                SELECT 27,100,7,'Audio sentence '||n,n,'video','ready','child',n,n+2,'vi' FROM generate_series(1,26) n;
                INSERT INTO document_chunks(course_id,content_id,node_id,chunk_text,chunk_index,source_type,status,chunk_level,start_time_sec,end_time_sec,language)
                VALUES (27,100,NULL,'[Visual evidence at 00:00] visible code',0,'video','ready','child',0,1,'vi'),
                    (27,100,NULL,'failed',80,'video','error','child',80,81,'vi'),
                    (27,100,7,'parent',81,'video','ready','parent',0,81,'vi'),
                    (99,200,9,'PRIVATE other course',0,'video','ready','child',0,1,'vi'),
                    (27,101,NULL,'Original document text',0,'document','ready',NULL,NULL,NULL,'vi');""")
            result = await index_inspection.inspect_index(27, 100, "all", 0, 25)
            assert result["total"] == 27 and len(result["chunks"]) == 25
            assert result["node_ids"] == [7,8]
            assert result["chunks"][0]["node_id"] is None
            assert result["chunks"][0]["start_time_sec"] == 0
            assert all("PRIVATE" not in row["chunk_text"] for row in result["chunks"])
            second = await index_inspection.inspect_index(27,100,"all",25,25)
            assert len(second["chunks"]) == 2
            assert not set(row["id"] for row in result["chunks"]) & set(row["id"] for row in second["chunks"])
            visuals = await index_inspection.inspect_index(27,100,"video_visual",0,25)
            assert visuals["total"] == 1 and visuals["node_ids"] == []
            assert visuals["chunks"][0]["modality"] == "video_visual"
            assert next(row for row in visuals["counts"] if row["modality"]=="video_transcript")["chunks"] == 26
            foreign = await index_inspection.inspect_index(27,200,"all",0,25)
            assert foreign["total"] == 0 and foreign["node_ids"] == []
            empty = await index_inspection.inspect_index(27,100,"document",0,25)
            assert empty["total"] == 0
            with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                async with conn.transaction(readonly=True):
                    await conn.execute("DELETE FROM document_chunks")
        finally:
            await conn.execute('SET search_path TO public')
            await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await conn.close()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_internal_endpoint_rejects_unauthorized_and_unbounded_input(monkeypatch):
    app = FastAPI()
    app.include_router(diagnose.nodes_router)
    inspect = AsyncMock(return_value={"chunks":[],"total":0})
    monkeypatch.setattr(index_inspection,"inspect_index",inspect)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,base_url="http://test") as client:
        url = "/knowledge-nodes/course/27/index-inspection"
        assert (await client.get(url)).status_code == 403
        headers={"X-AI-Secret":diagnose.settings.ai_service_secret}
        for query in ("limit=1000","offset=-1","content_id=-2","modality=arbitrary"):
            assert (await client.get(url+"?"+query,headers=headers)).status_code == 422
        response=await client.get(url+"?content_id=100&modality=video_visual",headers=headers)
        assert response.status_code==200
        inspect.assert_awaited_once_with(27,100,"video_visual",0,50)
