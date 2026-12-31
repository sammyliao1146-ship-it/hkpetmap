"""Integration tests use only an explicitly supplied disposable database and Redis namespace."""
import asyncio
import os
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from backend.app.cache.redis_cache import RedisCache
from backend.app.platform.database import Database
from backend.app.platform.bookings import Bookings,BookingError
from backend.app.platform.delivery import Delivery,GROUP
from backend.app.routers.platform import router

DB = os.getenv('PET_TEST_PLATFORM_URL')
REDIS = os.getenv('PET_TEST_REDIS_URL')
pytestmark = pytest.mark.skipif(not (DB and REDIS),reason='Requires disposable PET_TEST_PLATFORM_URL and PET_TEST_REDIS_URL')


async def with_services(test):
    db = Database(DB)
    cache = RedisCache.from_url(REDIS,'test:'+uuid4().hex)
    try:
        await db.migrate()
        await db.migrate()
        bookings = Bookings(db,cache)
        await test(bookings,cache,await db.get())
    finally:
        await db.aclose()
        await cache.aclose()


async def create(b, n=1):
    now = datetime.now(timezone.utc)
    return await b.create_event('Workshop','Hong Kong',now-timedelta(minutes=1),now+timedelta(days=1),n)


def test_same_key_is_stable_and_member_isolation():
    async def check(b,cache,pool):
        event = await create(b)
        member, token = await b.db.issue_member()
        other, token2 = await b.db.issue_member()
        app = FastAPI()
        app.include_router(router)
        app.state.container = SimpleNamespace(platform_db=b.db, bookings=b, cache=cache)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            url=f'/bookings/events/{event}/reserve'
            h={'Authorization':'Bearer '+token,'Idempotency-Key':str(uuid4())}
            h2={'Authorization':'Bearer '+token2}
            assert (await client.post(url)).status_code==401
            assert (await client.post(url,headers=h2)).status_code==422
            first=await client.post(url,headers=h)
            assert first.status_code==200,first.text
            row=first.json()
            assert row['status']=='pending'
            assert (await client.post(url,headers=h)).json()==row
            assert (await client.post(url,headers={**h,'Idempotency-Key':str(uuid4())})).status_code==409
            assert (await client.post(f'/bookings/events/{await create(b)}/reserve',headers=h)).status_code==409
            path='/bookings/reservations/'+row['id']
            assert (await client.post(path+'/confirm',headers=h2)).status_code==404
            assert (await client.get('/bookings/me',headers=h2)).json()['items']==[]
            for action,expected in [('confirm','confirmed'),('confirm','confirmed'),
                                    ('cancel','cancelled'),('cancel','cancelled')]:
                assert (await client.post(path+'/'+action,headers=h)).json()['status']==expected
            assert (await client.post(url,headers=h)).json()['status']=='cancelled'
            assert (await client.post(path+'/confirm',headers=h)).status_code==409
            retry=await client.post(url,headers={**h,'Idempotency-Key':str(uuid4())})
            assert retry.json()['id']!=row['id']
            await pool.execute('UPDATE petmap.members SET revoked_at=now() WHERE id=$1',member)
            assert (await client.get('/bookings/me',headers=h)).status_code==401
    asyncio.run(with_services(check))


def test_expiry_cancellation_conflict_and_redis_outage():
    async def check(b,cache,pool):
        event = await create(b)
        member,_ = await b.db.issue_member()
        row = await b.reserve(event,member,uuid4())
        old = await pool.fetchrow('SELECT * FROM petmap.events WHERE id=$1',event)
        await pool.execute("UPDATE petmap.reservations SET expires_at=now()-interval '1 second' WHERE id=$1",row['id'])
        results = await asyncio.gather(b.expire_due(),b.transition(row['id'],member,'confirm'),
                                        b.transition(row['id'],member,'cancel'),return_exceptions=True)
        assert all(isinstance(r,(BookingError,dict,int)) for r in results)
        assert await pool.fetchval('SELECT status FROM petmap.reservations WHERE id=$1',row['id'])=='expired'
        assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1',event)==1
        assert await pool.fetchval('SELECT count(*) FROM petmap.outbox WHERE reservation_id=$1',row['id'])==2
        await b.inventory.publish(event,old)
        assert int(await cache.client.hget(b.inventory.keys(event)[0],'remaining'))==1
        offline=Bookings(b.db,RedisCache(None))
        users=await asyncio.gather(*(b.db.issue_member() for _ in range(20)))
        results=await asyncio.gather(*(offline.reserve(event,u,uuid4()) for u,_ in users),return_exceptions=True)
        assert sum(isinstance(r,dict) for r in results)==1
        assert all(isinstance(r,(BookingError,dict)) for r in results)
        assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1',event)==0
    asyncio.run(with_services(check))


def test_relay_recovery_duplicate_redelivery_and_dead_letters(monkeypatch):
    async def check(b,cache,pool):
        event=await create(b)
        member,_=await b.db.issue_member()
        row=await b.reserve(event,member,uuid4())
        uid=await pool.fetchval('SELECT id FROM petmap.outbox WHERE reservation_id=$1',row['id'])
        relay=Delivery(b.db,cache)
        async def attempt(message):
            return await pool.fetchval('SELECT delivery_id FROM petmap.outbox WHERE id=$1', message)

        await relay.ensure_group()
        assert await relay.publish()>0
        first = await attempt(uid)
        assert first
        # Simulate a lost stream after XADD. Redelivery preserves the token.
        await cache.client.delete(relay.stream)
        await pool.execute("UPDATE petmap.outbox SET due_at=now() WHERE id=$1",uid)
        assert await relay.publish()>0
        assert await attempt(uid) == first
        # Consume must recover the group itself and start from existing entries.
        assert await relay.consume() > 0
        msg = {'id':str(uid), 'delivery_id':str(first)}
        await cache.client.xadd(relay.stream,msg)
        await cache.client.xreadgroup(GROUP,'crashed',{relay.stream:'>'},count=100)
        await cache.client.xadd(relay.stream,msg)
        other=Delivery(b.db,cache)
        assert await other.consume(idle_ms=0)>=2
        assert await relay.deliver(uid, first) == 'stale'
        assert await pool.fetchval('SELECT count(*) FROM petmap.inbox WHERE message_id=$1',uid)==1
        assert await cache.client.xlen(relay.stream)==0
        await b.transition(row['id'],member,'cancel')
        bad=await pool.fetchval("SELECT id FROM petmap.outbox WHERE reservation_id=$1 AND status='cancelled'",row['id'])
        # The relay from the previous schema only sent an event ID. It cannot
        # deliver by borrowing the token of a subsequent attempt.
        await pool.execute("UPDATE petmap.outbox SET due_at=now()+interval '45 seconds' WHERE id=$1",bad)
        await cache.client.xadd(relay.stream,{'id': str(bad)})
        await relay.consume()
        assert await attempt(bad) is None
        original = relay._write_inbox
        calls = []

        async def fail_after_write(conn, outbox):
            elapsed = await original(conn, outbox)
            if outbox['id'] == bad:
                calls.append(outbox['delivery_id'])
                raise RuntimeError('rollback the savepoint')
            return elapsed

        with monkeypatch.context() as patch:
            patch.setattr(relay, '_write_inbox', fail_after_write)
            for number in range(1, 6):
                if number > 1:
                    await pool.execute('UPDATE petmap.outbox SET due_at=now() WHERE id=$1',bad)
                assert await relay.publish() > 0
                token = await attempt(bad)
                assert token and token not in calls
                msg = {'id':str(bad), 'delivery_id':str(token)}
                await cache.client.xadd(relay.stream, msg)
                if number == 1:
                    # Crash after recording failure, before the Stream ACK.
                    await cache.client.xreadgroup(GROUP,'crashed',{relay.stream:'>'},count=1)
                    assert await relay.deliver(bad, token) == 'retry'
                assert await relay.consume(idle_ms=0) >= 2
                assert len(calls) == number
                state = await pool.fetchrow('SELECT * FROM petmap.outbox WHERE id=$1',bad)
                assert state['failures'] == number and state['delivery_id'] is None
                assert (state['dead_at'] is not None) == (number == 5)
                assert state['delivered_at'] is None
                assert not await pool.fetchval('SELECT 1 FROM petmap.inbox WHERE message_id=$1',bad)
                await cache.client.xadd(relay.stream, {'id':str(bad)})
                await cache.client.xadd(relay.stream, msg)
                await relay.consume()
                assert await pool.fetchrow('SELECT * FROM petmap.outbox WHERE id=$1',bad) == state
        assert await relay.deliver(bad, token) == 'stale'
        assert await relay.replay(bad)==bad
        assert await relay.publish()>0
        assert await attempt(bad) not in calls
        assert await relay.deliver(bad, token) == 'stale'
        assert await relay.consume()>0
        assert await pool.fetchval('SELECT count(*) FROM petmap.inbox WHERE member_id=$1',member)==2
    asyncio.run(with_services(check))


def test_partial_unique_index_and_rollback(monkeypatch):
    async def check(b,cache,pool):
        event=await create(b,20)
        member,_=await b.db.issue_member()
        async def fail(*args):
            raise RuntimeError('outbox unavailable')
        with monkeypatch.context() as patch:
            patch.setattr('backend.app.platform.bookings._record',fail)
            with pytest.raises(RuntimeError):
                await b.reserve(event,member,uuid4())
        assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1',event)==20
        assert await cache.client.zcard(b.inventory.keys(event)[1])==0
        results=await asyncio.gather(*(b.reserve(event,member,uuid4()) for _ in range(15)),return_exceptions=True)
        assert sum(isinstance(r,dict) for r in results)==1
        assert all(isinstance(r,(BookingError,dict)) for r in results)
        assert await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1',event)==19
    asyncio.run(with_services(check))


def test_another_instance_wakes_on_snapshot_commit():
    from backend.app.config.lifespan import watch_publications
    async def check(b,cache,pool):
        peer=RedisCache.from_url(REDIS,cache.prefix)
        wake=asyncio.Event()
        task=asyncio.create_task(watch_publications(peer,wake))
        try:
            await asyncio.wait_for(wake.wait(),2)
            wake.clear()
            await cache.publish_snapshot({'places':[]},'revision-2',60,require_shared=True)
            await asyncio.wait_for(wake.wait(),2)
            assert await peer.get_bytes('snapshot:revision')==b'revision-2'
            assert await peer.get_json('snapshot:v1')=={'places':[]}
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            await peer.aclose()
    asyncio.run(with_services(check))


def test_worker_metrics_use_queued_states_and_real_pending_list(monkeypatch):
    from backend.app.observability import worker

    async def check(b, cache, pool):
        relay = Delivery(b.db, cache)
        await relay.ensure_group()
        await cache.client.xadd(relay.stream, {'id': str(uuid4())})
        await cache.client.xreadgroup(GROUP, 'one', {relay.stream: '>'}, count=1)
        await cache.client.xadd(relay.stream, {'id': str(uuid4())})  # unread, not in the PEL
        points = {}

        def capture(name, value, **labels):
            points[name, labels.get('queue', labels.get('state'))] = value

        monkeypatch.setattr(worker, 'gauge', capture)
        event = await create(b, 2)
        member, _ = await b.db.issue_member()
        # Roll back test-only skew. The sampler must see all changes in one snapshot.
        async with pool.acquire() as conn:
            transaction = conn.transaction()
            await transaction.start()
            try:
                snapshot = SimpleNamespace(fetchrow=conn.fetchrow, get_size=pool.get_size,
                                           get_idle_size=pool.get_idle_size)

                async def get():
                    return snapshot

                subject = SimpleNamespace(db=SimpleNamespace(get=get))
                await worker.sample(subject, relay)
                baseline = points.copy()
                booking = await conn.fetchval("""
                    INSERT INTO petmap.reservations(id,event_id,member_id,request_key,status,expires_at)
                    VALUES($1,$2,$3,$4,'pending',now()-interval '25 seconds') RETURNING id
                """, uuid4(), event, member, uuid4())
                await conn.execute("""
                    INSERT INTO petmap.booking_requests
                        (id,event_id,member_id,request_key,created_at,due_at,deadline)
                    VALUES($1,$2,$3,$4,now()-interval '15 seconds',now()+interval '3 seconds',
                        now()+interval '15 seconds')
                """, uuid4(), event, member, uuid4())
                await conn.execute("""
                    INSERT INTO petmap.outbox(id,reservation_id,status,created_at,dead_at)
                    VALUES($1,$2,'pending',now()-interval '40 seconds',NULL),
                          ($3,$2,'cancelled',now()-interval '42 seconds',now())
                """, uuid4(), booking, uuid4())
                await worker.sample(subject, relay)
                for name in ('expiry', 'outbox', 'bookings', 'dead'):
                    key = 'queue_depth', name
                    assert points[key] == baseline[key] + 1
                assert points['queue_oldest_seconds', 'outbox'] >= 40
                assert points['queue_oldest_seconds', 'expiry'] >= 25
                assert points['queue_oldest_seconds', 'bookings'] >= 15
                assert points['queue_depth', 'stream_pending'] == 1
                key = 'inventory_mismatch', None
                assert points[key] == baseline[key] + 1  # pending seat without debit
                await conn.execute('UPDATE petmap.events SET remaining=1 WHERE id=$1', event)
                await worker.sample(subject, relay)
                assert points[key] == baseline[key]
            finally:
                await transaction.rollback()

    asyncio.run(with_services(check))
