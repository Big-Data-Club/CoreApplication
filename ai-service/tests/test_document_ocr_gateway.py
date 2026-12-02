import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.core.llm_gateway.adapters.mistral_ocr_adapter import MistralOCRAdapter
from app.core.llm_gateway.errors import ContextLengthError, ProviderError, RateLimitedError
from app.core.llm_gateway.gateway import LLMGateway
from app.core.llm_gateway.types import ChatRequest, Model, TaskBinding, Usage


def model():
    return Model(10, 8, "mistral", "openai_compat", "https://api.mistral.ai/v1", "mistral-ocr-latest",
                 "OCR", "ocr", 16384, False, False, False, False, 0, 0, 0, 1, True,
                 {"api_protocol": "mistral_ocr", "ocr_integration_version": 1})


def messages(url=None):
    image = url or "data:image/png;base64," + base64.b64encode(b"fixture-image").decode()
    return [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}}]}]


def request(adapter, content):
    return adapter.chat(model=model(), messages=content, temperature=0, max_tokens=1, json_mode=False, extra={})


def test_ocr_uses_native_endpoint_and_rejoins_html_tables_without_text_token_billing():
    def handle(req):
        assert str(req.url) == "https://api.mistral.ai/v1/ocr"
        assert req.headers["authorization"] == "Bearer fixture-only"
        body = json.loads(req.content)
        assert body["table_format"] == "html" and body["include_blocks"]
        assert "messages" not in body and "max_tokens" not in body
        return httpx.Response(200, json={"pages": [{"index": 0, "markdown": "Results\n![tbl-0.html](tbl-0.html)",
            "tables": [{"id": "tbl-0.html", "content": '<table><tr><td rowspan="2">12.5 ms</td></tr></table>'}]}], "usage_info": {"pages_processed": 1}})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    with patch("app.core.llm_gateway.adapters.mistral_ocr_adapter.httpx.AsyncClient", return_value=client):
        text, usage, raw = asyncio.run(request(MistralOCRAdapter(api_key="fixture-only", base_url=model().base_url), messages()))
    assert 'rowspan="2"' in text and "tbl-0.html" not in text
    assert usage.total_tokens == 0 and raw["usage_info"]["pages_processed"] == 1


@pytest.mark.parametrize("url", ["https://private.example/file", "data:image/png;base64,not valid", "data:text/html;base64,Zm9v"])
def test_ocr_refuses_remote_input_urls_and_invalid_data_before_network(url):
    with patch("app.core.llm_gateway.adapters.mistral_ocr_adapter.httpx.AsyncClient") as client:
        with pytest.raises(ProviderError):
            asyncio.run(request(MistralOCRAdapter(api_key="fixture"), messages(url)))
        client.assert_not_called()


@pytest.mark.parametrize("payload", [{}, {"pages": []}, {"pages": [{"markdown": "![tbl-0.html](tbl-0.html)"}]}])
def test_ocr_refuses_missing_pages_or_unresolved_tables(payload):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)))
    with patch("app.core.llm_gateway.adapters.mistral_ocr_adapter.httpx.AsyncClient", return_value=client):
        with pytest.raises(ProviderError, match="incomplete page"):
            asyncio.run(request(MistralOCRAdapter(api_key="fixture"), messages()))


def test_ocr_http_errors_are_sanitized_and_rate_limit_retains_retry_after():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(429, text="sensitive provider response", headers={"retry-after": "120"})))
    with patch("app.core.llm_gateway.adapters.mistral_ocr_adapter.httpx.AsyncClient", return_value=client):
        with pytest.raises(RateLimitedError) as raised:
            asyncio.run(request(MistralOCRAdapter(api_key="fixture"), messages()))
    assert raised.value.retry_after == 120 and "sensitive" not in str(raised.value)


def test_gateway_native_ocr_reuses_key_rotation_and_usage_logging():
    async def run():
        binding = TaskBinding(1, "document_ocr", model(), 0, None, 1, False, False, True)
        registry = SimpleNamespace(get_binding_chain=AsyncMock(return_value=[binding]))
        gateway = LLMGateway(registry=registry)
        leases = [SimpleNamespace(id=number, plaintext=f"fixture-{number}", record=SimpleNamespace(tpm_limit=None, alias="fixture")) for number in (1, 2)]
        gateway.key_pool = SimpleNamespace(lease=AsyncMock(side_effect=leases), record_rate_limit=AsyncMock(), record_success=AsyncMock())
        gateway._log = AsyncMock()
        adapter = AsyncMock(side_effect=[RateLimitedError("quota", retry_after=120), ("Verified table transcription", Usage(), {"usage_info": {"pages_processed": 1}})])
        with patch.object(MistralOCRAdapter, "chat", adapter):
            # Real scanned pages carry megabytes of base64. The native OCR
            # endpoint must not apply a chat token cap to that transport data.
            large_page = "data:image/png;base64," + base64.b64encode(b"x" * 2_000_000).decode()
            result = await gateway.chat(ChatRequest(task="document_ocr", messages=messages(large_page), max_tokens=1))
        assert result.model.model_name == "mistral-ocr-latest" and result.api_key_id == 2
        gateway.key_pool.record_rate_limit.assert_awaited_once()
        assert gateway._log.await_count == 2
        gateway.key_pool.record_success.assert_awaited_once()
    asyncio.run(run())


def test_ocr_cannot_be_accidentally_called_as_chat():
    async def run():
        binding = TaskBinding(1, "chat", model(), 0, None, 1, False, False, True)
        gateway = LLMGateway(registry=SimpleNamespace(get_binding_chain=AsyncMock(return_value=[binding])))
        gateway.key_pool = SimpleNamespace(lease=AsyncMock())
        with pytest.raises(ProviderError, match="only with document_ocr"):
            await gateway.chat(ChatRequest(task="chat", messages=messages()))
        gateway.key_pool.lease.assert_not_awaited()
    asyncio.run(run())


def test_vision_preflight_accepts_large_inline_image_but_keeps_context_limits():
    page = "data:image/png;base64," + base64.b64encode(b"x" * 2_000_000).decode()
    req = ChatRequest(task="vlm_describe", messages=messages(page), max_tokens=1024)
    assert LLMGateway._fit_completion_budget(req, 6000, 1024) == 1024
    # Small contexts and multiple images must still fail before provider calls.
    with pytest.raises(ContextLengthError):
        LLMGateway._fit_completion_budget(req, 3000, 1024)
    req.messages[0]["content"] *= 2
    with pytest.raises(ContextLengthError):
        LLMGateway._fit_completion_budget(req, 6000, 1024)
