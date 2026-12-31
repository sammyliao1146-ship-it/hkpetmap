"""Seat allocation and every state transition share a transaction with their outbox row."""
from uuid import UUID, uuid4

from backend.app.observability.metrics import observe
from backend.app.platform.inventory import Inventory


class BookingError(Exception):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.status = status
        self.code = code


async def _record(conn, row):
    await conn.execute(
        "INSERT INTO petmap.outbox(id,reservation_id,status) VALUES($1,$2,$3)",
        uuid4(), row['id'], row['status'])


def _view(row):
    return {k: row[k] for k in ('id','event_id','status','expires_at','created_at','updated_at')}


async def _lock_key(conn, member, key):
    # The same key cannot represent two different events, even across the
    # asynchronous and synchronous paths. Lock only this member's operation.
    await conn.execute('SELECT pg_advisory_xact_lock(hashtextextended($1,0))',
                       str(member) + ':' + str(key))


async def _existing(conn, member, event, key, *, processing=None):
    """Resolve idempotency and recheck the inventory mirror in one round trip."""
    row = await conn.fetchrow("""
        SELECT r.*, e.remaining, e.revision,
               e.opens_at <= clock_timestamp() AND e.starts_at > clock_timestamp() AS opened,
               q.id AS job_id, q.event_id AS job_event, q.status AS job_status
        FROM petmap.events e
        LEFT JOIN LATERAL (
            SELECT * FROM petmap.reservations
            WHERE member_id=$1 AND (request_key=$2 OR
                (event_id=$3 AND status IN ('pending','confirmed')))
            ORDER BY (request_key=$2) DESC LIMIT 1
        ) r ON true
        LEFT JOIN petmap.booking_requests q ON q.member_id=$1 AND q.request_key=$2
        WHERE e.id=$3
    """, member, key, event)
    if not row:
        raise BookingError('event_not_found', 404)
    if row['job_id'] and row['job_event'] != event:
        raise BookingError('key_used_for_another_event')
    if row['job_id'] and row['job_id'] != processing and row['job_status'] != 'succeeded':
        raise BookingError('already_queued' if row['job_status']=='queued' else 'request_failed')
    if row['id'] and row['event_id'] != event:
        raise BookingError('key_used_for_another_event')
    if row['id'] and row['request_key'] != key:
        raise BookingError('already_reserved')
    return (_view(row) if row['id'] else None), row


async def _allocate(conn, event, member, key, *, job=None):
    """Run inside a transaction. Any failure must roll back the inventory debit."""
    await _lock_key(conn, member, key)
    previous, _ = await _existing(conn, member, event, key, processing=job['id'] if job else None)
    if previous:
        return previous, None
    stock = await conn.fetchrow("""
        UPDATE petmap.events SET remaining=remaining-1, revision=revision+1
        WHERE id=$1 AND remaining>0 AND opens_at<=clock_timestamp()
          AND starts_at>clock_timestamp()
        RETURNING revision,remaining,starts_at
    """, event)
    if not stock:
        remaining = await conn.fetchval(
            "SELECT remaining FROM petmap.events WHERE id=$1", event)
        if remaining is None:
            raise BookingError('event_not_found',404)
        raise BookingError('sold_out' if remaining == 0 else 'not_open')
    # Recheck after any wait for the stock row. A stale queue entry must
    # never start a new 15-minute hold after its deadline.
    if job and not await conn.fetchval('SELECT clock_timestamp() < $1::timestamptz', job['deadline']):
        raise BookingError('queue_timeout')
    row = await conn.fetchrow("""
        INSERT INTO petmap.reservations(id,event_id,member_id,request_key,status,expires_at)
        VALUES($1,$2,$3,$4,'pending',LEAST(clock_timestamp()+interval '15 minutes',$5))
        ON CONFLICT DO NOTHING RETURNING *
    """, uuid4(), event, member, key, stock['starts_at'])
    if not row:
        raise BookingError('already_reserved')
    await _record(conn, row)
    return _view(row), stock


class Bookings:
    def __init__(self, database, cache):
        self.db = database
        self.inventory = Inventory(cache)

    async def create_event(self, title, venue, opens_at, starts_at, capacity):
        pool = await self.db.get()
        return await pool.fetchval("""
            INSERT INTO petmap.events(id,title,venue,opens_at,starts_at,capacity,remaining)
            VALUES($1,$2,$3,$4,$5,$6,$6) RETURNING id
        """, uuid4(), title.strip(), venue.strip(), opens_at, starts_at, capacity)

    async def events(self):
        pool = await self.db.get()
        rows = await pool.fetch("""
            SELECT id,title,venue,opens_at,starts_at,capacity,remaining,revision,
                   opens_at <= now() as opened FROM petmap.events
            WHERE starts_at > now() ORDER BY starts_at,id LIMIT 100
        """)
        return [dict(r) for r in rows]

    async def history(self, member):
        pool = await self.db.get()
        rows = await pool.fetch("""
            SELECT r.*,e.title,e.venue,e.starts_at FROM petmap.reservations r
            JOIN petmap.events e ON e.id=r.event_id WHERE r.member_id=$1
            ORDER BY (r.status IN ('pending','confirmed') AND e.starts_at>now()) DESC,
                     r.created_at DESC LIMIT 200
        """, member)
        return [{**_view(r), 'title':r['title'], 'venue':r['venue'], 'starts_at':r['starts_at']}
                for r in rows]

    async def reserve(self, event: UUID, member: UUID, key: UUID):
        pool = await self.db.get()
        ticket, state = await self.inventory.acquire(event, pool)
        if state in (0, 2):
            # A retry must still work when the last seat has gone. Recheck
            # the actual balance in the same query in case Redis missed a return.
            previous, current = await _existing(pool, member, event, key)
            if previous:
                return previous
            if state == 2:
                raise BookingError('seats_in_flight', 429)
            if not current['remaining']:
                raise BookingError('sold_out')
            await self.inventory.publish(event, current)

        committed = None
        try:
            async with pool.acquire() as conn, conn.transaction():
                result, updated = await _allocate(conn, event, member, key)
            committed = updated
            return result
        finally:
            await self.inventory.publish(event, committed, ticket)

    async def enqueue(self, event: UUID, member: UUID, key: UUID):
        from backend.app.platform.async_bookings import enqueue
        return await enqueue(self, event, member, key)

    async def request_status(self, request_id: UUID, member: UUID):
        from backend.app.platform.async_bookings import request_status
        return await request_status(self, request_id, member)

    async def process_queue(self, limit=32):
        from backend.app.platform.async_bookings import process_queue
        return await process_queue(self, limit)

    async def transition(self, reservation, member, action):
        if action not in ('confirm', 'cancel', 'expire') or (action != 'expire' and not member):
            raise ValueError('Invalid reservation transition')
        pool = await self.db.get()
        stock = None
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("""
                SELECT r.*,e.starts_at FROM petmap.reservations r
                JOIN petmap.events e ON e.id=r.event_id
                WHERE r.id=$1 AND (r.member_id=$2 OR $3) FOR UPDATE OF r
            """, reservation, member, action == 'expire')
            if not row:
                raise BookingError('not_found',404)
            now = await conn.fetchval('SELECT clock_timestamp()')
            status = row['status']
            if status == 'pending' and row['expires_at'] <= now:
                new = 'expired'
            elif action == 'expire':
                return _view(row)
            elif action == 'cancel' and status in ('pending','confirmed') and now < row['starts_at']:
                new = 'cancelled'
            elif action == 'confirm' and status == 'pending':
                new = 'confirmed'
            elif (action,status) in {('cancel','cancelled'),('confirm','confirmed')}:
                return _view(row)
            else:
                raise BookingError('invalid_transition')
            row = await conn.fetchrow("""
                UPDATE petmap.reservations SET status=$2,updated_at=clock_timestamp()
                WHERE id=$1 RETURNING *
            """, reservation, new)
            if new in ('cancelled','expired'):
                stock = await conn.fetchrow("""
                    UPDATE petmap.events SET remaining=remaining+1,revision=revision+1
                    WHERE id=$1 RETURNING remaining,revision
                """, row['event_id'])
            await _record(conn, row)
        if stock:
            await self.inventory.publish(row['event_id'], stock)
        return _view(row)

    async def expire_due(self, limit=100):
        """Expire a locked batch, credit per event, and enqueue one event per seat."""
        pool = await self.db.get()
        # SKIP LOCKED splits the work across workers and skips in-flight
        # confirmations/cancellations. Lock event rows in a stable order so
        # different batches redistributing seats cannot deadlock one another.
        async with pool.acquire() as conn, conn.transaction():
            stocks = await conn.fetch("""
                WITH due AS (
                    SELECT id FROM petmap.reservations
                    WHERE status='pending' AND expires_at<=now()
                    ORDER BY expires_at,id LIMIT $1 FOR UPDATE SKIP LOCKED
                ), expired AS (
                    UPDATE petmap.reservations r SET status='expired', updated_at=clock_timestamp()
                    FROM due WHERE r.id=due.id AND r.status='pending'
                    RETURNING r.id,r.event_id,r.expires_at,r.updated_at
                ), notifications AS (
                    INSERT INTO petmap.outbox(id,reservation_id,status)
                    SELECT gen_random_uuid(),id,'expired' FROM expired
                ), totals AS (
                    SELECT event_id, count(*)::int AS quantity,
                           array_agg(extract(epoch FROM updated_at-expires_at)::float8) AS delays
                    FROM expired GROUP BY event_id
                ), locked AS MATERIALIZED (
                    SELECT e.id,t.quantity,t.delays FROM petmap.events e
                    JOIN totals t ON e.id=t.event_id ORDER BY e.id FOR UPDATE OF e
                )
                UPDATE petmap.events e
                SET remaining=e.remaining+l.quantity, revision=e.revision+1
                FROM locked l WHERE e.id=l.id
                RETURNING e.id,e.revision,e.remaining,l.quantity,l.delays
            """, limit)
        await self.inventory.publish_many(stocks)
        for stock in stocks:
            for delay in stock['delays']:
                observe('booking_expiry_lag_seconds', delay)
        return sum(stock['quantity'] for stock in stocks)
