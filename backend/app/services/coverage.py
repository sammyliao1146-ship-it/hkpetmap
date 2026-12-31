"""Versioned geographic coverage. No parking availability or user coordinates are retained."""
import asyncio
from collections import defaultdict
from math import floor

from backend.app.services.parking_service import distance_m


def build_coverage(places, parking):
    # In Hong Kong a 0.02 degree cell is wider than 1 km in both dimensions.
    # The adjacent eight cells cover every possible match, including cell borders.
    def cell(p):
        return floor(p['latitude'] * 50), floor(p['longitude'] * 50)

    def located(p):
        return p.get('latitude') is not None and p.get('longitude') is not None

    grid = defaultdict(list)
    for car in parking:
        if located(car):
            grid[cell(car)].append(car)
    result = {}
    for p in places:
        if not located(p):
            continue
        x,y = cell(p)
        result[p['id']] = frozenset(
            car['id'] for i in range(x-1,x+2) for j in range(y-1,y+2)
            for car in grid.get((i,j),())
            if distance_m(p['latitude'],p['longitude'],car['latitude'],car['longitude']) <= 1000)
    return result


class ParkingCoverage:
    def __init__(self):
        self._current = (None, {})
        self._lock = asyncio.Lock()

    async def get(self, revision, places, parking):
        async with self._lock:
            if self._current[0] != revision:
                index = await asyncio.to_thread(build_coverage, places, parking)
                self._current = revision, index
            return self._current[1]
