"""Local correctness/load experiment. Requires an empty disposable database, never a live API."""
import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import secrets
import socket
from types import SimpleNamespace
import httpx
import uvicorn
from collections import Counter
from datetime import datetime,timezone,timedelta
import hashlib
import os
from time import perf_counter
from uuid import uuid4

from backend.app.cache.redis_cache import RedisCache
from backend.app.platform.bookings import Bookings, BookingError
from backend.app.platform.database import Database
from backend.app.platform.delivery import Delivery


@asynccontextmanager
async def loopback(b, cache, enabled, shared):
    if not enabled:
        yield None
        return
    from backend.app.config.factory import create_app
    from backend.app.config.settings import Settings
    from backend.app.routers.platform import router

    settings = Settings(api_key='',model='',base_url='',cors_origins=[])
    app = create_app([router],settings)
    app.state.container = SimpleNamespace(platform_db=b.db, bookings=b, cache=cache)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app,log_level='warning',access_log=False,lifespan='off'))
        job = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if job.done():
                        raise RuntimeError('Test server startup failed')
                    await asyncio.sleep(.01)
            async with AsyncExitStack() as stack:
                clients = asyncio.Queue()
                connections = 100 if shared else 1
                for _ in range(100 // connections):
                    client = httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}',trust_env=False,
                                               limits=httpx.Limits(max_connections=connections,
                                                                   max_keepalive_connections=connections),timeout=15)
                    await stack.enter_async_context(client)
                    for _ in range(connections):
                        clients.put_nowait(client)
                yield clients
        finally:
            server.should_exit = True
            await job


async def run(http=False,shared=False):
    db = Database(os.environ['PET_TEST_PLATFORM_URL'])
    cache = RedisCache.from_url(os.environ['PET_TEST_REDIS_URL'],'bench:'+uuid4().hex)
    try:
        await db.migrate()
        pool = await db.get()
        if await pool.fetchval('SELECT EXISTS(SELECT 1 FROM petmap.outbox)'):
            raise SystemExit('Use a separate empty test database for each benchmark.')
        b = Bookings(db,cache)
        now = datetime.now(timezone.utc)
        event = await b.create_event('Load test','Sandbox',now,now+timedelta(hours=1),100)
        members = {uuid4():secrets.token_urlsafe(32) for _ in range(1000)}
        await pool.executemany('INSERT INTO petmap.members(id,token_hash) VALUES($1,$2)',
                               [(m,hashlib.sha256(token.encode()).digest()) for m,token in members.items()])
        await b.inventory.publish(event,{'remaining':100,'revision':1})
        sem = asyncio.Semaphore(100)
        elapsed,accepted = [],[]
        async def submit(m):
            async with sem:
                client = clients.get_nowait() if clients else None
                start = perf_counter()
                try:
                    if client:
                        response = await client.post(f'/api/v1/bookings/events/{event}/reserve',
                            headers={'Authorization':'Bearer '+members[m], 'Idempotency-Key':str(uuid4())})
                        if response.status_code in (409,429):
                            return response.json()['detail']
                        response.raise_for_status()
                        assert response.json()['status']=='pending'
                    else:
                        await b.reserve(event,m,uuid4())
                    accepted.append((perf_counter()-start)*1000)
                    return 'reserved'
                except BookingError as exc:
                    return exc.code
                finally:
                    if client:
                        clients.put_nowait(client)
                    elapsed.append((perf_counter()-start)*1000)
        async with loopback(b,cache,http,shared) as clients:
            started = perf_counter()
            result = Counter(await asyncio.gather(*(submit(m) for m in members)))
            duration = perf_counter()-started
        print('1000 unique members, 100 concurrent booking calls, 100 seats,',
              'local authenticated HTTP' if http else 'service calls')
        print('outcomes',dict(result),'seconds',round(duration,3),'p95_ms_all',round(sorted(elapsed)[949],2))
        remaining = await pool.fetchval('SELECT remaining FROM petmap.events WHERE id=$1',event)
        active = await pool.fetchval("SELECT count(DISTINCT member_id) FROM petmap.reservations WHERE event_id=$1",event)
        assert remaining==0 and result['reserved']==active==100, (remaining,result,active)
        print('remaining',remaining,'unique reservations',active,'p95_ms_reserved',round(sorted(accepted)[94],2))
        worker = Delivery(db,cache)
        await worker.ensure_group()
        await worker.publish()
        await worker.consume()
        n = await pool.fetchval('SELECT count(*) FROM petmap.inbox')
        assert n==100,n
        print('notifications delivered',n)
    finally:
        await cache.aclose()
        await db.aclose()


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--http',action='store_true',help='Exercise local HTTP and member auth')
    parser.add_argument('--shared-client',action='store_true',help='Send HTTP via one shared 100-connection pool')
    args = parser.parse_args()
    asyncio.run(run(args.http or args.shared_client,args.shared_client))
