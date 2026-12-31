"""Verify the real worker on a burst. Only use an empty, disposable test database."""
import argparse
import asyncio
import os
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from backend.app.cache.redis_cache import RedisCache
from backend.app.platform.bookings import BookingError, Bookings
from backend.app.platform.database import Database
from backend.app.platform.delivery import Delivery
from scripts.platform_ops import worker


@asynccontextmanager
async def running(bookings, relay):
    config = SimpleNamespace(postgis_enabled=False, metrics_port=0)
    task = asyncio.create_task(worker(bookings, relay, config))
    try:
        async with asyncio.timeout(45):
            yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def wait_for(task, pool, query, *args):
    while not await pool.fetchval(query, *args):
        if task.done():
            await task
            raise RuntimeError('Worker stopped before completion')
        await asyncio.sleep(.05)


async def exercise(db, cache, *, expiry_only=False):
    pool = await db.get()
    if await pool.fetchval("SELECT to_regnamespace('petmap') IS NOT NULL"):
        raise SystemExit('Use a new disposable test database without a petmap schema.')
    await db.migrate()
    b, relay = Bookings(db, cache), Delivery(db, cache)
    now = datetime.now(timezone.utc)
    ends = now + timedelta(hours=2)
    event = await b.create_event('Expiry', 'Local', now, ends, 1000)
    members = await pool.fetch("""
        INSERT INTO petmap.members(id,token_hash)
        SELECT gen_random_uuid(),convert_to(gen_random_uuid()::text,'UTF8') FROM generate_series(1,1000)
        RETURNING id
    """)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute('UPDATE petmap.events SET remaining=0 WHERE id=$1', event)
        await conn.execute("""
            INSERT INTO petmap.reservations(id,event_id,member_id,request_key,status,created_at,expires_at)
            SELECT gen_random_uuid(),$1,id,gen_random_uuid(),'pending',now()-interval '15 minutes',now()
            FROM petmap.members
        """, event)
    async with running(b, relay) as task:
        await wait_for(task, pool, 'SELECT remaining=capacity FROM petmap.events WHERE id=$1', event)
        stats = await pool.fetchrow("""
            SELECT count(*) AS expired,
                   percentile_cont(.5) WITHIN GROUP (ORDER BY extract(epoch FROM updated_at-expires_at)) AS p50,
                   percentile_cont(.95) WITHIN GROUP (ORDER BY extract(epoch FROM updated_at-expires_at)) AS p95,
                   max(extract(epoch FROM updated_at-expires_at))::float8 AS maximum
            FROM petmap.reservations WHERE event_id=$1 AND status='expired'
        """, event)
        assert stats['expired'] == 1000 and await pool.fetchval('SELECT count(*) FROM petmap.outbox') == 1000
        print('1000 expired, 1000 seats restored, 1000 outbox records. Expiry lag (s)',
              {k:round(stats[k], 4) for k in ('p50','p95','maximum')})
        if expiry_only:
            return
        await wait_for(task, pool, 'SELECT count(*)=1000 FROM petmap.inbox')
    # Pause the consumer during intake so 202 responses cannot be mistaken for holds.
    event = await b.create_event('Async', 'Local', now, ends, 100)
    await b.inventory.publish(event, {'remaining':100, 'revision':1})
    concurrency = asyncio.Semaphore(100)

    async def submit(member):
        async with concurrency:
            try:
                return (await b.enqueue(event, member['id'], uuid4()))['status']
            except BookingError as exc:
                return exc.code

    results = Counter(await asyncio.gather(*(submit(m) for m in members)))
    print('1000 members, 100 concurrent service calls, 100 seats, intake', dict(results))
    assert results == {'queued':100, 'seats_in_flight':900}
    assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event) == 100
    async with running(b, relay) as task:
        await wait_for(task, pool, "SELECT NOT EXISTS(SELECT 1 FROM petmap.booking_requests WHERE status='queued')")
        assert await pool.fetchval("SELECT count(*) FROM petmap.booking_requests WHERE status='succeeded'") == 100
        assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event) == 0
        assert await pool.fetchval(
            "SELECT count(DISTINCT member_id) FROM petmap.reservations WHERE event_id=$1 AND status='pending'",
            event) == 100
        await wait_for(task, pool, 'SELECT count(*)=1100 FROM petmap.inbox')
        print('100 unique holds, remaining 0, 1100 notifications including expiry.')


async def main(expiry_only=False):
    db = Database(os.environ['PET_TEST_PLATFORM_URL'])
    cache = RedisCache.from_url(os.environ['PET_TEST_REDIS_URL'], 'bench:'+uuid4().hex)
    try:
        await exercise(db, cache, expiry_only=expiry_only)
    finally:
        await cache.aclose()
        await db.aclose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expiry-only', action='store_true', help='Run only the simultaneous expiry scenario')
    asyncio.run(main(parser.parse_args().expiry_only))
