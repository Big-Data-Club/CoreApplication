from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import ORJSONResponse
from prometheus_client import Counter, Histogram, make_asgi_app

# Configure structured logging before any other imports that use logging.
from app.core.logging_config import configure_logging
configure_logging()

import logging
from app.core.config import get_settings
from app.core.database import init_ai_pool, close_ai_pool
from app.api.endpoints.process    import router as process_router
from app.api.endpoints.diagnose   import router as diagnose_router, nodes_router
from app.api.endpoints.quiz_gen   import router as quiz_router, sr_router
from app.api.endpoints.quiz_index import router as quiz_index_router
from app.api.endpoints.studio     import router as studio_router
from app.api.endpoints.speech     import router as speech_router
from app.api.endpoints.flashcards import router as flashcards_router
from app.api.endpoints.auto_index import router as auto_index_router, graph_router
from app.api.endpoints.micro_lessons import router as micro_lessons_router
from app.api.endpoints.micro_quizzes import router as micro_quizzes_router
from app.api.endpoints.section_overview import router as section_overview_router
from app.api.endpoints.concept_check import router as concept_check_router
from app.api.endpoints.admin      import router as admin_router
from app.api.endpoints.admin_llm  import router as admin_llm_router
from app.api.endpoints.health     import router as health_router
from app.api.endpoints.course_blueprints import router as course_blueprints_router
from app.api.endpoints.course_material_routing import router as course_material_routing_router
from app.api.endpoints.competency_suggestions import router as competency_suggestions_router
from app.api.endpoints.revisions import router as revisions_router
from app.api.endpoints.lab_authoring import router as lab_authoring_router
from app.api.endpoints.warehouse_export import router as warehouse_export_router
from app.core.llm_gateway.bootstrap import bootstrap_llm_registry
from app.api.agent_router         import router as agent_router

settings = get_settings()
logger   = logging.getLogger(__name__)


app = FastAPI(
    title="BDC AI Service",
    description=(
        "AI engine for LMS - Phase 1 (Error Diagnosis & Deep Linking) "
        "and Phase 2 (Smart Quiz & Spaced Repetition). "
        "Internal microservice - not exposed to public internet."
    ),
    version="2.2.0",
    docs_url="/docs",
    redoc_url="/redoc",
    default_response_class=ORJSONResponse,
)

http_requests_total = Counter(
    "bdc_http_requests_total",
    "HTTP requests completed by BDC services.",
    ("service", "method", "route", "status"),
)
http_request_duration_seconds = Histogram(
    "bdc_http_request_duration_seconds",
    "HTTP request duration in seconds for BDC services.",
    ("service", "method", "route", "status"),
)


@app.middleware("http")
async def prometheus_metrics(request, call_next):
    if request.url.path == "/metrics":
        return await call_next(request)

    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        route_path = getattr(route, "path", "unmatched")
        labels = ("ai-service", request.method, route_path, str(status))
        http_requests_total.labels(*labels).inc()
        http_request_duration_seconds.labels(*labels).observe(time.perf_counter() - started)


app.mount("/metrics", make_asgi_app())

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://lms-backend:8081", "http://localhost:8081"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def startup():
    logger.info("Starting AI Service", extra={"version": "2.2.0", "event": "startup"})
    logger.info("MCP server status", extra={"enabled": settings.mcp_enabled})

    await init_ai_pool()
    logger.info("AI PostgreSQL pool ready",
                extra={"min_conn": settings.ai_db_min_connections,
                       "max_conn": settings.ai_db_max_connections})

    try:
        await bootstrap_llm_registry()
        logger.info("LLM registry bootstrapped successfully")
    except Exception as exc:
        logger.error("LLM registry bootstrap failed (non-fatal): %s", exc)

    if settings.use_qdrant:
        try:
            from app.services.qdrant_service import qdrant_service
            await qdrant_service.init_collections()
            logger.info("Qdrant ready", extra={"backend": "qdrant"})
        except Exception as exc:
            logger.error("Qdrant init failed (non-fatal)", extra={"error": str(exc)})

    if settings.neo4j_enabled:
        try:
            from app.services.neo4j_service import neo4j_service
            await neo4j_service.init()
            logger.info("Neo4j ready")
        except Exception as exc:
            logger.error("Neo4j init failed (non-fatal)", extra={"error": str(exc)})

    loop = asyncio.get_event_loop()

    def _init_models():
        import subprocess, sys
        subprocess.run([sys.executable, "/app/scripts/download_models.py"], check=True)
        from app.core.embeddings import warm_up_models
        warm_up_models()

    loop.run_in_executor(None, _init_models)
    logger.info("Model warm-up queued")


@app.on_event("shutdown")
async def shutdown():
    logger.info("Shutting down AI Service", extra={"event": "shutdown"})

    from app.agents.core.chat_execution import shutdown as stop_chat_executions
    await stop_chat_executions()

    from app.core.cache import close_cache
    await close_cache()

    if settings.use_qdrant:
        try:
            from app.services.qdrant_service import qdrant_service
            await qdrant_service.close()
        except Exception:
            pass

    if settings.neo4j_enabled:
        try:
            from app.services.neo4j_service import neo4j_service
            await neo4j_service.close()
        except Exception:
            pass

    await close_ai_pool()
    logger.info("AI Service shut down cleanly")


# ── Routers ────────────────────────────────────────────────────────────────────

# Health endpoints registered at root (no /ai prefix) for Docker HEALTHCHECK
app.include_router(health_router)

app.include_router(process_router,    prefix="/ai")
app.include_router(diagnose_router,   prefix="/ai")
app.include_router(nodes_router,      prefix="/ai")
app.include_router(quiz_router,       prefix="/ai")
app.include_router(quiz_index_router, prefix="/ai")
app.include_router(studio_router,    prefix="/ai")
app.include_router(speech_router,    prefix="/ai")
app.include_router(sr_router,         prefix="/ai")
app.include_router(flashcards_router, prefix="/ai")
app.include_router(auto_index_router, prefix="/ai")
app.include_router(graph_router,      prefix="/ai")
app.include_router(micro_lessons_router, prefix="/ai")
app.include_router(micro_quizzes_router, prefix="/ai")
app.include_router(section_overview_router, prefix="/ai")
app.include_router(revisions_router, prefix="/ai")
app.include_router(lab_authoring_router, prefix="/ai")
app.include_router(warehouse_export_router, prefix="/ai")
app.include_router(concept_check_router, prefix="/ai")
app.include_router(admin_router,      prefix="/ai")
app.include_router(admin_llm_router,  prefix="/ai")
app.include_router(agent_router,      prefix="/ai")
app.include_router(competency_suggestions_router, prefix="/ai")
app.include_router(course_blueprints_router, prefix="/ai")
app.include_router(course_material_routing_router, prefix="/ai")

# ── MCP Server (opt-in, off by default) ───────────────────────────────────────
if settings.mcp_enabled:
    from mcp.router import router as mcp_router
    app.include_router(mcp_router)
    logger.info("MCP server mounted at /mcp")
