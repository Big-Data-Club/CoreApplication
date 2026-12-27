"""
ai-service/app/services/graphrag_service.py

GraphRAG Core Service - Graph-Augmented Retrieval Pipeline.

This service orchestrates the full GraphRAG retrieval flow:

  Phase 1 - Standard retrieval (vector + keyword, existing RRF merge)
  Phase 2 - Graph expansion via Neo4j (multi-seed BFS traversal)
  Phase 3 - Neighbor chunk fetch (chunks for expanded concept nodes)
  Phase 4 - Graph-guided re-ranking (prerequisite path boost)
  Phase 5 - Final merge and deduplication

The public API is:
  graphrag_service.retrieve(query, plan, user_id, course_id, user_mastery)
      -> GraphRAGContext

GraphRAGContext is then consumed by:
  - context_formatter.py  (formats concept map for LLM injection)
  - search_materials.py   (returns enriched chunks to the agent)
  - explain_concept.py    (uses prereq chain to scaffold explanations)

Feature flag: GRAPHRAG_ENABLED=false falls back to standard rag_service.search()
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.core.retrieval_scope import require_course_id

logger = logging.getLogger(__name__)
settings = get_settings()


# ─────────────────────────────────────────────────────────────────────────────
# Data structures
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ConceptNode:
    """A knowledge graph node enriched with mastery information."""
    id: int
    name: str
    name_vi: str | None
    course_id: int | None
    description: str | None
    is_seed: bool = False        # True if came from initial retrieval
    hops: int = 0                # 0 = seed, 1..N = graph-expanded
    mastery_score: float | None = None  # None = unknown


@dataclass
class GraphEdge:
    """A directed relationship between two concept nodes."""
    source: int
    target: int
    relation_type: str           # PREREQUISITE | EXTENDS | EQUIVALENT | RELATED | CONTRASTS_WITH
    strength: float | None = None
    cross_course: bool = False
    reason: str | None = None


@dataclass
class GraphRAGContext:
    """
    Full GraphRAG retrieval result.

    Consumed by context_formatter.py to build the LLM-ready context block.
    """
    # Query that triggered this retrieval
    query: str

    # Ranked evidence chunks (vector + keyword + graph-expanded, re-ranked)
    ranked_chunks: list = field(default_factory=list)  # list[RetrievedChunk]

    # Concept nodes involved (seeds + expanded neighbors)
    concept_nodes: list[ConceptNode] = field(default_factory=list)

    # Edges within the subgraph
    edges: list[GraphEdge] = field(default_factory=list)

    # Ordered prerequisite chain for primary seed node (earliest → target)
    prereq_chain: list[ConceptNode] = field(default_factory=list)

    # Node IDs on the prereq path (used by graph_boost_rerank)
    prereq_node_ids: list[int] = field(default_factory=list)

    # Mastery signals for weak nodes (node_id -> mastery_score)
    weak_nodes: dict[int, float] = field(default_factory=dict)

    # Whether graph expansion actually happened (False when disabled/failed)
    graph_expanded: bool = False

    # Debug/telemetry
    seed_node_ids: list[int] = field(default_factory=list)
    expanded_node_ids: list[int] = field(default_factory=list)
    total_candidates: int = 0
    base_ranks: dict[int, int] = field(default_factory=dict)
    graph_chunk_ids: set[int] = field(default_factory=set)
    boosted_chunk_ids: set[int] = field(default_factory=set)
    base_failed: bool = False
    graph_status: str = "disabled"


# ─────────────────────────────────────────────────────────────────────────────
# GraphRAG Service
# ─────────────────────────────────────────────────────────────────────────────

class GraphRAGService:
    """
    Orchestrates the full Graph-Augmented Retrieval pipeline.

    All methods are async and safe to call concurrently.
    All graph operations fall back gracefully when Neo4j is unavailable.
    """

    async def retrieve(
        self,
        query: str,
        course_id: int | None = None,
        content_id: int | None = None,
        node_id: int | None = None,
        top_k: int | None = None,
        min_similarity: float = 0.25,
        expansion_enabled: bool = True,
        max_expansion_level: str = "global",
        user_id: int | None = None,
        weak_node_ids: list[int] | None = None,
        content_ids: list[int] | None = None,
        graph_enabled: bool = True,
        direct_search: bool = False,
        allowed_node_ids: list[int] | None = None,
    ) -> GraphRAGContext:
        """
        Execute the full GraphRAG retrieval pipeline.

        Args:
            query:               User query / concept to search for.
            course_id:           Required positive course scope.
            content_id:          Optional content scope filter.
            node_id:             Optional node scope filter.
            top_k:               Final number of chunks to return.
            min_similarity:      Minimum similarity threshold.
            expansion_enabled:   Whether graph expansion is active.
            max_expansion_level: Scope cap for RAG hierarchical expansion.
            user_id:             Used for telemetry only.
            weak_node_ids:       Node IDs where user has mastery < threshold.
                                 Used for prerequisite boost re-ranking.
            content_ids:         Optional list of content_ids to restrict search.
            graph_enabled:       False keeps bounded rerank/parent hydration
                                 while skipping optional graph work.

        Returns:
            GraphRAGContext with ranked_chunks, concept_nodes, edges, prereq_chain.
        """
        from app.services.rag_service import rag_service

        started = time.monotonic()
        top_k = max(1, min(top_k or settings.top_k_chunks, settings.retrieval_max_top_k))
        ctx = GraphRAGContext(query=query)
        if content_ids == []:
            return ctx
        require_course_id(course_id)

        # ── Phase 1: Standard hierarchical retrieval ──────────────────────────
        try:
            if direct_search:
                # Search-only requests use the caller's exact authorized IDs and
                # avoid the chat path's scope and translation fallbacks.
                raw_chunks = await rag_service.search(
                    query=query, course_id=course_id, content_id=content_id,
                    content_ids=content_ids, top_k=top_k * 3, min_similarity=min_similarity,
                )
                resolved_scope = "content_ids"
            else:
                raw_chunks, resolved_scope = await rag_service.search_hierarchical(
                    query=query,
                    course_id=course_id,
                    content_id=content_id,
                    top_k=top_k * 3,          # fetch wider for re-ranking
                    min_similarity=min_similarity,
                    expansion_enabled=expansion_enabled,
                    max_expansion_level=max_expansion_level,
                    content_ids=content_ids,
                    skip_rerank=True,
                    skip_hydration=True,
                )
        except Exception as exc:
            logger.error("GraphRAG Phase 1 (standard retrieval) failed: %s", exc)
            raw_chunks = []
            resolved_scope = "error"
            ctx.base_failed = True

        ctx.total_candidates = len(raw_chunks)
        ctx.base_ranks = {chunk.chunk_id: rank for rank, chunk in enumerate(raw_chunks, 1)}

        if graph_enabled and not (settings.graphrag_enabled and settings.neo4j_enabled):
            ctx.graph_status = "unavailable"
        if not graph_enabled or not settings.graphrag_enabled or not settings.neo4j_enabled:
            ctx.ranked_chunks = await self._finalize(query, raw_chunks, top_k)
            return ctx

        allowed_nodes = None if allowed_node_ids is None else set(allowed_node_ids)
        seed_node_ids = [
            node_id for node_id in self._extract_node_ids(raw_chunks)
            if allowed_nodes is None or node_id in allowed_nodes
        ][:settings.graph_max_seed_nodes]
        ctx.seed_node_ids = seed_node_ids
        if not seed_node_ids:
            ctx.graph_status = "no_seeds"
            ctx.ranked_chunks = await self._finalize(query, raw_chunks, top_k)
            return ctx

        # All optional graph I/O shares one deadline after base retrieval.
        deadline = time.monotonic() + settings.graph_retrieval_timeout_sec
        graph_scope = {} if allowed_node_ids is None else {"allowed_node_ids": allowed_node_ids}
        graph_data, prereq_chain, seed_node_meta = await asyncio.gather(
            self._within_deadline(self._expand_graph(seed_node_ids, course_id, **graph_scope), deadline, None),
            self._within_deadline(self._get_prereq_chain(seed_node_ids[0], course_id, **graph_scope), deadline, []),
            self._within_deadline(self._fetch_node_metadata(seed_node_ids), deadline, []),
        )

        ctx.graph_status = "completed" if graph_data and not graph_data.get("unavailable") else "unavailable"
        graph_data = graph_data or {}
        expanded_nodes_raw = graph_data.get("expanded_nodes", [])[:settings.graph_max_expanded_nodes]
        edges_raw = graph_data.get("edges", [])[:settings.graph_max_edges]
        expanded_node_ids = [n["id"] for n in expanded_nodes_raw]
        ctx.expanded_node_ids = expanded_node_ids
        ctx.graph_expanded = bool(expanded_node_ids)

        # Build ConceptNode objects for seed nodes (fetch metadata)
        concept_nodes: list[ConceptNode] = [
            ConceptNode(
                id=n["id"], name=n.get("name", ""), name_vi=n.get("name_vi"),
                course_id=n.get("course_id"), description=n.get("description"),
                is_seed=True, hops=0,
            )
            for n in seed_node_meta
        ]
        # Add expanded neighbor nodes
        for n in expanded_nodes_raw:
            concept_nodes.append(ConceptNode(
                id=n["id"], name=n.get("name", ""), name_vi=n.get("name_vi"),
                course_id=n.get("course_id"), description=n.get("description"),
                is_seed=False, hops=n.get("hops", 1),
            ))

        # Build GraphEdge objects
        edges = [
            GraphEdge(
                source=e["source"], target=e["target"],
                relation_type=e.get("relation_type", "RELATED"),
                strength=e.get("strength"), cross_course=bool(e.get("cross_course")),
                reason=e.get("reason"),
            )
            for e in edges_raw
        ]

        # Build prereq chain nodes
        prereq_node_ids: list[int] = []
        prereq_concept_nodes: list[ConceptNode] = []
        for n in (prereq_chain or []):
            nid = n.get("id") if isinstance(n, dict) else getattr(n, "id", None)
            if nid:
                prereq_node_ids.append(nid)
                prereq_concept_nodes.append(ConceptNode(
                    id=nid,
                    name=n.get("name", "") if isinstance(n, dict) else n.name,
                    name_vi=n.get("name_vi") if isinstance(n, dict) else getattr(n, "name_vi", None),
                    course_id=n.get("course_id") if isinstance(n, dict) else getattr(n, "course_id", None),
                    description=None,
                ))

        ctx.concept_nodes = concept_nodes
        ctx.edges = edges
        ctx.prereq_chain = prereq_concept_nodes
        ctx.prereq_node_ids = prereq_node_ids

        # ── Phase 3: Fetch neighbor chunks ────────────────────────────────────
        neighbor_chunks = []
        if expanded_node_ids:
            try:
                neighbor_chunks = await self._within_deadline(
                    rag_service.search_by_node_ids(
                        node_ids=expanded_node_ids,
                        top_k=settings.graph_neighbor_top_k,
                        course_id=course_id,
                        content_id=content_id if resolved_scope == "content" else None,
                        content_ids=content_ids,
                    ), deadline, [],
                )
            except Exception as exc:
                logger.warning("GraphRAG Phase 3 (neighbor chunks) failed: %s", exc)

        # ── Phase 4: Merge + Graph-guided re-ranking ──────────────────────────
        # Combine primary chunks and neighbor chunks, deduplicate
        all_chunks = self._deduplicate(raw_chunks + neighbor_chunks)
        ctx.total_candidates = len(all_chunks)

        # Apply prerequisite boost if we have both weak nodes and prereq path
        if prereq_node_ids and weak_node_ids:
            # Only boost if user is weak in at least one prereq
            weak_set = set(weak_node_ids or [])
            has_weak_prereq = any(nid in weak_set for nid in prereq_node_ids)
            if has_weak_prereq:
                before = {chunk.chunk_id: chunk.similarity for chunk in all_chunks}
                all_chunks = rag_service.graph_boost_rerank(
                    chunks=all_chunks,
                    prereq_path_node_ids=prereq_node_ids,
                    boost_factor=settings.graph_prereq_boost,
                )
                ctx.boosted_chunk_ids = {
                    chunk.chunk_id for chunk in all_chunks if before[chunk.chunk_id] != chunk.similarity
                }

        # Attach mastery scores to concept nodes
        if weak_node_ids:
            weak_set = set(weak_node_ids)
            ctx.weak_nodes = {nid: 0.3 for nid in weak_set}  # placeholder score
            for cn in ctx.concept_nodes:
                if cn.id in weak_set:
                    cn.mastery_score = 0.3

        # Reserve slots for graph evidence instead of letting base hits fill
        # the entire reranker input. Keep the prerequisite boost ordering.
        graph_ids = {c.chunk_id for c in neighbor_chunks}
        ctx.graph_chunk_ids = graph_ids
        graph_candidates = [c for c in all_chunks if c.chunk_id in graph_ids][:4]
        base_candidates = [c for c in all_chunks if c.chunk_id not in graph_ids][:top_k]
        candidate_ids = {c.chunk_id for c in base_candidates + graph_candidates}
        # Neighbor scores are placeholders, not query similarities. Preserve
        # base/boost order when reranking is disabled or times out.
        candidates = [c for c in all_chunks if c.chunk_id in candidate_ids]
        ctx.ranked_chunks = await self._finalize(query, candidates, top_k)
        logger.info(
            "GraphRAG retrieve: seed_nodes=%d expanded=%d "
            "raw_chunks=%d neighbor_chunks=%d final=%d prereq_len=%d elapsed_ms=%.1f",
            len(seed_node_ids), len(expanded_node_ids),
            len(raw_chunks), len(neighbor_chunks), len(ctx.ranked_chunks),
            len(prereq_node_ids),
            (time.monotonic() - started) * 1000,
        )

        return ctx

    # ── Internal helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _extract_node_ids(chunks: list) -> list[int]:
        """Extract unique non-None node_ids from retrieved chunks."""
        seen: set[int] = set()
        result: list[int] = []
        for chunk in chunks:
            nid = getattr(chunk, "node_id", None)
            if nid and nid not in seen:
                seen.add(nid)
                result.append(nid)
        return result

    @staticmethod
    async def _within_deadline(operation, deadline: float, fallback):
        try:
            return await asyncio.wait_for(operation, timeout=max(0.001, deadline - time.monotonic()))
        except Exception as exc:
            logger.debug("Optional retrieval operation skipped: %s", exc)
            return fallback

    async def _finalize(self, query: str, chunks: list, top_k: int) -> list:
        from app.services.rag_service import rag_service
        started = time.monotonic()
        candidates = chunks[:top_k + 4]
        selected = candidates[:top_k]
        if settings.use_reranker and candidates:
            from app.core.embeddings import rerank_chunks
            selected = await self._within_deadline(
                rerank_chunks(query=query, chunks=candidates, text_fn=lambda c: c.chunk_text, top_k=top_k),
                time.monotonic() + settings.retrieval_rerank_timeout_sec, selected,
            )
        if selected and settings.use_hierarchical_chunks:
            selected = await self._within_deadline(
                rag_service.hydrate_parents(selected),
                time.monotonic() + settings.retrieval_hydration_timeout_sec, selected,
            )
        # Graph metadata travels once in GraphRAGContext, avoiding repeated
        # graph descriptions and two additional PostgreSQL enrichment queries.
        logger.info("Retrieval finalization: candidates=%d final=%d elapsed_ms=%.1f",
                    len(candidates), len(selected), (time.monotonic() - started) * 1000)
        return selected

    async def _expand_graph(self, seed_node_ids: list[int], course_id: int | None = None,
                            allowed_node_ids: list[int] | None = None) -> dict:
        from app.services.neo4j_service import neo4j_service
        return await neo4j_service.get_concept_context(
            node_ids=seed_node_ids,
            depth=settings.graph_context_depth,
            max_nodes=settings.graph_max_expanded_nodes,
            max_edges=settings.graph_max_edges,
            course_id=course_id,
            **({"allowed_node_ids": allowed_node_ids} if allowed_node_ids is not None else {}),
        )

    async def _get_prereq_chain(self, target_node_id: int, course_id: int | None = None,
                                allowed_node_ids: list[int] | None = None) -> list[dict]:
        from app.services.neo4j_service import neo4j_service
        return await neo4j_service.get_prerequisite_chain(
            target_node_id=target_node_id,
            max_depth=4,
            course_id=course_id,
            **({"allowed_node_ids": allowed_node_ids} if allowed_node_ids is not None else {}),
        )

    async def _fetch_node_metadata(self, node_ids: list[int]) -> list[dict]:
        """Fetch node name/description metadata for seed nodes."""
        if not node_ids:
            return []
        try:
            from app.services.neo4j_service import neo4j_service
            return await neo4j_service.get_nodes_by_ids(node_ids)
        except Exception as exc:
            logger.warning("_fetch_node_metadata failed: %s", exc)
            return []

    @staticmethod
    def _deduplicate(chunks: list) -> list:
        """Remove duplicate chunks by chunk_id, preserving first occurrence."""
        seen: set[int] = set()
        result = []
        for chunk in chunks:
            cid = getattr(chunk, "chunk_id", None)
            if cid is not None and cid in seen:
                continue
            if cid is not None:
                seen.add(cid)
            result.append(chunk)
        return result


# Module-level singleton
graphrag_service = GraphRAGService()
