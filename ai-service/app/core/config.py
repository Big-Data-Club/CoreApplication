from functools import lru_cache
from typing import Literal
from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    studio_chromium_executable: str | None = None
    app_env: str = "development"
    app_port: int = 8000
    log_level: str = "INFO"

    # ── AI PostgreSQL ──────────────────────────────────────────────────────────
    ai_db_host: str = "postgres-ai"
    ai_db_port: int = 5432
    ai_db_user: str = "ai_user"
    ai_db_password: str = "ai_password"
    ai_db_name: str = "ai_db"
    ai_db_ssl: str = "require"  # None | disable | require | verify-ca | verify-full
    ai_db_min_connections: int = Field(default=5, ge=0)
    ai_db_max_connections: int = Field(default=20, ge=1)

    # ── Qdrant Vector Store ────────────────────────────────────────────────────
    qdrant_url: str | None = None  # Full URL: https://...:6333
    qdrant_host: str = "qdrant"
    qdrant_port: int = 6333
    qdrant_grpc_port: int = 6334
    qdrant_prefer_grpc: bool = True
    qdrant_api_key: str = ""

    # ── Neo4j Knowledge Graph ──────────────────────────────────────────────────
    neo4j_uri: str = "bolt://neo4j:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = "neo4j_password"
    neo4j_enabled: bool = True

    # Feature flags
    use_qdrant: bool = True

    # ── GraphRAG ───────────────────────────────────────────────────────────────
    # Set GRAPHRAG_ENABLED=false to revert to flat vector-only RAG without
    # code changes. All graph expansion logic is gated behind this flag.
    graphrag_enabled: bool = True
    # Neo4j traversal depth when expanding chunk context via the graph.
    # depth=1 → direct neighbors only; depth=2 → 2 hops (default, recommended).
    graph_context_depth: int = 2
    # Max chunks to fetch per expanded neighbor node (keeps context budget bounded).
    graph_neighbor_top_k: int = 3
    # Optional graph work shares one deadline after base retrieval. No LLM
    # calls are added to retrieval; slow dependencies fall back to base hits.
    graph_retrieval_timeout_sec: float = Field(default=1.5, gt=0, le=10)
    graph_max_seed_nodes: int = Field(default=4, ge=1, le=16)
    graph_max_expanded_nodes: int = Field(default=12, ge=1, le=40)
    graph_max_edges: int = Field(default=32, ge=1, le=128)
    retrieval_max_top_k: int = Field(default=12, ge=1, le=32)
    retrieval_rerank_timeout_sec: float = Field(default=1.0, gt=0, le=10)
    retrieval_hydration_timeout_sec: float = Field(default=0.5, gt=0, le=10)
    # Multiplicative boost applied to chunks on a user's prerequisite learning
    # path during graph-guided re-ranking. 1.0 = no boost; 1.3 = 30% boost.
    graph_prereq_boost: float = 1.3
    # When true, the planner and router share a single LLM call (Planner v2).
    # When false, the legacy separate router call is preserved for backward compat.
    merged_planner_enabled: bool = True

    # Redis
    redis_host: str = "redis-lms"
    redis_port: int = 6379
    redis_password: str = ""
    redis_db: int = 1

    # MinIO
    minio_endpoint: str = "minio:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin123"
    minio_bucket: str = "lms-files"
    studio_temporary_bucket: str = ""  # default: <minio_bucket>-studio-temporary; PRIVATE
    studio_max_active_jobs_per_user: int = 2
    studio_max_render_jobs_per_hour: int = 6
    studio_youtube_bridge_url: str = "http://frontend:3001/api/internal/studio-youtube"
    minio_use_ssl: bool = True

    # Groq LLM
    groq_api_key: str = ""
    # Initial bindings only. Runtime routing is always resolved by the LLM
    # gateway and can be changed by an admin without a deploy.
    chat_model: str = "openai/gpt-oss-120b"
    quiz_model: str = "openai/gpt-oss-120b"
    # Optional latency-first binding for Agent Flash. Empty means reuse
    # CHAT_MODEL, keeping model choice in runtime configuration rather than
    # source code. Admin bindings remain the authoritative live override.
    agent_flash_model: str = ""

    # OpenAI is a first-class gateway provider. This value is optional because
    # an admin may instead add/rotate keys through the encrypted gateway UI.
    openai_api_key: str = ""

    # Never request more than this many input + output tokens in one upstream
    # call. Sized for the current gateway catalogue (gpt-oss: 131K context);
    # the old 10K cap starved ReAct turns - the gateway clamped completion
    # tokens to (budget - prompt), so tool-heavy iterations truncated
    # immediately. Override per environment if any provider still enforces a
    # low TPM tier.
    llm_request_token_budget: int = 30000
    # Conservative Groq envelope until an operator configures actual key TPM.
    # Model context capacity is not the organization's per-minute allowance.
    llm_groq_request_token_budget: int = 6000
    llm_min_completion_tokens: int = 128
    # A provider may use a tokenizer that differs slightly from the gateway's
    # conservative estimate.  Reserve headroom for TPM enforcement.
    llm_tpm_safety_ratio: float = 0.75

    # Google Gemini
    gemini_api_key: str = ""

    # Anthropic Claude
    anthropic_api_key: str = ""
    anthropic_base_url: str = ""

    # FreeModel (Claude API compatibility)
    freemodel_api_key: str = ""
    freemodel_base_url: str = "https://cc.freemodel.dev"

    # Self-hosted BDC AI Gateway (private HPCC model router). The key is
    # optional because an admin can add or rotate it through the gateway UI.
    # Base URL points at the OpenAI-compatible surface of the router.
    ai_gateway_base_url: str = "https://bdc.hpcc.vn/aimodels/v1"
    ai_gateway_api_key: str = ""
    # Neural speech model served by the gateway. Empty voice means "provider
    # default"; the vieneu model ignores it.
    ai_gateway_tts_model: str = "vieneu-v3-turbo"
    ai_gateway_tts_voice: str = ""

    # Optional System One decision endpoint. It is not a chat/tool model.
    jev_enabled: bool = False
    jev_timeout_seconds: float = 2.5
    jev_planner_mode: Literal["off", "shadow", "active"] = "off"
    jev_planner_deadline_seconds: float = Field(default=0.8, gt=0, le=2.5)
    jev_planner_min_score: float = Field(default=0.97, ge=0.95, le=1.0)
    # Opt-in lead-planned collaboration; legacy execution remains the fallback.
    agent_lead_mode: Literal["off", "active"] = "off"

    # Embedding
    embedding_model: str = "BAAI/bge-m3"
    embedding_dimensions: int = 1024
    vlm_model: str = "meta-llama/llama-4-scout-17b-16e-instruct"
    vlm_enabled: bool = True
    vlm_concurrency: int = Field(default=1, ge=1, le=8)
    vlm_image_timeout_seconds: int = Field(default=180, ge=30, le=600)
    document_ocr_mode: Literal["auto", "mistral"] = "auto"
    embedding_prefix_mode: str = "bge"

    # Reranker
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    use_reranker: bool = True
    rerank_fetch_k: int = 15

    # RAG
    chunk_size: int = 500
    chunk_overlap: int = 50
    top_k_chunks: int = 6
    # Wrong-answer diagnosis is interactive: fewer, sharper chunks keep the
    # prompt small so a fast model can answer within a couple of seconds.
    diagnosis_top_k: int = 3
    use_native_multilingual: bool = True

    # Hierarchical chunking (parent-child). Children are embedded and indexed
    # in Qdrant; parents are stored in PG only and used to hydrate retrieved
    # children with wider context for the LLM.
    use_hierarchical_chunks: bool = True
    parent_chunk_max_chars: int = 6000
    max_hydrated_chunk_chars: int = 1200

    # Kafka worker tuning
    reindex_batch_size: int = 5
    # A worker refreshes its DB heartbeat while indexing.  These values keep a
    # live large PDF from being declared stale, while making a dead worker
    # visible to the retry UI in a bounded time.
    document_index_timeout_minutes: int = 90
    document_index_stale_after_minutes: int = 45
    document_index_max_poll_interval_ms: int = 10_800_000  # 3 hours

    # ── Uploaded-video indexing ──────────────────────────────────────────────
    # Audio is the primary source.  Vision is bounded to a handful of frames
    # and may be disabled on a resource-constrained deployment.
    video_max_input_bytes: int = 500 * 1024 * 1024
    video_max_duration_sec: int = 2 * 60 * 60
    video_ffmpeg_timeout_sec: int = 20 * 60
    video_whisper_model: str = "base"
    video_chunk_target_sec: int = 90
    video_chunk_overlap_sec: int = 12
    video_visual_index_enabled: bool = True
    video_keyframe_interval_sec: int = 90
    video_max_keyframes: int = 8
    video_youtube_max_height: int = Field(default=720, ge=144, le=1080)

    # ── Agent Memory ───────────────────────────────────────────────────────────
    stm_overflow_threshold: int = 3000        # tokens before STM overflow warning
    ltm_min_score: float = 0.3                # minimum cosine similarity for LTM recall
    ltm_facts_min_score: float = 0.5          # minimum score for fact recall
    max_context_tokens: int = 4000            # total token budget for memory context
    consolidation_turn_interval: int = 5      # trigger consolidation every N turns
    agent_max_answer_continuations: int = 3   # extra model calls after a length-limited answer
    agent_max_continuation_tokens: int = 6000 # total estimated tokens across those calls
    agent_standard_max_answer_continuations: int = Field(default=8, ge=0, le=32)
    agent_standard_max_answer_tokens: int = Field(default=16000, ge=1024, le=64000)
    agent_standard_answer_chunk_tokens: int = Field(default=4096, ge=1024, le=8192)
    agent_deep_max_answer_continuations: int = Field(default=12, ge=0, le=32)
    agent_deep_max_answer_tokens: int = Field(default=24000, ge=1024, le=64000)
    agent_deep_answer_chunk_tokens: int = Field(default=4096, ge=1024, le=8192)
    
    # ── Loaded from memory_config.yaml ──
    stm_budget: int = 1000
    ltm_episodic_budget: int = 1500
    ltm_facts_budget: int = 1000
    user_profile_budget: int = 500
    memory_decay_half_life: float = 30.0
    consolidation_min_importance: float = 0.7

    # Internal
    lms_service_url: str = "http://lms-service:8081"
    personalize_service_url: str = "http://personalize-service:8082"
    recommender_service_url: str = "http://recommender-service:8086"
    ai_service_secret: str = "ai-service-secret-change-me"

    # ── MCP Server ─────────────────────────────────────────────────────────────
    # Set MCP_ENABLED=true to activate the MCP server endpoint at /mcp.
    # Off by default - opt-in to avoid accidental exposure.
    mcp_enabled: bool = False
    # Comma-separated "api_key:user_id" pairs.
    # Example: "bdc_mcp_abc123:42,bdc_mcp_xyz987:7"
    mcp_api_keys: str = ""
    # Max requests per minute per API key (0 = disabled).
    mcp_rate_limit_rpm: int = 100
    # Empty uses the conservative built-in allowlist; it never means "all".
    mcp_allowed_tools: str = ""
    # Large externally-authored curricula remain schema-bounded.  Two MiB is
    # sufficient for a 300-lesson draft while still bounding shared API memory.
    mcp_max_body_bytes: int = 2097152
    mcp_max_batch_size: int = 20
    mcp_tool_timeout_seconds: int = 120
    workspace_service_url: str = "http://workspace-service:8088"
    workspace_mcp_secret: str = ""
    workspace_mcp_public_url: str = "https://bdc.hpcc.vn"

    def __init__(self, **values):
        super().__init__(**values)
        self._load_memory_config()

    def _load_memory_config(self) -> None:
        import os
        config_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "../../../config/memory_config.yaml")
        )
        if not os.path.exists(config_path):
            config_path = "config/memory_config.yaml"
            
        if os.path.exists(config_path):
            try:
                import yaml
                with open(config_path, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
            except Exception:
                data = {}
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        curr_sec = None
                        for line in f:
                            line = line.strip()
                            if not line or line.startswith("#"):
                                continue
                            if line.endswith(":"):
                                curr_sec = line[:-1].strip()
                                continue
                            if ":" in line:
                                k, v = line.split(":", 1)
                                k, v = k.strip(), v.strip()
                                if curr_sec == "token_budgets":
                                    data.setdefault("token_budgets", {})[k] = v
                                elif curr_sec == "decay_rates":
                                    data.setdefault("decay_rates", {})[k] = v
                                elif curr_sec == "consolidation":
                                    data.setdefault("consolidation", {})[k] = v
                except Exception:
                    pass

            if data:
                tb = data.get("token_budgets") or {}
                if "stm" in tb: self.stm_budget = int(tb["stm"])
                if "ltm_episodic" in tb: self.ltm_episodic_budget = int(tb["ltm_episodic"])
                if "ltm_facts" in tb: self.ltm_facts_budget = int(tb["ltm_facts"])
                if "user_profile" in tb: self.user_profile_budget = int(tb["user_profile"])
                if "max_context_tokens" in tb: self.max_context_tokens = int(tb["max_context_tokens"])

                dr = data.get("decay_rates") or {}
                if "half_life_days" in dr: self.memory_decay_half_life = float(dr["half_life_days"])

                c = data.get("consolidation") or {}
                if "turn_interval" in c: self.consolidation_turn_interval = int(c["turn_interval"])
                if "min_importance_score" in c: self.consolidation_min_importance = float(c["min_importance_score"])

    ai_key_encryption_secret: str = ""
    llm_bootstrap_on_startup: bool = True

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"

    @property
    def ai_database_url(self) -> str:
        url = (
            f"postgresql+asyncpg://{self.ai_db_user}:{self.ai_db_password}"
            f"@{self.ai_db_host}:{self.ai_db_port}/{self.ai_db_name}"
        )
        if self.ai_db_ssl and self.ai_db_ssl != "disable":
            url += f"?ssl={self.ai_db_ssl}"
        return url

    @property
    def redis_url(self) -> str:
        if self.redis_password:
            return (
                f"redis://:{self.redis_password}"
                f"@{self.redis_host}:{self.redis_port}/{self.redis_db}"
            )
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"


@lru_cache
def get_settings() -> Settings:
    return Settings()
