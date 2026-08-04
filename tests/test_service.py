"""Service loop: restrained polling, last-good serving, revision-driven publish."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from conftest import make_record, ok_read, source_entry, write_registry

from ghost_deck.domain import DeckStatus, RegistryHealth
from ghost_deck.lifecycle import ACKED_RELEASE_SECONDS, AckResult
from ghost_deck.reconcile import ReconcileResult, reconcile
from ghost_deck.registry import RegistryReadResult, load_registry
from ghost_deck.service import DeckService
from ghost_deck.snapshot import Snapshot, build_snapshot
from ghost_deck.store import DeckStore

T0 = 1_785_000_000.0


class Clock:
    """Injectable clock so retention tests never sleep."""

    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def registry(tmp_path: Path) -> Path:
    path = tmp_path / "registry.json"
    write_registry(path, {"a": source_entry()})
    return path


def test_first_poll_reconciles_and_publishes(store: DeckStore, registry: Path) -> None:
    service = DeckService(store, registry, clock=Clock())

    assert service.snapshot.revision == 0  # persisted state served before any poll
    assert service.poll_registry_once() is True
    assert service.snapshot.revision == 1
    assert [view.handle for view in service.snapshot.slots] == ["a"]


def test_unchanged_registry_is_not_reread(
    store: DeckStore, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = 0

    def counting_load(path: Path) -> RegistryReadResult:
        nonlocal reads
        reads += 1
        return load_registry(path)

    monkeypatch.setattr("ghost_deck.service.load_registry", counting_load)
    service = DeckService(store, registry, clock=Clock())

    assert service.poll_registry_once() is True
    assert service.poll_registry_once() is False
    assert service.poll_registry_once() is False

    assert reads == 1  # untouched registry costs a stat, never a read


def test_metadata_touch_reconciling_to_no_change_publishes_nothing(
    store: DeckStore, registry: Path
) -> None:
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()
    before = service.snapshot

    info = os.stat(registry)
    os.utime(registry, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))

    assert service.poll_registry_once() is False
    assert service.snapshot is before  # nothing was emitted, not even a rebuild


def test_malformed_and_missing_registry_preserve_last_good_state(
    store: DeckStore, registry: Path
) -> None:
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()

    registry.write_text("{ this is not json", "utf-8")
    assert service.poll_registry_once() is True  # health change is a real change
    malformed = service.snapshot
    assert malformed.health.registry is RegistryHealth.MALFORMED
    assert [view.handle for view in malformed.slots] == ["a"]

    registry.unlink()
    assert service.poll_registry_once() is True
    missing = service.snapshot
    assert missing.health.registry is RegistryHealth.MISSING
    assert [view.handle for view in missing.slots] == ["a"]
    assert missing.revision == malformed.revision + 1

    # Source recovers with new content: health and sessions both update.
    write_registry(
        registry,
        {
            "a": source_entry(),
            "b": source_entry(
                latest_run_id="run-00000000-0000-4000-8000-0000000000b1",
                cursor_session_id="bc-00000000-0000-4000-8000-0000000000b1",
            ),
        },
    )
    assert service.poll_registry_once() is True
    assert service.snapshot.health.registry is RegistryHealth.OK
    assert [view.handle for view in service.snapshot.slots] == ["a", "b"]


def test_repeatedly_rewritten_malformed_registry_publishes_once(
    store: DeckStore, registry: Path
) -> None:
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()

    registry.write_text("garbage one", "utf-8")
    assert service.poll_registry_once() is True
    revision = service.snapshot.revision

    # New garbage, new mtime: reconciles again, but health did not change.
    registry.write_text("different garbage", "utf-8")
    assert service.poll_registry_once() is False
    assert service.snapshot.revision == revision


def test_retention_sweep_releases_and_publishes(store: DeckStore, tmp_path: Path) -> None:
    registry = tmp_path / "registry.json"
    write_registry(registry, {"done": source_entry(status="completed")})
    clock = Clock(T0)
    service = DeckService(store, registry, clock=clock)
    service.poll_registry_once()
    uid = service.snapshot.slots[0].uid

    result, _ = service.acknowledge_session(uid)
    assert result is AckResult.ACKNOWLEDGED
    assert service.sweep_once() == ()  # not due yet: no release, no publish
    before = service.snapshot

    clock.now = T0 + ACKED_RELEASE_SECONDS
    assert service.sweep_once() == (uid,)
    assert service.snapshot.slots == ()
    assert service.snapshot.revision == before.revision + 1


def test_ack_is_idempotent_and_publishes_only_once(store: DeckStore, tmp_path: Path) -> None:
    registry = tmp_path / "registry.json"
    write_registry(registry, {"done": source_entry(status="completed")})
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()
    uid = service.snapshot.slots[0].uid

    first, first_revision = service.acknowledge_session(uid)
    published = service.snapshot
    repeat, repeat_revision = service.acknowledge_session(uid)

    assert first is AckResult.ACKNOWLEDGED
    assert repeat is AckResult.ALREADY_ACKNOWLEDGED
    assert repeat_revision == first_revision
    assert service.snapshot is published  # the no-op ack created no event


def _fail_next_snapshot_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the next snapshot build raise once, then behave normally again."""
    failed = False

    def wrapper(store: DeckStore, now: float) -> Snapshot:
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("injected snapshot build failure")
        return build_snapshot(store, now)

    monkeypatch.setattr("ghost_deck.service.build_snapshot", wrapper)


def test_failed_reconcile_is_retried_despite_unchanged_metadata(
    store: DeckStore, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = DeckService(store, registry, clock=Clock())
    failed = False

    def failing_once(target: DeckStore, read: RegistryReadResult, now: float) -> ReconcileResult:
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("injected reconcile failure")
        return reconcile(target, read, now)

    monkeypatch.setattr("ghost_deck.service.reconcile", failing_once)

    with pytest.raises(RuntimeError, match="injected reconcile failure"):
        service.poll_registry_once()
    assert store.revision() == 0
    assert service.snapshot.revision == 0

    # Source metadata untouched: the fingerprint must not have advanced, so
    # the next tick retries the read + reconcile and converges.
    assert service.poll_registry_once() is True
    assert service.snapshot.revision == 1
    assert [view.handle for view in service.snapshot.slots] == ["a"]
    assert service.poll_registry_once() is False  # converged, no duplicate


def test_publish_failure_after_committed_reconcile_converges(
    store: DeckStore, registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = DeckService(store, registry, clock=Clock())
    _fail_next_snapshot_build(monkeypatch)

    with pytest.raises(RuntimeError, match="injected snapshot build failure"):
        service.poll_registry_once()
    # The durable mutation committed; only rendering/publication failed, and
    # the mutation is never rolled back for that.
    assert store.revision() == 1
    assert service.snapshot.revision == 0

    # Metadata unchanged: the next tick republishes the committed state.
    assert service.poll_registry_once() is True
    assert service.snapshot.revision == 1
    assert [view.handle for view in service.snapshot.slots] == ["a"]
    assert service.poll_registry_once() is False


def test_ack_publish_failure_converges_on_next_tick(
    store: DeckStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "registry.json"
    write_registry(registry, {"done": source_entry(status="completed")})
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()
    uid = service.snapshot.slots[0].uid
    _fail_next_snapshot_build(monkeypatch)

    with pytest.raises(RuntimeError, match="injected snapshot build failure"):
        service.acknowledge_session(uid)
    assert store.revision() == 2  # the ack itself committed
    assert service.snapshot.revision == 1

    assert service.poll_registry_once() is True  # metadata untouched
    assert service.snapshot.revision == 2
    assert service.snapshot.slots[0].unread is False
    assert service.poll_registry_once() is False


def test_sweep_publish_failure_converges_on_next_tick(
    store: DeckStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "registry.json"
    write_registry(registry, {"done": source_entry(status="completed")})
    clock = Clock(T0)
    service = DeckService(store, registry, clock=clock)
    service.poll_registry_once()
    uid = service.snapshot.slots[0].uid
    service.acknowledge_session(uid)
    clock.now = T0 + ACKED_RELEASE_SECONDS
    _fail_next_snapshot_build(monkeypatch)

    with pytest.raises(RuntimeError, match="injected snapshot build failure"):
        service.sweep_once()
    assert store.revision() == 3  # the release committed
    assert service.snapshot.revision == 2

    assert service.poll_registry_once() is True  # metadata untouched
    assert service.snapshot.revision == 3
    assert service.snapshot.slots == ()
    assert service.poll_registry_once() is False


def test_service_serves_persisted_state_before_first_poll(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "deck.sqlite3"
    with DeckStore.open(db_path) as seed:
        reconcile(seed, ok_read(make_record("survivor", DeckStatus.RUNNING)), now=T0)

    with DeckStore.open(db_path) as reopened:
        service = DeckService(reopened, tmp_path / "never-existed.json", clock=Clock())
        assert [view.handle for view in service.snapshot.slots] == ["survivor"]
        assert service.snapshot.revision == 1


async def test_wait_for_newer_times_out_quietly(store: DeckStore, registry: Path) -> None:
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()

    result = await service.wait_for_newer(service.snapshot.revision, timeout=0.01)

    assert result is None


async def test_wait_for_newer_wakes_on_publish(store: DeckStore, registry: Path) -> None:
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()
    revision = service.snapshot.revision

    waiter = asyncio.create_task(service.wait_for_newer(revision, timeout=30.0))
    await asyncio.sleep(0)  # let the waiter subscribe

    write_registry(
        registry,
        {
            "a": source_entry(),
            "b": source_entry(latest_run_id="run-00000000-0000-4000-8000-0000000000b1"),
        },
    )
    assert service.poll_registry_once() is True

    newer = await asyncio.wait_for(waiter, timeout=5.0)
    assert newer is not None
    assert newer.revision == revision + 1


async def test_waiters_refetch_only_the_latest_snapshot(store: DeckStore, registry: Path) -> None:
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()

    write_registry(
        registry,
        {
            "a": source_entry(),
            "b": source_entry(latest_run_id="run-00000000-0000-4000-8000-0000000000b1"),
        },
    )
    service.poll_registry_once()
    write_registry(
        registry,
        {
            "a": source_entry(),
            "b": source_entry(latest_run_id="run-00000000-0000-4000-8000-0000000000b1"),
            "c": source_entry(latest_run_id="run-00000000-0000-4000-8000-0000000000c1"),
        },
    )
    service.poll_registry_once()

    # A client that missed revisions 2 and 3 observes only the latest state.
    newest = await service.wait_for_newer(1, timeout=5.0)
    assert newest is service.snapshot
    assert newest.revision == 3


async def test_close_wakes_waiters_with_none(store: DeckStore, registry: Path) -> None:
    service = DeckService(store, registry, clock=Clock())
    service.poll_registry_once()

    waiter = asyncio.create_task(service.wait_for_newer(service.snapshot.revision, timeout=30.0))
    await asyncio.sleep(0)
    service.close()

    assert await asyncio.wait_for(waiter, timeout=5.0) is None
    assert service.closed
