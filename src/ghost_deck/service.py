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
change therefore never emits a snapshot. Publication also *converges*: a
durable mutation is never rolled back because rendering failed — if a
snapshot build or publish attempt raises after a commit, the next periodic
tick observes that the store revision is ahead of the cached snapshot and
republishes, without requiring the source registry to change again.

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
        """Publish a rebuilt snapshot only when the durable revision moved.

        Governing invariant: whenever the store's committed revision is newer
        than the cached snapshot — because a reconcile, ack, or sweep just
        committed, or because an earlier publication attempt failed after its
        mutation committed — this call rebuilds the complete atomic snapshot
        and publishes it. When idle it costs one revision read, so every
        periodic tick can (and does) call it to converge publication.
        """
        if self._store.revision() == self._snapshot.revision:
            return False
        snapshot = build_snapshot(self._store, self._clock())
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
        The fingerprint advances only after a reconcile has committed, so a
        failed reconcile is retried on the next tick even if the source is
        untouched. Publication is then converged unconditionally: a durable
        revision left unpublished by an earlier failure (reconcile, ack, or
        sweep) is published now rather than waiting for the next source change.
        """
        fingerprint = _registry_fingerprint(self._registry_path)
        if fingerprint != self._fingerprint:
            read = load_registry(self._registry_path)
            result = reconcile(self._store, read, self._clock())
            self._fingerprint = fingerprint
            if read.health is not RegistryHealth.OK:
                _LOG.warning(
                    "registry %s; serving last-good state revision=%d",
                    read.health.value,
                    result.revision,
                )
        return self.publish_if_changed()

    def sweep_once(self) -> tuple[str, ...]:
        """One retention sweep. Publishes only when the revision moved."""
        released = sweep(self._store, self._clock())
        if released:
            _LOG.info("retention released %d session(s)", len(released))
        self.publish_if_changed()
        return released

    def acknowledge_session(self, uid: str) -> tuple[AckResult, int]:
        """Idempotent acknowledgement; a no-op ack never creates a revision.

        Publication piggybacks on :meth:`publish_if_changed`, so only the
        first, mutating ack emits an event; repeats find the revision already
        published and change nothing.
        """
        result = acknowledge(self._store, uid, self._clock())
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
