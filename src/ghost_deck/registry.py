"""Read-only adapter for the ghost_cursor persisted handle registry.

Grounded in ghost_cursor v0.6.0: ``~/.hermes/state/ghost_cursor_handles.json``
is a JSON object mapping ``handle -> entry``. Entries carry ``status`` (one of
``created``/``running``/``completed``/``failed``/``cancelled``/``timeout``),
``updated_at`` (epoch seconds, float), and — once a run has actually been
dispatched — ``cursor_session_id`` (``bc-...``) and ``latest_run_id``
(``run-...``). ``task`` is the first 200 characters of the dispatch prompt and
``repo`` is a full local path for local-runtime sessions, so neither may leak
into snapshots (see :mod:`ghost_deck.snapshot`).

This module never writes. It extracts only the narrow approved fields and
reports one of three health outcomes; a missing or malformed file yields no
records so the reconciler preserves last-good state. A bare
``cursor_create_session`` shell (no ``latest_run_id``) is invisible: a record
becomes dispatch-visible only once an actual run exists. Unknown *optional*
fields are tolerated silently; an unknown *status* on a dispatch-visible
record rejects that record and flags its handle rather than guessing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from .domain import DeckStatus, RegistryHealth

#: Exact source-status vocabulary of ghost_cursor v0.6.0. ``created`` is the
#: pre-dispatch shell state and normalizes to the Deck's ``idle``.
_STATUS_BY_SOURCE: dict[str, DeckStatus] = {
    "created": DeckStatus.IDLE,
    "running": DeckStatus.RUNNING,
    "completed": DeckStatus.COMPLETED,
    "failed": DeckStatus.FAILED,
    "timeout": DeckStatus.TIMEOUT,
    "cancelled": DeckStatus.CANCELLED,
}


class RegistryRecord(BaseModel):
    """The narrow approved projection of one dispatch-visible registry entry."""

    model_config = ConfigDict(frozen=True)

    handle: str
    status: DeckStatus
    source_status: str
    cursor_session_id: str | None
    latest_run_id: str
    updated_at: float | None
    repo: str | None
    repo_url: str | None
    runtime: str | None
    agents_ui_url: str | None
    task: str | None


class RegistryReadResult(BaseModel):
    """Outcome of one registry read: health plus dispatch-visible records.

    ``flagged_handles`` names dispatch-visible entries that were rejected
    (unknown status or non-object entry) so operators can see the anomaly
    without the Deck guessing at their state.
    """

    model_config = ConfigDict(frozen=True)

    health: RegistryHealth
    records: tuple[RegistryRecord, ...]
    flagged_handles: tuple[str, ...]


def default_registry_path() -> Path:
    """The production registry location, resolved from HOME. Read-only."""
    return Path.home() / ".hermes" / "state" / "ghost_cursor_handles.json"


def _opt_str(entry: dict[str, Any], key: str) -> str | None:
    value = entry.get(key)
    return value if isinstance(value, str) and value else None


def _opt_epoch(entry: dict[str, Any], key: str) -> float | None:
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def load_registry(path: Path) -> RegistryReadResult:
    """Read the registry file once, without mutating it.

    Never raises for source-side problems: a missing file reports
    ``MISSING``, unreadable/undecodable/mis-shaped content reports
    ``MALFORMED``, and both carry zero records.
    """
    try:
        raw = path.read_text("utf-8")
    except FileNotFoundError:
        return RegistryReadResult(health=RegistryHealth.MISSING, records=(), flagged_handles=())
    except OSError:
        return RegistryReadResult(health=RegistryHealth.MALFORMED, records=(), flagged_handles=())

    try:
        data = json.loads(raw)
    except ValueError:
        return RegistryReadResult(health=RegistryHealth.MALFORMED, records=(), flagged_handles=())
    if not isinstance(data, dict):
        return RegistryReadResult(health=RegistryHealth.MALFORMED, records=(), flagged_handles=())

    records: list[RegistryRecord] = []
    flagged: list[str] = []
    for handle, entry in data.items():
        if not isinstance(entry, dict):
            flagged.append(handle)
            continue
        latest_run_id = _opt_str(entry, "latest_run_id")
        if latest_run_id is None:
            # Bare session shell: no run has ever been dispatched. Invisible.
            continue
        source_status = entry.get("status")
        if not isinstance(source_status, str):
            flagged.append(handle)
            continue
        status = _STATUS_BY_SOURCE.get(source_status)
        if status is None:
            flagged.append(handle)
            continue
        records.append(
            RegistryRecord(
                handle=handle,
                status=status,
                source_status=source_status,
                cursor_session_id=_opt_str(entry, "cursor_session_id"),
                latest_run_id=latest_run_id,
                updated_at=_opt_epoch(entry, "updated_at"),
                repo=_opt_str(entry, "repo"),
                repo_url=_opt_str(entry, "repo_url"),
                runtime=_opt_str(entry, "runtime"),
                agents_ui_url=_opt_str(entry, "agents_ui_url"),
                task=_opt_str(entry, "task"),
            )
        )

    return RegistryReadResult(
        health=RegistryHealth.OK,
        records=tuple(records),
        flagged_handles=tuple(sorted(flagged)),
    )
