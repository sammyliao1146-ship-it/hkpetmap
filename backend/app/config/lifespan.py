"""Web processes read published snapshots; they never fetch upstream datasets."""
import asyncio
import logging
import os
from contextlib import asynccontextmanager,suppress
from fastapi import FastAPI
from backend.app.config.container import build_container
from backend.app.config.settings import get_settings
from backend.app.observability.metrics import exporter
from backend.app.observability.store import ConversationStore


async def watch_publications(cache, wake):
    """A lossy wakeup is safe because the reader always polls the revision too."""
    while True:
        try:
            async with cache.client.pubsub() as pubsub:
                await pubsub.subscribe(cache._key('snapshot:published'))
                wake.set()  # catch publications missed before subscribe or on reconnect
                while True:
                    if await pubsub.get_message(ignore_subscribe_messages=True,timeout=2):
                        wake.set()
        except Exception as exc:
            logging.getLogger(__name__).warning('Snapshot subscription interrupted: %s',type(exc).__name__)
            await asyncio.sleep(5)


async def snapshot_reader(container, wake=None):
    wake = wake or asyncio.Event()
    while True:
        try:
            await container.pets.reload_if_changed()
        except Exception:
            logging.getLogger(__name__).exception('Snapshot reload failed; keeping the last loaded data')
        try:
            await asyncio.wait_for(wake.wait(), container.settings.snapshot_poll_seconds)
        except TimeoutError:
            pass
        wake.clear()

async def warm_conversations(container):
    # Opening the pool and schema is not charged to the first user's response.
    store = getattr(container, 'conversations', None)
    if not isinstance(store, ConversationStore):
        return
    try:
        async with asyncio.timeout(8):
            await store.initialize()
    except Exception as exc:
        logging.getLogger(__name__).warning('Conversation pool warmup failed: %s', type(exc).__name__)

async def warm_photos():
    if os.getenv('PHOTO_PREGENERATE', 'false').lower() not in {'true', '1'}:
        return
    from scripts.build_photo_variants import photo_paths
    from backend.app.services.photo_service import prepare_variants
    # One photo at a time, yielding between files; HTTP resize concurrency remains bounded.
    for path in photo_paths():
        try:
            await asyncio.to_thread(prepare_variants, path)
        except OSError as exc:
            logging.getLogger(__name__).warning('Photo preparation failed: %s', type(exc).__name__)
        await asyncio.sleep(.02)

@asynccontextmanager
async def lifespan(app:FastAPI):
    owned = not getattr(app.state,'container',None)
    container=getattr(app.state,'container',None) or await build_container(get_settings())
    app.state.container=container
    wake = asyncio.Event()
    cache = getattr(container, 'cache', None)
    watcher = (asyncio.create_task(watch_publications(cache,wake),name='snapshot-listener')
               if hasattr(getattr(cache,'client', None), 'pubsub') else None)
    reader=asyncio.create_task(snapshot_reader(container,wake),name='pet-snapshot-reader')
    warmer=asyncio.create_task(warm_conversations(container),name='conversation-pool-warmup')
    photos=asyncio.create_task(warm_photos(),name='local-photo-variants') if owned else None
    try:
        with exporter(getattr(container, 'settings', None)):
            yield
    finally:
        if watcher:
            watcher.cancel()
            with suppress(asyncio.CancelledError):await watcher
        reader.cancel()
        with suppress(asyncio.CancelledError):await reader
        warmer.cancel()
        with suppress(asyncio.CancelledError):await warmer
        if photos:
            photos.cancel()
            with suppress(asyncio.CancelledError):await photos
        await container.aclose()
