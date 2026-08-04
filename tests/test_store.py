"""SQLite store: schema invariants, migrations, restart persistence."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from conftest import make_record, make_row, ok_read

from ghost_deck.domain import DeckStatus, SessionRow
from ghost_deck.reconcile import reconcile
from ghost_deck.store import DeckStore, default_state_path


def test_unique_active_slot_enforced_at_db_level(store: DeckStore) -> None:
    with store.write():
        store.insert(make_row("uid-a", "handle-a", slot=1))
    with pytest.raises(sqlite3.IntegrityError), store.write():
        store.insert(make_row("uid-b", "handle-b", slot=1))


def test_unique_active_handle_enforced_at_db_level(store: DeckStore) -> None:
    with store.write():
        store.insert(make_row("uid-a", "handle-a", slot=1))
    with pytest.raises(sqlite3.IntegrityError), store.write():
        store.insert(make_row("uid-b", "handle-a", slot=2))


def test_released_rows_do_not_block_slot_or_handle_reuse(store: DeckStore) -> None:
    with store.write():
        store.insert(make_row("uid-a", "handle-a", slot=1, released_at=1_785_000_100.0))
        store.insert(make_row("uid-b", "handle-a", slot=1))

    assert store.occupied_slots() == frozenset({1})
    row = store.get("uid-a")
    assert row is not None and row.slot == 1  # history keeps its slot value


def test_failed_write_rolls_back_completely(store: DeckStore) -> None:
    with pytest.raises(sqlite3.IntegrityError), store.write():
        store.insert(make_row("uid-a", "handle-a", slot=1))
        store.insert(make_row("uid-b", "handle-b", slot=1))

    assert store.get("uid-a") is None
    assert store.revision() == 0


def test_restart_persistence_across_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "deck.sqlite3"
    with DeckStore.open(db_path) as store:
        reconcile(store, ok_read(make_record("persisted", DeckStatus.RUNNING)), now=1000.0)
        revision = store.revision()
        row = store.active_by_handle("persisted")
        assert row is not None

    with DeckStore.open(db_path) as reopened:
        assert reopened.revision() == revision
        assert reopened.active_by_handle("persisted") == row


def test_migrations_are_idempotent_on_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "deck.sqlite3"
    DeckStore.open(db_path).close()
    with DeckStore.open(db_path) as store:
        version = store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == 1


def test_task_is_absent_from_schema_and_domain(store: DeckStore) -> None:
    columns = {row["name"] for row in store._conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "task" not in columns
    assert "task" not in SessionRow.model_fields


def test_default_state_path_is_outside_hermes() -> None:
    path = default_state_path()
    assert ".hermes" not in path.parts
