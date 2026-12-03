"""Browser-independent chat execution with owner-scoped Redis event replay.

Disconnect cancels only the reader. Explicit cancellation or API shutdown stops
the producer. A lost producer is reported interrupted, never automatically rerun.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable

from fastapi import HTTPException

from app.core.cache import _get_redis
from app.agents.events import AgentEvent, AgentEventType

logger = logging.getLogger(__name__)
TTL = 86400
REPLAY_TTL = 3600
MAX_SECONDS = 900
STALE_SECONDS = 90
MAX_EVENTS = 20000
MAX_BYTES = 8 * 1024 * 1024
_tasks: dict[str, asyncio.Task] = {}

_START = """
if redis.call('EXISTS',KEYS[1]) == 1 then
  if redis.call('HGET',KEYS[1],'fingerprint') ~= ARGV[1] then return -1 end
  return 0
end
local previous = redis.call('GET',KEYS[2])
if previous and redis.call('HGET',ARGV[7]..previous,'status') == 'running' then return -2 end
redis.call('ZREMRANGEBYSCORE',KEYS[3],'-inf',ARGV[4])
if redis.call('ZCARD',KEYS[3]) >= 2 then return -3 end
redis.call('HSET',KEYS[1],'fingerprint',ARGV[1],'request_id',ARGV[2],
  'session_id',ARGV[3],'status','running','heartbeat',ARGV[4],'created_at',ARGV[4],'bytes',0)
redis.call('EXPIRE',KEYS[1],ARGV[6])
redis.call('SET',KEYS[2],ARGV[2],'EX',ARGV[6])
redis.call('ZADD',KEYS[3],ARGV[5],ARGV[2])
redis.call('EXPIRE',KEYS[3],ARGV[6])
return 1
"""
_APPEND = """
if redis.call('HGET',KEYS[1],'status') ~= 'running' then return -1 end
if redis.call('LLEN',KEYS[2]) ~= tonumber(redis.call('HGET',KEYS[1],'event_count') or 0) then return -3 end
if redis.call('LLEN',KEYS[2]) >= tonumber(ARGV[2]) or
   tonumber(redis.call('HGET',KEYS[1],'bytes') or 0) + string.len(ARGV[1]) > tonumber(ARGV[3]) then return -2 end
local number = redis.call('RPUSH',KEYS[2],ARGV[1])
redis.call('HINCRBY',KEYS[1],'bytes',string.len(ARGV[1]))
redis.call('HSET',KEYS[1],'event_count',number)
redis.call('EXPIRE',KEYS[2],ARGV[4])
if ARGV[5] ~= '' then
  redis.call('HSET',KEYS[1],'status',ARGV[5])
  redis.call('ZREM',KEYS[3],ARGV[6])
end
return number
"""


def _prefix(user_id: int) -> str:
    return f"lms:agent:execution:{user_id}:"


def _keys(user_id: int, session_id: str, request_id: str):
    prefix = _prefix(user_id)
    return prefix + request_id, prefix + "session:" + session_id, prefix + "active", prefix + request_id + ":events"


async def inspect(user_id: int, session_id: str, request_id: str) -> dict:
    meta, _, active, _ = _keys(user_id, session_id, request_id)
    redis = _get_redis()
    value = await redis.hgetall(meta)
    if not value or value.get("session_id") != session_id:
        raise HTTPException(404, "Chat execution not found")
    if value["status"] == "running" and time.time() - float(value["heartbeat"]) > STALE_SECONDS:
        await redis.eval("""
if redis.call('HGET',KEYS[1],'status') == 'running' and
   tonumber(redis.call('HGET',KEYS[1],'heartbeat') or 0) < tonumber(ARGV[1]) then
  redis.call('HSET',KEYS[1],'status','interrupted')
  redis.call('ZREM',KEYS[2],ARGV[2])
end
""", 2, meta, active, time.time() - STALE_SECONDS, request_id)
        value = await redis.hgetall(meta)
    return {**{key: value[key] for key in ("request_id", "session_id", "status", "created_at")},
            "event_count": int(value.get("event_count", 0))}


async def latest(user_id: int, session_id: str) -> dict | None:
    _, pointer, _, _ = _keys(user_id, session_id, "")
    request_id = await _get_redis().get(pointer)
    if not request_id:
        return None
    try:
        return await inspect(user_id, session_id, request_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return None


async def start(user_id: int, session_id: str, request_id: str, payload: dict, source: Callable) -> None:
    await latest(user_id, session_id)
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    meta, pointer, active, _ = _keys(user_id, session_id, request_id)
    now = time.time()
    result = await _get_redis().eval(_START, 3, meta, pointer, active,
        fingerprint, request_id, session_id, now, now + MAX_SECONDS, TTL, _prefix(user_id))
    if result == -1:
        raise HTTPException(409, "Request ID already belongs to a different question")
    if result == -2:
        raise HTTPException(409, "This conversation already has a running answer")
    if result == -3:
        raise HTTPException(429, "Too many active chat executions")
    if result == 1:
        task = asyncio.create_task(_produce(user_id, session_id, request_id, source), name="chat:" + request_id)
        _tasks[meta] = task
        task.add_done_callback(lambda done: _tasks.pop(meta, None))


async def _append(user_id, session_id, request_id, event, terminal_state=None):
    meta, _, active, events = _keys(user_id, session_id, request_id)
    state = terminal_state or ("completed" if event.type == AgentEventType.DONE else
                               "failed" if event.type == AgentEventType.ERROR else "")
    result = await _get_redis().eval(_APPEND, 3, meta, events, active,
        event.model_dump_json(), MAX_EVENTS, MAX_BYTES, REPLAY_TTL, state, request_id)
    if result < 0:
        raise RuntimeError("Chat replay buffer unavailable or exhausted")


async def _produce(user_id, session_id, request_id, source):
    from app.agents.memory.message_store import active_chat_request, message_store
    from app.agents.memory.stm import stm
    meta, _, active, _ = _keys(user_id, session_id, request_id)
    token = active_chat_request.set(request_id)
    producer = asyncio.current_task()
    partial = ""
    saved = False
    generator = source()

    async def heartbeat():
        try:
            while True:
                await asyncio.sleep(2)
                owned = await _get_redis().eval("""
if redis.call('HGET',KEYS[1],'cancel') == '1' or
   redis.call('HGET',KEYS[1],'status') ~= 'running' then return 0 end
redis.call('HSET',KEYS[1],'heartbeat',ARGV[1])
return 1
""", 1, meta, time.time())
                if not owned:
                    producer.cancel()
                    return
        except Exception:
            producer.cancel()  # Never keep spending when execution ownership is lost.

    watcher = asyncio.create_task(heartbeat())
    state = "completed"
    try:
        if await _get_redis().hget(meta, "cancel") == "1":
            raise asyncio.CancelledError()
        async with asyncio.timeout(MAX_SECONDS):
            async for event in generator:
                if event.type == AgentEventType.TEXT_RESET:
                    partial = ""
                elif event.type == AgentEventType.TEXT_DELTA:
                    partial += event.data.get("delta", "")
                if event.type in (AgentEventType.DONE, AgentEventType.ERROR):
                    saved = bool(event.data.get("message_id"))
                    state = "failed" if event.type == AgentEventType.ERROR else "completed"
                await _append(user_id, session_id, request_id, event)
                if event.type in (AgentEventType.DONE, AgentEventType.ERROR):
                    break
            else:
                raise RuntimeError("Chat producer ended without a terminal event")
    except (Exception, asyncio.CancelledError) as exc:
        state = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        logger.info("Chat execution interrupted", extra={"request_id": request_id,
                    "state": state, "error_type": type(exc).__name__})
        try:
            message_id = None
            if partial and not saved:
                message_id = await message_store.save_message(session_id, "assistant", partial, {"incomplete": True})
                await stm.append(session_id, "assistant", partial)
            await _append(user_id, session_id, request_id, AgentEvent(
                type=AgentEventType.ERROR, session_id=session_id,
                data={"code": "execution_interrupted", "error": "Lượt trả lời đã dừng hoặc bị gián đoạn. Nội dung đã có được giữ lại.",
                      "message_id": message_id}), terminal_state=state)
        except Exception:
            logger.warning("Chat interruption persistence failed", extra={"error_type": type(exc).__name__})
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        try:
            await generator.aclose()
        except Exception:
            logger.warning("Chat source cleanup failed")
        try:
            await _get_redis().eval("""
if redis.call('HGET',KEYS[1],'status') == 'running' then
  redis.call('HSET',KEYS[1],'status',ARGV[1])
end
redis.call('ZREM',KEYS[2],ARGV[2])
""", 2, meta, active, state, request_id)
        except Exception:
            logger.warning("Chat execution finalization unavailable")
        finally:
            active_chat_request.reset(token)


async def replay(user_id: int, session_id: str, request_id: str, after: int = 0):
    _, _, _, events = _keys(user_id, session_id, request_id)
    last_ping = time.monotonic()
    terminal = False
    while True:
        value = await inspect(user_id, session_id, request_id)
        batch = await _get_redis().lrange(events, after, after + 127)
        for payload in batch:
            after += 1
            event = json.loads(payload)
            terminal = terminal or event.get("type") in ("done", "error")
            yield f"id: {after}\ndata: {payload}\n\n"
            if terminal:
                return
        missing = not batch and after < value["event_count"]
        if not batch and (value["status"] != "running" or missing):
            if not terminal:
                complete = value["status"] == "completed" and not missing
                event = AgentEvent(type=AgentEventType.DONE if complete else AgentEventType.ERROR,
                    session_id=session_id, data={} if complete else {
                    "code": "execution_interrupted", "error": "Lượt trả lời đã kết thúc hoặc bị gián đoạn. Mở lại lịch sử để xem nội dung đã lưu."})
                yield f"id: {after + 1}\n" + event.to_sse()
            return
        if time.monotonic() - last_ping >= 10:
            yield ": keepalive\n\n"
            last_ping = time.monotonic()
        await asyncio.sleep(.25)


async def cancel(user_id: int, session_id: str, request_id: str):
    value = await inspect(user_id, session_id, request_id)
    if value["status"] == "running":
        meta, _, _, _ = _keys(user_id, session_id, request_id)
        await _get_redis().hset(meta, "cancel", "1")
    return {"status": "cancel_requested"}


async def shutdown():
    tasks = list(_tasks.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
