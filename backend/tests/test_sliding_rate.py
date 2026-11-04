import asyncio
from types import SimpleNamespace as NS

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.app.cache.redis_cache import MemoryCache, RedisCache
from backend.app.config.middleware import register_middleware
from backend.app.config.settings import Settings


def test_memory_slides_and_reject_does_not_change_storage(monkeypatch):
    clock=[100.0]
    monkeypatch.setattr('backend.app.cache.redis_cache.time.monotonic',lambda:clock[0])
    async def run():
        cache=MemoryCache()
        assert (await cache.admit('rate',60,2)).allowed
        clock[0]=159
        assert (await cache.admit('rate',60,2)).allowed
        saved=cache._data['rate']
        assert not (await cache.admit('rate',60,2)).allowed
        assert cache._data['rate']==saved
        clock[0]=160
        assert (await cache.admit('rate',60,2)).allowed
        assert not (await cache.admit('rate',60,2)).allowed
        clock[0]=219
        assert (await cache.admit('rate',60,2)).allowed
        await cache.aclose()
    asyncio.run(run())


def test_trusted_ip_shared_across_endpoints_and_forwarded_spoof_ignored():
    secret='trusted-origin-test-secret-'*3
    app=FastAPI()
    register_middleware(app,Settings(api_key='',model='',base_url='',cors_origins=[],
        origin_shared_secret=secret,chat_rate_limit=1,chat_rate_hard_limit=2),'/api/v1')
    app.state.container=NS(cache=RedisCache(None))
    @app.post('/api/v1/{path:path}')
    async def endpoint(path:str,request:Request):
        return {'degraded':request.state.rate_limited}
    auth={'x-hkpetmap-origin-token':secret,'x-hkpetmap-client-ip':'203.0.113.1'}
    with TestClient(app) as client:
        first=client.post('/api/v1/assistant/chat',headers=auth)
        assert first.json()=={'degraded':False}
        assert first.headers['X-RateLimit-Remaining']=='1'
        assert client.post('/api/v1/assistant/chat/stream',headers=auth).json()=={'degraded':True}
        denied=client.post('/api/v1/plans',headers={**auth,'X-Forwarded-For':'198.51.100.8','CF-Connecting-IP':'198.51.100.8'})
        assert denied.status_code==429 and int(denied.headers['Retry-After'])>0
        assert client.post('/api/v1/plans',headers={**auth,'x-hkpetmap-client-ip':'::ffff:203.0.113.1'}).status_code==429
        assert client.post('/api/v1/plans',headers={**auth,'x-hkpetmap-client-ip':'203.0.113.2'}).status_code==200
        assert client.post('/api/v1/plans',headers={'x-hkpetmap-origin-token':secret}).status_code==400
        assert client.post('/api/v1/plans',headers={'x-hkpetmap-client-ip':'203.0.113.3'}).status_code==403


def test_local_development_does_not_trust_forwarded_identity():
    app=FastAPI()
    register_middleware(app,Settings(api_key='',model='',base_url='',cors_origins=[],
        chat_rate_limit=1,chat_rate_hard_limit=1),'/api/v1')
    app.state.container=NS(cache=RedisCache(None))
    @app.post('/api/v1/plans')
    async def endpoint():return {'ok':True}
    with TestClient(app) as client:
        assert client.post('/api/v1/plans',headers={'x-hkpetmap-client-ip':'203.0.113.1'}).status_code==200
        assert client.post('/api/v1/plans',headers={'x-hkpetmap-client-ip':'203.0.113.2'}).status_code==429
