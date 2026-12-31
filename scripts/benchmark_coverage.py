"""Compare the cold Plan candidate stage with/without the parking coverage index."""
import asyncio
import hashlib
import json
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace

from backend.app.models.plan import PlanRequest
from backend.app.services.coverage import ParkingCoverage
from backend.app.services.outing_plan import prepared_areas
from backend.app.services.parking_service import ParkingService

ROOT = Path(__file__).resolve().parents[1]


class Cold:
    async def get_or_create(self, revision, params, factory):
        return await factory()


async def run():
    data = json.loads((ROOT/'data/pet-snapshot.json').read_text())
    places, activities = data['places'], data['activities']
    parking_service = ParkingService(None,None)
    parking_service._data = json.loads((ROOT/'backend/app/data/parking_locations.json').read_text())
    parking = (await parking_service.list(refresh=False))['items']
    geom = sorted((p['id'],p['latitude'],p['longitude']) for p in parking)
    revision = hashlib.sha256(json.dumps(geom,separators=(',',':')).encode()).hexdigest()
    coverage = ParkingCoverage()
    start = perf_counter()
    pairs = await coverage.get(('test',revision),places,parking)
    print(len(places),'places,',len(parking),'car parks,',sum(map(len,pairs.values())),
          'edges. Build ms',round(1000*(perf_counter()-start),1))
    for region in ('any','kowloon','hong_kong_island'):
        request = PlanRequest(date='2026-11-01',region=region,interests=['park','mall'])
        args = request,places,activities,parking,'test'
        variants = [SimpleNamespace(plan_candidates=Cold(),coverage=index) for index in (None,coverage)]
        expected = await prepared_areas(variants[0],*args)
        assert expected and await prepared_areas(variants[1],*args)==expected
        times = [[],[]]
        for i in range(8):
            for variant in (i%2,1-i%2):
                start = perf_counter()
                result = await prepared_areas(variants[variant],*args)
                times[variant].append(1000*(perf_counter()-start))
                assert result==expected
        a,b = map(median,times)
        print(region,'eight samples each, equal results. Median ms',round(a,1),round(b,1),
              'reduction',round(100*(1-b/a),1),'%')


if __name__=='__main__':
    asyncio.run(run())
