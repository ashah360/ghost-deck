"""SQLite store: schema invariants, migrations, permissions, persistence."""

from __future__ import annotations

import sqlite3
import stat
import threading
from pathlib import Path

import pytest
from conftest import make_record, make_row, ok_read

from ghost_deck.domain import DeckStatus, SessionRow
from ghost_deck.reconcile import reconcile
from ghost_deck.store import DeckStore, default_state_path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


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


def test_state_dir_and_database_are_private(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "deck.sqlite3"

    with DeckStore.open(db_path) as store:
        with store.write():
            store.insert(make_row("uid-a", "handle-a", slot=1))

        assert _mode(state_dir) == 0o700
        assert _mode(db_path) == 0o600
        # WAL sidecar inherits the database file's owner-only mode.
        wal = db_path.with_name(db_path.name + "-wal")
        assert wal.exists()
        assert _mode(wal) == 0o600


def test_preexisting_private_dir_works_without_chmod_side_effects(tmp_path: Path) -> None:
    state_dir = tmp_path / "private"
    state_dir.mkdir(mode=0o700)
    db_path = state_dir / "deck.sqlite3"

    with DeckStore.open(db_path) as store, store.write():
        store.insert(make_row("uid-a", "handle-a", slot=1))

    assert _mode(state_dir) == 0o700
    assert _mode(db_path) == 0o600


def test_shared_preexisting_dir_is_rejected_without_being_touched(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)  # world-writable with sticky bit, exactly like /tmp
    db_path = shared / "deck.sqlite3"

    with pytest.raises(PermissionError, match="0700"):
        DeckStore.open(db_path)

    # The caller's directory was never chmodded and nothing was created in it.
    assert _mode(shared) == 0o1777
    assert list(shared.iterdir()) == []


def test_loose_db_file_is_tightened_on_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "deck.sqlite3"
    DeckStore.open(db_path).close()
    db_path.chmod(0o644)

    DeckStore.open(db_path).close()

    assert _mode(db_path) == 0o600


def test_concurrent_first_open_migrates_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "deck.sqlite3"
    workers = 6
    barrier = threading.Barrier(workers)
    errors: list[str] = []

    def open_and_close() -> None:
        try:
            barrier.wait(timeout=10)
            DeckStore.open(db_path).close()
        except Exception as exc:
            errors.append(repr(exc))

    threads = [threading.Thread(target=open_and_close) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    with DeckStore.open(db_path) as store:
        assert store._conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert store.revision() == 0


def test_task_is_absent_from_schema_and_domain(store: DeckStore) -> None:
    columns = {row["name"] for row in store._conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "task" not in columns
    assert "task" not in SessionRow.model_fields


def test_default_state_path_is_outside_hermes() -> None:
    path = default_state_path()
    assert ".hermes" not in path.parts
