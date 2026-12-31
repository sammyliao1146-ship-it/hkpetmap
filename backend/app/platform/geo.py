"""PostGIS spatial index for a single immutable place revision, with local fallback."""
import asyncio
import logging
from pathlib import Path

import asyncpg

from backend.app.services.parking_service import distance_m

log = logging.getLogger(__name__)
NEARBY = Path(__file__).with_name('nearby.sql').read_text()
INSERT = """
    INSERT INTO petmap.locations(place_id,category,point)
    SELECT id,category,ST_SetSRID(ST_MakePoint(lon,lat),4326)::geography
    FROM unnest($1::text[], $2::text[], $3::float8[], $4::float8[]) p(id,category,lon,lat)
"""


async def index_snapshot(db, snapshot, revision):
    rows = [(p.id, p.category, p.longitude, p.latitude) for p in snapshot.places
            if p.latitude is not None and p.longitude is not None]
    if not rows:
        raise ValueError("Refusing to replace the geographic index with an empty snapshot")
    published = snapshot.published_at or snapshot.fetched_at
    pool = await db.get()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute('SELECT pg_advisory_xact_lock(781233902)')
        current = await conn.fetchrow('SELECT * FROM petmap.geo_version WHERE singleton')
        if current and (current['revision'] == revision or current['published_at'] > published):
            return 0
        # DELETE is MVCC-safe: readers keep the old complete index until commit.
        await conn.execute('DELETE FROM petmap.locations')
        await conn.execute(INSERT, *[list(a) for a in zip(*rows)])
        await conn.execute("""
            INSERT INTO petmap.geo_version(singleton,revision,published_at) VALUES(true,$1,$2)
            ON CONFLICT(singleton) DO UPDATE SET revision=EXCLUDED.revision,published_at=EXCLUDED.published_at
        """, revision, published)
    return len(rows)


async def nearby(db, pets, lat, lon, category, radius, limit):
    # Pin both data and revision before awaiting the database.
    revision = pets.data_revision()
    by_id = pets.place_index()
    source = 'snapshot'
    candidates = by_id.values()
    if db is not None:
        try:
            async with asyncio.timeout(.8):
                pool = await db.get()
                # PostGIS and the existing application use slightly different mean
                # earth radii. Overfetch a small margin and use the same final cutoff.
                rows = await pool.fetch(NEARBY, lon, lat, category, radius*1.001 + 1, revision)
            if rows:
                candidates = [by_id[r['place_id']] for r in rows if r['place_id'] in by_id]
                source = 'postgis'
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
            log.warning('Spatial query fallback: %s', type(exc).__name__)
    hits = []
    for p in candidates:
        if p.latitude is None or p.longitude is None or (category and p.category != category):
            continue
        meters = distance_m(lat, lon, p.latitude, p.longitude)
        if meters <= radius:
            hits.append((meters,p.id,p))
    hits.sort(key=lambda h:(h[0],h[1]))
    return {'revision':revision, 'engine':source, 'total':len(hits),
            'items':[{'id':p.id,'name':p.name,'name_en':p.name_en,'category':p.category,
                      'latitude':p.latitude,'longitude':p.longitude,'distance_m':round(d,2)}
                     for d,_,p in hits[:limit]]}
