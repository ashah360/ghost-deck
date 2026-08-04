"""Loopback HTTP transport for Ghost Deck snapshots.

Dependency note: aiohttp is the one deliberately added web dependency. The
Deck needs a long-lived HTTP/1.1 server with backpressure-aware streaming
writes for SSE; hand-rolling that on asyncio streams means reimplementing
chunked framing, keep-alive, partial-write and disconnect handling — exactly
the brittle parts. aiohttp is small, mature, and fully typed, and no
framework stack (routing DSLs, dependency injection, OpenAPI) comes with it.

Transport decision for v1: the server binds ``127.0.0.1`` only. The Mac
reaches it through a supervised SSH local forward; there is no TLS, public
bind, or generic networking abstraction here.

Endpoints (all bearer-authenticated, all ``Cache-Control: no-store``):

- ``GET /v1/snapshot`` — the complete atomic snapshot as JSON.
- ``GET /v1/stream`` — SSE: a full ``snapshot`` event immediately on connect
  and whenever the revision changes, heartbeat comments while quiet. Deltas
  are never invented; every event is a complete snapshot.
- ``POST /v1/sessions/{uid}/ack`` — idempotent acknowledgement.
- ``GET /v1/health`` — protocol/revision plus service and source status.

Request bodies are bounded by ``client_max_size`` (the API accepts no
meaningful body), and a small runner shutdown timeout bounds how long
lingering connections can delay shutdown.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from collections.abc import Callable
from pathlib import Path

from aiohttp import web
from aiohttp.typedefs import Handler, Middleware

from .auth import token_matches
from .lifecycle import AckResult
from .service import DeckService
from .snapshot import Snapshot
from .store import DeckStore

_LOG = logging.getLogger("ghost_deck.server")

#: v1 binds loopback only; reached from the Mac via a supervised SSH forward.
HOST = "127.0.0.1"
DEFAULT_PORT = 8642
DEFAULT_POLL_INTERVAL = 1.0
DEFAULT_SWEEP_INTERVAL = 60.0
DEFAULT_HEARTBEAT_INTERVAL = 15.0

#: The API accepts no meaningful request body; bound it tightly.
_MAX_REQUEST_BYTES = 1024
#: How long shutdown waits for lingering (SSE) connections before dropping
#: them. Reconnecting clients receive the full current snapshot anyway.
_SHUTDOWN_TIMEOUT = 2.0

SERVICE_KEY: web.AppKey[DeckService] = web.AppKey("deck_service", DeckService)
HEARTBEAT_KEY: web.AppKey[float] = web.AppKey("deck_heartbeat", float)

_ACK_HTTP_STATUS: dict[AckResult, int] = {
    AckResult.ACKNOWLEDGED: 200,
    AckResult.ALREADY_ACKNOWLEDGED: 200,
    AckResult.NOT_TERMINAL: 409,
    AckResult.NOT_ACTIVE: 404,
}


def _unauthorized() -> web.Response:
    # One identical response for missing, malformed, and wrong credentials.
    return web.json_response(
        {"error": "unauthorized"},
        status=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _make_guard(token: str) -> Middleware:
    @web.middleware
    async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
        """Bearer auth on every route (known or not) plus ``no-store`` everywhere."""
        if not token_matches(request.headers.get("Authorization"), token):
            response: web.StreamResponse = _unauthorized()
        else:
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                exc.headers["Cache-Control"] = "no-store"
                raise
        if not response.prepared:
            response.headers["Cache-Control"] = "no-store"
        return response

    return guard


async def _get_snapshot(request: web.Request) -> web.Response:
    service = request.app[SERVICE_KEY]
    return web.Response(
        text=service.snapshot.model_dump_json(),
        content_type="application/json",
    )


async def _get_health(request: web.Request) -> web.Response:
    service = request.app[SERVICE_KEY]
    snapshot = service.snapshot
    return web.json_response(
        {
            "service": "ok",
            "protocol_version": snapshot.protocol_version,
            "revision": snapshot.revision,
            "registry": snapshot.health.registry.value,
        }
    )


async def _post_ack(request: web.Request) -> web.Response:
    # Drain the (empty) body so client_max_size is enforced even for
    # clients that send one anyway.
    await request.read()
    service = request.app[SERVICE_KEY]
    uid = request.match_info["uid"]
    result, revision = service.acknowledge_session(uid)
    return web.json_response(
        {"uid": uid, "result": result.value, "revision": revision},
        status=_ACK_HTTP_STATUS[result],
    )


async def _write_snapshot_event(response: web.StreamResponse, snapshot: Snapshot) -> None:
    payload = snapshot.model_dump_json()  # single line by construction
    await response.write(f"event: snapshot\nid: {snapshot.revision}\ndata: {payload}\n\n".encode())


async def _get_stream(request: web.Request) -> web.StreamResponse:
    """SSE: full snapshot on connect and on every revision change.

    No per-client queue exists: each wakeup re-fetches the single latest
    snapshot, so a slow client only skips intermediate revisions and can
    never block reconciliation or other clients.
    """
    service = request.app[SERVICE_KEY]
    heartbeat = request.app[HEARTBEAT_KEY]
    response = web.StreamResponse()
    response.headers["Content-Type"] = "text/event-stream"
    response.headers["Cache-Control"] = "no-store"
    await response.prepare(request)
    try:
        current = service.snapshot
        await _write_snapshot_event(response, current)
        last_sent = current.revision
        while not service.closed:
            newer = await service.wait_for_newer(last_sent, timeout=heartbeat)
            if service.closed:
                break
            if newer is None:
                await response.write(b": heartbeat\n\n")
            else:
                await _write_snapshot_event(response, newer)
                last_sent = newer.revision
        await response.write_eof()
    except ConnectionError:
        # Client went away; nothing to clean up beyond ending the handler.
        _LOG.debug("SSE client disconnected")
    return response


def build_app(service: DeckService, token: str, *, heartbeat: float) -> web.Application:
    app = web.Application(
        middlewares=[_make_guard(token)],
        client_max_size=_MAX_REQUEST_BYTES,
    )
    app[SERVICE_KEY] = service
    app[HEARTBEAT_KEY] = heartbeat
    app.add_routes(
        [
            web.get("/v1/snapshot", _get_snapshot),
            web.get("/v1/stream", _get_stream),
            web.post("/v1/sessions/{uid}/ack", _post_ack),
            web.get("/v1/health", _get_health),
        ]
    )
    return app


async def _run_every(interval: float, step: Callable[[], object], stopping: asyncio.Event) -> None:
    """Run ``step`` now and then every ``interval`` seconds until stopped.

    A failing step is logged and retried next tick: a transient store or
    filesystem error must not silently kill polling while the process keeps
    serving stale state.
    """
    while not stopping.is_set():
        try:
            step()
        except Exception:
            _LOG.exception("periodic step %s failed; retrying next tick", step.__name__)
        try:
            async with asyncio.timeout(interval):
                await stopping.wait()
        except TimeoutError:
            continue


class DeckServer:
    """Handle for one running Deck server: site, service, background loops."""

    def __init__(
        self,
        service: DeckService,
        runner: web.AppRunner,
        tasks: tuple[asyncio.Task[None], ...],
        stopping: asyncio.Event,
    ) -> None:
        self.service = service
        self._runner = runner
        self._tasks = tasks
        self._stopping = stopping
        self._stopped = False

    @property
    def port(self) -> int:
        addresses = self._runner.addresses
        assert addresses, "server not started"
        return int(addresses[0][1])

    async def stop(self) -> None:
        """Graceful shutdown: wake SSE clients, stop loops, close the site."""
        if self._stopped:
            return
        self._stopped = True
        self.service.close()
        self._stopping.set()
        await asyncio.gather(*self._tasks)
        await self._runner.cleanup()


async def start_server(
    *,
    store: DeckStore,
    registry_path: Path,
    token: str,
    port: int = DEFAULT_PORT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    sweep_interval: float = DEFAULT_SWEEP_INTERVAL,
    heartbeat: float = DEFAULT_HEARTBEAT_INTERVAL,
    clock: Callable[[], float] = time.time,
) -> DeckServer:
    """Start the loopback server plus poll/sweep loops. Caller owns the store."""
    service = DeckService(store, registry_path, clock=clock)
    # Bring state current before accepting the first request.
    service.poll_registry_once()
    service.sweep_once()

    runner = web.AppRunner(
        build_app(service, token, heartbeat=heartbeat),
        shutdown_timeout=_SHUTDOWN_TIMEOUT,
    )
    try:
        await runner.setup()
        site = web.TCPSite(runner, HOST, port)
        await site.start()
    except BaseException:
        # A failed bind (port in use, etc.) must not leak the runner or its
        # app; cleanup is safe on a partially set-up runner.
        await runner.cleanup()
        raise

    stopping = asyncio.Event()
    tasks = (
        asyncio.create_task(
            _run_every(poll_interval, service.poll_registry_once, stopping),
            name="deck-registry-poll",
        ),
        asyncio.create_task(
            _run_every(sweep_interval, service.sweep_once, stopping),
            name="deck-retention-sweep",
        ),
    )
    return DeckServer(service, runner, tasks, stopping)


async def serve_until_signal(
    *,
    store: DeckStore,
    registry_path: Path,
    token: str,
    port: int,
    poll_interval: float,
    sweep_interval: float,
    heartbeat: float,
) -> int:
    """Run the server until SIGINT/SIGTERM, then shut down cleanly."""
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    server: DeckServer | None = None
    try:
        server = await start_server(
            store=store,
            registry_path=registry_path,
            token=token,
            port=port,
            poll_interval=poll_interval,
            sweep_interval=sweep_interval,
            heartbeat=heartbeat,
        )
        _LOG.info("serving on http://%s:%d (loopback only)", HOST, server.port)
        await stop.wait()
        _LOG.info("shutdown signal received")
    finally:
        # Startup failures land here too: the signal handlers registered
        # above are always removed, and a started server is always stopped.
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)
        if server is not None:
            await server.stop()
    _LOG.info("shutdown complete")
    return 0
