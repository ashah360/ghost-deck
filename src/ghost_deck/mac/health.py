"""Durable Mac client health file: the watchdog's only view of the controller.

LEDs freeze when the controller process dies, so liveness must be observable
*outside* that process. The controller publishes one tiny versioned JSON
document — heartbeat plus coarse state — that the independent menu-bar
watchdog polls. The file is the whole contract between the two processes;
there is no socket, no queue, and no shared memory.

The document is deliberately boring: schema version, pid, heartbeat
timestamp, client/feed/pad/tunnel state, the current bank, the last snapshot
revision, and the last non-secret error string. It never carries the bearer
token, prompts, repo paths or handles, session ids, raw snapshots, the SSH
destination, or a Cursor ``bcId`` — a world-readable copy of this file must
be harmless.

Writes follow the same privacy discipline as the token and bank files: a
directory this module creates is born ``0700``, the file is written ``0600``
via a same-directory temp file and atomic rename (so permissions survive
every replacement and a reader can never observe a torn document), and a
pre-existing parent is never chmodded. A failed write is logged and survived;
health reporting must never take the board down.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from .board import bank_label
from .tunnel import TunnelState

_LOG = logging.getLogger("ghost_deck.mac.health")

#: Health document schema version — versioned independently of the snapshot
#: protocol, because the watchdog and the controller ship together but must
#: fail closed if they ever drift.
HEALTH_VERSION = 1

#: The controller refreshes the heartbeat at least this often; state changes
#: are additionally written immediately. The watchdog's 8-second staleness
#: threshold sits far above this cadence.
HEARTBEAT_INTERVAL = 1.0


def ghost_deck_support_dir() -> Path:
    """The Mac client's app-owned data directory (macOS-native location)."""
    return Path.home() / "Library" / "Application Support" / "Ghost Deck"


def default_health_path() -> Path:
    return ghost_deck_support_dir() / "health.json"


class ClientState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"


class LinkState(StrEnum):
    UP = "up"
    DOWN = "down"


class TunnelHealth(StrEnum):
    """Tunnel state as published: the supervisor's vocabulary plus disabled."""

    DISABLED = "disabled"
    STARTING = "starting"
    UP = "up"
    DOWN = "down"
    STOPPED = "stopped"

    @classmethod
    def from_tunnel(cls, state: TunnelState) -> TunnelHealth:
        return cls(state.value)


class MacHealth(BaseModel):
    """One complete health document. Frozen; exactly these fields.

    ``extra='forbid'`` keeps the schema exact in both directions: the
    watchdog rejects documents carrying anything beyond this contract, and
    the timestamp must be a finite, non-negative epoch — ``NaN``/infinite
    heartbeats would otherwise defeat every staleness comparison.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    health_version: int
    pid: int = Field(ge=0)
    updated_at: float = Field(ge=0, allow_inf_nan=False)
    client: ClientState
    feed: LinkState
    feed_reason: str | None
    pad: LinkState
    tunnel: TunnelHealth
    bank: int
    bank_label: str
    revision: int | None
    last_error: str | None


class HealthSink(Protocol):
    """Where the publisher sends documents; the atomic file writer in prod."""

    def write(self, health: MacHealth) -> bool: ...


class HealthWriter:
    """Atomic private writes of one health document to one path."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def write(self, health: MacHealth) -> bool:
        """Persist ``health`` atomically. Failure is logged, never raised.

        The temp inode is fresh, unpredictable, and same-directory
        (``mkstemp``: ``O_CREAT|O_EXCL``, so a pre-planted file or symlink
        at any guessable name can neither leak the mode nor redirect the
        write), explicitly ``fchmod``'d to ``0600`` before content is
        written, and unlinked on every failure path. The atomic replace
        keeps those permissions on the final path even when replacing a
        tampered or symlinked ``health.json``. A pre-existing parent
        directory is never chmodded.
        """
        try:
            directory = self._path.parent
            try:
                directory.mkdir(mode=0o700, parents=True)
            except FileExistsError:
                pass
            else:
                os.chmod(directory, 0o700)
            fd, tmp_name = tempfile.mkstemp(prefix=self._path.name + ".", dir=directory)
            try:
                try:
                    os.fchmod(fd, 0o600)
                    os.write(fd, (health.model_dump_json() + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
                os.replace(tmp_name, self._path)
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            _LOG.warning("could not write the health file: %s; continuing", exc)
            return False
        return True


class HealthPublisher:
    """The controller-side owner of current health state.

    All setters run on the event loop; each writes immediately when the
    value actually changed. :meth:`run` is the heartbeat loop: it rewrites
    the document every :data:`HEARTBEAT_INTERVAL` so ``updated_at`` keeps
    advancing even when nothing else does. :meth:`publish_stopped` writes
    the terminal document exactly once, after which nothing else writes.
    """

    def __init__(
        self,
        writer: HealthSink,
        *,
        tunnel: TunnelHealth = TunnelHealth.DISABLED,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        pid: int | None = None,
    ) -> None:
        self._writer = writer
        self._heartbeat_interval = heartbeat_interval
        self._clock = clock
        self._sleep = sleep
        self._pid = pid if pid is not None else os.getpid()
        self._client = ClientState.STARTING
        self._feed = LinkState.DOWN
        self._feed_reason: str | None = None
        self._pad = LinkState.DOWN
        self._tunnel = tunnel
        self._bank = 0
        self._bank_label = bank_label(0)
        self._revision: int | None = None
        self._last_error: str | None = None
        self._error_from_tunnel = False
        self._finished = False

    def current(self) -> MacHealth:
        """The document that would be written right now."""
        return MacHealth(
            health_version=HEALTH_VERSION,
            pid=self._pid,
            updated_at=self._clock(),
            client=self._client,
            feed=self._feed,
            feed_reason=self._feed_reason,
            pad=self._pad,
            tunnel=self._tunnel,
            bank=self._bank,
            bank_label=self._bank_label,
            revision=self._revision,
            last_error=self._last_error,
        )

    # -- state transitions (each writes immediately when changed) ------------------

    def set_client(self, state: ClientState) -> None:
        if self._client is not state:
            self._client = state
            self._publish()

    def set_feed_up(self, revision: int) -> None:
        if self._feed is not LinkState.UP or self._feed_reason is not None:
            self._feed = LinkState.UP
            self._feed_reason = None
            self._revision = revision
            self._publish()
        elif self._revision != revision:
            self._revision = revision
            self._publish()

    def set_feed_down(self, reason: str) -> None:
        if self._feed is not LinkState.DOWN or self._feed_reason != reason:
            self._feed = LinkState.DOWN
            self._feed_reason = reason
            self._publish()

    def set_pad(self, up: bool) -> None:
        state = LinkState.UP if up else LinkState.DOWN
        if self._pad is not state:
            self._pad = state
            self._publish()

    def set_tunnel(self, state: TunnelState, *, error: str | None = None) -> None:
        health_state = TunnelHealth.from_tunnel(state)
        changed = self._tunnel is not health_state
        if error is not None:
            if self._last_error != error:
                self._last_error = error
                changed = True
            self._error_from_tunnel = True
        elif health_state is TunnelHealth.UP and self._error_from_tunnel:
            # A confirmed up transition retires the tunnel's own stale
            # failure — but never an error some other subsystem reported.
            self._last_error = None
            self._error_from_tunnel = False
            changed = True
        if changed:
            self._tunnel = health_state
            self._publish()

    def set_bank(self, bank: int, label: str) -> None:
        if self._bank != bank or self._bank_label != label:
            self._bank = bank
            self._bank_label = label
            self._publish()

    def set_error(self, message: str) -> None:
        self._error_from_tunnel = False
        if self._last_error != message:
            self._last_error = message
            self._publish()

    # -- heartbeat and shutdown -----------------------------------------------------

    async def run(self) -> None:
        """Rewrite the document on a steady cadence until cancelled."""
        sleep = self._sleep if self._sleep is not None else asyncio.sleep
        while not self._finished:
            await sleep(self._heartbeat_interval)
            self._publish()

    def publish_stopped(self, *, exit_code: int) -> None:
        """The one terminal write: ``stopped`` on success, ``failed`` otherwise."""
        if self._finished:
            return
        self._client = ClientState.STOPPED if exit_code == 0 else ClientState.FAILED
        self._publish()
        self._finished = True

    def _publish(self) -> None:
        if self._finished:
            return
        self._writer.write(self.current())
