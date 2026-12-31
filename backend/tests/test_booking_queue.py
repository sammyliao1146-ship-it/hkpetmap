"""Requires the same isolated PostgreSQL and Redis instances as test_platform_live."""
import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from backend.app.cache.redis_cache import RedisCache
from backend.app.platform.bookings import BookingError, Bookings
from backend.app.routers.platform import router
from test_platform_live import DB, REDIS, create, with_services

pytestmark = pytest.mark.skipif(not (DB and REDIS), reason='Requires disposable booking stores')


def test_expire_batch_skips_locked_rows_and_reconciles_each_event():
    async def run(b, cache, pool):
        events = [await create(b, 5) for _ in range(2)]
        holds = []
        for event in events:
            for _ in range(5):
                member, _ = await b.db.issue_member()
                holds.append((await b.reserve(event, member, uuid4()), member))
        ids = [r['id'] for r, _ in holds]
        await pool.execute("""
            UPDATE petmap.reservations SET expires_at=now()-interval '1 second'
            WHERE id=ANY($1::uuid[])
        """, ids)
        async with pool.acquire() as conn, conn.transaction():
            await conn.fetchval(
                'SELECT id FROM petmap.reservations WHERE id=$1 FOR UPDATE', ids[0])
            assert await b.expire_due(limit=3) == 3
            assert sum(await asyncio.gather(b.expire_due(), b.expire_due())) == 6
            assert await conn.fetchval(
                'SELECT status FROM petmap.reservations WHERE id=$1', ids[0]) == 'pending'
        # Concurrent cancellation, confirmation and expiry can credit the seat once.
        await asyncio.gather(b.expire_due(), b.transition(ids[0], holds[0][1], 'cancel'),
                             b.transition(ids[0], holds[0][1], 'confirm'), return_exceptions=True)
        assert await pool.fetchval("""
            SELECT count(*) FROM petmap.outbox
            WHERE reservation_id=ANY($1::uuid[]) AND status='expired'
        """, ids) == 10
        for event in events:
            balance = await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event)
            assert balance == 5
            assert int(await cache.client.hget(b.inventory.keys(event)[0], 'remaining')) == balance
    asyncio.run(with_services(run))


def test_async_receipt_is_member_scoped_and_idempotent_across_workers():
    async def run(b, cache, pool):
        event = await create(b)
        member, token = await b.db.issue_member()
        _, other = await b.db.issue_member()
        app = FastAPI()
        app.include_router(router)
        settings = SimpleNamespace(async_bookings_enabled=False)
        app.state.container = SimpleNamespace(platform_db=b.db, bookings=b, cache=cache, settings=settings)
        url = f'/bookings/events/{event}/reserve-async'
        key = uuid4()
        auth = {'Authorization':'Bearer '+token, 'Idempotency-Key':str(key)}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as api:
            assert (await api.post(url, headers=auth)).status_code == 503
            settings.async_bookings_enabled = True
            assert (await api.get('/bookings/events')).json()['async_enabled']
            assert (await api.post(url)).status_code == 401
            first = await api.post(url, headers=auth)
            assert first.status_code == 202, first.text
            receipt = first.json()
            assert receipt['status'] == 'queued' and receipt['reservation_id'] is None
            assert (await api.get('/bookings/me', headers=auth)).json()['queued'] == [
                {'event_id':str(event), 'request_id':receipt['request_id']}]
            other_user = await api.get('/bookings/me', headers={'Authorization':'Bearer '+other})
            assert other_user.json()['queued'] == []
            assert (await api.post(url, headers=auth)).json() == receipt
            assert (await api.post(url.replace(str(event), str(await create(b))),
                                   headers=auth)).status_code == 409
            with pytest.raises(BookingError, match='already_queued'):
                await b.reserve(event, member, key)
            assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event) == 1
            with pytest.raises(BookingError, match='seats_in_flight'):
                await b.enqueue(event, (await b.db.issue_member())[0], uuid4())
            status_url = '/bookings/requests/' + receipt['request_id']
            assert (await api.get(status_url, headers={'Authorization':'Bearer '+other})).status_code == 404
            assert sum(await asyncio.gather(b.process_queue(), b.process_queue())) == 1
            result = (await api.get(status_url, headers=auth)).json()
            assert result['status'] == 'succeeded'
            account = (await api.get('/bookings/me', headers=auth)).json()
            assert account['queued'] == [] and account['items'][0]['id'] == result['reservation_id']
            assert (await api.post(url, headers=auth)).json() == result
            settings.async_bookings_enabled = False
            assert (await api.get(status_url, headers=auth)).json() == result
            assert (await b.reserve(event, member, key))['id'] == UUID(result['reservation_id'])
            assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event) == 0
            assert await cache.client.zcard(b.inventory.keys(event)[1]) == 0
    asyncio.run(with_services(run))


def test_queued_allocation_survives_crash_and_redis_loss(monkeypatch):
    async def run(b, cache, pool):
        event = await create(b)
        member, _ = await b.db.issue_member()
        key = uuid4()
        receipt = await b.enqueue(event, member, key)
        async def crash(*args):
            raise asyncio.CancelledError()
        with monkeypatch.context() as patch:
            patch.setattr('backend.app.platform.bookings._record', crash)
            with pytest.raises(asyncio.CancelledError):
                await b.process_queue()
        assert (await b.request_status(receipt['request_id'], member))['status'] == 'queued'
        assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event) == 1
        await cache.client.delete(*b.inventory.keys(event))
        offline = Bookings(b.db, RedisCache(None))
        assert await offline.enqueue(event, member, key) == receipt
        with pytest.raises(BookingError, match='booking_queue_unavailable'):
            await offline.enqueue(event, (await b.db.issue_member())[0], uuid4())
        assert await offline.process_queue() == 1
        assert await b.process_queue() == 0
        result = await b.request_status(receipt['request_id'], member)
        assert result['status'] == 'succeeded'
        assert await pool.fetchval("""
            SELECT count(*) FROM petmap.outbox WHERE reservation_id=$1 AND status='pending'
        """, result['reservation_id']) == 1
        assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event) == 0
    asyncio.run(with_services(run))


def test_failed_and_expired_jobs_compensate_without_inventory_drift(monkeypatch):
    async def run(b, cache, pool):
        event = await create(b)
        member, _ = await b.db.issue_member()
        async def fail(*args):
            raise RuntimeError('outbox unavailable')
        job = await b.enqueue(event, member, uuid4())
        with monkeypatch.context() as patch:
            patch.setattr('backend.app.platform.bookings._record', fail)
            for _ in range(5):
                await pool.execute(
                    'UPDATE petmap.booking_requests SET due_at=now() WHERE id=$1', job['request_id'])
                assert await b.process_queue(limit=1) == 1
                assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1', event) == 1
        failed = await b.request_status(job['request_id'], member)
        assert failed['status'] == 'failed' and failed['error'] == 'processing_failed'
        assert await cache.client.zcard(b.inventory.keys(event)[1]) == 0
        key = uuid4()
        late = await b.enqueue(event, member, key)
        await pool.execute('UPDATE petmap.booking_requests SET deadline=now() WHERE id=$1', late['request_id'])
        assert await b.process_queue() == 1
        assert (await b.enqueue(event, member, key))['error'] == 'queue_timeout'
        assert await pool.fetchval('SELECT count(*) FROM petmap.reservations WHERE event_id=$1', event) == 0
        assert await cache.client.zcard(b.inventory.keys(event)[1]) == 0
        assert (await b.reserve(event, member, uuid4()))['status'] == 'pending'
    asyncio.run(with_services(run))
