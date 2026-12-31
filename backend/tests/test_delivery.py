"""Run the actual consumer against an in-process Redis emulator, without PostgreSQL."""
import asyncio
from uuid import uuid4

import pytest
from fakeredis.aioredis import FakeRedis

from backend.app.cache.redis_cache import RedisCache
from backend.app.platform.delivery import Delivery, GROUP


async def enqueue(worker, event):
    await worker.redis.xadd(worker.stream, {'id': str(event), 'delivery_id': str(uuid4())})


def test_bounded_delivery_recovers_group_without_missing_early_entries():
    async def run():
        cache = RedisCache(FakeRedis())
        worker = Delivery(None, cache)
        active = peak = 0
        seen = set()

        async def deliver(event, token):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0)
            seen.add(event)
            active -= 1
            return 'delivered'

        worker.deliver = deliver
        try:
            with pytest.raises(ValueError):
                await worker.consume(concurrency=0)
            events = [uuid4() for _ in range(7)]
            for event in events:
                await enqueue(worker, event)
            assert await worker.consume(limit=5, concurrency=2) == 5
            assert await worker.consume(concurrency=2) == 2
            assert peak == 2 and seen == set(events)
            assert await worker.redis.xlen(worker.stream) == 0
            await worker.redis.delete(worker.stream)
            extra = uuid4()
            await enqueue(worker, extra)
            assert await worker.consume() == 1
            assert extra in seen
        finally:
            await cache.aclose()

    asyncio.run(run())


def test_partial_database_outage_leaves_only_uncommitted_event_pending_for_peer():
    async def run():
        cache = RedisCache(FakeRedis())
        first, peer = Delivery(None, cache), Delivery(None, cache)
        unavailable, normal = uuid4(), uuid4()
        recovered = []

        async def intermittent(event, token):
            if event == unavailable:
                raise ConnectionError('transaction did not commit')
            return 'delivered'

        async def retry(event, token):
            recovered.append(event)
            return 'delivered'

        first.deliver, peer.deliver = intermittent, retry
        try:
            await first.ensure_group()
            await enqueue(first, unavailable)
            await enqueue(first, normal)
            with pytest.raises(ConnectionError):
                await first.consume(concurrency=2)
            assert (await first.redis.xpending(first.stream, GROUP))['pending'] == 1
            assert await first.redis.xlen(first.stream) == 1
            assert await peer.consume(idle_ms=0) == 1
            assert recovered == [unavailable]
            assert await first.redis.xlen(first.stream) == 0
            assert (await first.redis.xpending(first.stream, GROUP))['pending'] == 0
        finally:
            await cache.aclose()

    asyncio.run(run())
