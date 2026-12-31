"""One bounded connection pool per process. Schema changes run only via the operator CLI."""
import asyncio
import hashlib
import secrets
from pathlib import Path
from uuid import uuid4

import asyncpg


class Database:
    def __init__(self, url: str):
        self.url = url
        self._pool = None
        self._opening = asyncio.Lock()

    async def get(self):
        if not self.url:
            raise RuntimeError("Set PET_PLATFORM_DATABASE_URL first")
        async with self._opening:
            if self._pool is None:
                self._pool = await asyncpg.create_pool(
                    self.url, min_size=1, max_size=12, timeout=4, command_timeout=8,
                    server_settings={'lock_timeout': '3500ms', 'idle_in_transaction_session_timeout': '10s'},
                )
            return self._pool

    async def migrate(self, *, postgis=False):
        pool = await self.get()
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(781233901)")
            for name in ['schema.sql', 'async_bookings.sql'] + (['geo.sql'] if postgis else []):
                await conn.execute(Path(__file__).with_name(name).read_text())

    async def issue_member(self):
        token = secrets.token_urlsafe(32)
        member = uuid4()
        pool = await self.get()
        await pool.execute('INSERT INTO petmap.members(id,token_hash) VALUES($1,$2)',
                           member, hashlib.sha256(token.encode()).digest())
        return member, token

    async def aclose(self):
        if self._pool:
            await self._pool.close()
            self._pool = None
