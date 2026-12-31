"""Offline operator commands and the platform worker. Run via python -m scripts.platform_ops."""
import argparse
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from backend.app.cache.redis_cache import RedisCache
from backend.app.config.container import build_container
from backend.app.config.settings import get_settings
from backend.app.platform.bookings import Bookings
from backend.app.platform.database import Database
from backend.app.platform.delivery import Delivery
from backend.app.platform.geo import index_snapshot
from backend.app.observability.metrics import exporter, inc
from backend.app.observability.worker import sample

log = logging.getLogger(__name__)


async def worker(bookings, delivery, settings):
    async def run(job, delay, batch=None):
        while True:
            try:
                done = await job(limit=batch) if batch else await job()
            except Exception as exc:
                inc('worker_failures', task=job.__name__)
                log.warning('%s unavailable (%s), retrying',job.__name__,type(exc).__name__)
                await asyncio.sleep(3)
                continue
            # Yield between full batches for fairness, wait only if the queue ran dry.
            await asyncio.sleep(0 if batch and done >= batch else delay)

    async def metrics():
        await sample(bookings, delivery)

    async def geographic():
        # Reuse the same enriched snapshot reader as the API. No upstream requests.
        reader = await build_container(settings)
        try:
            async def refresh_geo():
                await reader.pets.reload_if_changed()
                if reader.pets.snapshot:
                    await index_snapshot(bookings.db,reader.pets.snapshot,reader.pets.data_revision())
            await run(refresh_geo, settings.snapshot_poll_seconds)
        finally:
            await reader.aclose()

    with exporter(settings):
        async with asyncio.TaskGroup() as jobs:
            jobs.create_task(run(bookings.expire_due, 2, 100))
            # Keep draining accepted jobs even if intake has been switched off.
            jobs.create_task(run(bookings.process_queue, .25, 32))
            jobs.create_task(run(delivery.publish, .5, 100))
            jobs.create_task(run(delivery.consume, .25, 100))
            if getattr(settings, 'metrics_port', 0):
                jobs.create_task(run(metrics, 15))
            if settings.postgis_enabled:
                jobs.create_task(geographic())


async def main(args):
    settings = get_settings()
    if not settings.platform_database_url:
        raise SystemExit('Set PET_PLATFORM_DATABASE_URL before running platform commands.')
    db = Database(settings.platform_database_url)
    cache = RedisCache.from_url(settings.redis_url, settings.cache_prefix)
    booking = Bookings(db,cache)
    relay = Delivery(db,cache)
    try:
        if args.command == 'migrate':
            await db.migrate(postgis=settings.postgis_enabled)
            print('Platform schema ready. PostGIS enabled:', settings.postgis_enabled)
        elif args.command == 'issue':
            member, token = await db.issue_member()
            print('Member',member)
            print('Private access code (shown once)',token)
        elif args.command == 'revoke':
            pool = await db.get()
            print(await pool.execute('UPDATE petmap.members SET revoked_at=now() WHERE id=$1',args.id))
        elif args.command == 'event':
            now = datetime.now(timezone.utc)
            opens = args.opens or now
            if not (opens.tzinfo and args.starts.tzinfo and opens < args.starts and args.starts > now):
                raise SystemExit('Use timezone-aware ISO dates. Start must be in the future and after opening.')
            if not 1 <= args.capacity <= 100000:
                raise SystemExit('Capacity must be between 1 and 100000')
            print(await booking.create_event(args.title,args.venue,opens,args.starts,args.capacity))
        elif args.command == 'demo':
            now = datetime.now(timezone.utc)
            print('Demo event', await booking.create_event('Demo · Dog training workshop',
                'HK Pet Map sandbox',now,now+timedelta(days=3),100))
            member, token = await db.issue_member()
            print('Member',member)
            print('Private access code (shown once)',token)
        elif args.command == 'worker':
            await worker(booking,relay,settings)
        elif args.command == 'replay':
            print(await relay.replay(args.id) or 'No dead letter found')
        elif args.command == 'status':
            pool = await db.get()
            print(dict(await pool.fetchrow("""
                SELECT count(*) FILTER (WHERE delivered_at IS NULL AND dead_at IS NULL) AS pending,
                    count(*) FILTER (WHERE delivered_at IS NOT NULL) AS delivered,
                    count(*) FILTER (WHERE dead_at IS NOT NULL) AS dead FROM petmap.outbox
            """)))
            print(dict(await pool.fetchrow("""
                SELECT count(*) FILTER (WHERE status='queued') AS queued_bookings,
                    count(*) FILTER (WHERE status='queued' AND deadline<=now()) AS overdue_bookings,
                    count(*) FILTER (WHERE status='failed') AS failed_bookings
                FROM petmap.booking_requests
            """)))
            for row in await pool.fetch("""
                SELECT id,last_error,dead_at FROM petmap.outbox
                WHERE dead_at IS NOT NULL ORDER BY dead_at DESC LIMIT 50
            """):
                print(dict(row))
            for row in await pool.fetch("""
                SELECT e.id,e.capacity,e.remaining,count(r.id) AS active
                FROM petmap.events e LEFT JOIN petmap.reservations r
                ON e.id=r.event_id AND r.status IN ('pending','confirmed')
                GROUP BY e.id HAVING e.capacity <> e.remaining + count(r.id)
            """):
                print('INVENTORY MISMATCH',dict(row))
        elif args.command == 'index':
            reader = await build_container(settings)
            try:
                if not reader.pets.snapshot:
                    raise SystemExit('No published snapshot')
                print('Indexed',await index_snapshot(db,reader.pets.snapshot,reader.pets.data_revision()))
            finally:
                await reader.aclose()
    finally:
        await cache.aclose()
        await db.aclose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command',required=True)
    for name in ('migrate','issue','demo','worker','status','index'):
        commands.add_parser(name)
    for name in ('replay','revoke'):
        commands.add_parser(name).add_argument('id',type=UUID)
    event = commands.add_parser('event')
    event.add_argument('--title',required=True)
    event.add_argument('--venue',required=True)
    event.add_argument('--capacity',type=int,required=True)
    event.add_argument('--opens',type=datetime.fromisoformat)
    event.add_argument('--starts',type=datetime.fromisoformat,required=True)
    try:
        asyncio.run(main(parser.parse_args()))
    except KeyboardInterrupt:
        pass
