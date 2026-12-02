"""Shared dataclasses / Pydantic models for the LLM gateway."""
from __future__ import annotations
 
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal, Optional
 
 
# ── Task codes used throughout the codebase ──────────────────────────────────
# Keep this list in sync with the default bindings created on startup.
TASK_CHAT             = "chat"              # short explanations, casual tutor
TASK_QUIZ_INSIGHTS    = "quiz_insights"     # teacher assessment results analysis
TASK_QUIZ_GEN         = "quiz_gen"          # high-stakes quiz generation
TASK_MICRO_LESSON_GEN = "micro_lesson_gen"  # generating micro-lessons from nodes
TASK_MICRO_QUIZ_GEN   = "micro_quiz_gen"   # generating micro-quizzes from chunks
TASK_DIAGNOSIS        = "diagnosis"         # error diagnosis for wrong answers
TASK_FLASHCARD_GEN    = "flashcard_gen"
TASK_AGENT_REACT      = "agent_react"       # teacher/mentor tool-calling loop
TASK_AGENT_FLASH      = "agent_flash"       # direct, latency-first teacher/mentor reply
TASK_AGENT_ROUTER     = "agent_router"      # tiny classifier used to pick agent
TASK_CLARIFICATION    = "clarification"
TASK_GRAPH_LINK       = "graph_link"        # knowledge graph relation extraction
TASK_MEMORY_COMPRESS  = "memory_compress"
TASK_LANGUAGE_DETECT  = "language_detect"
TASK_NODE_EXTRACT     = "node_extract"
TASK_VLM_DESCRIBE     = "vlm_describe"      # vision model image description
TASK_DOCUMENT_OCR     = "document_ocr"      # native OCR endpoint; not chat generation
TASK_SECTION_OVERVIEW_GEN = "section_overview_gen" # section-level overview generation
# Builds a reviewed course structure from teacher-supplied materials.  This is
# deliberately separate from chat: it needs a long-context/map-reduce chain
# and a stricter structured-output contract.
TASK_COURSE_BLUEPRINT   = "course_blueprint"
# Content Studio (slide / document / video authoring). Long-context plan
# generation with a strict structured-output contract - same rationale as
# course_blueprint, separate task so admins can bind a stronger model.
TASK_CONTENT_STUDIO     = "content_studio"
TASK_TEXT_TO_SPEECH     = "text_to_speech"
TASK_JEV_DECISION       = "jev_decision"       # structured System One assessment

TASK_FORMAT_LAB = "format_lab"
TASK_CREATE_LAB = "create_lab"
TASK_CREATE_LAB_TESTCASE = "create_lab_testcase"
TASK_EDIT_TESTCASE = "edit_testcase"
TASK_CREATE_LAB_GENERATOR = "create_lab_generator"

ALL_TASK_CODES: tuple[str, ...] = (
    TASK_FORMAT_LAB, TASK_CREATE_LAB, TASK_CREATE_LAB_TESTCASE, TASK_EDIT_TESTCASE, TASK_CREATE_LAB_GENERATOR,
    TASK_CHAT, TASK_QUIZ_GEN, TASK_QUIZ_INSIGHTS, TASK_MICRO_LESSON_GEN, TASK_MICRO_QUIZ_GEN,
    TASK_DIAGNOSIS, TASK_FLASHCARD_GEN,
    TASK_AGENT_REACT, TASK_AGENT_FLASH, TASK_AGENT_ROUTER, TASK_CLARIFICATION,
    TASK_GRAPH_LINK, TASK_MEMORY_COMPRESS, TASK_LANGUAGE_DETECT,
    TASK_NODE_EXTRACT, TASK_VLM_DESCRIBE, TASK_DOCUMENT_OCR, TASK_SECTION_OVERVIEW_GEN,
    TASK_COURSE_BLUEPRINT, TASK_CONTENT_STUDIO, TASK_TEXT_TO_SPEECH, TASK_JEV_DECISION,
)
 
 
# ── Provider / model / key data objects ─────────────────────────────────────
@dataclass(slots=True)
class Provider:
    id: int
    code: str
    display_name: str
    adapter_type: str
    base_url: Optional[str]
    enabled: bool
    config: dict[str, Any]
 
 
@dataclass(slots=True)
class Model:
    id: int
    provider_id: int
    provider_code: str
    adapter_type: str
    base_url: Optional[str]
    model_name: str
    display_name: Optional[str]
    family: Optional[str]
    context_window: int
    supports_json: bool
    supports_tools: bool
    supports_streaming: bool
    supports_vision: bool
    input_cost_per_1k: float
    output_cost_per_1k: float
    default_temperature: float
    default_max_tokens: int
    enabled: bool
    config: dict[str, Any]
 
 
@dataclass(slots=True)
class ApiKey:
    id: int
    provider_id: int
    alias: str
    encrypted_key: str
    fingerprint: str
    status: Literal["active", "cooldown", "disabled", "invalid"]
    rpm_limit: Optional[int]
    tpm_limit: Optional[int]
    daily_token_limit: Optional[int]
    used_today_requests: int
    used_today_tokens: int
    cooldown_until: Optional[datetime]
    consecutive_failures: int
 
 
@dataclass(slots=True)
class TaskBinding:
    id: int
    task_code: str
    model: Model
    priority: int
    temperature: Optional[float]
    max_tokens: Optional[int]
    json_mode: bool
    pinned: bool
    enabled: bool
    notes: Optional[str] = None
 
 
# ── Gateway request / response ──────────────────────────────────────────────
@dataclass(slots=True)
class ChatRequest:
    task: str
    messages: list[dict[str, Any]]
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    # Minimum useful visible-output budget. If input leaves less room, try a
    # larger binding instead of silently shrinking an answer to a few tokens.
    min_completion_tokens: Optional[int] = None
    json_mode: Optional[bool] = None
    request_id: Optional[str] = None
    # Model hint - if set, gateway will try to honour it before consulting bindings.
    # Accepts either a `model_name` string (legacy) or an explicit Model id.
    model_hint: Optional[str] = None
    # Extra provider-specific kwargs (e.g. tools, tool_choice). Passed through
    # to the adapter verbatim.
    extra: dict[str, Any] = field(default_factory=dict)
    # Internal, provider-independent prompt packer. The gateway supplies the
    # selected model/key's actual input allowance before calling an adapter.
    message_packer: Optional[Callable[[list[dict[str, Any]], dict[str, Any], int], list[dict[str, Any]]]] = None
 
 
@dataclass(slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(slots=True)
class SpeechRequest:
    text: str
    language: str = "vi"
    speed: Optional[float] = None
    request_id: Optional[str] = None


@dataclass(slots=True)
class SpeechResponse:
    audio: bytes
    model: Model
    api_key_id: int
    media_type: str = "audio/mpeg"
 
 
@dataclass(slots=True)
class ChatResponse:
    content: str
    model: Model
    api_key_id: int
    usage: Usage
    latency_ms: int
    fallback_used: bool
    attempt_no: int
    raw: Any = None   # raw provider response, useful for streaming / tool calls
