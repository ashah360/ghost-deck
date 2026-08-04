"""Acknowledgement idempotency and retention release boundaries."""

from __future__ import annotations

from conftest import make_record, ok_read

from ghost_deck.domain import DeckStatus
from ghost_deck.lifecycle import (
    ACKED_RELEASE_SECONDS,
    UNACKED_RELEASE_SECONDS,
    AckResult,
    acknowledge,
    sweep,
)
from ghost_deck.reconcile import reconcile
from ghost_deck.store import DeckStore

T0 = 1_785_000_000.0


def _terminal_uid(store: DeckStore, handle: str = "done") -> str:
    reconcile(store, ok_read(make_record(handle, DeckStatus.COMPLETED)), now=T0)
    row = store.active_by_handle(handle)
    assert row is not None
    return row.uid


def test_first_ack_mutates_and_bumps_revision(store: DeckStore) -> None:
    uid = _terminal_uid(store)
    revision = store.revision()

    result = acknowledge(store, uid, now=T0 + 30)

    row = store.get(uid)
    assert result is AckResult.ACKNOWLEDGED
    assert row is not None
    assert row.acked_at == T0 + 30
    assert row.unread is False
    assert store.revision() == revision + 1


def test_repeat_ack_is_noop(store: DeckStore) -> None:
    uid = _terminal_uid(store)
    acknowledge(store, uid, now=T0 + 30)
    row_before = store.get(uid)
    revision = store.revision()

    result = acknowledge(store, uid, now=T0 + 60)

    assert result is AckResult.ALREADY_ACKNOWLEDGED
    assert store.get(uid) == row_before
    assert store.revision() == revision


def test_ack_of_running_session_is_rejected(store: DeckStore) -> None:
    reconcile(store, ok_read(make_record("busy", DeckStatus.RUNNING)), now=T0)
    row = store.active_by_handle("busy")
    assert row is not None
    revision = store.revision()

    result = acknowledge(store, row.uid, now=T0 + 30)

    assert result is AckResult.NOT_TERMINAL
    assert store.get(row.uid) == row
    assert store.revision() == revision


def test_ack_of_unknown_uid_reports_not_active(store: DeckStore) -> None:
    assert acknowledge(store, "no-such-uid", now=T0) is AckResult.NOT_ACTIVE


def test_acked_terminal_releases_at_fifteen_minutes(store: DeckStore) -> None:
    uid = _terminal_uid(store)
    acked_at = T0 + 30
    acknowledge(store, uid, now=acked_at)

    assert sweep(store, now=acked_at + ACKED_RELEASE_SECONDS - 1) == ()
    assert sweep(store, now=acked_at + ACKED_RELEASE_SECONDS) == (uid,)

    row = store.get(uid)
    assert row is not None
    assert row.released_at == acked_at + ACKED_RELEASE_SECONDS
    assert store.active_by_handle("done") is None


def test_unacked_terminal_releases_at_seven_days(store: DeckStore) -> None:
    uid = _terminal_uid(store)  # terminal_at == T0, never acknowledged

    assert sweep(store, now=T0 + UNACKED_RELEASE_SECONDS - 1) == ()
    assert sweep(store, now=T0 + UNACKED_RELEASE_SECONDS) == (uid,)


def test_running_sessions_never_auto_release(store: DeckStore) -> None:
    reconcile(store, ok_read(make_record("forever", DeckStatus.RUNNING)), now=T0)

    century = 100 * 365 * 24 * 3600
    assert sweep(store, now=T0 + century) == ()
    assert store.active_by_handle("forever") is not None


def test_release_frees_slot_but_history_remains(store: DeckStore) -> None:
    uid = _terminal_uid(store)
    acknowledge(store, uid, now=T0)
    sweep(store, now=T0 + ACKED_RELEASE_SECONDS)

    assert store.occupied_slots() == frozenset()
    history = store.get(uid)
    assert history is not None
    assert history.slot == 1
    assert history.status is DeckStatus.COMPLETED


def test_noop_sweep_does_not_bump_revision(store: DeckStore) -> None:
    _terminal_uid(store)
    revision = store.revision()

    assert sweep(store, now=T0 + 1) == ()
    assert store.revision() == revision
