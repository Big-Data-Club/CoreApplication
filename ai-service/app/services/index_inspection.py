"""Read-only inventory of persisted, retrievable child chunks (no model calls).

Video visual evidence has an explicit prefix in both legacy PG and Qdrant text.
PG does not preserve OCR/VLM metadata for documents, so never infer document OCR.
"""
from app.core.database import get_ai_conn

MODALITY_SQL = """CASE WHEN source_type = 'video' THEN
    CASE WHEN chunk_text LIKE '[Visual evidence at %' THEN 'video_visual'
         ELSE 'video_transcript' END ELSE 'document' END"""
BASE_SQL = "course_id=$1 AND status='ready' AND COALESCE(chunk_level,'child')='child'"


async def inspect_index(course_id: int, content_id: int | None, modality: str, offset: int, limit: int) -> dict:
    # Bounded page bodies; aggregate only this course. Parent windows are not
    # counted twice and NULL node_id is intentionally retained.
    async with get_ai_conn() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            contents = await conn.fetch(f"""
                SELECT content_id, count(*)::int AS chunks,
                       count(*) FILTER (WHERE node_id IS NULL)::int AS unassigned,
                       count(*) FILTER (WHERE source_type='video' AND chunk_text LIKE '[Visual evidence at %')::int AS visual_chunks
                FROM document_chunks WHERE {BASE_SQL} AND content_id IS NOT NULL
                GROUP BY content_id ORDER BY content_id LIMIT 1001""", course_id)
            counts = await conn.fetch(f"""
                SELECT {MODALITY_SQL} AS modality, count(*)::int AS chunks,
                       count(*) FILTER (WHERE node_id IS NULL)::int AS unassigned
                FROM document_chunks WHERE {BASE_SQL} AND ($2::bigint IS NULL OR content_id=$2)
                GROUP BY 1""", course_id, content_id)
            predicate = f"{BASE_SQL} AND ($2::bigint IS NULL OR content_id=$2) AND ($3='all' OR ({MODALITY_SQL})=$3)"
            total = await conn.fetchval(f"SELECT count(*) FROM document_chunks WHERE {predicate}", course_id, content_id, modality)
            nodes = await conn.fetch(f"""
                SELECT DISTINCT node_id FROM document_chunks WHERE {predicate} AND node_id IS NOT NULL
                UNION SELECT id FROM knowledge_nodes WHERE course_id=$1 AND $2::bigint IS NOT NULL
                    AND source_content_id=$2 AND $3='all'
                ORDER BY 1""", course_id, content_id, modality)
            chunks = await conn.fetch(f"""
                SELECT id, content_id, course_id, node_id, chunk_text, chunk_index, source_type,
                       page_number, start_time_sec, end_time_sec, language, {MODALITY_SQL} AS modality
                FROM document_chunks WHERE {predicate}
                ORDER BY content_id NULLS LAST, chunk_index, id LIMIT $4 OFFSET $5""",
                course_id, content_id, modality, limit, offset)
    return {"contents": [dict(row) for row in contents[:1000]], "contents_truncated": len(contents) > 1000,
            "counts": [dict(row) for row in counts], "total": total, "offset": offset, "limit": limit,
            "node_ids": [row["node_id"] for row in nodes], "chunks": [dict(row) for row in chunks],
            "inventory": "postgres_ready_children"}
