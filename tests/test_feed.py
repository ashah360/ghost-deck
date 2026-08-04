"""SSE feed against a real local aiohttp endpoint. No mocks, no blind sleeps.

Every test starts an actual loopback server whose ``/v1/stream`` handler is
scripted per scenario, runs the real :class:`SnapshotFeed` against it, and
waits on observable listener state with a bounded poll. Reconnect backoff
sleeps are injected and recorded so no test ever waits on a real backoff.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable

import aiohttp
import pytest
from aiohttp import web
from test_board import make_snapshot, make_view

from ghost_deck.domain import DeckStatus
from ghost_deck.mac.feed import SnapshotFeed, make_client_session
from ghost_deck.snapshot import Snapshot

TOKEN = "feed-test-token"
AUTH_VALUE = f"Bearer {TOKEN}"

StreamHandler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class Recorder:
    """Feed listener that just remembers what it was told."""

    def __init__(self) -> None:
        self.snapshots: list[Snapshot] = []
        self.downs: list[str] = []

    def feed_snapshot(self, snapshot: Snapshot) -> None:
        self.snapshots.append(snapshot)

    def feed_down(self, reason: str) -> None:
        self.downs.append(reason)

    @property
    def revisions(self) -> list[int]:
        return [snapshot.revision for snapshot in self.snapshots]


async def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached within timeout")


def snapshot_json(revision: int) -> str:
    return make_snapshot(make_view(1, DeckStatus.RUNNING), revision=revision).model_dump_json()


def sse_snapshot(revision: int) -> bytes:
    payload = snapshot_json(revision)
    return f"event: snapshot\nid: {revision}\ndata: {payload}\n\n".encode()


async def sse_response(request: web.Request) -> web.StreamResponse:
    assert request.headers.get("Authorization") == AUTH_VALUE
    response = web.StreamResponse()
    response.headers["Content-Type"] = "text/event-stream"
    await response.prepare(request)
    return response


async def hang() -> None:
    await asyncio.sleep(3600)


Serve = Callable[[StreamHandler], Awaitable[str]]


@pytest.fixture()
async def serve() -> AsyncIterator[Serve]:
    runners: list[web.AppRunner] = []

    async def _serve(handler: StreamHandler) -> str:
        app = web.Application()
        app.router.add_get("/v1/stream", handler)
        runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=0.25)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        assert runner.addresses
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    yield _serve

    for runner in reversed(runners):
        await runner.cleanup()


class FeedHarness:
    def __init__(self) -> None:
        self.listener = Recorder()
        self.sleeps: list[float] = []
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task[None] | None = None

    async def _sleep(self, delay: float) -> None:
        self.sleeps.append(delay)

    def start(self, base_url: str, *, stale_after: float = 30.0) -> None:
        feed = SnapshotFeed(
            base_url, TOKEN, self.listener, stale_after=stale_after, sleep=self._sleep
        )
        self._session = make_client_session()
        self._task = asyncio.get_running_loop().create_task(feed.run(self._session))

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._session is not None:
            await self._session.close()


@pytest.fixture()
async def harness() -> AsyncIterator[FeedHarness]:
    instance = FeedHarness()
    yield instance
    await instance.aclose()


# -- happy path -----------------------------------------------------------------


async def test_initial_snapshot_arrives_via_sse(serve: Serve, harness: FeedHarness) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(sse_snapshot(1))
        await hang()
        return response

    harness.start(await serve(handler))
    await wait_until(lambda: harness.listener.revisions == [1])
    assert harness.listener.downs == []


async def test_heartbeats_keep_liveness_but_never_touch_state(
    serve: Serve, harness: FeedHarness
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(sse_snapshot(1))
        for _ in range(6):
            await asyncio.sleep(0.1)
            await response.write(b": heartbeat\n\n")
        await response.write(sse_snapshot(2))
        await hang()
        return response

    # Six 0.1 s heartbeat gaps against a 0.5 s stale threshold: only a feed
    # whose liveness is refreshed by heartbeats survives to revision 2.
    harness.start(await serve(handler), stale_after=0.5)
    await wait_until(lambda: harness.listener.revisions == [1, 2])
    assert harness.listener.downs == []


async def test_only_strictly_newer_revisions_apply_within_a_connection(
    serve: Serve, harness: FeedHarness
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        for revision in (2, 2, 1, 3):
            await response.write(sse_snapshot(revision))
        await hang()
        return response

    harness.start(await serve(handler))
    await wait_until(lambda: 3 in harness.listener.revisions)
    assert harness.listener.revisions == [2, 3]


async def test_reconnect_accepts_the_current_snapshot_even_at_equal_revision(
    serve: Serve, harness: FeedHarness
) -> None:
    connections: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        connections.append(len(connections))
        response = await sse_response(request)
        await response.write(sse_snapshot(5))
        if len(connections) > 1:
            await hang()
        return response  # first connection ends after one event

    harness.start(await serve(handler))
    await wait_until(lambda: harness.listener.revisions == [5, 5])
    assert "stream-ended" in harness.listener.downs


async def test_backoff_resets_after_an_accepted_snapshot(
    serve: Serve, harness: FeedHarness
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(sse_snapshot(len(harness.listener.snapshots) + 1))
        return response  # every connection delivers one snapshot, then ends

    harness.start(await serve(handler))
    await wait_until(lambda: len(harness.listener.revisions) >= 3)
    assert harness.sleeps[:2] == [0.5, 0.5]  # progress keeps resetting the ladder


# -- failure visibility ------------------------------------------------------------


async def test_unauthorized_fails_visibly_with_bounded_backoff(
    serve: Serve, harness: FeedHarness
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.json_response({"error": "unauthorized"}, status=401)

    harness.start(await serve(handler))
    await wait_until(lambda: len(harness.listener.downs) >= 5)
    assert set(harness.listener.downs) == {"unauthorized"}
    assert harness.listener.snapshots == []
    assert harness.sleeps[:5] == [0.5, 1.0, 2.0, 4.0, 8.0]


async def test_backoff_is_capped(serve: Serve, harness: FeedHarness) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.json_response({"error": "unauthorized"}, status=401)

    harness.start(await serve(handler))
    await wait_until(lambda: len(harness.sleeps) >= 8)
    assert max(harness.sleeps) <= 15.0
    assert harness.sleeps[6:8] == [15.0, 15.0]


async def test_server_error_status_is_reported(serve: Serve, harness: FeedHarness) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.json_response({"error": "boom"}, status=500)

    harness.start(await serve(handler))
    await wait_until(lambda: "http-500" in harness.listener.downs)
    assert harness.listener.snapshots == []


async def test_malformed_snapshot_never_renders(serve: Serve, harness: FeedHarness) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(b"event: snapshot\ndata: {not json at all\n\n")
        await hang()
        return response

    harness.start(await serve(handler))
    await wait_until(lambda: "malformed-snapshot" in harness.listener.downs)
    assert harness.listener.snapshots == []


async def test_multiple_data_lines_are_malformed(serve: Serve, harness: FeedHarness) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        payload = snapshot_json(1)
        await response.write(f"event: snapshot\ndata: {payload}\ndata: {payload}\n\n".encode())
        await hang()
        return response

    harness.start(await serve(handler))
    await wait_until(lambda: "malformed-snapshot" in harness.listener.downs)
    assert harness.listener.snapshots == []


async def test_unexpected_event_name_is_refused(serve: Serve, harness: FeedHarness) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(f"event: delta\ndata: {snapshot_json(1)}\n\n".encode())
        await hang()
        return response

    harness.start(await serve(handler))
    await wait_until(lambda: "unexpected-event" in harness.listener.downs)
    assert harness.listener.snapshots == []


async def test_protocol_version_mismatch_is_refused(serve: Serve, harness: FeedHarness) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        payload = snapshot_json(1).replace('"protocol_version":1', '"protocol_version":99')
        await response.write(f"event: snapshot\ndata: {payload}\n\n".encode())
        await hang()
        return response

    harness.start(await serve(handler))
    await wait_until(lambda: "protocol-mismatch" in harness.listener.downs)
    assert harness.listener.snapshots == []


async def test_non_sse_content_type_is_a_protocol_mismatch(
    serve: Serve, harness: FeedHarness
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.json_response({"looks": "healthy"})

    harness.start(await serve(handler))
    await wait_until(lambda: "protocol-mismatch" in harness.listener.downs)
    assert harness.listener.snapshots == []


async def test_drip_fed_incomplete_line_goes_stale_on_schedule(
    serve: Serve, harness: FeedHarness
) -> None:
    """Bytes keep arriving but no line ever completes: socket progress must
    not count as liveness, and the feed must go stale on schedule."""

    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(sse_snapshot(1))
        try:
            while True:
                await response.write(b"d")  # one byte of a line that never ends
                await asyncio.sleep(0.05)
        except (ConnectionResetError, ConnectionError):
            return response

    harness.start(await serve(handler), stale_after=0.15)
    await wait_until(lambda: "stale" in harness.listener.downs)
    assert harness.listener.revisions[:1] == [1]


async def test_drip_fed_incomplete_event_block_goes_stale_on_schedule(
    serve: Serve, harness: FeedHarness
) -> None:
    """Complete lines keep arriving but the event block never terminates:
    only a complete block may refresh liveness."""

    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(sse_snapshot(1))
        await response.write(b"event: snapshot\n")
        try:
            while True:
                await response.write(b"id: 1\n")  # never the blank terminator
                await asyncio.sleep(0.05)
        except (ConnectionResetError, ConnectionError):
            return response

    harness.start(await serve(handler), stale_after=0.15)
    await wait_until(lambda: "stale" in harness.listener.downs)
    assert harness.listener.revisions[:1] == [1]
    assert "malformed-snapshot" not in harness.listener.downs  # never half-parsed


async def test_complete_heartbeat_blocks_refresh_the_semantic_deadline(
    serve: Serve, harness: FeedHarness
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = await sse_response(request)
        await response.write(sse_snapshot(1))
        for _ in range(6):
            await asyncio.sleep(0.1)
            await response.write(b": heartbeat\n\n")  # complete comment blocks
        await response.write(sse_snapshot(2))
        await hang()
        return response

    # 0.6 s of quiet traffic against a 0.2 s stale threshold: only complete
    # heartbeat blocks can be keeping this connection alive.
    harness.start(await serve(handler), stale_after=0.2)
    await wait_until(lambda: harness.listener.revisions == [1, 2])
    assert "stale" not in harness.listener.downs


async def test_stale_feed_is_detected_and_recovers_on_reconnect(
    serve: Serve, harness: FeedHarness
) -> None:
    connections: list[int] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        connections.append(len(connections))
        response = await sse_response(request)
        if len(connections) == 1:
            await response.write(sse_snapshot(1))
            await hang()  # no heartbeats: goes stale
        else:
            await response.write(sse_snapshot(2))
            await hang()
        return response

    harness.start(await serve(handler), stale_after=0.3)
    await wait_until(lambda: harness.listener.revisions == [1, 2])
    assert "stale" in harness.listener.downs


async def test_token_is_sent_but_never_logged(
    serve: Serve, harness: FeedHarness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    async def handler(request: web.Request) -> web.StreamResponse:
        # sse_response asserts the Authorization header carries the token.
        response = await sse_response(request)
        await response.write(sse_snapshot(1))
        await hang()
        return response

    harness.start(await serve(handler))
    await wait_until(lambda: harness.listener.revisions == [1])
    assert TOKEN not in caplog.text
