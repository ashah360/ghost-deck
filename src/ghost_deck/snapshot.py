"""Versioned, sanitized board snapshots.

The snapshot is the complete narrow contract later transports serve to the
Mac renderer: protocol version, monotonic revision, generation timestamp,
registry health, and active slots sorted by global slot. Duplicate or
reordered snapshot deliveries are harmless by design.

Sanitization is structural, not best-effort: slot views are built from typed
fields only (never raw plugin payloads), the source ``task`` field (clipped
dispatch-prompt text) is never even ingested (see :mod:`ghost_deck.registry`),
and the raw ``repo`` field (a full local path for local-runtime sessions)
never leaves the store. Only http(s) URLs pass through; repositories are
reduced to a display name. No prompts, code, diffs, full local paths, or
credentials can appear.

All timestamps in the snapshot are Unix epoch seconds.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from .domain import PROTOCOL_VERSION, DeckStatus, RegistryHealth, SessionRow
from .store import DeckStore


class SnapshotHealth(BaseModel):
    model_config = ConfigDict(frozen=True)

    registry: RegistryHealth
    flagged_handles: tuple[str, ...]


class SlotView(BaseModel):
    """One active global slot, sanitized for rendering and navigation."""

    model_config = ConfigDict(frozen=True)

    slot: int
    uid: str
    handle: str
    status: DeckStatus
    unread: bool
    runtime: str | None
    repo_name: str | None
    repo_url: str | None
    cursor_session_id: str | None
    latest_run_id: str
    agents_ui_url: str | None
    source_updated_at: float | None
    terminal_at: float | None


class Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    protocol_version: int
    revision: int
    generated_at: float
    health: SnapshotHealth
    slots: tuple[SlotView, ...]


def _http_url(value: str | None) -> str | None:
    if value is not None and value.startswith(("https://", "http://")):
        return value
    return None


def repo_display_name(repo: str | None, repo_url: str | None) -> str | None:
    """A bare repository name from a URL or local path — never a full path."""
    source = repo_url or repo
    if source is None:
        return None
    name = source.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    return name or None


def _slot_view(row: SessionRow) -> SlotView:
    return SlotView(
        slot=row.slot,
        uid=row.uid,
        handle=row.handle,
        status=row.status,
        unread=row.unread,
        runtime=row.runtime,
        repo_name=repo_display_name(row.repo, row.repo_url),
        repo_url=_http_url(row.repo_url),
        cursor_session_id=row.cursor_session_id,
        latest_run_id=row.latest_run_id,
        agents_ui_url=_http_url(row.agents_ui_url),
        source_updated_at=row.source_updated_at,
        terminal_at=row.terminal_at,
    )


def build_snapshot(store: DeckStore, now: float) -> Snapshot:
    """The current complete board snapshot, active slots sorted by slot."""
    health, flagged = store.registry_health()
    return Snapshot(
        protocol_version=PROTOCOL_VERSION,
        revision=store.revision(),
        generated_at=now,
        health=SnapshotHealth(registry=health, flagged_handles=flagged),
        slots=tuple(_slot_view(row) for row in store.active_rows()),
    )
