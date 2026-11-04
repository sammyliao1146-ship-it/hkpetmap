import asyncio
import os
from uuid import uuid4

import pytest

from backend.app.cache.redis_cache import RedisCache


class StalledRedis:
    def __init__(self):self.attempts=0
    async def get(self,*args):await asyncio.sleep(5)
    async def set(self,*args,**kwargs):await asyncio.sleep(5)
    async def eval(self,*args):
        self.attempts+=1
        await asyncio.sleep(5)
    async def aclose(self):pass


def test_nearby_and_memory_cache_fall_back_before_the_response_deadline():
    async def run():
        cache=RedisCache(StalledRedis(),'latency')
        for key in ('nearby:v2:test','memory:session_test'):
            await asyncio.wait_for(cache.set_json(key,{'saved':True},60),.3)
            assert await asyncio.wait_for(cache.get_json(key),.3)=={'saved':True}
        await cache.aclose()
    asyncio.run(run())


def test_rate_limit_outage_is_bounded_and_does_not_retry_every_request():
    async def run():
        client=StalledRedis();cache=RedisCache(client,'latency')
        assert (await asyncio.wait_for(cache.admit('rate:test',60,60),.3)).count==1
        for expected in range(2,10):
            assert (await asyncio.wait_for(cache.admit('rate:test',60,60),.1)).count==expected
        assert client.attempts==1
        # After cooldown, a recovered server is tried rather than disabled forever.
        cache._rate_retry_at=0
        async def recovered(*args):return [1,10,0]
        client.eval=recovered
        assert (await cache.admit('rate:test',60,60)).count==10
        await cache.aclose()
    asyncio.run(run())


def test_required_snapshot_publication_is_not_silently_downgraded():
    async def run():
        cache=RedisCache(None)
        with pytest.raises(RuntimeError):
            await cache.publish_snapshot({},'v1',60,require_shared=True)
        await cache.aclose()
    asyncio.run(run())


def test_ui_http_answer_survives_stalled_redis_without_calling_a_model(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from pydantic import HttpUrl
    from main import app
    from test_pet_data import service
    from backend.app.config.settings import Settings
    from backend.app.config.container import Container
    svc,old_cache,client=service(tmp_path)
    cache=RedisCache(StalledRedis(),'http-latency');svc.cache=cache
    p=svc.snapshot.places[1];p.district='九龍城區';p.cuisines=['咖啡／輕食'];p.cuisine_source=HttpUrl('https://example.org/menu')
    c=Container(Settings(api_key='not-used',model='not-used',base_url='https://example.invalid',cors_origins=[]),cache,client,svc)
    async def reject_model(*args,**kwargs):raise AssertionError('Saved UI question called a model')
    monkeypatch.setattr('backend.app.routers.assistant.classify_intent',reject_model)
    app.state.container=c
    try:
        import time
        with TestClient(app) as api:
            started=time.perf_counter()
            response=api.post('/api/v1/assistant/chat',json={'message':'我想帶狗去九龍城飲咖啡，幫我搵有資料來源嘅餐廳。','language':'zh-Hant','session_id':'slow_redis_session'})
            assert time.perf_counter()-started<1
            assert response.status_code==200
            assert response.json()['model']=='saved-data' and response.json()['sources']
    finally:del app.state.container


@pytest.mark.skipif(not os.getenv('PET_TEST_REDIS_URL'),reason='Dedicated test Redis not supplied')
def test_real_redis_sliding_log_is_atomic_and_rejections_do_not_write():
    async def run():
        cache=RedisCache.from_url(os.environ['PET_TEST_REDIS_URL'],'sliding_'+uuid4().hex)
        key='rate:sliding:test'
        try:
            # Warm connections separately from the Lua contention measurement.
            await asyncio.gather(*(cache.client.ping() for _ in range(200)))
            results=await asyncio.gather(*(cache.admit(key,10,60) for _ in range(200)))
            assert sum(r.allowed for r in results)==60
            assert await cache.client.zcard(cache._key(key))==60
            before=await cache.client.pttl(cache._key(key))
            await asyncio.sleep(.02)
            rejected=await cache.admit(key,10,60)
            assert not rejected.allowed and rejected.retry_after>0
            assert await cache.client.zcard(cache._key(key))==60
            assert await cache.client.pttl(cache._key(key))<before
            assert not cache._warned
            # An expired event is removed, but a recent event survives rather
            # than resetting the whole window at a boundary.
            await cache.client.delete(cache._key(key))
            sec,micro=await cache.client.time()
            now=sec*1000+micro//1000
            await cache.client.zadd(cache._key(key),{'expired':now-11000,'recent':now-1000})
            result=await cache.admit(key,10,2)
            assert result.allowed and result.count==2
            assert await cache.client.zscore(cache._key(key),'expired') is None
            assert await cache.client.zscore(cache._key(key),'recent') is not None
            assert not (await cache.admit(key,10,2)).allowed
        finally:
            await cache.client.delete(cache._key(key))
            await cache.aclose()
    asyncio.run(run())
