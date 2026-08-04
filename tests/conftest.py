"""Shared test helpers: temp stores plus source-shaped record factories."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from ghost_deck.domain import DeckStatus, RegistryHealth, SessionRow
from ghost_deck.registry import RegistryReadResult, RegistryRecord
from ghost_deck.store import DeckStore

FIXTURES = Path(__file__).parent / "fixtures"
REGISTRY_FIXTURE = FIXTURES / "registry_v060.json"

#: Deck status -> the ghost_cursor source string that normalizes to it.
SOURCE_STATUS: dict[DeckStatus, str] = {
    DeckStatus.IDLE: "created",
    DeckStatus.RUNNING: "running",
    DeckStatus.COMPLETED: "completed",
    DeckStatus.FAILED: "failed",
    DeckStatus.TIMEOUT: "timeout",
    DeckStatus.CANCELLED: "cancelled",
}


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[DeckStore]:
    with DeckStore.open(tmp_path / "deck.sqlite3") as deck_store:
        yield deck_store


def make_record(
    handle: str,
    status: DeckStatus = DeckStatus.RUNNING,
    *,
    latest_run_id: str = "run-00000000-0000-4000-8000-0000000000a1",
    cursor_session_id: str | None = "bc-00000000-0000-4000-8000-000000000001",
    updated_at: float | None = 1_785_000_000.0,
    repo: str | None = "/home/example/projects/demo-repo",
    repo_url: str | None = "https://github.com/example/demo-repo",
    runtime: str | None = "local",
    agents_ui_url: str | None = None,
    task: str | None = "EXAMPLE-PROMPT-PREFIX: demo task",
) -> RegistryRecord:
    return RegistryRecord(
        handle=handle,
        status=status,
        source_status=SOURCE_STATUS[status],
        cursor_session_id=cursor_session_id,
        latest_run_id=latest_run_id,
        updated_at=updated_at,
        repo=repo,
        repo_url=repo_url,
        runtime=runtime,
        agents_ui_url=agents_ui_url,
        task=task,
    )


def ok_read(*records: RegistryRecord, flagged: tuple[str, ...] = ()) -> RegistryReadResult:
    return RegistryReadResult(health=RegistryHealth.OK, records=records, flagged_handles=flagged)


def make_row(
    uid: str,
    handle: str,
    slot: int,
    *,
    status: DeckStatus = DeckStatus.RUNNING,
    released_at: float | None = None,
) -> SessionRow:
    return SessionRow(
        uid=uid,
        handle=handle,
        cursor_session_id="bc-00000000-0000-4000-8000-000000000001",
        latest_run_id="run-00000000-0000-4000-8000-0000000000a1",
        task=None,
        repo=None,
        repo_url=None,
        runtime="local",
        agents_ui_url=None,
        status=status,
        source_status=SOURCE_STATUS[status],
        source_updated_at=1_785_000_000.0,
        slot=slot,
        unread=False,
        first_seen_at=1_785_000_000.0,
        updated_at=1_785_000_000.0,
        terminal_at=None,
        acked_at=None,
        released_at=released_at,
    )
