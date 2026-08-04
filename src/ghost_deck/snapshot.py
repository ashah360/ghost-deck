"""Versioned, sanitized board snapshots.

The snapshot is the complete narrow contract later transports serve to the
Mac renderer: protocol version, monotonic revision, generation timestamp,
registry health, and active slots sorted by global slot. Duplicate or
reordered snapshot deliveries are harmless by design.

Sanitization is structural, not best-effort: slot views are built from typed
fields only (never raw plugin payloads), the source ``task`` field (clipped
dispatch-prompt text) is never even ingested (see :mod:`ghost_deck.registry`),
and the raw ``repo`` field (a full local path for local-runtime sessions)
never leaves the store. Outbound URLs are parsed structurally and must be
http(s) with a hostname and no userinfo, query, or fragment — anything else
(credential-bearing, tokenized, malformed) is dropped entirely, never
partially cleaned. Repository display names are derived only from a safe
URL's path or a local path's basename. No prompts, code, diffs, full local
paths, or credentials can appear.

Revision, health, and slots are read in one SQLite read transaction
(:meth:`ghost_deck.store.DeckStore.snapshot_state`), so a snapshot's revision
always describes exactly the rows it carries.

All timestamps in the snapshot are Unix epoch seconds.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from urllib.parse import urlsplit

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


def safe_http_url(value: str | None) -> str | None:
    """``value`` only if it is a plain http(s) URL safe to re-emit.

    Structurally parsed: the URL must have an http/https scheme and a
    hostname, and must carry no userinfo, query, or fragment. Anything else
    is rejected outright — a credential-bearing or tokenized URL is never
    "cleaned" into something plausible.
    """
    if value is None:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if "@" in parts.netloc or parts.query or parts.fragment:
        return None
    return value


def _name_from_path_segment(segment: str) -> str | None:
    name = segment.removesuffix(".git")
    return name or None


def repo_display_name(repo: str | None, repo_url: str | None) -> str | None:
    """A bare repository name — never a full path, token, or query string.

    Derived only from the path of a :func:`safe_http_url` or from a local
    path's basename. An unsafe URL is never mined for a name.
    """
    for candidate in (repo_url, repo):
        if candidate is None:
            continue
        if "://" in candidate:
            safe = safe_http_url(candidate)
            if safe is None:
                continue
            segments = [segment for segment in urlsplit(safe).path.split("/") if segment]
            name = _name_from_path_segment(segments[-1]) if segments else None
        else:
            name = _name_from_path_segment(PurePosixPath(candidate).name)
        if name is not None:
            return name
    return None


def _slot_view(row: SessionRow) -> SlotView:
    return SlotView(
        slot=row.slot,
        uid=row.uid,
        handle=row.handle,
        status=row.status,
        unread=row.unread,
        runtime=row.runtime,
        repo_name=repo_display_name(row.repo, row.repo_url),
        repo_url=safe_http_url(row.repo_url),
        cursor_session_id=row.cursor_session_id,
        latest_run_id=row.latest_run_id,
        agents_ui_url=safe_http_url(row.agents_ui_url),
        source_updated_at=row.source_updated_at,
        terminal_at=row.terminal_at,
    )


def build_snapshot(store: DeckStore, now: float) -> Snapshot:
    """The current complete board snapshot, active slots sorted by slot.

    Built from one atomic store read so revision and slots always describe
    the same commit.
    """
    state = store.snapshot_state()
    return Snapshot(
        protocol_version=PROTOCOL_VERSION,
        revision=state.revision,
        generated_at=now,
        health=SnapshotHealth(registry=state.health, flagged_handles=state.flagged_handles),
        slots=tuple(_slot_view(row) for row in state.rows),
    )
