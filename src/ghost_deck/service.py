"""Long-lived Deck service: one process owns one store and publishes snapshots.

The service wraps the Phase 1 core (registry adapter, reconciler, lifecycle,
snapshot builder) for a single event loop. All store access happens on that
loop; individual SQLite operations touch a handful of rows and complete in
microseconds, so no thread offloading is needed.

Restrained polling: every poll first fingerprints the registry file's
metadata (mtime/ctime/size/inode/mode). Only a changed fingerprint triggers a
read + reconcile, so an untouched registry costs one ``stat`` per second.
A missing or malformed registry only degrades recorded health — the store
keeps serving its last-good state.

Publication is revision-driven. After any mutation (reconcile, retention
sweep, acknowledgement) the service rebuilds the complete snapshot with the
atomic :func:`ghost_deck.snapshot.build_snapshot` and publishes it only when
the revision actually moved. A registry touch that reconciles to no state
change therefore never emits a snapshot.

Waiters use re-fetch semantics instead of per-client queues: publishing swaps
in a fresh :class:`asyncio.Event` and sets the old one, and every waiter then
re-reads the single latest snapshot. A slow or dead SSE client can never
buffer unboundedly or block reconciliation — it simply skips intermediate
revisions and observes the newest complete snapshot when it catches up.

Logging is structured stdlib logging with counts, revisions, and UIDs only.
Handles, prompts, and raw registry content are never logged; the source
``task`` field is never even ingested (see :mod:`ghost_deck.registry`).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from .domain import RegistryHealth
from .lifecycle import AckResult, acknowledge, sweep
from .reconcile import reconcile
from .registry import load_registry
from .snapshot import Snapshot, build_snapshot
from .store import DeckStore

_LOG = logging.getLogger("ghost_deck.service")

#: Fingerprint sentinel: no poll has happened yet, so the first always reads.
_UNPOLLED: object = object()
#: Fingerprint sentinel: ``stat`` itself failed with a non-ENOENT error.
_UNREADABLE: object = object()


def _registry_fingerprint(path: Path) -> object:
    """Cheap metadata-only change detector for the registry file.

    ``ctime`` and ``mode`` are included so permission flips are noticed, and
    the inode catches atomic replace-by-rename writers even within one
    timestamp granule.
    """
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE
    return (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino, info.st_mode)


class DeckService:
    """Owns one :class:`DeckStore` and the current published snapshot."""

    def __init__(
        self,
        store: DeckStore,
        registry_path: Path,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._registry_path = registry_path
        self._clock = clock
        self._fingerprint: object = _UNPOLLED
        self._closed = False
        self._publish_event = asyncio.Event()
        # Serve last-good persisted state from the first moment, before any poll.
        self._snapshot = build_snapshot(store, clock())

    @property
    def snapshot(self) -> Snapshot:
        """The latest published complete snapshot (always atomic, last-good)."""
        return self._snapshot

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Mark the service as shutting down and wake every waiter."""
        self._closed = True
        self._wake()

    def _wake(self) -> None:
        event = self._publish_event
        self._publish_event = asyncio.Event()
        event.set()

    def publish_if_changed(self) -> bool:
        """Rebuild the snapshot; publish it only when the revision moved."""
        snapshot = build_snapshot(self._store, self._clock())
        if snapshot.revision == self._snapshot.revision:
            return False
        self._snapshot = snapshot
        self._wake()
        _LOG.info(
            "published snapshot revision=%d slots=%d registry=%s",
            snapshot.revision,
            len(snapshot.slots),
            snapshot.health.registry.value,
        )
        return True

    def poll_registry_once(self) -> bool:
        """One restrained poll step. Returns True when a snapshot was published.

        Reads and reconciles only when the registry fingerprint changed since
        the previous poll; a reconcile that changes nothing publishes nothing.
        """
        fingerprint = _registry_fingerprint(self._registry_path)
        if fingerprint == self._fingerprint:
            return False
        self._fingerprint = fingerprint
        read = load_registry(self._registry_path)
        result = reconcile(self._store, read, self._clock())
        if read.health is not RegistryHealth.OK:
            _LOG.warning(
                "registry %s; serving last-good state revision=%d",
                read.health.value,
                result.revision,
            )
        if not result.changed:
            return False
        return self.publish_if_changed()

    def sweep_once(self) -> tuple[str, ...]:
        """One retention sweep. Publishes only when something released."""
        released = sweep(self._store, self._clock())
        if released:
            _LOG.info("retention released %d session(s)", len(released))
            self.publish_if_changed()
        return released

    def acknowledge_session(self, uid: str) -> tuple[AckResult, int]:
        """Idempotent acknowledgement; publishes only on the first, mutating ack."""
        result = acknowledge(self._store, uid, self._clock())
        if result is AckResult.ACKNOWLEDGED:
            self.publish_if_changed()
        _LOG.info("ack uid=%s result=%s", uid, result.value)
        return result, self._snapshot.revision

    async def wait_for_newer(self, revision: int, timeout: float) -> Snapshot | None:
        """The published snapshot once newer than ``revision``, else ``None``.

        ``None`` means the timeout elapsed (heartbeat time) or the service is
        closing; callers re-check :attr:`closed`. Re-fetch semantics: waiters
        hold no queue and always observe the single latest snapshot.
        """
        event = self._publish_event
        if self._snapshot.revision <= revision and not self._closed:
            try:
                async with asyncio.timeout(timeout):
                    await event.wait()
            except TimeoutError:
                return None
        return self._snapshot if self._snapshot.revision > revision else None
