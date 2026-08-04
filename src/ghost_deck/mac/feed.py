"""Authenticated SSE snapshot feed for the Mac client.

One long-lived aiohttp GET against the server's ``/v1/stream``, consuming
the package's own :class:`ghost_deck.snapshot.Snapshot` models — there is no
separate wire copy to drift. The feed applies only snapshots that carry the
supported protocol version, and within one connection only strictly newer
revisions; a fresh connection (process start or network reconnect) always
accepts the server's current snapshot even when its revision equals the last
one this process saw, because a reconnect is exactly when cached state must
be re-proven rather than assumed.

Liveness and failure are explicit, never optimistic:

- Every event must be ``event: snapshot`` with a single bounded ``data``
  line. Heartbeat comment blocks refresh liveness but never touch state.
- Liveness is *semantic*, not socket progress: each read is bounded by
  ``asyncio.timeout(stale_after)`` around one **complete** SSE block, so
  only a finished snapshot event or a finished heartbeat comment refreshes
  the deadline. A server (or broken middlebox) dripping bytes of a line or
  block that never completes goes stale on schedule.
- 401, a non-SSE response, an unexpected event name, a protocol-version
  mismatch, and a malformed snapshot all end the connection with a named
  reason. The listener hears about every failed cycle, so the board renders
  disconnected instead of plausible stale state.

Reconnects use bounded exponential backoff (reset after any accepted
snapshot). There are no queues at all: each accepted snapshot is handed to
the listener synchronously, and the newest complete snapshot always wins.

The bearer token is held in memory and written only into the
``Authorization`` header — never logged, never part of a URL.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aiohttp
from pydantic import ValidationError

from ..domain import PROTOCOL_VERSION
from ..snapshot import Snapshot

_LOG = logging.getLogger("ghost_deck.mac.feed")

#: Server heartbeats default to 15 s; three misses is decisively stale.
DEFAULT_STALE_AFTER = 45.0
DEFAULT_CONNECT_TIMEOUT = 10.0
#: Reconnect backoff: 0.5 s doubling to a 15 s ceiling.
BACKOFF_INITIAL = 0.5
BACKOFF_CAP = 15.0

#: One SSE line must fit this buffer; a snapshot is a single JSON line by
#: server construction (~400 bytes per slot, so 1 MiB is thousands of slots).
SSE_READ_BUFSIZE = 1024 * 1024


def make_client_session() -> aiohttp.ClientSession:
    """A session sized for bounded one-line snapshot reads."""
    return aiohttp.ClientSession(read_bufsize=SSE_READ_BUFSIZE)


class FeedListener(Protocol):
    """Where accepted snapshots and link-down transitions are delivered."""

    def feed_snapshot(self, snapshot: Snapshot) -> None: ...

    def feed_down(self, reason: str) -> None: ...


class _ProtocolFailure(Exception):
    """The stream violated the snapshot contract; carries the named reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SnapshotFeed:
    """One resilient SSE consumer. ``run`` loops until cancelled."""

    def __init__(
        self,
        base_url: str,
        token: str,
        listener: FeedListener,
        *,
        stale_after: float = DEFAULT_STALE_AFTER,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        backoff_initial: float = BACKOFF_INITIAL,
        backoff_cap: float = BACKOFF_CAP,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._url = base_url.rstrip("/") + "/v1/stream"
        self._headers = {"Authorization": f"Bearer {token}"}
        self._listener = listener
        self._stale_after = stale_after
        self._connect_timeout = connect_timeout
        self._backoff_initial = backoff_initial
        self._backoff_cap = backoff_cap
        self._sleep = sleep

    async def run(self, session: aiohttp.ClientSession) -> None:
        """Stream forever, reconnecting with bounded backoff, until cancelled."""
        failures = 0
        while True:
            reason, progressed = await self._stream_once(session)
            if progressed:
                failures = 0
            _LOG.warning("feed down: %s", reason)
            self._listener.feed_down(reason)
            delay = min(self._backoff_cap, self._backoff_initial * (2 ** min(failures, 16)))
            failures += 1
            await self._sleep(delay)

    async def _stream_once(self, session: aiohttp.ClientSession) -> tuple[str, bool]:
        """One connection lifetime. Returns (down reason, accepted anything)."""
        # Per-connection revision gate: the first snapshot of a connection is
        # always accepted; after that only strictly newer revisions apply.
        last_applied: int | None = None
        progressed = False
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=self._connect_timeout)
        try:
            async with session.get(self._url, headers=self._headers, timeout=timeout) as resp:
                if resp.status == 401:
                    _LOG.error("server rejected the bearer token (401); check the token file")
                    return "unauthorized", progressed
                if resp.status != 200:
                    return f"http-{resp.status}", progressed
                if resp.content_type != "text/event-stream":
                    _LOG.error("expected text/event-stream, got %s", resp.content_type)
                    return "protocol-mismatch", progressed
                while True:
                    try:
                        # Semantic liveness: the deadline covers one *complete*
                        # block. Bytes trickling in without ever finishing a
                        # line or block do not refresh anything.
                        async with asyncio.timeout(self._stale_after):
                            block = await _read_sse_block(resp)
                    except TimeoutError:
                        return "stale", progressed
                    if block is None:
                        return "stream-ended", progressed
                    if block.comment:
                        continue  # heartbeat: liveness only, never state
                    snapshot = _parse_snapshot_event(block)
                    if last_applied is not None and snapshot.revision <= last_applied:
                        _LOG.debug("duplicate revision %d suppressed", snapshot.revision)
                        continue
                    last_applied = snapshot.revision
                    progressed = True
                    _LOG.info(
                        "snapshot revision=%d slots=%d registry=%s",
                        snapshot.revision,
                        len(snapshot.slots),
                        snapshot.health.registry.value,
                    )
                    self._listener.feed_snapshot(snapshot)
        except _ProtocolFailure as exc:
            return exc.reason, progressed
        except aiohttp.ClientError as exc:
            # Includes connect timeouts (ServerTimeoutError): checked before
            # TimeoutError so only semantic block deadlines read as "stale".
            return f"connect-failed ({type(exc).__name__})", progressed
        except TimeoutError:
            return "stale", progressed
        except ValueError:
            # aiohttp raises ValueError when a line exceeds the read buffer:
            # the bounded-one-line contract was violated.
            return "oversized-line", progressed


class _SseBlock:
    """One parsed SSE block: either a comment or a set of fields."""

    def __init__(self) -> None:
        self.comment = False
        self.event: str | None = None
        self.data: list[str] = []

    @property
    def empty(self) -> bool:
        return not self.comment and self.event is None and not self.data


async def _read_sse_block(resp: aiohttp.ClientResponse) -> _SseBlock | None:
    """The next complete block off the stream, or ``None`` on a clean EOF."""
    block = _SseBlock()
    while True:
        raw = await resp.content.readline()
        if not raw:
            return None if block.empty else block
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if block.empty:
                continue
            return block
        if line.startswith(":"):
            block.comment = True
            continue
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            block.event = value
        elif name == "data":
            block.data.append(value)
        # Other fields (id, retry) are protocol chrome; ignored.


def _parse_snapshot_event(block: _SseBlock) -> Snapshot:
    """A validated snapshot from one event block, or a named failure."""
    if block.event != "snapshot":
        raise _ProtocolFailure("unexpected-event")
    if len(block.data) != 1:
        # The server writes exactly one JSON line per event.
        raise _ProtocolFailure("malformed-snapshot")
    try:
        snapshot = Snapshot.model_validate_json(block.data[0])
    except ValidationError as exc:
        raise _ProtocolFailure("malformed-snapshot") from exc
    if snapshot.protocol_version != PROTOCOL_VERSION:
        _LOG.error(
            "snapshot protocol version %d is not the supported %d",
            snapshot.protocol_version,
            PROTOCOL_VERSION,
        )
        raise _ProtocolFailure("protocol-mismatch")
    return snapshot
