"""Postgres outbox -> Redis Streams -> durable per-member inbox, at least once."""
import asyncio
import logging
from uuid import UUID, uuid4

from redis.exceptions import ResponseError

from backend.app.observability.metrics import inc, observe

log = logging.getLogger(__name__)
GROUP = 'inbox-v1'


def _uuid_field(fields, key):
    value = fields.get(key.encode(), fields.get(key))
    if not isinstance(value, (bytes, str)):
        raise ValueError('Missing stream field')
    return UUID(value.decode() if isinstance(value, bytes) else value)


class Delivery:
    def __init__(self, db, cache):
        self.db = db
        self.redis = cache.client
        self.stream = cache._key('booking:notifications:v1')
        self.name = uuid4().hex
        self.cursor = '0-0'

    async def ensure_group(self):
        if self.redis is None:
            raise RuntimeError("The notification worker requires Redis")
        try:
            await self.redis.xgroup_create(self.stream, GROUP, id='0-0', mkstream=True)
        except ResponseError as exc:
            if 'BUSYGROUP' not in str(exc):
                raise

    async def publish(self, limit=100):
        # After a lost XADD, a lost stream or a slow consumer, re-send the SAME
        # attempt. Rotating its ID on every lease expiry could starve a backlog.
        pool = await self.db.get()
        rows = await pool.fetch("""
            WITH batch AS (
                SELECT id FROM petmap.outbox WHERE delivered_at IS NULL AND dead_at IS NULL
                AND due_at<=now() ORDER BY due_at,id LIMIT $1 FOR UPDATE SKIP LOCKED
            )
            UPDATE petmap.outbox o SET due_at=now()+interval '45 seconds',attempts=attempts+1,
                delivery_id=coalesce(delivery_id,gen_random_uuid())
            FROM batch WHERE o.id=batch.id RETURNING o.id,o.delivery_id
        """, limit)
        if rows:
            async with self.redis.pipeline(transaction=False) as pipe:
                for row in rows:
                    pipe.xadd(self.stream, {'id': str(row['id']), 'delivery_id': str(row['delivery_id'])})
                await pipe.execute()
        return len(rows)

    async def _write_inbox(self, conn, row):
        await conn.execute("""
            INSERT INTO petmap.inbox(message_id,member_id,reservation_id,status,occurred_at)
            VALUES($1,$2,$3,$4,$5) ON CONFLICT(message_id) DO NOTHING
        """, row['id'], row['member_id'], row['reservation_id'], row['status'], row['created_at'])
        return await conn.fetchval("""
            UPDATE petmap.outbox SET delivered_at=clock_timestamp(),last_error=NULL,delivery_id=NULL
            WHERE id=$1 RETURNING EXTRACT(EPOCH FROM delivered_at-created_at)::float8
        """, row['id'])

    async def deliver(self, event, delivery_id):
        pool = await self.db.get()
        async with pool.acquire() as conn, conn.transaction():
            # The row lock outlives the savepoint. Even concurrent copies must see
            # the previous attempt's commit before deciding whether to do work.
            row = await conn.fetchrow("""
                SELECT o.*, r.member_id FROM petmap.outbox o
                JOIN petmap.reservations r ON o.reservation_id=r.id
                WHERE o.id=$1 AND o.delivery_id=$2 AND o.delivered_at IS NULL AND o.dead_at IS NULL
                FOR UPDATE OF o
            """, event, delivery_id)
            if not row:
                return 'stale'
            try:
                async with conn.transaction():  # savepoint, rollback both effect and marker
                    elapsed = await self._write_inbox(conn, row)
            except Exception as exc:
                # Clear the token while scheduling retry. A duplicate entry or
                # an ACK lost after COMMIT cannot use it to skip the backoff.
                dead = await conn.fetchval("""
                    UPDATE petmap.outbox SET failures=failures+1,last_error=$2,delivery_id=NULL,
                        due_at=clock_timestamp()+make_interval(secs=>power(2,LEAST(failures,6))),
                        dead_at=CASE WHEN failures>=4 THEN clock_timestamp() END
                    WHERE id=$1 RETURNING dead_at IS NOT NULL
                """, event, type(exc).__name__)
                log.warning('Inbox attempt failed (%s)', type(exc).__name__)
                return 'dead' if dead else 'retry'
        observe('delivery_latency_seconds', max(0, elapsed), stage='outbox_to_inbox')
        return 'delivered'

    async def _process(self, fields):
        try:
            event = _uuid_field(fields, 'id')
        except ValueError:
            # No valid outbox ID can be addressed by this entry.
            log.warning('Discarding malformed notification ID')
            return 'malformed'
        try:
            token = _uuid_field(fields, 'delivery_id')
        except ValueError:
            # An older publisher sent only the event ID. Re-queue the canonical
            # SQL row, never guessing a token or changing a scheduled retry.
            pool = await self.db.get()
            await pool.execute("""
                UPDATE petmap.outbox SET due_at=LEAST(due_at,now()) WHERE id=$1
                AND delivery_id IS NULL AND failures=0 AND delivered_at IS NULL AND dead_at IS NULL
            """, event)
            return 'legacy'
        return await self.deliver(event, token)

    async def _read(self, limit, idle_ms):
        reclaimed = await self.redis.xautoclaim(
            self.stream, GROUP, self.name, idle_ms, self.cursor, count=limit)
        self.cursor, messages = reclaimed[:2]
        if len(messages) < limit:
            fresh = await self.redis.xreadgroup(
                GROUP, self.name, {self.stream:'>'}, count=limit-len(messages))
            for _, entries in fresh:
                messages.extend(entries)
        return messages

    async def consume(self, limit=100, idle_ms=30000, *, concurrency=4):
        if min(limit, concurrency) < 1:
            raise ValueError('Batch size and concurrency must be positive')
        try:
            messages = await self._read(limit, idle_ms)
        except ResponseError as exc:
            if 'NOGROUP' not in str(exc):
                raise
            await self.ensure_group()
            self.cursor = '0-0'
            messages = await self._read(limit, idle_ms)

        # Limit both active tasks and DB connections. Flush acknowledgements
        # for completed entries even if a neighbour's DB transaction failed.
        for start in range(0, len(messages), concurrency):
            batch = messages[start:start + concurrency]
            results = await asyncio.gather(
                *(self._process(fields) for _, fields in batch), return_exceptions=True)
            ack, error = [], None
            for (message_id, _), outcome in zip(batch, results):
                if isinstance(outcome, BaseException):
                    # No committed result: leave the entry pending for XAUTOCLAIM.
                    inc('delivery_events', outcome='uncommitted')
                    error = outcome
                else:
                    inc('delivery_events', outcome=outcome)
                    ack.append(message_id)
            if ack:
                async with self.redis.pipeline(transaction=True) as pipe:
                    pipe.xack(self.stream, GROUP, *ack)
                    pipe.xdel(self.stream, *ack)  # this stream serves a single group
                    await pipe.execute()
            if error is not None:
                raise error
        return len(messages)

    async def replay(self, event):
        pool = await self.db.get()
        return await pool.fetchval("""
            UPDATE petmap.outbox SET dead_at=NULL,failures=0,due_at=now(),last_error=NULL,delivery_id=NULL
            WHERE id=$1 AND dead_at IS NOT NULL AND delivered_at IS NULL RETURNING id
        """, event)
