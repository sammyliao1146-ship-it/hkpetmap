"""Private Prometheus registry. Call sites provide constant names and bounded label values."""
from contextlib import contextmanager
from functools import lru_cache
from time import perf_counter

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server

REGISTRY = CollectorRegistry()
BUCKETS = (.001, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300)


@lru_cache(maxsize=None)
def _metric(kind, name, keys):
    options = {'buckets': BUCKETS} if kind is Histogram else {}
    return kind('hkpet_' + name, name.replace('_', ' '), keys, registry=REGISTRY, **options)


def _series(kind, name, labels):
    metric = _metric(kind, name, tuple(sorted(labels)))
    return metric.labels(**labels) if labels else metric


def inc(name, amount=1, **labels):
    _series(Counter, name, labels).inc(amount)


def observe(name, seconds, **labels):
    _series(Histogram, name, labels).observe(seconds)


def gauge(name, value, **labels):
    _series(Gauge, name, labels).set(value)


@contextmanager
def measure(name, **labels):
    start = perf_counter()
    try:
        yield
    finally:
        observe(name, perf_counter() - start, **labels)


@contextmanager
def exporter(settings):
    """One internal listener per process. Never mount monitoring on the public API."""
    port = getattr(settings, 'metrics_port', 0)
    if not port:
        yield
        return
    server, thread = start_http_server(port, addr=settings.metrics_host, registry=REGISTRY)
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class HTTPMetricsMiddleware:
    """Include streaming bodies, admission failures and unmatched URLs without logging IDs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        start = perf_counter()
        status = 500

        async def forward(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            await self.app(scope, receive, forward)
        finally:
            route = getattr(scope.get('route'), 'path', 'unmatched')
            inc('http_requests', route=route, status=str(status))
            observe('http_duration_seconds', perf_counter() - start)
