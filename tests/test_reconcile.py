"""Reconciler invariants: allocation, stickiness, transitions, last-good state."""

from __future__ import annotations

from conftest import make_record, ok_read

from ghost_deck.domain import DeckStatus, RegistryHealth
from ghost_deck.lifecycle import acknowledge, sweep
from ghost_deck.reconcile import reconcile
from ghost_deck.registry import RegistryReadResult
from ghost_deck.store import DeckStore

T0 = 1_785_000_000.0


def test_first_dispatch_allocates_uid_and_lowest_slot(store: DeckStore) -> None:
    result = reconcile(store, ok_read(make_record("first", DeckStatus.RUNNING)), now=T0)

    row = store.active_by_handle("first")
    assert row is not None
    assert row.slot == 1
    assert row.uid
    assert row.status is DeckStatus.RUNNING
    assert row.unread is False
    assert row.first_seen_at == T0
    assert result.changed is True


def test_repeated_reconcile_is_noop_and_keeps_revision(store: DeckStore) -> None:
    read = ok_read(make_record("stable", DeckStatus.RUNNING))
    reconcile(store, read, now=T0)
    row_before = store.active_by_handle("stable")
    revision_before = store.revision()

    result = reconcile(store, read, now=T0 + 60)

    assert result.changed is False
    assert store.revision() == revision_before
    assert store.active_by_handle("stable") == row_before


def test_metadata_update_preserves_uid_and_slot(store: DeckStore) -> None:
    reconcile(store, ok_read(make_record("meta", DeckStatus.RUNNING)), now=T0)
    original = store.active_by_handle("meta")
    assert original is not None

    updated = make_record("meta", DeckStatus.RUNNING, task="new task text", updated_at=T0 + 5)
    result = reconcile(store, ok_read(updated), now=T0 + 10)

    row = store.active_by_handle("meta")
    assert row is not None
    assert (row.uid, row.slot) == (original.uid, original.slot)
    assert row.task == "new task text"
    assert result.changed is True


def test_entering_terminal_sets_unread_and_terminal_at(store: DeckStore) -> None:
    reconcile(store, ok_read(make_record("run", DeckStatus.RUNNING)), now=T0)

    reconcile(store, ok_read(make_record("run", DeckStatus.COMPLETED)), now=T0 + 100)

    row = store.active_by_handle("run")
    assert row is not None
    assert row.status is DeckStatus.COMPLETED
    assert row.unread is True
    assert row.terminal_at == T0 + 100


def test_session_first_seen_already_terminal_is_unread(store: DeckStore) -> None:
    reconcile(store, ok_read(make_record("done", DeckStatus.FAILED)), now=T0)

    row = store.active_by_handle("done")
    assert row is not None
    assert row.unread is True
    assert row.terminal_at == T0


def test_terminal_to_running_clears_unread_ack_and_terminal(store: DeckStore) -> None:
    reconcile(store, ok_read(make_record("revive", DeckStatus.COMPLETED)), now=T0)
    row = store.active_by_handle("revive")
    assert row is not None
    acknowledge(store, row.uid, now=T0 + 10)

    reconcile(store, ok_read(make_record("revive", DeckStatus.RUNNING)), now=T0 + 20)

    revived = store.active_by_handle("revive")
    assert revived is not None
    assert revived.status is DeckStatus.RUNNING
    assert revived.unread is False
    assert revived.acked_at is None
    assert revived.terminal_at is None
    assert (revived.uid, revived.slot) == (row.uid, row.slot)


def test_new_run_observed_already_terminal_rearms_unread(store: DeckStore) -> None:
    reconcile(
        store, ok_read(make_record("requeue", DeckStatus.COMPLETED, latest_run_id="run-1")), now=T0
    )
    row = store.active_by_handle("requeue")
    assert row is not None
    acknowledge(store, row.uid, now=T0 + 10)

    # The Deck never saw the second run's running phase; it appears terminal.
    reconcile(
        store,
        ok_read(make_record("requeue", DeckStatus.COMPLETED, latest_run_id="run-2")),
        now=T0 + 500,
    )

    rearmed = store.active_by_handle("requeue")
    assert rearmed is not None
    assert rearmed.unread is True
    assert rearmed.acked_at is None
    assert rearmed.terminal_at == T0 + 500
    assert (rearmed.uid, rearmed.slot) == (row.uid, row.slot)


def test_agent_id_replacement_preserves_uid_and_slot(store: DeckStore) -> None:
    reconcile(
        store,
        ok_read(
            make_record(
                "tracked",
                DeckStatus.RUNNING,
                cursor_session_id="bc-old",
                latest_run_id="run-old",
            )
        ),
        now=T0,
    )
    original = store.active_by_handle("tracked")
    assert original is not None

    reconcile(
        store,
        ok_read(
            make_record(
                "tracked",
                DeckStatus.RUNNING,
                cursor_session_id="bc-new",
                latest_run_id="run-new",
            )
        ),
        now=T0 + 50,
    )

    row = store.active_by_handle("tracked")
    assert row is not None
    assert (row.uid, row.slot) == (original.uid, original.slot)
    assert row.cursor_session_id == "bc-new"
    assert row.latest_run_id == "run-new"


def test_disappeared_registry_record_stays_in_deck_state(store: DeckStore) -> None:
    reconcile(
        store,
        ok_read(make_record("keeper", DeckStatus.RUNNING), make_record("gone", DeckStatus.RUNNING)),
        now=T0,
    )

    result = reconcile(store, ok_read(make_record("keeper", DeckStatus.RUNNING)), now=T0 + 60)

    assert result.changed is False
    gone = store.active_by_handle("gone")
    assert gone is not None
    assert gone.slot == 2


def test_handle_reuse_after_release_gets_fresh_uid_and_slot(store: DeckStore) -> None:
    reconcile(
        store, ok_read(make_record("reused", DeckStatus.COMPLETED, latest_run_id="run-1")), now=T0
    )
    old = store.active_by_handle("reused")
    assert old is not None
    acknowledge(store, old.uid, now=T0 + 10)
    sweep(store, now=T0 + 10 + 15 * 60)
    assert store.active_by_handle("reused") is None

    reconcile(
        store,
        ok_read(make_record("reused", DeckStatus.RUNNING, latest_run_id="run-2")),
        now=T0 + 2000,
    )

    fresh = store.active_by_handle("reused")
    assert fresh is not None
    assert fresh.uid != old.uid
    assert fresh.first_seen_at == T0 + 2000
    released = store.get(old.uid)
    assert released is not None and released.released_at is not None


def test_released_dispatch_is_never_resurrected(store: DeckStore) -> None:
    # The source registry keeps terminal entries around after the Deck has
    # released the session; re-reading the same record must not revive it.
    read = ok_read(make_record("dismissed", DeckStatus.COMPLETED, latest_run_id="run-1"))
    reconcile(store, read, now=T0)
    row = store.active_by_handle("dismissed")
    assert row is not None
    acknowledge(store, row.uid, now=T0 + 10)
    sweep(store, now=T0 + 10 + 15 * 60)
    revision = store.revision()

    result = reconcile(store, read, now=T0 + 3600)

    assert result.changed is False
    assert store.revision() == revision
    assert store.active_by_handle("dismissed") is None


def test_release_leaves_hole_and_later_dispatch_fills_it(store: DeckStore) -> None:
    reconcile(
        store,
        ok_read(
            make_record("a", DeckStatus.RUNNING),
            make_record("b", DeckStatus.COMPLETED),
            make_record("c", DeckStatus.RUNNING),
        ),
        now=T0,
    )
    row_b = store.active_by_handle("b")
    assert row_b is not None and row_b.slot == 2
    acknowledge(store, row_b.uid, now=T0 + 10)
    sweep(store, now=T0 + 10 + 15 * 60)

    reconcile(
        store,
        ok_read(
            make_record("a", DeckStatus.RUNNING),
            make_record("c", DeckStatus.RUNNING),
            make_record("d", DeckStatus.RUNNING),
        ),
        now=T0 + 2000,
    )

    slots = {row.handle: row.slot for row in store.active_rows()}
    assert slots == {"a": 1, "d": 2, "c": 3}  # a and c never moved; d filled the hole


def test_non_ok_read_preserves_last_good_state(store: DeckStore) -> None:
    reconcile(store, ok_read(make_record("survivor", DeckStatus.RUNNING)), now=T0)
    before = store.active_rows()
    revision_before = store.revision()

    malformed = RegistryReadResult(health=RegistryHealth.MALFORMED, records=(), flagged_handles=())
    first = reconcile(store, malformed, now=T0 + 60)
    second = reconcile(store, malformed, now=T0 + 120)

    assert store.active_rows() == before
    assert first.changed is True  # health transition is real state
    assert second.changed is False  # ...but repeating it is not
    assert store.revision() == revision_before + 1
    assert store.registry_health()[0] is RegistryHealth.MALFORMED


def test_flagged_handles_are_recorded_without_guessing(store: DeckStore) -> None:
    read = ok_read(make_record("fine", DeckStatus.RUNNING), flagged=("weird-one",))
    reconcile(store, read, now=T0)

    health, flagged = store.registry_health()
    assert health is RegistryHealth.OK
    assert flagged == ("weird-one",)
    assert store.active_by_handle("weird-one") is None
