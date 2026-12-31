"""Turn admission and per-provider protection shared by chat and the outing planner."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import httpx
from fastapi import HTTPException
from openai import DefaultAsyncHttpxClient

from backend.app.config.llm_quota import ModelQuota, refusal
from backend.app.observability.metrics import gauge, inc, observe


# Match the transport selected by the installed SDK, including exception types.
if issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
    provider_http = httpx
else:
    import httpx2 as provider_http


class Breaker:
    """Single event loop, one half-open probe. Stale replies cannot close a newer circuit."""
    def __init__(self, settings):
        self.threshold = settings.llm_failure_threshold
        self.cooldown = settings.llm_cooldown_seconds
        self.failures = self.generation = 0
        self.until = 0
        self.probing = False

    def enter(self):
        if self.until:
            remaining = self.until - time.monotonic()
            if remaining > 0 or self.probing:
                raise refusal('open', remaining)
            self.probing = True
        return self.generation

    def finish(self, generation, failed):
        if generation != self.generation:
            return
        probe = self.probing
        self.probing = False
        if failed is None:  # Cancellation or local quota rejection never trips the circuit.
            return
        if not failed:
            self.failures = self.until = 0
        else:
            self.failures += 1
            if probe or self.failures >= self.threshold:
                self.until = time.monotonic() + self.cooldown
                self.generation += 1
                inc('llm_circuit_trips')


class ModelGuard:
    def __init__(self, cache, settings):
        self.quota = ModelQuota(cache, settings)
        self.circuits = {}

    def circuit(self, host):
        if host not in self.circuits:
            self.circuits[host] = Breaker(self.quota.settings)
        return self.circuits[host]


@dataclass
class Turn:
    guard: ModelGuard
    rejection: HTTPException | None = None
    provider_unavailable: bool = False


_current: ContextVar[Turn | None] = ContextVar('model_turn', default=None)


@asynccontextmanager
async def model_slot(container, request):
    gate = container.llm_gate.slot(degraded=getattr(request.state, 'rate_limited', False))
    guard = getattr(container, 'llm_guard', None)
    if guard is None:  # Standalone consumers with just an LLMGate.
        async with gate as full:
            yield full
        return
    identity = getattr(request.state, 'llm_identity', 'unknown')
    async with guard.quota.lease(identity), gate as full:
        inc('llm_lanes', lane='full' if full else 'light')
        turn = Turn(guard)
        token = _current.set(turn)
        try:
            yield full
        except Exception as exc:
            # SDKs may wrap a transport refusal as APIConnectionError or a generic 502.
            if turn.rejection is not None and turn.rejection is not exc:
                raise turn.rejection from exc
            raise
        finally:
            _current.reset(token)


def provider_unavailable():
    turn = _current.get()
    return bool(turn and turn.provider_unavailable)


def estimate(request, default_output):
    # Include tool schemas, history and context. This is a reservation, not a tokenizer.
    raw = request.content
    try:
        body = json.loads(raw)
        output = body.get('max_output_tokens') or body.get('max_completion_tokens') or default_output
        output = int(output)
    except (ValueError, TypeError, AttributeError):
        output = default_output
    return (len(raw) + 2) // 3 + max(1, output)


async def settle(response, quota, reserved):
    if not response.is_success or 'text/event-stream' in response.headers.get('content-type', ''):
        return
    try:
        await response.aread()
        usage = response.json().get('usage') or {}
        incoming = int(usage.get('input_tokens', usage.get('prompt_tokens', 0)))
        outgoing = int(usage.get('output_tokens', usage.get('completion_tokens', 0)))
        actual = int(usage.get('total_tokens') or incoming + outgoing)
    except (ValueError, TypeError, AttributeError):
        return
    if min(incoming, outgoing) < 0 or actual < 1:
        return
    inc('llm_tokens', incoming, kind='input')
    inc('llm_tokens', outgoing, kind='output')
    await quota.charge(actual - reserved, settle=True)


def _finish(turn, circuit, generation, failed, started):
    circuit.finish(generation, failed)
    gauge('llm_circuit_open', int(any(b.until for b in turn.guard.circuits.values())))
    if started is not None:
        observe('llm_provider_seconds', time.monotonic() - started)


class GuardedStream(provider_http.AsyncByteStream):
    """Keep the circuit probe until EOF. Never leave a timeout active across a yield."""
    def __init__(self, stream, turn, circuit, generation, started, deadline):
        self.stream, self.turn, self.circuit = stream, turn, circuit
        self.generation, self.started, self.deadline = generation, started, deadline
        self.done = False

    def finish(self, failed):
        if self.done:
            return
        self.done = True
        if failed is not None:
            self.turn.provider_unavailable = failed
            inc('llm_requests', outcome='error' if failed else 'success')
        _finish(self.turn, self.circuit, self.generation, failed, self.started)

    async def __aiter__(self):
        it = aiter(self.stream)
        try:
            while True:
                try:
                    if asyncio.get_running_loop().time() >= self.deadline:
                        raise TimeoutError
                    async with asyncio.timeout_at(self.deadline):
                        chunk = await anext(it)
                except StopAsyncIteration:
                    self.finish(False)
                    return
                yield chunk
        except (provider_http.TransportError, TimeoutError):
            self.finish(True)
            raise
        finally:
            self.finish(None)  # A consumer cancellation must release a half-open probe.

    async def aclose(self):
        self.finish(None)
        await self.stream.aclose()


class GuardedHTTPClient(DefaultAsyncHttpxClient):
    """Check outbound calls including nested SDK/tool calls, even with tracing disabled."""

    async def send(self, request, **kwargs):
        turn = _current.get()
        if not turn or request.method != 'POST':
            return await super().send(request, **kwargs)
        guard = turn.guard
        circuit = guard.circuit(request.url.host)
        generation = started = None
        failed = None
        try:
            generation = circuit.enter()
            reserved = estimate(request, guard.quota.settings.llm_output_reserve)
            await guard.quota.charge(reserved)
            started = time.monotonic()
            deadline = asyncio.get_running_loop().time() + guard.quota.settings.llm_call_timeout_seconds
            async with asyncio.timeout_at(deadline):
                response = await super().send(request, **kwargs)
                if (response.is_success and not response.is_stream_consumed and
                        'text/event-stream' in response.headers.get('content-type', '').lower()):
                    response.stream = GuardedStream(response.stream, turn, circuit, generation, started, deadline)
                    generation = None  # Stream now owns accounting and probe release.
                    return response
                failed = response.status_code in (408, 429) or response.is_server_error
                turn.provider_unavailable = failed
                await settle(response, guard.quota, reserved)
            inc('llm_requests', outcome='success' if response.is_success else 'error')
            return response
        except HTTPException as exc:
            turn.provider_unavailable = generation is None
            turn.rejection = exc
            raise
        except (provider_http.TransportError, TimeoutError):
            failed = turn.provider_unavailable = True
            inc('llm_requests', outcome='error')
            raise
        finally:
            if generation is not None:
                _finish(turn, circuit, generation, failed, started)
