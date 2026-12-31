import asyncio
import os
from types import SimpleNamespace as NS
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from openai import AsyncOpenAI
from prometheus_client import generate_latest

from backend.app.cache.redis_cache import RedisCache
from backend.app.config.factory import create_app
from backend.app.config.llm_gate import LLMGate
from backend.app.config.llm_guard import GuardedHTTPClient, ModelGuard, model_slot, provider_http
from backend.app.config.settings import Settings
from backend.app.observability.metrics import REGISTRY
from backend.app.routers import plans, assistant

BASE = 'https://model.invalid/v1'
REQUEST = NS(state=NS(llm_identity='test'))
LIVE = pytest.mark.skipif(not os.getenv('PET_TEST_REDIS_URL'), reason='Dedicated test Redis not supplied')


def fixture(cache=None, **kwargs):
    s = Settings(api_key='test', model='test', base_url=BASE, cors_origins=[], **kwargs)
    return NS(settings=s, llm_guard=ModelGuard(cache or RedisCache(None), s), llm_gate=LLMGate(1, 1, .02))


def test_circuit_sdk_wrapping_and_single_recovery_probe():
    async def run():
        c = fixture(llm_failure_threshold=2)
        responses = [503, 503, 200]
        seen = []
        started, resume = asyncio.Event(), asyncio.Event()

        async def serve(request):
            seen.append(request.url.host)
            if len(seen) == 3:
                started.set()
                await resume.wait()
            return provider_http.Response(responses.pop(0), json={'id':'demo','usage':{'input_tokens':12,'output_tokens':3}})

        async with GuardedHTTPClient(transport=provider_http.MockTransport(serve)) as http:
            for _ in range(2):
                async with model_slot(c, REQUEST):
                    assert (await http.post(BASE, json={})).status_code == 503
            sdk = AsyncOpenAI(api_key='test', base_url=BASE, http_client=http, max_retries=0)
            with pytest.raises(HTTPException) as blocked:
                async with model_slot(c, REQUEST):
                    await sdk.responses.create(model='test', input='hello')
            assert blocked.value.status_code == 503 and int(blocked.value.headers['Retry-After']) > 0
            assert len(seen) == 2
            circuit = c.llm_guard.circuit('model.invalid')
            circuit.until = 1
            async with model_slot(c, REQUEST):
                task = asyncio.create_task(http.post(BASE, json={}))
                await asyncio.wait_for(started.wait(), 1)
                with pytest.raises(HTTPException):
                    await http.post(BASE, json={})
                resume.set()
                assert (await task).status_code == 200
            assert len(seen) == 3 and not circuit.until and not circuit.probing
            assert c.llm_guard.quota.local == {}
    asyncio.run(run())


def test_breaker_ignores_late_success_and_cancelled_probe():
    b = fixture(llm_failure_threshold=1).llm_guard.circuit('a')
    old = b.enter()
    b.finish(b.enter(), True)
    b.finish(old, False)
    assert b.until
    b.until = 1
    b.finish(b.enter(), None)
    assert not b.probing
    b.finish(b.enter(), False)
    assert not b.until


def test_local_fairness_cancellation_and_quota_store_outage():
    async def run():
        c = fixture(llm_per_ip=1)
        ready = asyncio.Event()

        async def occupy():
            async with model_slot(c, REQUEST):
                ready.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(occupy())
        await asyncio.wait_for(ready.wait(), 1)
        with pytest.raises(HTTPException) as blocked:
            async with model_slot(c, REQUEST):
                pytest.fail('entered busy slot')
        assert blocked.value.status_code == 429
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert c.llm_guard.quota.local == {}
        async with model_slot(c, REQUEST) as full:
            assert full
        strict = fixture(llm_rpm=5)
        with pytest.raises(HTTPException) as offline:
            async with model_slot(strict, REQUEST):
                pytest.fail('bypassed configured global budgets')
        assert offline.value.status_code == 503 and strict.llm_guard.quota.local == {}
    asyncio.run(run())


def test_both_plan_and_chat_reject_before_work_when_ip_busy():
    async def run():
        c = fixture(llm_per_ip=1)
        async with model_slot(c, REQUEST):
            with patch.object(plans, 'create_plan') as create, patch.object(assistant, '_chat') as chat:
                for call in (plans.plan(None, REQUEST, c),
                             assistant._model_turn(NS(language='en'), REQUEST, c, [], None)):
                    with pytest.raises(HTTPException) as busy:
                        await call
                    assert busy.value.status_code == 429
                create.assert_not_awaited()
                chat.assert_not_awaited()
    asyncio.run(run())


def test_http_metrics_use_templates_and_never_user_input():
    async def run():
        app = create_app([], fixture().settings)
        private = uuid4().hex

        @app.get('/demo/{secret}')
        async def demo(secret: str):
            return {'ok':True}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            assert (await client.get('/demo/' + private)).status_code == 200
            assert (await client.get('/absent/' + private)).status_code == 404
        output = generate_latest(REGISTRY).decode()
        assert 'hkpet_http_requests_total{route="/demo/{secret}",status="200"}' in output
        assert private not in output
    asyncio.run(run())


@LIVE
def test_shared_ip_lease_crash_expiry_and_cancellation():
    async def run():
        cache = RedisCache.from_url(os.environ['PET_TEST_REDIS_URL'], uuid4().hex)
        a, b = [fixture(cache, llm_per_ip=1).llm_guard.quota for _ in range(2)]
        key = cache._key('llm:active:v1:ip')
        try:
            async with a.lease('ip'):
                with pytest.raises(HTTPException) as full:
                    async with b.lease('ip'):
                        pytest.fail('cross-instance bypass')
                assert full.value.status_code == 429
                async with b.lease('other'):
                    assert 0 < await cache.client.pttl(key) <= 125000
            assert not await cache.client.exists(key)
            await cache.client.zadd(key, {'crashed':1})
            with pytest.raises(asyncio.CancelledError):
                async with b.lease('ip'):
                    assert await cache.client.zcard(key) == 1
                    raise asyncio.CancelledError()
            assert not await cache.client.exists(key)
        finally:
            await cache.aclose()
    asyncio.run(run())


@LIVE
def test_global_buckets_reconcile_actual_tokens_and_charge_every_call():
    async def run():
        cache = RedisCache.from_url(os.environ['PET_TEST_REDIS_URL'], uuid4().hex)
        a, b = [fixture(cache, llm_rpm=2, llm_tpm=100, llm_output_reserve=60) for _ in range(2)]
        key = cache._key('llm:budget:v1')
        calls = []

        def respond(request):
            calls.append(request.url.host)
            return provider_http.Response(200, json={'usage':{'input_tokens':20,'output_tokens':10,'total_tokens':30}})

        try:
            async with GuardedHTTPClient(transport=provider_http.MockTransport(respond)) as http:
                async with model_slot(a, REQUEST):
                    await http.post(BASE, json={})
                    # Rejected TPM must not consume the last RPM.
                    with pytest.raises(HTTPException) as tpm:
                        await b.llm_guard.quota.charge(90)
                    assert tpm.value.status_code == 429
                    await http.post(BASE, json={})
                assert 39 <= float(await cache.client.hget(key, 'tokens')) < 43
                with pytest.raises(HTTPException) as rpm:
                    async with model_slot(b, REQUEST):
                        await http.post(BASE, json={'max_output_tokens':1})
                assert rpm.value.status_code == 429 and len(calls) == 2
                assert int(rpm.value.headers['Retry-After']) > 0
                await cache.client.hincrby(key, 'ts', -60000)
                await b.llm_guard.quota.charge(100)
                await b.llm_guard.quota.charge(40, settle=True)
                assert float(await cache.client.hget(key, 'tokens')) < -35
                with pytest.raises(HTTPException):
                    await a.llm_guard.quota.charge(1)
        finally:
            await cache.aclose()
    asyncio.run(run())


@LIVE
def test_atomic_rpm_under_burst():
    async def run():
        cache = RedisCache.from_url(os.environ['PET_TEST_REDIS_URL'], uuid4().hex)
        quotas = [fixture(cache, llm_rpm=10).llm_guard.quota for _ in range(3)]
        try:
            results = await asyncio.gather(*(quotas[n % 3].charge(1) for n in range(50)),
                                           return_exceptions=True)
            assert results.count(None) == 10
            assert sum(isinstance(x, HTTPException) and x.status_code == 429 for x in results) == 40
        finally:
            await cache.aclose()
    asyncio.run(run())


def test_provider_deadline_trips_circuit_and_planner_keeps_verified_stops():
    from unittest.mock import AsyncMock
    from backend.app.models.plan import PlanRequest
    from backend.app.services.outing_plan import create_plan
    from test_outing_plan import place

    async def run():
        c = fixture(llm_failure_threshold=1, llm_call_timeout_seconds=.02)
        rows = [place('pet_parks:18', 'pet_parks'), place('sushi', 'restaurants', cuisines=['日式'])]
        c.pets = NS(places=lambda:{'items':rows}, activities=lambda:{'items':[]})
        c.parking = NS(list=AsyncMock(return_value={'status':'ready','items':[place('p','parking')]}))
        payload = PlanRequest(date='2026-10-26', region='hong_kong_island',
                              destination_id='central-waterfront', interests=['park'], cuisine='japanese')
        calls = []

        async def delay(request):
            calls.append(request.url.host)
            await asyncio.Event().wait()

        async with GuardedHTTPClient(transport=provider_http.MockTransport(delay)) as http:
            async def select(*args):
                await http.post(BASE, json={})
                pytest.fail('Request should have timed out or been refused')

            for _ in range(2):
                async with model_slot(c, REQUEST):
                    result = await asyncio.wait_for(create_plan(c, payload, select), 1)
                assert result['degraded'] and result['model'] == 'saved-plan-fallback'
                assert result['parking_groups'] and result['warnings']
            assert calls == ['model.invalid']
    asyncio.run(run())


def test_upstream_stream_body_owns_deadline_probe_and_close():
    class Stream(provider_http.AsyncByteStream):
        def __init__(self, mode):
            self.mode, self.closed = mode, False

        async def __aiter__(self):
            yield b'data: start\n\n'
            if self.mode == 'stall':
                await asyncio.Event().wait()
            if self.mode == 'error':
                raise provider_http.ReadTimeout('stream stopped')
            yield b'data: [DONE]\n\n'

        async def aclose(self):
            self.closed = True

    async def run():
        c = fixture(llm_failure_threshold=1, llm_call_timeout_seconds=.04)
        circuit = c.llm_guard.circuit('model.invalid')
        streams = []

        def respond(request):
            streams.append(Stream(request.url.path.split('/')[-1]))
            return provider_http.Response(200, stream=streams[-1], headers={'content-type':'text/event-stream'})

        async with GuardedHTTPClient(transport=provider_http.MockTransport(respond)) as client:
            async with model_slot(c, REQUEST):
                for mode, error in [('stall', TimeoutError), ('error', provider_http.ReadTimeout)]:
                    async with client.stream('POST', BASE+'/'+mode, json={}) as response:
                        with pytest.raises(error):
                            await response.aread()
                    assert circuit.until and streams[-1].closed
                    circuit.until = 1
                async with client.stream('POST', BASE+'/cancel', json={}):
                    assert circuit.probing
                assert not circuit.probing and circuit.until and streams[-1].closed
                async with client.stream('POST', BASE+'/ok', json={}) as response:
                    assert circuit.probing
                    assert b'[DONE]' in await response.aread()
                assert not circuit.probing and not circuit.until and streams[-1].closed
    asyncio.run(asyncio.wait_for(run(), 2))
