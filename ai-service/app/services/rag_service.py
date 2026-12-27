"""
ai-service/app/services/rag_service.py

Retrieval-Augmented Generation storage & search layer.

Storage strategy (controlled by USE_QDRANT feature flag):
  Qdrant path  (USE_QDRANT=true, default):
    - Embeddings live in Qdrant; chunk_text + metadata in AI PostgreSQL.
    - Search: Qdrant ANN -> payload contains all fields needed for response
      (no secondary PG round-trip on the hot path).
    - Write: INSERT into PG -> get chunk_id -> upsert vector+payload to Qdrant.

  Legacy pgvector path  (USE_QDRANT=false):
    - Embeddings stored in document_chunks.embedding (VECTOR column).
    - Kept for safe rollback; can be removed once Qdrant is stable.

The public API (`search`, `store_chunk`, `delete_chunks_for_content`, etc.)
is identical regardless of which backend is active.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass

from app.core.config import get_settings
from app.core.database import get_ai_conn
from app.core.retrieval_scope import require_course_id

logger   = logging.getLogger(__name__)
settings = get_settings()


def _sanitize(text: str) -> str:
    import re
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)


# ── Result type ───────────────────────────────────────────────────────────────

@dataclass
class RetrievedChunk:
    chunk_id: int
    chunk_text: str
    similarity: float
    source_type: str
    page_number: int | None
    start_time_sec: int | None
    end_time_sec: int | None
    content_id: int | None
    node_id: int | None
    language: str
    child_text: str | None = None
    parent_chunk_id: int | None = None
    vector_rank: int | None = None
    keyword_rank: int | None = None


# ── Column helpers (pgvector legacy path) ─────────────────────────────────────

_IS_BGE     = "bge" in settings.embedding_model.lower()
_SEARCH_COL = "embedding"
_SEARCH_OP  = f"{_SEARCH_COL} <=> $1::vector"


def _extract_parent_context_window(
    parent_text: str,
    child_text: str,
    target_window_chars: int = 1200,
) -> str:
    """Extract a coherent window around the child chunk within the parent text,
    snapped to natural sentence or paragraph boundaries.
    """
    if len(parent_text) <= target_window_chars:
        return parent_text

    clean_child = child_text.strip()
    anchor = clean_child[:min(40, len(clean_child))]
    pos = parent_text.find(anchor) if anchor else -1

    if pos == -1:
        cut = parent_text[:target_window_chars]
        last_punct = max(cut.rfind("\n\n"), cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        return parent_text[:last_punct + 1].strip() if last_punct > target_window_chars // 2 else cut.strip() + "…"

    half_window = target_window_chars // 2
    start_idx = max(0, pos - half_window)
    end_idx = min(len(parent_text), pos + len(clean_child) + half_window)

    if start_idx > 0:
        prev_break = max(parent_text.rfind("\n\n", 0, start_idx), parent_text.rfind(". ", 0, start_idx))
        if prev_break != -1 and start_idx - prev_break < 200:
            start_idx = prev_break + (2 if parent_text[prev_break:prev_break + 2] in ("\n\n", ". ") else 1)

    if end_idx < len(parent_text):
        next_break = min(
            [b for b in [parent_text.find("\n\n", end_idx), parent_text.find(". ", end_idx)] if b != -1] or [-1]
        )
        if next_break != -1 and next_break - end_idx < 200:
            end_idx = next_break + 1

    extracted = parent_text[start_idx:end_idx].strip()
    if start_idx > 0 and not extracted.startswith("…"):
        extracted = "… " + extracted
    if end_idx < len(parent_text) and not extracted.endswith("…"):
        extracted = extracted + " …"

    return extracted


# ── RAG Service ───────────────────────────────────────────────────────────────

class RAGService:

    # ── Storage ───────────────────────────────────────────────────────────────

    async def store_chunk(
        self,
        content_id: int,
        course_id: int,
        chunk_text: str,
        chunk_index: int,
        node_id: int | None = None,
        source_type: str = "document",
        page_number: int | None = None,
        start_time_sec: int | None = None,
        end_time_sec: int | None = None,
        language: str = "vi",
    ) -> int:
        from app.core.embeddings import create_passage_embedding
        chunk_text = _sanitize(chunk_text)
        chunk_hash = hashlib.sha256(
            f"{content_id}:{chunk_index}:{chunk_text}".encode()
        ).hexdigest()
        embedding = await create_passage_embedding(chunk_text)

        if settings.use_qdrant:
            chunk_id = await self._insert_chunk_pg(
                content_id=content_id, course_id=course_id, node_id=node_id,
                chunk_text=chunk_text, chunk_index=chunk_index,
                chunk_hash=chunk_hash, source_type=source_type,
                page_number=page_number, start_time_sec=start_time_sec,
                end_time_sec=end_time_sec, language=language,
            )
            from app.services.qdrant_service import qdrant_service
            await qdrant_service.upsert_chunk(
                chunk_id=chunk_id,
                embedding=embedding,
                payload=self._build_chunk_payload(
                    chunk_text=chunk_text, chunk_index=chunk_index,
                    chunk_hash=chunk_hash, content_id=content_id,
                    course_id=course_id, node_id=node_id,
                    source_type=source_type, page_number=page_number,
                    start_time_sec=start_time_sec, end_time_sec=end_time_sec,
                    language=language,
                ),
            )
            return chunk_id

        # ── Legacy pgvector path ──────────────────────────────────────────────
        emb_str = "[" + ",".join(str(v) for v in embedding) + "]"
        async with get_ai_conn() as conn:
            row = await conn.fetchrow(
                f"""
                INSERT INTO document_chunks
                    (content_id, course_id, node_id, chunk_text, chunk_index,
                     chunk_hash, {_SEARCH_COL}, source_type, page_number,
                     start_time_sec, end_time_sec, language, status, embedding_model)
                VALUES ($1,$2,$3,$4,$5,$6,$7::vector,$8,$9,$10,$11,$12,'ready',$13)
                ON CONFLICT (chunk_hash) DO UPDATE
                    SET {_SEARCH_COL}    = EXCLUDED.{_SEARCH_COL},
                        embedding_model  = EXCLUDED.embedding_model,
                        status           = 'ready'
                RETURNING id
                """,
                content_id, course_id, node_id, chunk_text, chunk_index,
                chunk_hash, emb_str, source_type, page_number,
                start_time_sec, end_time_sec, language,
                settings.embedding_model,
            )
        return row["id"]

    async def store_chunks_batch(
        self,
        content_id: int,
        course_id: int,
        chunks: list[dict],
        node_id: int | None = None,
    ) -> list[int]:
        from app.core.embeddings import create_passage_embeddings_batch

        if not chunks:
            return []

        for c in chunks:
            c["text"] = _sanitize(c["text"])

        texts = [c["text"] for c in chunks]
        EMBED_BATCH = 32
        embeddings: list[list[float]] = []
        for i in range(0, len(texts), EMBED_BATCH):
            batch = await create_passage_embeddings_batch(texts[i: i + EMBED_BATCH])
            embeddings.extend(batch)

        hashes: list[str] = []
        for chunk in chunks:
            h = hashlib.sha256(
                f"{content_id}:{chunk['index']}:{chunk['text']}".encode()
            ).hexdigest()
            hashes.append(h)

        if settings.use_qdrant:
            return await self._store_batch_qdrant(
                content_id=content_id, course_id=course_id, node_id=node_id,
                chunks=chunks, embeddings=embeddings, hashes=hashes,
            )

        # ── Legacy pgvector path ──────────────────────────────────────────────
        return await self._store_batch_pgvector(
            content_id=content_id, course_id=course_id, node_id=node_id,
            chunks=chunks, embeddings=embeddings, hashes=hashes,
        )

    async def _store_batch_qdrant(
        self,
        content_id: int,
        course_id: int,
        node_id: int | None,
        chunks: list[dict],
        embeddings: list[list[float]],
        hashes: list[str],
    ) -> list[int]:
        from app.services.qdrant_service import qdrant_service

        # 1. Bulk insert metadata into PG -> get chunk IDs back
        chunk_ids = await self._bulk_insert_pg_no_embedding(
            content_id=content_id, course_id=course_id, node_id=node_id,
            chunks=chunks, hashes=hashes,
        )

        # 2. Build Qdrant points
        qdrant_points: list[dict] = []
        for chunk, emb, chunk_id, chunk_hash in zip(chunks, embeddings, chunk_ids, hashes):
            qdrant_points.append({
                "id":     chunk_id,
                "vector": emb,
                "payload": self._build_chunk_payload(
                    chunk_text=chunk["text"],
                    chunk_index=chunk["index"],
                    chunk_hash=chunk_hash,
                    content_id=content_id,
                    course_id=course_id,
                    node_id=node_id,
                    source_type=chunk.get("source_type", "document"),
                    page_number=chunk.get("page_number"),
                    start_time_sec=chunk.get("start_time_sec"),
                    end_time_sec=chunk.get("end_time_sec"),
                    language=chunk.get("language", "vi"),
                ),
            })

        await qdrant_service.upsert_chunks_batch(qdrant_points)
        return chunk_ids

    async def _bulk_insert_pg_no_embedding(
        self,
        content_id: int,
        course_id: int,
        node_id: int | None,
        chunks: list[dict],
        hashes: list[str],
    ) -> list[int]:
        """
        Insert chunk metadata into PostgreSQL WITHOUT the embedding column.
        Returns list of chunk IDs in the same order as input chunks.
        """
        sql = """
            INSERT INTO document_chunks
                (content_id, course_id, node_id, chunk_text, chunk_index,
                 chunk_hash, source_type, page_number,
                 start_time_sec, end_time_sec, language, status, embedding_model)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'ready',$12)
            ON CONFLICT (chunk_hash) DO UPDATE
                SET node_id        = EXCLUDED.node_id,
                    status         = 'ready',
                    embedding_model = EXCLUDED.embedding_model
            RETURNING id, chunk_hash
        """
        records = [
            (
                content_id, course_id, node_id,
                chunk["text"], chunk["index"], h,
                chunk.get("source_type", "document"),
                chunk.get("page_number"),
                chunk.get("start_time_sec"),
                chunk.get("end_time_sec"),
                chunk.get("language", "vi"),
                settings.embedding_model,
            )
            for chunk, h in zip(chunks, hashes)
        ]

        async with get_ai_conn() as conn:
            async with conn.transaction():
                await conn.executemany(sql, records)
            # Fetch IDs in insertion order using hashes
            rows = await conn.fetch(
                "SELECT id, chunk_hash FROM document_chunks WHERE chunk_hash = ANY($1)", hashes
            )

        hash_to_id = {r["chunk_hash"]: r["id"] for r in rows}
        return [hash_to_id[h] for h in hashes if h in hash_to_id]

    async def _store_batch_pgvector(
        self,
        content_id: int,
        course_id: int,
        node_id: int | None,
        chunks: list[dict],
        embeddings: list[list[float]],
        hashes: list[str],
    ) -> list[int]:
        sql = f"""
            INSERT INTO document_chunks
                (content_id, course_id, node_id, chunk_text, chunk_index,
                 chunk_hash, {_SEARCH_COL}, source_type, page_number,
                 start_time_sec, end_time_sec, language, status, embedding_model)
            VALUES ($1,$2,$3,$4,$5,$6,$7::vector,$8,$9,$10,$11,$12,'ready',$13)
            ON CONFLICT (chunk_hash) DO UPDATE
                SET {_SEARCH_COL}   = EXCLUDED.{_SEARCH_COL},
                    embedding_model = EXCLUDED.embedding_model,
                    status          = 'ready'
        """
        records = [
            (
                content_id, course_id, node_id,
                chunk["text"], chunk["index"], h,
                "[" + ",".join(str(v) for v in emb) + "]",
                chunk.get("source_type", "document"),
                chunk.get("page_number"),
                chunk.get("start_time_sec"),
                chunk.get("end_time_sec"),
                chunk.get("language", "vi"),
                settings.embedding_model,
            )
            for chunk, emb, h in zip(chunks, embeddings, hashes)
        ]

        async with get_ai_conn() as conn:
            async with conn.transaction():
                await conn.executemany(sql, records)
            rows = await conn.fetch(
                "SELECT id FROM document_chunks WHERE chunk_hash = ANY($1)", hashes
            )
        return [r["id"] for r in rows]

    # ── Single chunk PG insert (used by store_chunk) ──────────────────────────

    async def _insert_chunk_pg(
        self, *, content_id, course_id, node_id, chunk_text,
        chunk_index, chunk_hash, source_type, page_number,
        start_time_sec, end_time_sec, language,
    ) -> int:
        async with get_ai_conn() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO document_chunks
                    (content_id, course_id, node_id, chunk_text, chunk_index,
                     chunk_hash, source_type, page_number,
                     start_time_sec, end_time_sec, language, status, embedding_model)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'ready',$12)
                ON CONFLICT (chunk_hash) DO UPDATE
                    SET node_id         = EXCLUDED.node_id,
                        status          = 'ready',
                        embedding_model = EXCLUDED.embedding_model
                RETURNING id
                """,
                content_id, course_id, node_id, chunk_text, chunk_index,
                chunk_hash, source_type, page_number,
                start_time_sec, end_time_sec, language,
                settings.embedding_model,
            )
        return row["id"]

    # ── Payload builder ────────────────────────────────────────────────────────

    @staticmethod
    def _build_chunk_payload(
        *,
        chunk_text: str,
        chunk_index: int,
        chunk_hash: str,
        content_id: int | None,
        course_id: int,
        node_id: int | None,
        source_type: str,
        page_number: int | None,
        start_time_sec: int | None,
        end_time_sec: int | None,
        language: str,
    ) -> dict:
        payload = {
            "chunk_text":   chunk_text,
            "chunk_index":  chunk_index,
            "chunk_hash":   chunk_hash,
            "course_id":    course_id,
            "source_type":  source_type,
            "language":     language,
            "status":       "ready",
        }
        if content_id is not None:
            payload["content_id"] = content_id
        if node_id is not None:
            payload["node_id"] = node_id
        if page_number is not None:
            payload["page_number"] = page_number
        if start_time_sec is not None:
            payload["start_time_sec"] = start_time_sec
        if end_time_sec is not None:
            payload["end_time_sec"] = end_time_sec
        return payload

    # ── Retrieval ─────────────────────────────────────────────────────────────

    async def search(
        self,
        query: str,
        course_id: int | None = None,
        node_id: int | None = None,
        content_id: int | None = None,
        top_k: int | None = None,
        min_similarity: float = 0.30,
        content_ids: list[int] | None = None,
    ) -> list[RetrievedChunk]:
        import asyncio
        require_course_id(course_id)
        if content_ids == []:
            return []
        top_k = top_k or settings.top_k_chunks
        # Fetch slightly more candidates from each search channel for RRF merge
        fetch_k = (settings.rerank_fetch_k if settings.use_reranker else top_k) * 2
        
        query_vector = await self._get_query_embedding(query)

        import re
        # 1. Vector Search Task
        async def run_vector():
            if settings.use_qdrant:
                from app.services.qdrant_service import qdrant_service
                # When reranker is active, avoid dropping border-line factual candidates early
                effective_score_threshold = (
                    min(min_similarity, 0.15) if settings.use_reranker else min_similarity
                )
                scored = await qdrant_service.search_chunks(
                    query_vector=query_vector,
                    course_id=course_id,
                    node_id=node_id,
                    content_id=content_id,
                    top_k=fetch_k,
                    score_threshold=effective_score_threshold,
                    content_ids=content_ids,
                )
                return await self._verified_vector_chunks(scored[:fetch_k], course_id=course_id,
                    node_id=node_id, content_id=content_id, content_ids=content_ids)
            else:
                return await self._pgvector_search(
                    query_vector=query_vector,
                    course_id=course_id, node_id=node_id, content_id=content_id,
                    top_k=fetch_k, min_similarity=min_similarity,
                    content_ids=content_ids,
                )

        # 2. Keyword Search Task
        async def run_keyword():
            try:
                return await self._keyword_search(
                    query=query,
                    course_id=course_id,
                    node_id=node_id,
                    content_id=content_id,
                    top_k=fetch_k,
                    content_ids=content_ids,
                )
            except Exception as e:
                logger.warning("Keyword search failed, falling back to empty list: %s", e)
                return []

        # Execute searches in parallel
        vector_chunks, keyword_chunks = await asyncio.gather(run_vector(), run_keyword())

        # Determine if query has exact factual tokens (numbers, code, acronyms, quotes)
        has_exact_fact = bool(re.search(r'"[^"]+"|\b\d+\b|\b[A-Z]{2,}\b', query))
        keyword_weight = 1.4 if has_exact_fact else 1.0

        # 3. Merge results using Reciprocal Rank Fusion (RRF)
        merged_chunks = self._rrf_merge(
            vector_chunks, keyword_chunks, top_k=top_k, keyword_weight=keyword_weight
        )
        return merged_chunks

    async def _get_query_embedding(self, query: str) -> list[float]:
        from app.core.embeddings import create_embedding
        return await create_embedding(query)


    @staticmethod
    def _scored_point_to_chunk(point) -> RetrievedChunk:
        p = point.payload or {}
        return RetrievedChunk(
            chunk_id=int(point.id),
            chunk_text=p.get("chunk_text", ""),
            similarity=float(point.score),
            source_type=p.get("source_type", "document"),
            page_number=p.get("page_number"),
            start_time_sec=p.get("start_time_sec"),
            end_time_sec=p.get("end_time_sec"),
            content_id=p.get("content_id"),
            node_id=p.get("node_id"),
            language=p.get("language", "vi"),
        )

    async def _verified_vector_chunks(self, points, *, course_id=None, node_id=None,
                                      content_id=None, content_ids=None) -> list[RetrievedChunk]:
        """Vector payloads are candidates; PostgreSQL owns text, status and scope."""
        import math
        scores = {int(point.id): float(point.score) for point in points
                  if math.isfinite(float(point.score))}
        if not scores:
            return []
        async with get_ai_conn() as conn:
            rows = await conn.fetch(
                """SELECT id,chunk_text,source_type,page_number,start_time_sec,end_time_sec,
                          content_id,node_id,language
                   FROM document_chunks WHERE id=ANY($1::bigint[]) AND status='ready'
                     AND ($2::bigint IS NULL OR course_id=$2)
                     AND ($3::bigint IS NULL OR node_id=$3)
                     AND ($4::bigint IS NULL OR content_id=$4)
                     AND ($5::bigint[] IS NULL OR content_id=ANY($5))""",
                list(scores), course_id, node_id, content_id, content_ids,
            )
        chunks = [RetrievedChunk(
            chunk_id=row["id"], chunk_text=row["chunk_text"], similarity=scores[row["id"]],
            source_type=row["source_type"], page_number=row["page_number"],
            start_time_sec=row["start_time_sec"], end_time_sec=row["end_time_sec"],
            content_id=row["content_id"], node_id=row["node_id"], language=row["language"],
        ) for row in rows]
        return sorted(chunks, key=lambda chunk: chunk.similarity, reverse=True)

    async def _pgvector_search(
        self,
        query_vector: list[float],
        course_id: int | None,
        node_id: int | None,
        content_id: int | None,
        top_k: int,
        min_similarity: float,
        content_ids: list[int] | None = None,
    ) -> list[RetrievedChunk]:
        emb_str    = "[" + ",".join(str(v) for v in query_vector) + "]"
        conditions = [f"status = 'ready'", f"{_SEARCH_COL} IS NOT NULL"]
        params: list = [emb_str, top_k]
        idx = 3

        if course_id is not None:
            conditions.append(f"course_id = ${idx}"); params.append(course_id); idx += 1
        if node_id is not None:
            conditions.append(f"node_id = ${idx}"); params.append(node_id); idx += 1
        if content_id is not None:
            conditions.append(f"content_id = ${idx}"); params.append(content_id); idx += 1
        elif content_ids:
            conditions.append(f"content_id = ANY(${idx})"); params.append(content_ids); idx += 1

        where = " AND ".join(conditions)
        sql = f"""
            SELECT id, chunk_text, content_id, node_id,
                   source_type, page_number, start_time_sec, end_time_sec, language,
                   1 - ({_SEARCH_OP}) AS similarity
            FROM document_chunks
            WHERE {where}
              AND 1 - ({_SEARCH_OP}) >= {min_similarity}
            ORDER BY {_SEARCH_COL} <=> $1::vector
            LIMIT $2
        """
        async with get_ai_conn() as conn:
            rows = await conn.fetch(sql, *params)

        return [
            RetrievedChunk(
                chunk_id=r["id"], chunk_text=r["chunk_text"],
                similarity=float(r["similarity"]),
                source_type=r["source_type"], page_number=r["page_number"],
                start_time_sec=r["start_time_sec"], end_time_sec=r["end_time_sec"],
                content_id=r["content_id"], node_id=r["node_id"],
                language=r["language"],
            )
            for r in rows
        ]

    async def _keyword_search(
        self,
        query: str,
        course_id: int | None = None,
        node_id: int | None = None,
        content_id: int | None = None,
        top_k: int = 10,
        content_ids: list[int] | None = None,
    ) -> list[RetrievedChunk]:
        """Perform a fast lexical/keyword search on PostgreSQL combining GIN-indexed tsvector + trigram ILIKE."""
        import re

        stopwords = {
            "là", "gì", "như", "thế", "nào", "sao", "cho", "biết", "bao", "nhiêu",
            "các", "những", "của", "trong", "và", "với", "được", "có", "một", "về",
            "để", "ra", "ở", "tại", "khi", "ai", "đâu", "hãy", "giúp", "tôi", "em",
            "bạn", "tìm", "kiếm", "hỏi", "giải", "thích",
            "what", "is", "are", "the", "a", "an", "how", "why", "when", "where",
            "which", "who", "whom", "can", "could", "would", "should", "tell",
            "me", "about", "explain", "describe", "find",
        }

        # Extract quoted exact phrases
        quoted_phrases = [p.strip() for p in re.findall(r'"([^"]+)"', query) if p.strip()]

        # Sanitize query by removing special tsquery characters
        clean_query = re.sub(r'[!&|():*<>"\'`]', ' ', query).strip()
        if not clean_query and not quoted_phrases:
            return []

        all_words = [w for w in clean_query.split() if w]
        # Filter out question stopwords to focus on core informational terms
        key_words = [w for w in all_words if w.lower() not in stopwords]
        if not key_words:
            key_words = all_words

        # Extract exact patterns: numbers, uppercase acronyms, identifiers, or explicit quotes
        exact_tokens = quoted_phrases + re.findall(r'\b\d+\b|\b[A-Z]{2,}\b|\b[a-zA-Z0-9_\-\.]{3,}\b', query)
        exact_patterns = [f"%{tok}%" for tok in set(exact_tokens) if len(tok) >= 2]
        if not exact_patterns and clean_query:
            exact_patterns = [f"%{clean_query}%"]

        conditions = ["status = 'ready'", "(chunk_level = 'child' OR chunk_level IS NULL)"]
        params: list = []

        # Param 1: tsquery string. If key_words <= 3, join with &; else join with | for broad recall
        clean_key_words = [re.sub(r'[^\w\u00C0-\u1EF9]', '', w) for w in key_words]
        clean_key_words = [w for w in clean_key_words if w]
        if len(clean_key_words) <= 3:
            tsquery_str = " & ".join(clean_key_words) if clean_key_words else " & ".join(all_words)
        else:
            tsquery_str = " | ".join(clean_key_words)

        params.append(tsquery_str)
        # Param 2: Exact patterns for trigram ILIKE ANY
        params.append(exact_patterns[:10])

        idx = 3
        if course_id is not None:
            conditions.append(f"course_id = ${idx}"); params.append(course_id); idx += 1
        if node_id is not None:
            conditions.append(f"node_id = ${idx}"); params.append(node_id); idx += 1
        if content_id is not None:
            conditions.append(f"content_id = ${idx}"); params.append(content_id); idx += 1
        elif content_ids:
            conditions.append(f"content_id = ANY(${idx})"); params.append(content_ids); idx += 1

        where = " AND ".join(conditions)
        sql = f"""
            SELECT id, chunk_text, content_id, node_id,
                   source_type, page_number, start_time_sec, end_time_sec, language,
                   (CASE WHEN chunk_text ILIKE ANY($2) THEN 3.0 ELSE 0.0 END) +
                   ts_rank_cd(to_tsvector('simple', chunk_text), to_tsquery('simple', $1)) AS rank
            FROM document_chunks
            WHERE {where}
              AND (
                to_tsvector('simple', chunk_text) @@ to_tsquery('simple', $1)
                OR chunk_text ILIKE ANY($2)
              )
            ORDER BY rank DESC, id
            LIMIT ${idx}
        """
        params.append(top_k)

        async with get_ai_conn() as conn:
            try:
                rows = await conn.fetch(sql, *params)
            except Exception as exc:
                logger.warning("Primary tsquery failed (%s), falling back to plainto_tsquery", exc)
                params[0] = " ".join(key_words)
                fallback_sql = sql.replace("to_tsquery('simple', $1)", "plainto_tsquery('simple', $1)")
                try:
                    rows = await conn.fetch(fallback_sql, *params)
                except Exception as fb_exc:
                    logger.error("Keyword search fallback failed: %s", fb_exc)
                    return []

        return [
            RetrievedChunk(
                chunk_id=r["id"],
                chunk_text=r["chunk_text"],
                similarity=float(r["rank"]),
                source_type=r["source_type"],
                page_number=r["page_number"],
                start_time_sec=r["start_time_sec"],
                end_time_sec=r["end_time_sec"],
                content_id=r["content_id"],
                node_id=r["node_id"],
                language=r["language"] or "vi",
            )
            for r in rows
        ]

    @staticmethod
    def _rrf_merge(
        vector_results: list[RetrievedChunk],
        keyword_results: list[RetrievedChunk],
        top_k: int,
        k: int = 60,
        keyword_weight: float = 1.0,
    ) -> list[RetrievedChunk]:
        """Merge vector and keyword results using Reciprocal Rank Fusion (RRF)."""
        scores: dict[int, float] = {}
        items: dict[int, RetrievedChunk] = {}

        # 1. Process vector results
        for rank, item in enumerate(vector_results):
            cid = item.chunk_id
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank + 1)
            item.vector_rank = rank + 1
            items[cid] = item

        # 2. Process keyword results (with keyword_weight boost for exact factual queries)
        for rank, item in enumerate(keyword_results):
            cid = item.chunk_id
            scores[cid] = scores.get(cid, 0.0) + keyword_weight / (k + rank + 1)
            if cid not in items:
                # If a chunk only came from keyword search, assign it a default
                # high similarity (e.g. 0.75) so it survives min_similarity checks
                item.similarity = 0.75
                items[cid] = item
            items[cid].keyword_rank = rank + 1

        # Sort all chunks by their RRF score descending
        sorted_ids = sorted(scores, key=lambda x: scores[x], reverse=True)

        return [items[cid] for cid in sorted_ids[:top_k]]
    # -- GraphRAG: Fetch chunks for expanded graph nodes ----------------------

    async def search_by_node_ids(
        self,
        node_ids: list[int],
        top_k: int = 3,
        course_id: int | None = None,
        content_id: int | None = None,
        content_ids: list[int] | None = None,
    ) -> list[RetrievedChunk]:
        """Fetch chunks belonging to graph-expanded neighbor node_ids.

        Called by graphrag_service after Neo4j expansion to retrieve textual
        evidence for graph-neighbor concepts.  Results are merged and re-ranked
        in graphrag_service together with the primary vector/keyword results.
        """
        if not node_ids or content_ids == []:
            return []
        require_course_id(course_id)
        results: list[RetrievedChunk] = []
        if settings.use_qdrant:
            from app.services.qdrant_service import qdrant_service
            from qdrant_client.http.models import Filter, FieldCondition, MatchAny
            try:
                client = qdrant_service._get_client()
                must_conditions: list = [
                    FieldCondition(key="node_id", match=MatchAny(any=node_ids)),
                ]
                if course_id is not None:
                    from qdrant_client.http.models import MatchValue
                    must_conditions.append(
                        FieldCondition(key="course_id", match=MatchValue(value=course_id))
                    )
                if content_id is not None:
                    from qdrant_client.http.models import MatchValue
                    must_conditions.append(FieldCondition(key="content_id", match=MatchValue(value=content_id)))
                if content_ids is not None:
                    must_conditions.append(FieldCondition(key="content_id", match=MatchAny(any=content_ids)))
                qfilter = Filter(must=must_conditions)
                scroll_results, _ = await client.scroll(
                    collection_name="document_chunks",
                    scroll_filter=qfilter,
                    limit=top_k * len(node_ids),
                    with_payload=True,
                    with_vectors=False,
                )
                seen: set[int] = set()
                for point in scroll_results:
                    cid = int(point.id)
                    if cid in seen:
                        continue
                    seen.add(cid)
                    p = point.payload or {}
                    results.append(RetrievedChunk(
                        chunk_id=cid,
                        chunk_text=p.get("chunk_text", ""),
                        similarity=0.70,
                        source_type=p.get("source_type", "document"),
                        page_number=p.get("page_number"),
                        start_time_sec=p.get("start_time_sec"),
                        end_time_sec=p.get("end_time_sec"),
                        content_id=p.get("content_id"),
                        node_id=p.get("node_id"),
                        language=p.get("language", "vi"),
                    ))
            except Exception as exc:
                logger.warning("search_by_node_ids (Qdrant) failed: %s", exc)
        else:
            try:
                params: list = [node_ids]
                idx = 2
                extra_cond = ""
                if course_id is not None:
                    extra_cond = f" AND course_id = ${idx}"
                    params.append(course_id)
                    idx += 1
                if content_id is not None:
                    extra_cond += f" AND content_id = ${idx}"
                    params.append(content_id)
                    idx += 1
                if content_ids is not None:
                    extra_cond += f" AND content_id = ANY(${idx})"
                    params.append(content_ids)
                    idx += 1
                params.append(top_k * len(node_ids))
                sql = (
                    "SELECT id, chunk_text, content_id, node_id, "
                    "source_type, page_number, start_time_sec, end_time_sec, language "
                    f"FROM document_chunks "
                    f"WHERE status = 'ready' AND (chunk_level = 'child' OR chunk_level IS NULL) AND node_id = ANY($1){extra_cond} "
                    f"LIMIT ${idx}"
                )
                async with get_ai_conn() as conn:
                    rows = await conn.fetch(sql, *params)
                results = [
                    RetrievedChunk(
                        chunk_id=r["id"], chunk_text=r["chunk_text"], similarity=0.70,
                        source_type=r["source_type"], page_number=r["page_number"],
                        start_time_sec=r["start_time_sec"], end_time_sec=r["end_time_sec"],
                        content_id=r["content_id"], node_id=r["node_id"],
                        language=r["language"] or "vi",
                    )
                    for r in rows
                ]
            except Exception as exc:
                logger.warning("search_by_node_ids (pgvector) failed: %s", exc)
        return results[:top_k * len(node_ids)]

    # -- GraphRAG: Prerequisite-aware re-ranking ------------------------------

    @staticmethod
    def graph_boost_rerank(
        chunks: list[RetrievedChunk],
        prereq_path_node_ids: list[int],
        boost_factor: float = 1.3,
    ) -> list[RetrievedChunk]:
        """Apply a multiplicative score boost to chunks on the prerequisite path.

        Surfaces foundational prerequisite content earlier in the context window,
        helping the LLM explain from first principles when the user has gaps.

        Args:
            chunks:               Ranked list of RetrievedChunk objects.
            prereq_path_node_ids: Ordered prerequisite node IDs (earliest first).
            boost_factor:         Multiplier. Default 1.3 = 30 percent boost.

        Returns the re-sorted list (highest similarity first).
        """
        if not prereq_path_node_ids or boost_factor == 1.0:
            return chunks
        prereq_set = set(prereq_path_node_ids)
        for chunk in chunks:
            if chunk.node_id and chunk.node_id in prereq_set:
                chunk.similarity = min(chunk.similarity * boost_factor, 1.0)
        return sorted(chunks, key=lambda c: c.similarity, reverse=True)

    async def _search_and_rerank(

        self, query: str, top_k: int, **kw
    ) -> list[RetrievedChunk]:
        candidates = await self.search(query=query, **kw)
        if not candidates or not settings.use_reranker:
            return candidates[:top_k]
        from app.core.embeddings import rerank_chunks
        return await rerank_chunks(
            query=query, chunks=candidates,
            text_fn=lambda c: c.chunk_text, top_k=top_k,
        )

    async def search_multilingual(
        self,
        query: str,
        course_id: int | None = None,
        node_id: int | None = None,
        content_id: int | None = None,
        top_k: int | None = None,
        min_similarity: float = 0.25,
        content_ids: list[int] | None = None,
        skip_rerank: bool = False,
        skip_hydration: bool = False,
    ) -> list[RetrievedChunk]:
        from app.core.multilingual import multilingual_search
        require_course_id(course_id)
        if content_ids == []:
            return []
        top_k = top_k or settings.top_k_chunks
        candidates = await multilingual_search(
            search_fn=self.search,
            query=query,
            top_k=top_k if (not settings.use_reranker or skip_rerank) else settings.rerank_fetch_k,
            id_fn=lambda c: c.chunk_id,
            min_similarity=min_similarity,
            course_id=course_id, node_id=node_id, content_id=content_id,
            content_ids=content_ids,
        )
        # Determine final ranked chunks
        if skip_rerank or not candidates or not settings.use_reranker:
            final_chunks = candidates[:top_k]
        else:
            from app.core.embeddings import rerank_chunks
            final_chunks = await rerank_chunks(
                query=query, chunks=candidates,
                text_fn=lambda c: c.chunk_text, top_k=top_k,
            )

        # 1. Hydrate parent passages if hierarchical chunking is active
        if not skip_hydration and final_chunks and settings.use_hierarchical_chunks:
            try:
                final_chunks = await self.hydrate_parents(final_chunks)
            except Exception as exc:
                logger.warning("Parent hydration failed in search_multilingual: %s", exc)

        # 2. Enrich with Knowledge Graph context (prerequisites and related nodes)
        if not skip_hydration and final_chunks:
            try:
                final_chunks = await self.enrich_chunks_with_graph_context(final_chunks, course_id=course_id)
            except Exception as exc:
                logger.warning("Graph context enrichment failed in search_multilingual: %s", exc)

        return final_chunks

    async def search_for_question(
        self,
        question_text: str,
        course_id: int,
        node_id: int | None = None,
        reference_chunk_id: int | None = None,
        top_k: int = 3,
    ) -> list[RetrievedChunk]:
        """Search for chunks relevant to a quiz question.

        All question data is passed as parameters (no LMS DB access).
        """
        if not question_text:
            return []
        require_course_id(course_id)

        pinned: list[RetrievedChunk] = []
        if reference_chunk_id:
            pinned_chunk = await self.get_chunk(reference_chunk_id)
            if pinned_chunk and pinned_chunk["course_id"] == course_id:
                pinned = [RetrievedChunk(
                    chunk_id=pinned_chunk["id"],
                    chunk_text=pinned_chunk["chunk_text"],
                    similarity=1.0,
                    source_type=pinned_chunk["source_type"],
                    page_number=pinned_chunk["page_number"],
                    start_time_sec=pinned_chunk["start_time_sec"],
                    end_time_sec=pinned_chunk["end_time_sec"],
                    content_id=pinned_chunk["content_id"],
                    node_id=pinned_chunk["node_id"],
                    language=pinned_chunk["language"],
                )]

        semantic = await self.search_multilingual(
            query=question_text,
            course_id=course_id,
            node_id=node_id,
            top_k=top_k,
        )

        seen   = {c.chunk_id for c in pinned}
        result = list(pinned)
        for chunk in semantic:
            if chunk.chunk_id not in seen:
                result.append(chunk)
                seen.add(chunk.chunk_id)

        return result[:top_k]

    # ── Hierarchical (parent + child) storage ─────────────────────────────────

    async def store_hierarchical_pairs(
        self,
        content_id: int,
        course_id: int,
        pairs: list,            # list[HierarchicalChunkPair] from chunker
        node_id: int | None = None,
    ) -> dict:
        """
        Insert parent + child rows for a hierarchical chunking run.

        Storage rules:
          * Parent rows (`chunk_level='parent'`) live in PG only - no
            embedding, never indexed in Qdrant. They exist purely so the
            search path can hydrate matched children with their full
            surrounding section.
          * Child rows (`chunk_level='child'`) embed and index as before;
            they carry `parent_chunk_id` pointing at the corresponding
            parent.
          * If a "parent" only has one child whose text equals the parent
            (i.e. single-chunk section), we skip the parent insert and
            store the child as a flat row with parent_chunk_id NULL.

        Returns {"parents_created": int, "children_created": int}.
        """
        if not pairs:
            return {"parents_created": 0, "children_created": 0}

        parents_created = 0
        children_created = 0
        flat_children_only: list[dict] = []
        per_parent_children: list[tuple[int, list[dict]]] = []

        # First pass: create parent rows (no embedding) and collect the
        # children that should reference them.
        async with get_ai_conn() as conn:
            for pair in pairs:
                parent_text = _sanitize(pair.parent_text)
                child_dicts = [self._chunk_to_dict(c) for c in pair.children]
                if not child_dicts:
                    continue

                # Skip parent insert if it would just duplicate the only child.
                if len(child_dicts) == 1 and child_dicts[0]["text"].strip() == parent_text.strip():
                    flat_children_only.append(child_dicts[0])
                    continue

                parent_hash = hashlib.sha256(
                    f"parent:{content_id}:{parent_text[:200]}:{len(parent_text)}".encode()
                ).hexdigest()

                row = await conn.fetchrow(
                    """
                    INSERT INTO document_chunks
                        (content_id, course_id, node_id, chunk_text, chunk_index,
                         chunk_hash, source_type, page_number,
                         start_time_sec, end_time_sec, language, status,
                         embedding_model, chunk_level, parent_chunk_id)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'ready',$12,'parent',NULL)
                    ON CONFLICT (chunk_hash) DO UPDATE
                        SET status = 'ready'
                    RETURNING id
                    """,
                    content_id, course_id, node_id, parent_text,
                    parents_created, parent_hash,
                    "document",
                    pair.parent_page_number,
                    pair.parent_start_time_sec, pair.parent_end_time_sec,
                    pair.parent_language,
                    settings.embedding_model,
                )
                parent_id = row["id"]
                parents_created += 1
                per_parent_children.append((parent_id, child_dicts))

        # Second pass: insert children + embed + push to Qdrant. Reuse
        # the existing batch path then patch the parent_chunk_id column.
        all_children: list[dict] = list(flat_children_only)
        parent_id_per_index: list[int | None] = [None] * len(all_children)
        for parent_id, kids in per_parent_children:
            for k in kids:
                all_children.append(k)
                parent_id_per_index.append(parent_id)

        if all_children:
            child_ids = await self.store_chunks_batch(
                content_id=content_id, course_id=course_id,
                chunks=all_children, node_id=node_id,
            )
            children_created = len(child_ids)

            # Apply parent links.
            updates = [
                (parent_id_per_index[i], child_id)
                for i, child_id in enumerate(child_ids)
                if i < len(parent_id_per_index) and parent_id_per_index[i] is not None
            ]
            if updates:
                async with get_ai_conn() as conn:
                    await conn.executemany(
                        "UPDATE document_chunks SET parent_chunk_id = $1 WHERE id = $2",
                        updates,
                    )

        logger.info(
            "Hierarchical store: content=%d parents=%d children=%d (flat=%d)",
            content_id, parents_created, children_created, len(flat_children_only),
        )
        return {"parents_created": parents_created, "children_created": children_created}

    @staticmethod
    def _chunk_to_dict(chunk) -> dict:
        return {
            "text":            chunk.text,
            "index":           chunk.index,
            "source_type":     chunk.source_type,
            "page_number":     chunk.page_number,
            "start_time_sec":  chunk.start_time_sec,
            "end_time_sec":    chunk.end_time_sec,
            "language":        chunk.language,
        }

    # ── Parent hydration helper for retrieval consumers ───────────────────────

    async def hydrate_parents(
        self,
        chunks: list[RetrievedChunk],
    ) -> list[RetrievedChunk]:
        """
        For each retrieved child chunk that has a parent, replace its
        chunk_text with a coherent sentence-bounded window from the parent.

        Preserve the matched child separately so model-specific packing can
        discard surrounding context without losing the matching evidence.
        """
        if not chunks:
            return chunks

        async with get_ai_conn() as conn:
            rows = await conn.fetch(
                """
                SELECT child.id          AS child_id,
                       parent.id         AS parent_id,
                       parent.chunk_text AS parent_text
                FROM document_chunks child
                JOIN document_chunks parent ON parent.id = child.parent_chunk_id
                WHERE child.id = ANY($1)
                  AND parent.course_id = child.course_id
                  AND parent.content_id = child.content_id
                  AND parent.status = 'ready'
                """,
                [c.chunk_id for c in chunks],
            )
        parent_info_by_child = {r["child_id"]: (r["parent_id"], r["parent_text"]) for r in rows}
        if not parent_info_by_child:
            return chunks

        seen_parent_ids = set()
        max_window = getattr(settings, "max_hydrated_chunk_chars", 1200)
        for c in chunks:
            info = parent_info_by_child.get(c.chunk_id)
            if not info:
                continue
            parent_id, parent_text = info
            c.child_text = c.child_text or c.chunk_text
            c.parent_chunk_id = parent_id
            if parent_id in seen_parent_ids:
                # Same parent already hydrated on a preceding higher-ranked chunk.
                # Keep focused child window to avoid duplicate bloating while preserving details.
                c.chunk_text = _extract_parent_context_window(parent_text, c.chunk_text, target_window_chars=min(max_window, 800))
            else:
                seen_parent_ids.add(parent_id)
                c.chunk_text = _extract_parent_context_window(parent_text, c.chunk_text, target_window_chars=max_window)
        return chunks

    async def enrich_chunks_with_graph_context(
        self,
        chunks: list[RetrievedChunk],
        course_id: int,
    ) -> list[RetrievedChunk]:
        """
        Enriches a list of retrieved chunks with their Knowledge Graph context
        (node description, prerequisites, and related nodes).
        This helps the LLM understand the conceptual relationships and context.
        """
        if not chunks:
            return chunks
        require_course_id(course_id)

        # Collect unique node_ids
        node_ids = list({c.node_id for c in chunks if c.node_id})
        if not node_ids:
            return chunks

        # Fetch node info and relationships
        node_info = {}
        prereqs = {}
        related = {}

        # 1. Fetch Node Info
        async with get_ai_conn() as conn:
            rows = await conn.fetch(
                """
                SELECT id, name, name_vi, description
                FROM knowledge_nodes
                WHERE id = ANY($1) AND course_id = $2
                """,
                node_ids,
                course_id,
            )
            for r in rows:
                node_info[r["id"]] = {
                    "name": r["name_vi"] or r["name"],
                    "description": r["description"] or "",
                }

            # 2. Fetch Relationships (Prerequisites and Related)
            # source -> target (PREREQUISITE: source is prerequisite of target)
            rel_rows = await conn.fetch(
                """
                SELECT r.source_node_id, r.target_node_id, r.relation_type,
                       src.name AS src_name, src.name_vi AS src_name_vi,
                       tgt.name AS tgt_name, tgt.name_vi AS tgt_name_vi
                FROM knowledge_node_relations r
                JOIN knowledge_nodes src ON src.id = r.source_node_id
                JOIN knowledge_nodes tgt ON tgt.id = r.target_node_id
                WHERE (r.source_node_id = ANY($1) OR r.target_node_id = ANY($1))
                  AND src.course_id = $2 AND tgt.course_id = $2
                """,
                node_ids,
                course_id,
            )

            for r in rel_rows:
                src_id, tgt_id = r["source_node_id"], r["target_node_id"]
                rel_type = r["relation_type"]
                src_name = r["src_name_vi"] or r["src_name"]
                tgt_name = r["tgt_name_vi"] or r["tgt_name"]

                # If current node is the target, then source is its prerequisite
                if rel_type == "PREREQUISITE":
                    if tgt_id in node_ids:
                        if tgt_id not in prereqs:
                            prereqs[tgt_id] = []
                        prereqs[tgt_id].append(src_name)
                else:
                    # Other relations are treated as related concepts
                    for nid, other_name in [(src_id, tgt_name), (tgt_id, src_name)]:
                        if nid in node_ids:
                            if nid not in related:
                                related[nid] = []
                            if other_name not in related[nid]:
                                related[nid].append(other_name)

        # 3. Append Graph Context to chunk texts
        for c in chunks:
            if not c.node_id or c.node_id not in node_info:
                continue

            info = node_info[c.node_id]
            node_name = info["name"]
            node_desc = info["description"]

            graph_lines = [f"\n\n[Ngữ cảnh Đồ thị Kiến thức (Khóa học):"]
            graph_lines.append(f" - Khái niệm: {node_name}")
            if node_desc:
                graph_lines.append(f"   Mô tả: {node_desc}")

            node_prereqs = prereqs.get(c.node_id)
            if node_prereqs:
                graph_lines.append(f" - Khái niệm tiên quyết cần học trước: {', '.join(node_prereqs)}")

            node_related = related.get(c.node_id)
            if node_related:
                graph_lines.append(f" - Khái niệm liên quan/mở rộng: {', '.join(node_related)}")

            graph_lines.append("]")
            
            # Enrich chunk text
            c.chunk_text += "\n" + "\n".join(graph_lines)

        return chunks

    # ── Deletion ──────────────────────────────────────────────────────────────

    async def delete_chunks_for_content(self, content_id: int) -> int:
        """Delete chunks from both Qdrant (vectors) and PG (metadata)."""
        if settings.use_qdrant:
            from app.services.qdrant_service import qdrant_service
            await qdrant_service.delete_chunks_by_content(content_id)

        async with get_ai_conn() as conn:
            result = await conn.execute(
                "DELETE FROM document_chunks WHERE content_id = $1", content_id
            )
        deleted = int(result.split()[-1])
        logger.info("Deleted %d chunks for content_id=%d", deleted, content_id)
        return deleted

    # ── Read helpers ──────────────────────────────────────────────────────────

    async def get_chunk(self, chunk_id: int) -> dict | None:
        async with get_ai_conn() as conn:
            row = await conn.fetchrow(
                """SELECT id, chunk_text, content_id, node_id, course_id,
                          source_type, page_number, start_time_sec, end_time_sec, language
                   FROM document_chunks WHERE id = $1 AND status = 'ready'""",
                chunk_id,
            )
        return dict(row) if row else None

    async def search_hierarchical(
        self,
        query: str,
        course_id: int | None = None,
        section_id: int | None = None,
        content_id: int | None = None,
        top_k: int | None = None,
        min_similarity: float = 0.25,
        expansion_enabled: bool = True,
        max_expansion_level: str = "global",
        content_ids: list[int] | None = None,
        skip_rerank: bool = False,
        skip_hydration: bool = False,
        **kwargs,
    ) -> tuple[list[RetrievedChunk], str]:
        """
        Hierarchical search within one course: Lesson -> Section/Module -> Course.
        Returns (chunks, resolved_scope).
        """
        import httpx
        require_course_id(course_id)
        if content_ids == []:
            return [], "none"
        top_k = top_k or settings.top_k_chunks

        extra_search_kwargs = {}
        if skip_rerank or skip_hydration:
            extra_search_kwargs["skip_rerank"] = skip_rerank
            extra_search_kwargs["skip_hydration"] = skip_hydration
        
        # 1. Lesson level or scoped content_ids
        if content_id:
            logger.info("Hierarchical RAG: Level 1 (Lesson content_id=%d)", content_id)
            chunks = await self.search_multilingual(
                query=query,
                course_id=course_id,
                content_id=content_id,
                top_k=top_k,
                min_similarity=min_similarity,
                **extra_search_kwargs,
            )
            if chunks:
                return chunks, "content"
        elif content_ids:
            logger.info("Hierarchical RAG: Level 1 (Scoped content_ids count=%d)", len(content_ids))
            chunks = await self.search_multilingual(
                query=query,
                course_id=course_id,
                content_ids=content_ids,
                top_k=top_k,
                min_similarity=min_similarity,
                **extra_search_kwargs,
            )
            if chunks:
                return chunks, "content_ids"

        if not expansion_enabled:
            return [], "none"

        # Lookup content hierarchy details from LMS to enable section fallback
        sibling_content_ids = []
        lms_section_id = section_id
        lms_course_id = course_id

        if content_id:
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(
                        f"{settings.lms_service_url}/api/v1/internal/contents/{content_id}/hierarchy",
                        headers={"X-AI-Secret": settings.ai_service_secret},
                        timeout=5.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        if course_id is not None and data.get("course_id") != course_id:
                            return [], "scope_mismatch"
                        lms_section_id = data.get("section_id") or lms_section_id
                        lms_course_id = data.get("course_id") or lms_course_id
                        sibling_content_ids = data.get("sibling_content_ids") or []
            except Exception as exc:
                logger.warning("Failed to fetch content hierarchy from LMS: %s", exc)

        # 2. Section/Module level
        if max_expansion_level in ("section", "course", "global"):
            if lms_section_id and not sibling_content_ids:
                try:
                    async with httpx.AsyncClient() as client:
                        resp = await client.get(
                            f"{settings.lms_service_url}/api/v1/internal/sections/{lms_section_id}/contents",
                            headers={"X-AI-Secret": settings.ai_service_secret},
                            timeout=5.0,
                        )
                        if resp.status_code == 200:
                            sibling_content_ids = [c["id"] for c in resp.json()]
                except Exception as exc:
                    logger.warning("Failed to fetch section contents from LMS: %s", exc)

            if sibling_content_ids:
                logger.info("Hierarchical RAG: Level 2 (Section section_id=%s, sibling_count=%d)", lms_section_id, len(sibling_content_ids))
                chunks = await self.search_multilingual(
                    query=query,
                    course_id=lms_course_id,
                    content_ids=sibling_content_ids,
                    top_k=top_k,
                    min_similarity=min_similarity,
                    **extra_search_kwargs,
                )
                if chunks:
                    return chunks, "section"

        # 3. Course level
        effective_course_id = lms_course_id or course_id
        if effective_course_id:
            logger.info("Hierarchical RAG: Level 3 (Course course_id=%s)", effective_course_id)
            chunks = await self.search_multilingual(
                query=query,
                course_id=effective_course_id,
                top_k=top_k,
                min_similarity=min_similarity,
                **extra_search_kwargs,
            )
            if chunks:
                return chunks, "course"

        return [], "none"


rag_service = RAGService()
