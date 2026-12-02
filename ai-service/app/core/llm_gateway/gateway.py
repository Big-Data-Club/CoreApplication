"""
LLMGateway - single entry point for every LLM call in the service.
 
Responsibilities:
  * Resolve the fallback chain for a task (ordered by binding priority).
  * Lease a healthy key from the KeyPool for the chosen provider.
  * Instantiate the right adapter, run the call, record usage.
  * On failure: mark the key (cooldown / invalid), try the next key or the
    next model in the chain, and log the fallback.
 
Callers normally invoke `gateway.chat(task=…, messages=…)`. The legacy
module `app.core.llm` still exposes `chat_complete`, `chat_complete_json`
and `chat_complete_structured`; they all delegate here so the existing
call sites get multi-model support for free.
"""
from __future__ import annotations
 
import logging
import time
import copy
from dataclasses import replace
from typing import Any, Optional
 
from app.core.llm_gateway.adapters import get_adapter_class
from app.core.config import get_settings
from app.core.llm_gateway.errors import (
    AuthError,
    ContextLengthError,
    EmptyCompletionError,
    LLMGatewayError,
    NoKeyAvailableError,
    NoModelAvailableError,
    ProviderError,
    RateLimitedError,
)
from app.core.llm_gateway.key_pool import LeasedKey, get_key_pool
from app.core.llm_gateway.registry import ModelRegistry, get_registry
from app.core.llm_gateway.types import ChatRequest, ChatResponse, Model, TaskBinding, Usage
from app.core.llm_gateway.token_budget import estimate_request_tokens
from app.core.llm_gateway.usage import record_usage
 
logger = logging.getLogger(__name__)
settings = get_settings()
 
 
# How many keys to try on the SAME model before moving to the next model.
# A failure from key[0] (rate-limit / auth) shouldn't abandon an otherwise
# healthy model - there may be 9 more keys to try.
MAX_KEYS_PER_MODEL = 3
 
 
class LLMGateway:
    def __init__(
        self,
        *,
        registry: Optional[ModelRegistry] = None,
    ) -> None:
        self.registry = registry or get_registry()
        self.key_pool = get_key_pool()

    async def speech(self, req):
        """Use the managed speech bindings with the existing key health pool."""
        import asyncio
        from app.core.llm_gateway.adapters.speech import is_speech_model, synthesize
        from app.core.llm_gateway.types import SpeechResponse, TASK_TEXT_TO_SPEECH
        from app.core.llm_gateway.speech_errors import SpeechProviderError

        if not req.text.strip() or len(req.text) > 2400 or (req.speed is not None and not 0.7 <= req.speed <= 1.2):
            raise ValueError("Speech requires 1–2400 characters and speed 0.7–1.2")
        chain = await self.registry.get_binding_chain(TASK_TEXT_TO_SPEECH)
        last_error = None
        attempted_error = None
        for index, binding in enumerate(chain):
            model = binding.model
            if not is_speech_model(model):
                continue
            excluded = set()
            for attempt in range(MAX_KEYS_PER_MODEL):
                try:
                    lease = await self.key_pool.lease(model.provider_id, exclude_ids=excluded)
                except NoKeyAvailableError as exc:
                    if attempted_error is None:
                        last_error = exc
                    logger.warning("Speech binding skipped: provider=%s model=%s reason=no_active_key", model.provider_code, model.model_name)
                    break
                excluded.add(lease.id)
                started = time.monotonic()
                error = None
                try:
                    audio = await synthesize(model, lease.plaintext, req)
                except RateLimitedError as exc:
                    await self.key_pool.record_rate_limit(lease.id, retry_after_seconds=exc.retry_after)
                    error = exc
                except AuthError as exc:
                    await self.key_pool.record_auth_failure(lease.id, "Speech credentials rejected")
                    error = exc
                except (ProviderError, TimeoutError, asyncio.TimeoutError) as exc:
                    error = exc if isinstance(exc, ProviderError) else SpeechProviderError("timeout", provider=model.adapter_type, retryable=True)
                except Exception:
                    error = SpeechProviderError("transport_failed", provider=model.adapter_type, retryable=True)
                # Speech is billed in characters. Do not present characters as tokens.
                await self._log(
                    req=ChatRequest(task=TASK_TEXT_TO_SPEECH, messages=[], request_id=req.request_id),
                    model=model, lease=lease, usage=Usage(),
                    latency_ms=int((time.monotonic() - started) * 1000), success=error is None,
                    fallback_used=index > 0, attempt_no=attempt + 1,
                    error_code=type(error).__name__ if error else None,
                    error_message=str(error) if error else None,
                )
                if error:
                    last_error = error
                    attempted_error = error
                    logger.warning("Speech attempt failed: provider=%s model=%s request_id=%s error=%s status=%s",
                                   model.provider_code, model.model_name, req.request_id,
                                   getattr(error,"code",type(error).__name__), getattr(error,"status_code",None))
                    if isinstance(error, ProviderError) and not error.retryable and not isinstance(error, AuthError):
                        break
                    continue
                await self.key_pool.record_success(lease.id, tokens_used=0)
                return SpeechResponse(audio=audio, model=model, api_key_id=lease.id)
        if last_error:
            raise last_error
        raise NoModelAvailableError("Configure text_to_speech provider, voice and API key in Gateway")

    async def decide_jev(self, state: str) -> dict[str, Any] | None:
        """Run the bound System One task through the gateway's model/key chain."""
        from app.core.llm_gateway.system_one import decide_system_one

        return await decide_system_one(
            state, registry=self.registry, key_pool=self.key_pool,
        )

    async def evaluate_jev(
        self, state: str, *, questions: dict[str, str],
    ) -> dict[str, Any] | None:
        """Evaluate code-owned boolean questions using the managed Jev binding."""
        from app.core.llm_gateway.system_one import decide_system_one

        return await decide_system_one(
            state, questions=questions, registry=self.registry, key_pool=self.key_pool,
        )

    async def preview_request_budget(self, task: str) -> int:
        """Estimate the live request envelope for optional context planning.

        The actual binding/key is checked again immediately before dispatch;
        this preview never becomes the provider preflight authority.
        """
        chain = await self.registry.get_binding_chain(task)
        for binding in chain:
            try:
                lease = await self.key_pool.lease(binding.model.provider_id)
            except NoKeyAvailableError:
                continue
            return self._request_budget(binding.model.context_window, lease.record.tpm_limit, binding.model)
        if chain:
            return self._request_budget(chain[0].model.context_window, model=chain[0].model)
        return settings.llm_request_token_budget
 
    # ── Public API ───────────────────────────────────────────────────────────
    async def chat(self, req: ChatRequest) -> ChatResponse:
        """Execute the request against the first successful model in the chain."""
        chain = await self._resolve_chain(req)
        if not chain:
            raise NoModelAvailableError(
                f"No model bindings configured for task '{req.task}'"
            )
 
        last_error: Exception | None = None
        attempt = 0
        for idx, binding in enumerate(chain):
            attempt += 1
            fallback_used = idx > 0
            try:
                return await self._call_binding(
                    binding=binding, req=req,
                    attempt_no=attempt, fallback_used=fallback_used,
                )
            except AuthError as exc:
                # AuthError is per-key; _call_binding already retried its own
                # key pool. We can still continue to other models.
                last_error = exc
                logger.warning(
                    "Model %s unusable for task=%s: auth error. Falling back.",
                    binding.model.model_name, req.task,
                )
                continue
            except NoKeyAvailableError as exc:
                last_error = exc
                logger.warning(
                    "No active key for provider=%s; moving to next model.",
                    binding.model.provider_code,
                )
                continue
            except RateLimitedError as exc:
                last_error = exc
                logger.warning(
                    "Model %s is rate-limited (task=%s). Falling back.",
                    binding.model.model_name, req.task,
                )
                continue
            except ContextLengthError as exc:
                # A bigger model might have more context - try the next one.
                last_error = exc
                continue
            except EmptyCompletionError as exc:
                # The model returned HTTP 200 but empty content (e.g. reasoning
                # exhausted the output budget). The API key is healthy; try
                # the next model in the chain.
                last_error = exc
                logger.warning(
                    "Empty completion from model=%s task=%s (finish_reason=%s). Falling back.",
                    binding.model.model_name, req.task, exc.finish_reason,
                )
                continue
            except ProviderError as exc:
                last_error = exc
                if exc.retryable:
                    continue
                # Non-retryable provider errors are not likely to succeed on
                # another model either, but we try one more time to be safe.
                if idx + 1 < len(chain):
                    continue
                raise
 
        if isinstance(last_error, LLMGatewayError):
            raise last_error
        raise NoModelAvailableError(
            f"All {len(chain)} models failed for task '{req.task}': {last_error!r}"
        )

    async def stream(self, req: ChatRequest) -> AsyncIterator[tuple[Optional[str], Optional[Usage], Any]]:
        """Stream the response from the first successful model in the chain."""
        chain = await self._resolve_chain(req)
        if not chain:
            raise NoModelAvailableError(
                f"No model bindings configured for task '{req.task}'"
            )

        last_error: Exception | None = None
        for idx, binding in enumerate(chain):
            attempt = idx + 1
            fallback_used = idx > 0
            emitted = False
            try:
                # We use a nested generator to allow catching errors before/during the stream
                async for delta, usage, raw in self._stream_binding(
                    binding=binding, req=req,
                    attempt_no=attempt, fallback_used=fallback_used,
                ):
                    if delta:
                        emitted = True
                    yield delta, usage, raw
                return  # Success
            except (AuthError, NoKeyAvailableError, RateLimitedError, ContextLengthError) as exc:
                if emitted:
                    raise
                last_error = exc
                logger.warning(
                    "Model %s failed at stream start (task=%s, err=%s). Falling back.",
                    binding.model.model_name, req.task, exc,
                )
                continue
            except ProviderError as exc:
                if emitted:
                    raise
                last_error = exc
                if exc.retryable or idx + 1 < len(chain):
                    continue
                raise

        if isinstance(last_error, LLMGatewayError):
            raise last_error
        raise NoModelAvailableError(
            f"All {len(chain)} models failed for task '{req.task}': {last_error!r}"
        )
 
    # ── Chain resolution ─────────────────────────────────────────────────────
    async def _resolve_chain(self, req: ChatRequest) -> list[TaskBinding]:
        chain = await self.registry.get_binding_chain(req.task)
 
        # Honour an explicit model_hint by surfacing it to the front of the chain,
        # if present among the task's bindings.
        if req.model_hint:
            hinted = [b for b in chain if b.model.model_name == req.model_hint]
            others = [b for b in chain if b.model.model_name != req.model_hint]
            if hinted:
                chain = hinted + others
        return chain
 
    # ── Per-model call with multi-key retry ──────────────────────────────────
    async def _call_binding(
        self,
        *,
        binding: TaskBinding,
        req: ChatRequest,
        attempt_no: int,
        fallback_used: bool,
        _context_retry: bool = False,
    ) -> ChatResponse:
        model = binding.model
        if model.config.get("catalog_only") or model.config.get("api_protocol") == "mistral_speech":
            raise ProviderError("This catalog model requires its dedicated API endpoint", retryable=False)
        adapter_cls = get_adapter_class(model.adapter_type)
        is_ocr = model.config.get("api_protocol") == "mistral_ocr"
        if (req.task == "document_ocr") != is_ocr:
            raise ProviderError("OCR models must be used only with document_ocr", retryable=False)
        if is_ocr:
            from app.core.llm_gateway.adapters.mistral_ocr_adapter import MistralOCRAdapter
            adapter_cls = MistralOCRAdapter
 
        temperature = _resolve(
            req.temperature, binding.temperature, model.default_temperature,
        )
        requested_max_tokens = int(_resolve(
            req.max_tokens, binding.max_tokens, model.default_max_tokens,
        ))
        if not req.message_packer:
            self._fit_completion_budget(req, model.context_window, requested_max_tokens)
        json_mode = (
            req.json_mode if req.json_mode is not None
            else binding.json_mode
        )
 
        last_key_error: Exception | None = None
        budget_excluded_keys: set[int] = set()
        for _ in range(MAX_KEYS_PER_MODEL):
            try:
                lease = await self.key_pool.lease(
                    model.provider_id, exclude_ids=budget_excluded_keys,
                )
            except NoKeyAvailableError:
                if last_key_error:
                    raise last_key_error
                raise
            try:
                prepared_req, max_tokens = self._prepare_request(
                    req, model, requested_max_tokens, lease.record.tpm_limit
                )
            except ContextLengthError as exc:
                budget_excluded_keys.add(lease.id)
                last_key_error = exc
                continue
            adapter = adapter_cls(
                api_key=lease.plaintext,
                base_url=model.base_url,
                provider_config=model.config,
            )
            start = time.monotonic()
            try:
                content, usage, raw = await adapter.chat(
                    model=model,
                    messages=prepared_req.messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    json_mode=json_mode,
                    extra=prepared_req.extra,
                )
            except RateLimitedError as exc:
                elapsed = int((time.monotonic() - start) * 1000)
                await self.key_pool.record_rate_limit(
                    lease.id, retry_after_seconds=exc.retry_after,
                )
                await self._log(
                    req=req, model=model, lease=lease, usage=Usage(),
                    latency_ms=elapsed, success=False,
                    fallback_used=fallback_used, attempt_no=attempt_no,
                    error_code="rate_limited", error_message=str(exc),
                )
                last_key_error = exc
                continue   # try another key on the same model
            except AuthError as exc:
                elapsed = int((time.monotonic() - start) * 1000)
                logger.warning(
                    "LLM Gateway AuthError for task=%s model=%s provider=%s key_id=%d alias=%s: %s",
                    req.task, model.model_name, model.provider_code, lease.id, lease.record.alias, str(exc)
                )
                await self.key_pool.record_auth_failure(lease.id, str(exc))
                await self._log(
                    req=req, model=model, lease=lease, usage=Usage(),
                    latency_ms=elapsed, success=False,
                    fallback_used=fallback_used, attempt_no=attempt_no,
                    error_code="auth", error_message=str(exc),
                )
                last_key_error = exc
                continue
            except ContextLengthError as exc:
                elapsed = int((time.monotonic() - start) * 1000)
                await self._log(
                    req=req, model=model, lease=lease, usage=Usage(),
                    latency_ms=elapsed, success=False,
                    fallback_used=fallback_used, attempt_no=attempt_no,
                    error_code="context_length", error_message=str(exc),
                )
                if req.message_packer and not _context_retry:
                    smaller = self._smaller_binding(binding, lease.record.tpm_limit, exc)
                    return await self._call_binding(
                        binding=smaller, req=req, attempt_no=attempt_no + 1,
                        fallback_used=fallback_used, _context_retry=True,
                    )
                raise
            except ProviderError as exc:
                elapsed = int((time.monotonic() - start) * 1000)
                logger.warning(
                    "LLM Gateway ProviderError for task=%s model=%s provider=%s key_id=%d alias=%s: %s",
                    req.task, model.model_name, model.provider_code, lease.id, lease.record.alias, str(exc)
                )
                await self.key_pool.record_generic_failure(lease.id, str(exc))
                await self._log(
                    req=req, model=model, lease=lease, usage=Usage(),
                    latency_ms=elapsed, success=False,
                    fallback_used=fallback_used, attempt_no=attempt_no,
                    error_code=f"provider_{exc.status_code or 'err'}",
                    error_message=str(exc),
                )
                if exc.retryable:
                    last_key_error = exc
                    continue
                raise
            except Exception as exc:  # pragma: no cover - defensive
                elapsed = int((time.monotonic() - start) * 1000)
                await self.key_pool.record_generic_failure(lease.id, str(exc))
                await self._log(
                    req=req, model=model, lease=lease, usage=Usage(),
                    latency_ms=elapsed, success=False,
                    fallback_used=fallback_used, attempt_no=attempt_no,
                    error_code="unexpected", error_message=repr(exc),
                )
                raise
 
            # Guard: reject empty completions before treating the call as
            # a success.  Reasoning models (e.g. GPT-OSS 120B on Groq) may
            # return HTTP 200 but an empty message.content when the output
            # budget is exhausted by chain-of-thought tokens.  We must NOT
            # record this as success or penalise the API key - the key is
            # healthy.  Raise EmptyCompletionError so the outer loop can
            # fall back to the next model in the chain.
            finish_reason = _extract_finish_reason(raw)
            has_tool_calls = _has_tool_calls(raw)
            valid_tool_response = bool(prepared_req.extra.get("tools")) and has_tool_calls

            if not (content or "").strip() and not valid_tool_response and req.task != "document_ocr":
                elapsed = int((time.monotonic() - start) * 1000)
                choices = _get_field(raw, "choices")
                first_choice = choices[0] if (choices and isinstance(choices, (list, tuple)) and len(choices) > 0) else None
                msg = _get_field(first_choice, "message")
                reasoning = _get_field(msg, "reasoning") or _get_field(msg, "reasoning_content") or ""
                reasoning_len = len(reasoning) if isinstance(reasoning, str) else 0
                logger.warning(
                    "Empty completion from provider: task=%s model=%s "
                    "finish_reason=%s completion_tokens=%d reasoning_len=%d",
                    req.task, model.model_name,
                    finish_reason, usage.completion_tokens, reasoning_len,
                )
                await self._log(
                    req=req, model=model, lease=lease, usage=usage,
                    latency_ms=elapsed, success=False,
                    fallback_used=fallback_used, attempt_no=attempt_no,
                    error_code="empty_completion",
                    error_message=(
                        f"Provider returned empty content; "
                        f"finish_reason={finish_reason}; "
                        f"completion_tokens={usage.completion_tokens}"
                    ),
                )
                # Do not call record_generic_failure: the key is healthy.
                raise EmptyCompletionError(
                    f"Provider returned an empty completion "
                    f"(finish_reason={finish_reason}, "
                    f"completion_tokens={usage.completion_tokens})",
                    finish_reason=finish_reason,
                )

            # Success path
            elapsed = int((time.monotonic() - start) * 1000)
            await self.key_pool.record_success(
                lease.id, tokens_used=usage.total_tokens,
            )
            await self._log(
                req=req, model=model, lease=lease, usage=usage,
                latency_ms=elapsed, success=True,
                fallback_used=fallback_used, attempt_no=attempt_no,
            )
            return ChatResponse(
                content=content,
                model=model,
                api_key_id=lease.id,
                usage=usage,
                latency_ms=elapsed,
                fallback_used=fallback_used,
                attempt_no=attempt_no,
                raw=raw,
            )
 
        # Exhausted MAX_KEYS_PER_MODEL without success - bubble up so the outer
        # loop can try the next model in the chain.
        if last_key_error is None:
            raise NoKeyAvailableError(
                f"No usable key for provider={model.provider_code}"
            )
        raise last_key_error

    async def _stream_binding(
        self,
        *,
        binding: TaskBinding,
        req: ChatRequest,
        attempt_no: int,
        fallback_used: bool,
        _context_retry: bool = False,
    ) -> AsyncIterator[tuple[Optional[str], Optional[Usage], Any]]:
        model = binding.model
        if req.task == "document_ocr" or model.config.get("catalog_only") or model.config.get("api_protocol") in {"mistral_speech", "mistral_ocr"}:
            raise ProviderError("This catalog model requires its dedicated API endpoint", retryable=False)
        adapter_cls = get_adapter_class(model.adapter_type)

        temperature = _resolve(
            req.temperature, binding.temperature, model.default_temperature,
        )
        requested_max_tokens = int(_resolve(
            req.max_tokens, binding.max_tokens, model.default_max_tokens,
        ))
        if not req.message_packer:
            self._fit_completion_budget(req, model.context_window, requested_max_tokens)
        json_mode = (
            req.json_mode if req.json_mode is not None
            else binding.json_mode
        )

        last_key_error: Exception | None = None
        budget_excluded_keys: set[int] = set()
        for _ in range(MAX_KEYS_PER_MODEL):
            try:
                lease = await self.key_pool.lease(
                    model.provider_id, exclude_ids=budget_excluded_keys,
                )
            except NoKeyAvailableError:
                if last_key_error:
                    raise last_key_error
                raise
            try:
                prepared_req, max_tokens = self._prepare_request(
                    req, model, requested_max_tokens, lease.record.tpm_limit
                )
            except ContextLengthError as exc:
                budget_excluded_keys.add(lease.id)
                last_key_error = exc
                continue
            adapter = adapter_cls(
                api_key=lease.plaintext,
                base_url=model.base_url,
                provider_config=model.config,
            )
            start = time.monotonic()
            try:
                first_chunk = True
                total_usage = Usage()
                async for delta, usage, raw in adapter.stream(
                    model=model,
                    messages=prepared_req.messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    json_mode=json_mode,
                    extra=prepared_req.extra,
                ):
                    if first_chunk:
                        first_chunk = False
                    if usage:
                        total_usage = usage
                    if isinstance(raw, dict) and not raw.get("model"):
                        raw = {**raw, "model": model.model_name}
                    yield delta, usage, raw

                # Success path
                elapsed = int((time.monotonic() - start) * 1000)
                await self.key_pool.record_success(
                    lease.id, tokens_used=total_usage.total_tokens,
                )
                await self._log(
                    req=req, model=model, lease=lease, usage=total_usage,
                    latency_ms=elapsed, success=True,
                    fallback_used=fallback_used, attempt_no=attempt_no,
                )
                return

            except RateLimitedError as exc:
                if not first_chunk: raise
                await self.key_pool.record_rate_limit(lease.id, retry_after_seconds=exc.retry_after)
                last_key_error = exc
                continue
            except AuthError as exc:
                if not first_chunk: raise
                await self.key_pool.record_auth_failure(lease.id, str(exc))
                last_key_error = exc
                continue
            except ContextLengthError as exc:
                if not first_chunk:
                    raise
                if req.message_packer and not _context_retry:
                    smaller = self._smaller_binding(binding, lease.record.tpm_limit, exc)
                    async for item in self._stream_binding(
                        binding=smaller, req=req, attempt_no=attempt_no + 1,
                        fallback_used=fallback_used, _context_retry=True,
                    ):
                        yield item
                    return
                raise
            except ProviderError as exc:
                if not first_chunk: raise
                await self.key_pool.record_generic_failure(lease.id, str(exc))
                if exc.retryable:
                    last_key_error = exc
                    continue
                raise
            except Exception:
                if not first_chunk: raise
                raise

        if last_key_error: raise last_key_error
        raise NoKeyAvailableError(f"No usable key for provider={model.provider_code}")
 
    async def _log(self, **kwargs: Any) -> None:
        req: ChatRequest = kwargs.pop("req")
        model = kwargs.pop("model")
        lease: Optional[LeasedKey] = kwargs.pop("lease", None)
        usage: Usage = kwargs.pop("usage")
        await record_usage(
            task_code=req.task,
            model=model,
            api_key_id=lease.id if lease else None,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            request_id=req.request_id,
            **kwargs,
        )

    def _smaller_binding(self, binding: TaskBinding, tpm_limit: int | None, error: ContextLengthError) -> TaskBinding:
        current = self._request_budget(binding.model.context_window, tpm_limit, binding.model)
        smaller = max(1, int(current * 0.65))
        if error.max_request_tokens:
            smaller = min(smaller, error.max_request_tokens)
        model = replace(binding.model, config={**binding.model.config, "request_token_budget": smaller})
        return replace(binding, model=model)

    @staticmethod
    def _request_budget(context_window: int, key_tpm_limit: int | None = None, model: Model | None = None) -> int:
        budget = min(settings.llm_request_token_budget, context_window)
        if model and model.adapter_type == "groq" and not key_tpm_limit:
            budget = min(budget, settings.llm_groq_request_token_budget)
        if model and isinstance(model.config, dict):
            configured = model.config.get("request_token_budget")
            if isinstance(configured, int) and configured > 0:
                budget = min(budget, configured)
        if key_tpm_limit:
            safety_ratio = min(0.9, max(0.5, settings.llm_tpm_safety_ratio))
            budget = min(budget, max(256, int(key_tpm_limit * safety_ratio)))
        return budget

    @staticmethod
    def _minimum_completion(req: ChatRequest, model: Model | None = None) -> int:
        minimum = settings.llm_min_completion_tokens
        if req.min_completion_tokens is not None:
            minimum = max(minimum, req.min_completion_tokens)
        if model and isinstance(model.config, dict):
            configured = model.config.get("min_completion_tokens")
            if isinstance(configured, int) and configured > 0:
                minimum = max(minimum, configured)
        return minimum

    def _prepare_request(
        self,
        req: ChatRequest,
        model: Model,
        requested_max_tokens: int,
        key_tpm_limit: int | None,
    ) -> tuple[ChatRequest, int]:
        prepared = req
        if req.message_packer:
            budget = self._request_budget(model.context_window, key_tpm_limit, model)
            # Reserve useful answer space before selecting evidence. Keeping
            # only the minimum output allowance could starve an agent answer.
            output_reserve = max(self._minimum_completion(req, model), min(requested_max_tokens, budget // 4))
            prompt_limit = budget - output_reserve - min(256, budget // 20)
            if prompt_limit <= 0:
                raise ContextLengthError("Model/key budget leaves no room for the required answer")
            packed_extra = copy.deepcopy(req.extra)
            messages = req.message_packer(req.messages, packed_extra, prompt_limit)
            prepared = replace(req, messages=messages, extra=packed_extra, message_packer=None)
        max_tokens = self._fit_completion_budget(
            prepared, model.context_window, requested_max_tokens,
            key_tpm_limit=key_tpm_limit, model=model,
        )
        return prepared, max_tokens

    @staticmethod
    def _fit_completion_budget(
        req: ChatRequest,
        context_window: int,
        requested: int,
        *,
        key_tpm_limit: int | None = None,
        model: Model | None = None,
    ) -> int:
        """Keep every upstream request under a safe TPM-sized envelope.

        Input is deliberately never sliced here.  Callers that handle large
        documents must use a map/reduce workflow so every source is preserved.
        Only unused completion headroom is trimmed.
        """
        if req.task == "document_ocr":
            # Native OCR sends one image to /ocr, not a chat prompt. Its
            # adapter enforces image count, MIME, base64 and decoded byte caps.
            # The endpoint has no max_tokens parameter; retain key leasing,
            # rate limiting and provider usage accounting as usual.
            return 1
        # The provider counts tool schemas and tool metadata too.  Counting
        # only message content let a tool-heavy request pass preflight then
        # fail at Groq with a TPM 413.
        prompt_tokens = estimate_request_tokens(req.messages, req.extra)
        request_budget = LLMGateway._request_budget(context_window, key_tpm_limit, model)
        available = request_budget - prompt_tokens
        min_completion = LLMGateway._minimum_completion(req, model)
        if available < min_completion:
            raise ContextLengthError(
                "Prompt preflight exceeds the safe request budget "
                f"({prompt_tokens} estimated input tokens; budget={request_budget}; "
                f"minimum output={min_completion}). "
                "Reduce the message, prior conversation, or retrieved context before retrying."
            )
        return min(max(requested, min_completion), available)
 
 
def _resolve(*values: Any) -> Any:
    """Return the first non-None value."""
    for v in values:
        if v is not None:
            return v
    return None


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_finish_reason(raw: Any) -> str | None:
    """Best-effort extraction of finish_reason from any provider response."""
    try:
        choices = _get_field(raw, "choices")
        if choices and isinstance(choices, (list, tuple)) and len(choices) > 0:
            return _get_field(choices[0], "finish_reason")
    except Exception:
        pass
    return None


def _has_tool_calls(raw: Any) -> bool:
    """Return True when the response contains at least one tool call."""
    try:
        choices = _get_field(raw, "choices")
        if not choices or not isinstance(choices, (list, tuple)) or len(choices) == 0:
            return False
        message = _get_field(choices[0], "message")
        tool_calls = _get_field(message, "tool_calls")
        return bool(tool_calls)
    except Exception:
        return False
 
 
# ── Singleton ──────────────────────────────────────────────────────────────
_gateway: Optional[LLMGateway] = None
 
 
def get_gateway() -> LLMGateway:
    global _gateway
    if _gateway is None:
        _gateway = LLMGateway()
    return _gateway
 
 
def reset_gateway() -> None:
    """Called by `llm.reset_async_clients` to drop cached state in a new loop."""
    global _gateway
    _gateway = None
