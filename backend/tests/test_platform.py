import asyncio
from types import SimpleNamespace as NS

import httpx
from fastapi import FastAPI
from backend.app.config.llm_gate import LLMGate
from backend.app.models.assistant import ChatRequest
from backend.app.platform.geo import nearby
from backend.app.routers.assistant import _handle
from backend.app.routers.platform import router
from backend.app.services.coverage import ParkingCoverage
from backend.app.services.outing_plan import build_candidates
from test_pet_data import service, place


def test_lookup_works_while_both_llm_lanes_are_full(tmp_path):
    async def check():
        pets,cache,client = service(tmp_path)
        pets.snapshot.places[0].telephone = '55555555'
        c = NS(cache=cache,pets=pets,llm_gate=LLMGate(1,1,.01))
        request = NS(state=NS(rate_limited=False))
        async with c.llm_gate.slot(), c.llm_gate.slot(degraded=True):
            result = await _handle(ChatRequest(message='寵物公園電話', language='zh-Hant'),request,c)
        assert result.model=='saved-data' and '55555555' in result.answer
        await client.aclose()
        await cache.aclose()
    asyncio.run(check())


def test_geographic_fallback_ranking_and_disabled_platform(tmp_path):
    async def check():
        pets,cache,client = service(tmp_path)
        pets.snapshot.places = [place('d',latitude=22.30,longitude=114.18),
                                place('b',latitude=22.30,longitude=114.17),
                                place('a',latitude=22.30,longitude=114.17),place('missing')]
        app = FastAPI()
        app.include_router(router)
        app.state.container = NS(pets=pets,settings=NS(postgis_enabled=False),platform_db=NS(url=''))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as test:
            assert (await test.get('/bookings/events')).json()=={'enabled':False,'items':[]}
            assert (await test.get('/bookings/me')).status_code==503
            assert (await test.get('/geo/nearby?latitude=22')).status_code==422
            data=(await test.get('/geo/nearby?latitude=22.3&longitude=114.17&limit=1')).json()
            assert data['items'][0]['id']=='a' and data['total']==2
        class Unavailable:
            async def get(self):
                raise OSError()
        class Mismatch:
            async def get(self):return self
            async def fetch(self,*args):return []
        class Match(Mismatch):
            async def fetch(self,*args):return [{'place_id':'b'}]
        for db in (Unavailable(),Mismatch()):
            result = await nearby(db,pets,22.30,114.17,'pet_parks',1000,1)
            assert result==data
        result = await nearby(Match(),pets,22.30,114.17,'pet_parks',1000,1)
        assert result['engine']=='postgis' and result['items'][0]['id']=='b'
        await client.aclose()
        await cache.aclose()
    asyncio.run(check())


def test_late_old_detail_cannot_overwrite_new_version(tmp_path):
    async def check():
        pets,cache,client = service(tmp_path)
        old_read = asyncio.Event()
        release = asyncio.Event()
        original = cache.get_json
        async def delay(key):
            if not old_read.is_set():
                old_read.set()
                await release.wait()
            return await original(key)
        cache.get_json = delay
        first = asyncio.create_task(pets.cached_detail('park:1'))
        await asyncio.wait_for(old_read.wait(),1)
        pets.snapshot = pets.snapshot.model_copy(deep=True)
        pets.snapshot.places[0].name = 'New park'
        assert (await pets.cached_detail('park:1'))['items'][0]['name']=='New park'
        release.set()
        assert (await first)['items'][0]['name']=='寵物公園'
        assert (await pets.cached_detail('park:1'))['items'][0]['name']=='New park'
        await pets.place_query_cache.local.aclose()
        assert (await pets.cached_detail('park:1'))['items'][0]['name']=='New park'
        assert await pets.cached_detail('unknown') is None
        await pets.place_query_cache.aclose()
        await client.aclose()
        await cache.aclose()
    asyncio.run(check())


def test_coverage_matches_original_filter_across_grid_edge():
    async def check():
        coverage = ParkingCoverage()
        point={'id':'mall','latitude':22.29999,'longitude':114.15999,'category':'malls'}
        parking=[{'id':'near','latitude':22.30001,'longitude':114.16001},
                 {'id':'far','latitude':22.32,'longitude':114.16}]
        before = await coverage.get(('v1','p1'),[point],parking)
        assert before['mall']=={'near'}
        req = NS(region='any',district='',interests=['mall'],cuisine='')
        assert build_candidates([point],[],parking,req,point,before)==build_candidates([point],[],parking,req,point)
        assert before is await coverage.get(('v1','p1'),[point],parking)
        parking[0]['latitude']=22.4
        assert not (await coverage.get(('v1','p2'),[point],parking))['mall']
    asyncio.run(check())
