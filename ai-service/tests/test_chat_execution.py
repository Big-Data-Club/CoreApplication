"""Replay/ownership integration against an explicitly configured disposable Redis.

CHAT_TEST_REDIS_URL=redis://127.0.0.1:16397/0 .venv/bin/pytest tests/test_chat_execution.py
No model, production database, or external API is called.
"""
import asyncio
import json
import os
import time
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from redis.asyncio import Redis

from app.agents.core import chat_execution as execution
from app.agents.events import AgentEvent, AgentEventType
from app.agents.memory.message_store import message_store
from app.agents.memory.stm import stm


@pytest_asyncio.fixture
async def runtime(monkeypatch):
    url = os.environ.get("CHAT_TEST_REDIS_URL")
    if not url:
        pytest.skip("Requires explicit disposable CHAT_TEST_REDIS_URL")
    redis = Redis.from_url(url, decode_responses=True)
    await redis.ping()
    uid = uuid.uuid4().int % 1000000000 + 1000000000
    monkeypatch.setattr(execution, "_get_redis", lambda: redis)
    monkeypatch.setattr(message_store, "save_message", AsyncMock(return_value=1))
    monkeypatch.setattr(stm, "append", AsyncMock())
    try:
        yield redis, uid, str(uuid.uuid4()), str(uuid.uuid4())
    finally:
        await execution.shutdown()
        keys = [key async for key in redis.scan_iter(execution._prefix(uid) + "*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


def event(sid, text=None):
    return AgentEvent(type=AgentEventType.TEXT_DELTA if text else AgentEventType.DONE,
                      session_id=sid, data={"delta": text} if text else {"message_id": 7})


async def finished(uid, sid, rid):
    for _ in range(200):
        info = await execution.inspect(uid, sid, rid)
        if info["status"] != "running":
            return info
        await asyncio.sleep(.02)
    raise AssertionError("Producer did not finish")


@pytest.mark.asyncio
async def test_disconnect_and_replay_do_not_restart_model(runtime):
    redis, uid, sid, rid = runtime
    gate = asyncio.Event()
    calls = 0
    async def source():
        nonlocal calls
        calls += 1
        yield event(sid, "Xin ")
        await gate.wait()
        yield event(sid, "chào")
        yield event(sid)
    await execution.start(uid, sid, rid, {"message": "hello"}, source)
    viewer = execution.replay(uid, sid, rid)
    first = await asyncio.wait_for(anext(viewer), 3)
    assert "Xin " in first
    await viewer.aclose()  # Browser navigates away.
    await execution.start(uid, sid, rid, {"message": "hello"}, source)
    gate.set()
    assert (await finished(uid, sid, rid))["status"] == "completed"
    remaining = [item async for item in execution.replay(uid, sid, rid, after=1)]
    assert len(remaining) == 2
    assert json.loads(remaining[0].split("data: ")[1])["data"]["delta"] == "chào"
    assert calls == 1
    tail = [item async for item in execution.replay(uid, sid, rid, after=3)]
    assert '"done"' in tail[0] and '"error"' not in tail[0]


@pytest.mark.asyncio
async def test_idempotency_owner_session_and_user_limits(runtime):
    redis, uid, sid, rid = runtime
    async def source():
        await asyncio.Event().wait()
        yield event(sid)
    await execution.start(uid, sid, rid, {"q": "one"}, source)
    with pytest.raises(HTTPException) as error:
        await execution.start(uid, sid, rid, {"q": "different"}, source)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        await execution.start(uid, sid, str(uuid.uuid4()), {}, source)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        await execution.inspect(uid + 1, sid, rid)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException):
        await execution.inspect(uid, str(uuid.uuid4()), rid)
    await execution.start(uid, str(uuid.uuid4()), str(uuid.uuid4()), {}, source)
    with pytest.raises(HTTPException) as error:
        await execution.start(uid, str(uuid.uuid4()), str(uuid.uuid4()), {}, source)
    assert error.value.status_code == 429
    await asyncio.sleep(.01)


@pytest.mark.asyncio
async def test_cancel_before_producer_starts_and_mid_answer(runtime):
    redis, uid, sid, rid = runtime
    async def source():
        yield event(sid, "partial")
        await asyncio.Event().wait()
    await execution.start(uid, sid, rid, {}, source)
    await execution.cancel(uid, sid, rid)
    assert (await finished(uid, sid, rid))["status"] == "cancelled"
    assert rid not in await redis.zrange(execution._keys(uid, sid, rid)[2], 0, -1)
    rid2 = str(uuid.uuid4())
    await execution.start(uid, sid, rid2, {}, source)
    viewer = execution.replay(uid, sid, rid2)
    await anext(viewer)
    await viewer.aclose()
    await execution.cancel(uid, sid, rid2)
    assert (await finished(uid, sid, rid2))["status"] == "cancelled"
    message_store.save_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_producer_is_interrupted_never_restarted(runtime):
    redis, uid, sid, rid = runtime
    meta, pointer, active, events = execution._keys(uid, sid, rid)
    await redis.hset(meta, mapping={"request_id": rid, "session_id": sid, "status": "running",
        "heartbeat": time.time() - 1000, "created_at": time.time() - 1000, "fingerprint": "old"})
    await redis.set(pointer, rid)
    assert (await execution.latest(uid, sid))["status"] == "interrupted"
    replay = [item async for item in execution.replay(uid, sid, rid)]
    assert "execution_interrupted" in replay[0]
    assert not execution._tasks


@pytest.mark.asyncio
async def test_producer_failure_is_terminal_and_keeps_partial(runtime):
    redis, uid, sid, rid = runtime
    async def source():
        yield event(sid, "already generated")
        raise ValueError("provider failed")
    await execution.start(uid, sid, rid, {}, source)
    assert (await finished(uid, sid, rid))["status"] == "failed"
    replay = [item async for item in execution.replay(uid, sid, rid)]
    assert len(replay) == 2 and "execution_interrupted" in replay[-1]
    message_store.save_message.assert_awaited_once_with(sid, "assistant", "already generated", {"incomplete": True})


@pytest.mark.asyncio
async def test_route_guards_owner_agent_and_service_secret(monkeypatch):
    from app.api import agent_router
    monkeypatch.setattr(agent_router.mtm, "get_session", AsyncMock(return_value={"user_id": 17, "agent_type": "mentor"}))
    await agent_router._owned_session("session", 17, "mentor")
    for user, agent in [(18, "mentor"), (17, "teacher")]:
        with pytest.raises(HTTPException) as error:
            await agent_router._owned_session("session", user, agent)
        assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        await agent_router.get_chat_execution("session", 17, None)
    assert error.value.status_code == 401


@pytest.mark.asyncio
async def test_done_releases_session_before_a_reader_sees_terminal(runtime):
    redis, uid, sid, rid = runtime
    async def source():
        yield event(sid)
    await execution.start(uid, sid, rid, {}, source)
    viewer = execution.replay(uid, sid, rid)
    assert '"done"' in await anext(viewer)
    assert (await execution.inspect(uid, sid, rid))["status"] == "completed"
    next_id = str(uuid.uuid4())
    await execution.start(uid, sid, next_id, {}, source)
    await viewer.aclose()
    assert (await finished(uid, sid, next_id))["status"] == "completed"


@pytest.mark.asyncio
async def test_evicted_event_buffer_is_never_silently_restarted(runtime):
    redis, uid, sid, rid = runtime
    gate = asyncio.Event()
    async def source():
        yield event(sid, "preserved partial")
        await gate.wait()
        yield event(sid, "next")
        yield event(sid)
    await execution.start(uid, sid, rid, {}, source)
    viewer = execution.replay(uid, sid, rid)
    await anext(viewer)
    await viewer.aclose()
    await redis.delete(execution._keys(uid, sid, rid)[3])
    gate.set()
    assert (await finished(uid, sid, rid))["status"] == "failed"
    replay = [item async for item in execution.replay(uid, sid, rid)]
    assert "execution_interrupted" in replay[0]
    message_store.save_message.assert_awaited_once()
