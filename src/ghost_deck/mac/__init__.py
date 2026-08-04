"""Ghost Deck macOS client: snapshots in, Agent-Key LEDs and key actions out.

The Mac client is a thin, deterministic pipeline:

- :mod:`ghost_deck.mac.feed` — authenticated SSE client for ``/v1/stream``,
  consuming the server's own :class:`ghost_deck.snapshot.Snapshot` models.
- :mod:`ghost_deck.mac.board` — a pure function from
  ``(Snapshot | None, bank, link state)`` to exactly six typed LED frames.
- :mod:`ghost_deck.mac.hardware` — the one Codex Micro writer, driving
  FreeMicro 0.5.0's proven transport through a fail-closed seam that permits
  only per-Agent-Key ``v.oai.thstatus`` writes.
- :mod:`ghost_deck.mac.actions` — Cursor deep-link navigation and bounded,
  idempotent acknowledgements.
- :mod:`ghost_deck.mac.app` — the orchestrator and signal-driven runner.

Nothing in this package imports FreeMicro at module import time: server/core
commands keep working on Linux without IOKit, and ``ghost-deck mac`` refuses
non-macOS platforms before any hardware or network write.
"""

from .board import LedFrame, bank_count, bank_label, clamp_bank, render_board

__all__ = [
    "LedFrame",
    "bank_count",
    "bank_label",
    "clamp_bank",
    "render_board",
]
