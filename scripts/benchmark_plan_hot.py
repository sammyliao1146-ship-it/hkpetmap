"""Compare warm candidate selection, including request-time serialization.

Run with python -m scripts.benchmark_plan_hot. Uses the bundled snapshot, a
preloaded parking list and local L1. No live services, network or model calls.
"""
import asyncio
import json
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace

from backend.app.cache.place_queries import PlaceQueryCache
from backend.app.cache.redis_cache import RedisCache
from backend.app.models.pet import Snapshot
from backend.app.models.plan import PlanRequest
from backend.app.services.coverage import ParkingCoverage
from backend.app.services.outing_plan import plan_area, prepared_areas
from backend.app.services.parking_service import ParkingService
from backend.app.services.pet_service import PetService

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = 25


class Parking:
    def __init__(self, result):
        self.result = result

    async def list(self, *, language, refresh):
        assert language == 'en' and not refresh
        return self.result


async def baseline(container, request):
    pets = container.pets
    places, activities = pets.places()['items'], pets.activities()['items']
    revision = pets.data_revision()
    parking = await container.parking.list(language=request.language, refresh=False)
    areas = await prepared_areas(container, request, places, activities, parking['items'], revision)
    return max(areas, key=lambda area: area[0]), parking


async def run():
    cache = RedisCache(None, 'hot-benchmark')
    pets = PetService(cache, None)
    pets.snapshot = Snapshot.model_validate_json((ROOT/'data/pet-snapshot.json').read_bytes())
    source = ParkingService(None, None)
    source._data = json.loads((ROOT/'backend/app/data/parking_locations.json').read_bytes())
    parking = Parking(await source.list(language='en', refresh=False))
    request = PlanRequest(date='2026-11-01', region='any', interests=['park', 'mall'])
    container = SimpleNamespace(pets=pets, parking=parking, coverage=ParkingCoverage(),
                                plan_candidates=PlaceQueryCache(cache))
    try:
        # Warm via the optimized implementation and independently verify its
        # output against a full-data rebuild before timing either hit path.
        warm = await plan_area(container, request)
        reference = SimpleNamespace(pets=pets, parking=parking)
        expected = await baseline(reference, request)
        assert warm == expected and await baseline(container, request) == expected

        async def reject_miss(*args):
            raise AssertionError('Expected an L1 hit')

        cache.get_json = reject_miss
        times = [[], []]
        for i in range(SAMPLES):
            for n in (i % 2, 1 - i % 2):
                start = perf_counter()
                result = await (baseline, plan_area)[n](container, request)
                times[n].append(1000 * (perf_counter() - start))
                assert result == expected
        before, after = map(median, times)
        print(f"{len(pets.snapshot.places)} places, {len(pets.snapshot.activities)} activities, "
              f"{len(parking.result['items'])} car parks. {SAMPLES} L1 hits per variant, "
              "selected area, scoring, ordered candidates, facts and parking all equal.")
        print(f"Median candidate selection: full {before:.2f} ms, selected area {after:.2f} ms, "
              f"reduction {100*(1-after/before):.1f}%. Excludes parking fetch, HTTP and model.")
    finally:
        await container.plan_candidates.aclose()
        await pets.place_query_cache.aclose()
        await cache.aclose()


if __name__ == '__main__':
    asyncio.run(run())
