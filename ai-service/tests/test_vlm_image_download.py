"""Transient object-storage errors are retried without invoking a model."""
import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core import vlm


@pytest.mark.parametrize("failure", [500, 503, "timeout"])
def test_transient_download_recovers_without_forwarding_internal_secret(monkeypatch, failure):
    calls = []
    def handle(request):
        calls.append(request)
        assert "X-API-Secret" not in request.headers
        if len(calls) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("temporary", request=request)
            return httpx.Response(failure)
        return httpx.Response(200, content=b"image fixture", headers={"content-type": "image/png"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(vlm, "settings", SimpleNamespace(lms_service_url="http://lms-service:8081", ai_service_secret="internal-only"))
    monkeypatch.setattr(vlm.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(vlm.asyncio, "sleep", AsyncMock())
    data, mime = asyncio.run(vlm._fetch_image_base64("https://objects.example.test/frame.png"))
    assert base64.b64decode(data) == b"image fixture"
    assert mime == "image/png" and len(calls) == 2


@pytest.mark.parametrize("status", [403, 404])
def test_permanent_download_failures_are_not_retried(monkeypatch, status):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(status)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(vlm.httpx, "AsyncClient", lambda **kwargs: client)
    assert asyncio.run(vlm._fetch_image_base64("https://objects.example.test/missing.png")) == (None, "")
    assert len(calls) == 1


def test_download_stream_stops_at_size_limit(monkeypatch):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * 100)))
    monkeypatch.setattr(vlm.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(vlm, "_MAX_IMAGE_BYTES", 64)
    assert asyncio.run(vlm._fetch_image_base64("https://objects.example.test/large.png")) == (None, "")


def test_internal_credentials_are_not_followed_to_redirect_target(monkeypatch):
    calls = []
    real_client = httpx.AsyncClient
    def handle(request):
        calls.append(request)
        assert request.headers["X-API-Secret"] == "internal-only"
        return httpx.Response(302, headers={"location": "https://external.example.test/private"})
    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(handle), **kwargs)
    monkeypatch.setattr(vlm, "settings", SimpleNamespace(lms_service_url="http://lms-service:8081", ai_service_secret="internal-only"))
    monkeypatch.setattr(vlm.httpx, "AsyncClient", client)
    assert asyncio.run(vlm._fetch_image_base64("http://lms-service:8081/api/v1/files/serve/frame.png")) == (None, "")
    assert len(calls) == 1


def test_signing_does_not_block_other_async_work(monkeypatch):
    import threading
    from app.services.auto_index_service import AutoIndexService
    entered, release = threading.Event(), threading.Event()
    def sign(key):
        assert key == "document-images/7/frame.png"
        entered.set()
        assert release.wait(timeout=2), "The event loop could not release the signing call"
        return "https://objects.example.test/signed"
    monkeypatch.setattr("app.services.auto_index_service._get_minio_presigned_url", sign)
    async def run():
        task = asyncio.create_task(AutoIndexService()._get_vlm_ready_url("/files/document-images/7/frame.png"))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
        finally:
            release.set()
        assert await task == "https://objects.example.test/signed"
    asyncio.run(run())


def test_long_retry_after_does_not_cause_immediate_retries(monkeypatch):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(429, headers={"retry-after": "120"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(vlm.httpx, "AsyncClient", lambda **kwargs: client)
    assert asyncio.run(vlm._fetch_image_base64("https://objects.example.test/limited.png")) == (None, "")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_identical_video_frames_queued_on_vlm_reuse_completed_description(monkeypatch):
    monkeypatch.setattr(vlm,"_VLM_SEMAPHORE",asyncio.Semaphore(1))
    monkeypatch.setattr(vlm,"_vlm_cache",{})
    async def generate(*args):
        await asyncio.sleep(0)  # Queue other identical frames before caching completes.
        return "Slide shows visible MPI Scatter code"
    model=AsyncMock(side_effect=generate)
    monkeypatch.setattr(vlm,"_call_vlm",model)
    results=await asyncio.gather(*(vlm.describe_image_bytes(b"identical-frame","en","image/jpeg") for _ in range(8)))
    assert all(text==results[0] for text in results)
    model.assert_awaited_once()
