"""Short Redis admission leases. Only a committed Postgres transaction allocates a seat."""
import asyncio
import logging
from uuid import uuid4

from redis.exceptions import RedisError

log = logging.getLogger(__name__)

# Active requests consume provisional slots. Crash recovery uses Redis server time.
# The Redis counter is an absolute database snapshot, never an unpaired INCR/DECR.
ACQUIRE = """
local stock = redis.call('HGET', KEYS[1], 'remaining')
if not stock then return -1 end
local t = redis.call('TIME')
local now = tonumber(t[1])*1000 + math.floor(tonumber(t[2])/1000)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if tonumber(stock) == 0 then return 0 end
if redis.call('ZCARD', KEYS[2]) >= tonumber(stock) then return 2 end
local lease_ms = tonumber(ARGV[2])
redis.call('ZADD', KEYS[2], now + lease_ms, ARGV[1])
-- Synchronous callers must not shorten the TTL of an existing queued ticket.
if redis.call('PTTL', KEYS[2]) < lease_ms + 2000 then
  redis.call('PEXPIRE', KEYS[2], lease_ms + 2000)
end
return 1
"""

# Never let a late commit callback overwrite a newer cancellation or expiry.
UPDATE = """
if ARGV[1] ~= '' then redis.call('ZREM', KEYS[2], ARGV[1]) end
if ARGV[2] ~= '' then
  local old = redis.call('HGET', KEYS[1], 'revision')
  if not old or tonumber(old) < tonumber(ARGV[2]) then
    redis.call('HSET', KEYS[1], 'revision', ARGV[2], 'remaining', ARGV[3])
    redis.call('EXPIRE', KEYS[1], 30)
  end
end
return 1
"""


class Inventory:
    def __init__(self, cache):
        self.cache = cache

    def keys(self, event):
        stem = self.cache._key('booking:{' + str(event) + '}')
        return stem + ':stock', stem + ':leases'

    async def _run(self, script, event, *args):
        if self.cache.client is None:
            return None
        try:
            async with asyncio.timeout(.25):
                return await self.cache.client.eval(script, 2, *self.keys(event), *args)
        except (RedisError, OSError, TimeoutError):
            log.warning('inventory_gate_unavailable')
            return None

    async def acquire(self, event, pool, *, ticket=None, lease_ms=10000):
        ticket = ticket or uuid4().hex
        state = await self._run(ACQUIRE, event, ticket, lease_ms)
        if state == -1:
            stock = await pool.fetchrow(
                'SELECT revision,remaining FROM petmap.events WHERE id=$1', event)
            if stock:
                await self.publish(event, stock)
                state = await self._run(ACQUIRE, event, ticket, lease_ms)
        return ticket, state

    async def publish(self, event, stock=None, ticket=''):
        await self._run(UPDATE, event, ticket, stock['revision'] if stock else '',
                        stock['remaining'] if stock else '')

    async def publish_many(self, stocks):
        """Sync committed balances in one network trip. Stale revisions are ignored."""
        if not stocks or self.cache.client is None:
            return
        try:
            async with asyncio.timeout(.25), self.cache.client.pipeline(transaction=False) as pipe:
                for stock in stocks:
                    pipe.eval(UPDATE, 2, *self.keys(stock['id']), '',
                              stock['revision'], stock['remaining'])
                await pipe.execute()
        except (RedisError, OSError, TimeoutError):
            # Authoritative balances already committed. Stock keys are short-lived,
            # and a cached zero is rechecked against Postgres on the next request.
            log.warning('inventory_batch_refresh_unavailable')
